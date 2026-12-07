#!/usr/bin/env bash
# 还夹流程 curl 演示（配合 docker compose up 后运行）：
#   bash scripts/demo_clamp_curl.sh [BASE_URL]
# 覆盖：建单(total/ladder 两目标) → 逐步回报/幂等 → 末步才归还 → 中止 → 按实际夹位重开。
set -euo pipefail

BASE="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

pp() { python3 -c 'import sys,json; d=json.load(sys.stdin); print(json.dumps(d,ensure_ascii=False,indent=2))'; }

echo "== 1) 健康检查 =="
curl -sS "$BASE/health"; echo

echo "== 2) 建一个 4 板位排板工单（还夹单挂在它下面） =="
JID="$(curl -sS -X POST "$BASE/api/jobs" -H 'Content-Type: application/json' -d '{
  "positions": 4, "start_pattern": 1, "end_pattern": 9,
  "boards": [
    {"board_id":"O1","pattern_a":1,"pattern_b":2,"original_position":0,"original_orientation":"a_left","removable":true},
    {"board_id":"O2","pattern_a":2,"pattern_b":3,"original_position":1,"original_orientation":"a_left","removable":false},
    {"board_id":"O3","pattern_a":3,"pattern_b":4,"original_position":2,"original_orientation":"a_left","removable":true},
    {"board_id":"O4","pattern_a":4,"pattern_b":9,"original_position":3,"original_orientation":"a_left","removable":true}
  ]}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["job_id"])')"
echo "job_id=$JID"

CLAMP_BODY='{
  "wet_positions":[0,1,2,3], "ladder_positions":[1], "target_clamp_id":"C1", "objective":"total",
  "clamps":[
    {"clamp_id":"C1","compatible":[0],"position":0},
    {"clamp_id":"C2","compatible":[0,2],"position":2},
    {"clamp_id":"C4","compatible":[0,1],"position":1},
    {"clamp_id":"C6","compatible":[2,3],"position":3},
    {"clamp_id":"C5","compatible":[1],"position":null},
    {"clamp_id":"C7","compatible":[3],"position":null}
  ]}'

echo "== 3) 建 total 还夹单（期望 4 次/登梯 2 次，末步卸 C1） =="
curl -sS -X POST "$BASE/api/jobs/$JID/clamp-orders" -H 'Content-Type: application/json' \
  -d "$CLAMP_BODY" | tee "$TMP_DIR/order.json" | pp
OID="$(python3 -c 'import json;print(json.load(open("'"$TMP_DIR"'/order.json"))["order_id"])')"
TOTAL="$(python3 -c 'import json;print(json.load(open("'"$TMP_DIR"'/order.json"))["total_actions"])')"
echo "order_id=$OID total_actions=$TOTAL"

echo "== 4) 逐步回报到倒数第二步；每步再重报一次（重报 duplicate，只记一次） =="
for ((s=1; s<TOTAL; s++)); do
  curl -sS -X POST "$BASE/api/clamp-orders/$OID/actions" -H 'Content-Type: application/json' \
    -d "{\"step_no\":$s,\"reporter\":\"登梯工\"}" \
    | python3 -c 'import sys,json;d=json.load(sys.stdin);print("步",d["completed_action"]["step_no"],d["completed_action"]["action"],d["completed_action"]["clamp_id"],"@",d["completed_action"]["position"],"returned=",d["returned"])'
  curl -sS -X POST "$BASE/api/clamp-orders/$OID/actions" -H 'Content-Type: application/json' \
    -d "{\"step_no\":$s}" \
    | python3 -c 'import sys,json;d=json.load(sys.stdin);print("   重报 ->",d["decision"])'
done

echo "== 5) 最后一步回报后才记为归还 =="
curl -sS -X POST "$BASE/api/clamp-orders/$OID/actions" -H 'Content-Type: application/json' \
  -d "{\"step_no\":$TOTAL,\"reporter\":\"工长\"}" \
  | python3 -c 'import sys,json;d=json.load(sys.stdin);print("status=",d["status"]," returned=",d["returned"])'

echo "== 6) 改 ladder 出单（期望 6 次/登梯 0 次），随后中止 =="
cat > "$TMP_DIR/ladder.json" <<'JSON'
{
  "wet_positions":[0,1,2,3], "ladder_positions":[1], "target_clamp_id":"C1", "objective":"ladder",
  "clamps":[
    {"clamp_id":"C1","compatible":[0],"position":0},
    {"clamp_id":"C2","compatible":[0,2],"position":2},
    {"clamp_id":"C4","compatible":[0,1],"position":1},
    {"clamp_id":"C6","compatible":[2,3],"position":3},
    {"clamp_id":"C5","compatible":[1],"position":null},
    {"clamp_id":"C7","compatible":[3],"position":null}
  ]
}
JSON
OID2="$(curl -sS -X POST "$BASE/api/jobs/$JID/clamp-orders" -H 'Content-Type: application/json' \
  -d @"$TMP_DIR/ladder.json" | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')"
echo "ladder order_id=$OID2"
curl -sS -X POST "$BASE/api/clamp-orders/$OID2/abort" -H 'Content-Type: application/json' \
  -d '{"reason":"演示中止"}' | python3 -c 'import sys,json;d=json.load(sys.stdin);print("中止:",d["status"],"保留步:",d["kept_completed_steps"])'

echo "== 7) 按实际夹位重开（旧单不能再推进，重开得到新 open 单） =="
curl -sS -X POST "$BASE/api/clamp-orders/$OID2/reopen" -H 'Content-Type: application/json' \
  | python3 -c 'import sys,json;d=json.load(sys.stdin);print("新单:",d["order_id"],"总/梯=",d["total_actions"],"/",d["ladder_actions"],"status=",d["status"])'

echo "== 8) 查询该工单下全部还夹单 =="
curl -sS "$BASE/api/jobs/$JID/clamp-orders" \
  | python3 -c 'import sys,json;[print(o["order_id"],o["status"],"总/梯=",o["total_actions"],"/",o["ladder_actions"]) for o in json.load(sys.stdin)["clamp_orders"]]'
