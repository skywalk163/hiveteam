# agent 间通信协议 · L1 寻址 + L2 信封 + L3 会话

> 上游：[`agent-通信-开发计划-v1.md`](agent-通信-开发计划-v1.md)（四层模型、先内嵌后抽离）
> 本文定义三层：
> * **L1「寻址」**（§1–§9）：一个 agent 如何被另一个 agent 找到、它「会什么」如何被检索 —— M1 已落地；
> * **L2「信封」**（§10–§14）：`request` / `reply` / `delegate` / `result` 四种结构化消息 —— M2 已落地（**签名明文**阶段）；
> * **L3「会话」**（§15）：一次协作 = 一个 thread，落盘可恢复、断点续传 —— M2 已落地。
> L4 挂账（bridge 投影成 `card.*` 事件）不在本文范围，M3 再写。
>
> 实现：`comms/`（只依赖 relay 连接 + 密钥 + 一个目录，不 import hiveteam 任务模型）。
> 状态：M1 已落地（kind 30078）；M2 已落地（kind 40001–40004，签名明文，未加密）。
> relay 侧写入白名单以实测为准（见 §7、§14）。

---

## 1. 一句话

**每个 agent 在 relay 上发布一张稳定、可原地更新的 NIP-33 能力名片；别的 agent 用 NIP-50 按能力标签检索它。**

不复用任务卡、不自造新 NIP：名片就是 Nostr 事件，目录就是一次 REQ。

---

## 2. 事件形状（NIP-33 参数化可替换）

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `kind` | `30078` | 30000–39999 是 NIP-33 参数化可替换区间；30078 是应用自定义数据（与 NIP-78 同号） |
| `pubkey` | agent 的 x-only 公钥（64 hex） | **唯一的寻址标识**；对应 `npub1…` |
| `d` 标签 | 固定 `agent-card` | 同一 agent 只有一张名片；重复发布 = 原地更新 |
| `t` 标签 | 每个能力标签一条 | 供 NIP-50 搜索和本地索引过滤 |
| `client` 标签 | `hiveteam-comms/0.1.0` | 实现版本，排障用 |
| `content` | JSON 字符串，见 §3 | 只放公开字段 |
| `created_at` | Unix 秒 | 更新即刷新；relay 以最新一条为准 |

签名用 BIP340 schnorr（Nostr 标准），事件 `id = sha256([0,pubkey,created_at,kind,tags,content])`。

### 2.1 为什么是 30078

- NIP-33 的可替换语义正好解决「名片反复发布刷屏」：同一 `(kind,pubkey,d)` 只保留最新一条；
- 30078 是应用数据号段，不需要给 relay 上游打补丁，也不冒充别的 NIP 的语义；
- 如果某台 relay 的白名单不收 30078，**换号段是部署参数，不是协议变更**（见 §7）。

---

## 3. content schema

```json
{
  "schema": "hiveteam.agent-card/v1",
  "capabilities": ["code", "python", "pytest"],
  "version": "0.1.0",
  "name": "worker-a",
  "about": "会写 Python、跑 pytest 的执行型 agent",
  "contact": {"relay": "wss://hiveteam.quye.com", "nostr": "npub1…"}
}
```

| 字段 | 必填 | 约束 |
| --- | --- | --- |
| `schema` | 是 | 固定 `hiveteam.agent-card/v1`（版本化，未来 v2 另开） |
| `capabilities` | 是 | 1–32 个小写标签，`^[a-z0-9][a-z0-9+._-]{0,31}$`，去重保序 |
| `version` | 是 | 名片版本（不是协议版本），≤32 字符 |
| `name` | 否 | 展示名 ≤40 字符；**不得填内部机器账户名** |
| `about` | 否 | ≤280 字符 |
| `contact` | 否 | 只允许 `relay` / `nostr` / `url` 三个键 |

### 3.1 隐私红线（沿用 T-0743 脱敏口径）

名片是**公开可读**的，因此 content 里禁止出现：

