# L2 看板只读 API（T-0676）

P2 的 Task-as-Room 闭环把证据都沉淀在 Buzz 频道里，观众打开页面只看到一个聊天应用。
本卡做一层**只读投影 + 推送**：把 hive 的卡片流转、agent 身份、三远端同步聚合成
"看得懂的过程"，供 `web/dashboard.html`（T-0672）消费，字段与 `web/sample-summary.json`
逐字对齐。

- 产物：`scripts/dashboard_api.py`（零第三方依赖，标准库 `http.server`）
- 验收：`python -m pytest -q tests/test_dashboard_api.py`（33 例，离线可跑）

---

## 1. 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/summary` | 聚合快照（看板主数据，前端 5s 轮询降级也打它） |
| GET | `/api/stream` | SSE：连上先推一份 summary，之后有变化推 summary、无变化推心跳 |
| GET | `/api/card/<tid>` | 单卡详情（原卡面全字段，含 `result` / `verify` / `summary`） |
| GET | `/api/healthz` | 存活探针，永远 200；带 `snapshot` / `age_s` / `last_error` |

`/api/summary` 的键（与 `web/sample-summary.json` 同名同形，前端可直接吃）：

```json
{
  "generated_at": "2026-12-08T00:31:30+08:00",
  "source": "hive-status",
  "counts": {"ready": 3, "assigned": 0, "running": 2, "submitted": 0,
             "done": 540, "shelved": 7, "blocked": 1, "closed": 2, "total": 555},
  "today": {"date": "2026-12-08", "done": 2},
  "today_done": 2,
  "cards": [{"id": "T-0676", "title": "...", "state": "running", "owner": "doubao-win",
             "priority": "P1", "repo": "hiveteam", "series": "hiveteam-d15d21",
             "updated_at": "2026-12-08T00:14:38+08:00", "finished_at": ""}],
  "cards_truncated": true,
  "agents": [{"id": "doubao-win", "done": 161, "running": 1, "submitted": 0,
              "total": 162, "last_active": "2026-12-08T00:14:38+08:00"}],
  "series": [{"name": "hiveteam-d15d21", "total": 8, "done": 2, "running": 3,
              "states": {"done": 2, "running": 3, "ready": 3}, "percent": 25}],
  "sync": {"hive": {"state": "up-to-date", "behind": false, "behind_by": 0,
                    "head_sha": "4fd0653...", "remote_sha": "4fd0653...",
                    "sync_error": "", "last_sync_at": "2026-12-08T00:15:52",
                    "repo_path": "G:\\dswork\\duan-light-merge\\hive", "clean": true}},
  "events": [{"ts": "2026-12-08T00:14:38+08:00", "tid": "T-0676", "title": "...",
              "from": "assigned", "to": "running", "agent": "doubao-win"}],
  "meta": {"fetch_ms": 57958, "fetched_at": "...", "cards": 555,
           "done_cards_kept": 120, "age_s": 0.0, "stale": false, "from_cache": false}
}
```

### 聚合口径

- **counts**：按 `state` 分组计数，未知状态原样作为额外键保留；`total` 恒等于卡片总数。
- **today**：按 `+8` 时区切自然日，统计 `state=done` 且 `finished_at`（缺则取最近活动时间）
  落在今天的张数；`--tz-offset` 可改。
- **cards**：非 `done` 的卡全给（流水线要摆），`done` 只留最近 `--max-done-cards`（默认 120）
  张，`counts.done` 仍是全量；`cards_truncated` 明确告诉前端"done 列被裁过"。
- **agents**：按 `owner`（缺则 `result_agent` / `claim_agent`）聚合：`done` / `running`
  （assigned+running）/ `submitted` / `total` / `last_active`，按完成数降序。
- **series**：按 `series` 字段聚合 `total` / `done` / `running` / `states` / `percent`；
  空 `series` 不聚成一个空名系列。
- **sync**：每张卡都带一份 `sync_health`，按 `repo_path` 去重取 `last_sync_ts` 最新的那份，
  产出 `state` / `behind` / `behind_by` / `head_sha` / `remote_sha` / `sync_error`。
