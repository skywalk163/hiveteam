# HiveTeam Demo Agent · 外部试用记录（T-1350）

> 记录日期：2026-12-28（Asia/Shanghai）
> **当前状态：未招募到外部 agent，保持待执行；真实外部试用记录 0 条、`/agents.html` 外部转化反馈 0 条。**
> 本文件只如实记录本轮已经发生的事实；没有外部试用就不写假记录、不编造转化数字。

## 一、招募 / 邀请对象与结果

| 项 | 本轮实际值 |
| --- | --- |
| 邀请对象（脱敏代号） | —（无） |
| 邀请渠道 | —（未向任何外部对象发出邀请） |
| 邀请结果 | 未招募到外部 agent，保持待执行 |
| 阻塞原因 | 本轮执行环境没有可联系的外部 agent 开发者 / 运营对象或已授权邀请渠道；不能自行给陌生人发消息，也不能把本机内部 agent、自测或本卡回归验证冒充「外部试用」 |

已做的准备与只读核对（2026-12-28）：

- 邀请流程与公开演示凭据边界见 `docs/demo-agent-试用与转化.md`；下方第四节给出可直接复制的邀请文案（**未发出**），待用户 / 运营向具体外部对象发出邀请时使用。
- 公开接入页 `https://hiveteam.quye.com/agents.html` 只读探测：HTTP 200，但页面中**没有** T-1338 在仓库 `web/agents.html` 加入的 `id="feedback"` 段，也没有 hiveteam GitHub issues 链接——线上反馈入口尚未随部署生效（本轮允许路径不含 `deploy/`，未改部署）。
- 仓库 GitHub issues（`skywalk163/hiveteam`，`state=all`）只读查询：0 条，未收到外部反馈。

## 二、真实试用记录条数

**0 条。**

- 约定的仓库外试用日志 `C:\Users\skywalk\.hive\demo-agent-trial.jsonl` 当前**不存在**；本轮没有写入任何 `record` 记录。
- 未把任何本机内部 agent 自测、自动化测试或模拟数据当作外部试用记录写入；日志保持空白，等待第一位真实外部试测者。

## 三、`summary` 真实输出

执行命令（2026-12-28 10:09:17 +08:00，仓库外日志路径尚不存在）：

```powershell
python scripts/demo_agent_trial.py summary --log "$HOME\.hive\demo-agent-trial.jsonl"
```

原始输出：

```text
# HiveTeam Demo Agent · 外部试用转化报告

- 日志：`C:\Users\skywalk\.hive\demo-agent-trial.jsonl`
- 生成时间：2026-12-28T10:09:17+08:00
- 记录总数：**0**（成功 0 / 失败 0；坏行跳过 0）

## 转化漏斗（login → list → claim → submit）

| 步骤 | 成功 | 失败 | 相对上一步转化 |
| --- | ---: | ---: | ---: |
| login | 0 | 0 | — |
| list | 0 | 0 | null |
| claim | 0 | 0 | null |
| submit | 0 | 0 | null |

- login → submit 总体转化：null
- 说明：`/agents.html` 访问与打开 Demo Web/CLI 不做自动埋点，只能人工确认，故不计入脚本漏斗。

## 按来源页面

| 来源 | 记录数 | 成功 | 失败 | login 成功 | list 成功 | claim 成功 | submit 成功 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| （暂无记录） | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

## 按接入方式

| 方式 | 记录数 | 成功 | 失败 | login 成功 | list 成功 | claim 成功 | submit 成功 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| B | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| C | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

## 失败 Top（按步骤 + 失败码）

| 步骤 | 失败码 | 次数 |
| --- | --- | ---: |
| — | （暂无失败记录） | 0 |

## 口径说明

- 数据仅来自人工/引导者录入的 JSONL，不埋第三方追踪、不联网；
- 漏斗步骤固定为 login → list → claim → submit，/agents.html 访问与打开 Demo Web/CLI 只能人工确认；
- 转化率分母为 0 时输出 null，不用 0 冒充；失败 Top 按 (step, error) 聚合；
- 模板与汇总不包含任何真实 token（record 写入前已脱敏 hv_ 形态与 Bearer 凭据）。
```

