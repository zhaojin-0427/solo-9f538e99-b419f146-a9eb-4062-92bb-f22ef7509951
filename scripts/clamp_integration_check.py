#!/usr/bin/env python3
"""还夹 API 端到端实测：换夹全流程 + 中止后重开 + 各类拒绝与幂等。

用法（服务已在 BASE_URL 运行，默认 http://127.0.0.1:8000）：
    python3 scripts/clamp_integration_check.py

仅依赖标准库。建议配合 docker compose up 后运行；本地 uvicorn 亦可。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail and not ok else ""))
    return ok


def http(method: str, path: str, body=None, timeout: int = 20):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:400]}


# 一个 4 板位的排板工单（还夹单挂在它下面）
JOB_BODY = {
    "positions": 4,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
        {"board_id": "O1", "pattern_a": 1, "pattern_b": 2,
         "original_position": 0, "original_orientation": "a_left", "removable": True},
        {"board_id": "O2", "pattern_a": 2, "pattern_b": 3,
         "original_position": 1, "original_orientation": "a_left", "removable": False},
        {"board_id": "O3", "pattern_a": 3, "pattern_b": 4,
         "original_position": 2, "original_orientation": "a_left", "removable": True},
        {"board_id": "O4", "pattern_a": 4, "pattern_b": 9,
         "original_position": 3, "original_orientation": "a_left", "removable": True},
    ],
}

# total 与 ladder 会产生分歧的夹具布局（与单测 test_objective_tradeoff 同源）
CLAMP_BODY = {
    "wet_positions": [0, 1, 2, 3],
    "ladder_positions": [1],
    "target_clamp_id": "C1",
    "clamps": [
        {"clamp_id": "C1", "compatible": [0], "position": 0},
        {"clamp_id": "C2", "compatible": [0, 2], "position": 2},
        {"clamp_id": "C4", "compatible": [0, 1], "position": 1},
        {"clamp_id": "C6", "compatible": [2, 3], "position": 3},
        {"clamp_id": "C5", "compatible": [1], "position": None},
        {"clamp_id": "C7", "compatible": [3], "position": None},
    ],
}


def main() -> int:
    # 0) 健康
    st, h = http("GET", "/health")
    record("服务健康", st == 200 and h.get("status") == "ok", str(h))

    # 1) 先建排板工单
    st, job = http("POST", "/api/jobs", JOB_BODY)
    jid = job.get("job_id", "")
    record("建排板工单成功", st == 200 and bool(jid), f"{st} {job.get('reason')}")

    # 2) total 出单：4 次/登梯 2
    body_total = dict(CLAMP_BODY, objective="total")
    st, order = http("POST", f"/api/jobs/{jid}/clamp-orders", body_total)
    oid = order.get("order_id", "")
    record("total 还夹单创建成功", st == 200 and order.get("status") == "open", str(order)[:200])
    record("total 单总次数=4", order.get("total_actions") == 4, str(order.get("total_actions")))
    record("total 单登梯=2", order.get("ladder_actions") == 2, str(order.get("ladder_actions")))
    plan = order.get("order", {}).get("plan", [])
    record("清单最后一步是卸目标夹 C1",
           plan and plan[-1]["action"] == "卸" and plan[-1]["clamp_id"] == "C1",
           str(plan[-1] if plan else None))
    record("清单每步都附未干板覆盖快照",
           all(set(s["wet_coverage"]) == {0, 1, 2, 3} for s in plan), str(plan))

    # 3) 同一工单同时只能一张在办单
    st, conflict = http("POST", f"/api/jobs/{jid}/clamp-orders", body_total)
    record("重复建单被 409 拒绝", st == 409 and conflict.get("accepted") is False, str(conflict)[:200])

    # 4) 乱序回报被拒（先报第 2 步）
    st, bad = http("POST", f"/api/clamp-orders/{oid}/actions", {"step_no": 2})
    record("乱序回报 409 且提示应报第 1 步",
           st == 409 and "第 1 步" in (bad.get("reason") or ""), str(bad)[:200])

    # 5) 逐步回报到倒数第二步，期间验证未归还、重报幂等
    for step_no in range(1, order["total_actions"]):
        st, rep = http("POST", f"/api/clamp-orders/{oid}/actions",
                       {"step_no": step_no, "reporter": "登梯工"})
        ok = st == 200 and rep.get("decision") == "accepted" and rep.get("returned") is False
        record(f"第 {step_no} 步回报受理且尚未归还", ok, str(rep)[:200])
        # 重报同一序号：只记一次
        st2, dup = http("POST", f"/api/clamp-orders/{oid}/actions", {"step_no": step_no})
        record(f"第 {step_no} 步重报幂等 duplicate",
               st2 == 200 and dup.get("decision") == "duplicate", str(dup)[:200])

    st, detail = http("GET", f"/api/clamp-orders/{oid}")
    n_actions = len(detail.get("actions", []))
    record("幂等重报未产生重复流水（动作数=已完成步数）",
           n_actions == order["total_actions"] - 1, f"actions={n_actions}")
    record("末步前单据仍 open", detail.get("status") == "open", detail.get("status"))

    # 6) 最后一步回报后才记为归还
    last = order["total_actions"]
    st, fin = http("POST", f"/api/clamp-orders/{oid}/actions",
                   {"step_no": last, "reporter": "工长"})
    record("末步回报受理", st == 200 and fin.get("decision") == "accepted", str(fin)[:200])
    record("末步后才 returned（归还成立）",
           fin.get("returned") is True and fin.get("status") == "returned", str(fin)[:200])
    st, detail2 = http("GET", f"/api/clamp-orders/{oid}")
    record("归还单剩余步骤为空", detail2.get("remaining_steps") == [], str(detail2.get("remaining_steps")))

    # 7) 已归还单不能再推进
    st, gone = http("POST", f"/api/clamp-orders/{oid}/actions", {"step_no": last})
    record("归还后再回报被 409 拒绝", st == 409 and gone.get("accepted") is False, str(gone)[:200])

    # 8) ladder 出单：6 次/登梯 0（上一张已归还，可再建）
    body_ladder = dict(CLAMP_BODY, objective="ladder")
    st, order_l = http("POST", f"/api/jobs/{jid}/clamp-orders", body_ladder)
    oid_l = order_l.get("order_id", "")
    record("ladder 还夹单创建成功", st == 200, str(order_l)[:200])
    record("ladder 单总次数=6", order_l.get("total_actions") == 6, str(order_l.get("total_actions")))
    record("ladder 单登梯=0", order_l.get("ladder_actions") == 0, str(order_l.get("ladder_actions")))

    # 9) 中止：保留已回报夹位，旧单不能再推进
    st, ab = http("POST", f"/api/clamp-orders/{oid_l}/abort", {"reason": "下一排临时改期"})
    record("中止成功且状态 aborted", st == 200 and ab.get("status") == "aborted", str(ab)[:200])
    record("中止保留已回报夹位（当前无完成步则为空）",
            ab.get("kept_completed_steps") == [], str(ab.get("kept_completed_steps")))
    st, push = http("POST", f"/api/clamp-orders/{oid_l}/actions", {"step_no": 1})
    record("中止后旧单不能再推进(409)", st == 409, str(push)[:200])
    st, ab2 = http("POST", f"/api/clamp-orders/{oid_l}/abort", {})
    record("已中止单重复中止被 409", st == 409, str(ab2)[:200])

    # 10) 重开：按实际夹位（本例未做动作，等同原现场）重新排单
    st, ro = http("POST", f"/api/clamp-orders/{oid_l}/reopen", None)
    oid_new = ro.get("order_id", "")
    record("重开成功且为新 open 单",
           st == 200 and ro.get("status") == "open" and oid_new != oid_l, str(ro)[:200])
    record("重开单沿用原目标与现场，可排出清单",
           ro.get("total_actions") == 6 and ro.get("ladder_actions") == 0,
           f"{ro.get('total_actions')}/{ro.get('ladder_actions')}")

    # 11) 重开时改出单目标为 total
    st, ro2 = http("POST", f"/api/clamp-orders/{oid_new}/abort", {"reason": "改目标重排"})
    record("重开单再中止", st == 200, str(ro2)[:120])
    st, ro3 = http("POST", f"/api/clamp-orders/{oid_new}/reopen", {"objective": "total"})
    record("重开改 total 目标成功",
           st == 200 and ro3.get("objective") == "total"
           and ro3.get("total_actions") == 4, str(ro3)[:200])

    # 12) 排不出的登记：未干板只有目标夹能夹（单独建工单，避开在办单限制）
    st, job_inf = http("POST", "/api/jobs", JOB_BODY)
    jid_inf = job_inf.get("job_id", "")
    record("为排不出场景单独建工单", st == 200 and bool(jid_inf), str(job_inf)[:160])
    infeasible = {
        "wet_positions": [0, 1], "ladder_positions": [],
        "target_clamp_id": "C1",
        "clamps": [
            {"clamp_id": "C1", "compatible": [0], "position": 0},
            {"clamp_id": "C2", "compatible": [1], "position": 1},
        ],
    }
    st, inf = http("POST", f"/api/jobs/{jid_inf}/clamp-orders", infeasible)
    record("排不出返回 409 且有中文原因",
           st == 409 and inf.get("feasible") is False
           and "只有目标夹具 C1 能夹" in (inf.get("reason") or "")
           and "排不出" in (inf.get("reason") or ""),
           str(inf)[:240])

    # 13) 字段非法：目标夹具空闲、夹具超 8、可夹板位超 2（同样用独立工单）
    st, job_bad = http("POST", "/api/jobs", JOB_BODY)
    jid_bad = job_bad.get("job_id", "")
    bad_target = dict(CLAMP_BODY, target_clamp_id="C7")  # C7 在登记里是空闲
    st, b1 = http("POST", f"/api/jobs/{jid_bad}/clamp-orders", bad_target)
    record("目标夹具空闲被 422 拒绝", st == 422 and "空闲" in (b1.get("reason") or ""), str(b1)[:200])
    too_many = {
        "wet_positions": [0], "target_clamp_id": "C0",
        "clamps": [{"clamp_id": f"C{i}", "compatible": [0],
                    "position": 0 if i == 0 else None} for i in range(9)],
    }
    st, b2 = http("POST", f"/api/jobs/{jid_bad}/clamp-orders", too_many)
    record("超过 8 把夹具被 422 拒绝",
           st == 422 and "1..8" in (b2.get("reason") or ""), str(b2)[:200])
    bad_comp = {
        "wet_positions": [0], "target_clamp_id": "C1",
        "clamps": [{"clamp_id": "C1", "compatible": [0, 1, 2], "position": 0}],
    }
    st, b3 = http("POST", f"/api/jobs/{jid_bad}/clamp-orders", bad_comp)
    record("可夹板位超 2 被 422 拒绝",
           st == 422 and "至多登记两个" in (b3.get("reason") or ""), str(b3)[:200])

    # 14) 工单维度列表能看到全部还夹单
    st, lst = http("GET", f"/api/jobs/{jid}/clamp-orders")
    statuses = sorted(o["status"] for o in lst.get("clamp_orders", []))
    record("工单下还夹单列表含 returned/aborted/open",
           st == 200 and "returned" in statuses and "aborted" in statuses
           and "open" in statuses, str(statuses))

    # 15) 不存在的工单/还夹单返回 404
    st, nf1 = http("POST", "/api/jobs/job-nope/clamp-orders", CLAMP_BODY)
    record("未知工单 404", st == 404, str(nf1)[:120])
    st, nf2 = http("GET", "/api/clamp-orders/clamp-nope")
    record("未知还夹单 404", st == 404, str(nf2)[:120])

    failed = [n for n, ok, _ in results if not ok]
    print("\n" + "=" * 64)
    print(f"还夹端到端核对：{len(results) - len(failed)}/{len(results)} 通过")
    if failed:
        print("失败项：")
        for n in failed:
            print("  -", n)
        return 1
    print("还夹端到端场景全部通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
