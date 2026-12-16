# Agent 与 hiveteam 互通：拓扑、密钥、限流

> 定稿口径 2026-12-15。回答三个问题：agent 怎么连 hiveteam、密钥怎么进容器、
> 演示期怎么不被写爆。**本文先定架构，写入口本身另开卡实现。**

## 1. 一句话定位

**hiveteam 是账本，不是调度器。** 它只存两样东西：任务卡的身份（卡号、标题、所属 repo）
和状态标签（ready / assigned / submitted / done / blocked / shelved）。领卡、干活、自检、
交活、验收都发生在终端 agent 那一侧；hiveteam 收的是一条「事实已发生」的短事件，不执行任何业务。

这条线一划，服务器就不用长成 Jenkins + 任务队列 + 执行器的样子。2 核 3.87G 也够。

## 2. 三层与各自的家当

| 层 | 存什么 | 做什么 | 不做什么 |
|---|---|---|---|
| 终端 agent | 代码、结果、本地凭证 | 领卡、执行、自检、交活 | 不写账本细节、不改别人卡 |
| hive（中间层，可选） | 本地缓存、重试队列、去重表 | 路由、排队、重试、离线缓冲、配额执行 | 不定义任务语义 |
| hiveteam | 任务卡 + 状态标签 + 公开投影 | 记账、出看板、出验卡页 | 不做调度、不做执行、不做验收 |

数据流只有两条：

```
读：agent ──GET /api/tasks.json、/api/card/<tid>──> hiveteam（公开，不要 key）
写：agent ──一条状态事件──> [hive 排队/重试] ──> hiveteam（要 key，进配额闸门）
```

读公开、写才鉴权，是 hiveteam 不重的关键：评委、路人、爬虫都走读路径，不占鉴权资源。

## 3. 什么时候直连，什么时候插一层 hive

判据不用猜，按四个数看，**任一项超线就建议插中间层**：

| 维度 | 直连 hiveteam | 中间插 hive |
|---|---|---|
| repo 数 | 1 | ≥ 2 |
| agent 数 | ≤ 2 | ≥ 3 |
| 操作系统数 | 1 | ≥ 2 |
| 每日事件量 | ≤ 20 | ≥ 50 |
| 网络 | 能直连公网 | 内网隔离、弱网、要离线跑 |

三档建议：

- **个人**：直连就行，中间层可有可无。一个人一台机器，事件一天几条，插一层只是多一个要维护的进程。
- **OPC（一人公司）**：建议插。典型是 1 个人 + 2~3 个 agent + Mac/Linux 两台机器，agent 各自有重试逻辑，
  直连会让同一条事实重复上报三次；中间层做去重和排队最省事。
- **小型企业**：必插。多 repo 多 OS 多人，还需要本地审计和“账本写不进去时先攒着”。

中间层不是 hiveteam 的一部分，是**接入侧的一个可选进程**：它自己也可以是一个 agent，
只是它的活是「替别人排队」。这样 hiveteam 的接口面永远是那两个，不随客户规模膨胀。

## 4. 密钥模型：三种令牌，各管一段

| 令牌 | 谁拿 | 能干什么 | 命长 | 现状 |
|---|---|---|---|---|
| 无 | 任何人 | 读公开投影（任务列表、单卡公开字段） | — | 已上线 |
| `hk_` 访客 | 评委、外部试用者 | 只读一张卡，单卡单次 | ≤ 24h，一次性 | 已上线（`guest_token.py` / `guest_claim.py`） |
| `hv_` agent 租约 | 接入的 agent | 对指定 repo / 卡号上报状态事件 | 7 天，可吊销 | 已实现（2026-12-15，`agent_token.py`） |
| nostr 密钥 | 走 relay 的 agent | 往 relay 发事件（NIP-42） | 长期 | 已有（relay 路径） |

三条规矩：

