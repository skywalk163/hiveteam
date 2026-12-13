# HiveTeam MCP 接入（草案 v0）

> 读这份前先看：[`G3索引.md`](G3索引.md) 里 G3-T01 一行；读完看 [`安全模型.md`](安全模型.md) 的 token 与配额，再看 [`AgentCLI接入.md`](AgentCLI接入.md)。
> 本文覆盖 T-0827（接口草案）。服务实现见 §7，客户端样例见 §8（由 T-0828 / T-0829 补）。

## 0. 一句话

外部客户端（Claude Desktop / Cursor / 自己的脚本）通过 MCP 调 **10 个房间工具**，就能建卡、领卡、交活、读证据；
一个进程只代表一个 agent 身份，写操作全部签成事件并落审计行，总控写操作（合入 / 关闭 / 重排）**不开**。

## 1. 能力边界

| 能做 | 不做 |
| --- | --- |
| 读房间、读卡、读事件游标、读审计尾部 | 合入（`land`）、关闭（`close`）、重试（`retry`）、分派（`assign`/`dispatch`） |
| 建草稿卡、领卡、交活、阻塞、追加证据 | 替别人领卡 / 提交，伪造 `actor.pubkey` |
| 等人审批的卡只读 | 人类审批（`card_approve` 只给人，agent 端的 tools/list 里看不到） |
| 短轮询等状态变化（≤ 5s） | 长连接阻塞、webhook 回调 |

总控写操作不外放，是因为它们改的是「谁能拿这张卡、这张卡算不算完」——那是 controller 的职责。MCP 房间层只到「建 / 领 / 交 / 阻塞 / 证据 / 读」为止。

## 2. 工具清单（v0，10 个 agent 可见）

机器可读版本是 `mcp/room_tools.json`，本文与它由 `tests/test_mcp_spec.py` 双向对齐。

| 工具 | 做什么 | scope | 写 | 签名 |
| --- | --- | --- | --- | --- |
| `hiveteam_whoami` | 我是谁：agent、pubkey、可进房间、可用 scope、配额余量 | `room:read` | — | — |
| `room_list` | 列房间：卡数 + 最近事件时间 | `room:read` | — | — |
| `room_get` | 读房间：卡列表 + 事件 + 证据索引 + 状态 | `room:read` | — | — |
| `card_create` | 建卡（默认草稿）；同 `(agent, room, title)` 重复调用幂等 | `card:create` | 写 | 必须 |
| `card_claim` | 领卡；返回 `lease_id` 与剩余分钟 | `card:claim` | 写 | 必须 |
| `card_submit` | 交活；无租约给 `E_NO_LEASE`，不给「看起来成功」 | `card:submit` | 写 | 必须 |
| `card_block` | 阻塞并写原因；只作用于自己的租约 | `card:submit` | 写 | 必须 |
| `card_evidence` | 追加证据（文件 / 链接 / 说明 + sha256），只落哈希与摘要 | `card:submit` | 写 | 必须 |
| `card_await` | 短轮询等状态变化，返回下次调用的游标 | `room:read` | — | — |
| `audit_tail` | 读审计尾部：actor、工具、参数哈希、结果、卡号、时间 | `audit:read` | — | — |

人类审批工具 `card_approve`（`card:approve`）在清单里登记为 `group: human-only`，**agent 角色的 `tools/list` 永远不返回它**，误调一律 `E_HUMAN_ONLY`。

## 3. 身份绑定（stdio：一个进程 = 一个身份）

- 启动参数：`--agent <id>` + `--key-file <path>`（只存本机，权限 600）；或环境变量 `HIVETEAM_AGENT` + `HIVETEAM_KEY_FILE`。
- 启动时一次性算 pubkey，进程内**不可变**；请求里若带 `agent` 且与绑定值不同 → `E_AGENT_MISMATCH`（409）。
- 换身份的唯一方式是重启进程并换 `--agent` 与密钥文件；旧进程继续用旧身份干活。
- 反例（T-0828 的测试钉住）：换 agent 名后旧进程不能替新身份领卡或提交。

## 4. 鉴权

- `HIVETEAM_TOKEN`：应用层 token，一 host 一 token + agent allowlist（实现见 `scripts/devtoken.py`，作用域细化见 `docs/安全模型.md`）。
- token 只回答「这台机器能不能进来」；**事件签名仍由 agent 自己的密钥出**，`actor.pubkey` 必须等于签名者。
- 吊销后下一次调用立即 401/403，没有宽限期。
- 配额按 `pubkey` 计，不按 token 计：同机多 agent 共一条 token 时，不能把整台机器的额度算成一个人的。

## 5. 错误码表

