#!/bin/sh
# G1 门禁：把六张实现卡的判据串成一条可重复的串测（T-0814）。
#
# 口径（写死，不许改）：
#   * 只有「这一段真的绿了」才记 PASS；缺脚本、缺浏览器、缺授权一律记 SKIP，SKIP 不计入 PASS；
#   * 任一段 FAIL 立刻非零退出，并打印「第几段 / 哪条断言 / 怎么复现」；
#   * 段内退出码 3 是各脚本约定的「环境缺失，SKIP」，门禁照抄成 SKIP，不当成绿；
#   * 生产发布校验（release_verify --base <生产>）属人授权动作，本门禁只跑 --selftest，
#     生产项一律记 deploy-pending，不拿本地站结果顶替。
#
# 用法：
#   bash scripts/g1_gate.sh                 # 跑六段
#   bash scripts/g1_gate.sh --only 3,5      # 只跑指定段（调试用，汇总照旧）
#   bash scripts/g1_gate.sh --json out.json # 额外落一份机器可读报告
#   bash scripts/g1_gate.sh --list          # 只列段落定义
#   bash scripts/g1_gate.sh --selftest      # 不碰生产/浏览器，自检脚本本身
#
# 环境变量：PYTHON（默认 python3，需带 pytest）、G1_GATE_ROOT（覆盖仓根，自检用）。
# 退出码：0 = 六段全 PASS；1 = 有 FAIL；2 = 有 SKIP 但没有 FAIL（INCOMPLETE，不是绿）。

set -u

SELF_DIR=$(cd -- "$(dirname -- "$0")" && pwd)
ROOT=${G1_GATE_ROOT:-$(cd -- "$SELF_DIR/.." && pwd)}
PYTHON=${PYTHON:-python3}
RUNDIR=""   # 逐段日志/临时表格放系统临时目录，不往仓里落垃圾

ONLY=""
JSON_OUT=""
SELFTEST=0
LIST=0
VERBOSE=0

usage() {
    cat <<'USAGE'
用法：bash scripts/g1_gate.sh [选项]

  --only 1,3,5   只跑指定段（其余段落记为 NOT-RUN，汇总按实际跑的段算）
  --json <path>  把逐段结果写成 JSON
  --list         打印六段定义（编号|名称|依赖文件|复现命令）
  --selftest     自检：段落齐全、汇总逻辑正确、SKIP 不冒充 PASS（不需要生产和浏览器）
  --verbose      失败之外的段也打印输出尾部
  -h, --help     本帮助

退出码：0 全 PASS；1 有 FAIL；2 有 SKIP（INCOMPLETE）。
USAGE
}

# ---------------- 六段定义（唯一事实源） ----------------

seg_name() {
    case $1 in
        1) echo "全链路离线验证（T-0806 verify_all）" ;;
        2) echo "发布一致性闸门自检（T-0807 release_verify）" ;;
        3) echo "metrics 故障注入（T-0808：缺文件/损坏/滞后不得绿）" ;;
        4) echo "看板可用性 + 结构断言（T-0810 visual_check）" ;;
        5) echo "开发期令牌自检（T-0809 devtoken）" ;;
        6) echo "代理走查（T-0813 首访四步，5 场景 × 3 视口 × 4 步）" ;;
    esac
}

# 依赖文件：不存在即 SKIP（未合入），不是 FAIL
seg_need() {
    case $1 in
        1) echo "scripts/verify_all.sh" ;;
        2) echo "scripts/release_verify.sh" ;;
        3) echo "tests/test_dashboard_metrics.py" ;;
        4) echo "scripts/visual_check.sh" ;;
        5) echo "scripts/devtoken.py" ;;
        6) echo "scripts/walkthrough.sh" ;;
    esac
}

seg_repro() {
    case $1 in
        1) echo "bash scripts/verify_all.sh --offline" ;;
        2) echo "bash scripts/release_verify.sh --selftest" ;;
        3) echo "python3 -m pytest -q tests/test_dashboard_metrics.py" ;;
        4) echo "bash scripts/visual_check.sh --selftest && python3 -m pytest -q tests/test_visual_contract.py" ;;
        5) echo "python3 scripts/devtoken.py --selftest" ;;
        6) echo "bash scripts/walkthrough.sh --against-dashboard" ;;
    esac
}