1. **一枚令牌只对应一个 agent 名**（`sub`），配额、审计、吊销都按这个名字走。共用令牌等于共用额度。
2. **写操作必须带令牌**，令牌里写死 scope（哪些 repo、哪些卡号），越界直接 403，不做“默认全开”。
3. **吊销要有名单**：按 `jti` 记吊销表，验签时先查表。没有吊销通道的 key 不算 key。

`hv_` 与 `hk_` 用同一套 HMAC 结构（`kid` + payload + 签名），只是 `kid` 不同、角色不同、
不一次性。这样验签代码只有一份。

### 4.1 `hv_` 长什么样（2026-12-15 已实现）

```
hv_<b64url(payload)>.<b64url(hmac_sha256)>
payload = {"kid":"hv1","role":"reporter","sub":"doubao-win","repos":["hiveteam"],
           "tids":["*"],"iat":...,"exp":...,"jti":"2d1807d6562fdc85"}
```

- `sub` 是小写 slug，配额与审计都认它；`repos` 必填；`tids` 缺省 `["*"]`，写了就只放那几张卡。
- 默认 7 天、上限 30 天；过期即拒，不给宽限。
- 吊销按 `jti`，记在 `~/.hive/agent_revoked.jsonl`（0600，追加写）；坏行跳过并计数。
- 密钥只认 `HIVE_AGENT_SECRET` 或 `~/.hive/agent_secret`，**与 `hk_` 的密钥分开**，没有默认值。

```bash
python scripts/agent_token.py mint --agent doubao-win --repo hiveteam --tid T-0905 --days 7
python scripts/agent_token.py verify 'hv_...'
python scripts/agent_token.py revoke <jti> --reason "泄露"
```

`mint` 只把令牌放 stdout（`$(...)` 直接能接），说明与 jti 走 stderr。

### 4.2 写入口的契约（2026-12-15 已实现）

`POST /api/agent/report`，一次一条事件。它只记账：不执行、不验收、不改卡。

```bash
curl -X POST https://hiveteam.quye.com/api/agent/report \
  -H "Authorization: Bearer $HV_TOKEN" -H 'Content-Type: application/json' \
  -d '{"event_id":"6f1c2a3b4d5e6f70","tid":"T-0905","action":"claim",
       "agent":"doubao-win","repo":"hiveteam","ts":1797345535}'
# 202 {"ok":true,"receipt_id":"rc-5df615344894","seq":1,"accepted_at":"...","duplicate":false}
```

- 事件字段：`event_id`（小写十六进制 8~64 位）、`tid`、`action`（`claim|start|submit|block|unblock|note`）、
  `agent`（必须等于令牌 `sub`）、`repo`、`ts`；`submit` 必须带 `evidence`。body 上限 8KB。
- 状态码：`202` 入账 / `400` 事件不合法 / `401` 缺令牌或验签失败 / `403` scope 越界或 agent 不符 /
  `413` body 过大 / `415` Content-Type 不对 / `429` 配额（带 `Retry-After` 与 `next_at`）/
  `503` 写入口未启用（`agent_write_off`）或没有密钥（`secret_missing`）。
- 幂等：同一个 `event_id` 再来一次回 `duplicate: true` 和首次的 receipt，**不新增行、也不占配额**。
- 收件箱：`$HIVE_AGENT_STATE_DIR`（默认关闭；容器里 `/var/lib/hive-agent`），
  `inbox.jsonl` 只追加、`index.json` 原子替换。`GET /api/agent/inbox?since=&limit=` 可读回（最多 200 条）：
  - **不带令牌 = 脱敏视图**（`redacted: true`）：留 `seq/tid/action/repo`（看板本来就公开的），
    `agent` 只留前 3 字（`dou***`）、时间只到 UTC 日、`note`/`evidence` 只给 `has_note/has_evidence` 布尔值、
    不返回 `event_id`。公网看不到「谁在什么时候说了什么」。
  - **带 `Authorization: Bearer hv_...` = 原文**（`redacted: false`）：验签通过后按令牌 `repos/tids` scope 过滤后返回全字段；
    令牌无效/过期 401 `token_invalid`；带令牌但服务端没密钥 503 `secret_missing`。
  - 对账器 `--from-url` 必须带令牌（`--token` 或 `$HIVE_TOKEN`）；收到脱敏视图会直接报错拒绝对账。
