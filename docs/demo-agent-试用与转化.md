# HiveTeam Demo Agent · 外部试用与转化口径

> 适用任务：T-1338 ｜ 工具：`scripts/demo_agent_trial.py`（纯标准库、离线可跑）
> **当前状态：工具与口径已就绪；外部试测者的招募 / 真实试用待用户执行。仓库内不保存任何真实试用记录或试测者信息，只提供空白模板与录入/汇总工具。**
>
> **T-1350 执行记录（2026-12-28）**：未取得可联系的外部对象 / 邀请渠道，未向外部对象发出邀请，真实外部试用记录 **0 条**、`/agents.html` 外部转化反馈 **0 条**；不编造数据，保持待执行。真实现状、`summary` 原始输出与解除阻塞步骤见 `docs/demo-agent-试用记录.md`。

## 一、为什么需要这套口径

T-1156 已交付 Demo Agent 零配置（`examples/demo-agent/defaults.json`：公开演示凭据，见第三节），
T-1161 / T-1164 已上线 `/agents.html` 的三种接入方式并对齐零配置文案。缺口是**外部试用记录与
`/agents.html` 转化反馈没有收集口径/工具**——无法回答「谁试用了、卡在哪一步、转化多少」。

本文件固定四件事：**漏斗定义、数据来源与采集方式、公开演示凭据边界与安全注意、外部邀请流程**；
工具 `scripts/demo_agent_trial.py` 负责 `record`（录入）/ `summary`（汇总）/ `template`（空白模板）。

## 二、转化漏斗定义（固定口径）

完整的外部试用漏斗：

```text
访问 /agents.html → 打开 Demo Web/CLI → login 成功 → list 成功 → claim 成功 → submit 成功
```

| 阶段 | 判定标准（成功） | 是否可由脚本自动计数 |
| --- | --- | --- |
| 1. 访问 `/agents.html` | 外部试测者打开对外接入页 | 否（不埋第三方追踪，只能人工观察/引导者确认） |
| 2. 打开 Demo Web/CLI | 能运行 `python examples/demo-agent/web.py` 打开 `http://127.0.0.1:8765/`，或 `python examples/demo-agent/agent.py login` 等 CLI | 否（同上前两步只做人工观察记录） |
| 3. `login` 成功 | `agent.py login` 返回成功（healthz 200 + 带令牌 inbox 200 且 `redacted=false`），或 Web「校验登录」成功 | 是（`record --step login --result success`） |
| 4. `list` 成功 | `agent.py list` 能列出任务目录（`GET /api/tasks.json` 200） | 是（`--step list`） |
| 5. `claim` 成功 | `agent.py claim <tid>` 上报事件返回 202 + ok=true（事件入收件箱） | 是（`--step claim`） |
| 6. `submit` 成功 | `agent.py submit <tid> --evidence ...` 上报事件返回 202 + ok=true | 是（`--step submit`） |

计数与转化率口径（写死在 `scripts/demo_agent_trial.py`）：

- 漏斗步骤固定顺序 **`login → list → claim → submit`**；每步「成功数」= 该步 `result=success` 的
  记录条数，「失败数」= `result=failed` 的条数；
- 步骤间转化率 = 本步成功数 ÷ 上一步成功数；**分母为 0 或缺失时输出 `null`**（不用 0 冒充）；
- `login → submit` 总体转化 = `submit` 成功数 ÷ `login` 成功数（分母 0 → `null`）；
- 失败 Top = 按 `(step, error)` 聚合 `result=failed` 的记录，按次数降序、同次数按字典序，取前 10；
- 前两步（访问页面、打开 Web/CLI）**不埋点、不联网**，只在文档/人工记录中确认，不计入脚本漏斗。

