#!/bin/sh
# P4 密钥轮换演练（T-0723）
#
# 用法：
#   bash scripts/rotate_keys_drill.sh --dry-run              # 默认；只打印步骤，不碰真钥
#   bash scripts/rotate_keys_drill.sh --dry-run --role agent # 只看一把钥
#   bash scripts/rotate_keys_drill.sh --apply --role agent \
#        --key-dir "$HOME/.hiveteam/keys-drill"              # 在演练目录真写一份新钥
#
# 角色：agent / bridge / human（human 的关键步骤是人工，脚本只做备份与生成）。
#
# 纪律（与 D6 / D8 一致）：
#   - **默认 --dry-run 不读、不写、不改任何真实密钥**；只读文件名与权限位。
#   - --apply 才写，且先备份旧钥到 --backup-dir 并打印备份路径；
#     新钥写成 <旧钥>.new，**不覆盖**旧钥，服务不会因本次演练掉身份。
#   - 默认拒绝 --apply 直接写生产目录 $HOME/.hiveteam/keys；真要动生产是另一张卡、
#     人工执行（见 docs/p4-密钥轮换.md §7）。
#   - 任何私钥内容都不打印、不入库；仓库内不留 nsec。
#   - 纯 POSIX sh：不用 bash 数组/local/[[ ]]，不用 awk，不依赖 GNU 扩展。
#
# 退出码：0 = 干跑/演练步骤输出完整且自检通过；1 = 自检失败；2 = 用法错误。

set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 2
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd) || exit 2

MODE=dry
ROLE=all
KEY_DIR=${ROTATE_KEY_DIR:-$HOME/.hiveteam/keys}
BACKUP_DIR=${ROTATE_BACKUP_DIR:-$HOME/.hiveteam/keys-backup}
STAMP=$(date -u '+%Y%m%dT%H%M%SZ')
PROD_KEY_DIR=$HOME/.hiveteam/keys

PYTHON=${PYTHON:-}
if [ -z "$PYTHON" ]; then
    if command -v python3 >/dev/null 2>&1; then
        PYTHON=python3
    elif command -v python >/dev/null 2>&1; then
        PYTHON=python
    else
        PYTHON=python3
    fi
fi

PASS_N=0
FAIL_N=0

usage() {
    cat <<'EOF'
用法: bash scripts/rotate_keys_drill.sh [--dry-run|--apply] [--role R]
                                      [--key-dir DIR] [--backup-dir DIR]

  --dry-run      默认。打印完整步骤、影响面、复验命令与回滚路径，不碰真实密钥。
  --apply        真写入：备份旧钥 -> 生成 <key>.new -> 派生新 pubkey。
                 不覆盖旧钥，不重启服务，不改 .env。
  --role R       agent | bridge | human | all（默认 all）
  --key-dir D    密钥目录（默认 $HOME/.hiveteam/keys；--apply 时不能是生产目录）
  --backup-dir D 备份目录（默认 $HOME/.hiveteam/keys-backup）

退出码: 0 正常；1 自检失败；2 用法错误。
EOF
}

log() { printf '%s\n' "$*"; }
step() { printf '\n[%s] %s\n' "$1" "$2"; }
sub() { printf '      %s\n' "$*"; }
pass() { printf 'PASS  %s\n' "$*"; PASS_N=$((PASS_N + 1)); }
fail() { printf 'FAIL  %s\n' "$*"; FAIL_N=$((FAIL_N + 1)); }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 2; }

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) MODE=dry ;;
        --apply) MODE=apply ;;
        --role)
            [ $# -ge 2 ] || die "--role 缺参数"
            shift
            ROLE=$1
            ;;
        --key-dir)
            [ $# -ge 2 ] || die "--key-dir 缺参数"
            shift
            KEY_DIR=$1
            ;;
        --backup-dir)
            [ $# -ge 2 ] || die "--backup-dir 缺参数"
            shift
            BACKUP_DIR=$1
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            usage
            exit 2
            ;;
    esac
    shift
done

case "$ROLE" in
    agent|bridge|human) ROLES=$ROLE ;;
    all) ROLES="agent bridge human" ;;
    *)
        usage
        exit 2
        ;;
esac

KEY_DIR=${KEY_DIR%/}
BACKUP_DIR=${BACKUP_DIR%/}
PROD_KEY_DIR=${PROD_KEY_DIR%/}

