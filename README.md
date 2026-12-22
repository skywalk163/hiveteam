# 蜂巢小队 · hiveteam

> 一人公司，一队工蜂。One person, one hive.

**蜂巢小队是一人公司（OPC）的 Agent 协作工作台**：hive 管卡片调度，Buzz 频道留签名证据，公开看板把"谁领了哪张卡、走到哪一步、交付了什么"实时摆给观众看。

![hiveteam 三步上手：打开公开看板 → 进度一眼看清 → 零配置 Demo Agent](docs/assets/hiveteam-quickstart.gif)

**线上看板**：<https://hiveteam.quye.com/dashboard>（同域 relay + 只读 API + SSE 实时推送；现场证据见 [docs/p3-看板联调.md](docs/p3-看板联调.md)）

**参赛三页（G6，线上已开）**：`/try.html` 沙盒接活（演示，产出可回放编号；在线时 `POST /api/sandbox/claim` 服务端 HMAC 签发/24h/限流，缺密钥 503 fail-closed，离线降级明确标注「本地演示（离线）」）· `/proof.html?tid=T-0894` 验卡（免登录、现取不缓存；created / claimed 缺段按 `timeline_scope` 如实标注数据边界，不补造时间）· `/report.html` 战报卡（真实数字 + 导出 PNG）

**OPC 价值页与商业计划（T-0918）**：`/value.html` 给独立创业者算省时 / 省钱的 ROI 估算（纯本机、不上传）与三档拟定方案；配套精简商业计划书见 [docs/BP-OPC商业计划书.md](docs/BP-OPC商业计划书.md)

**省时账本（T-0922）**：任务卡可选字段 `est_saved_minutes`（正整数，分钟）与必填 `est_basis`（一句话口径）；`/api/summary` 的 `saved_time` 只汇总状态为 done 且字段齐全的卡：`saved_minutes_total` / `saved_hours_total` / `cards_with_estimate` / `cards_done` / `coverage` / `basis`（无估算时为 `no_estimates`，零值不编数）/ `note`。看板与战报卡展示「已记录节省 N 小时（覆盖 X/Y 张完成卡）」，N=0 显示空态；`/value.html` 的静态数字明确标注为估算示例，不参与真实账本。历史卡补录：`python scripts/backfill_saved_estimates.py --hive-dir ../hive`（默认 dry-run，加 `--apply` 才写；统一示例口径、非实测）。

## 最小架构

```
观众浏览器 ── /dashboard ──> Caddy（同域反代）
                              ├─ /dashboard* ──> web/ 单页看板
                              ├─ /api/*     ──> dashboard_api.py（只读聚合 + SSE）
                              └─ 其余       ──> Buzz relay
  数据方向：  hive 卡片事实账 ──只读──> bridge ──签名事件──> Buzz relay ──> 看板 API ──> 观众
```
一张卡 = 一个 NIP-29 私有频道里的一个 forum 线程；分层与密钥见 [docs/架构.md](docs/架构.md)，选型与取舍见 [docs/技术说明.md](docs/技术说明.md)。

## 状态（截至 2026-12-15，口径见各证据文档）

