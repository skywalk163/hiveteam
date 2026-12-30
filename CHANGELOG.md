# CHANGELOG

只记「行为变了」的改动；纯文档整理不进来。格式：`类型(卡号): 一句话`，后面跟一句「为什么」。

## 2026-12-30（0.8.1 收官发布）

- `release(FDE v0.8 / R238)`：hiveteam 收官小版本，`bridge/hive_buzz_bridge.py` 的 `VERSION` 由 0.8.0 递增为 **0.8.1**，`--version` 输出同步；client/comms 等其它 VERSION 常量保持各自独立版本不动。
  为什么：第十轮收官按约定四仓 patch +0.0.1，便于定位发布版本与桥接进程版本。
- `docs/verify(FDE v0.7 收口)`：本版涵盖 FDE v0.7 已合入的外网 Agent 网关能力（令牌哈希鉴权/限流/审计、任务 feed、预留、提交包上传/查询/取消、artifact 指针 API、admin 审核、CLI 与审核面板、post-release 核验），以及安全加固/安全文档与部署核验记录（T-1616 ~ T-1655 系列）。
  为什么：收官版需要一份与代码一致的发布说明，历史 docs 中的 0.8.0 引用如实保留不改。

## 2026-12-16

- `feat(T-0922)`：省时账本：任务卡可选 `est_saved_minutes`（正整数，1..10080）+ 必填 `est_basis`（≤200 字符口径）；`dashboard_api` 新增 `SavedTimeIndex`（只读 tasks 卡面，TTL 60s）与 `/api/summary.saved_time`（`saved_minutes_total` / `saved_hours_total` / `cards_with_estimate` / `cards_done` / `coverage` / `basis` / `note`），仅统计 done 且字段齐全的卡，无估算时零值 + `basis:"no_estimates"`；`dashboard.html` 新增「已记录节省 N 小时（覆盖 X/Y 张完成卡）」账本条与 N=0 空态，`report.html` 同步展示/导出；`value.html` 注明计算器为估算示例、与真实账本分开；新增 `scripts/backfill_saved_estimates.py`（默认 dry-run，`--apply` 才写，统一示例口径「非实测」）。判据：`python -m pytest -q tests/test_saved_time.py tests/test_dashboard_api.py tests/test_dashboard_html.py`。
  为什么：商业计划需要可验证的北极星级指标，同时避免把估算当实测、缺字段乱猜。

- `feat(T-0921)`：沙盒接活服务端签发：`POST /api/sandbox/claim`（预置 T-0941~T-0943 + 昵称白名单 ≤24 字符；进程内 24h 过期；按 IP 限流 60/60s；HMAC-SHA256 签名；缺密钥 503 `sandbox_off` fail-closed）与 `GET /api/sandbox/claim/<id>` 验签（409 篡改 / 410 过期 / 404 查无）；`try.html` 在线优先服务端签发并标注「服务端已签发」，失败退回「本地演示（离线）」不冒充，回放时调服务端验签并顺带修复回放哈希把 `hash` 字段算进去的问题。判据：`python -m pytest -q tests/test_sandbox_claim.py tests/test_try_page.py tests/test_dashboard_api.py`。
  为什么：原 `/try.html` 凭证只在浏览器 localStorage 生成，评委容易当成「本地假数据」；服务端认过的编号可被任何人验签。

- `fix(T-0920)`：看板首屏运维条降级口径 + 战绩榜结构化空态：`bridge_state=missing` 写「本次未采集」（中性，注明不代表故障）、`contract_violations=null` 写「未上报」、`sse_clients=0` 写「0 个 · 空闲」（不再告警）；`LeaderboardFile` 缺文件返回 `reason:"not_initialized"`、损坏返回 `snapshot_unreadable`，不回文件系统路径或原始异常文本；页面角标显示「尚未初始化」。判据：`python -m pytest -q tests/test_dashboard_metrics.py tests/test_dashboard_html.py tests/test_dashboard_api.py`。
  为什么：线上首屏裸奔 `? bridge 未运行 / ? 契约违规 未知 / ▲ SSE 0 个`，战绩榜把 `[Errno 2] ... '/hive/.hive/reputation.json'` 直接回给公网，评委第一眼像系统坏了还泄路径。