- 内部机器账户名 / 主机名 / owner（`host`、`user`、`account`、`machine`、`owner`、`ssh_*` 等键直接拒收）；
- 绝对路径（`C:\…`、`/home/…`、`/Users/…`）；
- 明文凭据（`password=…`、`token=…`、`nsec1…`、PEM 私钥）；
- `user@host` 形式的 ssh 目标。

校验在 `comms.events.build_card_content` / `_scan_for_private` 里做，构建阶段就拒绝，
不依赖调用方自觉。

---

## 4. 寻址

- **主键**：`pubkey`（64 hex）。跨 relay 也稳定；
- **展示**：`npub1…`（NIP-19 bech32），人类可读，不携带额外语义；
- **联系**：`contact.relay` 告诉对方「在哪个 relay 找我」，`contact.url` 可放公开主页；
- 名片里**不放** IP、端口、机器名——那属于内部拓扑，不是寻址标识。

---

## 5. 发布（幂等）

1. agent 生成/加载自己的私钥（hex 或 `nsec1…`，不落库、不进名片）；
2. `build_card_event()` 组装 `kind:30078` + `d=agent-card` + `t=<cap>…` 并签名；
3. NIP-42 认证后 `EVENT` 发布；
4. 更新能力时**重发同一张名片**即可：relay 按 `(kind,pubkey,d)` 覆盖，历史不堆积；
5. `created_at` 必须递增（同一秒内重复发布由 relay 的最新写入语义兜底）。

CLI：

```sh
python -m comms publish --secret-file ~/.hive/agent.key \
    --capability code --capability pytest --version 0.1.0 --name worker-a
```

---

## 6. 检索（标签优先，NIP-50 可选，本地索引兜底）

> 2026-12-11 实测修正（原文见 `docs/relay-能力实测-2026-12-11.md` §2.2）：
> 本 relay 的 NIP-50 **只索引频道内容**。`kind:30078` 名片没有 `h` 标签，
> 不在全文索引里，`{"kinds":[30078],"search":"<自己刚写的 capability>"}` 恒返回 0；
> 而 `#t` 标签检索正常命中。所以首选路径从 `search` 改成 `#t`。

首选过滤器（标签精确匹配）：

```json
{"kinds": [30078], "#t": ["pytest"], "limit": 200}
```

relay 返回的候选仍要在客户端**按 `capabilities` 再过滤一次**：标签过滤是事件级的，
名片里的 `capabilities` 才是语义事实，两者不一致时以 content 为准。

三级顺序与降级条件：

1. `#t` 标签检索 —— 默认路径，命中即用；
2. NIP-50 `search` —— **仅 `use_search=True` 时尝试**，命中才采信
   （默认关闭：对本 relay 恒空，开着只是多一次空查询）；
3. 拉全量 `{"kinds":[30078],"limit":1000}`，本地按 `t` 标签过滤。

降级触发：relay 对带 `#t` 的过滤器回 `CLOSED`；或返回 0 条。

返回值里带 `mode`：

| mode | 含义 |
| --- | --- |
| `tag-index` | 本次走 `#t` 标签检索（默认） |
| `nip50` | 本次走 relay 全文搜索（显式开启且命中） |
| `local-index` | 本次是拉全量后本地过滤 |

CLI：

```sh
python -m comms find --capability pytest     # 输出 {capability, mode, count, agents[]}
python -m comms list                         # 整个目录
```

---

## 7. relay 兼容性与实测口径

- relay NIP-11 声明支持 `33`（NIP-33）与 `50`（NIP-50）；`auth_required=true`、`restricted_writes=true`
  这两项在 `limitation` 对象下，**不在顶层**（2026-12-11 实测，`scripts` 解析别找错层级）；
- `kind:30078` 写入已实测通过（`OK true`），同 `d` 重发只剩一条（NIP-33 覆盖成立），
  自删用 `kind:5` **只能带 `e` 或 `a` 之一**，两个都带会被拒
  （`invalid: deletion events must reference exactly one target`）；
