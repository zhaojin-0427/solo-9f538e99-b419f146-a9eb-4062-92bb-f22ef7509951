#!/usr/bin/env python3
"""并发冲击：对同一板位同时发 N 个报板，验证 SQLite 事务/唯一约束下
不出现 5xx，且最终只有一条固定记录（其余为 accepted-duplicate 或 409 退回）。

用法：python3 scripts/concurrency_stress.py [BASE_URL] [并发数]
仅用标准库。
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
WORKERS = int(sys.argv[2]) if len(sys.argv) > 2 else 10


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE.rstrip("/") + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def main() -> int:
    payload = {
        "positions": 1,
        "start_pattern": 1,
        "end_pattern": 9,
        "boards": [
            {"board_id": "X", "pattern_a": 1, "pattern_b": 9},
            {"board_id": "Y", "pattern_a": 1, "pattern_b": 9},
        ],
    }
    st, job = call("POST", "/api/jobs", payload)
    assert st == 200 and job.get("job_id"), (st, job)
    jid = job["job_id"]
    print(f"建单 {jid}，C*={job['original_min_removals']}，并发 {WORKERS} 路抢板位 0")

    barrier = threading.Barrier(WORKERS)

    def fire(i: int):
        bid = "X" if i % 2 == 0 else "Y"
        barrier.wait()
        return call("POST", f"/api/jobs/{jid}/reports",
                    {"position": 0, "board_id": bid, "orientation": "a_left",
                     "reporter": f"worker-{i}"})

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        out = list(pool.map(fire, range(WORKERS)))

    print("HTTP 状态分布:", dict(Counter(s for s, _ in out)))
    print("决策分布:", dict(Counter(p.get("decision") for _, p in out)))
    server_errors = [(s, p) for s, p in out if s >= 500]

    st, detail = call("GET", f"/api/jobs/{jid}")
    print("最终固定:", [(f["position"], f["board_id"], f["reporter"])
                      for f in detail["fixed_placements"]])
    print("审计状态分布:", dict(Counter(r["status"] for r in detail["reports"])))

    ok = (
        not server_errors
        and detail["fixed_count"] == 1
        and sum(1 for r in detail["reports"] if r["status"] == "accepted") == 1
        and len(detail["reports"]) == WORKERS
    )
    print("并发冲击结果:", "通过 ✅" if ok else "失败 ❌")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
