# G4 席 C：工程与成本（2 核 4G / 10M 下怎么落地）

> 席位：C（工程与成本）｜领取：doubao-win｜口径：只给「最小实现路径 + 可测量开销」，不给人日、不估工期。

## 结论

四条线都能在 2 核 4G / 10M 上跑，**但 D1 现在的形态已经是成本最高的那一条**：每 5 分钟一次 `git fetch` + 全量重写 1.85MB `status.json`，日均写放大约 519MB、CPU 约 14 分钟。先把这条的取样/写入解耦（fetch 15 分钟一次、出数 5 分钟一次），再谈 D2~D4；否则后面的线一开启，10M 与 4G 会先被自家采样打满。

## 论证

实测基数（2026-12-14，ECS 上 `deploy/refresh_snapshot.sh` 单轮 2.9 秒；线上取值）：

| 项 | 实测 | 折算 |
| --- | --- | --- |
| 单轮刷新 | 2.9s（HEAD 已对齐、无新提交） | 288 轮/日 ≈ 14 分钟 CPU，约单核 1% |
| `status.json` | 1,845,083 字节 | 每轮整份重写 ≈ 519MB/日写盘 |
| `/api/summary` | 55,952 字节 / 0.389s | 缓存命中时毫秒级（`fetch_ms≈65`） |
| `/dashboard` | 67,456 字节 | 首屏一次 |
| `git fetch --depth 1` | 288 次/日 | 每次一个 pack 协商；GitHub 抖动时单轮可达 10~20s |

四条的**最小**实现路径，按成本从低到高：

- **D1（灯）**：已有 `deploy/refresh_snapshot.sh` + 一行 crontab，增量只需 ① 把 `fetch` 从 5 分钟改 15 分钟（出数仍 5 分钟，用上一版镜像出数，`[warn]` 已支持）；② 出数前后比对内容哈希，未变则不 `mv`（省 519MB/日 的写放大）；③ `refresh.log` 加自截断（保留 2000 行）。这三条都在本机可测，不依赖 ECS。
- **D2（广场）**：`/api/proposals` 已有 `scripts/proposals_api.py` 与 `scripts/proposal_intake.py` 模块，部署时缺一个就 502（今天踩过）。议题正文存 relay + JSON store，单次写盘 + 一次 git 命令 < 1s，CPU 可忽略；真正的成本在**常连**：每个 SSE 客户端占一个 `ThreadingHTTPServer` 线程，4G 内存下并发 50 左右见顶。
- **D3（规矩）**：影子模式是离线重放，324 张卡量级在毫秒级，每天一次 cron 足够；不要做成实时打分，那会把 dispatch 的关键路径拉长。
- **D4（招人）**：签发 token 是 CLI 单次操作，无常驻开销；成本在密钥保管与审计行落盘，不在算力。

一个必须写进卡面的边界：`ecs_accept.py` 的健康阈值是 24 小时新鲜度，而 D1 的门禁是 `data_age_s ≤ 600s`，两者差 144 倍——**同一个「健康」概念存在两套阈值**，部署时会互相打脸。要么把 `ecs_accept.py` 的 freshness 阈值收窄，要么在卡里写清「验收用哪一套」。

## 判据

按本席主张，D1 的收口判据必须是**开销判据**，且只能在 ECS 上取：

```sh
for i in 1 2 3 4 5; do /usr/bin/time -f '%e' sh deploy/refresh_snapshot.sh; done   # 取 5 轮 median 与 P95
du -sb /home/workbuddy/dashboard-p3 | cut -f1      # 24h 前后各取一次，增量 ≤ 5MB
curl -s -o /dev/null -w '%{size_download} %{time_total}\n' https://hiveteam.quye.com/api/summary
```

阈值建议：单轮 P95 ≤ 10s（超了说明 fetch 在抖，不是出数慢）；24h 目录增量 ≤ 5MB（超了说明日志或备份在堆）；`/api/summary` 单次 ≤ 64KB、≤ 0.5s。三条都能机器判，不需要人看。

## 风险

最容易翻车的是**用空载数字冒充常态**：2.9 秒是在「HEAD 已对齐、无新提交、网络正常」下测的，一旦 hive 仓涨到千张卡、或 GitHub 抖动，单轮会线性变慢，而 flock 只是防叠跑、不防「每轮都超时」。所以卡面必须要求 P95 而不是单次最好值。

判据被刷绿的三条路：① 在本机 Windows 上测出 2.9s 就写进卡——机器不同、网络不同；② 只统计成功轮，把 `[warn]` 那几轮剔掉，P95 自然好看；③ 把 `data_age_s ≤ 600s` 的取样改成「每 5 分钟取一次、取最后一次」——cron 停 4 分钟后照样绿。防空改法：取样脚本落在仓里（`scripts/refresh_cost.py`（新增）），输出 median/P95/失败轮数，失败轮也计入分母。

本席主张自身的风险：先优化采样再开 D2，可能被读成「又一轮技术自嗨」。边界是——只允许改刷新节奏与日志轮转这两处，不改看板逻辑、不动前端。

## 证据

- 单轮 2.9s、`status.json` 1,845,083 字节、`refresh.log` 每轮一行：见 `deploy/refresh_snapshot.sh` 与 `docs/看板快照-刷新一条命令.md` §5、§7。
- 线上体积/耗时：`/api/summary` 55,952 字节 / 0.389s、`/api/healthz` 141 字节 / 0.22s、`/dashboard` 67,456 字节（同日实测）。
- 两套阈值并存的证据：`scripts/ecs_accept.py` 的 freshness 判 24h；`docs/G4-开门之后-计划-讨论稿.md` §0 的门禁写「≤ 2×poll」。
- 引用：`deploy/refresh_snapshot.sh`、`scripts/ecs_accept.py`、`scripts/proposals_api.py`、`scripts/proposal_intake.py`、`docs/看板快照-刷新一条命令.md`、`web`。
- 本文提到的 `scripts/refresh_cost.py`（新增）、`scripts/healthcheck.py`（新增）尚未存在，已按 README 规则标注。