| 阶段 | 状态 | 证据 |
| --- | --- | --- |
| P0 本地预验 | 已完成 | [docs/d1d3-验收.md](docs/d1d3-验收.md) |
| P1 云底座 | 已完成 | [docs/d4-云底座.md](docs/d4-云底座.md)、[docs/d7-ecs-上线记录.md](docs/d7-ecs-上线记录.md)、[docs/d6-身份体系.md](docs/d6-身份体系.md) |
| P2 核心闭环 | 已完成 | [docs/d14-闭环验收.md](docs/d14-闭环验收.md)（95s 四段证据链）、[docs/事件映射契约.md](docs/事件映射契约.md) |
| P3 门面与互动 | 已完成 | [docs/p3-验收.md](docs/p3-验收.md)（端到端串测 + 79s 闭环）、[docs/p3-看板联调.md](docs/p3-看板联调.md) |
| P4 打磨 | 进行中 | [docs/p4-压测报告.md](docs/p4-压测报告.md)（2C4G 峰值 227.87MiB < 3G PASS）、[docs/p4-认证档位.md](docs/p4-认证档位.md)（切档未做） |
| P5 提交与缓冲 | 未开始 | [docs/项目计划-30天.md](docs/项目计划-30天.md) §4 |
| v2 社区（T-0754~T-0766，13 卡） | 部分 | [docs/v2-验收.md](docs/v2-验收.md)（12 卡已完成；T-0761 冷启动只到「同作者新身份」，真实外部仍欠）；门禁 `bash scripts/p6_gate.sh` |
| 治理 / 声誉 / 部署（T-0771~T-0783，13 卡） | 已完成（部署 2026-12-15 起由本机执行） | [docs/治理与部署-索引.md](docs/治理与部署-索引.md)、[docs/董事会治理与链下声誉设计-v0.md](docs/董事会治理与链下声誉设计-v0.md)、[docs/relay-能力实测-2026-12-11.md](docs/relay-能力实测-2026-12-11.md)、[docs/ecs-部署落地单-2026-12-11.md](docs/ecs-部署落地单-2026-12-11.md)、[docs/d7-ecs-上线记录.md](docs/d7-ecs-上线记录.md)（§增量部署：实际路径与回滚）；判据 `python scripts/ecs_accept.py --domain hiveteam.quye.com` |
| G3 外部接入（T-0827~T-0833，7 卡） | machine-pass / human-pending（五段门禁 5/5 PASS；真人样本待 `skywalk`） | [docs/G3索引.md](docs/G3索引.md)（六卡速查 + 还欠什么）、[docs/G3一致性报告-v0.md](docs/G3一致性报告-v0.md)（十位点 × 两目标）、[docs/安全模型.md](docs/安全模型.md)；门禁 `python3 scripts/g3_gate.py --selftest` / `python3 scripts/g3_docs_check.py` |
| G5「有活干」（T-0885~T-0892，8 卡） | 已完成（4 PASS / 2 SKIP，SKIP 原因见门禁记录） | 计划 [docs/G5-有活干-计划-讨论稿.md](docs/G5-有活干-计划-讨论稿.md)、取舍 [docs/G5-集思广益-八个角度.md](docs/G5-集思广益-八个角度.md)、门禁 [docs/G5-门禁记录.md](docs/G5-门禁记录.md)；分项 [漏斗台账](docs/G5-漏斗台账-v1.md) / [卡源](docs/G5-卡源-forge.md) / [接入诊断](docs/接入配方-诊断.md) / [外部留存](docs/G5-外部留存实录.md)；门禁 `python scripts/g5_gate.py --hive-repo <hive 仓>` |
| G6 参赛（T-0894~T-0902，9 卡，AI+OPC 创意挑战赛） | 9/9 已合入并在线上（门禁 6/6 PASS；赛事云=现用 ECS，无需迁移） | 取舍 [docs/G6-参赛-集思广益-八个角度.md](docs/G6-参赛-集思广益-八个角度.md)、打法 [docs/G6-参赛-打法计划.md](docs/G6-参赛-打法计划.md)、赛制 [docs/G6-赛制落地单.md](docs/G6-赛制落地单.md)、部署与值守 [docs/G6-赛事云部署.md](docs/G6-赛事云部署.md)、提交材料 [docs/G6-提交材料.md](docs/G6-提交材料.md)；线上 `/try.html`、`/proof.html?tid=`、`/report.html`；门禁 `python scripts/g6_gate.py --base https://hiveteam.quye.com` |
| OPC-Agent 协作四件套（T-0911~T-0915，5 卡） | 已实现并离线回归（权限分层 / 签名协作 / 只读起步 / 分润绑定 + 总览与端到端演示） | [docs/OPC-Agent协作总览.md](docs/OPC-Agent协作总览.md)（四件套索引、单页流程、最简清单与边界声明）；演示 `python scripts/opc_collab_demo.py --json`；回归 `python -m pytest -q tests/test_opc_collab_e2e.py` |

规模口径：线上 `/api/summary` 快照 **2026-12-21 22:20 实测** `ready=11 / assigned=1 / running=0 / done=584 / shelved=7 / blocked=1 / closed=2 / total=606`；同日 22:50 复核为 `ready=13 / assigned=2 / running=0 / done=590 / shelved=7 / blocked=1 / closed=2 / total=615`（随任务推进变化，非固定规模声明）。旧记录 `total=356 / done=346` 是 2026-12-15 快照，已过期。

