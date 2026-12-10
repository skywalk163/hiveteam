#!/bin/sh
# P4 认证档位静态一致性检查（T-0722）
#
# 用法：
#   sh scripts/p4_auth_check.sh
#   bash scripts/p4_auth_check.sh        # 卡面判据用的就是这条
#   P4_ROOT=/path/to/repo sh scripts/p4_auth_check.sh
#   P4_ENV_FILE=deploy/.env.hardened.example bash scripts/p4_auth_check.sh
#                                       # M0：校验收紧档模板（T-0748）
#
# 检查什么（逐项 PASS / FAIL，任一 FAIL → 退出码 1）：
#   1) deploy/.env.example 里四个认证键都在，且都有取值；
#   2) BUZZ_AUTH_PROFILE 取值只能是 demo / hardened；
#   3) .env.example 的开关取值与它声明的档位自洽（不许混档）；
#   4) deploy/compose.yml 显式透传三个开关，且兜底值等于 demo 档；
#   5) deploy/auth-profiles.md 里提到的每个认证键都在 .env.example 存在（防"文档写了、模板没有"），
#      且每个开关在档位表里 demo / hardened 两个取值都写出来了；
#   6) docs/p4-认证档位.md 存在，且带人工验证清单标记；
#   7) 安全卫生：模板里没有真实口令 / 没有 nsec 明文。
#
# **不做什么**（刻意不做，别在这里加）：
#   - 不连线上 relay、不改线上 .env、不重启容器；
#   - 不读任何密钥值；
#   - 不证明"收紧后演示仍正常"——那是人工步骤，见 docs/p4-认证档位.md §3。
#
# 纯 POSIX sh：不用 bash 专有语法，不依赖 GNU 扩展（Git Bash / dash / FreeBSD sh 均可跑）。

set -u

ROOT=${P4_ROOT:-}
if [ -z "$ROOT" ]; then
    ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd) || exit 2
fi

