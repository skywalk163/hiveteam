#!/bin/sh
# T-0762：证据复现入口（逻辑在 replay_verify.py，这里只做参数透传）。
#
# 用法：
#   sh scripts/replay_verify.sh <task_ref> [--repo .] [--evidence path]
#
# 退出码：0 一致；1 有差异或被篡改；2 用法/证据缺失。
set -u
case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
exec python "$SDIR/replay_verify.py" "$@"
