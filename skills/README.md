# 技能注册表

一个技能 = 一个目录：`skills/<name>/SKILL.md`（人读）+ `skills/<name>/skill.json`（机器读）。
**`skill.json` 是唯一权威**，`SKILL.md` 只描述用途与用法，不重复字段值（避免两份漂移）。

## 收录规则（v0：只收内置）

1. 只收本仓内置技能，且**必须经人审核**才能进仓；`owner` 写人，不写邮箱/群名。
2. 不执行技能：这个目录只负责「声明 + 校验」。真正跑起来由 runner（T-0822）负责。
3. 默认无网络：`safety.network` 必须是 `false` 才准进；`required_tools` 只能落在白名单内
   （`python3` / `pytest` / `node` / `bash` / `git`），不收 `curl`、`wget`、`ssh` 这类外发工具。
4. 不收来源不明的脚本；技能目录里每个文件都要进 `files_sha256`，多一个少一个都算失败。
5. 哈希只覆盖 `skill.json` 以外的文件（`skill.json` 不能自证），且按 **LF 规范化**后的内容计算
   —— Windows 上 `core.autocrlf=true` 会把工作区改成 CRLF，那属于换行差异、不是篡改。

## 加一个技能（三步）

1. 建 `skills/<name>/`，写 `SKILL.md`，说清「什么时候用、做什么、怎么跑、输入输出、安全边界、证据在哪」；
2. 写 `skill.json`，把 `files_sha256` 填成除 `skill.json` 外每个文件的 sha256；
3. 跑 `python3 scripts/validate_skills.py` 与 `python3 -m pytest -q tests/test_skills_manifest.py`。

改技能文件后忘了同步 `files_sha256`，校验会指名是哪个文件不一致 —— 这是故意的：
哈希是「这份技能跑的就是审过的那份」的唯一凭据。

## 首批两个技能

| 技能 | 能力 | 干什么 |
| --- | --- | --- |
| `contract-event-check` | `contract` | 跑 `scripts/validate_contract.py`，回放契约 fixture 与 debate v0 |
| `dashboard-release-check` | `release` | 跑 `scripts/release_verify.sh --selftest` / `--run`，汇总七项发布自检 |

字段表与校验口径见 `docs/p4-技能注册表.md`。
