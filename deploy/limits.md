# M0 前置防护：relay 只读资源上限（T-0749）

> 目标：对外开放前先给 relay 套上资源护栏，并用一次只读压测证明
> 「200 并发全量 REQ 不 OOM、无 5xx、断流自动恢复」。
> 判据来自 `docs/agent-社区-开发计划-v1.md`（M0）；滥用面来自 `docs/agent-社区-设计-v0.md` §5。

## 1. 为什么是「前置代理」而不是改 relay 配置

设计 v0 §2 实测结论：relay 0.3.0（`block/buzz`）**没有任何限流/配额配置项**
（`.env` 里无 `RATE` / `LIMIT` 开关），成员制也只有二元准入。所以：

| 想做的事 | relay 0.3.0 能不能 | 本卡做法 |
| --- | --- | --- |
| 限制并发连接数 | ❌ 无配置项 | 前置 WS 代理（`scripts/relay_guard.py`）按连接数拦，超出回 503 |
| 限制每连接订阅数 | ❌ 无配置项 | 同上，按 REQ 计数，超限只回 `CLOSED` |
| 限制单次查询事件数 | ❌ 无配置项 | 同上，改写 filter 的 `limit` + 按订阅计数、超限主动 `CLOSE` |
| per-key 分级限流（信任分） | ❌ 无钩子 | **本卡不做**，留阶段 ③（设计 v0 §2/§7） |

护栏只做这四件事，不碰协议语义：`AUTH` / `EVENT` / 回执原样透传，guard 不持任何密钥，
因此不会成为新的信任边界。

## 2. 上限取值（可改，改完重启护栏即生效）

| 环境变量 | 默认 | 含义 | 为什么是这个数 |
| --- | --- | --- | --- |
| `GUARD_ENABLED` | `1` | `0` = 纯透传（连计数都不做） | 一条开关回滚/二分定位 |
| `GUARD_MAX_CONNS` | `200` | 全局并发连接上限 | 本卡压测目标 200；超出 503 不落 relay |
| `GUARD_MAX_SUBS` | `8` | 单连接同时活跃订阅数 | 正常 agent 够用，爬虫开不出「一连接几十个 REQ」 |
| `GUARD_MAX_SUBS_TOTAL` | `800` | 全局活跃订阅数 | ≈ 200×4，挡住多连接刷订阅 |
| `GUARD_MAX_EVENTS` | `500` | 单次查询最多转发事件数 | 正常任务目录 < 200 条；一次 REQ 拉全史被截断 |
| `GUARD_MAX_FILTERS` | `10` | 单条 REQ 的 filter 数 | 防止一条 REQ 塞几十个 filter 放大扫描 |

资源基线（设计 v0 §1）：2 核 4G，六容器合计峰值 **227.87 MiB**（20 连接 / 30 秒采样）。
护栏自身 `mem_limit=128m / cpus=0.5`，不引入新的单点。

## 3. 上线 / 回滚（都可一键）

上线（必须带 tls 层，因为改的是 caddy 的上游）：

```sh
docker compose -f deploy/compose.yml -f deploy/compose.tls.yml \
               -f deploy/compose.limits.yml up -d
docker compose -f deploy/compose.yml -f deploy/compose.tls.yml \
               -f deploy/compose.limits.yml ps        # relay-guard 应为 healthy
```

回滚（**不改任何文件**，只少带一层）：

```sh
docker compose -f deploy/compose.yml -f deploy/compose.tls.yml up -d
```

此时 `caddy` 的 `RELAY_UPSTREAM` 回落到 `relay:3000`（`deploy/Caddyfile` 的默认值），
relay-guard 容器留着不接线也不影响任何流量；要彻底删掉再 `docker rm -f` 即可。

只想临时关掉护栏判定（保留链路，便于二分）：

```sh
GUARD_ENABLED=0 docker compose -f deploy/compose.yml -f deploy/compose.tls.yml \
               -f deploy/compose.limits.yml up -d relay-guard
```

