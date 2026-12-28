# AI 模拟外部 OPC 端到端 clean-room 试测记录（T-1360）

## 0. 身份声明（诚实口径，先读）

- 执行者：**AI agent**（代号 `ai-opc-cleanroom-1`，豆包 MainAgent 在 doubao-win 执行机上运行）。**不是真人**。
- 本记录是 **AI 模拟**外部 OPC 的先行试测，用来提前暴露卡点；**不替代 T-0729 的真人判据**（`docs/真人试测-记录.md` §6 仍为未完成）。
- 执行期间是否读过仓库文档：**读过**（例外如实写：执行者同时是 hiveteam 仓库的实现方，本会话中读过 `web/proof.html`、`web/try.html` 相关公开页、`examples/demo-agent/README.md`、`examples/demo-agent/defaults.json` 字段说明、`scripts/dashboard_api.py` 等仓库内文档/源码）。因此**不是严格 clean-room**；除公开入口 HTTP 请求外，本记录所有结论只引用公开页面/公开接口的原文与响应，**未使用任何生产令牌、未写生产卡**。
- 日期/时区：2026-12-28，Asia/Shanghai（UTC+8）；沙盒凭证时间为 UTC（`2026-12-28T08:30:03+00:00` = 北京时间 16:30:03）。
- 公开入口 URL：`https://hiveteam.quye.com`（`/dashboard`、`/try.html`、`/agents.html`、`/proof.html?tid=...`）。
- 执行环境：Windows 10 本机 Python 3（`urllib` 标准库，无 Cookie/无登录）+ 仓库自带 Demo Agent CLI（`examples/demo-agent/agent.py`，公开演示凭据 demo-bot，只进收件箱）。
- 试测者代号：`ai-opc-cleanroom-1`。
- 提示次数：**0**（未向维护者要任何口头提示；仅按公开页面原文操作）。
- 是否触碰生产：**否**（未写生产卡、未申请生产令牌、未提交任何生产数据；仅 1 次 `POST /api/sandbox/claim` 沙盒演示领取（页面明示「不会真的派活」「不写 hive 账本」）+ 只读 GET/CLI 登录校验与列表）。

## 1. 逐段计时与原文摘录

| 段 | 做什么 | 实测耗时 | 结果 |
|---|---|---|---|
| ① 看懂定位 | 打开 `/`、`/try.html`、`/agents.html`、`/dashboard` | 1417ms + 232ms + 237ms + 328ms ≈ **2.2s** | 200 OK；能看懂「看板 / 沙盒接活 / 接入 Agent」三类入口 |
| ② 领卡 | `POST /api/sandbox/claim` + `GET /api/sandbox/claim/<id>`；另试方式 A Demo Agent `login`/`list` | 276ms + 144ms + 952ms + 765ms ≈ **2.1s** | 沙盒签发成功（201，`issued:true`，24h）；Demo Agent 登录成功但无任务可领 |
| ③ 执行 | 读 `GET /api/tasks.json`、Demo Agent `status`、`GET /api/card/T-0941` | 168ms + 725ms + 157ms ≈ **1.1s** | 公开任务目录 `total_ready: 0`；沙箱明示不产生真实提交，无真实任务可执行 |
| ④ 交付 | 尝试按公开页面找交付入口（`/try.html` 仅有领取接口；`/agents.html` 方式 A 的 `submit` 需先有任务号且只进收件箱） | 0ms（无可用公开交付接口） | **未完成交付**：沙箱无 submit 接口；Demo Agent 无任务可领 |
| ⑤ 在公开看板/验卡页看到自己的证据 | `GET /api/card/T-0941`、`GET /proof.html?tid=T-0941` | 157ms + 232ms ≈ **0.4s** | **看不到自己的证据**：`/api/card/T-0941` 返回的是另一张真实卡（lightharness），与沙箱任务「修复一个测试缺口」不一致 |

实测 HTTP/CLI 耗时合计约 **5.3 秒**（不含模型思考与离线整理）；从领到卡到写完本记录端到端约 **3 分钟**（16:29 → 16:32 +08:00）。

### ① 看懂定位（原文摘录）