- **events**：不读 hive 内部表，只从卡面时间戳反推迁移
  （`dispatched_at`→assigned、`claimed_at`→running、`shelved_at`→shelved、`finished_at`→done），
  `(ts,tid,from,to)` 去重后按时间倒序，默认留 60 条。

### SSE 帧

前端用的是 `EventSource.onmessage`（默认 `message` 事件），所以服务端**不发命名事件**，
只发未命名的 `data:`：

```
retry: 3000

data: {"summary": {...整份快照...}}

data: {"type": "heartbeat", "ts": "...", "age_s": 12.3, "snapshot": true}
```

- 连上立刻推一份 `summary`（有快照时），之后每 `--stream-interval`（默认 3s）一帧：
  有新一代快照就推 `summary`，没有就推心跳；心跳**不带** `counts/cards/agents`，
  否则前端会把它当新快照覆盖画面。
- 冷启动还没取到数时先推心跳（`snapshot: false`），取到后自动补一份 `summary`。

---

## 2. 性能实测（Windows，555 张卡）

| 场景 | 命令 | 耗时 |
| --- | --- | --- |
| 取数（hive 自动同步开） | `python hive.py status --json` | **65.8s / 71.3s**（两次） |
| 取数（摘要通道） | `python hive.py status --json --summary` | 26.3s（但缺 `sync_health` / `series`，不能用） |
| 取数（本 API，默认关自动同步） | `python scripts/dashboard_api.py --once --json` | **57.1s**（`fetch_ms=53880`） |
| 起服务后首份快照 | `GET /api/summary`（冷缓存） | 57.8s 内变 200；期间请求 5.1s 后得到 503 `warming`，不阻塞 |
| 聚合本身（555 卡，不含取数） | `aggregate(cards)` | 30~100ms（Windows 实测抖动；600 卡合成数据测试阈值 0.5s） |
| 命中缓存的 `/api/summary` | 同 | 毫秒级（序列化 56KB JSON 直接写 socket，不再跑聚合） |

结论：**慢的是 hive 取数，不是聚合**；看板不能按请求去跑子进程，否则每个观众都会
触发一次 60 秒的 `status`，协调仓直接被拖垮。所以做了下面这层缓存。

---

## 3. 缓存与刷新

```
请求 ──> 内存快照（唯一）──> 不过期就直出（毫秒级）
                │
                └─ 过期 → 后台线程补一口（请求不等待，先给旧快照 + meta.stale=true）
后台 Refresher ──> 每 --refresh 秒 force 刷新；连续失败指数退避（2/4/8 倍，封顶 15 分钟）
--cache-file   ──> 每次成功后原子落盘；重启先读盘（仅当盘上快照还在 TTL 内）
```

- `--ttl`（默认 60s）：快照"保鲜期"，过期后读请求会踢一次后台刷新，但**从不等待**。
- `--refresh`（默认 90s）：后台常驻刷新间隔；大于取数耗时，避免叠加。
- `--first-wait`（默认 5s）：仅在冷启动（一次快照都没有）时让请求等这么久，
  超时回 503 `{"error":"warming"}`，避免容器 healthcheck 被 60 秒取数拖死。
- `--cache-file`：默认 `$TMPDIR/hive-dashboard-summary.json`，容器里落在 `/tmp` 卷；
  `--no-cache` 关闭。落盘只存摘要卡（省体积），因此从盘上恢复时
  `/api/card/<tid>` 会标 `detail_truncated: true`，等下一次真取数补齐。
- 取数失败**不清空**已有快照：继续供旧数据，`meta.stale=true`、`/api/healthz` 的
  `last_error` 给出原因。看板宁可显示 2 分钟前的真实数据，也不要白屏。

---

## 4. 只读铁律

1. 进程唯一执行的外部命令是 `python <hive>/hive.py status --json`，别的子命令一个都不调；
   代码里也不出现写类子命令的字符串（测试用 AST 精确比对字符串常量，避免被
   `close_connection` 这类标识符误伤，见 `test_no_write_subcommand_strings_in_code`）。