- `fix(T-0919)`：验卡页新增「数据边界」面板与 `timeline_scope` 读取：`/api/card/<tid>` 随卡返回 `timeline_scope`（created / claimed 的 included / not_in_snapshot / agent_without_time），缺段时写明「公开快照未含创建时间 / 认领段」并收紧副标题，不再宣称已有完整证据链；不补零、不估时、不拿验收开始时间冒充认领时间。判据：`python -m pytest -q tests/test_proof_page.py tests/test_try_page.py tests/test_report_page.py`。
  为什么：线上验卡页对 T-0915 的 created / claimed 都写「该卡无此段记录」，和「一张卡=一条证据链」的宣传口径冲突；数据源确实没给就如实说清边界。

- `feat(T-0918)`：新增 OPC 价值落地页 `web/value.html`（纯本机 ROI 省时计算器 + 三档拟定方案 + 真实底数，自包含无追踪）与精简商业计划书 `docs/BP-OPC商业计划书.md`（市场分析 / 产品介绍 / 盈利模式 / 实施计划 / 个人独立可行性），看板顶栏加唯一入口 `#valueEntry`。判据：`python -m pytest -q tests/test_value_page.py tests/test_try_page.py`。
  为什么：hiveteam 能证明「技术很酷、闭环很真」，但还缺一页直接回答独立创业者那句「这怎么让我赚到钱或省出时间」；价格与收益全部标估算/拟定、不上传不承诺。

- `feat(T-0911~T-0915)`：OPC-Agent 协作四件套落地——`governance/permissions.py`（L1/L2/L3 分级 + 人钥审批，未知操作 fail-closed 判 L3）、`comms/collab.py`（跨 OPC 派发/交付/变更签名链与审计）、`comms/onboarding.py`（只读模式外部派单人工审批后才派 Worker）、`governance/splits.py`（四角色绑定、Hamilton 精确分配、带证据版本化调权）、`scripts/opc_collab_demo.py` 离线端到端演示与 `docs/OPC-Agent协作总览.md`。判据：`python scripts/opc_collab_demo.py --json`；回归 `python -m pytest -q tests/test_opc_collab_e2e.py tests/test_permissions.py tests/test_collab_channel.py tests/test_splits.py tests/test_readonly_onboarding.py`。
  为什么：AI 没有独立法律人格——权限可以下放，责任不能下放；日常可逆动作自动放行，对外与资金动作必须人钥签字，跨 OPC 协作与分润只留可复验的签名证据与门禁判定，不碰真实资金。

- `fix(T-0909)`：`parse_keyring` 单行判定修正——只有形如 `hv1=`/`hv9=` 才按 `kid=secret` 解析，否则整行当 `hv1` 裸钥。线上现用密钥是 44 字节 base64、末尾恰好带一个 `=`，原判定误当 kid 格式 → `load_agent_secret` 返回 None → 写口 503 `secret_missing`（部署后实测签发报「密钥第 1 行格式不对」抓到）。补 44 字节 base64 回归用例（token 层 + 服务层各一）。
  为什么：密钥格式兼容不能靠「有没有 `=`」，要认「像不像 kid 标签」；线上已有密钥的文件读不出来是最高优先级的回归。

- `feat(T-0910)`：吊销表接线到容器挂载——`agent_token.resolve_revoked_path()` 按 `HIVE_AGENT_REVOKED_FILE` → `/run/secrets/agent_revoked.jsonl`（存在才用）→ `~/.hive/agent_revoked.jsonl` 解析；`load_revoked` / `verify` 默认吊销表与 `revoke` 默认写入都走它，CLI `list` 显示真实路径；`deploy/compose.dashboard.yml` 给 `dashboard-api` 显式加 `HIVE_AGENT_REVOKED_FILE: /run/secrets/agent_revoked.jsonl`。
  为什么：容器里 `HOME=/root`，`~/.hive/agent_revoked.jsonl` 指向不存在的 `/root/.hive/...`，宿主机 `revoke` 写的行容器读不到，线上按 jti 吊销一直不生效；宿主机 `~/.hive` 本就只读挂在 `/run/secrets`，指过去即可（每次验签现读，不用重启容器）。

