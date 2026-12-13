#!/bin/sh
# 仓内七项自检的 POSIX 入口（Windows 用 scripts/repo_selfcheck.py，判据同一套）。
#
# 注意：本脚本检查的是「仓库自身状态」（契约、技能、文档、编译、卫生），
# 不是「线上是不是这版代码」——后者是 scripts/release_verify.sh（部署闸门，T-0807）。
set -eu
cd "$(dirname "$0")/.."
exec python3 scripts/repo_selfcheck.py "${1:---selftest}"
