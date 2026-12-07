# 展台木饰板补排 · 最少揭板铺法服务

用 FastAPI + SQLite 实现的排板调度服务：接收整排板位数、首尾要接的纹样号、
至多 10 块等宽板的两端纹样号（旧板另填原板位、朝向、能否揭下），
**精确求出揭板最少的铺满铺法**；工人可从两端并发报板，入账时校验
“仍能按原最少揭板数铺完”才固定，并返回余下铺法；退回的提议只留审计记录，
不改固定记录。另有配套的 **还夹 API**：登记未干板位、登梯板位与至多 8 把夹具，
对指定在用夹具求“夹卸总次数最少 / 登梯夹卸次数最少”的精确逐步夹卸清单，
支持按序幂等回报、末步才记归还、中止保留夹位并按实际夹位重开。
交付可启动的 Docker Compose，交互演示在 `/docs`。

---

## 1. 任务规则与模型约定

- 一整排有 `N = positions` 个等宽板位，从排首（左）到排尾（右）编号 `0 .. N-1`，
  一板一位，每块板**最多使用一次**。
- 每块板给两端纹样号 `pattern_a` / `pattern_b`；朝向两种：
  - `a_left`（正向，不掉头）：A 端朝排首，就位后左端纹样 = `pattern_a`；
  - `b_left`（掉头）：B 端朝排首，就位后左端纹样 = `pattern_b`（两端对调）。
  - 入参也接受中文/英文别名：`正向/正/forward/normal/ab`、
    `掉头/反向/翻转/reverse/flip/ba` 等。
- 整排首端外侧纹样必须等于 `start_pattern`，尾端外侧必须等于 `end_pattern`；
  每处接缝满足“左板右端纹样 == 右板左端纹样”。纹样号 `1` 与 `"1"` 视为同一号。
- 旧板在同一条板记录上额外给：
  - `original_position`：原板位（0 起）；
  - `original_orientation`：当前贴好时的朝向；
  - `removable`：能否揭下。`false` = **不可揭，必须保持原位原向**（求解器硬约束）。
- **揭板计数**（每块旧板至多算揭 1 块）：
  - 最终在原板位、原朝向 -> 留用，计 `0`；
  - 移位（板位变了）、掉头（朝向变了）或两者都有 -> 计 `1`；
  - 最终未被采用（被换掉/揭下未再用）-> 计 `1`。
- 板数上限 10 在接口层强制；`N > 板数` 等无解情形返回中文原因并把存单存为 `infeasible`。

> 字段同时兼容任务原文的中文键名（`板位数 / 首接纹样号 / 尾接纹样号 / 两端纹样 /
> 板号 / 原板位 / 朝向 / 能否揭下`）与常见别名（`slots / start / end / ends /
> left_pattern / id` 等），归一化逻辑见 `app/schemas.py`。

## 2. 实现内容

```
/workspace
├── app/
│   ├── main.py            # FastAPI 路由、/docs、报板入账/还夹单事务编排、首页、健康检查
│   ├── schemas.py         # Pydantic 模型 + 中文/别名归一化 + 校验（排板 + 还夹）
│   ├── solver.py          # 排板精确求解器：子集 DP + 成本模型 + 回溯 + 无解诊断
│   ├── service.py         # 排板载荷/行转换、C* 入账不变量判定、工单详情装配
│   ├── clamp_solver.py    # 还夹精确求解器：Dijkstra 双代价 + 每步未干板覆盖校验
│   ├── clamp_service.py   # 还夹编排：建单/回报/中止/重开规则与详情装配
│   └── storage.py         # SQLite 存单：6 张表、WAL、BEGIN IMMEDIATE、串行锁、重试
├── tests/
│   ├── test_solver.py        # 排板求解器单测 + 700 组暴力枚举 oracle 对比
│   └── test_clamp_solver.py  # 还夹求解器单测 + 400 组双目标暴力 BFS oracle 对比
├── scripts/
│   ├── integration_check.py      # 排板端到端实测（37 项）
│   ├── clamp_integration_check.py# 还夹端到端实测（40 项）
│   ├── concurrency_stress.py     # 排板 10 路同板位并发冲击
│   ├── demo_curl.sh              # 排板 curl 两端并报演示
│   └── demo_clamp_curl.sh        # 还夹 curl 演示：换夹/幂等/中止/重开
├── docs/
│   ├── e2e-final.log / solver-tests.log / demo-curl.log
│   ├── concurrency-stress.log / persistence-final.log
│   ├── clamp-e2e.log             # 还夹端到端 40/40 原始输出
│   ├── clamp-concurrency.log     # 还夹并发安全（同步重报/并发建单）
│   ├── clamp-persistence.log     # 还夹跨进程重启持久化与重开
│   ├── clamp-abort-reopen.log    # 部分回报后中止、按实际夹位重开
│   └── demo-clamp-curl.log       # 还夹 curl 演示输出
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .dockerignore / .gitignore
└── README.md
```

