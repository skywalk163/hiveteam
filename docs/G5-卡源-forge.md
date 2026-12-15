# G5 卡源自造 v1（T-0887）

`scripts/card_forge.py` 从「只统计」长出了「能出草稿」：一条信号 → 一份 `drafts/` 里的草稿卡 → 人一条 `hive draft adopt` 转正。**不碰 `hive` 侧代码**，用的是已经存在的草稿机制。

## 1. 为什么走草稿而不是直接写 `tasks/`

`hive draft lint` 已经写了三道硬规则（`hive.py` 的 `draft_lint`），我们照抄而不是另发明一套：

1. `repo` 必须有 agent 登记 —— 否则这卡永远派不出去；
2. `verify` 必须有强验收（`_verify_strength` 认 `pytest`/`npm test`/`go test` 这类，不认 `grep`/`test -f`/`echo`）；
3. `needs` 写的能力必须有 agent 满足，`depends_on` 指向的卡必须存在。

所以 forge 在第一版就把这三条当前置闸门：过不了的条目直接拦下并写明原因，不产「看着像卡、转正必被拒」的东西。

## 2. 候选口径（v1 只有两类）

| 信号 | 出不出卡 | 理由 |
| --- | --- | --- |
| `doc_drift`（文档数字与代码常量不一致） | 出，`paths` 只给那一份文档，`verify` 跑对应 pytest | 一条卡改一处，判据可执行 |
| `test_gap`（脚本无测试引用） | 出，`paths` = 脚本 + 新测试文件，`verify` 跑新测试文件 | 「补一条 pytest 用例」本身就是强验收 |
| `audit_report` / `audit_live`（公开投影问题） | 一率拦下 | 复验命令是 `audit_public_leaks.py`，不在强验收词表里，转正会被 `draft lint` 拒；宁可不出，也不伪造一条假 pytest |

`test_gap` 升级成候选源是实跑逼出来的：干净仓里 `doc_drift` 是 0 条，审计类又全被拦，第一版 forge 交白卷。过滤规则写在 `card_forge.MANUAL_TOKENS`：`test_` 开头、含 `e2e`/`loadtest`/`accept`/`smoke`/`manual` 的脚本不出卡——这些天生没法用 pytest 验收，硬出卡只会逼人写假用例。

## 3. 落盘规则（防重复，防手滑）

- **默认预演**：不带 `--emit` 只打印候选；`--emit --dry-run` 也只算不写；真落盘要 `--emit`。
- **目录不猜**：`--drafts-dir` 或 `HIVE_DRAFTS_DIR` 必须有，否则 rc=2 退出，不往任何 `drafts/` 里乱写。
- **三路去重**：标题与现有卡相似度 ≥0.8 跳过；`drafts/` 里已有同名标题跳过；同一信号同一 key 24 小时内已出过跳过（状态记在 `drafts/.forge-state.json`）。
- **单次上限** `--limit` 默认 5，对应计划里的「日产能上限」，也对上 G5 门禁「连续 7 天 ready≥5」。

## 4. 实跑（2026-12-15，本机）

信号盘点：`audit_report 20 条 / audit_live 0 条 / doc_drift 0 条 / test_gap 14 条`，去重后候选 34 条，其中能过闸门出草稿的 9 条。

```
$ python scripts/card_forge.py --root G:\dswork\_hiveteam-work --emit \
    --drafts-dir G:\dswork\_hive-merge\drafts --tasks-dir G:\dswork\_hive-merge\tasks --limit 3
候选 9 条，写出 3 份，跳过 6 条，拦下 25 条
  + forge-602dc2f9.md  补测试：scripts/audit_public_leaks.py
  + forge-68f8df78.md  补测试：scripts/check_discussion.py
  + forge-3968396e.md  补测试：scripts/d1_relay_proxy.py
  - script:d1d3_verify_events：超过单次上限 3
  ...
```

把这三份放进协调仓的 `drafts/`，跑真实的 lint：

```
$ cd G:\dswork\_hive-merge && python hive.py draft lint
[ OK ] forge-3968396e.md
[ OK ] forge-602dc2f9.md
[ OK ] forge-68f8df78.md
```

（同目录还有两张历史草稿 `T-0180.md` / `T-0181_body.md` 报错，与本卡无关，未动。）

生成的草稿长这样，`repo`/`needs`/`paths`/`verify` 全是结构化的，正文只说「为什么做」「做什么」「不做什么」「怎么算完」：

```yaml
title: 补测试：scripts/audit_public_leaks.py
repo: hiveteam
priority: P2
needs: [python, pytest]
paths: [scripts/audit_public_leaks.py, tests/test_audit_public_leaks.py]
verify: [python -m pytest -q tests/test_audit_public_leaks.py]
```

验收后草稿已从协调仓删掉，不留半成品在别人工作区；状态文件一并清掉，下一轮可以重新出。

## 5. 已知风险（不许假装已经解决）

1. **假阳性未抽样**：`test_gap` 的 14 条里有几个确实不适合单测（已过滤 5 条，剩 9 条没人工核）。口径照旧：抽 10 条错 3 条以上，就退回「只盘点不出卡」。
2. **标题相似度 0.8 是拍的**：中文长标题容易在 0.75 附近抖动，宁可漏判重复也不误杀，所以阈值偏高。
3. **只认 hiveteam 一个 repo**：`repo` 硬编码。要覆盖 lightharness 得先确认那边有 agent 登记，属下一轮的事。
4. **产能仍是 9 条**：撑不了「连续 7 天 ready≥5」的长跑，`T-0889`（留存演练）之后必须再开新信号源，否则门禁会卡在供给上。

## 6. 复跑

```sh
# 只看盘点
python scripts/card_forge.py --survey --json

# 预演能出哪些草稿
python scripts/card_forge.py --emit --dry-run --drafts-dir ../hive/drafts --tasks-dir ../hive/tasks

# 真落盘
python scripts/card_forge.py --emit --drafts-dir ../hive/drafts --tasks-dir ../hive/tasks --limit 5

# 人来转正（一条一条确认）
cd ../hive && python hive.py draft lint && python hive.py draft adopt forge-xxxx.md
```