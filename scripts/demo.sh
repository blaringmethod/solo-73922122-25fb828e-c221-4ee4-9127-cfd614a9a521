#!/usr/bin/env bash
# 端到端演示：出单 -> 确认扣料 -> 出单后扣料 -> 整单退回 -> 无解
# 用法：先启动服务（uvicorn app.main:app --port 8000），再 bash scripts/demo.sh
set -euo pipefail
BASE=${BASE:-http://127.0.0.1:8000}

j() { python3 -m json.tool; }

echo '== 重置演示数据 =='
curl -s -X POST "$BASE/admin/reset" | j

echo '== 出单 =='
ORDER=$(curl -s -X POST "$BASE/orders" -H 'Content-Type: application/json' \
  -d '{"pattern_repeat":50,"offset_cm":15,"first_top":10,"net_lengths":[200,180,160]}')
echo "$ORDER" | j
OID=$(echo "$ORDER" | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')

echo "== 确认单号 $OID =="
curl -s -X POST "$BASE/orders/$OID/confirm" | j
curl -s "$BASE/rolls" | j

echo '== 再出一单，随后制造出单后扣料 =='
ORDER2=$(curl -s -X POST "$BASE/orders" -H 'Content-Type: application/json' \
  -d '{"pattern_repeat":50,"offset_cm":15,"first_top":10,"net_lengths":[120,120]}')
OID2=$(echo "$ORDER2" | python3 -c 'import sys,json;print(json.load(sys.stdin)["order_id"])')
RID=$(echo "$ORDER2" | python3 -c 'import sys,json;print(json.load(sys.stdin)["roll_plans"][0]["roll_id"])')
BPOS=$(curl -s "$BASE/rolls" | python3 -c "import sys,json;print(next(r['break_position'] for r in json.load(sys.stdin) if r['id']==$RID))")
echo "新单 $OID2 使用卷 $RID；外部扣 30cm，断口花位填回原值 $BPOS"
curl -s -X POST "$BASE/rolls/$RID/adjust" -H 'Content-Type: application/json' \
  -d "{\"deduct_cm\":30,\"new_break_position\":$BPOS}" | j

echo "== 确认 $OID2（预期 409 整单退回） =="
curl -s -w '\nHTTP %{http_code}\n' -X POST "$BASE/orders/$OID2/confirm" | j

echo '== 无解算例（预期 422） =='
curl -s -w '\nHTTP %{http_code}\n' -X POST "$BASE/orders" -H 'Content-Type: application/json' \
  -d '{"pattern_repeat":50,"offset_cm":15,"first_top":10,"net_lengths":[1000,1000]}' | j