# ---- 安全闸：演练脚本不许直接覆盖生产密钥 -------------------------------- #
if [ "$MODE" = apply ] && [ "$KEY_DIR" = "$PROD_KEY_DIR" ] && [ "${ROTATE_ALLOW_PRODUCTION:-0}" != "1" ]; then
    die "拒绝 --apply 直写生产密钥目录 $PROD_KEY_DIR。
      演练请用: --key-dir \$HOME/.hiveteam/keys-drill
      真实轮换是独立任务卡 + 人工执行（见 docs/p4-密钥轮换.md §7）；
      确需在本机生产目录演练，显式设 ROTATE_ALLOW_PRODUCTION=1（不推荐）。"
fi

if [ "$MODE" = apply ]; then
    mkdir -p "$KEY_DIR" "$BACKUP_DIR" || die "创建目录失败"
    chmod 700 "$KEY_DIR" "$BACKUP_DIR" 2>/dev/null || true
fi

# ---- 工具函数 ------------------------------------------------------------- #
# 旧 pubkey 从 D6 文档 §3 表读取：这是公开标识，不是密钥。
doc_pubkey() {
    _role=$1
    _line=$(grep -E "^\|[[:space:]]*$_role[[:space:]]*\|" \
        "$REPO_ROOT/docs/d6-身份体系.md" 2>/dev/null | sed -n '1p')
    printf '%s' "$_line" | sed -n 's/.*\([0-9a-f]\{64\}\).*/\1/p'
}

# 从私钥文件派生 x-only pubkey（只读文件、不打印内容）。纯标准库，不联网。
derive_pubkey() {
    _file=$1
    PYTHONPATH="$REPO_ROOT/scripts" "$PYTHON" - "$_file" <<'PY'
import sys
import validate_contract as vc

sk = int(open(sys.argv[1], encoding="utf-8").read().strip(), 16) % vc.N_ORDER
print("%064x" % vc.point_mul(sk, vc.G_POINT)[0])
PY
}

# 目录内容快照，用于干跑收尾断言「一个文件都没多」。
snapshot() {
    if [ -d "$1" ]; then
        ls -1 "$1" 2>/dev/null | sort
    else
        printf '<absent>'
    fi
}

KEY_SNAP_BEFORE=$(snapshot "$KEY_DIR")
BACKUP_SNAP_BEFORE=$(snapshot "$BACKUP_DIR")

log '=============================================================='
log ' P4 密钥轮换演练（T-0723）'
log '=============================================================='
if [ "$MODE" = apply ]; then
    log " 模式: --apply（只生成 <key>.new，不覆盖旧钥、不重启服务）"
else
    log " 模式: --dry-run（不读写任何真实密钥）"
fi
log " 仓库: $REPO_ROOT"
log " 密钥目录: $KEY_DIR"
log " 备份目录: $BACKUP_DIR"
log " 角色: $ROLES"
log " 时间戳: $STAMP"