- `GET https://hiveteam.quye.com/` → 200，`text/html; charset=utf-8`，136778 bytes，1417ms，`<title>蜂巢任务看板 · 系统在干什么</title>`。
- `GET https://hiveteam.quye.com/try.html` → 200，21750 bytes，232ms，`<title>5 分钟试一次 · 蜂巢沙盒接活</title>`；页面原文：
  > 「这是演示，不会真的派活给我们的 agent。」
  > 「在线时编号由服务端签发并做 HMAC 签名（只存内存、24 小时自动过期，不写 hive 账本）；连不上服务端时退回「本地演示（离线）」，页面会明确标注，不冒充已签发。」
- `GET https://hiveteam.quye.com/agents.html` → 200，18023 bytes，237ms，`<title>接入 Agent · 蜂巢小队 hiveteam</title>`；页面原文：
  > 「公开演示凭据仅限演示：只授权 demo-bot / 只授权 hiveteam / 写入只进收件箱、不改卡状态 / 30 天上限到期轮换（本轮演示令牌到 2027-01-21）、可吊销（agent_token.py revoke），不得用于生产。」
- `GET https://hiveteam.quye.com/dashboard` → 200，136778 bytes，328ms，`<title>蜂巢任务看板 · 系统在干什么</title>`（与 `/` 同页）。

结论（①）：外部人不用解释能看懂「这是看板 + 沙盒试玩 + 接入文档」；但 `try.html` 已明说只演示、不派真活。

### ② 领卡（原文摘录）

- `POST https://hiveteam.quye.com/api/sandbox/claim`，请求体 `{"tid":"T-0941","who":"ai-opc-cleanroom-1"}` → **201**，276ms，475 bytes；响应（`sig` 已脱敏，不落盘）：

```json
{
  "ok": true,
  "issued": true,
  "payload": {
    "v": 1,
    "id": "try-93dba3db265fbc1a",
    "tid": "T-0941",
    "title": "修复一个测试缺口",
    "who": "ai-opc-cleanroom-1",
    "claimed_at": "2026-12-28T08:30:03+00:00",
    "expires_at": "2026-12-29T08:30:03+00:00",
    "submit_shape": "补 3 条反例用例，判据命令退出码 0",
    "issued_by": "server",
    "note": "sandbox-server-issued"
  },
  "sig": "<已脱敏：64 字符 HMAC 签名，不写入记录>",
  "verify_url": "/api/sandbox/claim/try-93dba3db265fbc1a"
}
```

- `GET https://hiveteam.quye.com/api/sandbox/claim/try-93dba3db265fbc1a` → **200**，144ms，`{"ok":true,"valid":true,"payload":{...同 payload...},"sig":"<已脱敏>"}`（页面原文对应：「服务端验签通过：编号在服务端沙盒存在（24 小时内）且签名一致。」）。

### ③ 执行（原文摘录）

- `GET https://hiveteam.quye.com/api/tasks.json` → 200，168ms，原文：
  `{"generated_at":"2026-12-28T08:30:04+0000","data_generated_at":"2026-12-28T08:25:02+00:00","total_ready":0,"count":0,"limit":50,...,"tasks":[]}`
- 方式 A（Demo Agent，公开演示凭据）：`python examples/demo-agent/agent.py login` → 952ms，原文「已登录 agent=demo-bot repo=hiveteam base_url=https://hiveteam.quye.com」；`... list --limit 10` → 765ms，原文「没有匹配的任务。」；`... status` → 725ms，原文「本地 claims=0 submits=0 / 服务端收件箱事件=2」。
- `/try.html` 对执行的原文说明：
  > 「演示不产生真实提交；真链上会是：补 3 条反例用例，判据命令退出码 0」
  > 「本次演示：…真链写入：results/<tid>.json + 事件 submit（含 head、verify、summary）」

结论（③）：外部 OPC 拿不到可执行的真实任务（公开目录 `total_ready: 0`），沙箱也不提供真正执行/提交的通道；本段**无法真实执行**。

### ④ 交付（原文摘录）

- `/try.html` 全页脚本只出现两个接口：`POST /api/sandbox/claim`、`GET /api/sandbox/claim/<cid>`；**没有任何 submit / report 接口**。页面原文：
  > 「这三步在验卡页是同一份数据：/proof.html?tid=<卡号>。演示页不写库，所以第三步永远显示「待真实验收」。」