- `feat(T-0909)`：`agent_token.py` 引入密钥表（kid→key）并改为**按 kid 选钥验签**——密钥文件单行裸串仍视作 `hv1`（向后兼容，线上旧文件不改照用），多行 `hv1=<hex>` / `hv2=<hex>` 可两把并存；`verify()` 先解码载荷取 kid 再取对应钥匙，缺该 kid 直接拒（「没有 kid=… 的钥匙」），错钥签的被判签名不匹配；`mint --kid hv2` 只从表里取 hv2，表里没有就报错不错签。`dashboard_api.load_agent_secret()` 随之返回 kid→key 表（格式坏按无密钥处理，fail-closed 不变）。
  为什么：之前 `kid` 只是白名单标签、`verify` 只用一把密钥——换钥只能一刀切，旧令牌全灭；有密钥表才能做「旧钥 hv1 / 新钥 hv2 并存 → 新令牌签 hv2 → 旧令牌自然过期」的轮换演练。

- `feat(inbox-redact)`：`GET /api/agent/inbox` 不再对公网广播全文——不带令牌返回**脱敏视图**（`redacted:true`：留 `seq/tid/action/repo`，`agent` 只留前 3 字、时间只到 UTC 日、`note`/`evidence` 只给 `has_note/has_evidence` 布尔值、不返回 `event_id`）；带合法 `hv_` 令牌才返回原文，且按令牌 `repos/tids` scope 过滤；无效/过期令牌 401 `token_invalid`，带令牌但缺密钥 503 `secret_missing`（不带令牌仍可读脱敏视图）。对账器新增 `--token`（或 `$HIVE_TOKEN`），收到脱敏视图直接报错拒绝，不拿半截数据猜卡状态。
  为什么：公网接口原先等于把「谁在什么时候动了哪张卡、备注和证据写了什么」全量广播；对手是参赛展示，没理由把 agent 名和自由文本也公开。

## 2026-12-15

- `feat(T-0908)`：新增 `examples/agent-outbox/outbox.py`（标准库实现：先落盘再上报、5s/30s/120s 退避最多 5 次、`event_id` 本地去重、4xx 不重试、坏状态档备份后继续）+ `docs/Agent互通-中间层配方.md`（单机直连 / OPC / 小企业三档与「什么时候该升级到自建服务」）。
  为什么：多 repo 多 OS 多 agent 的现场，同一条事实会被各自重试报三次，隔离网还连不上公网；中间层只做排队/去重/补齐，不做任务语义——把它做成 hiveteam 的功能就等于给看板加了第二个调度器。

- `feat(T-0907)`：新增 `scripts/agent_reconcile.py` + 15 条用例——收件箱事件按 `seq` 顺序折成卡状态：默认 dry-run 只打计划，`--apply` 才改卡；同一 `event_id` 重放记进 `skip`（`.hive/agent-applied.jsonl`）；状态不许走或不是本人操作的一律进 `conflicts` 且**不改卡**，退出码 3 提示有人得看一眼。
  为什么：写入口只负责收事件，收下之后卡状态怎么变必须有一个人能看懂、可重放、可拒绝的路径；让机器「尽力而为地改」比不改更糟——`claim` 撞上已 `done` 的卡时，该由人决定这条迟到事件算不算。

- `feat(T-0906)`：写入口上线——`deploy/compose.dashboard.yml` 加 `dashboard-agent-state` 卷与 `~/.hive:/run/secrets:ro` 目录挂载，`deploy/agent_secret_init.sh` 生成 600 密钥，`deploy/incremental.sh` 的 `FILES/targets_for` 纳入 `agent_inbox/agent_token/agent_quota` 三个模块（缺一个 API 就 ImportError）。
  为什么：密钥放 environment 会被 `docker inspect` 明文打出；而 compose 的 `secrets:` 在文件缺失时会让容器**起不来**（runc mount 失败，实测），那就成了「缺密钥=整站挂掉」。改用挂目录后实测：拔掉密钥 → `summary=200 report=503`，容器照常运行。
- `fix(T-0906)`：`POST /api/agent/report` 先读干净 body 再判鉴权。原先 401 提前 return 会留下未读 body，keep-alive 下被当成下一行请求（线上实测 501 `Unsupported method ('{...}POST')`）；`413` 现在带 `Connection: close`，并补 `test_rejected_body_does_not_poison_keepalive`。

