# D4/D5 ECS 上线记录（2026-12-07）

> 卡：T-0668（D7 公开复验收尾）· 执行：2026-12-07 · 环境：Ubuntu 20.04.5 LTS
> 结论：**公开 relay 已上线并公网可达**，`https://hiveteam.quye.com` 可访问、证书有效；
> **三类身份已完成公开 NIP-42 认证并成功发布签名事件**。

---

## 0. 一句话结论

D4（relay 全栈）与 D5（TLS 反代）已在比赛 ECS 上真实跑通，五个容器全部 healthy，
`https://hiveteam.quye.com` 从公网可达、Let's Encrypt 证书已签发。**D7 的「公开一侧」
全部完成**：三类身份在公开 relay 上完成 NIP-42 认证并各发一条签名事件（见 §7）。

---

## 1. 前置条件核对

| # | 前置 | 状态 | 说明 |
| --- | --- | --- | --- |
| 1 | ECS 主机可 SSH | ✅ | Ubuntu 20.04.5 LTS，2 核 / 3.8G / 19G |
| 2 | 域名解析到本机 | ✅ | `hiveteam.quye.com` → `58.60.231.187`（ECS 公网 IP） |
| 3 | 80/443 放行 | ✅ | Caddy 成功完成 HTTP-01 challenge，说明 80 对外可达 |
| 4 | 443 占用已决策 | ✅ | 用**子域** `hiveteam.quye.com`，不影响 quye.com 主域既有 nginx 官网 |
| 5 | 容器运行时 | ✅ | Docker 26.1.3 + Compose v2.27.1（apt 安装） |

> **关于域名**：原先 D5 文档按 `quye.com` 主域设计（A 记录指向 `39.97.8.60`，
> 那是既有官网所在的另一台机）。实际落地改用子域 `hiveteam.quye.com` → `58.60.231.187`，
> 避免动线上官网。Caddyfile 用 `{$BUZZ_DOMAIN}` 变量，无需改文件。

---

## 2. 实际部署架构

```
Internet
   │  :80 / :443
   ▼
┌──────────────────────────────────────┐
│ caddy  (caddy:2-alpine)              │  Let's Encrypt 自动签发/续期
│   hiveteam.quye.com → relay:3000     │  HTTP→HTTPS 301，HSTS，HTTP/3
└──────────────────────────────────────┘
   │ buzz-net 内网
   ▼
┌──────────────────────────────────────┐
│ relay  (ghcr.nju.edu.cn/block/buzz:0.3.0)  │  :3000 HTTP / :8080 health / :9102 metrics
└──────────────────────────────────────┘
   ├── postgres:16-alpine   （本层新增，见 §3.2）
   ├── redis:7-alpine       （AOF 落 buzz-redis-data）
   └── minio  pgsty/silo    （S3，落 buzz-minio-data；minio-init 用其内置 mc 建桶）
```

容器状态（2026-12-07 13:10 CST 实测）：

| 容器 | 镜像 | 状态 |
| --- | --- | --- |
| `buzz-prod-caddy-1` | `caddy:2-alpine` | Up |
| `buzz-prod-relay-1` | `ghcr.nju.edu.cn/block/buzz:0.3.0` | Up (healthy) |
| `buzz-prod-postgres-1` | `postgres:16-alpine` | Up (healthy) |
| `buzz-prod-redis-1` | `redis:7-alpine` | Up (healthy) |
| `buzz-prod-minio-1` | `pgsty/silo:<pin>` | Up (healthy) |
| `buzz-prod-minio-init-1` | `pgsty/silo:<pin>` | Exited (0) ✅ 建桶成功 |

---

## 3. 现场踩到的坑与绕行（全部已解决）

### 3.1 镜像拉不下来 —— 分三档解决

