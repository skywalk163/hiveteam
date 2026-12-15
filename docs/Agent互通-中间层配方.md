# 中间层配方：单机直连 / OPC / 小企业

> 这份文件只解决一件事：**agent 到 hiveteam 的路怎么铺**。
> 中间层不是 hiveteam 的一部分，是接入侧的一个进程，它只做三件事——排队、去重、断网补齐。
> **它不做任务语义**：不判断该不该验收，不替人改卡，不改写事件内容。

## 0. 三档对照：什么时候要插一层

| 档 | 现场 | 走法 | 代价 |
|---|---|---|---|
| 单机直连 | 1 人 / 1 台机器 / 1~2 个 agent / 1 个 repo | 一个 `hv_` 令牌 + curl 或 `agent_outbox.py` 直接 POST | 断网那次上报丢掉，重发要手工 |
| OPC | 1 人 / 2~3 个 agent / 2 台机器 | 每台机器一个本地 `outbox.jsonl`，cron 每分钟 flush | 多一个进程、多一个文件，5 分钟能搭完 |
| 小企业 | 多 repo / 多 OS / 有隔离网段 / agent 数 ≥5 | 中间层一台常驻：收本地事件 → 排队 → 统一出网；隔离网只连中间层 | 要有人管这台机器、要留审计 |

判据不用想太细，看四个数：**repo 数 ≥3、agent 数 ≥5、OS ≥2、每天事件 ≥200**——命中两条，就该上中间层。

## 1. 单机直连（10 行以内）

```bash
# 1) 拿令牌（在协调仓那台机器上签发，把 T-xxxx 换成你要报的卡）
python scripts/agent_token.py mint --agent a1 --repo hiveteam --tid T-0908 --days 7
# 输出形如 hv_eyJraWQiOiJodjEi....，记下来（只显示一次）

# 2) 报一条事件
curl -sS -X POST https://hiveteam.quye.com/api/agent/report \
  -H "Authorization: Bearer hv_..." -H 'Content-Type: application/json' \
  -d '{"event_id":"6f1c2a3b4d5e6f70","tid":"T-0908","action":"claim",
       "agent":"a1","repo":"hiveteam","ts":1766000000}'
```

跑完看到什么：`{"ok":true,"receipt_id":"...","seq":N,"duplicate":false}`。
再发一次同一条（同一个 `event_id`），拿到 `duplicate:true`，`seq` 不变——**这就是幂等**，别把它当报错。

`event_id` 自己生成，16 位十六进制即可（`python -c "import os;print(os.urandom(8).hex())"`）。
**别用时间戳当 event_id**：两台机器同一秒会撞。

## 2. OPC：本地发件箱 + cron（40 行以内）

现成脚本：`examples/agent-outbox/outbox.py`（只用标准库，无第三方依赖）。

```bash
# 入队（断网也照样入，先落盘）
python examples/agent-outbox/outbox.py --endpoint https://hiveteam.quye.com --token hv_... \
  --outbox /var/lib/agent/outbox.jsonl \
  --enqueue '{"event_id":"6f1c2a3b4d5e6f71","tid":"T-0908","action":"start",
              "agent":"a1","repo":"hiveteam","ts":1766000000}'

# 发出去（放进 cron，每分钟一次；也可以 workflow 里手动调）
python examples/agent-outbox/outbox.py --endpoint https://hiveteam.quye.com --token hv_... \
  --outbox /var/lib/agent/outbox.jsonl --flush

# 看攒了多少、有没有判死的
python examples/agent-outbox/outbox.py --outbox /var/lib/agent/outbox.jsonl --status
```

```cron
* * * * * HIVE_TOKEN=hv_... /usr/bin/python3 /opt/agent/outbox.py --endpoint https://hiveteam.quye.com --outbox /var/lib/agent/outbox.jsonl --flush >> /var/log/agent-outbox.log 2>&1
```

跑完看到什么：`[outbox] 发出 1，仍在排队 0，判死 0`。
服务挂掉时是 `发出 0，仍在排队 1，判死 0`——**事件没丢**，等下一分钟再来。

三条内建规则（写在代码里，不用你配）：

- 退避 5s / 30s / 120s / 120s / 120s，第 5 次还不成就判死，等人看；
- 4xx（令牌过期、字段非法）**不重试**——重试只会把同一个错刷 5 遍；
- 同一 `event_id` 入队两次，第二次直接丢弃（本地去重），服务端再兜一次幂等。

## 3. 小企业：中间层守则

一台常驻机器（能出网的那台），替内网所有 agent 出网。它只做四件事：

1. **只排队**：收到 agent 的事件就落盘，立刻回 `202 accepted` 给 agent（别让 agent 等公网）。
2. **只重试**：出网失败按退避重发，**不改写任何字段**——改了就不是同一条事实了。
3. **本地留审计**：每个事件在本地的入队、每次尝试、最终结果都记一行（`outbox.jsonl` + `.state.json` 已经够）。
4. **账本写不进去先攒着**：hiveteam 挂了、令牌过期了，事件留在本地，不删、不丢、不"猜"结局。

中间层**不做**的事（越界就会变成第二个 hiveteam）：

- 不判断卡该不该 `done`——验收归人；
- 不合并/聚合事件（"三次 claim 折成一次"是错的，重复本身是信息）；
- 不给 agent 发指令、不调度任务——那是 hive 的事，不是中间层的事。

**什么时候该从"中间层"升级到"自建服务"**（三条命中两条）：

- 事件量 > 5 万/天，单个 JSONL 已经不好 grep；
- 需要按 repo/agent 出配额与计费，而不只是流控；
- 有 ≥3 个隔离网段要各自出入，靠一个进程和一张表撑不住。

到那一步，中间层该做的是**换成真队列 + 数据库**，而不是继续在 `outbox.jsonl` 上加功能。

## 4. 踩过的坑（都是真事）

| 现象 | 原因 | 怎么办 |
|---|---|---|
| 上报后 keep-alive 连接下一条请求变成 `501 Unsupported method ('{...}POST')` | 服务端 401 提前 return，没读完 body | 已在服务端修（先读干净 body 再鉴权）；自己写客户端时也别复用被拒连接的 body |
| 容器因为缺密钥**起不来** | compose `secrets:` 在文件缺失时 mount 失败 | 服务端已改挂目录；客户端无感 |
| 同一条事件报了三次，卡状态跳来跳去 | agent 各自重试，没有共享 `event_id` | 所有重试必须复用同一个 `event_id`，不要每次重试重新生成 |
| 断网期间事件"消失" | 直接 POST 失败就 `except: pass` | 先落盘再发，失败留在队列里 |
| 多机时钟不一致，事件顺序乱 | 各自打本地时间戳 | 以服务端 `seq` 为准排序，`ts` 只用于显示 |

## 5. 一句话结论

**单机别加中间层，OPC 用 outbox 就够，小企业才需要一台常驻的"只排队不解释"的机器。**
中间层存在的唯一理由是把"断网/抖动/重复投递"挡在 hiveteam 外面，它不该长出自己的判断。