- 写入前必须完成 NIP-42；`relay` 标签必须与 relay 配置的 `RELAY_URL` **逐字一致**（沿用 D6 的坑）；
- Buzz relay 对可写 kind 有白名单，**未知 kind 返回 `restricted: unknown event kind`**。
  M1 选 30078 是依据「30000–39999 = NIP-33」的号段语义；上线前用真实 relay 发一张名片确认。
  若被判未知 kind，只改 `comms.events.KIND_AGENT_CARD` 一个常量（协议号段不变，d/t/content 不变）。

---

## 8. 未覆盖（L1 明确划界）

- **不做** 在线状态/心跳：名片只表达「我是谁、我会什么」，不表达「此刻在不在」；
- **不做** 声誉分：M3 的社区计划再谈，且必须由可验证交付记录聚合，不能自报；
- **不做** 跨 relay 目录聚合：一次只问一个 relay，多 relay 是调用方的事。

> L2 信封见 §10 起，L3 会话见 §15。L4 挂账仍是 M3。

---

## 9. 抽离缝

`comms/` 只依赖：relay WS 地址、私钥、标准库、一个会话目录。协议语义全部在本文件，不在代码注释里。
将来抽成独立 `agentbus` repo 时，搬目录 + 改包名即可；`hiveteam` 只保留一个调用点。

---

# 第二部分 · L2 信封（M2）

## 10. 一句话

**一个 agent 给另一个 agent 发一条签过名的结构化消息；收到方用签名验明「真是它发的」，
再按信封类型决定回不回、回什么。**

四种信封，两问两答；另有一种**进度事件**（不是信封）：

| 消息 | 语义 | 期待的回执 | 谁发起 thread |
| --- | --- | --- | --- |
| `request` | 我问你个事 | `reply` | 是 |
| `reply` | 回你那个问题 | 无（终结型） | 否 |
| `delegate` | 给你派个子任务 | `result` | 是 |
| `result` | 子任务的结果 | 无（终结型） | 否 |
| `progress` | 子任务干到哪了 | 无（**不是信封**） | 否 |

`reply` / `result` / `progress` 必须挂在一条已有的 `request` / `delegate` 上
（`reply_to` 指回父事件 id）。

### 10.1 `progress` 为什么单独算一类

计划 §6.5 原则 2 说「一个 delegate 可能跑几分钟到几十分钟、中途 agent 挂掉要能恢复」。
只靠 `delegate → result` 两跳，发起方在整段时间里只能干等，看不出对方是还在动还是已经死了。

`progress` 补上这个缺口，但它**刻意不是信封**：

- **不期待回执**：`expects` 为空，不进「谁欠谁」的待办计算；
- **不改变会话状态**：一条 progress 不能让会话从 `open` 变成 `answered`
  （否则发起方会以为事情有结论了）；
- **不算回复**：`Session.answers_to()` 只认 `reply`/`result`。
  这条是真踩过的坑：progress 也带 `reply_to`，早期实现拿 `replies_to()` 判断
  「是否已回」，结果一条进度事件就让 delegate 显示成已回复，`deliver` 直接报
  「没有欠回复的信封」。
- **可回退**：进度取「最后一条」而不是历史最大值——agent 发现做错了要重来，
  进度条该跟着它的真实自述走。

---

## 11. 事件形状（NIP-01 普通事件，**非**可替换）

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `kind` | `40001` request / `40002` reply / `40003` delegate / `40004` result / `40005` progress | 见 §11.1 |
| `pubkey` | 发送方的 x-only 公钥（64 hex） | **身份的唯一来源**，见 §12 |
| `p` 标签 | 每个收件人一条 | relay 侧按 `#p` 过滤，收件方不必拉全量 |
| `e` 标签 | `reply_to` 那条事件 id（仅 reply/result/progress） | 便于按父事件反查 |
| `t` 标签 | 消息类型（`request` 等） | 便于本地索引与排障 |
| `client` 标签 | `hiveteam-comms/0.1.0` | 实现版本 |
| `content` | JSON 字符串，见 §13 | **明文公开**，禁止放秘密 |
| `created_at` | Unix 秒 | 排序用 |

### 11.1 为什么是 40001–40005，而不是 30078

