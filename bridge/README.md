# bridge：hive 卡片 ↔ Buzz 频道双向同步

D3 最小骨架。读 hive 的卡片状态，按 `docs/事件映射契约.md`（契约 v0）拼成签名事件，用 `buzz raw publish` 发到 Buzz 频道。

D10 起多了**审批回写**（Buzz 里 👍 → `card.approved` → `hive chat post`）；
D11 起多了**认领回写**（频道里 `claim T-xxxx` → `hive take --agent` → `card.claimed`，agent 钥签）。
除了这两条回写，卡片状态仍然**只读**：不 submit、不写卡面、不 close。

## 跑法

```sh
# 1. 看一眼要发什么（不联网、不落账本）
HIVE_DIR=/home/skywalk/dswork/hive \
BUZZ_NSEC_FILE=$HOME/.hiveteam/keys/bridge.key \
BUZZ_CHANNEL_UUID=<频道 uuid> \
python3 bridge/hive_buzz_bridge.py --dry-run

# 2. 真发一轮
HIVE_DIR=/home/skywalk/dswork/hive \
BUZZ_RELAY_URL=http://192.168.0.88:8443 \
BUZZ_NSEC_FILE=$HOME/.hiveteam/keys/bridge.key \
BUZZ_CHANNEL_UUID=<频道 uuid> \
python3 bridge/hive_buzz_bridge.py --once
```

`--once` 是默认行为（跑一轮就退出）。想要常驻用 cron / systemd timer 自己包一层；本骨架不带守护循环（避免和 hive worker 抢生命周期）。

## 环境变量

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `HIVE_DIR` | ✅ | hive 协调仓根目录（里面有 `hive.py` 和 `tasks/<project>/`） |
| `PROJECT` | | 默认 `hiveteam`；决定读 `tasks/<project>/*.md` 与 `hive task list --project` |
| `BUZZ_RELAY_URL` | 真发 | relay 基址。NIP-98 的 `u` 标签跟着它走，不能写成容器内网地址 |
| `BUZZ_NSEC_FILE` | 真发 | bridge 服务密钥文件（8600 权限），内容 64 位 hex 或 `nsec1…`；只进子进程环境，不落日志 |
| `BUZZ_CHANNEL_UUID` | 真发 | 投影目标频道 uuid（`h` 标签）。dry-run 缺省时用占位 uuid |
| `BUZZ_CHANNEL_MAP` | | JSON，`{"T-0649":"<uuid>"}` 或 `{"task-T-0649":"<uuid>"}`，按卡分频道时用 |
| `BRIDGE_STATE_DIR` | | 账本目录，默认 `bridge/.state/`（已在 `bridge/.gitignore` 里忽略） |
| `BUZZ_BIN` | | `buzz` 可执行文件路径，默认走 PATH |
| `BUZZ_BRIDGE_ID` | | 写进 `content.actor.id` 的 bridge 名字，默认 `hive-buzz-bridge` |
| `HIVE_WORKTREE_ROOT` | | `card.claimed.worktree` 的根，默认 `/home/skywalk/.hive/wt` |
| `BUZZ_AGENT_MAP` | D11 | JSON `{"<agent hex64>": "<hive agent 名>"}`：频道认领时按公钥反查 agent 身份；不给则退 `D6_AGENT_ID`，都没有就拒绝认领 |

## 状态 → 事件（只读映射）

| hive 状态 | 事件 | kind | content 数据来源 |
| --- | --- | --- | --- |
| `ready` | `card.created` | 45001 | 卡面 front matter + 卡文件 sha256 |
| `running` / `claimed` | `card.claimed` | 45003 | `hive lease list --json`；**store 后端的租约只在 `hive status --json` 的 `lease_id/lease_until/claimed_at/claim_agent` 上**，bridge 两处合并 |
| `done` / `submitted` | `card.landed` | 45003 | `hive result <tid> --json`（branch / head / verify[].code） |
| `failed` / `blocked` | `card.blocked` | 45003 | `hive result` 的 summary 首行 + finished_at |
| `approved` | `card.approved` | 45003 | D10：线程根 emoji 反应（只认人钥）→ approver/commit/checks |
| 其它（`cancelled`/`archived`…） | —（跳过） | — | 只记 skip 原因 |

D11 的反向写路径不在这张表里：频道里的 `claim T-xxxx`（agent 钥签）先回写
`hive take`，之后 `card.claimed` 才按上表从 hive 状态投影出来；take 失败时改发
`card.blocked`。详见 `docs/d11-认领回写.md`。

缺字段不硬凑：`lease_unknown`、`result_missing`、`result_incomplete`、`card_meta_incomplete` 都会写进 stderr 的 skip 行并跳过该卡这一轮。

## 幂等与顺序

- **幂等键** `idem = "<tid>:<event>:<revision>"`，同时写在 content 里；账本 `ledger.json` 按 idem 记 `status=published|failed`，已 published 的直接跳过。
- **事件 id 稳定**：`created_at` 取逻辑时间（卡面 `created` / lease `claimed_at` / result `finished_at`），**不用 `now()`**；同 idem 重发得到同一个 id，relay 回 `duplicate:`，bridge 视作成功。
- **顺序**：线程根 `card.created` 没落库前不发 45003（relay 按 NIP-10 拒未知父事件）。若首次看到的卡已经是 `running`，本轮先补 `card.created`（日志 `root_first`），迁移留到下一轮。同 tid 同轮只发一条。

## 权限边界

- hive 只读子命令：`task list --json`、`lease list --json`、`status --json`、`result <tid> --json`。
- **唯一的写操作**（D11）：`hive take <tid> --agent <agent>` —— 只在频道里出现该 agent 钥签的
  `claim T-xxxx` 时执行，且只以那个 agent 的名义领取。认领失败不写 hive。
- D10 的 `hive chat post --task … --from human:<approver>` 只写留言线程，不改卡面状态。
- 只发事件：不建频道之外的频道管理（D9 的 `channels create/add-member` 是既定例外）、
  不发 kind:5/7、不改频道元数据。
- 分签按契约 §4.2：`created`/`approved` 人钥、`claimed` agent 钥、`landed`/`blocked` bridge 钥。
  缺任一密钥启动即 `exit 2`，不降级。
- relay 不可达 / 鉴权失败：不无限重试，当场非零退出并在账本里记 `failed` + 原因。

## 退出码

| 码 | 含义 |
| --- | --- |
| 0 | 正常（含“本轮无新事件”、以及非 strict 下的单卡契约跳过） |
| 2 | 配置错误（缺 HIVE_DIR / 缺密钥 / 真发却没频道） |
| 3 | relay 不可达、鉴权失败、或 relay 拒收 |
| 4 | `--strict` 下出现契约校验失败的事件 |

## 自检

```sh
python3 -m pytest -q bridge/tests   # 单元：解析/映射/幂等/顺序/失败路径，全离线
sh scripts/d3_smoke.sh              # 端到端：dry-run → 真签 → 重跑不重复
```

`d3_smoke.sh` 默认用本仓 `scripts/d3_fake_relay.py`（只实现 `POST /events`，按 id 去重），所以不污染生产频道；`D3_REAL_RELAY=1` 才打到 `BUZZ_RELAY_URL`。