### 2.1 接口一览

| 方法 | 路径 | 作用 |
|---|---|---|
| `GET` | `/` | 中文导航页（链接 /docs、示例、存单） |
| `GET` | `/health` | 健康检查（含 SQLite `SELECT 1`） |
| `GET` | `/docs` | Swagger UI（中文说明 + 多组示例，可直接 Try it out） |
| `GET` | `/openapi.json` | OpenAPI 描述 |
| `POST` | `/api/jobs` | 建单：接收排参数与板清单，求原最优铺法 `C*` 并落库 |
| `GET` | `/api/jobs` | 列出全部存单 |
| `GET` | `/api/jobs/{job_id}` | 存单详情：规格、固定记录、当前最优铺法与**余下铺法** |
| `POST` | `/api/jobs/{job_id}/reports` | 工人报 `{position, board_id, orientation, reporter?}` 并即时入账 |
| `POST` | `/api/jobs/{job_id}/check` | 试算提议（**不写任何记录**），返回是否会被受理 |
| `GET` | `/api/jobs/{job_id}/reports` | 报板审计流水 |
| `POST` | `/api/jobs/{job_id}/clamp-orders` | 建还夹单：登记夹具/未干/登梯板位与目标夹具，求逐步夹卸清单 |
| `GET` | `/api/clamp-orders/{order_id}` | 查还夹单：清单、已完成/剩余动作、状态 |
| `GET` | `/api/jobs/{job_id}/clamp-orders` | 列工单下全部还夹单（returned/aborted/open） |
| `POST` | `/api/clamp-orders/{order_id}/actions` | 按序回报一步；重报只记一次，末步才记归还 |
| `POST` | `/api/clamp-orders/{order_id}/abort` | 中止还夹单，保留已回报夹位 |
| `POST` | `/api/clamp-orders/{order_id}/reopen` | 按实际夹位重开一张新还夹单 |
| `GET` | `/api/demo/examples` | 三套排板示例 + 两套还夹示例载荷与预期结果 |

`POST /api/jobs` 规范请求体（也是 /docs 里的示例）：

```json
{
  "positions": 3,
  "start_pattern": 1,
  "end_pattern": 9,
  "boards": [
    {"board_id": "O1", "pattern_a": 1, "pattern_b": 2,
     "original_position": 0, "original_orientation": "a_left", "removable": true},
    {"board_id": "O2", "pattern_a": 2, "pattern_b": 3,
     "original_position": 1, "original_orientation": "a_left", "removable": false},
    {"board_id": "O3", "pattern_a": 3, "pattern_b": 9,
     "original_position": 2, "original_orientation": "a_left", "removable": true},
    {"board_id": "N9", "pattern_a": 9, "pattern_b": 100}
  ]
}
```

该例三块旧板恰好按最优链贴好（O2 不可揭），**原最少揭板数 `C* = 0`**，
返回的 `plan` 即 `(位0,O1,正向) → (位1,O2,正向) → (位2,O3,正向)`，干扰新板 N9 不用。

### 2.2 求解算法（精确，非启发式）

板数 `M ≤ 10`。按排首到排尾逐位铺板，DP 状态：