- `/agents.html` 方式 A 的 `submit` 说明原文：
  > 「它只报告事件，不直接改任务卡状态」「写入：POST /api/agent/report（成功返回 202，事件进入收件箱）」「公开演示凭据仅限演示：…写入只进收件箱、不改卡状态」
- 因无任务可领（③）+ 沙箱无交付入口，**本段没有产生任何可交付证据**（无提交、无 202 receipt、无公开可查记录）。

### ⑤ 在公开看板/验卡页看到自己的证据（原文摘录）

- `GET https://hiveteam.quye.com/api/card/T-0941` → **200**，157ms，原文：

```json
{
  "id": "T-0941",
  "title": "原生编译 Phase 4b：安全降级门禁、原生崩溃落盘诊断、真实 API 发布验收与 src 全量回归",
  "state": "done",
  "owner": "",
  "priority": "P1",
  "repo": "lightharness",
  "series": "lh-native-compile",
  "updated_at": "",
  "finished_at": "",
  "verify": [],
  "depends_on": ["T-0940"],
  "timeout_minutes": 180,
  "claim_agent": "",
  "result_agent": "",
  "commit": "",
  "result": "",
  "timeline_scope": {
    "created": "not_in_snapshot",
    "claimed": "not_in_snapshot",
    "source": "hive-status+result",
    "note": "本页数据源是 /api/card 的公开快照（状态 + 结果记录）：历史 created / claimed 若未入库，就如实写「该卡无此段记录」，不补零、不估时、不拿验收开始时间冒充认领时间。"
  }
}
```

- `GET https://hiveteam.quye.com/proof.html?tid=T-0941` → **200**，232ms（页面壳；实际内容由同源 `/api/card/T-0941` 现取 → 显示的是上面这张 lightharness 真实卡，不是沙箱任务「修复一个测试缺口」，也查不到 `ai-opc-cleanroom-1` / `try-93dba3db265fbc1a`）。
- 另：线上 `/proof.html` 为旧部署（14161 字符，未见 T-1367 的「怎么读这一页」/「下载证据包」与 T-1370 的「导入本地证据包」；仓库版 33134 字节），外部人目前看不到新版自解释与证据包入口。

结论（⑤）：**在公开看板/验卡页看不到自己的证据**；沙箱任务编号 T-0941 在公开接口上是另一张真实卡（卡号冲突）。

## 2. 卡点清单

| # | 现象 | 页面/接口原文 | 归卡或建议 | 是否阻断 |
|---|---|---|---|---|
| 1 | 沙箱演示任务编号与真实卡号冲突：`/try.html` 的 T-0941 是「修复一个测试缺口」，公开 `/api/card/T-0941` 是 lightharness 的「原生编译 Phase 4b：…」done 卡 | `/try.html`: `tid: "T-0941", title: "修复一个测试缺口"`；`GET /api/card/T-0941` → `"title":"原生编译 Phase 4b：安全降级门禁、原生崩溃落盘诊断、真实 API 发布验收与 src 全量回归","repo":"lightharness","state":"done"` | 归卡：`/try.html` 沙箱演示（建议新卡：沙箱演示任务使用专用前缀 `try-` 编号或明显非真实卡号，不与真实 `T-` 卡号冲突；并在页面标注「演示编号不对应真实卡」） | 是（⑤） |
| 2 | 公开任务目录为空，外部无法领到真卡：`/api/tasks.json` 返回 0 张 ready；Demo Agent `list` 无任务 | `{"total_ready":0,"count":0,"tasks":[]}`；Demo Agent：「没有匹配的任务。」 | 归卡：运营/派单（建议新卡：公开体验池保留 N 张标注「演示/可领」的 ready 卡，或 `/try.html` 明确写「当前仅沙箱演示，无真实可领任务」） | 是（②） |
| 3 | 沙箱没有「交付」接口，演示不产生真实提交 | `/try.html`：「演示不产生真实提交；真链上会是：补 3 条反例用例，判据命令退出码 0」「演示页不写库，所以第三步永远显示『待真实验收』」；全页只有 `/api/sandbox/claim` 与 `/api/sandbox/claim/<id>` | 归卡：沙箱前端/后端（建议新卡：沙箱演示补「交付」步骤并让演示凭证与交付摘要公开可查；或在页面顶部一句话写清「本沙箱只到领卡，不含交付/验收」） | 是（④） |
| 4 | 交付结果公开不可见：方式 A 的 Demo Agent 只写入收件箱，不改卡状态，收件箱也不是公开看板/验卡页 | `/agents.html`：「公开演示凭据仅限演示：…写入只进收件箱、不改卡状态」；`README`：「它只报告事件，不直接改任务卡状态」 | 归卡：Agent 收件箱公开视图/验卡页（建议新卡：给 demo-bot 收件箱一个公开只读页或可核链接，让外部人能看到自己提交的证据） | 是（⑤） |
| 5 | 线上 `/proof.html` 为旧版部署，缺少 T-1367/T-1370 的独立可读、证据包下载与导入入口 | 线上 `/proof.html?tid=T-0890` 14161 字符，无「怎么读这一页」/`downloadBundle`/`bundleFile`；仓库版 33134 字节 | 归卡：部署（建议：把 T-1367/T-1370 合入后的 `web/proof.html` 发布上线） | 否（不阻断本次领卡路径，但影响外部「看懂 + 带走证据」） |
| 6 | 沙箱凭证内存态 24 小时过期、不写 hive 账本，事后复核有时效 | `/try.html`：「在线时编号由服务端签发并做 HMAC 签名（只存内存、24 小时自动过期，不写 hive 账本）」 | 归卡：T-0729 真人试测记录中注明（试测需在 24 小时内截图/保存回放链接）；不另开卡 | 否 |

