# agent-outbox：给人抄的最小发件箱

一份只依赖标准库的脚本：**先落盘、再上报、失败退避、同一条只报一次**。
它对应 `docs/Agent互通-中间层配方.md` 的「OPC」档；单机直连不需要它，直接用 curl。

## 快速上手

```bash
# 1) 入队一条事件（离线也能入）
python outbox.py --endpoint https://hiveteam.quye.com --token hv_... \
  --outbox /var/lib/agent/outbox.jsonl \
  --enqueue '{"event_id":"6f1c2a3b4d5e6f71","tid":"T-0908","action":"start",
              "agent":"a1","repo":"hiveteam","ts":1766000000}'

# 2) 发出去（cron 每分钟一次即可）
python outbox.py --endpoint https://hiveteam.quye.com --token hv_... \
  --outbox /var/lib/agent/outbox.jsonl --flush

# 3) 看队列
python outbox.py --outbox /var/lib/agent/outbox.jsonl --status
```

令牌和地址也可以走环境变量：`HIVE_ENDPOINT`、`HIVE_TOKEN`。

## 自测（这张卡的判据）

```bash
$ python examples/agent-outbox/outbox.py --self-test
[PASS] 正常上报  sent=1 attempts=1
[PASS] 服务 500 重试后入账  attempts=3 state=sent
[outbox] 跳过重复 a1b2c3d400000003（已 pending，尝试 0 次）
[PASS] 重复 event_id 只入账一次  enqueue=True/False posts=1
[PASS] 4xx 不重试  attempts=1 last=403 None 不重试（要人改）
[PASS] 断网不丢、恢复后补齐  断网 sent=0 仍 pending=True 恢复 sent=1

5/5 通过
```

自测在本地起一个假 `/api/agent/report`（`127.0.0.1` 随机端口），按脚本依次返回 500 / 403 / 202，
所以**不需要网络、不需要真令牌**，也不会碰到线上。

## 行为约定

| 情况 | 行为 |
|---|---|
| 服务回 200/202 | 标 `sent`，之后不再发 |
| 服务回 5xx / 连不上 | 退避 5s / 30s / 120s / 120s / 120s，第 5 次不成标 `dead` |
| 服务回 429 | 听 `retry_after`（但不小于自己的退避），不算致命 |
| 服务回 4xx（401/403/400/413） | 直接标 `dead`，**不重试**，等人改令牌或改事件 |
| 同一个 `event_id` 再入队 | 直接丢弃并打一行提示（本地去重） |
| `outbox.jsonl` 里有半行（断电） | 跳过该行，不影响其他事件 |
| `<outbox>.state.json` 坏掉 | 备份成 `.bad-<时间戳>`，按空档继续，不阻塞发送 |

## 文件

- `outbox.jsonl`：事件正文，只追加，一行一条。这是**事实**，别手工改。
- `outbox.jsonl.state.json`：每条事件的状态（`pending`/`sent`/`dead`、尝试次数、下次可发时间）。这是**进度**，删了最多重放一遍。

## 它故意不做的事

- 不判断卡该不该 `done`——验收归人；
- 不聚合事件（"三次 claim 折一次"是错的，重复本身是信息）；
- 不引第三方库、不引 redis / 消息队列——这个量级用不上；
- 不承诺"自动补齐"之外的魔法：补齐靠磁盘上这份 jsonl，不靠重试次数。

## 多机注意

多台机器各跑一个 outbox，**同一个事实只能有一个 `event_id`**。
重试要复用同一个 id，不要在重试时重新生成——否则服务端看到的是三条不同的事实，卡状态会被推来推去。

排序以服务端 `seq` 为准；本机 `ts` 只用来显示，别拿它判先后（多机时钟会差）。