# ---- 每个角色的剧本 ------------------------------------------------------- #
plan_role() {
    _role=$1
    _keyfile="$KEY_DIR/d6-$_role.key"
    _newkey="$_keyfile.new"
    _backup="$BACKUP_DIR/d6-$_role.key.$STAMP.bak"
    _oldpk=$(doc_pubkey "$_role")
    [ -n "$_oldpk" ] || _oldpk='（D6 文档 §3 表未找到，人工核对）'

    log ''
    log '##############################################################'
    log " 角色: $_role"
    log '##############################################################'

    case "$_role" in
        agent)
            log " 身份: agent（认领/交付） 签: card.claimed / card.blocked"
            log " 影响: $_keyfile -> 新钥；bridge 进程（启动时一次性加载三把钥）；"
            log "       relay 频道成员（agent 曾被加入的每个 task-* 频道）；"
            log "       ledger/outbox 里该身份的待发事件；docs/d6-身份体系.md §3"
            log " 时间预算: 5-8 分钟（脚本备份/生成 <1 分钟，其余在 relay 成员与复验）"
            ;;
        bridge)
            log " 身份: bridge（机器事实） 签: card.landed / card.blocked"
            log " 影响: $_keyfile（兼容老 BUZZ_NSEC_FILE）；bridge 服务；"
            log "       作为 admin 的频道成员表；docs/d6-身份体系.md §3"
            log " 时间预算: 4-7 分钟（bridge 是单进程，重启即生效）"
            ;;
        human)
            log " 身份: human（派单/审批/频道管理） 签: card.created / card.approved / 9000-9002"
            log " 影响: $_keyfile；Buzz 客户端登录态；relay owner/NIP-43 成员；"
            log "       **每个私有 task-* 频道的 owner 成员**；docs/d6-身份体系.md §3"
            log " 时间预算: 10-15 分钟（人工登录 + 逐频道补 owner；清单预先列好可压到 10 分钟内）"
            ;;
    esac
    log " 旧 pubkey（公开标识）: $_oldpk"

    # 1. 前置检查
    step 1 '前置检查（只读，不碰密钥内容）'
    if [ -f "$_keyfile" ]; then
        sub "旧钥存在: $_keyfile"
        sub "权限位: $(ls -ld "$_keyfile" 2>/dev/null)"
    else
        sub "旧钥不存在: $_keyfile（按首次生成处理，备份步骤记为「无旧钥可备份」）"
    fi
    sub "key 目录: $(ls -ld "$KEY_DIR" 2>/dev/null || printf '<absent>')"
    sub "备份目录: $(ls -ld "$BACKUP_DIR" 2>/dev/null || printf '<absent>')"
    if [ -n "$(doc_pubkey "$_role")" ]; then
        sub 'D6 文档 §3 表可读到旧 pubkey（公开信息）'
    else
        sub 'D6 文档 §3 表读不到旧 pubkey —— 换钥后必须补表，否则审计对不上人'
    fi

    # 2. 冻结该身份的发布
    step 2 '冻结该身份的发布（人工，先止血再换钥）'
    case "$_role" in
        agent)
            sub 'relay 侧先移除旧 agent pubkey（见步骤 5），agent 即刻无法再认领；'
            sub 'bridge 不需要停，但要接受「旧 outbox 中该身份事件丢弃、不重放」（契约 §4.3）。'
            ;;
        bridge)
            sub '停 bridge：systemctl stop buzz-bridge（或 kill 掉 --watch 进程）'
            sub '确认没有在途投递：pgrep -fl hive_buzz_bridge 应无输出。'
            ;;
        human)
            sub '先暂停派单/审批（不要在换钥窗口发 card.created / card.approved）；'
            sub '人在 Buzz 客户端退出旧登录，但先别登新钥——等新钥生成并登记完成。'
            ;;
    esac

    # 3. 备份旧钥
    step 3 '备份旧钥（自动；--apply 才真做）'
    sub "备份目标: $_backup"
    if [ "$MODE" = apply ]; then
        if [ -f "$_keyfile" ]; then
            cp -p "$_keyfile" "$_backup" || die "备份失败"
            chmod 600 "$_backup" 2>/dev/null || true
            sub "已备份: $_backup"
            sub "恢复用: cp -p \"$_backup\" \"$_keyfile\" && chmod 600 \"$_keyfile\""
        else
            sub '无旧钥可备份（首次生成）'
        fi
    else
        sub "[dry-run] 将执行: cp -p \"$_keyfile\" \"$_backup\" && chmod 600 \"$_backup\""
    fi

    # 4. 生成新钥 + 派生 pubkey
    step 4 '生成新钥并派生 pubkey（自动；不覆盖旧钥）'
    sub "新钥路径: $_newkey（与旧钥并存，服务仍用旧钥）"
    if [ "$MODE" = apply ]; then
        if [ -f "$_newkey" ]; then
            sub "已存在 $_newkey，拒绝覆盖（先人工确认它是不是上一轮残留）"
        else
            ( umask 077; openssl rand -hex 32 > "$_newkey" ) || die "生成新钥失败（需要 openssl）"
            chmod 600 "$_newkey" 2>/dev/null || true
            _newpk=$(derive_pubkey "$_newkey") || die "派生 pubkey 失败"
            sub "新 pubkey: $_newpk"
            sub '新私钥内容不打印、不入库；切生产前用这个 pubkey 去登记成员。'
        fi
    else
        sub "[dry-run] 将执行: (umask 077; openssl rand -hex 32 > \"$_newkey\"); chmod 600 \"$_newkey\""
        sub '[dry-run] 将执行: 纯标准库派生 x-only pubkey（不联网、不打印私钥）'
    fi

    # 5. relay / 频道侧换人
    step 5 'relay 侧：移除旧 pubkey、登记新 pubkey（人工）'
    case "$_role" in
        agent)
            sub '对 agent 曾加入的每个 task-* 频道逐一执行（频道 UUID 先列出来）：'
            sub '  buzz --format json channels list            # 取 uuid + name'
            sub '  buzz --format json channels members --channel <uuid>'
            sub '  buzz channels add-member --channel <uuid> --pubkey <NEW_PK> --role member'
            sub '  buzz channels remove-member --channel <uuid> --pubkey <OLD_PK>'
            sub '若该版 buzz-cli 没有 remove-member：用 owner 钥发 kind:9001（移除成员）事件。'
            sub 'relay 是成员制时（T-0722 hardened 档）：再用 NIP-43 移除旧 pubkey、加入新 pubkey。'
            ;;
        bridge)
            sub 'bridge 是频道 admin，逐个私有频道替换：'
            sub '  buzz channels add-member --channel <uuid> --pubkey <NEW_PK> --role admin'
            sub '  buzz channels remove-member --channel <uuid> --pubkey <OLD_PK>'
            sub 'relay 成员制时同步 NIP-43 成员表。'
            ;;
        human)
            sub '**人钥是 owner，顺序不能反：先加新 owner，再删旧 owner。**'
            sub '  1) 用旧钥（仍是 owner）把新 pubkey 加进每个 task-* 频道为 owner：'
            sub '     buzz channels add-member --channel <uuid> --pubkey <NEW_PK> --role owner'
            sub '  2) 每个频道确认新 owner 生效后，再移除旧 pubkey（9001）。'
            sub '  3) relay 级 owner / NIP-43 成员同步替换；否则收紧档会把自己锁在外面。'
            sub '  4) 在 Buzz 客户端用新钥重新登录（人工，1-2 分钟）。'
            ;;
    esac
    sub '命令以目标机 `buzz --help` 为准；本脚本不代跑，避免误删生产成员。'

    # 6. 配置切换 + 重启
    step 6 '配置切换 + 重启（人工；脚本不写 .env）'
    upper=$(printf '%s' "$_role" | tr '[:lower:]' '[:upper:]')
    sub "把 D6_${upper}_KEY_FILE 指向新钥（bridge.env / deploy/.env / service unit，只写路径不写钥）"
    sub "  D6_${upper}_KEY_FILE=$_newkey"
    case "$_role" in
        bridge|agent)
            sub '重启 bridge 使三把钥重新加载：'
            sub '  sudo systemctl restart buzz-bridge        # systemd 形态（D12）'
            sub '  # cron 兜底形态：kill 旧进程后由每分钟的 pgrep 任务拉起'
            ;;
        human)
            sub '人钥不进 bridge 常驻进程的轮换窗口也要重启 bridge（它启动时加载 human 钥）'
            ;;
    esac

    # 7. 复验
    step 7 '复验三条（缺一条不算换完）'
    sub '① 新钥能认证且能发：'
    sub "  D6_RELAY_WS=wss://<域名> D6_RELAY_TAG=wss://<域名> \\"
    sub "    python3 scripts/d6_publish_check.py \"$_newkey\" $_role --tag hive.drill.$_role"
    sub '  期望 JSON: "nip42_ok": true, "accepted": true'
    sub '② 旧钥被拒（可执行判据，不是口头描述）：'
    sub "  D6_RELAY_WS=wss://<域名> D6_RELAY_TAG=wss://<域名> \\"
    sub "    python3 scripts/d6_publish_check.py \"${_backup}\" $_role --tag hive.drill.$_role"
    sub '  期望退出码非 0，detail 为 blocked:/restricted:/auth rejected'
    sub '  注意：demo 档（匿名可读）下旧钥可能仍能连上 relay，此时「被拒」要看频道成员/业务拒绝；'
    sub '        真正的 relay 级拒绝要先切到 T-0722 的 hardened 档。'
    sub '③ 历史签名事件仍可验（换钥不改变已签事件的验签结果）：'
    sub "  EVENT_JSON=/path/to/event.json python3 - <<'PY'"
    sub '  import json, os, sys'
    sub '  sys.path.insert(0, "scripts")'
    sub '  import validate_contract as vc'
    sub '  ev = json.load(open(os.environ["EVENT_JSON"], encoding="utf-8"))'
    sub '  id_ok = vc.canonical_id(ev) == ev["id"]'
    sub '  sig_ok = vc.bip340_verify(ev["pubkey"], bytes.fromhex(ev["id"]), ev["sig"])'
    sub '  print("id_ok=%s sig_ok=%s pubkey=%s" % (id_ok, sig_ok, ev["pubkey"]))'
    sub '  PY'
    sub '  取换钥前的审计镜像事件（docs/d13-审计镜像.md）；id_ok 与 sig_ok 都必须 True。'
    sub '  任何一条 False：不是「钥换了」，而是事件被动过 —— 停下来查审计链。'

    # 8. 回滚
    step 8 '回滚（任一步失败就退回旧钥）'
    sub "  cp -p \"$_backup\" \"$_keyfile\" && chmod 600 \"$_keyfile\""
    sub '  D6_<ROLE>_KEY_FILE 指回旧钥 -> 重启 bridge -> 频道侧把旧 pubkey 加回、新 pubkey 移除'
    sub '  用①的命令对旧钥复验（应 accepted:true），用②对新钥复验（应被拒）'
    sub '  已由新钥签过的事件无法「反签」，必要时作者本人发 kind:5 撤回（契约 §4.3）'

    log ''
    log " ---- $_role 剧本结束 ----"
}