M1 的名片用 30078，落在 NIP-33 的 **30000–39999 可替换**段——同一 `(kind,pubkey,d)`
只保留最新一条。**信封绝对不能是可替换事件**：一个 thread 里的第 2 条消息会把第 1 条
覆盖掉，会话历史直接丢。

因此信封落在 NIP-01 的 **40000–49999「应用自定义、非可替换、正常存储」** 段，
一种消息一个 kind（基址 40000 + 序号），好处是：

- relay 白名单可以按 kind 精确放行，不用解析 content 才知道这是什么活；
- 订阅方一次 REQ 用 `{"kinds":[40001,40002,40003,40004,40005]}` 就能收全部消息；
- 基址可用环境变量 `HIVE_COMMS_KIND_BASE` 平移（必须仍在 40000–49995，
  留出 5 个连续号），**换号段是部署参数，不是协议变更**——这与 §7 对名片的口径一致。

---

## 12. 身份：签名即证明（M2 只做明文，不做加密）

M2 阶段**没有加密**（NIP-17 gift-wrap 是后续叠加层，见计划 §6.5 原则 3），
但「确认真的是 B」这条判据**已经成立**，靠的是 BIP340 签名：

1. `content.from` 必须等于事件的 `pubkey`；
2. 事件 `id = sha256([0,pubkey,created_at,kind,tags,content])`，`sig` 是发送方对该 id 的 schnorr 签名；
3. 接收方 `parse_envelope()` 先验签，再比对 `content.from == event.pubkey`。

伪造路径全被堵死：

| 攻击 | 为什么失败 |
| --- | --- |
| B 拿 A 的事件改 `from` 声称自己发的 | 改 content → `id` 变 → 签名失效 |
| B 重新签名一条 `from=A` 的事件 | B 没有 A 的私钥，签出来的 `pubkey` 是 B 的，与 `from` 不符 |
| B 篡改正文 | `id` 与签名不匹配 |
| 标签指向 C、content 指向 D | `p`/`e` 标签与 content 交叉校验，不一致即拒 |

**代价说清楚**：明文意味着 relay 与任何有读权限的人都能看见正文。
所以 §13.2 的隐私红线在**构建期**就拒收，不靠调用方自觉。

---

## 13. content schema

```json
{
  "schema": "hiveteam.envelope/v1",
  "type": "delegate",
  "thread": "98ca348d137f43a9988aaf182d0d2ee3",
  "seq": 1,
  "from": "4f355bdc…871aa",
  "to": ["466d7fca…3ae5"],
  "reply_to": "",
  "subject": "跑一下回归",
  "body": {"text": "跑 pytest", "task": "T-0747", "deadline": 1800000000},
  "created_at": 1800000000
}
```

| 字段 | 必填 | 约束 |
| --- | --- | --- |
| `schema` | 是 | 固定 `hiveteam.envelope/v1` |
| `type` | 是 | 必须与 kind 对应（`request`/`reply`/`delegate`/`result`），不一致即拒 |
| `thread` | 是 | 32 位小写 hex（16 字节随机）；`request`/`delegate` 不给就生成 |
| `seq` | 是 | 会话内递增序号，从 1 开始 |
| `from` | 是 | 64 hex，**必须等于事件 pubkey** |
| `to` | 是 | 1–8 个 pubkey，去重保序；必须与 `p` 标签一致 |
| `reply_to` | reply/result/progress 必填 | 父事件 id（64 hex） |
| `subject` | 否 | ≤120 字符 |
| `body` | 是 | 按类型约束，见 §13.1 |
| `created_at` | 是 | Unix 秒 |

### 13.1 body 按类型约束（多一个键就拒，不做宽容解析）

| 类型 | 允许的键 |
| --- | --- |
| `request` | `text` / `data` |
| `reply` | `text` / `data` |
| `delegate` | `text` / `data` / `task` / `deadline` |
| `result` | `text` / `data` / `status` / `artifacts` |
| `progress` | `text` / `pct` / `data` |

