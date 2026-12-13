# HiveTeam MCP 接入（草案 v0）

> 读这份前先看：[`G3索引.md`](G3索引.md) 里 G3-T01 一行；读完看 [`安全模型.md`](安全模型.md) 的 token 与配额，再看 [`AgentCLI接入.md`](AgentCLI接入.md)。
> 本文覆盖 T-0827（接口草案）与 T-0828（服务实现：§8）。客户端样例与快速开始见 §9（由 T-0829 补）。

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

## 8. 实现（T-0828：`mcp/room_server.py` + `mcp/room_core.py`）

### 8.1 启动

```bash
python3 mcp/room_server.py --agent <你的 agent> --key-file <本机私钥.hex> --rooms hiveteam
python3 mcp/room_server.py --selftest                       # 不连外部服务，只自证
python3 mcp/room_server.py <同上> --http --port 8765        # 可选：POST /mcp，GET /healthz
```

环境变量等价：`HIVETEAM_AGENT` / `HIVETEAM_KEY_FILE` / `HIVETEAM_TOKEN` / `HIVETEAM_ROOMS` / `HIVE_DIR`。
缺 `--agent` 或 `--key-file` **直接退出 2**（stderr 是 `E_AUTH_MISSING` 的 JSON），不会起一个「看似能连但没身份」的服务。
`--key-file` 只收 64 位 hex；给了 `nsec…` 会被拒（别把 nsec 贴进配置和仓库）。

**host 端 token**：给了 `HIVETEAM_TOKEN` 就按台账校验（`--token-file`，形状见 `docs/安全模型.md`）；
没给 token 视为本机开发态。要区分「token 的 agent 绑定」用台账里的 `agent` 字段，`*` 表示不绑。

### 8.2 身份与写边界（进程级，不靠调用方自觉）

- 身份在构造时定死：`agent` / `pubkey` / `role` 之后不可变；请求参数里带 `agent` 或 `pubkey` **一律无效**，事件签名永远用本进程密钥。
- 写操作三连校验：卡有租约 → 租约未过期 → 租约属于本 agent（且 `lease_id` 对得上）。差任何一条：
  - 租约不在手 / 已过期 / `lease_id` 不符 → `E_NO_LEASE`
  - 租约在别人手上 → `E_LEASE_HELD`
- 没有租约提交**不会写结果**：store 层不拦这件事，房间层拦（`tests/test_mcp_server.py::test_no_lease_submit_is_refused_not_faked`）。

### 8.3 工具分发

- 方法：`initialize`（返回协议版本 + `serverInfo`）、`tools/list`（按角色过滤）、`tools/call`、`ping`；`notifications/*` 不回帧（回帧会噎住客户端）。
- `tools/list` 与 `mcp/room_tools.json` 一一对应：**agent 角色看不到 `card_approve`**；人类角色（`--role human`）才看得到。
- 工具出错走 JSON-RPC 正常返回 + `isError: true` + `structuredContent{ok:false, code, http, message, hint}`，客户端按 `code` 分支。
- HTTP 是可选的第二 transport，`POST /mcp` 收单条 JSON-RPC，`GET /healthz` 探活；两者共用同一个 `RoomService`。

### 8.4 存储布局（一个房间一份）

```
<rooms-dir>/rooms/<room>/store.db      # hive_store.Store：租约与结果的内核
<rooms-dir>/rooms/<room>/audit.jsonl   # 每次调用一行（成功的和失败的都写）
<rooms-dir>/rooms/<room>/events.jsonl  # 每个写操作一条签名事件
<rooms-dir>/rooms/<room>/evidence.jsonl# 证据索引（只存引用与哈希）
<rooms-dir>/rooms/<room>/created_index.json  # card_create 的幂等索引
```

### 8.5 事件格式（写操作才有）

```json
{"kind":45001,"pubkey":"<agent pubkey>","created_at":<秒>,
 "tags":[["room","hiveteam"],["tool","card_claim"],["card","T-1001"],["agent","trae-mac"]],
 "content":"<参数载荷的 sha256>","id":"<event id>","sig":"<128 位 hex>"}
```

