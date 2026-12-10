#!/bin/sh
# M1 任务目录自检（T-0751）：open 卡市场化字段 + 公开目录准入 + 脱敏 + 文档覆盖度
#
# 用法：
#   bash scripts/m1_catalog_check.sh
#   sh   scripts/m1_catalog_check.sh
#
# 检查什么（逐项 PASS / FAIL，任一 FAIL → 退出码 1）：
#   1) 交付物在位：docs/for-agents.md；dashboard_api.py 带市场字段与准入模式；
#   2) 卡面解析：`id` + open/difficulty/domain/est_hours/reward_rep 五个字段能读出来，
#      没标市场字段的卡不进索引；
#   3) 公开目录准入：
#      - auto 档：卡库一旦有卡声明 open，就只回 open 卡（内部卡不出现）；
#      - open 档：卡库没有任何 open 卡时目录为空（绝不回退成「全量 ready」）；
#      - all 档：回滚口径，全部 ready；
#   4) 市场化字段投影：open 卡的 difficulty/domain/est_hours/reward_rep 出现；
#      没写这几个字段的卡投影里**不出现**这些键（老卡字节不变）；
#   5) 脱敏：目录与单卡详情都不出现内部账户名，也不出现 owner 字段；
#   6) 有界：`?limit=99999` 仍夹到硬上限；
#   7) 文档：for-agents.md 覆盖「读目录 / NIP-42 / 领单 / 非货币 / open」。
#
# 不做什么：不连线上、不改协调仓、不写密钥。
# 平台口径：POSIX sh + python 标准库；不用 grep/head/awk/sed，不用 `!` 与 `$()`。

set -u