## 3. 结论

- 结论：**不通过**（外部 OPC 端到端闭环在「④ 交付 → ⑤ 在公开看板/验卡页看到自己的证据」两步走不通；不是环境不可达——公开入口与沙箱签发都 200/201 可用，而是公开演示路径缺交付接口且沙箱任务编号与真实卡号冲突）。
- 依据：见 §1 计时与原文；① 看懂定位可完成（4 个入口均 200）；② 领卡只能拿到沙盒凭证（POST 201 `issued:true`）或 Demo Agent 登录（无任务可领）；③ 公开任务目录 `total_ready: 0`；④ 公开页面无沙箱交付接口、Demo Agent 只写收件箱；⑤ `/api/card/T-0941` 是 lightharness 的另一张真实卡，看不到 `ai-opc-cleanroom-1` 的任何证据。
- 建议：优先修卡点 1、3（外部人按公开指引走会立刻撞到「卡号对不上」和「不能交付」），再看 2、4、5；修完后重跑一次本 AI 模拟试测，再进入 T-0729 真人判据。

## 4. 未触碰生产确认与凭据脱敏

- 未写生产卡、未申请生产令牌（未调用 `agent_token.py mint`）、未调用 `/api/agent/report`；仅 1 次沙盒演示 `POST /api/sandbox/claim`（页面明示不派真活、不写 hive 账本）与只读 GET。
- 文中所有 `sig` 字段均已脱敏；未写入任何 `hv_`/`hk_` 明文令牌、Cookie 或 Authorization 头。
- `GET /api/sandbox/claim/<id>` 返回的 `payload.id` 为公开回放编号（非凭据），可公开核对（24h 内有效）。

## 5. 复测：2026-12-28 部署 `0c168e397374` 后（`ai-opc-cleanroom-2`）

### 5.1 身份声明

- 执行者：**AI agent**（`ai-opc-cleanroom-2`，豆包 MainAgent 在 doubao-win）。**不是真人**，且同时是 T-1372~T-1374 的实现方（已读过源码/文档，**不是严格 clean-room**）；本条只证明「公开页面/接口在线上能走通」，**不替代 T-0729 真人判据**。
- 线上版本：`/api/version` = `0c168e397374`（2026-12-28T09:54:31Z 构建，见 `docs/发布后核验记录.md` §5）。
- 是否触碰生产：未写生产卡、未申请生产令牌；**调用了 1 次 `POST /api/sandbox/claim`、1 次 `POST /api/sandbox/submit`（沙盒内存演示，24h 过期）+ 1 次公开演示凭据 `POST /api/agent/report`（demo-bot 公开演示令牌，只写收件箱、不改卡状态，seq=3）**；其余均为只读 GET / Demo Agent `login`/`list`/`status`。
- 提示次数：0；耗时合计约 3 秒（不含整理）。

### 5.2 逐段结果（T-1360 五段重跑）