`id = sha256(json([0,pubkey,created_at,kind,tags,content]))`，签名是 BIP340 schnorr（确定性，aux 全 0）。
验签用 `mcp/nostr_sign.py` 的 `verify_hex(pubkey, event_hash(event), sig)`：改一个字节就验不过（测试里有篡改反例）。
签名实现与仓内 `scripts/d6_nip42_auth.py` 同源并做了交叉校验（`test_sign_matches_d6_reference_implementation`）。

### 8.6 审计格式（`audit_tail` 能还原一次完整调用）

```json
{"seq":7,"ts":"...","actor":"trae-mac","pubkey":"...","tool":"card_submit","card":"T-1001",
 "params":{"room":"sha256:…","summary":"sha256:…"},"params_sha256":"…","ok":true,"code":"",
 "event_id":"…","result_sha256":"…","kernel":"import"}
```

- 参数只留**键 + 哈希**，`token` / `nsec` / `sk` / `secret` 之类键的值直接写 `***`；
- 失败的调用也写一行（`ok:false` + `code`），所以「没租约提交」能被追溯；
- 审计与事件里**不写绝对家目录**，也不写 rooms-dir 路径（测试断言「斜杠 + 用户名」形态的绝对路径不出现）。

### 8.7 `--selftest` 的输出

```
== HiveTeam MCP 房间服务 — selftest ==
内核：import hive_store
agent 可见 10 个：hiveteam_whoami, room_list, … , audit_tail
human-only 1 个（agent 端看不到）：card_approve
流程：建卡 T-1001（幂等 True）→ 领卡 lease 538228b0… → 无租约提交被拒 E_NO_LEASE → 交活 submitted
审计：4 行，最后一行 actor=selftest tool=card_submit event=8da39703…
客户端配置样例（占位符自己填…）
结论：PASS（stdio 外壳 + 11 个工具 + 建/领/交/审计 在临时目录内自洽）
```

内核不在时 selftest 打 `结论：FAIL` 并退 1——**这是错误，不是空数据**。

### 8.8 CLI 兜底（`--allow-cli-fallback`）的边界

找不到 `hive_store.py` 时默认拒绝启动。显式加 `--allow-cli-fallback` 后：
只读工具用 `hive.py status --json` 顶上，**写工具一律 `E_RELAY_UNAVAILABLE`**（hive CLI 没有 claim/result 的机器接口，硬凑就是假成功）。
审计行的 `kernel` 字段写 `cli-fallback`，谁都能一眼看出这条记录不是内核直连。

## 9. 快速开始（照抄就能跑，T-0829）

三步：**起服务 → 接客户端 → 看一轮结果**。下面的 `<...>` 全部是占位符，仓库里没有真值。

### 9.1 先自证（30 秒，不碰任何外部服务）

```bash
python3 scripts/mcp_demo.py --selftest      # 或 bash scripts/mcp_demo.sh --selftest，同判据同退出码
python3 scripts/mcp_config_check.py examples/mcp/config/*.json
```

第一条会在临时目录里生成两把演示密钥、起两个 stdio 服务，走「客户端建卡 → worker 领卡提交 → 客户端读回」，
并且**故意**跑两条反例（假租约提交、重复提交不同结果）确认它们被拒。第二条校验三份客户端配置片段（占位符、无绝对路径、无真 token）。

> demo 里没有真的 relay：房间层的租约与结果直接落在临时 store 上（等价于一个「fake relay」），
> 所以这条命令不依赖网络、不依赖任何私有文件，也不会碰你本机的真实密钥。

### 9.2 起一个真服务

```bash
printf '%s' '<64位hex私钥>' > /tmp/hiveteam-demo.hex && chmod 600 /tmp/hiveteam-demo.hex
python3 mcp/room_server.py --agent <你的agent> --key-file /tmp/hiveteam-demo.hex --rooms hiveteam
```

缺 `--agent` / `--key-file` 会立刻退 2 并打 `E_AUTH_MISSING`；`hive_store.py` 找不到也会退 2 并打 `E_RELAY_UNAVAILABLE`。
要 HTTP 就把最后加上 `--http --port 8765`（`POST /mcp`、`GET /healthz`）。

### 9.3 用示例客户端走一轮

stdio 客户端（不用装任何 SDK）：