```
dp[(已用板集合 mask, 末块板 b, 朝向 o)] = 到达该状态的最小“已发生揭板成本”
```

- 初始化板位 0：满足首端纹样约束与固定/不可揭约束；
- 转移到板位 `i`：未使用的板 × 两种朝向，要求接缝纹样相等、满足尾端约束与全部锁；
- 放置一块旧板的即时成本按第 1 节规则计 `0/1`；
- 末层再对“未进入序列的旧板”每块加 `1`（换掉）；
- 父指针回溯出一份最优铺法，并独立复验首尾与所有接缝；
- DP 某层走空或最终无解时，`_conflict_diagnostics` 给出可读原因
  （板数不足、首尾无对应纹样、固定端冲突、相邻固定接缝不一致、
  某道接缝两侧可达纹样无交集等）。

**入账不变量（题眼）**：建单时冻结原最优值 `C*`。每次报板在事务内把
“已有固定 + 本次提议”合并为硬约束重新精确求解：

- 无解 → `409 accepted:false`，`reason` 说明原因，只写 `reports(rejected)`；
- 有解但最小揭板数 `> C*` → `409` 退回，原因写明 `k` 与 `C*`，固定表不变；
- 有解且 `== C*` → `200 accepted:true`，同事务写入 `fixed_placements` 与
  `reports(accepted)`，提交后重读存单，返回权威 `job` 与
  `remaining_plan`（尚未被工人固定的板位的最优铺法）。
- 同板位同板同朝向重复报 → `200 decision:duplicate`（幂等，不产生第二条固定）；
  同板位不同板 / 同板异位置 → `409` 冲突退回。

### 2.3 SQLite 存单与并发

六张表：`jobs`（工单与规格快照、`C*`、状态、原因、初始铺法 JSON）、
`job_boards`（板件与旧板元数据，`UNIQUE(job_id, board_id)`）、
`fixed_placements`（受理固定，`UNIQUE(job_id, position)` 与
`UNIQUE(job_id, board_id)` 双唯一约束）、`reports`（每次报板审计：
accepted/rejected/duplicate、原因、当时约束最优值）、
`clamp_orders`（还夹单：夹具登记快照、未干/登梯板位、目标夹具、出单目标、
逐步清单 JSON、状态 `open/returned/aborted`、已完成序号）、
`clamp_order_actions`（逐动作回报流水，`UNIQUE(order_id, idem_key)` 幂等键）。

- `PRAGMA journal_mode=WAL`、`busy_timeout=20s`、外键开启；
- 所有写临界区在进程内 `threading.Lock` + SQLite `BEGIN IMMEDIATE` 双保险下串行，
  并对 `database is locked` 有限重试；每个请求独立连接；
- 因此两端工人（乃至 10 路同时）报板不会写坏记录、不会一位两板/一板两位；
  还夹单同理：同一工单同时只存在一张 `open` 单，同一步骤并发回报只入账一次；
- 数据文件在容器内 `/data/booth.db`，由命名卷 `booth-panel-data` 持久化，
  容器重启/重建后存单仍在（已实测杀进程重启核对）。

## 2A. 还夹 API（夹具归还）

### 2A.1 业务规则

- 工长在工单上标出 **未干板位**（胶没干）与 **登梯板位**（作业需登梯）；
- 登记 **至多 8 把夹具**，每把给 **至多两个可夹板位** 与当前所在板位
  （不填/`null` = 空闲）；指定一把 **在用** 的目标夹具要归还；
- 硬约束：
  - **一把夹具一次只夹一块板**；挪夹必须先卸再夹（拆成“卸”“夹”两个动作，各计一次）；
  - **每一步做完，每块未干板仍至少有一把夹具夹着**；换夹采用“先上新夹、再卸旧夹”，
    因此同一板位允许两把夹具短暂双夹（瞬态），旧夹卸下后恢复一位一夹；
  - 目标夹具的卸下 **只能是清单最后一步**；该步回报后才记为“归还（returned）”；