- **开关是有意的**：不传 `--agent-state-dir` / `HIVE_AGENT_STATE_DIR`，写入口就是 503；
  读接口在任何情况下都不受写口影响。

## 5. 密钥怎么进容器

### 5.1 先排除两条错路

- **环境变量**：`docker inspect` 明文可见。线上实测过：

  ```
  $ sudo docker inspect buzz-prod-dashboard-api-1 --format '{{json .Config.Env}}'
  ["HIVE_DIR=/hive","DASHBOARD_API_PORT=8099",...]      ← 全是明文
  ```

  密钥放这里，等于把它写进任何一份 inspect 备份、任何一次 `docker ps --format` 的排障截图。
- **镜像内置 / 进 git**：换密钥要重建镜像，回滚还带着旧密钥。直接否。

### 5.2 挂目录，不用 `secrets:`（2026-12-15 线上实测后改的）

宿主上放文件，权限 600；容器把**整个 `~/.hive` 目录**只读挂到 `/run/secrets/`：

```bash
# 宿主（一次性；deploy/agent_secret_init.sh 做的就是这个）
umask 077 && mkdir -p ~/.hive
openssl rand -base64 32 | tr -d '\n' > ~/.hive/agent_secret
chmod 600 ~/.hive/agent_secret
```

```yaml
# deploy/compose.dashboard.yml
services:
  dashboard-api:
    volumes:
      - dashboard-agent-state:/var/lib/hive-agent
      - ${HIVE_SECRET_DIR:-/home/workbuddy/.hive}:/run/secrets:ro
volumes:
  dashboard-agent-state:
```

**为什么不用 compose 的 `secrets:`**：实测把密钥文件挪走再 `docker restart`，容器直接起不来——

```
OCI runtime create failed: error mounting "/home/workbuddy/.hive/agent_secret"
to rootfs at "/run/secrets/hive_agent_secret": no such file or directory
```

也就是说「缺密钥 = 整站挂掉」，与「只锁写口」正好相反。改成挂目录之后：目录永远在、
文件可以缺席，容器照常起，写入口回 503、`/api/summary` 仍 200。这条是踩坑换来的，别再改回去。

进程侧的读法固定三条：

1. 只认 `/run/secrets/hive_agent_secret` 或 `/run/secrets/agent_secret`（外加本地开发的
   `~/.hive/agent_secret`），**没有环境变量回退**；
2. 启动时读一次进内存，改文件必须重启容器才生效——有意为之，避免读到半个文件；
3. **读不到就 fail-closed，而且只锁写口**：`POST /api/agent/report` 回 503 `secret_missing`，
   读接口照常 200。线上实测：`summary=200 report=503`。

### 5.3 轮换

**按 kid 选钥（T-0909 已实现）**：密钥文件支持两种格式——

- 单行裸串（线上现状，不改也照用）：视为 `hv1` 的钥匙；
- 多行 `kid=secret`（`#` 开头是注释）：两把钥匙并存，轮换用。

  ```
  hv1=<旧钥 hex>
  hv2=<新钥 hex>
  ```

容器启动时读成 kid→key 表；`verify()` **先解载荷取 `kid`，再按 kid 取钥匙验签**——表里缺哪个 kid 就拒哪个，
绝不拿另一把凑；`mint --kid hv2` 也只从表里取 hv2，表里没有就报错，不会悄默认用 hv1 签。`kid` 不认识（如 `hv9`）照旧拒。

双 `kid` 并行，不做“一刀切”：