```bash
python3 examples/mcp/stdio_client.py --agent <你的agent> --key-file /tmp/hiveteam-demo.hex --whoami
python3 examples/mcp/stdio_client.py <同上> --create "我的第一张卡"
python3 examples/mcp/stdio_client.py <同上> --claim T-1001 --minutes 20
python3 examples/mcp/stdio_client.py <同上> --submit T-1001 --lease <lease_id> --summary "做完了"
python3 examples/mcp/stdio_client.py <同上> --get T-1001
python3 examples/mcp/stdio_client.py <同上> --audit
```

HTTP 客户端（服务得先带 `--http` 起）：

```bash
python3 examples/mcp/http_client.py --url http://127.0.0.1:8765/mcp --health
python3 examples/mcp/http_client.py --url http://127.0.0.1:8765/mcp --whoami
```

### 9.4 三份客户端配置片段

| 文件 | 客户端 | 形态 |
| --- | --- | --- |
| `examples/mcp/config/claude_desktop.json` | Claude Desktop 一类（`mcpServers` + `command/args`） | stdio |
| `examples/mcp/config/cursor.json` | Cursor 一类（同一形状，多 `--host`） | stdio |
| `examples/mcp/config/generic_streamable_http.json` | 通用 HTTP 客户端（`transport: http` + `url`） | HTTP |

复制、把 `<PYTHON>` / `<REPO>` / `<KEY_FILE_PATH>` / `<TOKEN>` / `<HIVE_DIR>` 换成你自己的值即可。
**改完先跑** `python3 scripts/mcp_config_check.py <你的配置>`：它会把绝对路径、真 token、缺 `room_server.py`、缺占位符逐条报出来（R1–R7）。

## 10. 故障排查

| 现象 | 错误码 | 为什么 | 怎么修 | 复现命令 |
| --- | --- | --- | --- | --- |
| 服务秒退，客户端说「server 提前退出」 | `E_AUTH_MISSING` / `E_TOKEN_INVALID` | 缺 `--agent`/`--key-file`，或 token 不在台账 / 已过期 / 与 agent 绑定不符 | 补齐参数；让管理员重新签发 token | `python3 mcp/room_server.py --agent a --rooms hiveteam < /dev/null`（退出 2，stderr 是 `E_AUTH_MISSING`） |
| 起服务就报内核不可用 | `E_RELAY_UNAVAILABLE` | 找不到 `hive_store.py`（`--hive-dir`/`HIVE_DIR`/`~/.hive`/仓旁 `hive/` 全没有），或 store 打不开 | 把 `HIVE_DIR` 指向有 `hive_store.py` 的目录；**不要**把 `--allow-cli-fallback` 当解药（它只撑只读） | `python3 mcp/room_server.py --agent a --key-file k.hex --hive-dir /tmp/空目录 --rooms hiveteam < /dev/null` |
| 证据被拒 | `E_CONTRACT_VIOLATION` | `ref` 是绝对路径或含 `.hive` | 换成仓内相对路径（`docs/x.md`） | `python3 -m pytest -q tests/test_mcp_demo.py::test_error_contract_violation` |
| 提交被拒，说租约不归你 / 已过期 | `E_NO_LEASE` | 租约过期、`lease_id` 对不上、租约在别人手上（那种给 `E_LEASE_HELD`） | 重新 `card_claim`；别把「报错」当「成功」 | `tests/test_mcp_demo.py::test_error_lease_expired`（把 `claims.lease_until` 拨到过去再交活） |
| 同一张卡交两次 | `E_CONFLICT` | 同内容重复 = 幂等（返回 `idempotent: true`）；不同内容 = 冲突 | 要改结果得先 `card_claim` 重新拿租约 | `tests/test_mcp_demo.py::test_error_duplicate_submit_conflict` |
| 领卡被拒 | `E_LEASE_HELD` | 卡被别的 agent 持有有效租约 | `card_await` 等释放，别重试轰炸 | `python3 examples/mcp/stdio_client.py` 两个不同 `--agent` 抢同一张卡 |

所有错误都是**结构化**的：JSON-RPC 正常返回 + `isError: true` + `{ok:false, code, http, message, hint}`；
示例客户端遇到工具错误退 3、协议错误退 1，**不会出现退出 0 的假成功**。