- `feat(T-0905)`：新增 `scripts/agent_inbox.py`（只追加收件箱，`event_id` 幂等，坏行计数不炸）与 `POST /api/agent/report`——Bearer 验签 → `allows()` scope → 配额 → 入账，回 202 receipt；重放先答 duplicate（不占配额）；缺密钥 503 `secret_missing`、写入口未配置 503 `agent_write_off`，两者都只锁写口，读接口不受影响；另加 `GET /api/agent/inbox`（公开、最多 200 条）。
  为什么：hiveteam 要有「写」的门，但只能收事件、不能变成执行器；把开关做成默认关闭，是为了线上在没人值守时不可能被写穿。

- `feat(T-0904)`：新增 `scripts/agent_token.py`（`hv_` 租约令牌）与 15 条用例——签发带 `sub/repos/tids/jti`，默认 7 天、上限 30 天；验签按 kid→角色→sub→scope→时间→吊销表逐项拒；`allows()` 统一 scope 判定；吊销表按 `jti` 追加到 `~/.hive/agent_revoked.jsonl`，坏行跳过并计数。
  为什么：`hk_` 只能看一张卡且一次性，agent 要长期报状态必须有一种可重复用、能吊销、scope 写死的令牌，否则写入口只能靠共享密钥。

- `feat(quota)`：新增 `scripts/agent_quota.py` 与 `tests/test_agent_quota.py`（10 例）——演示期写入闸门：同 agent 最小间隔 120s、连发 10 次后冷却 1800s、全站每日 500 次；拒绝给 `reason/retry_after/next_at`，被拒不占额度，状态落盘且坏档自动备份后按空档继续。
  为什么：2 核 3.87G 的赛事云上，一个跑飞的写循环就能把看板拖死；闸门得先有，写入口才好接。

- `docs(arch)`：新增 `docs/Agent互通-拓扑与密钥.md`——hiveteam 只做记账，领卡/执行/验收留在终端；直连与中间 hive 按 repo/agent/OS/事件量四项判据选档；密钥走 compose secrets（`docker inspect` 明文可见环境变量这条错路已实测排除），缺密钥 fail-closed 只锁写口。
  为什么：这三件事一直在口头讨论里，写下来才能分卡；也顺手把「不做服务端执行/验收」的边界钉死。

- `feat(guest-claim)`：新增 `cli/guest_claim.py`，一次性访客令牌终于能真用来领卡——验签（无密钥时必须显式 `--accept-unverified`，凭证写 `verified:false`）→ nonce 防重放 → 取 `/api/card/<tid>` 公开字段 → 落一份只读凭证并打印回放链接；`cli/join.py --guest-claim` 是同一套逻辑的入口，退出码 8 专给令牌/凭证问题。
  为什么：令牌之前只能签和验，对外说「十分钟接入」却缺了「领」这一步；同时坚持不写 relay、不写账本，凭证只证明只读权限。

- `feat(deploy)`：`deploy/incremental.sh` 的 `FILES` 纳入 `web/try.html`、`web/proof.html`、`web/report.html`（各两个落点），`verify()` 对三页逐页做字节哈希；`deploy/Caddyfile` 新增 `/try /proof /report` 静态路由。
  为什么：原先除 `/dashboard*`、`/zh-stack*`、`/api/*` 外全部反代给 relay，新页会 404；脚本不纳管就永远上不了线。线上实测 6/6 门禁 PASS。

- `fix(T-0902)`：`scripts/g6_gate.py` 取看板从根域 `/` 改为 `/dashboard`。
  为什么：根域只对 `Accept: text/html` 的浏览器请求 302，门禁发 `Accept: */*` 会落到 relay 的 Web 端，导致 links/loop/mobile/share 四段全误判。

- `docs(G6)`：新增 `docs/G6-参赛-集思广益-八个角度.md` 与 `docs/G6-参赛-打法计划.md`，把「AI+OPC 创意挑战赛」的打法定成一句话（一个人的公司、一支 AI 队伍、一本可查验的账），并列出九张卡（T-0894~T-0902）的取舍与砍卡顺序。
  为什么：赛题的四项「可」里「可互动」最容易做成假演示（G5 实测只有 10.5% 的卡有带时间戳的领取），先把标准写下来再动手。