# ---- apply 时的收尾提示 --------------------------------------------------- #
finish_apply() {
    log ''
    log '=============================================================='
    log ' --apply 完成：只生成了 <key>.new，旧钥仍在使用中。'
    log ' 剩余的人工步骤（步骤 5-8）未执行；真切换是另一张卡。'
    log " 备份目录: $BACKUP_DIR"
    log ' 恢复任何一把：cp -p <备份> <原路径> && chmod 600 <原路径>'
    log '=============================================================='
}

for r in $ROLES; do
    plan_role "$r"
done

if [ "$MODE" = apply ]; then
    finish_apply
fi

# ---- 自动 / 人工分界（干跑记录用） --------------------------------------- #
log ''
log '=============================================================='
log ' 自动 / 人工分界'
log '=============================================================='
log ' 自动（脚本可代跑）  : 步骤 1 只读前置检查、步骤 3 备份旧钥、步骤 4 生成新钥 + 派生 pubkey'
log ' 人工（必须人来做）  : 步骤 2 冻结发布、步骤 5 relay/频道换人、步骤 6 改配置并重启、'
log '                       步骤 7 三条复验、步骤 8 回滚决策'
log ' 自动部分耗时        : 约 1 分钟内（备份 + 生成 + 派生，取决于 openssl）'
log ' 人工部分耗时        : agent 5-8 分钟；bridge 4-7 分钟；human 10-15 分钟（含逐频道补 owner）'
log ' 结论                : 单把 agent/bridge 钥在 10 分钟内可换完；human 钥上限 15 分钟，'
log '                       超标点是「每个私有频道都要补 owner」，需预先列出频道清单。'