# 默认查 demo 模板；M0 收紧档用 P4_ENV_FILE 指向 hardened 模板。
# 绝对路径原样用，相对路径按仓库根解析。
P4_ENV_FILE=${P4_ENV_FILE:-deploy/.env.example}
case "$P4_ENV_FILE" in
    /*) ENV_FILE=$P4_ENV_FILE ;;
    *)  ENV_FILE=$ROOT/$P4_ENV_FILE ;;
esac
COMPOSE="$ROOT/deploy/compose.yml"
PROFILES="$ROOT/deploy/auth-profiles.md"
MANUAL="$ROOT/docs/p4-认证档位.md"

PASS_N=0
FAIL_N=0

pass() { printf 'PASS  %s\n' "$*"; PASS_N=$((PASS_N + 1)); }
fail() { printf 'FAIL  %s\n' "$*"; FAIL_N=$((FAIL_N + 1)); }
info() { printf '      %s\n' "$*"; }

printf '== P4 认证档位一致性检查 ==\n'
printf '   仓库根: %s\n' "$ROOT"
printf '   被检模板: %s\n\n' "$ENV_FILE"

# ---- 0. 输入文件存在性 ---------------------------------------------------- #
MISSING=0
for f in "$ENV_FILE" "$COMPOSE" "$PROFILES" "$MANUAL"; do
    if [ ! -f "$f" ]; then
        fail "缺少文件: $f"
        MISSING=1
    fi
done
if [ "$MISSING" -ne 0 ]; then
    printf '\n== 无法继续：输入文件不全 ==\n'
    exit 1
fi
pass "四个输入文件都在（.env.example / compose.yml / auth-profiles.md / p4-认证档位.md）"

# ---- 工具函数 ------------------------------------------------------------- #
# 从 .env 模板里取某个键的值（第一处，去 CR 与尾部空白）；取不到输出空串。
env_value() {
    _line=$(grep -E "^[[:space:]]*$1=" "$ENV_FILE" 2>/dev/null | head -n 1)
    if [ -z "$_line" ]; then
        printf ''
        return 0
    fi
    printf '%s' "$_line" \
        | sed -e "s/^[[:space:]]*$1=//" -e 's/[[:space:]]*$//' \
        | tr -d '\r'
}

# 某键在 .env 模板里是否有一行（即使是空值也算"有这一行"）。
env_has_key() {
    grep -q -E "^[[:space:]]*$1=" "$ENV_FILE" 2>/dev/null
}

# 期望值表：档位 → 开关 → 取值
expect_value() {
    case "$1:$2" in
        demo:BUZZ_REQUIRE_AUTH_TOKEN)       printf 'false' ;;
        demo:BUZZ_REQUIRE_RELAY_MEMBERSHIP) printf 'false' ;;
        demo:BUZZ_ALLOW_NIP_OA_AUTH)        printf 'true' ;;
        hardened:BUZZ_REQUIRE_AUTH_TOKEN)       printf 'true' ;;
        hardened:BUZZ_REQUIRE_RELAY_MEMBERSHIP) printf 'true' ;;
        hardened:BUZZ_ALLOW_NIP_OA_AUTH)        printf 'false' ;;
        *) printf '' ;;
    esac
}

SWITCHES="BUZZ_REQUIRE_AUTH_TOKEN BUZZ_REQUIRE_RELAY_MEMBERSHIP BUZZ_ALLOW_NIP_OA_AUTH"

# ---- 1. 认证键是否都在模板里 --------------------------------------------- #
for key in BUZZ_AUTH_PROFILE $SWITCHES; do
    if env_has_key "$key"; then
        pass ".env.example 有 $key（取值: $(env_value "$key")）"
    else
        fail ".env.example 缺 $key —— 模板里没有这个键，部署时无从得知该配什么"
    fi
done

# ---- 2. 档位标记取值合法 ------------------------------------------------- #
PROFILE=$(env_value BUZZ_AUTH_PROFILE)
case "$PROFILE" in
    demo|hardened)
        pass "档位标记 BUZZ_AUTH_PROFILE=$PROFILE（合法取值）" ;;
    '')
        fail "档位标记 BUZZ_AUTH_PROFILE 为空 —— 必须显式写 demo 或 hardened" ;;
    *)
        fail "档位标记 BUZZ_AUTH_PROFILE='$PROFILE' 非法 —— 只能是 demo 或 hardened" ;;
esac

# ---- 3. 档位与开关取值自洽 ----------------------------------------------- #
if [ "$PROFILE" = "demo" ] || [ "$PROFILE" = "hardened" ]; then
    CONSISTENT=1
    for key in $SWITCHES; do
        want=$(expect_value "$PROFILE" "$key")
        got=$(env_value "$key")
        if [ "$got" = "$want" ]; then
            pass "档位自洽: $PROFILE 档下 $key=$got（期望 $want）"
        else
            fail "档位混用: $PROFILE 档下 $key='$got'，应为 '$want' —— 只改了一个开关、没整组切档"
            CONSISTENT=0
        fi
    done
    if [ "$CONSISTENT" -eq 1 ]; then
        info "整组自洽：切档是「四行一起换」，不是单点开关"
    fi
else
    info "档位标记不合法，跳过自洽检查（已在上一条 FAIL 中报出）"
fi

# ---- 4. compose：认证键不得出现在 relay.environment 里 -------------------- #
# 这是**反向**检查，理由是一个真实的坑（本卡踩过）：
#   compose 的 `environment:` 优先级高于 `env_file:`，而 `${VAR:-默认}` 的插值取自
#   project 目录的 `.env` 或 `--env-file`，**不是** `deploy/.env`。所以只要在
#   relay.environment 里写了 `BUZZ_REQUIRE_AUTH_TOKEN: ${BUZZ_REQUIRE_AUTH_TOKEN:-false}`，
#   任何没带 `--env-file deploy/.env` 的 `docker compose up` 都会把 false 覆盖进容器 ——
#   deploy/.env 里整组切到 hardened 也白切。表现就是"以为收紧了、其实还是匿名可读"。
# 正确做法：认证键只在 deploy/.env（env_file）里，compose 里一个字都不写。
RELAY_ENV_BLOCK=$(awk '
    /^  relay:/ { in_relay = 1 }
    in_relay && /^  [a-z]/ && !/^  relay:/ { in_relay = 0 }
    in_relay { print }
' "$COMPOSE" 2>/dev/null)

if [ -z "$RELAY_ENV_BLOCK" ]; then
    fail "compose.yml 里找不到 relay 服务块 —— 文件结构变了？"
else
    COMPOSE_CLEAN=1
    for key in BUZZ_AUTH_PROFILE $SWITCHES; do
        if printf '%s\n' "$RELAY_ENV_BLOCK" | grep -q -E "^[[:space:]]+$key:" 2>/dev/null; then
            fail "compose.yml 的 relay.environment 里出现了 $key —— 它会覆盖 env_file 的 deploy/.env，把收紧档静默改回兜底值"
            COMPOSE_CLEAN=0
        fi
    done
    if [ "$COMPOSE_CLEAN" -eq 1 ]; then
        pass "compose.yml 的 relay.environment 没有重复认证键（唯一来源是 env_file 的 deploy/.env）"
    fi
fi

# 起栈方式：必须有 `--env-file`（否则 compose 从 project 目录的 .env 插值，deploy/.env 不生效）
if grep -q -E -- '--env-file' "$COMPOSE" 2>/dev/null; then
    pass "compose.yml 文档说明了 --env-file 用法"
else
    info "compose.yml 头部未提 --env-file；请确认起栈走 deploy/golive.sh（它自带 --env-file）"
fi

# ---- 5a. 文档提到的每个认证键，模板里都要有 ------------------------------ #
DOC_KEYS=$(grep -o -E 'BUZZ_(REQUIRE|ALLOW)_[A-Z_]+|BUZZ_AUTH_PROFILE' "$PROFILES" 2>/dev/null | sort -u)
if [ -z "$DOC_KEYS" ]; then
    fail "auth-profiles.md 里一个认证键都没提到 —— 档位表丢了？"
else
    for key in $DOC_KEYS; do
        if env_has_key "$key"; then
            pass "文档提到的 $key 在 .env.example 里存在"
        else
            fail "auth-profiles.md 写了 $key，但 .env.example 没有 —— 文档写了、模板没有"
        fi
    done
fi

# ---- 5b. 每个开关在档位表里两个取值都写出来 ------------------------------ #
for key in BUZZ_AUTH_PROFILE $SWITCHES; do
    row=$(grep -E "^\| .$key." "$PROFILES" 2>/dev/null | head -n 1)
    if [ -z "$row" ]; then
        fail "auth-profiles.md 的档位表里没有 $key 这一行 —— 影响面无从查起"
        continue
    fi
    if [ "$key" = "BUZZ_AUTH_PROFILE" ]; then
        case "$row" in
            *demo*) case "$row" in
                        *hardened*) pass "档位表: $key 两档取值都写了" ;;
                        *) fail "档位表: $key 只写了 demo，没写 hardened" ;;
                    esac ;;
            *) fail "档位表: $key 一行里没有 demo" ;;
        esac
    else
        HAS_TRUE=0
        HAS_FALSE=0
        case "$row" in *true*) HAS_TRUE=1 ;; esac
        case "$row" in *false*) HAS_FALSE=1 ;; esac
        if [ "$HAS_TRUE" -eq 1 ] && [ "$HAS_FALSE" -eq 1 ]; then
            pass "档位表: $key 两档取值都写了（demo 与 hardened 各一）"
        else
            fail "档位表: $key 这一行没同时写出 true 与 false —— 两档取值不全"
        fi
    fi
done

# ---- 6. 人工验证清单在、且有标记 ---------------------------------------- #
if grep -q '人工' "$MANUAL" 2>/dev/null; then
    pass "docs/p4-认证档位.md 标明了人工步骤"
else
    fail "docs/p4-认证档位.md 没写清哪些是人工步骤 —— 脚本不许假装能验线上"
fi
for marker in '匿名' '回滚' '未做'; do
    if grep -q "$marker" "$MANUAL" 2>/dev/null; then
        pass "人工清单包含「$marker」相关条目"
    else
        fail "人工清单缺「$marker」相关条目"
    fi
done

# ---- 7. 安全卫生：模板里不许有真实口令 / 私钥 ---------------------------- #
LEAK=0
if grep -q -E 'nsec1[0-9a-z]{20,}' "$ENV_FILE" 2>/dev/null; then
    fail ".env.example 里出现 nsec 明文 —— 模板绝不能带私钥"
    LEAK=1
fi
for key in POSTGRES_PASSWORD REDIS_PASSWORD BUZZ_S3_ACCESS_KEY BUZZ_S3_SECRET_KEY \
           BUZZ_RELAY_PRIVATE_KEY BUZZ_GIT_HOOK_HMAC_SECRET; do
    if env_has_key "$key"; then
        val=$(env_value "$key")
        case "$val" in
            CHANGE_ME*)
                pass "模板占位未泄漏: $key 仍是 CHANGE_ME_*" ;;
            '')
                fail "模板占位为空: $key 没有取值" ;;
            *)
                fail "模板可能含真实口令: $key 不是 CHANGE_ME_* 占位"
                LEAK=1 ;;
        esac
    fi
done
if [ "$LEAK" -eq 0 ]; then
    info "卫生检查通过：无 nsec 明文，口令项均为 CHANGE_ME_* 占位"
fi

# ---- 汇总 ----------------------------------------------------------------- #
printf '\n== 汇总: PASS=%d FAIL=%d ==\n' "$PASS_N" "$FAIL_N"
if [ "$FAIL_N" -ne 0 ]; then
    printf '== 有 FAIL：配置档位不自洽，先修再切档 ==\n'
    printf '   档位定义见 deploy/auth-profiles.md；人工验证见 docs/p4-认证档位.md\n'
    exit 1
fi
printf '== 全部通过 ==\n'
printf '   注意：本脚本只证明「配置写法自洽」，不证明线上已收紧、也不证明演示仍正常。\n'
printf '   那两件事见 docs/p4-认证档位.md §3（人工步骤）。\n'
exit 0