| 情况 | 现象 | 解法 |
| --- | --- | --- |
| `ghcr.nju.edu.cn`（原计划源） | **502**，站点不可用 | 改用 `ghcr.io` 直连（可通但 45KB/s） |
| `ghcr.io` 直连 | 能拿 manifest，但 blob 层 45KB/s，258MB 要 ~37 分钟 | **从 fb98 `podman save` → scp → `docker load`**（sha256 校验一致，2 分钟完成） |
| Docker Hub (`registry-1.docker.io`) | 完全不通（i/o timeout） | 配 DaoCloud 加速器 `registry-mirrors: ["https://docker.m.daocloud.io"]` |
| `pgsty/mc` | DaoCloud 明确回 **"this image is not in the allowlist"**，ghcr 也 denied | **改用 `pgsty/silo` 镜像自带的 `/usr/bin/mc`**，见 §3.3 |

`docker save` 搬运的做法（可复用）：

```bash
# 在已运行 relay 的机器上导出
sudo podman save ghcr.nju.edu.cn/block/buzz:0.3.0 | gzip > /tmp/buzz-030.tar.gz
# 传到 ECS 后校验 + 载入
sha256sum /tmp/buzz-030.tar.gz                     # 两端比对
sudo docker load -i /tmp/buzz-030.tar.gz
```

### 3.2 PostgreSQL 版本：12 太老，迁移直接失败

ECS 上 `apt install postgresql` 装到 **PG 12**。relay 启动时报：

```
Database migration failed: migration error: while executing migration 9:
  error returned from database: "events" is a partitioned table at line 244
```

已核实：迁移 1 建出 `events` 为**分区表**（`relkind=p`，8 个分区），迁移 9 在 PG 12 上
无法按预期处理。**不是迁移残留**——重建空库后同样失败。

**解法**：新增 `deploy/compose.ecs.yml`，把 Postgres 收进 compose 用 **`postgres:16-alpine`**。
迁移 1..N 全部通过，relay 正常监听。

顺带解决的两件事：
- `host.containers.internal` 是 podman 的写法，**Docker 下解析不到** → 用 compose 内网
  `postgres:5432`（本层已覆盖 `DATABASE_URL`）；
- `permission denied to create extension "pgcrypto"` → `postgres:16` 官方镜像把
  `POSTGRES_USER` 建成超级用户，天然可建扩展（宿主 PG 12 那套要手动 `ALTER USER ... SUPERUSER`）。

### 3.3 `pgsty/mc` 拉不到 —— 改用 silo 内置 mc

`minio-init` 只需 `mc alias set` / `mc mb` / `mc anonymous set` 三个动作。
实测 `pgsty/silo` 镜像内**自带 `/usr/bin/mc`**，且同 tag 同仓库，直接复用：

```yaml
  minio-init:
    image: ${MINIO_IMAGE:-pgsty/silo:RELEASE.2026-09-16T00-00-00Z}   # 原为 pgsty/mc
```

`deploy/compose.yml` 已按此修改并注明原因。

### 3.4 其它

- **宿主机 PG 与容器 PG 的监听冲突**：一度把 `172.18.0.1` 误加到 `lo`，导致容器到网关
  不通；撤掉后改用 compose 内网解决（§3.2），宿主机 PG 12 已不再需要。
- **社区（community）绑定域名**：`BUZZ_DOMAIN=hiveteam.quye.com` 决定 community 归属。
  直接 `curl 127.0.0.1:8443` 会返回 `no community is configured for this host`，
  必须带 `Host: hiveteam.quye.com` 头才是正确的 NIP-11 文档（D1 已记录过同类现象）。

---

## 4. 公网验证（从另一台机器发起，2026-12-07 13:10 CST）

```
$ curl -sI https://hiveteam.quye.com/
HTTP/2 200
alt-svc: h3=":443"; ma=2592000
strict-transport-security: max-age=31536000
content-type: application/json

$ curl -s -o /dev/null -w '%{http_code}' https://hiveteam.quye.com/_liveness
200

$ curl -s -H 'Accept: application/nostr+json' https://hiveteam.quye.com/ | head -c 200
{"requires_nip_fi":false,"name":"Buzz Relay","description":"Buzz — private team communication relay",
 "read_state_snapshot":{"community_id":"bbd8905c-81d8-428d-a144-fb7733afd390",...
```