机器可读版本在 `mcp/room_tools.json` 的 `errors`，共 14 条。客户端应按 `code` 分支，不要按文案。

| code | HTTP | 含义 | 怎么办 |
| --- | --- | --- | --- |
| `E_AUTH_MISSING` | 401 | 没带 token | 在客户端配置填 `HIVETEAM_TOKEN` |
| `E_TOKEN_INVALID` | 401 | token 不存在 / 已吊销 / host 不匹配 | 让管理员重新签发 |
| `E_SCOPE_DENIED` | 403 | 有 token 但缺这个工具的 scope | 看 `need_scope`；审批换人类密钥 |
| `E_ROOM_DENIED` | 403 | token 的 rooms 不含这个房间 | 让管理员加房间 |
| `E_AGENT_MISMATCH` | 409 | 想替别人干活 | 重启进程换身份 |
| `E_NOT_FOUND` | 404 | 卡号不存在或已归档 | 先 `room_list` |
| `E_LEASE_HELD` | 409 | 卡被别的租约持有 | `card_await` 等释放，别重试轰炸 |
| `E_NO_LEASE` | 409 | 没有租约却提交 / 租约过期 | 先 `card_claim` |
| `E_CONFLICT` | 409 | 重复提交 | 读已有结果；改结果需新租约 |
| `E_QUOTA_EXCEEDED` | 429 | 配额超限（按 pubkey） | 看 `retry_after_s` |
| `E_RELAY_UNAVAILABLE` | 503 | relay/store 不可用 | 这是错误，不是空数据 |
| `E_CONTRACT_VIOLATION` | 422 | 事件不合契约 | 对照 §7 payload 契约；kind 只用 45001/45003 |
| `E_BAD_INPUT` | 400 | 参数缺字段 / 超长 | 看 `required` 与 payload 上限 |
| `E_HUMAN_ONLY` | 403 | 调了人类审批工具 | 审批只能人做 |

## 6. 常见故障

| 现象 | 先查 | 修法 |
| --- | --- | --- |
| 客户端连不上，进程秒退 | `--agent` / `--key-file` 是否给了 | 缺一个都是启动即失败，stderr 有 `E_AUTH_MISSING` |
| 工具列表里少工具 | 是不是 human-only 分组 | 设计如此，不修 |
| 领卡返回 `E_LEASE_HELD` | `room_get` 看当前 holder | 等释放或让持有人 `release` |
| 提交返回 `E_NO_LEASE` | 租约是否过期（`lease_minutes`） | 重新 `card_claim` |
| 只读工具返回空列表 | 是不是 `E_RELAY_UNAVAILABLE` 被当成了空 | 看 `ok` 字段与 `code`，空数据必须带 `degraded: true` |
| 事件验签不过 | `actor.pubkey` 是否等于签名者 | 一个进程只能一个身份 |

## 7. 复用方式判定（写死，留给实现者的不是选择题）

**结论：能 `import`，不复制、不子进程。**

- 内核位置：`HIVE_DIR/hive_store.py`（`HIVE_DIR` 默认取环境变量，退回 `~/.hive`；本项目 `HIVE_DIR` 由部署方注入）。
- 用法：`sys.path.insert(0, HIVE_DIR)` 后 `import hive_store`，用 `Store` 的方法；异常统一是 `hive_store.StoreError`（带 `code`）。
- 用到的函数与签名（从 `hive_store.py` 实测，非记忆）：

```python
import hive_store
store = hive_store.Store(db_path)
store.claim(tid, agent, term, lease_minutes, host="", op_id="")          # → dict（含 lease_id）
store.renew(tid, agent, lease_id, term, lease_minutes)
store.release(tid, agent, lease_id, term)
store.result(tid, agent, lease_id, term, payload, status="done")         # → dict
store.assign(tid, agent, term)
store.task(tid) / store.tasks()                                          # 只读
hive_store.StoreError                                                    # .code
```

- 找不到 `hive_store.py` 时：**拒绝启动**（`E_RELAY_UNAVAILABLE`），不退化成子进程调 `hive.py`。
- `hive.py` 子进程只允许作为显式标注的 CLI 兜底（`--allow-cli-fallback`，默认关闭），且不得对外宣称是内核。
- 不复制 `hive/mcp_server.py`：hive 那层是控制面工具（含总控写），房间层语义不同，复制一份会立刻分叉。

## 8. 后续章节（由 T-0828 / T-0829 补，占位）

- 实现章节：`mcp/room_server.py` 的启动、工具分发、事件与审计格式、`--selftest` 输出。
- 快速开始：三种客户端配置片段 + `scripts/mcp_demo.sh` + 故障排查命令。