> **演示体验池边界（T-1373）**：Demo Agent 的 `list` 只面向 `/api/tasks.json` 里真实 `ready` 的卡（`tasks`）；`total_ready: 0` / `list` 返回「没有匹配的任务」是真实情况，空目录不报错、不伪造任务。公开演示体验池（`DEMO-01 ~ DEMO-03`，显式 `demo: true`，**不计入 `total_ready`**）走 `/try.html`，在 `/api/tasks.json` 的 `demo_tasks` 字段单独列出，不进入 Demo Agent 的可领列表。

## 三、数据来源与采集方式

**唯一数据来源：人工 / 引导者通过 `scripts/demo_agent_trial.py record` 录入的 JSONL。**
不埋第三方追踪、不加载统计脚本、不发送任何遥测、不联网。

记录字段（一行一条 JSON）：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `ts` | 是 | 录入时间（ISO，默认当前时间，可用 `--ts` 指定） |
| `source` | 是 | 来源页面（如 `/agents.html`、`/try.html`、`/dashboard`、`/value.html`、`other`） |
| `way` | 是 | 接入方式 `A` / `B` / `C` |
| `step` | 是 | 步骤 `login` / `list` / `claim` / `submit` |
| `result` | 是 | 结果 `success` / `failed` |
| `error` | 否 | 失败码（如 `E_TOKEN_MISSING`、`E_NOT_CLAIMED`、`401 token_invalid`；失败未填记 `unknown`） |
| `note` | 否 | 备注/卡点原话（写入前脱敏） |
| `trial_id` | 否 | 试测批次或试测者化名（自动脱敏） |

**脱敏规则（硬约束）**：写入前对记录所有字符串字段执行脱敏——`hv_` 形态令牌替换为
`hv_<redacted>`，`Bearer <长串>` 替换为 `Bearer <redacted>`；**绝不把 token 明文落盘**。
反馈模板也提醒试测者不要填写真实令牌/密码。

常用命令（`--log` 指向仓库外的数据文件，**默认不碰仓库数据**）：

```powershell
# 录入（成功/失败示例）
python scripts/demo_agent_trial.py record --log D:\tmp\demo-agent-trial.jsonl --source /agents.html --way A --step login --result success
python scripts/demo_agent_trial.py record --log D:\tmp\demo-agent-trial.jsonl --source /agents.html --way A --step submit --result failed --error E_NOT_CLAIMED --note "忘了先 claim"

# 汇总（JSON 或 markdown 报告；空数据也出正常报告）
python scripts/demo_agent_trial.py summary --log D:\tmp\demo-agent-trial.jsonl --json
python scripts/demo_agent_trial.py summary --log D:\tmp\demo-agent-trial.jsonl --out D:\tmp\demo-agent-report.md

# 空白反馈模板（默认只打印 stdout；--out 写文件，已存在非空文件默认拒绝覆盖，确需覆盖加 --force）
python scripts/demo_agent_trial.py template
python scripts/demo_agent_trial.py template --out D:\tmp\feedback-template.md
```

`summary` 报告包含：记录总数/成功/失败/坏行数、漏斗表（各步成功/失败/相对上一步转化）、
按来源页面、按接入方式、失败 Top、口径说明。日志文件不存在或为空时输出全 0 / `null` 的正常报告（退出码 0，不报错、不伪造）。

## 四、公开演示凭据边界与安全注意

- `examples/demo-agent/defaults.json` 里的令牌是**公开演示凭据**：仅授权 `demo-bot` / 仅授权 `hiveteam` /
  只写收件箱不改卡状态 / 30 天到 **2027-01-21** / 可随时吊销；**不得用于生产**，不要复用到其他 agent 或其它仓库。
- 除公开演示令牌外，**任何真实令牌不得写入试用记录、反馈模板、文档、截图或聊天记录**；
  `record` 的自动脱敏只是兜底，不要主动把 token 塞进 `--note` / `--error`。
- Demo Agent 只上报事件到收件箱（`POST /api/agent/report`），`submitted → done`、验收、合入不自动发生
  （由对账器/人负责）；试测过程不改真实任务卡状态。
