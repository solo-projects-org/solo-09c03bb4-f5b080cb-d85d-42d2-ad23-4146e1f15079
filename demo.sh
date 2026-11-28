#!/usr/bin/env bash
# 端到端演示：导入三天 CSV -> 登记报表 -> 试封存（含被拒绝场景）-> 封存 -> 查询核对。
# 依赖：curl；默认对接 http://127.0.0.1:8000。
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8000}"
here="$(cd "$(dirname "$0")" && pwd)"
j() { python3 -m json.tool 2>/dev/null || cat; }

echo "== 1. 导入三天结班 CSV =="
for d in 2026-11-20 2026-11-21 2026-11-22; do
  curl -sS -X POST "$BASE/api/imports" -F "day=$d" \
    -F "file=@$here/samples/shift-$d.csv" | j
done

echo "== 2. 重复导入同一天应被 409 拒绝 =="
curl -sS -o /dev/null -w "HTTP %{http_code}\n" -X POST "$BASE/api/imports" \
  -F "day=2026-11-20" -F "file=@$here/samples/shift-2026-11-20.csv"

echo "== 3. 登记两张报表：无筛选 / 只筛布种 F-A =="
curl -sS -X POST "$BASE/api/reports" -H 'Content-Type: application/json' \
  -d '{"name":"全厂三天密度","start_day":"2026-11-20","end_day":"2026-11-22"}' | j
curl -sS -X POST "$BASE/api/reports" -H 'Content-Type: application/json' \
  -d '{"name":"布种FA密度","start_day":"2026-11-20","end_day":"2026-11-22","fabric":"F-A"}' | j

echo "== 4. 对 11-20 试按机台封存：布种报表无法供数，预期 409，明细保留 =="
curl -sS -X POST "$BASE/api/seals" -H 'Content-Type: application/json' \
  -d '{"day":"2026-11-20","dimension":"machine"}' | j

echo "== 5. 改按布种封存 11-20：两张报表都可供数，预期成功 =="
curl -sS -X POST "$BASE/api/seals" -H 'Content-Type: application/json' \
  -d '{"day":"2026-11-20","dimension":"fabric"}' | j

echo "== 6. 封存后再登记带机台筛选、覆盖 11-20 的报表：预期 409 并指出日期 =="
curl -sS -X POST "$BASE/api/reports" -H 'Content-Type: application/json' \
  -d '{"name":"机台M1周报","start_day":"2026-11-20","end_day":"2026-11-22","machine":"M1"}' | j

echo "== 7. 查询全厂报表：11-20 走汇总、其余走明细，不漏不重 =="
rid="$(curl -sS "$BASE/api/reports" | python3 -c 'import sys,json;print([r["id"] for r in json.load(sys.stdin) if r["name"]=="全厂三天密度"][0])')"
curl -sS "$BASE/api/reports/$rid" | j