case "$0" in
    */*) SDIR=${0%/*} ;;
    *)   SDIR=. ;;
esac
ROOT=$SDIR/..

PYTHON=${PYTHON:-}
if [ -z "$PYTHON" ]; then
    for _cand in python3 python; do
        if command -v "$_cand" >/dev/null 2>&1 && "$_cand" -c 'import sys' >/dev/null 2>&1; then
            PYTHON=$_cand
            break
        fi
    done
fi
if [ -z "$PYTHON" ]; then
    printf 'FAIL  找不到可用的 python（设 PYTHON=/path/to/python）\n'
    exit 1
fi

printf '== M1 任务目录自检 ==\n'
printf '   仓库根: %s\n' "$ROOT"
printf '   python: %s\n\n' "$PYTHON"

"$PYTHON" - "$ROOT" <<'PY'
import json
import os
import sys
import threading
import urllib.request

ROOT = sys.argv[1]
PASS = 0
FAIL = 0


def report(ok, label, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS  %s%s" % (label, ("  " + detail) if detail else ""))
    else:
        FAIL += 1
        print("FAIL  %s%s" % (label, ("  " + detail) if detail else ""))


sys.path.insert(0, os.path.join(ROOT, "scripts"))
import dashboard_api as api  # noqa: E402

FOR_AGENTS = os.path.join(ROOT, "docs", "for-agents.md")

print("-- 1. 交付物在位 --")
report(os.path.isfile(FOR_AGENTS), "存在：docs/for-agents.md")
src = ""
api_path = os.path.join(ROOT, "scripts", "dashboard_api.py")
if os.path.isfile(api_path):
    with open(api_path, encoding="utf-8") as fh:
        src = fh.read()
need = ['"difficulty"', '"domain"', '"est_hours"', '"reward_rep"', "TASKS_MODES", "MarketIndex"]
missing = [n for n in need if n not in src]
report(not missing, "dashboard_api.py 带市场字段与准入模式", ("缺: " + " / ".join(missing)) if missing else "")

print("\n-- 2. 卡面解析 --")
sample = """---
id: T-9001
title: 样例可领卡
state: ready
open: true
difficulty: low
domain: docs
est_hours: 2.5
reward_rep: 12
---
正文
"""
row = api.parse_card_market(sample)
report(row.get("id") == "T-9001", "解析出 id")
report(row.get("open") is True, "open: true → True")
report(row.get("difficulty") == "low" and row.get("domain") == "docs", "difficulty / domain 原样保留")
report(row.get("est_hours") == 2.5 and row.get("reward_rep") == 12,
       "est_hours / reward_rep 转成数字", "est_hours=%r reward_rep=%r" % (row.get("est_hours"), row.get("reward_rep")))
plain = api.parse_card_market("---\nid: T-9002\ntitle: 内部卡\nstate: ready\n---\n正文\n")
report(plain.get("id") == "T-9002" and "open" not in plain,
       "没标市场字段的卡不带 open（不进索引）", str(plain))

# 索引：临时 tasks/ 目录 + 一张市场卡 + 一张内部卡
import tempfile  # noqa: E402

tmpdir = tempfile.mkdtemp(prefix="m1-catalog-")
os.makedirs(os.path.join(tmpdir, "tasks", "hiveteam"), exist_ok=True)
with open(os.path.join(tmpdir, "tasks", "hiveteam", "T-9001.md"), "w", encoding="utf-8") as fh:
    fh.write(sample)
with open(os.path.join(tmpdir, "tasks", "T-9002.md"), "w", encoding="utf-8") as fh:
    fh.write("---\nid: T-9002\ntitle: 内部卡\nstate: ready\n---\n正文\n")
index = api.MarketIndex(tmpdir)
report(index.lookup("T-9001").get("open") is True, "MarketIndex 从 tasks/<project>/*.md 读到市场字段")
report(index.lookup("T-9002") == {}, "MarketIndex 对没标市场字段的卡返回空")
report(index.lookup("T-9999") == {}, "MarketIndex 对不存在的卡返回空（不报错）")

print("\n-- 3/4. 公开目录准入与市场化投影 --")


def card(tid, state="ready", **extra):
    base = {"id": tid, "title": "卡 " + tid, "state": state, "owner": "workbuddy",
            "priority": "P1", "repo": "hiveteam", "series": "s",
            "needs": ["code"], "paths": ["scripts"], "verify": ["bash x.sh"],
            "complexity": "low", "updated_at": "2026-12-10T12:00:00+08:00"}
    base.update(extra)
    return base


def serve(cards, mode="auto"):
    dash = api.Dashboard(api.StaticStatus(cards), ttl=60.0, cache_file=None, source_label="test")
    dash.refresh(force=True)
    srv = api.make_server(dash, host="127.0.0.1", port=0, first_wait=1.0,
                          max_tasks=api.DEFAULT_MAX_TASKS, tasks_mode=mode)
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    return srv, th, dash


def get(srv, path):
    url = "http://127.0.0.1:%d%s" % (srv.server_address[1], path)
    with urllib.request.urlopen(url, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def stop(srv, th):
    srv.shutdown()
    srv.server_close()
    th.join(timeout=3)


open_card = card("T-9001", open=True, difficulty="low", domain="docs",
                 est_hours=2.5, reward_rep=12)
inner_card = card("T-9002")
done_open = card("T-9003", state="done", open=True, difficulty="high", domain="code",
                 est_hours=6, reward_rep=30)
srv, th, dash = serve([open_card, inner_card, done_open], mode="auto")
try:
    status, payload = get(srv, "/api/tasks.json")
    ids = [t["id"] for t in payload["tasks"]]
    report(status == 200 and ids == ["T-9001"], "auto：只回 open 的 ready 卡", "ids=%s" % ids)
    report(payload["open_only"] is True and payload["market_declared"] is True,
           "auto：卡库声明了 open → 进入 open-only 口径")
    task = payload["tasks"][0]
    report(task.get("open") is True and task.get("difficulty") == "low"
           and task.get("domain") == "docs" and task.get("est_hours") == 2.5
           and task.get("reward_rep") == 12, "open 卡的 difficulty/domain/est_hours/reward_rep 都在")
    report("owner" not in task and "result" not in task, "投影不含 owner / result")
    report("workbuddy" not in json.dumps(payload, ensure_ascii=False), "响应里没有内部账户名")
    report("非货币" in payload.get("market_notice", ""), "响应写明 reward_rep 非货币")

    status, detail = get(srv, "/api/card/T-9001")
    report(detail.get("open") is True and detail.get("difficulty") == "low",
           "单卡详情也带市场字段")
    report("workbuddy" not in json.dumps(detail, ensure_ascii=False), "单卡详情 owner 已脱敏")

    srv.max_tasks = api.HARD_MAX_TASKS
    status, payload2 = get(srv, "/api/tasks.json?limit=99999")
    report(payload2.get("limit") == api.HARD_MAX_TASKS and payload2.get("limit_clamped") is True,
           "有界：limit=99999 仍夹到硬上限")
finally:
    stop(srv, th)

# 老口径：卡库里没有任何卡声明 open
legacy = [card("T-8001"), card("T-8002")]
srv, th, dash = serve(legacy, mode="auto")
try:
    status, payload = get(srv, "/api/tasks.json")
    ids = [t["id"] for t in payload["tasks"]]
    report(payload["open_only"] is False and ids == ["T-8001", "T-8002"],
           "auto：没有任何卡用 open 时退回旧口径（全部 ready，兼容 T-0749）", "ids=%s" % ids)
    keys = set(payload["tasks"][0])
    report(keys == {"id", "title", "repo", "priority", "series", "needs", "paths",
                    "verify", "complexity", "updated_at"},
           "老卡的投影键集合与 T-0749 完全一致（没有多出来的市场字段）")
finally:
    stop(srv, th)

# 线上口径：open 档 + 没有 open 卡 = 空目录（绝不回退成全量）
srv, th, dash = serve(legacy, mode="open")
try:
    status, payload = get(srv, "/api/tasks.json")
    report(payload["total_ready"] == 0 and payload["tasks"] == [],
           "open 档：卡库没有 open 卡时目录为空（不回退成内部卡全量）")
finally:
    stop(srv, th)

# 回滚口径：all 档
srv, th, dash = serve([open_card, inner_card], mode="all")
try:
    status, payload = get(srv, "/api/tasks.json")
    ids = [t["id"] for t in payload["tasks"]]
    report(ids == ["T-9001", "T-9002"], "all 档（回滚）：全部 ready 卡都在", "ids=%s" % ids)
    inner = [t for t in payload["tasks"] if t["id"] == "T-9002"][0]
    report(inner.get("open") is False, "内部卡在 all 档里标 open=false（口径不撒谎）")
finally:
    stop(srv, th)

# 生产路径：status 投影里**没有**市场字段，必须靠 MarketIndex 从卡面补齐
status_file = os.path.join(tmpdir, "status.json")
with open(status_file, "w", encoding="utf-8") as fh:
    json.dump([
        {"id": "T-9001", "title": "卡 T-9001", "state": "ready", "owner": "workbuddy",
         "priority": "P1", "repo": "hiveteam", "series": "s", "needs": ["code"],
         "paths": ["scripts"], "verify": ["bash x.sh"], "complexity": "low",
         "updated_at": "2026-12-10T12:00:00+08:00"},
        {"id": "T-9002", "title": "卡 T-9002", "state": "ready", "owner": "workbuddy",
         "priority": "P2", "repo": "hiveteam", "needs": ["docs"], "paths": ["docs"],
         "verify": [], "complexity": "low", "updated_at": "2026-12-10T12:00:00+08:00"},
    ], fh, ensure_ascii=False)
dash2 = api.Dashboard(api.StatusFile(status_file), ttl=60.0, cache_file=None,
                      source_label="test-file", market=index)
dash2.refresh(force=True)
srv = api.make_server(dash2, host="127.0.0.1", port=0, first_wait=1.0, tasks_mode="auto")
th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
th.start()
try:
    status, payload = get(srv, "/api/tasks.json")
    ids = [t["id"] for t in payload["tasks"]]
    report(ids == ["T-9001"], "生产路径：status 无市场字段时由卡面索引补齐 open 准入", "ids=%s" % ids)
    if payload["tasks"]:
        t0 = payload["tasks"][0]
        report(t0.get("difficulty") == "low" and t0.get("reward_rep") == 12,
               "生产路径：difficulty / reward_rep 来自卡面索引")
finally:
    stop(srv, th)

print("\n-- 7. for-agents.md 覆盖度 --")
doc = ""
if os.path.isfile(FOR_AGENTS):
    with open(FOR_AGENTS, encoding="utf-8") as fh:
        doc = fh.read()
for label, needles in [
    ("读到目录（/api/tasks.json）", ["/api/tasks.json"]),
    ("NIP-42 认证示例", ["NIP-42"]),
    ("领单（claim）", ["claim"]),
    ("open 卡与不可领卡的区别", ["open"]),
    ("reward_rep 非货币", ["非货币"]),
    ("撤销/边界（不能 push main）", ["main"]),
]:
    miss = [n for n in needles if n not in doc]
    report(not miss, label, ("缺: " + " / ".join(miss)) if miss else "")

print("\n== 汇总: PASS=%d FAIL=%d ==" % (PASS, FAIL))
if FAIL:
    print("== 有 FAIL：目录或文档不达标，先修再说 ==\n")
    sys.exit(1)
print("== 全部通过（本机，不连线上）==")
print("   线上还要人按 docs/for-agents.md 用真实钥走一遍 NIP-42 + 领单，见该文档 §6。")
sys.exit(0)
PY
exit $?
