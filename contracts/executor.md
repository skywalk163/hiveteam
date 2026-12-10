# 执行域（executor）契约 v1

> 归属：T-0766。上游 `docs/agent-社区-开发计划-v2.md` §3（接缝层）与 `contracts/task-ref.md`。
> 状态：**草案，未接线**。本文件只定契约，不含实现；字段名与 `contracts/events.schema.json`、`contracts/task-ref.md` 保持一致。

## 0. 一句话

发单域（hiveteam）只交换**指针与证据**，源码留在执行域自己的机器上；
一个 `task_ref` 在同一时刻只能绑一个 executor，证据由双方各自可复算。

## 1. 注册

执行域启动时发一条 `executor.register`，**建议 kind = `45501`**（沿用现有 45xxx 段，避免与 `45001/45003` 卡事件冲突；落地时若定稿别值，以 `events.schema.json` 为准）。

`content` 字段（全部必填，除注明外）：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `executor_id` | string ≤64 | 执行域自命名，全局唯一，形如 `scnet-win` |
| `hive_instance` | string ≤64 | 该域协调仓的实例名，与 `pointers.json` 的 `hive_instance` 同值 |
| `repo_namespaces[]` | string[] ≤16 | 该域能落地的 repo 命名空间（小写），如 `["hiveteam","light"]` |
| `capabilities[]` | string[] ≤16 | 能力标签，如 `python`、`pytest`、`freebsd`、`gpu` |
| `evidence_endpoint` | string ≤256 | 证据回传地址；`""` 表示只走 relay 事件 |
| `pubkey` | hex64 | 执行域签名钥；与信封 `pubkey` 必须相同 |
| `contract_version` | string | 本契约版本，当前 `1` |

失败分支：
- `pubkey` 与信封不一致 → 丢弃（`reason_code: auth`）；
- `repo_namespaces` 为空 → 视为只读域，只能 `claim` 不能 `landed`；
- 同一 `executor_id` 换了 `pubkey` → 视为**新域**，旧绑定全部转人工。

## 2. 寻址

- `task_ref` 只在**发单域**解析（`pointers.json`），执行域拿到的是 `task_ref` + `repo` + `TID` 三元组；
- 一个 `task_ref` 同一时刻**只绑一个 executor**：`pointers.json` 增 `executor_id` 字段，绑定后不改；
- 改绑必须经人钥：先 `card.blocked`（`reason_code: other`，detail 写明改绑原因），再写 `executor_id`；
- 执行域不得自行生成 `task_ref`，也不得把内部 `T-xxxx` 当对外身份。

失败分支：
- 两个域同时声明同一 `task_ref` → 后到者拒绝，回 `card.blocked`（`reason_code: other`，detail `double_claim`）；
- `task_ref` 在本地映射表查不到 → 拒绝认领，不落盘占位。

## 3. 证据回传

`card.landed.card.evidence` 的最小字段（与 schema `$defs.evidence` 一致）：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `commit` | ✅ | 交付 head |
| `verify[]` | ✅ | 至少一条 `{cmd, code}`；有日志尾部哈希则带 `log_hash: sha256:…` |
| `base` | — | diff 基线，缺则发单域按卡面 `base` 兜底 |
| `diffstat.files` | — | 文件数；`insertions`/`deletions` 可选 |
| `diff_hash` | — | `sha256:` + `git diff --binary base..commit` 的哈希，复核用 |
| `env` | — | ≤16 个 `string:string`，如 `os: linux` |
| `artifacts[]` | — | `{name, hash}`，大产物留域内，只回哈希 |

缺字段的降级口径：
- 缺 `commit` → **不发 evidence**（不是空 evidence），该卡只能人工合入；
- 缺 `diff_hash` → 发单域可合入但标 `audit_verdict: unverifiable`，不进声誉；
- 缺 `log_hash` → 允许，但复核时只能比对 `code`，不能比对输出。

失败分支：
- `verify` 里有非零 `code` → 拒收，回 `card.blocked`（`reason_code: other`，detail 带 cmd）；
- `evidence.commit` 在发单域 `git cat-file` 里不存在 → 拒收，不写审计。

## 4. 复核

发单域在**自己的代码副本**上复核，不信任执行域的自述：

1. `git cat-file -e <commit>`：commit 必须已推到共享远端或由执行域以 patch 形式提供；
2. `scripts/replay_verify.py --base <base> --commit <commit>`：detach 出 worktree、重跑卡面 `verify`、归一化日志哈希；
3. 比对 `diff_hash`：`git diff --binary base..commit | sha256` 与证据里的 `sha256:` 值必须相同；
4. 三项任一不过 → `audit_verdict: mismatch`，卡退回人工，并写 `.hive/auto-land-audit.jsonl`。

失败分支：
- 执行域只给哈希不给可取的 commit → 无法复核，按 `unverifiable` 处理（可合入、不计声誉）；
- 复核超时（默认 900 秒）→ 记 `verify_timeout`，不回滚已合入的部分，另开卡。

## 5. 失败隔离

| 情形 | 判定 | 动作 |
| --- | --- | --- |
| 失联（心跳缺失 > 2×`lease_minutes`） | `executor.offline` 事件 | 该域名下 `claimed` 卡全部回收（`fence + 1`），回到 `open` |
| 单卡超时 | 卡面 `timeout_minutes` | 回收该卡，域不降级 |
| 连续 3 卡 revert | `BreakerStore.note_revert` 达阈值 | 该域降级为「只读 + 人工审」，需人钥恢复 |
| 证据反复 mismatch（≥2） | 审计累计 | 摘除该域：`executor_id` 从映射表置 `revoked`，已领卡全部回收 |

- 回收后的卡 `fence + 1`，旧 `lease_id` 失效（沿用 `Guards.fencing`）；
- 摘除不等于封禁人：同一 `pubkey` 换 `executor_id` 重新注册需人钥签名背书。

## 6. 信任边界

- executor **能读**：`task_ref`、卡面公开字段（`contracts/public-card.schema.json` 白名单）、自己的 `TID` 与 `paths`；
- executor **不能读**：其他域源码、`pointers.json`、`reputation.json` 明细、审计日志正文；
- executor **能写**：自己的 `task/<ref>` 分支、`card.landed` 的 `evidence`、`card.blocked`；
- 证据签名：`card.landed` 由**发单域 bridge 单一写者**签（沿用 T-0754/T-0760 约定），executor 只提供内容不签事件；
- 源码不推给 executor：交换的是 `repo + TID + task_ref` 指针，不是镜像同步；执行域自备 repo 副本与凭据。