# 真正执行的命令（带 PYTHON 展开；seg_repro 是给人抄的版本）
seg_cmd() {
    case $1 in
        1) printf '%s' "bash scripts/verify_all.sh --offline" ;;
        2) printf '%s' "bash scripts/release_verify.sh --selftest" ;;
        3) printf '%s' "$PYTHON -m pytest -q tests/test_dashboard_metrics.py" ;;
        4) printf '%s' "bash scripts/visual_check.sh --selftest && $PYTHON -m pytest -q tests/test_visual_contract.py" ;;
        5) printf '%s' "$PYTHON scripts/devtoken.py --selftest" ;;
        6) printf '%s' "bash scripts/walkthrough.sh --against-dashboard" ;;
    esac
}

# ---------------- 汇总逻辑 ----------------

# summarize <状态串...>：打印 PASS / FAIL / INCOMPLETE，并给出退出码
summarize() {
    _p=0; _f=0; _s=0; _n=0
    for _st in "$@"; do
        _n=$((_n + 1))
        case $_st in
            PASS) _p=$((_p + 1)) ;;
            FAIL) _f=$((_f + 1)) ;;
            SKIP) _s=$((_s + 1)) ;;
        esac
    done
    printf '统计：%d 段参与 · PASS %d · FAIL %d · SKIP %d\n' "$_n" "$_p" "$_f" "$_s"
    if [ "$_f" -gt 0 ]; then
        printf '结论：FAIL（有 %d 段红，SKIP 也不能抵）\n' "$_f"
        return 1
    fi
    if [ "$_s" -gt 0 ]; then
        printf '结论：INCOMPLETE（%d 段 SKIP，不计入 PASS；未绿就是未绿）\n' "$_s"
        return 2
    fi
    if [ "$_p" -eq 0 ]; then
        printf '结论：INCOMPLETE（一段都没跑）\n'
        return 2
    fi
    printf '结论：PASS（%d 段全绿）\n' "$_p"
    return 0
}

# 从日志里挑出最能说明「哪条断言红了」的一行
_first_bad() {
    _f=$1
    _line=$(grep -E "^(FAIL|AssertionError|E  +|✗|\[FAIL\])" "$_f" 2>/dev/null | head -n 1)
    if [ -z "$_line" ]; then
        _line=$(grep -E "assert|Traceback|error" "$_f" 2>/dev/null | head -n 1)
    fi
    if [ -z "$_line" ]; then
        _line=$(tail -n 1 "$_f" 2>/dev/null)
    fi
    printf '%s' "${_line:-（日志为空）}" | cut -c1-160
}

# ---------------- 运行一段 ----------------

exec_both() {
    ( cd "$ROOT" && sh -c "$1" )
}

STATUSES=""     # 空格分隔的状态串，供 summarize
ROWS=""         # TSV：id \t name \t status \t code \t secs \t note \t repro
FAILS=""

record() {
    ROWS="$ROWS$1	$2	$3	$4	$5	$6	$7
"
    STATUSES="$STATUSES $3"
}

wanted() {
    [ -z "$ONLY" ] && return 0
    case ",$ONLY," in
        *",$1,"*) return 0 ;;
        *) return 1 ;;
    esac
}