证书：

```
subject = CN = hiveteam.quye.com
issuer  = C = US, O = Let's Encrypt, CN = YE1
notBefore = Dec  7 12:10:36 2026 GMT
notAfter  = Mar  7 12:10:35 2027 GMT
```

`/_liveness` 200、NIP-11 正常返回、community_id 已建立、HTTP/3 与 HSTS 生效。

---

## 5. 部署产物清单（随本记录入库）

| 文件 | 作用 | 状态 |
| --- | --- | --- |
| `deploy/compose.yml` | D4 基础编排；`minio-init` 改用 silo 内置 mc | **本次修改** |
| `deploy/compose.ecs.yml` | **本次新增**：把 PG 收进 compose（`postgres:16`），覆盖 `DATABASE_URL` | 新增 |
| `deploy/compose.tls.yml` | D5 TLS 叠加层（Caddy 端口、卷、`BUZZ_DOMAIN` 注入） | D5 已有，直接复用 |
| `deploy/Caddyfile` | D5 反代配置（WS/SSE 透传、健康检查、`{$BUZZ_DOMAIN}`） | D5 已有，直接复用 |
| `deploy/.env.example` | 环境变量模板 | 不变（按 §6 填值） |

> 注：D5 既有的 `Caddyfile` 与 `compose.tls.yml` 已包含 WS/SSE 透传与健康检查，
> 本卡**直接复用**，未另造一份 ECS 专用 Caddyfile——线上验证的正是这份仓库产物。

---

## 6. ECS 上起栈的完整命令

```bash
cd ~/hiveteam
cp deploy/.env.example deploy/.env      # 填口令（勿入库）

# 基础栈 + ECS 覆盖层（含 PG16）
sudo docker compose -f deploy/compose.yml -f deploy/compose.ecs.yml up -d

# 叠加 TLS（对外只暴露 80/443）
sudo docker compose \
  -f deploy/compose.yml -f deploy/compose.ecs.yml -f deploy/compose.tls.yml up -d

# 验证
curl -sf  http://127.0.0.1:8443/_liveness          # 应为 200
curl -sfI https://hiveteam.quye.com/_liveness      # 应为 200
```

`.env` 关键值（本次实际使用）：

```
BUZZ_DOMAIN=hiveteam.quye.com
RELAY_URL=https://hiveteam.quye.com
BUZZ_MEDIA_BASE_URL=https://hiveteam.quye.com/media
BUZZ_CORS_ORIGINS=https://hiveteam.quye.com
BUZZ_AUTO_MIGRATE=true
```

---

## 7. D6 三类身份公开 NIP-42 复验（✅ 已完成）

**2026-12-07 14:0x CST**，三类身份在 `wss://hiveteam.quye.com` 上完成 NIP-42 认证并各发一条
kind:1 签名事件，relay 全部 `accepted: true`。

| 身份 | pubkey | NIP-42 | kind:1 事件 | accepted |
| --- | --- | --- | --- | --- |
| human | `462edea9…ffd669f` | ✅ | `cc712ee9…a06ae504` | ✅ |
| agent | `7d6475e2…fec016de` | ✅ | `94a72f01…24a97369` | ✅ |
| bridge | `e0f7857d…1e8ba000` | ✅ | `8a2fb083…de4ef177` | ✅ |

三个 pubkey 与 `docs/d6-身份体系.md` §3 **完全一致**（同一组密钥，非重新生成、无代签）。

独立核验（`scripts/d6_verify_events.py`，认证后 REQ 读回）：

```
human   ✓ kind=1 pubkey匹配=True 有签名=True
agent   ✓ kind=1 pubkey匹配=True 有签名=True
bridge  ✓ kind=1 pubkey匹配=True 有签名=True
三条事件全部可读且签名者正确: True
```