# ---- 收尾自检：干跑必须一个文件都没写 ------------------------------------- #
log ''
log '=============================================================='
log ' 收尾自检'
log '=============================================================='

KEY_SNAP_AFTER=$(snapshot "$KEY_DIR")
BACKUP_SNAP_AFTER=$(snapshot "$BACKUP_DIR")

if [ "$MODE" = dry ]; then
    if [ "$KEY_SNAP_BEFORE" = "$KEY_SNAP_AFTER" ]; then
        pass "dry-run 未改变密钥目录内容（$KEY_DIR）"
    else
        fail "dry-run 改变了密钥目录内容 —— 干跑不干净，禁止交付"
    fi
    if [ "$BACKUP_SNAP_BEFORE" = "$BACKUP_SNAP_AFTER" ]; then
        pass "dry-run 未创建任何备份文件（$BACKUP_DIR）"
    else
        fail "dry-run 往备份目录写了文件 —— 干跑不干净，禁止交付"
    fi
    for r in $ROLES; do
        if [ -e "$KEY_DIR/d6-$r.key.new" ]; then
            fail "dry-run 意外留下了 $KEY_DIR/d6-$r.key.new"
        fi
    done
else
    sub 'apply 模式不校验「零写入」（本模式就是来写 .new 的）；请确认旧钥未被覆盖。'
    for r in $ROLES; do
        if [ -f "$KEY_DIR/d6-$r.key" ]; then
            sub "旧钥仍在: $KEY_DIR/d6-$r.key"
        fi
    done
fi

# 私钥卫生：两份交付物里都不许出现 nsec 明文
LEAK=0
for f in "$REPO_ROOT/scripts/rotate_keys_drill.sh" "$REPO_ROOT/docs/p4-密钥轮换.md"; do
    if [ -f "$f" ] && grep -q -E 'nsec1[0-9a-z]{20,}' "$f" 2>/dev/null; then
        fail "交付物里出现 nsec 明文: $f"
        LEAK=1
    fi
done
if [ "$LEAK" -eq 0 ]; then
    pass '交付物无 nsec 明文'
fi

log ''
log "== 汇总: PASS=$PASS_N FAIL=$FAIL_N =="
if [ "$FAIL_N" -ne 0 ]; then
    log '== 有 FAIL：先修脚本/文档，不要提交 =='
    exit 1
fi
if [ "$MODE" = dry ]; then
    log '== 干跑通过：步骤完整，未写入任何密钥 =='
    log '   下一步（真演练）: --apply --key-dir $HOME/.hiveteam/keys-drill'
    log '   完整剧本与复验/回滚: docs/p4-密钥轮换.md'
else
    log '== --apply 通过：新钥已生成，等待人工完成 relay 换人与复验 =='
fi
exit 0