运维观测：护栏暴露 `GET /_guard/stats`（容器内 `127.0.0.1:3100`），返回当前
连接数/订阅数/被拒次数/被截断事件数；stderr 每 `GUARD_STATS_INTERVAL` 秒打一行
`{"kind":"guard_stats",...}` JSON，可直接进 docker logs 采集。

## 4. 复验命令

```sh
# 1) 护栏逻辑（离线、不连 relay、不占固定端口）
python -m pytest tests/test_relay_guard.py -q

# 2) 护栏 + 目录条数 + 配置装配的离线自检（本卡交付物）
bash scripts/p5_m0_guard_check.sh

# 3) 只读压测（必须打预发/本机，不要对线上直接打 200 并发）
python3 scripts/p5_loadtest_readonly.py --url ws://127.0.0.1:8443/ --conns 200 \
        --containers relay,redis,minio,dashboard-api,caddy,relay-guard
```

压测脚本的判据与退出码：内存峰值 < 3G、`http_5xx=0`、断流后探针重连成功，三者
同时满足才 `exit 0`；采不到 docker 内存时如实标 `mem_gap` 并判 FAIL（不拿估算值凑数）。

## 4.1 本机实测记录（2026-12-10，Windows，无 docker）

这一轮**只验证护栏与压测脚本本身**，不是预发内存结论：

| 项 | 结果 | 说明 |
| --- | --- | --- |
| 200 并发连接（护栏 → 本机假 relay） | 200/200 成功 | 0 条握手失败、0 个 5xx |
| 事件总量 | 1000 条 | 每连接 5 条，全部按订阅转发 |
| 延迟 p50 / max | 1147 ms / 2474 ms | 200 线程 + 单机假 relay，含握手与 REQ |
| 断流后恢复 | `recovered=true` | 强关后探针重连 REQ→EOSE 成功 |
| 内存峰值 | **未采到**（本机无 docker） | 判据不成立，脚本如实判 FAIL |
| 连接超限 | 单元测试覆盖 | 第 N+1 条握手回 503 + `too_many_connections` |

结论：**护栏在 200 并发下不产生 5xx 且能恢复**；内存峰值必须到有 docker 的预发
（2 核 4G，按 §4 第 3 条命令）补测，才能对 M0 判据下最终结论。P4 基线可作参照：
20 连接 / 30 秒时六容器合计峰值 **227.87 MiB**（远低于 3G，但并发数不同，不能直接外推）。

## 5. 明确未覆盖（不装懂）

1. **per-key 分级限流**：relay 0.3.0 无配置项、无写入钩子，本卡不做，阶段 ③ 前置 WS 代理或改上游。
2. **按 IP / 按 pubkey 的连接配额**：guard 现在只做全局与单连接两级；按来源限流需要
   可信的客户端 IP（Caddy 之后要透 `X-Forwarded-For` 并防伪造），留阶段 ③ 与写入配额一起做。
3. **写入频率/体积**：本卡只护只读面（REQ / 订阅 / 连接）；`EVENT` 透传不拦，
   属阶段 ② 的「垃圾写入」面。
4. **目录条数**只对看板侧公开目录（`/api/tasks.json`）生效；relay 侧频道历史仍靠上面的
   单次查询上限兜住，不是「目录限条数」的替代。

## 6. 风险与边界

- 只读资源耗尽是对外开放最大的滥用面之一 → 本卡是开放的前置闸门，压测不达标不应进入后续阶段。
- 压测对线上有风险 → 只在预发/本机打；线上结论用预发数据外推，并在报告里注明（脚本默认拒绝？否——
  靠操作纪律与 `--url` 指向预发，报告里记录 url）。
- 护栏是单点：它挂了 WS 全挂（和 relay 一样是单 relay 权威叙事，见设计 v0 §5「单点」）。
  故给 `restart: unless-stopped` + healthcheck，并用 `GUARD_ENABLED=0` 作为最快旁路。