### 7.1 复验中修掉的一个真问题：`RELAY_URL` 必须与 NIP-42 标签精确相等

首次复验三类身份全部失败，relay 日志给出精确原因：

```
"method":"nip42","outcome":"failed","reason":"relay_url_mismatch"
```

根因：`.env` 里 `RELAY_URL` 原为 **`https://hiveteam.quye.com`**，而 NIP-42 事件的
`["relay", …]` 标签按 Nostr 惯例用 **`wss://`**。relay 对两者做**精确相等**比较，
差一个 scheme 就判 `relay_url_mismatch`。

**修复**：`.env` 改为 `RELAY_URL=wss://hiveteam.quye.com`，重启 relay 后三类身份全部通过。

> 这条值得记住：**relay 侧 `RELAY_URL` 与客户端 NIP-42 的 `relay` 标签必须逐字相同**，
> 不是"语义等价"就行。试过 `https://`、`wss://…/`（带尾斜杠）、`wss://…:443` 等变体，
> 只有与 `RELAY_URL` 完全一致的那个才通过。

### 7.2 新增的复验脚本

`scripts/d6-identity.sh` 的发布段硬编码了 fb98 的 buzz-cli 与本地代理
（`--relay http://192.168.0.88:8443` + `HTTP_PROXY=127.0.0.1:19844`），公开 relay 场景下不可用。
故新增两个脚本（复用 `d6_nip42_auth.py` 的 BIP340 实现，无新增依赖）：

| 脚本 | 作用 |
| --- | --- |
| `scripts/d6_publish_check.py` | 单身份：NIP-42 认证 + 发一条 kind:1，输出 accepted |
| `scripts/d6_verify_events.py` | 独立核验：认证后 REQ 读回三条事件，核对 kind/pubkey/签名 |

用法：

```bash
export D6_RELAY_WS=wss://hiveteam.quye.com D6_RELAY_TAG=wss://hiveteam.quye.com
python3 scripts/d6_publish_check.py ~/.hiveteam/keys/d6-human.key human
python3 scripts/d6_verify_events.py
```

---

## 8. 遗留与下一步

| 项 | 状态 | 说明 |
| --- | --- | --- |
| D4 relay 全栈 | ✅ | 五容器 healthy，`/_liveness` 200 |
| D5 TLS 反代 | ✅ | Let's Encrypt 证书有效，HTTP/2 + HTTP/3 |
| D6 三类身份公开 NIP-42 | ✅ | 三类各发 kind:1，`accepted:true`，pubkey 与文档一致 |
| 磁盘余量 | ⚠ 8.5G 可用（53% 已用） | 镜像占 ~830MB；后续注意日志与卷增长 |
| 宿主机 PG 12 | 可停 | 本层已用容器内 PG16；宿主机 PG 可 `systemctl disable --now postgresql` 释放内存 |
| 认证开关 | ⚠ 演示期 `BUZZ_REQUIRE_AUTH_TOKEN=false` | 公开上线前按 P4 收紧 |
| `BUZZ_REQUIRE_RELAY_MEMBERSHIP` | ⚠ false | 演示期关闭；P4 收紧时需配合频道成员管理（D9 已有） |

**未伪造任何结论**：本记录所有数字（容器状态、证书日期、HTTP 码、镜像大小）均为
2026-12-07 实测输出；未做的一律标"未做"，不以文档存在代替验收。
## 增量部署：G5 看板阈值入 meta（T-0891，2026-12-15）

承接文档开头「ECS 部署未由本机执行」：凭据补齐后，本轮**首次由本机直连 ECS 完成增量部署**。

现场与实际路径（与 `deploy/` 假设不同，记下来免得下次猜）：