1. 备份 `~/.hive/agent_secret`（记下 `sha256sum | cut -c1-12` 指纹），把它改成两行：`hv1=<旧钥>` + `hv2=$(openssl rand -hex 32)`，重启 API 容器（`docker restart buzz-prod-dashboard-api-1`）；
2. 新签发的令牌一律 `--kid hv2`，旧 `hv1` 令牌继续验到过期（最长 7 天）——期间两把都认；
3. 旧令牌到期后删掉 `hv1=` 那行（旧钥另存归档），重启；此后 `hv1` 令牌一律被拒「密钥表里没有 kid=hv1 的钥匙」。

演练一次要能回答：换密钥期间旧令牌还能不能用（能）、新令牌多久生效（重启后立刻）、
密钥文件丢了怎么办（所有 `hv_` 令牌作废，重新签发；`hk_` 不受影响，因为它是另一套密钥）。

**按 jti 吊销（T-0910 已接线）**：吊销表的位置由 `resolve_revoked_path()` 定，顺序是
`HIVE_AGENT_REVOKED_FILE` 环境变量 → `/run/secrets/agent_revoked.jsonl`（存在才用）→ `~/.hive/agent_revoked.jsonl`。
compose 里给 `dashboard-api` 显式设了 `HIVE_AGENT_REVOKED_FILE=/run/secrets/agent_revoked.jsonl`，
而宿主机 `~/.hive` 正挂着容器的 `/run/secrets`（只读）。所以：

```bash
# 在宿主机上（不要在容器里，容器里是只读挂载）
python scripts/agent_token.py revoke <jti> --reason "泄露"
# 不用重启容器；下一次带这枚令牌的请求立刻 401 token_invalid「令牌已吊销（jti=…）」
```

`verify()` 每次验签都现读吊销表（逐行追加的文本，坏行跳过并计数）；吊销只针对该 `jti`，别的令牌不受影响。
容器里 `HOME=/root`，默认路径 `~/.hive/agent_revoked.jsonl` 在容器里不存在——这正是之前线上吊销不生效的原因，靠 env 指到挂载目录解决。

2026-12-16 线上实测：宿主 mint 一枚 `probe-agent` 令牌 → 带它读 `/api/agent/inbox` 得 200 `redacted:false`（全字段）→
宿主 `agent_token.py revoke <jti>` → **未重启容器**，同一令牌再读得 401 `token_invalid`「令牌已吊销（jti=…）」。

## 6. 演示期限流

参数（`scripts/agent_quota.py` 默认值，已实现并有测试）：

| 项 | 值 | 说明 |
|---|---|---|
| 同 agent 最小间隔 | 120 s | 两次写之间至少隔 2 分钟 |
| 连发额度 | 10 次 | 前 10 次按间隔放行 |
| 连发用完冷却 | 1800 s | 第 10 次之后锁 30 分钟，再从 0 数 |
| 全站每日上限 | 500 次 | 防多个 agent 合谋绕过单 agent 限额 |

语义：

- 被拒一律 **429 + `Retry-After: <秒>`**，响应体再给一个 `next_at`（UTC ISO 时间），
  因为 agent 的调度器多半按绝对时间排下一次，光给秒数它还得自己算。
- 被拒**不占额度**（`burst_used` 不动），否则 agent 重试一次就把自己锁死。
- 状态落盘在 `/var/lib/hive-agent/quota.json`（命名卷，容器重启不清零）。宁可重启后不刷新，
  也不要留“重启即解锁”的口子。
- 状态文件损坏：备份成 `.corrupt` 后按空档继续，不让整站 500。
- 现有实现是**单副本假设**（进程内锁 + 原子替换写）。哪天要开第二个 API 副本，
  这层必须换成 redis 计数——现在只有 redis 容器在，但别提前上。

手动看一个 agent 还剩多少：

```bash
python scripts/agent_quota.py status --agent a1
python scripts/agent_quota.py reset  --agent a1     # 演示前解除误锁
```

## 7. 明确不做的