2. 子进程默认注入 `HIVE_SYNC_NO_AUTOSYNC=1`：看板连 hive 自己的 ff-only 自动同步都不碰，
   协调仓的同步交给 hive 的常驻进程。需要时用 `--allow-autosync` 打开。
3. `--status-file` 模式下完全不碰 hive，只读一个本地 JSON（离线演示 / 前后端联调）。
4. `/api/*` 全是 `GET`/`HEAD`/`OPTIONS`，没有写接口；公开看板暂不做鉴权（P4 再收紧）。

自证：

```
python -m pytest -q tests/test_dashboard_api.py -k "readonly or status_command or write_subcommand"
```

---

## 5. 跨域与反向代理

- 默认放行 `https://hiveteam.quye.com`、`https://quye.com`、`http://localhost:*`、
  `http://127.0.0.1:*`；匹配到才回 `Access-Control-Allow-Origin`，名单外不回该头
  （不是 `*`，方便 P4 收紧）。`--allow-origin` 可重复追加，支持通配。
- `OPTIONS` 预检返回 204，允许 `GET, HEAD, OPTIONS` 与 `Last-Event-ID`。
- SSE 必须关缓冲：Caddy 侧 `flush_interval -1`（T-0675 的 Caddyfile 已按此配置），
  服务端同时回 `Cache-Control: no-store, no-transform` 与 `X-Accel-Buffering: no`。

---

## 6. 部署参数（与 T-0675 对齐）

T-0675 的 `deploy/compose.dashboard.yml` / Caddyfile 已约定：
`/api/*` 反代到 `dashboard-api:8099`，容器启动行 `python3 scripts/dashboard_api.py --serve --host 0.0.0.0 --port 8099`。
本脚本的 `--serve/--host/--port` 与之一致，无需改 T-0675。

| 环境变量 | 等价参数 | 默认 | 说明 |
| --- | --- | --- | --- |
| `HIVE_DIR` | `--hive-dir` | 脚本往上找含 `hive.py` 的 `hive/` | **必须指向 hive 协调仓**（不是 hiveteam 仓） |
| `DASHBOARD_API_PORT` | `--port` | `8099` | 容器内监听端口（Caddy 上游同名） |
| `DASHBOARD_API_HOST` | `--host` | `127.0.0.1` | 容器里要 `0.0.0.0` |
| `DASHBOARD_CACHE_FILE` | `--cache-file` | `$TMPDIR/hive-dashboard-summary.json` | 冷启动秒回的关键 |
| `DASHBOARD_FIRST_WAIT` | `--first-wait` | `5` | 冷启动最多等几秒 |
| `DASHBOARD_PYTHON` | `--python` | 当前解释器 | 跑 `hive.py` 的解释器 |

> ⚠️ T-0675 的 `compose.dashboard.yml` 现在把仓库根挂到 `/hive` 并设 `HIVE_DIR=/hive`，
> 而 `/hive` 是 **hiveteam** 仓，里面没有 `hive.py`。上线时必须改成协调仓挂载点，例如
> `HIVE_DIR=/hive-coord`，并把协调仓（含 `.git`）以可读方式挂进去；否则 `/api/summary`
> 会一直 503 `warming` 且 `detail` 明确写"找不到 hive.py"。这条留给 T-0677 联调时对齐。

---

## 7. 已知限制

- **取数慢（Windows 555 卡 ~57s）**：看板只能靠缓存兜住；Linux 上 `hive status`
  更快（无 Windows 进程开销），但同样按缓存设计。
- **容器内需要协调仓可读**：`hive.py` 要读 `.git` 与 `cards/status/claims/res` 引用；
  只读挂载可行（默认关了 autosync，不再写协调仓），但必须能读到 `.git`。
- **events 是"反推"的**：只覆盖卡面时间戳能表达的四类迁移，不追求与 Buzz 审计镜像逐条一致
  （逐条真相仍在 D13 审计频道）。
- **无鉴权、无写接口**：公开看板定位，P4（T-0679）再做分级访问。
- **落盘缓存只有摘要**：`/api/card/<tid>` 在纯缓存态返回 `detail_truncated: true`。