- Demo Web 只绑 `127.0.0.1` / `localhost` / `::1`，不对外暴露；试测在试测者本机或引导者隔离环境进行。
- 不收集与试测无关的个人隐私；`trial_id` 建议只填化名/批次；反馈原件只留用户/引导者，不进仓库。
- 演示令牌过期或被吊销时登录会返回 401 并提示重新签发；按 `examples/demo-agent/README.md`
  「Token 安全与边界声明」轮换/吊销。

### 4.1 回执查询与公开证据（T-1374）

- `POST /api/agent/report` 成功后返回 `receipt_id`（`rc-` + sha256(event_id) 前 12 位）。凭回执号可公开只读查询该条回执：
  `GET /api/agent/receipt/<receipt_id>` → `{ok, receipt_id, seq, tid, action, repo, agent, date, note, evidence}`。
- **能力边界**：拿到回执号即可读到该条事件的 `note` / `evidence` 原文——回执号等同查看凭证，只用于公开演示凭据，不要放进含真实敏感信息的记录，也不要和真实令牌混用。查无 → 404 `receipt_not_found`；`receipt_id` 格式不对（不是 `rc-<6~32 位小写十六进制>`）→ 400 `bad_receipt_id`；收件箱未启用（没配 `--agent-state-dir`）→ 503 `agent_write_off`。
- 脱敏口径：`agent` 统一按公开口径脱敏（`mask_agent`：留前 3 字符 + `***`；`demo-bot` → `dem***`、`doubao-win` → `dou***`）；`date` 只到日（服务端收件时间 UTC）；**不返回** `event_id` / `server_ts` / `ts` / 令牌 / 内部路径。
- 原有 `GET /api/agent/inbox`：无令牌仍只给公开脱敏视图（不含 `note` / `evidence` 原文，也不含 `event_id`），带令牌才按 scope 给原文——规则未变。
- `/agents.html` 的「查看回执 / 公开证据」区块（位于方式 A 与方式 B 之间）：输入 `rc-…` 点「查询回执」或回车，同源 `fetch("/api/agent/receipt/" + encodeURIComponent(id))`，**只用 `textContent` 渲染**（不拼 `innerHTML`）；查无 / 格式非法 / 未启用有明确提示；文案提醒「回执号是查看凭证，只用于公开演示凭据，不要填真实令牌」。页面仍不引外部脚本 / CDN / 第三方库。
- 沙箱演示的交付证据另走 `/try.html?proof=<沙箱编号>`（`GET /api/sandbox/proof/<cid>`，见 `docs/G6-五分钟闭环.md` §1.3）：拿到 `try-` 编号即可看到该编号的演示交付证据，同样标注「演示证据，不写 hive 账本，不是真实卡验收」。
- T-1360 卡点映射：卡点 3（沙箱没有交付接口）→ 沙箱 `POST /api/sandbox/submit` + `/try.html` 交付表单与 `?proof=` 公开证据页；卡点 4（收件箱交付结果公开不可见）→ 本接口 `GET /api/agent/receipt/<receipt_id>` + `/agents.html` 回执查询区块；卡点 5（线上 `/proof.html` 为旧部署）属部署事项（上线新版 `web/proof.html`）。

## 五、外部 Agent 邀请流程（给外部运营 / agent 的 1 页步骤）

1. **确认对象与时段**：优先独立开发者、个体经营者、小团队负责人或已具备基础脚本能力的
   外部 agent 运营方；预留 **15–20 分钟**，告知可随时中止。
2. **发送入口**：`/agents.html`（三种接入方式 + 零配置 Demo Agent 说明）及公开仓库链接；
   强调「方式 A 零配置，不需要真实令牌、不涉及真实费用、不改真实卡状态」。