- 两种出单目标，单据都同时列出 **夹卸总次数** 与 **登梯夹卸次数** 两项：
  - `objective=total`：夹卸总次数最少，并列时取登梯次数更少；
  - `objective=ladder`：登梯板位的夹卸次数最少，并列时取总次数更少。
- 排不出（如某未干板只有目标夹能夹、夹具可夹板位串成死锁腾不出手）返回
  `409` 并给中文原因，不落单据。

### 2A.2 精确最优算法（`app/clamp_solver.py`）

状态 = 每把夹具当前板位（`-1` 表示空闲）的元组。每个动作是“某夹夹上某可夹板位”
或“某夹从板位卸下”，单位代价；在“每步后未干板全覆盖”的可行状态空间内做
**Dijkstra（字典序双代价：总次数、登梯次数）**，因此对所选目标是精确最优而非启发式。
目标夹具在搜索中保持原位，找到“卸下它之后未干板仍全覆盖”的最优终态后，
把“卸目标夹”作为最后一步拼回。夹具 ≤ 8、每把可夹板位 ≤ 2，状态空间很小。

### 2A.3 接口一览

| 方法 | 路径 | 作用 |
|---|---|---|
| `POST` | `/api/jobs/{job_id}/clamp-orders` | 建还夹单，返回逐步清单与两项次数（同工单已有 open 单则 409） |
| `GET` | `/api/clamp-orders/{order_id}` | 查还夹单：清单、已完成/剩余动作、当前状态 |
| `GET` | `/api/jobs/{job_id}/clamp-orders` | 列出该工单全部还夹单（含 returned/aborted） |
| `POST` | `/api/clamp-orders/{order_id}/actions` | 按序回报一步；重报 duplicate 只记一次；末步回报才 returned |
| `POST` | `/api/clamp-orders/{order_id}/abort` | 中止：保留已回报夹位，旧单置 aborted 不能再推进 |
| `POST` | `/api/clamp-orders/{order_id}/reopen` | 按中止单保留的实际夹位重排新单（可改目标/出单目标/登记） |

规范请求体（也是 `/docs` 与 `/api/demo/examples` 的示例）：

```json
{
  "wet_positions": [0, 1, 2, 3],
  "ladder_positions": [1],
  "target_clamp_id": "C1",
  "objective": "total",
  "clamps": [
    {"clamp_id": "C1", "compatible": [0], "position": 0},
    {"clamp_id": "C2", "compatible": [0, 2], "position": 2},
    {"clamp_id": "C4", "compatible": [0, 1], "position": 1},
    {"clamp_id": "C6", "compatible": [2, 3], "position": 3},
    {"clamp_id": "C5", "compatible": [1], "position": null},
    {"clamp_id": "C7", "compatible": [3], "position": null}
  ]
}
```

该现场两目标会产生真实分歧：`total` → **4 次 / 登梯 2 次**（经登梯短链），
`ladder` → **6 次 / 登梯 0 次**（绕开登梯位）。字段同样接受中文键名
（`未干板位 / 登梯板位 / 目标夹具 / 出单目标 / 夹具编号 / 可夹板位 / 当前板位`）。

### 2A.4 回报、中止与重开语义

- **按序回报**：只接受 `next_step_no` 对应的序号，乱序返回 409 并提示应报第几步；
- **幂等**：同序号重报返回 `decision:duplicate`，`clamp_order_actions` 上有
  `UNIQUE(order_id, idem_key)`，并发重报也只入账一次；
- **末步才归还**：最后一步（卸目标夹）回报前单据始终 `open`，回报成功才置
  `returned`；归还后再回报返回 409；
- **中止**：`abort` 保留全部已完成动作对应的实际夹位，旧单 `aborted` 且不能再推进；
- **重开**：从旧单的夹具登记出发，顺序重放已完成动作还原“当前实际夹位”，
  以此为新初始现场重新 Dijkstra 求解；已部分完成的单据重开后清单会变短
  （实测 6 步单做 3 步后中止，重开只剩 3 步）。

## 3. 启动方式

### 3.1 Docker Compose（交付主线）