| 段 | 做什么 | 实测结果 | 判定 |
|---|---|---|---|
| ① 看懂定位 | `GET /`、`/try.html`、`/agents.html`、`/dashboard` | 均 200（231~305ms）；`/try.html` 30024 bytes 含「这是演示」+ DEMO-01..03；`/agents.html` 20256 bytes 含「查看回执 / 公开证据」 | 通过 |
| ② 领卡 | `POST /api/sandbox/claim {"tid":"DEMO-01","who":"ai-opc-cleanroom-2"}` + `GET /api/sandbox/claim/<id>` | 旧号 `T-0941` → **400 bad_task**（detail 明示只接受 `DEMO-01 / DEMO-02 / DEMO-03`，不对应真实卡）；`DEMO-01` → **201**，`id=try-f2f54a71a7915007`，`issued_by=server`，24h 过期；验签 `200 valid=true sig_len=64` | 通过（卡点 1 已修） |
| ③ 执行/任务上下文 | `GET /api/tasks.json`、`/api/card/T-0941` | `/api/tasks.json` 200：`total_ready=0 count=0 demo_tasks_count=3`，`demo_tasks` 为 `DEMO-01..03` 且 `demo:true`；真实 `T-0941` 仍是 lightharness 卡，与演示编号不再冲突 | 通过（卡点 2 已修：诚实空态 + 演示体验池） |
| ④ 交付 | `POST /api/sandbox/submit` | 未交付时 `GET /api/sandbox/proof/<id>` → 200 `delivery:null` + `scope_note`；缺 evidence → **400 bad_evidence**；正常提交 → **201**，`delivery.receipt_id=rc-c0081af353da`、`delivered_at=2026-12-28T09:55:45+00:00`；相同内容重复 → **200 duplicate=true 原回执**；不同内容 → **409 already_submitted** | 通过（卡点 3 已修） |
| ⑤ 公开可见 | `GET /api/sandbox/proof/<id>`、`/try.html?proof=<id>`、`GET /api/agent/receipt/<rid>` | proof 200：`tid=DEMO-01`、`who=ai-opc-cleanroom-2`、`delivery` 含 evidence/summary/delivered_at/receipt_id、`scope_note=沙箱演示证据：只存进程内存、不写 hive 账本、不是真实卡验收（不证明链上可信）。`；`/try.html?proof=<id>` 200（30024 bytes，含 `proofView`/`loadProof`/`不是真实卡验收`）；Demo Agent（公开凭据）上报 1 条演示 claim 得到 `receipt_id=rc-c33dfae3f7fc`（seq=3），无令牌 `GET /api/agent/receipt/rc-c33dfae3f7fc` → **200**，含 `note`、`agent=dem***`、`date=2026-12-28`，**不含** `event_id`/`server_ts`/`ts`；同刻 `GET /api/agent/inbox` 仍 `redacted=true`，不含 note 原文与 `event_id`；未知回执 404 `receipt_not_found`、非法回执 400 `bad_receipt_id`；`proof/try-deadbeef` 404、`proof/..%2Fetc` 400 | 通过（卡点 4、5 已修：收件箱公开回执 + 新版 `/proof.html` 28793 bytes 上线） |

- 公开证据链接（沙箱 24h 内有效）：`https://hiveteam.quye.com/try.html?proof=try-f2f54a71a7915007`。
- 演示回执号：`rc-c33dfae3f7fc`（seq=3，内容仅为测试说明；回执号是查看凭证，文档只作本次记录引用）。
- `/proof.html?tid=T-0890` → 200，28793 bytes，含「怎么读这一页」/证据包入口（T-1360 记录的旧部署 14161 字符问题已消除）。

### 5.3 结论

- **通过（限 AI 模拟沙箱演示闭环）**：T-1360 的 6 条卡点中 1/2 → T-1372/T-1373，3/4/5 → T-1374 + 本轮部署，6 为既知时效说明（24h 内存过期，仍成立）；外部 OPC 按公开页面可完成「领卡（DEMO 编号）→ 填交付证据 → 拿到回执号 → 在 `?proof=<编号>` 公开页/回执查询页看到自己的证据」。
- **边界**：这是 AI 复测、非严格 clean-room、非真人；**T-0729 的「真人 5 分钟试测（1 位非开发者，计时+卡点原话）」仍为 `未完成`**，执行包见 `docs/真人试测-记录.md` §11。