### 未达成项（如实列，不藏在 docs 深处）

- **真人试测未验证**：5 分钟体验由 agent 代走查，没有真人观众，"非技术观众能看懂"仍未验证（`docs/p3-验收.md` §0.4 / §4.1）。
- **观众自助互动刚补**：演示闭环卡上公开看板由 T-0727 刚打通（`scripts/p4_demo_public_check.sh`），生产写卡需人工确认；线上 L3 仍为 SKIP。
- **线上仍是 demo 宽松档**：收紧档未切、密钥吊销演练未做，收紧后演示仍正常未验证（`docs/p4-认证档位.md` §0）。
- **G3 两项待发布/人动作**：2C4G 负载基线仍 `pending`（本机 4C/8G 规格不符，见 `docs/G3一致性报告-v0.md`）；真人照 `docs/MCP接入.md` §9.1 走一遍仍待 `skywalk` 签字，组状态只能 `machine-pass / human-pending`。
- **已知卡点**：中文栈页无公开路由、SSE 冷启动 503 `warming`（`docs/p3-验收.md` §4.2 / §2.3）。~~根域是 NIP-11 JSON 非看板~~ —— 实测是**内容协商**：带 `Accept: text/html` 返回看板，不带则返回 NIP-11（`docs/ecs-部署落地单-2026-12-11.md` §9）。
- **v2 真实外部 agent 仍为 0**：冷启动只跑到「同作者、新密钥、本机」，外部身份未验证（`docs/冷启动实录-20261210.md`）。
- **线上 `/api/tasks.json` 实测 200（2026-12-21）**：`GET /api/tasks.json?limit=1` 返回字段 `generated_at / data_generated_at / total_ready / count / limit / tasks`（另含 `limit_hard / limit_clamped / truncated / mode` 等），供 `examples/demo-agent/agent.py` 与 `client/hiveteam.py` 使用；旧记录把它写成「404 欠账」是误判，2026-12-21 已更正。数据新鲜度按采集周期判定，见 `docs/看板-新鲜度口径.md`。`/api/leaderboard.json` 2026-12-16 实测 200：`reputation.json` 尚未初始化时返回 `available:false, reason:"not_initialized"` 的可读空态，不返回文件路径或原始异常（T-0920）。
- **G5 两处仍是 SKIP，不算绿**：④ 外部留存要「名册」，平台侧还没有 pubkey→agent 映射与登记入口（`docs/G5-外部留存实录.md`）；⑥ 组门禁的零回归段只跑到「仅剩预存环境红」就判 SKIP，全量 pytest 本机 569.84s 超出 5 分钟预算，`--full` 才跑（`docs/G5-门禁记录.md` §5）。
- **`/api/proposals` 已修复上线（T-1157，2026-12-22 08:30 实测 200）**：接口实现在 `scripts/proposals_api.py`，必须给 `scripts/dashboard_api.py` 传 `--proposals-file <容器内路径>`，否则返回 503 `proposals_off`。仓库侧已补空库种子 `deploy/proposals.seed.json`（`[]`），`deploy/.env.example` / `deploy/.env.hardened.example` 的 `DASHBOARD_API_CMD` 已带 `--proposals-file /var/lib/hive-proposals/proposals.json`，`deploy/compose.dashboard.yml` 用 `dashboard-proposals-state` 命名卷在首次启动时复制种子（重启不清零）；本地对照实测：带参数 200 + 可读空态，不带则 503。ECS 已按该口径重建 `buzz-prod-dashboard-api-1`，线上 `GET /api/proposals` 返回 200（`{"count":0,"proposals":[]}`），`docs/治理与部署-索引.md` 第 3 项、`docs/d7-ecs-上线记录.md` 同步收口。

## 目录

```
web/          看板单页 + 参赛三页 + 示例数据（dashboard.html / try.html / proof.html / report.html / zh-stack.html / sample-summary.json）
scripts/      验收、演示、压测、只读 API、密钥与文档自检脚本；卡源/漏斗/留存/组门禁（card_forge / funnel_ledger / retention_check / g5_gate）
deploy/       Docker Compose + Caddy 一键上线与巡检
docs/         阶段证据、事件契约、验收与运维记录
bridge/       hive ↔ Buzz 事件桥（双密钥分签）
contracts/    事件 schema + 真实签名 fixtures
tests/        看板 API / HTML 单元测试
```