run_one() {
    _id=$1
    _name=$(seg_name "$_id")
    _need=$(seg_need "$_id")
    _repro=$(seg_repro "$_id")

    if ! wanted "$_id"; then
        printf '—  [%d] %s · NOT-RUN（--only 未选中）\n' "$_id" "$_name"
        return 0
    fi

    if [ -n "$_need" ] && [ ! -e "$ROOT/$_need" ]; then
        printf 'SKIP [%d] %s\n     原因：%s 不在本树（对应卡未合入），不计入 PASS\n     复现：%s\n' \
            "$_id" "$_name" "$_need" "$_repro"
        record "$_id" "$_name" SKIP "-" "-" "$_need 不在本树（未合入）" "$_repro"
        return 0
    fi

    _t0=$(date +%s)
    [ -n "$RUNDIR" ] || RUNDIR=$(mktemp -d 2>/dev/null || echo "/tmp/g1-gate-$$")
    _log="$RUNDIR/seg-$_id.log"
    exec_both "$(seg_cmd "$_id")" >"$_log" 2>&1
    _code=$?
    _t1=$(date +%s)
    _secs=$((_t1 - _t0))

    case $_code in
        0) _st=PASS ;;
        3) _st=SKIP ;;
        *) _st=FAIL ;;
    esac

    # 环境类失败（没有 pytest / 没有浏览器）单独指出，别让人以为是产物坏了
    _note=""
    if [ "$_st" = SKIP ]; then
        _note="段内退出码 3 = 环境缺失（照抄 SKIP，不计 PASS）"
    fi
    if [ "$_st" = FAIL ]; then
        if grep -q "No module named pytest" "$_log" 2>/dev/null; then
            _note="环境缺 pytest：用 PYTHON=<带 pytest 的 python3> 重跑"
        fi
    fi

    if [ "$_st" = PASS ]; then
        printf 'PASS [%d] %s（%ss）\n' "$_id" "$_name" "$_secs"
    elif [ "$_st" = SKIP ]; then
        printf 'SKIP [%d] %s（%ss）\n     原因：%s\n     复现：%s\n' "$_id" "$_name" "$_secs" "$_note" "$_repro"
    else
        printf 'FAIL [%d] %s（%ss，退出码 %s）\n' "$_id" "$_name" "$_secs" "$_code"
        _bad_line=$(_first_bad "$_log")
        printf '     卡在：%s\n' "$_bad_line"
        printf '     复现：%s\n' "$_repro"
        printf '     日志：%s\n' "$_log"
        FAILS="$FAILS$_id "
    fi
    if [ "$VERBOSE" = 1 ] && [ "$_st" = PASS ]; then
        tail -n 3 "$_log" 2>/dev/null | sed 's/^/     /'
    fi

    record "$_id" "$_name" "$_st" "$_code" "$_secs" "$_note" "$_repro"
}

# ---------------- JSON 报告 ----------------

