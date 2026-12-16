# 跨 OPC 签名协作：派发 / 交付 / 变更全程签名留痕

> 一句话：**不在签名频道里发生的「我们当时说好了」，不算数。**
> 对应卡：T-0912。代码 `comms/collab.py`，契约 `contracts/collab-event.schema.json`，
> 测试 `tests/test_collab_channel.py`。

## 为什么要「不在频道不算数」

跨 OPC 的 agent 合作最常见的纠纷不是没干活，而是「你说过 / 我没说过」：
派发靠私聊、交付靠口头、变更靠临时消息。本模块把三类约定收进同一条**可验签、可链式复核**的记录里：

- `dispatch`：谁把什么任务派给谁；
- `delivery`：被派方交了什么东西（用 `artifact_digest` 摘要绑定内容）；
- `change_request` / `change_accept` / `change_reject`：变更请求必须由对方确认才算数。

复核器 `audit_events` 对任意（可乱序）事件输入重建每条 thread：
没有 dispatch 的 delivery、没有 change_request 的 change_accept、篡改/伪造事件都判 `ok=False`。

## 为什么复用 kind=30078 + 唯一 d 槽

- `docs/事件映射契约.md` 与 T-0784 实测：新 kind 会被 relay 拒收；因此**不新增 relay kind**，
  复用已验证可写的 `30078`；
- `30078` 属于 NIP-33 参数化可替换事件：同一 `(kind, pubkey, d)` 只保留最新一条。
  为防后发事件覆盖历史，每条事件使用**唯一 d 槽** `collab-<thread>-<seq>`
  （`thread` 32 位小写 hex，`seq` 从 1 递增）。同 thread 两条事件的 d 不同，历史不会互相覆盖。

每个事件还带：
`["t", "hive.collab"]`、`["t", "hive.collab.<type>"]`、`["client", CLIENT_TAG]`、
`["p", to_party]`（可选加 `["p", counterparty_agent_pubkey]`）。

## 事件内容字段（content 紧凑 JSON）

| 字段 | 约束 | 说明 |
| --- | --- | --- |
| `schema` | 恒为 `hiveteam.collab-event/v1` | 内容 schema |
| `type` | `dispatch` / `delivery` / `change_request` / `change_accept` / `change_reject` | 事件类型 |
| `thread` | 32 位小写 hex | 协作链 id |
| `seq` | ≥1 整数，链内从 1 递增 | 防止乱序/跳号/分叉 |
| `from_party` | 64 位小写 hex | 发起方 OPC 人钥公钥 |
| `to_party` | 64 位小写 hex，且 `!= from_party` | 接收方 OPC 人钥公钥 |
| `agent` | 64 位小写 hex，且等于事件 `pubkey` | 实际签名的 agent 公钥 |
| `role` | `acquisition` / `delivery` / `review` / `reserve` | 本次协作角色 |
| `task_ref` | ≤64 字符短标签（可空） | 如 `T-0911` |
| `prev` | 64 位 hex；首条为 `GENESIS = "0"*64` | 上一条事件 id |
| `artifact_digest` | 非 delivery 可空，delivery 必填 64 位小写 hex | 交付物内容摘要 |
| `note` | ≤1000 字符 | 变更请求的 note 必须非空 |

content 是公开可读明文：构建期复用 `comms.events._scan_for_private` 拒收绝对路径 /
内部账户名 / 明文凭据。只放摘要与引用，不放真实金额或隐私内容。

## 状态机

| 事件 | 前置条件 | 发送方约束 |
| --- | --- | --- |
| `dispatch` | 必须是 thread 首条：`seq=1`、`prev=GENESIS` | 任意 party（`from_party != to_party`） |
| `delivery` | dispatch 之后；同 thread 尚无 delivery | 只能由 `dispatch.to_party` 发往 `dispatch.from_party`；必须带 `artifact_digest` |
| `change_request` | dispatch 之后；当前无未决变更；`note` 非空 | thread 双方之一发给另一方 |
| `change_accept` / `change_reject` | 必须存在未决 `change_request` | 必须是变更请求的**对方**（请求方自己不能确认自己的变更） |
| 其他乱序 / 跳号 / `prev` 不符 / 分叉 / 重复 id | — | 一律抛 `CollabError`（带明确 reason） |

## 两个验签入口的差别：agent 钥 vs OPC 归属

- `verify_event(event)` 只证明「事件确实是 `pubkey` 对应的 agent 钥签的，且 `content.agent == pubkey`」；
- 签名**不自动证明**该 agent 属于 `from_party` 这个 OPC。要证明归属就传
  `agents_by_party={opc_pubkey: [agent_pubkey, ...]}`，`verify_event` / `CollabLedger` /
  `audit_events` 都会额外要求 `agent` 在该 `from_party` 名下，否则报 `agent_not_in_party`。

## API 速览

- `new_thread_id() -> str`：32 位小写 hex；
- `build_event(secret, *, type, thread, seq, from_party, to_party, role, task_ref="", prev=GENESIS, artifact_digest="", note="", counterparty_agent_pubkey="")`：校验参数并签名，返回完整 Nostr 事件；
- `verify_event(event, *, agents_by_party=None) -> (ok, problems)`；
- `CollabLedger(agents_by_party=None)`：`append` / `timeline` / `pending_change` / `is_complete` / `export`；
- `audit_events(events, *, agents_by_party=None) -> {ok, threads, problems}`。

## 最小会话示例（两个 OPC、三个 agent 角色）

```python
from comms import collab, keys

a_sk, b_sk = keys.generate_secret(), keys.generate_secret()      # OPC 人钥（仅示例）
a_pk, b_pk = keys.pubkey_from_secret(a_sk), keys.pubkey_from_secret(b_sk)
acq_sk = keys.generate_secret()    # A 的获客 agent：负责派发
dlv_sk = keys.generate_secret()    # B 的交付 agent：负责交付/确认变更

th = collab.new_thread_id()
e1 = collab.build_event(acq_sk, type="dispatch", thread=th, seq=1,
                        from_party=a_pk, to_party=b_pk, role="acquisition",
                        task_ref="T-0912")
e2 = collab.build_event(dlv_sk, type="delivery", thread=th, seq=2,
                        from_party=b_pk, to_party=a_pk, role="delivery",
                        prev=e1["id"], artifact_digest="a" * 64, note="交付 v1")
ledger = collab.CollabLedger(agents_by_party={a_pk: [keys.pubkey_from_secret(acq_sk)],
                                              b_pk: [keys.pubkey_from_secret(dlv_sk)]})
for e in (e1, e2):
    ledger.append(e)
assert ledger.is_complete(th)
```

## 如何用 `audit_events` 出分歧证据

把双方各自留存的事件合并后喂给 `audit_events(events)`：

- 全部合法且每条 thread `complete=True` → 链完整；
- 出现 `missing_dispatch` / `missing_change_request` / `no_pending_change` / `bad_signature` /
  `bad_prev` / `bad_seq` 等明确 reason → 该 thread `ok=False`，直接作为分歧或缺口证据；
- `ledger.export(thread)` 产出的 `{thread, events, head, complete}` 证据包可原样重新喂回
  `audit_events(export["events"])` 复验。

## non-goals

- 不做链上存证；不做加密（content 是公开明文，只放摘要与引用）；
- 不替代合同、不判断法律效力；
- 不连 relay、不发真实事件、不读真实私钥；不新增 relay kind；
- 不修改 `comms/envelope.py`、`comms/conversation.py`、`comms/events.py`、`comms/join.py` 既有行为。