```bash
# 在 /workspace（含 docker-compose.yml 的目录）
docker compose up --build
# 浏览器打开 http://localhost:8000/docs
```

- 服务监听 `0.0.0.0:8000`，宿主映射 `8000:8000`；
- 健康检查 `GET /health`（Compose 与 Dockerfile 均带 healthcheck）；
- SQLite 存于命名卷 `booth-panel-data`（容器内 `/data/booth.db`）；
- 停止：`docker compose down`（加 `-v` 才会删数据卷）。

### 3.2 本地直接运行（已用于本机实测）

```bash
python3 -m pip install -r requirements.txt   # fastapi/uvicorn/pydantic
BOOTH_DB_PATH=/tmp/booth.db python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

### 3.3 /docs 演示脚本

打开 `http://localhost:8000/docs`：

1. `POST /api/jobs` → Try it out → 请求体选示例 **“留旧板-零揭板”**
   （`DEMO_KEEP_ALL`）→ Execute，得到 `job_id` 与 `min_removals: 0` 的铺法；
2. 对 `POST /api/jobs/{job_id}/reports` 分别报
   `{"position":0,"board_id":"O1","orientation":"a_left","reporter":"左端工人"}`
   与 `{"position":2,"board_id":"O3","orientation":"a_left","reporter":"右端工人"}`
   （两个请求可在浏览器两个标签/用脚本同时发）；
3. 观察两次都 `accepted`，响应里 `job.fixed_placements` 与
   `remaining_plan`（仅剩板位 1 的 O2）；
4. 再报板位 1 的 `O2`，整排 `all_reported=true`、`current_plan.min_removals=0`；
5. 试一个会抬高揭板数的提议：同单报板位 0 的新板 `DUP=(1,2)`
   （需用 `GET /api/demo/examples` 里 `GATE` 同款带 DUP 的载荷建单），
   会收到 `409` 与“最少揭板数将变为 1，高于原 0”的原因，
   而 `GET /api/jobs/{id}` 显示固定记录仍为空。

命令行等价演示：

```bash
bash scripts/demo_curl.sh                      # curl 两端并报
python3 scripts/integration_check.py           # 37 项排板端到端核对
python3 scripts/concurrency_stress.py          # 10 路同位并发冲击
python3 tests/test_solver.py                   # 排板求解器 + 700 组暴力 oracle

bash scripts/demo_clamp_curl.sh                # 还夹：换夹/幂等/中止/重开
python3 scripts/clamp_integration_check.py     # 40 项还夹端到端核对
python3 tests/test_clamp_solver.py             # 还夹求解器 + 400 组双目标暴力 oracle
```

## 4. 实测结果（交付前已执行）

> 本沙箱为 Linux + Python 3.11.2，**没有 docker 二进制与 dockerd**，
> 也无系统 pip/venv；我把 `requirements.txt` 中锁定的同一组依赖
> （fastapi 0.165.2 / pydantic 2.14.4 / uvicorn 0.55.0）装入隔离目录
> `/tmp/pylibs`，用 uvicorn 直接运行最终代码完成了全部实测；
> Compose/YAML 与 Dockerfile 结构用 PyYAML 解析与指令核对通过。
> 原始输出见 `docs/*.log`。

1. **求解器正确性**（`docs/solver-tests.log`，退出码 0）：
   10 组测试、29 条断言全部 PASS；覆盖全留（C*=0）、原位掉头（C*=1）、
   移位+换掉计数（C*=2）、不可揭冲突、接缝断裂、板数不足、固定锁升降成本、
   朝向别名；并用暴力枚举对 **400 组无锁随机实例 + 300 组随机固定锁实例**
   做最优值 oracle 对比，**700/700 一致**，返回铺法的合法性与成本核算全部一致。
