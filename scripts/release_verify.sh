#!/bin/sh
# 发布自检的 POSIX 入口（Windows 用 scripts/release_verify.py，判据同一套）。
# --selftest 只校验七项检查的声明与目标文件；--run 才真跑。
set -eu
cd "$(dirname "$0")/.."
exec python3 scripts/release_verify.py "${1:---selftest}"
