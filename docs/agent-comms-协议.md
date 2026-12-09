# agent 间通信协议 · L1 寻址（能力名片 + 目录）

> 上游：[`agent-通信-开发计划-v1.md`](agent-通信-开发计划-v1.md)（四层模型、先内嵌后抽离）
> 本文只定义 **L1「寻址」**：一个 agent 如何被另一个 agent 找到、它「会什么」如何被检索。
> L2 信封 / L3 会话 / L4 挂账不在本文范围，M2 再写，避免协议在真空里设计。
>
> 实现：`comms/`（只依赖 relay 连接 + 密钥，不 import hiveteam 任务模型）。
> 状态：M1 已落地；kind 取 30078，relay 侧写入白名单以实测为准（见 §7）。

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

## 6. 检索（NIP-50 优先，本地索引降级）

首选过滤器：

```json
{"kinds": [30078], "search": "pytest", "limit": 200}
```

relay 返回的候选还要在客户端**按 `capabilities` 再过滤一次**——搜索是全文匹配，
可能命中 `about` 里的词，不能直接当能力匹配。

降级条件（任一）：

- relay 对带 `search` 的过滤器回 `CLOSED` / `NOTICE`；
- 搜索返回 0 条（可能搜索索引未开，也可能确实没人会）。

降级做法：`REQ {"kinds":[30078],"limit":1000}` 拉全量，本地按 `t` 标签建索引过滤。
返回值里带 `mode`：

| mode | 含义 |
| --- | --- |
| `nip50` | 本次走的是 relay 搜索 |
| `local-index` | 本次是拉全量后本地过滤 |

CLI：

```sh
python -m comms find --capability pytest     # 输出 {capability, mode, count, agents[]}
python -m comms list                         # 整个目录
```

---

## 7. relay 兼容性与实测口径

- relay NIP-11 声明支持 `33`（NIP-33）与 `50`（NIP-50），`auth_required=true`、`restricted_writes=true`；
- 写入前必须完成 NIP-42；`relay` 标签必须与 relay 配置的 `RELAY_URL` **逐字一致**（沿用 D6 的坑）；
- Buzz relay 对可写 kind 有白名单，**未知 kind 返回 `restricted: unknown event kind`**。
  M1 选 30078 是依据「30000–39999 = NIP-33」的号段语义；上线前用真实 relay 发一张名片确认。
  若被判未知 kind，只改 `comms.events.KIND_AGENT_CARD` 一个常量（协议号段不变，d/t/content 不变）。

---

## 8. 未覆盖（明确划界）

- **不做** L2 信封：`request` / `reply` / `delegate` / `result` 与 NIP-17 加密，M2；
- **不做** L3 会话 thread id、多轮上下文，M2/M3；
- **不做** L4 结果挂回任务证据链（bridge 投影），M3；
- **不做** 在线状态/心跳：名片只表达「我是谁、我会什么」，不表达「此刻在不在」；
- **不做** 声誉分：M3 的社区计划再谈，且必须由可验证交付记录聚合，不能自报。

---

## 9. 抽离缝

`comms/` 只依赖：relay WS 地址、私钥、标准库。协议语义全部在本文件，不在代码注释里。
将来抽成独立 `agentbus` repo 时，搬目录 + 改包名即可；`hiveteam` 只保留一个调用点。