write_json() {
    _out=$1
    _rows="$RUNDIR/rows.tsv"
    printf '%s\n' "$ROWS" >"$_rows"
    "$PYTHON" - "$_rows" "$_out" "$OVERALL" "$VERDICT_CODE" "$ROOT" <<'PY' 2>/dev/null || printf '（跳过 JSON：没有可用的 python3）\n'
import datetime, json, sys
rows_path, out, overall, code, root = sys.argv[1:6]
segs = []
with open(rows_path, encoding="utf-8") as fh:
    for line in fh:
        line = line.rstrip("\n")
        if not line.strip():
            continue
        parts = line.split("\t")
        while len(parts) < 7:
            parts.append("")
        sid, name, status, rcode, secs, note, repro = parts[:7]
        segs.append({
            "id": int(sid),
            "name": name,
            "status": status,
            "exit_code": None if rcode in ("-", "") else int(rcode),
            "duration_s": None if secs in ("-", "") else float(secs),
            "note": note,
            "repro": repro,
        })
doc = {
    "gate": "g1",
    "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    "root": root,
    "overall": overall,
    "exit": int(code),
    "segments": segs,
    "rule": "SKIP 不计入 PASS；生产发布项记 deploy-pending",
}
with open(out, "w", encoding="utf-8") as fh:
    json.dump(doc, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
print("JSON 已写入 " + out)
PY
}

# ---------------- 自检 ----------------

selftest() {
    _bad=0
    say() { printf '%s %s\n' "$1" "$2"; }
    ok() { say PASS "$1"; }
    no() { say FAIL "$1"; _bad=$((_bad + 1)); }

    # 1. 六段齐全，且每段都有名称 / 依赖 / 复现命令
    for i in 1 2 3 4 5 6; do
        if [ -z "$(seg_name "$i")" ] || [ -z "$(seg_need "$i")" ] || [ -z "$(seg_repro "$i")" ]; then
            no "段落 $i 定义不全"
        else
            ok "段落 $i 定义齐全：$(seg_name "$i")"
        fi
    done

    # 2. 汇总逻辑：全绿 / 有红 / 有 SKIP / 空
    out=$(summarize PASS PASS PASS PASS PASS PASS); rc=$?
    if [ "$rc" -eq 0 ]; then ok "汇总：六段全 PASS → 退出码 0"; else no "汇总：全 PASS 却退出码 $rc"; fi
    out=$(summarize PASS FAIL PASS); rc=$?
    if [ "$rc" -eq 1 ]; then ok "汇总：有 FAIL → 退出码 1"; else no "汇总：有 FAIL 却退出码 $rc"; fi
    out=$(summarize PASS SKIP PASS); rc=$?
    if [ "$rc" -eq 2 ]; then ok "汇总：只有 SKIP → 退出码 2（INCOMPLETE，不当绿）"; else no "汇总：SKIP 却退出码 $rc"; fi
    out=$(summarize SKIP FAIL); rc=$?
    if [ "$rc" -eq 1 ]; then ok "汇总：SKIP + FAIL → 仍判 FAIL"; else no "汇总：SKIP 盖住了 FAIL"; fi
    out=$(summarize); rc=$?
    if [ "$rc" -eq 2 ]; then ok "汇总：一段都没跑 → INCOMPLETE"; else no "汇总：空输入却退出码 $rc"; fi

    # 3. 真跑一遍假仓：验「缺文件→SKIP」「绿→PASS」「红→FAIL」「退出码 3→SKIP」
    _tmp=$(mktemp -d 2>/dev/null || mktemp -d -t g1gate)
    mkdir -p "$_tmp/scripts" "$_tmp/tests"
    printf '#!/bin/sh\nexit 0\n' >"$_tmp/scripts/verify_all.sh"
    printf '#!/bin/sh\nexit 0\n' >"$_tmp/scripts/release_verify.sh"
    printf 'def test_ok():\n    assert True\n' >"$_tmp/tests/test_dashboard_metrics.py"
    printf '#!/bin/sh\nexit 3\n' >"$_tmp/scripts/visual_check.sh"
    printf 'print("selftest ok")\n' >"$_tmp/scripts/devtoken.py"
    : >"$_tmp/scripts/walkthrough.sh"

    if G1_GATE_ROOT=$_tmp sh "$0" --only 1,2,3 >"$_tmp/out.txt" 2>&1; then
        no "假仓：1/2/3 应因 4/5/6 未跑而 INCOMPLETE，却判了绿"
    else
        if grep -q "PASS \[1\]" "$_tmp/out.txt" && grep -q "INCOMPLETE" "$_tmp/out.txt"; then
            ok "假仓：绿段记 PASS、未跑的段不冒充绿"
        else
            no "假仓：PASS/INCOMPLETE 输出不对"
        fi
    fi

    G1_GATE_ROOT=$_tmp sh "$0" --only 5 >"$_tmp/out5.txt" 2>&1
    if grep -q "PASS \[5\]" "$_tmp/out5.txt"; then
        ok "假仓：脚本退出 0 → 该段记 PASS（整体仍因 --only 记 INCOMPLETE）"
    else
        no "假仓：脚本退出 0 却没记 PASS"
    fi
    if grep -q "INCOMPLETE" "$_tmp/out5.txt"; then
        ok "假仓：--only 子集不冒充整门禁绿"
    else
        no "假仓：--only 子集被判成了绿"
    fi

    printf '#!/bin/sh\necho "assert 1 == 2" >&2\nexit 1\n' >"$_tmp/scripts/release_verify.sh"
    if G1_GATE_ROOT=$_tmp sh "$0" --only 2 >"$_tmp/out2.txt" 2>&1; then
        no "假仓：退出 1 却判了绿"
    else
        if grep -q "FAIL \[2\]" "$_tmp/out2.txt" && grep -q "复现：" "$_tmp/out2.txt"; then
            ok "假仓：红段点名段落并给复现命令"
        else
            no "假仓：红段没点名段落/复现命令"
        fi
    fi

    if G1_GATE_ROOT=$_tmp sh "$0" --only 4 >"$_tmp/out4.txt" 2>&1; then
        no "假仓：退出码 3 被当成 PASS"
    else
        if grep -q "SKIP \[4\]" "$_tmp/out4.txt"; then
            ok "假仓：退出码 3 → SKIP（不计 PASS）"
        else
            no "假仓：退出码 3 没记成 SKIP"
        fi
    fi

    # 缺依赖文件 → SKIP
    rm -f "$_tmp/scripts/devtoken.py"
    if G1_GATE_ROOT=$_tmp sh "$0" --only 5 >"$_tmp/out6.txt" 2>&1; then
        no "假仓：缺依赖文件却判了绿"
    else
        if grep -q "SKIP \[5\]" "$_tmp/out6.txt"; then
            ok "假仓：缺依赖文件 → SKIP"
        else
            no "假仓：缺依赖文件没记 SKIP"
        fi
    fi

    # 4. 走查脚本在，且声明 5 场景 × 3 视口 × 4 步
    if [ -f "$SELF_DIR/walkthrough.sh" ]; then
        if bash "$SELF_DIR/walkthrough.sh" --selftest >"$_tmp/wt.txt" 2>&1; then
            ok "走查脚本自检通过（5 场景 × 3 视口 × 4 步）"
        else
            no "走查脚本自检失败：$(tail -n 2 "$_tmp/wt.txt" | tr '\n' ' ')"
        fi
    else
        no "缺 scripts/walkthrough.sh"
    fi

    rm -rf "$_tmp"

    if [ "$_bad" -gt 0 ]; then
        printf '\n自检失败 %d 处\n' "$_bad"
        return 1
    fi
    printf '\n自检通过：段落定义、汇总逻辑（SKIP≠PASS）、失败归因、走查声明\n'
    return 0
}

# ---------------- 入口 ----------------

while [ "$#" -gt 0 ]; do
    case $1 in
        --only)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { printf '%s\n' '--only 缺少编号' >&2; exit 2; }
            ONLY=$2; shift 2 ;;
        --only=*) ONLY=${1#*=}; shift ;;
        --json)
            [ "$#" -ge 2 ] && [ -n "$2" ] || { printf '%s\n' '--json 缺少路径' >&2; exit 2; }
            JSON_OUT=$2; shift 2 ;;
        --json=*) JSON_OUT=${1#*=}; shift ;;
        --list) LIST=1; shift ;;
        --selftest) SELFTEST=1; shift ;;
        --verbose) VERBOSE=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) printf '未知参数：%s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