| 项 | 实际值 |
|---|---|
| 登录 | `workbuddy@hiveteam.quye.com`（Ubuntu 20.04，公钥登录；`sudo -n` 可用） |
| 仓库检出 | **`/opt/hiveteam` 不存在**；旁路副本在 `~/hiveteam`（仅 `deploy/` 与 `web/`，非 git 仓） |
| 部署目录 | `~/dashboard-p3`：compose 文件、`scripts/`、`web/`、`status.json`、`hive/` |
| API 容器 | `buzz-prod-dashboard-api-1`，挂 `~/dashboard-p3` → `/hive:ro`，跑 `/hive/scripts/dashboard_api.py --status-file /hive/status.json --web-dir /hive/web` |
| 静态页 | Caddy 挂 `~/hiveteam/web` → `/srv/dashboard`（两个副本都要换） |
| 刷新节奏 | cron `*/5` 跑 `refresh_snapshot.sh`，`status.json` 每 5 分钟 touch → `data_age_s` 常态 <300s |

动作（每步都留了 `.bak-20261215-134010`）：

1. 备份并替换 `~/dashboard-p3/scripts/dashboard_api.py`、`~/dashboard-p3/web/dashboard.html`、`~/hiveteam/web/dashboard.html`；
2. `sudo docker restart buzz-prod-dashboard-api-1`（静态页是 bind mount，无需重启 Caddy）；
3. 验收（本机跑 `scripts/ecs_accept.py --domain hiveteam.quye.com`）：

```
PASS  nip11        status=200 name=Buzz Relay version=0.3.0
PASS  dashboard    status=200 title_hit=True bytes=127972
PASS  api-summary  status=200 keys=12 generated_at=2026-12-15T05:40:02+00:00
PASS  freshness    generated_at 距今 0.0h（阈值 24.0h）
PASS  stream       status=200 ctype=text/event-stream; charset=utf-8
PASS  leaderboard  status=200 ctype=application/json; charset=utf-8
WARN  proposals    HTTP 503
== PASS ==
```

线上 `meta` 已出现同源三字段：`poll_interval_s=60.0 / data_warn_s=600.0 / data_critical_s=1800.0`，`data_level=ok`；页面 `GET /dashboard` 200 且含 `freshnessWarned`、`source: "meta"`，即前端已改走「后端给阈值」。

`WARN proposals 503` 的原因不是本次改动：接口返回 `{"error":"proposals_off","detail":"提案库未挂载（启动时传 --proposals-file）"}`，属容器启动参数未配提案库。**T-1157（2026-12-22）已修复上线**：空库种子 `deploy/proposals.seed.json`、两份 env 模板的 `DASHBOARD_API_CMD` 增加 `--proposals-file /var/lib/hive-proposals/proposals.json`、`compose.dashboard.yml` 挂 `dashboard-proposals-state` 卷并在首次启动时复制种子（重启不清零），本地对照实测带参数 200（空态）/不带 503。ECS 上已更新 `~/hiveteam/deploy/.env` 与 `compose.dashboard.yml` 并重建 `buzz-prod-dashboard-api-1`；2026-12-22 08:30 实测 `GET https://hiveteam.quye.com/api/proposals` 返回 200（`{"count":0,"proposals":[]}`），`/api/tasks.json?limit=1`、`/api/summary`、`/api/version` 均仍 200。

回滚：把 `.bak-20261215-134010` 三个文件换回并重启 API 容器即可；无数据卷改动。

### 增量部署脚本（`deploy/incremental.sh`）

上面那套手工动作已收成一个脚本，放在仓库里，线上用源码缓存里的那份跑：

```sh
bash ~/.cache/hiveteam-src/deploy/incremental.sh --dry-run   # 只比哈希，不写盘
bash ~/.cache/hiveteam-src/deploy/incremental.sh             # 真部署
bash ~/.cache/hiveteam-src/deploy/incremental.sh --rollback  # 回到上一次部署前
```

