#!/usr/bin/env bash
# v2 收口门禁（T-0765）：一条命令跑完全部判据，输出 PASS/FAIL 表与总耗时。
# 用法：bash scripts/p6_gate.sh [--no-pytest]   （--no-pytest 只跑文档/契约类，调试用）
set -u

cd "$(dirname "$0")/.." || exit 2

if [ -n "${HIVE_GATE_TMP:-}" ]; then
  export TMP="$HIVE_GATE_TMP" TEMP="$HIVE_GATE_TMP"
fi

PY="${PYTHON:-python}"
FAILED=0
declare -a NAMES=() RCS=() SECS=()

run_step() {
  local name="$1"; shift
  local started ended rc
  started=$(date +%s)
  printf '\n===== %s =====\n' "$name"
  "$@"
  rc=$?
  ended=$(date +%s)
  NAMES+=("$name"); RCS+=("$rc"); SECS+=("$((ended - started))")
  [ "$rc" -eq 0 ] || FAILED=1
  return 0
}

if [ "${1:-}" != "--no-pytest" ]; then
  run_step "pytest(tests+bridge+client)" "$PY" -m pytest -q tests bridge/tests client/tests
fi
run_step "docs_check" bash scripts/p4_docs_check.sh
run_step "submission_check" bash scripts/p5_submission_check.sh
run_step "auth_check(只读)" bash scripts/p4_auth_check.sh
run_step "validate_contract" "$PY" scripts/validate_contract.py

# 证据路径断言：docs/v2-验收.md 里反引号内的仓库路径必须真实存在
check_evidence_paths() {
  local doc="docs/v2-验收.md" bad=0 total=0 path
  [ -f "$doc" ] || { echo "缺 $doc"; return 1; }
  while IFS= read -r path; do
    case "$path" in
      http*|*"<"*|*"…"*) continue ;;
      */*) ;;                      # 只校验仓库相对路径，裸文件名（如命令里的 p6_gate.sh）跳过
      *) continue ;;
    esac
    total=$((total + 1))
    if [ ! -e "$path" ]; then
      echo "  [MISS] $path"
      bad=$((bad + 1))
    fi
  done < <(grep -o '`[A-Za-z0-9_][A-Za-z0-9_./-]*\.\(py\|sh\|md\|json\|html\)`' "$doc" \
             | tr -d '`' | sort -u)
  echo "  证据路径校验 $total 处，缺失 $bad 处"
  [ "$bad" -eq 0 ]
}
run_step "v2-验收证据路径" check_evidence_paths

printf '\n===== 汇总 =====\n'
printf '%-28s %-6s %s\n' "步骤" "结果" "耗时"
i=0
while [ $i -lt ${#NAMES[@]} ]; do
  if [ "${RCS[$i]}" -eq 0 ]; then verdict=PASS; else verdict=FAIL; fi
  printf '%-28s %-6s %ss\n' "${NAMES[$i]}" "$verdict" "${SECS[$i]}"
  i=$((i + 1))
done

TOTAL=0
for s in "${SECS[@]}"; do TOTAL=$((TOTAL + s)); done
printf '总耗时 %ss；SKIP 计数：真人试测 0 次（见 docs/v2-验收.md 欠账单）\n' "$TOTAL"

if [ "$FAILED" -ne 0 ]; then
  echo "结论：FAIL —— 有步骤未通过，先修再谈收口。"
  exit 1
fi
echo "结论：PASS —— v2 判据全绿，欠账单如实列在 docs/v2-验收.md。"
exit 0
