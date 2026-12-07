#!/usr/bin/env python3
"""端到端实测脚本：对已启动的服务跑任务书要求的关键场景。

用法：
    # 服务已在 BASE_URL 运行（默认 http://127.0.0.1:8000）
    python3 scripts/integration_check.py
    # 服务重启后，用同一 STATE_FILE 里的存单做持久化核对：
    python3 scripts/integration_check.py --check-persistence

仅用 Python 标准库。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
STATE_FILE = os.environ.get("STATE_FILE", "/tmp/booth_integration_state.json")

results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail and not ok else ""))
    return ok


def http(method: str, path: str, body=None, timeout: int = 20):
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            if not raw:
                return resp.status, {}
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"_raw": raw[:500]}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw[:500]}
        return exc.code, payload


def wait_health(seconds: int = 30) -> bool:
    import time
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            status, body = http("GET", "/health", timeout=3)
            if status == 200 and body.get("status") == "ok":
                print(f"服务健康：{body}")
                return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def concurrent_reports(specs: list[dict]) -> list[tuple[str, int, dict]]:
    """specs: [{path, body, label}]；用屏障尽量让两个请求同时发出。"""
    barrier = threading.Barrier(len(specs))

    def one(spec):
        barrier.wait()
        status, payload = http("POST", spec["path"], spec["body"])
        return spec.get("label", ""), status, payload

    with ThreadPoolExecutor(max_workers=len(specs)) as pool:
        return list(pool.map(one, specs))


# ---- 场景载荷 -------------------------------------------------------------

KEEP_ALL = {
    "positions": 3,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
        {"board_id": "O1", "pattern_a": 1, "pattern_b": 2,
         "original_position": 0, "original_orientation": "a_left", "removable": True},
        {"board_id": "O2", "pattern_a": 2, "pattern_b": 3,
         "original_position": 1, "original_orientation": "a_left", "removable": False},
        {"board_id": "O3", "pattern_a": 3, "pattern_b": 9,
         "original_position": 2, "original_orientation": "a_left", "removable": True},
        {"board_id": "N9", "pattern_a": 9, "pattern_b": 100},
    ],
}

# 用于“提议局部可行但会抬高最少揭板数 -> 退回”的场景
GATE_JOB = {
    "positions": 3,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
        {"board_id": "O1", "pattern_a": 1, "pattern_b": 2,
         "original_position": 0, "original_orientation": "a_left", "removable": True},
        {"board_id": "O2", "pattern_a": 2, "pattern_b": 3,
         "original_position": 1, "original_orientation": "a_left", "removable": False},
        {"board_id": "O3", "pattern_a": 3, "pattern_b": 9,
         "original_position": 2, "original_orientation": "a_left", "removable": True},
        # 与旧板 O1 两端纹样完全相同的新板：用它顶替会导致 O1 被换掉（+1 揭板）
        {"board_id": "DUP", "pattern_a": 1, "pattern_b": 2},
    ],
}

RACE_JOB = {
    "positions": 1,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
        {"board_id": "X", "pattern_a": 1, "pattern_b": 9},
        {"board_id": "Y", "pattern_a": 1, "pattern_b": 9},
    ],
}

INFEASIBLE_JOB = {
    "positions": 2,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
        {"board_id": "A", "pattern_a": 1, "pattern_b": 2},
        {"board_id": "B", "pattern_a": 3, "pattern_b": 9},
    ],
}

CHINESE_JOB = {
    "板位数": 3, "首接纹样号": 1, "尾接纹样号": 9,
    "boards": [
        {"板号": "中O1", "两端纹样": [1, 2], "原板位": 0, "朝向": "正向", "能否揭下": True},
        {"板号": "中O2", "两端纹样": [2, 3], "原板位": 1, "朝向": "正向", "能否揭下": False},
        {"板号": "中O3", "两端纹样": [3, 9], "原板位": 2, "朝向": "掉头", "能否揭下": True},
    ],
}
# 注意：中文场景里 中O3 原朝向填“掉头”，而链要求正向 -> 最优应原地掉头，C*=1


def run_main_checks() -> int:
    if not wait_health():
        print("服务未就绪，终止。请先启动服务（docker compose up 或 uvicorn）。")
        return 2

    # 0) /docs 与 openapi（/docs 是 HTML，直接取原文检查）
    try:
        with urllib.request.urlopen(BASE + "/docs", timeout=5) as resp:
            docs_html = resp.read().decode("utf-8", "replace")
            docs_ok = resp.status == 200 and "swagger" in docs_html.lower()
    except Exception as exc:
        docs_ok = False
        docs_html = str(exc)
    record("/docs 可访问且为 Swagger UI", docs_ok, docs_html[:200])
    status, spec = http("GET", "/openapi.json")
    record("/openapi.json 暴露接口", status == 200 and "/api/jobs" in spec.get("paths", {}),
           f"status={status}")

    state: dict[str, str] = {}

    # 1) 留旧板建单：C*=0，三块旧板全部原位原向保留
    status, job_a = http("POST", "/api/jobs", KEEP_ALL)
    record("建单 KEEP_ALL 返回 200", status == 200, f"status={status} body={job_a}")
    jid_a = job_a.get("job_id", "")
    state["job_keep"] = jid_a
    record("KEEP_ALL 可行且最少揭板=0",
           job_a.get("status") == "feasible" and job_a.get("original_min_removals") == 0,
           f"status={job_a.get('status')} c*={job_a.get('original_min_removals')} "
           f"reason={job_a.get('reason')}")
    plan = job_a.get("plan", [])
    expect = [(0, "O1", "a_left"), (1, "O2", "a_left"), (2, "O3", "a_left")]
    got = [(s["position"], s["board_id"], s["orientation"]) for s in plan]
    record("最优铺法为 O1/O2/O3 原位正向 + N9 不用", got == expect, f"got={got}")
    record("旧板保留计数=3", job_a.get("removal_summary", {}).get("kept_old_count") == 3,
           str(job_a.get("removal_summary")))
    record("接缝纹样全部相同", len(job_a.get("seams", [])) == 2
           and all(s["pattern"] == {"0": "2", "1": "3"}.get(str(s["between_positions"][0]))
                   for s in job_a.get("seams", [])),
           str(job_a.get("seams")))

    # 2) 两端工人同时报两端板（板位0 O1 / 板位2 O3）
    results_conc = concurrent_reports([
        {"path": f"/api/jobs/{jid_a}/reports",
         "body": {"position": 0, "board_id": "O1", "orientation": "a_left",
                  "reporter": "左端工人"}, "label": "左端-板位0-O1"},
        {"path": f"/api/jobs/{jid_a}/reports",
         "body": {"position": 2, "board_id": "O3", "orientation": "a_left",
                  "reporter": "右端工人"}, "label": "右端-板位2-O3"},
    ])
    print("  并发并报结果：")
    for label, st, payload in results_conc:
        print(f"    - {label}: HTTP {st} accepted={payload.get('accepted')} "
              f"decision={payload.get('decision')} reason={payload.get('reason')}")
    both_accepted = all(st == 200 and p.get("accepted") is True for _l, st, p in results_conc)
    record("两端并报：两个请求均受理(200 accepted)", both_accepted,
           json.dumps([(l, s, p.get("reason")) for l, s, p in results_conc], ensure_ascii=False))

    status, detail_a = http("GET", f"/api/jobs/{jid_a}")
    fixed = {(f["position"], f["board_id"], f["orientation"]) for f in detail_a.get("fixed_placements", [])}
    record("两端固定记录均落库（位0 O1、位2 O3）",
           (0, "O1", "a_left") in fixed and (2, "O3", "a_left") in fixed, str(sorted(fixed)))
    record("固定记录带报告人",
           {f["position"]: f.get("reporter") for f in detail_a["fixed_placements"]}.get(0) == "左端工人"
           and {f["position"]: f.get("reporter") for f in detail_a["fixed_placements"]}.get(2) == "右端工人",
           str(detail_a.get("fixed_placements")))
    rem = detail_a["current_plan"].get("remaining_plan", [])
    record("受理后给出余下铺法（只剩板位1 O2）",
           [(s["position"], s["board_id"]) for s in rem] == [(1, "O2")], str(rem))
    record("当前最优揭板数仍为原 C*=0",
           detail_a["current_plan"].get("min_removals") == 0,
           str(detail_a["current_plan"].get("min_removals")))

    # 3) 中间板报入，整排报完
    status, mid = http("POST", f"/api/jobs/{jid_a}/reports",
                       {"position": 1, "board_id": "O2", "orientation": "a_left",
                        "reporter": "中间复核"})
    record("中间 O2 报入受理", status == 200 and mid.get("accepted") is True,
           f"status={status} {mid.get('reason')}")
    status, detail_a2 = http("GET", f"/api/jobs/{jid_a}")
    record("整排 3 板全部报完 all_reported=true",
           detail_a2.get("all_reported") is True and detail_a2.get("fixed_count") == 3,
           f"fixed_count={detail_a2.get('fixed_count')}")

    # 幂等：重复报同一板位同一板同一朝向 -> duplicate，不产生第二条固定
    status, dup = http("POST", f"/api/jobs/{jid_a}/reports",
                       {"position": 0, "board_id": "O1", "orientation": "a_left"})
    record("重复同报幂等返回 duplicate", status == 200 and dup.get("decision") == "duplicate",
           f"status={status} decision={dup.get('decision')}")
    status, detail_a3 = http("GET", f"/api/jobs/{jid_a}")
    record("幂等后固定记录仍为 3 条", detail_a3.get("fixed_count") == 3,
           str(detail_a3.get("fixed_count")))

    # 4) 同一板位并发竞争：N=1，X/Y 都能最优铺满，两个请求抢同一板位
    status, job_r = http("POST", "/api/jobs", RACE_JOB)
    jid_r = job_r.get("job_id", "")
    state["job_race"] = jid_r
    record("竞争场景建单 C*=0", job_r.get("original_min_removals") == 0, str(job_r.get("reason")))
    race = concurrent_reports([
        {"path": f"/api/jobs/{jid_r}/reports",
         "body": {"position": 0, "board_id": "X", "orientation": "a_left", "reporter": "甲"},
         "label": "同位竞争-X"},
        {"path": f"/api/jobs/{jid_r}/reports",
         "body": {"position": 0, "board_id": "Y", "orientation": "a_left", "reporter": "乙"},
         "label": "同位竞争-Y"},
    ])
    print("  同板位竞争结果：")
    for label, st, payload in race:
        print(f"    - {label}: HTTP {st} accepted={payload.get('accepted')} "
              f"decision={payload.get('decision')} reason={payload.get('reason')}")
    codes = sorted(st for _l, st, _p in race)
    record("同一位并发：恰好一个 200 受理、一个 409 退回", codes == [200, 409], str(codes))
    status, detail_r = http("GET", f"/api/jobs/{jid_r}")
    race_fixed = detail_r.get("fixed_placements", [])
    record("竞争后该位只有 1 条固定记录（唯一约束+事务）",
           len(race_fixed) == 1 and race_fixed[0]["position"] == 0
           and race_fixed[0]["board_id"] in ("X", "Y"), str(race_fixed))
    report_statuses = [r["status"] for r in detail_r.get("reports", [])]
    record("审计流水含 accepted 与 rejected 各一条",
           sorted(report_statuses) == ["accepted", "rejected"], str(report_statuses))

    # 5) 入账不变量：局部可行但会把 C* 从 0 抬到 1 的提议必须退回，固定记录不变
    status, job_c = http("POST", "/api/jobs", GATE_JOB)
    jid_c = job_c.get("job_id", "")
    state["job_gate"] = jid_c
    record("把关场景建单 C*=0", job_c.get("original_min_removals") == 0, str(job_c.get("reason")))
    status, rej1 = http("POST", f"/api/jobs/{jid_c}/reports",
                        {"position": 0, "board_id": "DUP", "orientation": "a_left",
                         "reporter": "试探工"})
    record("抬高揭板数的提议被退回(409 accepted=false)",
           status == 409 and rej1.get("accepted") is False,
           f"status={status} reason={rej1.get('reason')}")
    record("退回原因说明 C* 与将变为的揭板数",
           "原最优最少揭板数 0" in (rej1.get("reason") or "") and "1" in (rej1.get("reason") or ""),
           rej1.get("reason"))
    status, detail_c = http("GET", f"/api/jobs/{jid_c}")
    record("退回后 fixed_placements 仍为空（不改固定记录）",
           detail_c.get("fixed_count") == 0 and detail_c.get("fixed_placements") == [],
           str(detail_c.get("fixed_placements")))
    reports_c = http("GET", f"/api/jobs/{jid_c}/reports")[1].get("reports", [])
    record("退回提议仍留审计流水(rejected)",
           len(reports_c) == 1 and reports_c[0]["status"] == "rejected", str(reports_c))

    # 5b) 纯试算不落库
    status, check = http("POST", f"/api/jobs/{jid_c}/check",
                         {"position": 0, "board_id": "DUP", "orientation": "a_left"})
    record("/check 试算判定 would_accept=false",
           status == 200 and check.get("would_accept") is False
           and check.get("constrained_min_removals") == 1, str(check))
    reports_c2 = http("GET", f"/api/jobs/{jid_c}/reports")[1].get("reports", [])
    record("/check 不写流水（仍只有 1 条）", len(reports_c2) == 1, f"count={len(reports_c2)}")

    # 5c) 直接破坏首端纹样的提议（O3=(3,9) 报到板位0，左端 3 != 首接 1）
    status, rej2 = http("POST", f"/api/jobs/{jid_c}/reports",
                        {"position": 0, "board_id": "O3", "orientation": "a_left"})
    record("破坏首端纹样的提议被退回并给原因",
           status == 409 and rej2.get("accepted") is False and "纹样" in (rej2.get("reason") or ""),
           f"status={status} reason={rej2.get('reason')}")
    status, detail_c2 = http("GET", f"/api/jobs/{jid_c}")
    record("再次退回后固定记录仍为空", detail_c2.get("fixed_count") == 0,
           str(detail_c2.get("fixed_count")))

    # 5d) 把不可揭旧板 O2 错报到板位 0 -> 退回原因指向其原板位硬约束
    status, rej3 = http("POST", f"/api/jobs/{jid_c}/reports",
                        {"position": 0, "board_id": "O2", "orientation": "a_left"})
    record("不可揭板错位报入被退回并说明原位约束",
           status == 409 and rej3.get("accepted") is False
           and ("板位 1" in (rej3.get("reason") or "") or "不可揭" in (rej3.get("reason") or "")),
           f"status={status} reason={rej3.get('reason')}")
    status, detail_c3 = http("GET", f"/api/jobs/{jid_c}")
    record("三次退回后固定记录仍为空、审计流水为 3 条",
           detail_c3.get("fixed_count") == 0
           and len(http("GET", f"/api/jobs/{jid_c}/reports")[1].get("reports", [])) == 3,
           f"fixed={detail_c3.get('fixed_count')}")

    # 6) 初始无解：说明原因，存单仍在
    status, job_d = http("POST", "/api/jobs", INFEASIBLE_JOB)
    jid_d = job_d.get("job_id", "")
    state["job_infeasible"] = jid_d
    record("无解单返回 infeasible 且有中文原因",
           job_d.get("status") == "infeasible" and bool(job_d.get("reason"))
           and "接缝" in job_d.get("reason"), str(job_d.get("reason")))
    status, got_d = http("GET", f"/api/jobs/{jid_d}")
    record("无解单可从 SQLite 读回", status == 200 and got_d.get("initial_status") == "infeasible",
           f"status={status}")
    status, rep_d = http("POST", f"/api/jobs/{jid_d}/reports",
                         {"position": 0, "board_id": "A", "orientation": "a_left"})
    record("无解单上报板被 409 拒绝并说明", status == 409 and rep_d.get("accepted") is False,
           f"status={status}")

    # 7) 中文键名 + 中文朝向别名
    status, job_e = http("POST", "/api/jobs", CHINESE_JOB)
    jid_e = job_e.get("job_id", "")
    state["job_chinese"] = jid_e
    record("中文键名建单成功", status == 200 and bool(jid_e), f"status={status} body={job_e}")
    # 中O3 原朝向“掉头”，链需要正向 -> C*=1，且铺法把它在原位掉头
    o3 = next((s for s in job_e.get("plan", []) if s["board_id"] == "中O3"), None)
    record("中文朝向“掉头”被识别并按最优掉头处理(C*=1)",
           job_e.get("original_min_removals") == 1 and o3 is not None
           and o3["position"] == 2 and o3["orientation"] == "a_left"
           and "掉头" in (o3.get("removal_reason") or ""),
           f"c*={job_e.get('original_min_removals')} o3={o3}")

    # 8) 列表接口
    status, lst = http("GET", "/api/jobs")
    record("/api/jobs 列出存单", status == 200 and len(lst.get("jobs", [])) >= 5,
           f"count={len(lst.get('jobs', []))}")

    Path(STATE_FILE).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n存单 ID 状态已写入 {STATE_FILE}: {state}")

    failed = [n for n, ok, _ in results if not ok]
    print("\n" + "=" * 64)
    print(f"主流程核对：{len(results) - len(failed)}/{len(results)} 通过")
    if failed:
        print("失败项：")
        for n in failed:
            print("  -", n)
        return 1
    print("端到端场景全部通过 ✅")
    return 0


def run_persistence_check() -> int:
    state = json.loads(Path(STATE_FILE).read_text(encoding="utf-8"))
    print(f"持久化核对，状态文件：{state}")
    ok_all = True

    status, detail = http("GET", f"/api/jobs/{state['job_keep']}")
    ok = (status == 200 and detail.get("fixed_count") == 3
          and detail.get("all_reported") is True
          and len(detail.get("reports", [])) >= 4)  # 2 并报 + 1 中间 + 1 幂等
    record("重启后 KEEP 单 3 条固定与审计流水仍在", ok,
           f"status={status} fixed={detail.get('fixed_count')} reports={len(detail.get('reports', []))}")
    ok_all &= ok

    status, detail = http("GET", f"/api/jobs/{state['job_race']}")
    ok = status == 200 and detail.get("fixed_count") == 1 and len(detail.get("reports", [])) == 2
    record("重启后竞争单固定 1 条、流水 2 条仍在", ok,
           f"fixed={detail.get('fixed_count')} reports={len(detail.get('reports', []))}")
    ok_all &= ok

    status, detail = http("GET", f"/api/jobs/{state['job_gate']}")
    gate_reports = http("GET", f"/api/jobs/{state['job_gate']}/reports")[1].get("reports", [])
    ok = (status == 200 and detail.get("fixed_count") == 0
          and len(gate_reports) == 3 and all(r["status"] == "rejected" for r in gate_reports))
    record("重启后把关单仍无固定、3 条退回流水均在", ok,
           f"fixed={detail.get('fixed_count')} reports={[r['status'] for r in gate_reports]}")
    ok_all &= ok

    status, detail = http("GET", f"/api/jobs/{state['job_infeasible']}")
    ok = status == 200 and detail.get("initial_status") == "infeasible"
    record("重启后无解单状态与原因仍在", ok, f"status={status}")
    ok_all &= ok

    status, detail = http("GET", f"/api/jobs/{state['job_chinese']}")
    ok = status == 200 and detail.get("original_min_removals") == 1
    record("重启后中文单铺法结果仍在", ok, f"status={status}")
    ok_all &= ok

    failed = [n for n, ok, _ in results if not ok]
    print("\n" + "=" * 64)
    if ok_all and not failed:
        print("持久化核对全部通过 ✅（SQLite 存单跨进程重启保留）")
        return 0
    print(f"持久化核对存在失败：{failed}")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-persistence", action="store_true")
    args = parser.parse_args()
    if args.check_persistence:
        return run_persistence_check()
    return run_main_checks()


if __name__ == "__main__":
    raise SystemExit(main())