2. **端到端业务场景**（`docs/e2e-final.log`）：
   `python3 scripts/integration_check.py` → **37/37 PASS，退出码 0**。
   关键结果：
   - 留旧板单 `DEMO_KEEP_ALL`：`original_min_removals=0`，铺法恰为
     O1/O2/O3 原位正向，3 块旧板全部 `kept`，两道接缝纹样 `2/3` 相同；
   - **两端并报**：板位 0（左端工人 O1）与板位 2（右端工人 O3）经
     屏障同时发出，**均 HTTP 200 `accepted`**；固定记录带报告人；
     受理后 `remaining_plan` 精确只剩板位 1 的 O2；当前最优仍为 C*=0；
     补报 O2 后 `all_reported=true`；重复同报返回 `duplicate` 且固定仍 3 条；
   - **同板位竞争**：N=1、X/Y 两块同纹样板，两请求抢板位 0 →
     恰一个 200 accepted、一个 409 rejected（本次 Y 先受理、X 被退），
     固定表仅 1 条，审计 accepted/rejected 各 1；
   - **入账把关**：用与旧 O1 同纹样的新板 DUP 报板位 0，链仍可通但旧 O1
     被换掉使最优揭板数 0→1 → **409 退回**，原因写明
     “高于本单原最优最少揭板数 0”；`fixed_placements` 始终为空，
     rejected 审计保留；`/check` 试算 `would_accept=false` 且不写流水；
     破坏首端纹样（O3 报位 0）与把不可揭 O2 错报到位 0 均被 409 并给出具体原因；
   - **无解**：`DEMO_INFEASIBLE`（中间纹样 2≠3）建单即 `infeasible`，
     原因含接缝不通；存单可读回；对其报板返回扁平 409；
   - **中文键名/别名**：中文载荷建单成功；旧板 `中O3` 原朝向“掉头”，
     求解器给出 C*=1 的原位掉头铺法且原因含“掉头”；
   - `/docs` 为 Swagger UI、`/openapi.json` 含全部 6 个路径、
     404/422（坏朝向、11 块板超上限、旧板坏朝向）均返回清晰中文错误。
3. **curl 两端并报**（`docs/demo-curl.log`）：用 shell `&`+`wait` 真并发，
   左右两端均 `HTTP 200`，中间补报后最终固定三条、`all_reported=True`、
   `current_min_removals=0`。
4. **10 路并发冲击**（`docs/concurrency-stress.log`）：10 个请求（5×X/5×Y）
   屏障齐发抢同一板位 → HTTP 分布 `{409:5, 200:5}`，决策分布
   `accepted:1 / duplicate:4 / rejected:5`，**无任何 5xx**，
   最终固定恰 1 条、审计恰 10 条。
5. **SQLite 持久化**（`docs/persistence-final.log`）：E2E 完成后
   `kill` 掉 uvicorn 进程，用同一 `final.db` 重新启动，
   `--check-persistence` 5 项核对全部 PASS：3 条固定+流水、竞争单
   1 固定/2 流水、把关单 0 固定/3 退回流水、无解单状态原因、中文单结果均在。
6. **还夹求解器正确性**（`python3 tests/test_clamp_solver.py`，退出码 0）：
   8 组测试覆盖基本换夹、两目标真实分歧（4 次/登梯 2 vs 6 次/登梯 0）、
   同总次数 tie-break、目标夹在登梯位、静态不可保与动态死锁两类无解、
   登记校验；并用暴力 BFS 对 **400 组随机实例做双目标 oracle 对比，全部一致**，
   返回清单经独立复验（动作合法、每步未干板全覆盖、目标最后一步才归还）。
7. **还夹端到端**（`docs/clamp-e2e.log`）：
   `python3 scripts/clamp_integration_check.py` → **40/40 PASS，退出码 0**。
   关键结果：
   - `total` 单 4 次/登梯 2、`ladder` 单 6 次/登梯 0，清单末步均为卸目标夹，
     每步附 `wet_coverage` 快照且未干板全程有夹；
   - 乱序回报 409 并提示应报第 1 步；逐步回报在末步前始终 `open`、末步才
     `returned`；每步重报均 `duplicate` 且流水不重复；归还后再回报 409；
   - 同一工单重复建单 409；目标夹具空闲、夹具超 8、可夹板位超 2 均 422 中文原因；
     未干板只有目标夹能夹排不出，409 且原因含“排不出”；
   - 中止保留已回报夹位、旧单不能再推进、重复中止 409；重开生成新 `open` 单并可改
     `total/ladder`；工单列表同时含 returned/aborted/open；未知工单/还夹单 404。