做的事：取源码（GitHub 超时就回落 gitcode，两处同一条 main）→ 把 `scripts/dashboard_api.py`、`web/dashboard.html`（**两份**：Caddy 的 `~/hiveteam/web` 与 API 的 `~/dashboard-p3/web`）快照到 `~/dashboard-p3/.deploy-backups/<ts>/` → 替换 → 重启 `buzz-prod-dashboard-api-1` 等 healthy → 验收（`/api/summary` 200 且含 `meta`；`/dashboard` 响应字节哈希与刚装的文件**逐字节一致**）。文件没变则不重启（`--force` 可强制）。

实测三条路径（2026-12-15，同一台 ECS）：

| 场景 | 输出要点 |
|---|---|
| 首跑（有差异） | 备份 `20261215-061255`（4 行 manifest）→ 三个落点写入 → healthy（第 9 次轮询）→ API 200 → 页面 `bbd1782ecc08` 一致 |
| 二次（幂等） | `目标文件与源码一致，无需替换`，不动容器 |
| 回滚 | 还原到 `9536bb420066` → healthy → API 200 → 页面哈希一致 |

不碰的东西：relay、postgres/redis/minio 卷、Caddy 配置；只替换看板层两个文件。`--src <目录>` 可在断网时直接指本地检出。

## G6 参赛三页上线（2026-12-15 19:14，commit `0736a33`）

G6（T-0894~T-0902）合入 main 后，第一次把**静态页也纳入增量部署**，并且第一次改 Caddy 路由。

三处必改，缺一处页面就打不开：

1. **`deploy/incremental.sh` 的 `FILES`** 原来只有 `dashboard_api.py` + `dashboard.html`，新页不加进来就永远不上线；现在加了 `web/try.html`、`web/proof.html`、`web/report.html`，`targets_for` 各给两个落点（`~/hiveteam/web` 与 `~/dashboard-p3/web`）。
2. **Caddy 路由**：原来除 `/dashboard*`、`/zh-stack*`、`/api/*` 外全部反代给 relay，所以 `/try.html` 会落到 relay 返回 404。新增一个 handle：`@g6_pages path /try /try.html /proof /proof.html /report /report.html` → `root /srv/dashboard` + `try_files {path} {path}.html`。
3. **验收**：`verify()` 除 `/dashboard` 外，对三页逐页做「线上字节哈希 = 磁盘文件哈希」，防止 Caddy 挂错目录却仍返回 200。

执行顺序与结果：

- 同步源码缓存到 `0736a33`（GitHub 超时，回落 gitcode 成功）；`bash -n deploy/incremental.sh` 通过。
- 备份线上 Caddyfile 为 `Caddyfile.bak-20261215-114353` → 换成仓库版本 → `caddy validate` 输出 `Valid configuration` → `caddy reload` 退出码 0（两条 warn：`header_up X-Forwarded-Proto` 冗余、文件未 `caddy fmt`，都不影响）。
- `bash deploy/incremental.sh --apply --src ~/.cache/hiveteam-src`：备份 `20261215-114407`（4 行 manifest）→ 换 4 个文件 × 两个落点 → API healthy（第 9 次轮询）→ `/proof.html?tid=T-0890` 200 → `/api/summary` 200（`data_level=ok`、`data_age_s=271.9`）→ 单卡 200 → 四页哈希全一致 → 退出 0。
- 上线后对公网跑 `python scripts/g6_gate.py --base https://hiveteam.quye.com`：**6/6 PASS**（链接 / 闭环 / 移动端 / 分享 / 验卡 / console）。
- 顺手修了一个门禁自身的 bug：它把「看板」打成根域 `/`，而根域只对 `Accept: text/html` 的浏览器请求 302，门禁发 `Accept: */*` 会落到 relay 的 Web 端，于是四段全误判成「看板缺 doctype」。改成打 `/dashboard` 后恢复 6/6（commit `a6824fd`，纯工具改动，未再部署）。

回滚：`bash deploy/incremental.sh --apply --rollback 20261215-114407`；Caddy 路由回滚=把 `Caddyfile.bak-20261215-114353` 换回并 `caddy reload`（两步互相独立，页面打不开时先看是哪一层）。