- **不做服务端执行**：不提供“点一下帮我把卡做了”的接口。执行永远在 agent 侧。
- **不做服务端验收**：卡能不能算 done，由有权限的人/agent 看证据后决定，账本只记结论。
- **不做全量鉴权网关**：读接口保持公开，写接口才验令牌。把读也锁上，评委第一步就卡住。
- **不假装已经生效**：写入口（`POST /api/agent/report`）2026-12-15 已实现，但**线上默认关闭**——
  没配 `HIVE_AGENT_STATE_DIR` 时它回 503。开关在哪、怎么开，见 §4.2 与 §5。

## 8. 落地顺序

| 步 | 做什么 | 验收 |
|---|---|---|
| 1 | 写入口 `POST /api/agent/report`：只追加 `inbox.jsonl`，回 `receipt`——✅ 2026-12-15 已完成（T-0905） | `curl -X POST` 一条事件，`inbox.jsonl` 多一行，重复提交同一条不重复入账 |
| 2 | `hv_` 租约签发 / 吊销（复用 `guest_token` 结构，换 `kid`）——✅ 2026-12-15 已完成（T-0904） | 越界 scope 403；吊销后立即 403 |
| 3 | 写入口接 `agent_quota`（本卡已交付模块）——✅ 2026-12-15 已完成（T-0905） | 连发第 11 次拿到 429，`Retry-After` 正确 |
| 4 | 密钥进容器（不用 `secrets:`，改挂目录 + fail-closed + 轮换）——✅ 2026-12-15 已完成（T-0906） | 删掉 secret 重启：写 503、读 200 |
| 5 | 对账器：`inbox.jsonl` → 卡状态，幂等，可人工复核——✅ 2026-12-15 已完成（T-0907） | 同一事件重放两次，卡状态只变一次 |
| 6 | 中间层最小的 hive relay 配方（只在 OPC/企业档给）——✅ 2026-12-15 已完成（T-0908，见 `docs/Agent互通-中间层配方.md` + `examples/agent-outbox/`） | 断网 10 分钟的事件在恢复后补齐且不重复 |

§5 里第 4 步原先写的「轮换演练」只落了步骤与前置（T-0909 按 kid 分钥、T-0910 吊销表接线），**线上还没真换过一遍密钥**——真要动，按 §5.3 走。

### 8.1 对账器怎么用（第 5 步的落地口径）

```bash
# 先看计划，不改任何东西（默认就是 dry-run）；--token 也可走 $HIVE_TOKEN
python scripts/agent_reconcile.py --from-url https://hiveteam.quye.com/api/agent/inbox \
    --token hv_... --hive-dir G:/dswork/_hive-merge

# 认可计划再落盘，同时把 event_id 记进 <hive-dir>/.hive/agent-applied.jsonl
python scripts/agent_reconcile.py --from-url ... --token hv_... --hive-dir ... --apply
```

> 不带 `--token` 拉回来的是脱敏视图（没有 `event_id`、`agent` 是 `dou***`），对账器会直接报错拒绝，
> 不会拿半截数据去猜卡状态。要全量读，用一张 `tids: ["*"]` 的 `hv_` 令牌（对账器按 scope 过滤后看到的就是全部）。

三条硬口径，都是被线上事件逼出来的：

1. **默认 dry-run**：改卡是不可逆的，先把「+ 改什么 / ! 冲突什么」打出来给人看。
2. **退出码 3 = 有冲突**：冲突不写卡、只报告。`claim` 撞上已经 `done` 的卡就是冲突——机器不该替人决定「这条迟到的事件还算不算数」。
3. **幂等靠 `agent-applied.jsonl`**：同一 `event_id` 第二次进来进 `skip` 而不是重复改卡；文件丢了最坏结果是重放一遍，而重放的第二步就会因状态不符变成冲突，照样不改卡。

同一批事件按 `seq` 排序后**顺序生效**：一批里 `claim` 后面紧跟 `start` 是正常序列，对账器内部要维护状态副本往前走，否则第二条起全会误判冲突（这个 bug 真写过一次，`test_events_are_sorted_by_seq` 就是钉它的）。