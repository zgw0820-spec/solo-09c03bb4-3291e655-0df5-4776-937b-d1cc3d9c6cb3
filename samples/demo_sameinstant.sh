#!/bin/sh
# End-to-end demo for the two fixed scenarios:
#   A. same-instant switch-in on both cores: clicking cpu0 / cpu1 must answer
#      for the exact record selected (no cross-core mix-up);
#   B. a re-upload ("换档") on another page: a selection still present in the
#      current evidence (even only as an overlapping patch copy) recomputes
#      live; a deleted or rewritten selection is reported stale (HTTP 409)
#      instead of silently answering with an earlier cut-in.
#
# Usage: ./samples/demo_sameinstant.sh [base_url]
# Requires: curl, python3. Start the stack first:  docker compose up --build -d
set -eu

BASE="${1:-http://localhost:8000}"
HERE="$(cd "$(dirname "$0")" && pwd)"

up() { # capture core start end gaps file
  curl -sS -f -X POST "$BASE/api/captures/$1/segments" \
    -F "core=$2" -F "covered_start=$3" -F "covered_end=$4" -F "gaps=$5" \
    -F "file=@$6;type=text/csv" >/dev/null
}

cap_cutins() { # capture
  curl -sS "$BASE/api/captures/$1/cut-ins?thread=worker&pid=4242"
}
pin_of_core() { # capture core  -> cut_in_id for that core's 5.0 switch-in
  cap_cutins "$1" | python3 -c '
import json, sys
core = sys.argv[1]
for c in json.load(sys.stdin)["cut_ins"]:
    if c["core"] == core and c["ts"] == 5.0:
        print(c["id"]); break
' "$2"
}
wait_pin() { # capture token
  curl -sS -w '\nHTTP %{http_code}\n' \
    "$BASE/api/captures/$1/waits?thread=worker&pid=4242&cut_in_id=$2"
}

echo "=============================================================="
echo "场景 A：两核同一时刻 (5.0s) 切入，点哪条就查哪条"
echo "=============================================================="
up same 0 0 8 "" "$HERE/sameinstant_core0_full.csv"
up same 1 0 8 "" "$HERE/sameinstant_core1_full.csv"

echo "-- 候选列表（注意两条 ts 都是 5.0，各自带独立 id）："
cap_cutins same | python3 -m json.tool

for core in 0 1; do
  token="$(pin_of_core same "$core")"
  echo "-- 选中 cpu $core 的 5.0 切入，按 cut_in_id 精确查询："
  curl -sS "$BASE/api/captures/same/waits?thread=worker&pid=4242&cut_in_id=$token" \
    | python3 -c '
import json, sys
w = json.load(sys.stdin)
print("   target_core=%s end_ts=%s status=%s duration_ms=%s" % (
    w["target_core"], w["end_ts"], w["status"], w["duration_ms"]))
assert w["target_core"] == "'"$core"'" and w["end_ts"] == 5.0
'
done
echo "   -> 两条同刻切入分别落在 cpu0 / cpu1，不再串核。"

echo
echo "-- 手填 ts=5.0（不走候选）仍按旧规则：不晚于该时刻的最近一次切入"
curl -sS "$BASE/api/captures/same/waits?thread=worker&pid=4242&ts=5.0" \
  | python3 -c 'import json,sys; w=json.load(sys.stdin); print("   end_ts=%s target_core=%s (旧规则保持不变)" % (w["end_ts"], w["target_core"]))'

echo
echo "=============================================================="
echo "场景 B：另一页换档（替换 / 补档 / 删除 / 改写）"
echo "=============================================================="
up shift 0 0 8 "" "$HERE/sameinstant_core0_full.csv"
up shift 1 0 8 "" "$HERE/sameinstant_core1_full.csv"
token="$(pin_of_core shift 1)"
echo "-- 初始：cpu1 的 5.0 切入 pin=$token"
curl -sS "$BASE/api/captures/shift/waits?thread=worker&pid=4242&cut_in_id=$token" \
  | python3 -c 'import json,sys; w=json.load(sys.stdin); print("   status=%s target_core=%s duration_ms=%s" % (w["status"], w["target_core"], w["duration_ms"]))'

echo
echo "B1. 整份替换 cpu1 0-8（新档不含 5.0 切入），再补一个重叠补档 4.5-6.0（含同一条记录）"
up shift 1 0 8 "" "$HERE/sameinstant_core1_no_cutin.csv"
up shift 1 4.5 6.0 "" "$HERE/sameinstant_core1_patch_4.5-6.0.csv"
echo "    同一 pin 再查（记录只剩补档副本，仍在当前证据里 -> 用当前证据重算）："
curl -sS "$BASE/api/captures/shift/waits?thread=worker&pid=4242&cut_in_id=$token" \
  | python3 -c 'import json,sys; w=json.load(sys.stdin); print("    status=%s target_core=%s end_ts=%s duration_ms=%s" % (w["status"], w["target_core"], w["end_ts"], w["duration_ms"]))'

echo
echo "B2. 同范围再补一档 4.5-6.0，里面不再有 5.0 切入（该记录从当前证据里消失）"
up shift 1 4.5 6.0 "" "$HERE/sameinstant_core1_patch_empty_4.5-6.0.csv"
echo "    旧 pin 再查（记录已删 -> 409 cut-in-stale，提示重选，绝不回退到更早切入）："
wait_pin shift "$token"

echo
echo "B3. 先整份替换掉 cpu1 全档（原 5.0 行消失），再补一档把同一时刻的切入改写"
up shift2 0 0 8 "" "$HERE/sameinstant_core0_full.csv"
up shift2 1 0 8 "" "$HERE/sameinstant_core1_full.csv"
token2="$(pin_of_core shift2 1)"
up shift2 1 0 8 "" "$HERE/sameinstant_core1_no_cutin.csv"
up shift2 1 4.5 6.0 "" "$HERE/sameinstant_core1_rewrite_4.5-6.0.csv"
echo "    旧 pin 再查（记录被改写 -> 409 cut-in-stale）："
wait_pin shift2 "$token2"
echo
echo "全部场景演示完成。网页端在 409 时会提示“请重新选择”并刷新候选、清掉旧结果。"