8. **还夹并发安全**（`docs/clamp-concurrency.log`）：8 路屏障齐发回报同一步
   → 恰 1 个 accepted、7 个 duplicate，流水仅 1 条；上一张归还后 6 路并发建单
   → 恰 1 张 200、5 张 409，在办 open 单始终只有 1 张，无 5xx。
9. **还夹持久化与中止重开**（`docs/clamp-persistence.log`、
   `docs/clamp-abort-reopen.log`）：新进程指向同一 SQLite 文件后，
   returned/aborted/open 状态、原因、已完成序号与动作流水均保留；
   有在办单时重开被 409，中止后重开成功。部分回报（6 步单做 3 步）后中止，
   重开按实际夹位重排出 **3 步** 新单并能正常归还。
10. **交付物核对**：`python3 -m py_compile` 覆盖 `app/`、`scripts/`、`tests/`
    全部通过；`docker-compose.yml` 通过 YAML 解析与端口/卷/环境/健康检查断言；
    `Dockerfile` 关键指令（3.11-slim、requirements 先装、COPY app、EXPOSE 8000、
    uvicorn CMD、healthcheck）核对无误。

## 5. 待补事项 / 已知限制

1. **容器实跑待在有 Docker 的环境复核**：本交付沙箱无 Docker 守护进程，
   未实际执行 `docker compose up --build`；应用本身已用锁定依赖经 uvicorn
   完整实测。建议在目标环境执行：
   ```bash
   docker compose up --build -d
   docker compose ps            # healthcheck 应为 healthy
   python3 scripts/integration_check.py   # 若在宿主机跑，默认打 127.0.0.1:8000
   docker compose logs --tail=100
   ```
   （若在容器网络内跑脚本，用 `BASE_URL=http://localhost:8000` 或把脚本放入容器。）
2. `/docs` 的 Swagger UI 静态资源默认从 jsDelivr CDN 加载；纯离线内网
   演示可改为挂载本地 `swagger-ui-dist` 或直接使用 `/redoc`（同样依赖 CDN）。
3. 面向题面规模（单排、≤10 板、单店/单展台）采用单容器 + SQLite + 进程锁
   足够且最易交付；若未来多实例/多门店并发写入，建议迁移 PostgreSQL 并把
   入账临界区改为数据库行锁/乐观并发。
4. 当前无鉴权与多租户、无工单删除/更正接口——这与题面“固定记录不可被退回
   提议改动”一致；若业务需要纠错，应新增带审计的“更正/撤单”流程，
   而不是直接改 `fixed_placements`。
5. 测试以零依赖标准库脚本 + 可直接运行的求解器测试为主，未引入 pytest；
   如需纳入 CI，可加 `pytest` 与 `httpx` 的 TestClient 用例
   （`scripts/integration_check.py` 与 `scripts/clamp_integration_check.py`
   已是完整黑盒回归）。
6. 纹样号按字符串归一比较（数字与数字串等价）；若业务上纹样号是带前导零
   的编码（如 `"01"` 与 `1` 需区分），应在 `canon_pattern` 中改为保留原始字面值。
7. 还夹规划假设板位号在工单 `positions` 范围内、夹具可夹板位登记稳定；
   “同板双夹”仅作为换夹瞬态允许，单据不会输出长期双夹的终态。若现场允许一把夹具
   同时夹多块板、或板位在作业中临时增减，需要扩展状态编码与登记模型。
8. 还夹求解器面向题面规模（≤8 把夹具、每把 ≤2 个可夹板位）做 Dijkstra 精确搜索；
   若未来放宽夹具/板位上限导致状态空间膨胀，可改用 A*（以“未接替的未干板数”为启发）
   或按连通分量分治，当前规模下无需引入。