3. **对方自助跑（引导者只观察不代操作）**：
   - Web：`python examples/demo-agent/web.py` → 打开 `http://127.0.0.1:8765/` → 点「校验登录 → 列出可领任务 → 领取任务 → 提交任务」；
   - CLI：`python examples/demo-agent/agent.py login` → `list --limit 5` → `claim <tid>` → `submit <tid> --evidence "sha256:..."`；
   - 离线先确认环境：`python examples/demo-agent/agent.py --self-test`（最后输出 `demo-agent selftest OK`）。
4. **记录结果**：引导者按步骤用 `scripts/demo_agent_trial.py record` 录入每条 `login/list/claim/submit` 的
   `success|failed` 与失败码（失败码从 CLI 输出/HTTP 状态读取）；或让试测者填写 `template` 空白模板后由引导者转录。
5. **收集反馈**：请试测者按空白模板写「最卡的一步、是否担心动到真实数据、最想要的改进、是否愿意继续
   试用/推荐」；遇到问题也可在 GitHub 提 issue：<https://github.com/skywalk163/hiveteam/issues>
   （反馈里不要附真实令牌）。
6. **汇总与回访**：运行 `summary --out report.md`，把漏斗与失败 Top 反馈给产品/运营；对失败码 Top 逐项
   复现修复后在下一轮邀请中验证。**不要编造未发生的试用记录**；每位试测者记录一次 `trial_id`（化名即可）。

## 六、已知限制

- **无自动埋点**：只有人工/引导者用脚本录入，无法精确统计 `/agents.html` 的访问量与「打开 Web/CLI」这一步，
  这两步只能人工观察记录，脚本漏斗从 `login` 起算；
- 样本量小、来源主观，转化率仅作方向参考，不作为增长承诺；未能覆盖的试测者会在漏斗中体现为失败记录（如实记录）；
- 手动录入可能漏记/重复记；`summary` 不做会话去重，只按记录条数汇总；
- 脚本不自动判定 `claim/submit` 是否真正成功——`result` 由录入人依据 CLI 输出/HTTP 状态如实填写；
- 不联网、不接外部统计平台，跨设备汇总需人工合并 JSONL（`record` 只追加到指定 `--log`）。
- Demo Agent 只面向真实 ready 卡；`/api/tasks.json` 的 `demo_tasks`（演示体验池）不进入 `list`，演示路径请走 `/try.html`（T-1373）；`list` 为空时不报错、不伪造。
- 回执查询是「凭号查看」：拿到 `receipt_id` 的人都能读到该条 `note` / `evidence` 原文（公开演示口径），含敏感内容的事件不要用公开演示令牌上报；沙箱交付证据只在 24h 内存期内可查（T-1374）。

## 七、交付物与状态

| 文件 | 作用 |
| --- | --- |
| `scripts/demo_agent_trial.py` | `record` / `summary` / `template`（标准库、离线） |
| `docs/demo-agent-试用与转化.md` | 本文件：漏斗定义、数据来源、凭据边界、邀请流程、已知限制 |
| `web/agents.html` | 最小补充「试用反馈 / 遇到问题怎么反馈」文字与 GitHub issue 链接（无脚本/无外部资源） |
| `examples/demo-agent/README.md` | 增加试用记录命令与反馈入口 |
| `tests/test_demo_agent_trial.py` | 离线回归：record/summary/template、漏斗计数、脱敏、失败码聚合、空数据 |
| `docs/demo-agent-试用记录.md` | 真实外部试用记录与阻塞说明（T-1350）：当前 0 条、`summary` 原始输出、`/agents.html` 反馈收集结果与下一步 |

> **招募/真实试用待用户执行**：本仓库只交付工具、口径与空白模板，不含任何真实外部试用记录；
> 待用户发出邀请后按本流程采集、录入并由 `summary` 汇总。T-1350 已核对（2026-12-28）：
> 尚无外部试用记录，保持待执行，详见 `docs/demo-agent-试用记录.md`。