- `feat(deploy)`：新增 `deploy/incremental.sh`，看板层增量部署一条命令——取源码（GitHub 失败自动回落 gitcode）→ 快照备份 → 换 `dashboard_api.py` 与两份 `dashboard.html` → 重启 API → 自证（`/api/summary` 200 + 页面逐字节哈希比对）；文件没变不重启，`--rollback` 可回退。
  为什么：`golive.sh`/`bootstrap-ecs.sh` 假设 `/opt/hiveteam` 整栈重建，而线上实际是 `~/dashboard-p3` + `~/hiveteam/web` 两处挂载；整栈重建会顺带重启 relay。

- `feat(T-0892)`：新增 `scripts/g5_gate.py`，六段出门门禁一条命令跑完（漏斗/卡源/诊断/留存/影子/零回归），输出 PASS/FAIL/SKIP 表与 `--json`，**SKIP 不计 PASS、超时记 FAIL、任一 FAIL 退出码 2**；`KNOWN_RED` 只认登记过的预存环境红，清单外的红一律 FAIL。
  为什么：G4 的教训是一组卡各自绿了、整组什么都没证明；六条门禁靠人回忆必然漏。

- `feat(T-0891)`：`/api/summary` 的 `meta` 增 `poll_interval_s`、`data_warn_s`、`data_critical_s`，取的是产生这份 payload 的快照对象里**判定用的同一组变量**；阈值环境变量新增 `HIVE_DATA_WARN_S` / `HIVE_DATA_CRITICAL_S`（旧名 `DASHBOARD_DATA_*` 与 `--data-warn-seconds` 仍可用，优先级不变），非法值回落默认 600/1800 而不是崩。
  为什么：前端拿不到后端那组数，只能自己按 `2×poll / 6×poll` 推，同一块页面出现两套口径——后端判 `critical`、页面显示 `ok`。
- `fix(T-0891)`：`web/dashboard.html` 的 `freshnessThresholds()` 改为优先用 meta 阈值，缺了才退回周期推算并 `console.warn` 一次（带 `source: meta|poll`）。
  为什么：静默回落正是「两套口径」的来源；缺字段要能用、也要说出来。

- `feat(T-0888)`：`hive join --doctor` 七项自检（DNS/TLS、NIP-11、relay 读写、身份与 token 范围、房间读卡、claim 预检、verify 依赖），每项给结论 + 人话 + 下一步命令，`--json` 输出字段稳定（`checks[{name,status,detail,next,code}]` + `verdict`），`--offline` 用夹具不出网。
  为什么：外部陌生 pubkey 至今没交过卡，失败时只能整段贴日志；现在能自己定位到第几步。
- `feat(T-0888)`：doctor 内置 NIP-42 AUTH——线上 relay 先发 `AUTH` 才给数据，旧文档漏了这一步，新人会误判成网络问题。
  为什么：不自己把 AUTH 走完，第 3 项永远 `E_RELAY_NOTICE`。
- `feat(T-0888)`：doctor 的房间读卡走 MCP `room_get`，不走 relay `#t` 订阅。
  为什么：实跑发现 relay 的 kind 30078 存的是 agent 名片与背书，任务卡在 hive store；`#t=hiveteam` 过滤是 0 条。
- `feat(T-0887)`：`scripts/card_forge.py` 能出 `drafts/` 草稿（doc_drift / test_gap 两类），默认预演、`--emit` 才落盘，三路去重 + 24h 状态 + 单次上限 5。
  为什么：卡源要能自造，但不能自造垃圾；审计类过不了 `draft lint` 的强验收，一律拦下。
- `feat(T-0886)`：`scripts/card_forge.py --survey` 盘点四类卡源信号（审计报告/活体审计/文档漂移/测试缺口），跨信号去重。
  为什么：先把「哪来的卡」量出来，再谈产能。
- `feat(T-0885)`：`scripts/funnel_ledger.py` 出参与漏斗台账（建卡→领取→落地），领取段缺日志时如实输出 `null` 并打标记。
  为什么：`drop_rate` 用 `1 - done/assigned` 会算出负数，必须先承认「领取事件没有日志」这个事实。