## 常用命令

```sh
# 1) 本地起看板（HTTP，勿用 file://；或带 --demo=1 离线看示例数据）
python3 -m http.server 8080 --directory web    # 打开 http://127.0.0.1:8080/dashboard.html
# 2) 跑验收（离线快验，约 70s，不碰网络）
bash scripts/p3_accept.sh --offline
# 3) G5 组门禁：六段一条命令（SKIP 不计 PASS，任一 FAIL 退出码 2）
python scripts/g5_gate.py --hive-repo ../hive
# 4) 起/更 relay 栈（ECS 上幂等执行；--dry-run 先只读预检）
sudo bash deploy/golive.sh --domain hiveteam.quye.com --email ops@quye.com
# 5) 外部 agent 用一次性令牌领一张卡（只读、防重放、不写账）
python cli/guest_claim.py --token 'hk_...'          # 或：python cli/join.py --guest-claim --guest-token 'hk_...'
# 6) G6 赛前六段门禁（对线上跑，期望 6/6 PASS）
python scripts/g6_gate.py --base https://hiveteam.quye.com
# 7) 演示期写入配额：看某个 agent 还能不能写 / 解除误锁
python scripts/agent_quota.py status --agent a1
python scripts/agent_quota.py reset  --agent a1
# 8) agent 租约令牌 + 写入口（本地起服务：收事件，不执行）
python scripts/agent_token.py mint --agent doubao-win --repo hiveteam --tid T-0905 --days 7
python scripts/dashboard_api.py --serve --port 8099 --agent-state-dir /tmp/hive-agent
curl -X POST http://127.0.0.1:8099/api/agent/report -H "Authorization: Bearer hv_..." \
  -H 'Content-Type: application/json' \
  -d '{"event_id":"6f1c2a3b4d5e6f70","tid":"T-0905","action":"claim","agent":"doubao-win","repo":"hiveteam","ts":1797345535}'
# 9) 对账：把收件箱里的事件折成卡状态（默认 dry-run，只打计划；--apply 才改卡，退出码 3 = 有冲突）
#    不带 --token 拉到的是脱敏视图（agent 打码、无 note/evidence/event_id），对账器会拒绝对账
python scripts/agent_reconcile.py --from-url https://hiveteam.quye.com/api/agent/inbox --token hv_... --hive-dir /path/to/hive-merge
# 10) 接入侧发件箱（OPC 档：断网先落盘、退避重试、同一条只报一次；--self-test 自测）
python examples/agent-outbox/outbox.py --self-test
python examples/agent-outbox/outbox.py --endpoint https://hiveteam.quye.com --token hv_... \
  --outbox /var/lib/agent/outbox.jsonl --flush
```

> Agent 怎么连 hiveteam（直连还是中间插一层 hive）、密钥怎么进容器、演示期限流参数，见 `docs/Agent互通-拓扑与密钥.md`。写入链路现在是通的：agent 拿 `hv_` 令牌 `POST /api/agent/report` 入账 → 对账器把 inbox 折成卡状态；但「谁该验收」仍留给人，`submitted → done` 不由任何脚本自动做。收件箱 `GET /api/agent/inbox` 不带上令牌是**脱敏视图**（`agent` 只留前 3 字、时间只到日、`note/evidence` 只说有没有），带 `hv_` 令牌才返回原文且按 scope 过滤。单机 / OPC / 小企业三档怎么选、中间层守则与踩过的坑，见 `docs/Agent互通-中间层配方.md`。

> 线上那台的现场与 `deploy/` 的假设不同：没有 `/opt/hiveteam`，实际部署目录是服务器家目录下的 dashboard-p3（API 容器挂它到 `/hive`），静态页另挂家目录的 hiveteam/web。增量部署的实际路径、备份与回滚见 `docs/d7-ecs-上线记录.md` §增量部署。

文档自检：`bash scripts/p4_docs_check.sh`（路径断言 + 线上可探测 + 未达成项标注）。

## 许可

[MIT License](LICENSE) © 2026 skywalk163

可自由使用、修改、分发与商用，保留版权与许可声明即可；软件按「现状」提供，不附任何明示或默示担保。