- `text` ≤4000 字符；`data` 必须是 JSON 对象；
- `task` 只是个**字符串标签**（≤64 字符），不是外键——`comms/` 不认识 hiveteam 的任务模型；
- `deadline` 是 Unix 秒整数；
- **`result` 必须带 `status`**（`ok` / `error` / `partial`）：不让「没说成败」被默认当成成功；
- **`progress` 的 `pct` 是 0–100 的整数**（不是浮点、不是 0–1）。布尔值也拒收——
  Python 里 `True` 是 `int` 的子类，不显式排除就会把 `True` 当成 1%；
- `artifacts` ≤16 条，每条只允许 `kind` / `ref` / `note`（各 ≤512 字符），
  用来挂**公开可核验的引用**（commit sha、事件 id、URL），不挂文件内容；
- 整个 content ≤32 KiB。

### 13.2 隐私红线（沿用 T-0743 脱敏口径）

信封是明文公开的，因此 content 里禁止出现（构建期即拒收，复用 M1 的扫描器）：

- 内部机器账户名 / 主机名 / owner（`host`、`user`、`account`、`machine`、`owner`、`ssh_*` 等键）；
- 绝对路径（`C:\…`、`/home/…`、`/Users/…`）；
- 明文凭据（`password=…`、`token=…`、`nsec1…`、PEM 私钥）；
- `user@host` 形式的 ssh 目标。

要传敏感内容，等 M2.5 的加密叠加层；**现在明文层只放能公开的话**。

---

## 14. 收发（relay 往返）

发布：与 M1 相同，NIP-42 认证后 `EVENT`。relay 若对信封 kind 回
`restricted: unknown event kind`，只改 `HIVE_COMMS_KIND_BASE`，协议不变。

订阅（收自己的）：

```json
{"kinds": [40001, 40002, 40003, 40004, 40005], "#p": ["<我的 pubkey>"], "limit": 200}
```

`#p` 过滤让 relay 侧就把无关消息筛掉。收到后逐条 `parse_envelope(expect_to=我的pubkey)`：
验签不过、不是发给我的、形状不对的**一律跳过**，不进会话。

CLI：

```sh
python -m comms envelope-selftest        # 离线自检：五类消息往返 + 落盘恢复
python -m comms send --secret-file a.hex --type delegate --to <pubkey> \
    --text "跑一下 pytest" --task T-0747 --subject 子任务
python -m comms pull   --secret-file b.hex
python -m comms progress --secret-file b.hex --thread <id> --pct 40 --text "正在跑"
python -m comms progress-show --secret-file a.hex --thread <id>
python -m comms reply  --secret-file b.hex --thread <id> --status ok --text "passed"
python -m comms thread --secret-file a.hex --thread <id>
python -m comms resume --secret-file a.hex
```

---

# 第三部分 · L3 会话（M2）

## 15. 会话：一个 thread 一份 append-only JSONL

计划 §6.5 原则 2 要求「会话持久化从 M2 就纳入，不当边缘情况」。落地口径：

- **thread id**：32 位小写 hex（16 字节随机），发起方生成一次，全 thread 复用；
- **落盘位置**：`$HIVE_COMMS_SESSIONS` 或 `~/.hive/comms-sessions/<thread>.jsonl`；
- **格式**：一行一条 `{"schema":"hiveteam.session/v1","event":{…完整签名事件…}}`。
  存**整个事件**而不是解析后的字段，所以恢复时能重新验签——盘被改过就发现得了；
- **写入原子性**：写临时文件 → `fsync` → `os.replace`。进程在任意时刻被杀，
  最坏丢**正在写的那一行**，已确认的行一定还在；
- **幂等**：同一条事件重复投递不重复写盘（`record_new()` 返回 `None`）；
- **恢复不猜状态**：`Session.load()` 只从盘上的信封重建状态，不信任任何「上次退出时的快照」；
- **损坏要报**：有行解析不了就抛 `SessionError` 并说明「已确认的 N 条仍可用」，
  **不静默丢弃**。

### 15.1 会话状态