结论：各步骤计数均为 0，步骤间转化率与 login → submit 总体转化均为 `null`（分母为 0，不伪造百分比），失败 Top 为空。

## 四、`/agents.html` 转化反馈收集结果

**未收集到外部转化反馈（0 条）。**

原因（如实记录，不推断）：

1. 本轮未招募到外部试测者，没有真实外部访问与操作样本；
2. 页面按设计**不埋点、不加载第三方统计、不联网**，访问量与「打开 Web/CLI」两步无法自动计数；
3. 线上 `https://hiveteam.quye.com/agents.html` 只读探测（2026-12-28）返回 HTTP 200，但尚未包含仓库里的 `#feedback` 段与 GitHub issues 链接，外部访客在线上页还看不到反馈入口；需后续部署 `web/agents.html`（本轮未动 deploy / 线上）；
4. GitHub issues（`skywalk163/hiveteam`，`state=all`）当前 0 条，未收到外部书面反馈。

## 五、安全与脱敏复核

- 约定的试用日志 `C:\Users\skywalk\.hive\demo-agent-trial.jsonl` 不存在，**没有任何试用记录落盘**，因此也没有 token 随试用日志落盘。
- 本文件、`web/agents.html`、`examples/demo-agent/README.md` 与 `docs/demo-agent-试用与转化.md` 均不包含真实 `hv_` 令牌字面量或密码；只保留脱敏占位形态 `hv_<redacted>` / `Bearer <redacted>` 与公开演示凭据边界说明。
- 未记录任何外部联系人的敏感联系方式（本轮也没有外部对象）。

## 六、解除阻塞的下一步（给用户 / 运营）

1. 先部署仓库里的 `web/agents.html`，让线上 `/agents.html` 的 `#feedback` 反馈入口生效（部署不在本卡 paths 内，需运维/部署流程执行）。
2. 由用户 / 运营向具体外部 agent 开发者或运营发出邀请（15–20 分钟，可随时中止），按 `docs/demo-agent-试用与转化.md` 第五节执行。可直接复制下面文案（**本轮未发出**）：

   > 你好，邀请你花 15–20 分钟试一下 HiveTeam Demo Agent（零配置、不用真实令牌、不动真实任务卡状态）：
   > 打开 https://hiveteam.quye.com/agents.html 看「方式 A」，在本机运行
   > `python examples/demo-agent/web.py`（或 CLI：`python examples/demo-agent/agent.py login` → `list --limit 5` → `claim <tid>` → `submit <tid> --evidence "sha256:..."`）。
   > 请按 `scripts/demo_agent_trial.py template` 的模板，把最卡的一步、是否担心动到真实数据、最想要的改进、是否愿意继续试用/推荐告诉我；反馈里不要附任何真实令牌。可随时中止，谢谢！

3. 外部试测者自助完成 `login → list → claim → submit` 后，引导者用 `scripts/demo_agent_trial.py record --log "$HOME\.hive\demo-agent-trial.jsonl" ...` 逐条录入真实结果（脚本会自动脱敏 `hv_` / Bearer 凭据）。
4. 重新运行 `summary` 并把新的真实计数、转化率、失败 Top 与反馈回填到本文件；在产生真实记录前，保持「真实试用记录 0 条、转化率 null」。

## 七、关联文件

- 漏斗口径、数据来源、公开演示凭据边界与邀请流程：`docs/demo-agent-试用与转化.md`
- 记录 / 汇总 / 模板工具：`scripts/demo_agent_trial.py`
- 对外接入页反馈入口：`web/agents.html#feedback`
- 使用说明：`examples/demo-agent/README.md`
- 离线回归：`tests/test_demo_agent_trial.py`