done

if [ "$SELFTEST" = 1 ]; then
    selftest
    exit $?
fi

if [ "$LIST" = 1 ]; then
    printf 'id|名称|依赖文件|复现命令\n'
    for i in 1 2 3 4 5 6; do
        printf '%s|%s|%s|%s\n' "$i" "$(seg_name "$i")" "$(seg_need "$i")" "$(seg_repro "$i")"
    done
    exit 0
fi

printf 'G1 门禁 · 六段串测（T-0814）\n'
printf '仓根：%s\n' "$ROOT"
printf 'PYTHON：%s\n' "$PYTHON"
printf '规则：SKIP 不计 PASS；生产发布项记 deploy-pending（未授权不顶替）\n'
printf -- '----\n'

for i in 1 2 3 4 5 6; do
    run_one "$i"
done

printf -- '----\n'
# shellcheck disable=SC2086
summarize $STATUSES
VERDICT_CODE=$?
case $VERDICT_CODE in
    0) OVERALL=PASS ;;
    1) OVERALL=FAIL ;;
    *) OVERALL=INCOMPLETE ;;
esac

# --only 只是调试入口：跑了子集就不能对外说「门禁绿」
if [ -n "$ONLY" ] && [ "$VERDICT_CODE" -eq 0 ]; then
    printf '结论：INCOMPLETE（只跑了第 %s 段，--only 子集全绿不等于整门禁绿）\n' "$ONLY"
    OVERALL=INCOMPLETE
    VERDICT_CODE=2
fi

if [ -n "$FAILS" ]; then
    printf '红段：%s\n' "$FAILS"
    printf '先跑 --only <段号> 单段复现，再按上面的「复现」命令定位。\n'
fi

if [ -n "$JSON_OUT" ]; then
    write_json "$JSON_OUT"
fi

exit "$VERDICT_CODE"