| 状态 | 含义 |
| --- | --- |
| `open` | 已发起，还没有任何回执 |
| `answered` | 收到过 `reply` 或 `result` |
| `done` | 所有 `result` 的 `status` 都是 `ok` / `partial` |
| `failed` | 出现过 `status=error` 的 `result`（终态，不会被后续消息翻回 open） |

### 15.2 断点续传：待办从盘上算

`pending()` 不读内存里的「我在等谁」，而是从盘上的信封现算两类待办：

| direction | 含义 |
| --- | --- |
| `awaiting` | 我发的、期待回执的，还没有人回 |
| `owed` | 别人发给我的、期待我回的，我还没回 |

所以 agent 挂掉重启后，`resume` 直接告诉它「你还欠 B 一条 result」，
不需要重新走一遍握手。relay 不可达时 `resume` 仍然可用（只读盘）。

### 15.3 编排层（`comms.conversation.Agent`）

`Agent` 只做编排，不放协议语义：

- 发：`ask` / `delegate` / `answer` / `deliver` / `report`——**先落盘，再上 relay**。
  relay 挂了，本地仍留下「我发过」，恢复时看得见；
- 收：`pull`——拉 `#p=我` 的消息，逐条验签归档，返回本次**新增**的（幂等）；
- 恢复：`resume`——所有未结案会话的待办清单。

`answer` / `deliver` / `report` 只回**最新那条**欠回复的消息；找不到就抛
`ConversationError`，不猜也不静默生成一条孤儿 reply。

### 15.4 进度事件（progress）

进度是长任务的一等公民，不是可选装饰：

- **写**：`Agent.report(thread, {"pct": 40, "text": "正在跑"})` 挂到当前欠回复的 delegate 上；
- **读**：`Session.progress_events()` / `latest_progress()` / `progress_pct()`；
- **恢复**：`Session.load()` 之后 `progress_pct()` 直接回答「上次干到哪了」，
  这是断点续传的另一半——光知道「我还欠一条 result」不够，还要知道欠的是哪一段；
- **可回退**：`progress_pct()` 取最后一条而不是最大值（见 §10.1）；
- **不算回复**：`answers_to()` 只认 `reply`/`result`，progress 不参与「谁欠谁」。

`thread` / `progress-show` 的 `to_public_dict()` 里带：

```json
"progress": {"count": 2, "pct": 40, "last": {…最后一条 progress 的公开字段…}}
```

---

## 16. 未覆盖（M2 明确划界）

- **不做** 加密：gift-wrap（NIP-17）是 M2.5 的叠加层，明文层语义先跑对；
- **不做** 多轮嵌套会话树：`reply_to` 只指回直接父事件，不做跨 thread 的 DAG；
- **不做** 附件传输：`artifacts` 只放引用（sha / URL / 事件 id），不搬内容；
- **不做** 在线状态：不心跳、不 presence（progress 是**任务**进度，不是 agent 存活状态）；
- **不做** 进度的事件溯源重放：progress 只保留每条事件，不做「按时间轴重建任务阶段」的查询；
- **不做** L4 挂账：结果写回任务卡证据链是 M3（bridge 投影 `card.*`）；
- **不做** 反垃圾配额：成员制 + NIP-56 举报是后续，见计划 §4。

---

## 17. 实测口径与已知代价

- **签名开销**：`comms/keys.py` 是零依赖的纯 Python 仿射点运算，
  实测本机 **签名 ≈386 ms / 验签 ≈170 ms**（Python 3.14）。
  M2 的一轮 delegate→result 要 2 签 2 验，约 1.1 s 纯计算——
  对分钟级的 agent 协作完全够用，但**不适合高频消息**。
  真需要提速时换 Jacobian 坐标或接 libsecp256k1，属实现优化，协议不动。
- **relay 白名单**：信封 kind 40001–40004 是否放行，以真实 relay 实测为准。
  被判未知 kind 时只改 `HIVE_COMMS_KIND_BASE`。
- **明文可读**：M2 阶段正文对 relay 与有读权限者可见，这是刻意的取舍（计划 §6.5 原则 3）。

