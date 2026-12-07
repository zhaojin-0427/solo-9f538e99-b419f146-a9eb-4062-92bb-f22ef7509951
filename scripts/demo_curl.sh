#!/usr/bin/env bash
# 两端工人并发报板的 curl 演示（配合 docker compose up 后运行）：
#   bash scripts/demo_curl.sh [BASE_URL]
set -euo pipefail

BASE="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "== 1) 健康检查 =="
curl -sS "$BASE/health"; echo

echo "== 2) 建单：3 板位，O1/O2/O3 三块旧板按原链贴好（O2 不可揭），N9 为干扰新板 =="
CREATE_RESP="$(curl -sS -X POST "$BASE/api/jobs" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{
    "positions": 3,
    "start_pattern": 1,
    "end_pattern": 9,
    "boards": [
      {"board_id": "O1", "pattern_a": 1, "pattern_b": 2, "original_position": 0, "original_orientation": "a_left", "removable": true},
      {"board_id": "O2", "pattern_a": 2, "pattern_b": 3, "original_position": 1, "original_orientation": "a_left", "removable": false},
      {"board_id": "O3", "pattern_a": 3, "pattern_b": 9, "original_position": 2, "original_orientation": "a_left", "removable": true},
      {"board_id": "N9", "pattern_a": 9, "pattern_b": 100}
    ]
  }')"
echo "$CREATE_RESP" | python3 -c 'import sys,json; d=json.load(sys.stdin); print("job_id=",d["job_id"]," status=",d["status"]," 最少揭板数=",d["original_min_removals"])'
JID="$(echo "$CREATE_RESP" | python3 -c 'import sys,json; print(json.load(sys.stdin)["job_id"])')"

echo "== 3) 两端工人同时报板（板位0 O1 / 板位2 O3） =="
curl -sS -o "$TMP_DIR/left.json" -w '左端 HTTP %{http_code}\n' \
  -X POST "$BASE/api/jobs/$JID/reports" -H 'Content-Type: application/json' \
  -d '{"position":0,"board_id":"O1","orientation":"a_left","reporter":"左端工人"}' &
curl -sS -o "$TMP_DIR/right.json" -w '右端 HTTP %{http_code}\n' \
  -X POST "$BASE/api/jobs/$JID/reports" -H 'Content-Type: application/json' \
  -d '{"position":2,"board_id":"O3","orientation":"a_left","reporter":"右端工人"}' &
wait
python3 -c 'import json; [print(side, "->", json.load(open(p)).get("accepted"), json.load(open(p)).get("decision")) for side,p in [("左端","'"$TMP_DIR"'/left.json"),("右端","'"$TMP_DIR"'/right.json")]]'

echo "== 4) 再报中间不可揭旧板 O2 =="
curl -sS -X POST "$BASE/api/jobs/$JID/reports" -H 'Content-Type: application/json' \
  -d '{"position":1,"board_id":"O2","orientation":"a_left","reporter":"中间复核"}' \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print("accepted=",d["accepted"],"decision=",d["decision"],"余下铺法=",[(s["position"],s["board_id"]) for s in d.get("remaining_plan",[])])'

echo "== 5) 查询存单最终状态 =="
curl -sS "$BASE/api/jobs/$JID" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print("fixed:", [(f["position"], f["board_id"], f["orientation"], f.get("reporter")) for f in d["fixed_placements"]])
print("all_reported:", d["all_reported"], " current_min_removals:", d["current_plan"]["min_removals"])
print("Swagger 演示: open", "'"$BASE"'/docs")'
