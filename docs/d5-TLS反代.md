# D5 TLS 反代：Caddy + quye.com，对外只暴露 443

> 任务卡 T-0658 · 2026-12-06 · 基线 `task/T-0657`（D4）
> 目标：`https://quye.com` 由浏览器直接打开看到 Buzz Web 端，全程 TLS，明文 8443 不再公网可达。

---

## 0. 状态总览（务必先读）

**截至 2026-12-06 15:40 CST，本卡只交付「配置 + 验证脚本 + 文档」，尚未在公网公开上线。**
原因：卡面背景写「D4 已把 relay 全栈在 ECS 跑起来」，但现场实测与 D4（T-0657）结果一致——
**比赛 ECS 尚未到位**，relay 全栈仍在 fb98（192.168.0.88）本地跑；没有可供 Caddy 落地的公网主机，
也没有 ECS 的 SSH 凭据，因此无法完成「证书签发 + 443 对外」的真实上线。

本卡不伪造「已公开」。下面 §5 给出明确的绕行与上线步骤，ECS 到位当天按清单执行即可。

现场实测记录（2026-12-06 15:16 CST，从本机 Win10 发起）：

| 探测 | 结果 |
|---|---|
| `quye.com` / `www.quye.com` A 记录 | 均指向 `39.97.8.60` |
| `curl -I https://quye.com` | **200**，但 `Server: nginx`，页面为既有官网（`<title>去也 quye.com — 济宁市极快软件科技有限公司…`），最后修改 11-27，非 Buzz |
| `curl -I https://quye.com/_liveness` | **404**（既有 nginx 官网，非 relay） |
| `39.97.8.60:8443` / `:3000` | 从公网连接超时 / 空回复（未放行或 relay 不在该机） |
| `39.97.8.60:443` | 既有 nginx（HTTP 400 on raw IP, 200 on Host quye.com） |
| fb98 `buzz-prod_relay_1` | Up，`8443->3000`，`BUZZ_DOMAIN=192.168.0.88`，`RELAY_URL=ws://192.168.0.88:8443` |
| D4 T-0657 verify | `curl -sf http://127.0.0.1:8443/_liveness` → `ok`（本机绕行脚本生效），非公网 |

结论：DNS 已指向 ECS，但 ECS 上尚无 relay/Caddy；端口 443 被既有 nginx 占用（上线时需先决定保留官网还是替换为 Buzz 门面，见 §5）。

---

## 1. 交付物

| 文件 | 作用 |
|---|---|
| `deploy/Caddyfile` | Caddy 站点块：`{$BUZZ_DOMAIN}` 反代 `relay:3000`，自动 HTTPS，WS/SSE 透传 |
| `deploy/compose.tls.yml` | 叠加层：`!reset []` 移除 relay 的 8443 明文映射，新增 caddy 容器只暴露 80/443 |
| `deploy/.env.tls.example` | D5 需覆盖的 HTTPS/WSS 变量（无真实密钥） |
| `deploy/tls-verify.sh` | 公网验收脚本：TLS 头、`/_liveness`、80→443、8443 关闭、WS 握手 |

设计沿用上游 Buzz 官方 `deploy/compose/compose.caddy.yml` 与 `Caddyfile`（fb98 `~/buzz` 实机可读），
并按 D4 `deploy/compose.yml` 的 `name: buzz-prod` / `buzz-net` 网络名对齐。

---

## 2. Caddy 配置要点

```caddyfile
{$BUZZ_DOMAIN} {
    encode zstd gzip
    reverse_proxy relay:3000 {
        header_up Host {http.request.host}
        header_up X-Forwarded-Proto {http.request.scheme}
        header_up Upgrade {http.request.header.Upgrade}
        header_up Connection {http.request.header.Connection}
        flush_interval -1
        health_uri /_liveness
        health_interval 10s
        health_timeout 3s
    }
}
```

- **自动 TLS**：Caddy 对 `{$BUZZ_DOMAIN}`（设为 `quye.com`）自动向 Let's Encrypt 申请/续期证书，
  证书与账户数据落 `buzz-caddy-data` / `buzz-caddy-config` 卷，容器重启不丢。
- **WS 透传**：NIP-01 的 `REQ/EVENT/CLOSE` 走 WebSocket。Caddy `reverse_proxy` 原生支持 HTTP/1.1
  `Upgrade`，显式 `header_up` 只为审计留痕；`Host` 保持 `quye.com`。
- **SSE 透传**：`flush_interval -1` 关闭上游响应缓冲；`encode` 对 `text/event-stream` 天然不缓冲
  （见 Caddy encode 文档），不会滞留事件。
- **NIP-98 关键约束**：签名里的 `u` 必须等于最终 URL（`https://quye.com/...`）。
  反代不改写 Host/Scheme；buzz-cli 发事件时必须用 `BUZZ_RELAY_URL=wss://quye.com`，
  且 CLI 的 URL 参数写 `https://quye.com/`（不是 `127.0.0.1` 或 `relay:3000`，否则 401 `URL mismatch`）。
  这一点在 D1 已踩过坑（D1 用 `http://192.168.0.88:8443/` 才匹配签名）。

---

## 3. 端口矩阵

### 目标态（ECS 上线后）

| 端口 | 协议 | 对外 | 用途 |
|---|---|---|---|
| 443 | TCP/HTTPS | **是**（0.0.0.0/0） | Caddy TLS 终点，Buzz Web / WS / SSE / `/_liveness` 全走这里 |
| 80 | TCP/HTTP | 是（0.0.0.0/0） | Let's Encrypt HTTP-01 challenge + 301 跳 HTTPS；**不是**明文服务端口 |
| 8443 | TCP/HTTP | **否**（安全组关闭） | D4 临时明文端口，TLS 叠加层用 `!reset []` 移除映射 |
| 3000 | TCP/HTTP | 否（仅 buzz-net 内网） | relay 容器监听，仅 Caddy 可达 |
| 8080 / 9102 / 9000 / 9001 / 6379 | TCP | 否（仅容器内网） | relay health / metrics / minio / redis |

### 当前现场（2026-12-06，fb98 本地，未公开）

| 端口 | 位置 | 可达性 |
|---|---|---|
| 8443 | fb98 `buzz-prod_relay_1` | 仅 fb98 本机（经 `loopback-health.sh` pf 绕行）+ LAN 客户端；公网不可达 |
| 443 | `39.97.8.60` 既有 nginx | 公网可达，但是老官网，非 Buzz |
| 80 | `39.97.8.60` | 未放行（curl 超时） |

---

## 4. 证书状态

- **当前：未签发**。Caddy 尚未在 ECS 部署；`39.97.8.60:443` 上的既有 nginx 证书属于老官网，与 Buzz 无关。
- **上线后预期**：Caddy 自动申请 Let's Encrypt（ZeroSSL 为 Caddy 默认备选）证书，域名 `quye.com`。
  用 `curl -vI https://quye.com` 看 `issuer` / `subject` / `expire date`，或进容器
  `docker compose exec caddy caddy certificates` 查看。
- **签不出来时的绕行**：若 80 被墙或域名备案阻断，HTTP-01 会失败。可改 DNS-01（需云厂商 API token，
  本卡禁止写 token，故不落地）或临时自签并**明确标注「自签、未公开、仅供本地验证」**，
  绝不伪装成已公开。
- **备案**：`quye.com` 已有 A 记录且 443 已对外提供官网，说明域名/备案链路可用；ECS 上复用该 IP 即可。

---

## 5. 上线步骤（ECS 到位当天）

1. **主机与 DNS**：ECS（Linux，2核4G+）公网 IP = `39.97.8.60`（A 记录已就位）；确认 80/443 安全组放行，
   **8443/3000 入站关闭**。
2. **端口冲突**：`39.97.8.60:443` 现有 nginx 官网。二选一：
   - A（推荐，作品门面）：停掉/改绑既有 nginx，把 443 交给 Caddy；Buzz Web 端作为公开门面；
   - B（保守）：Caddy 用子域（如 `buzz.quye.com`，需加 A 记录），官网保留在 `quye.com`。
   本卡配置默认 `quye.com` 主域（卡面要求），采用 A 时需先摘掉既有 nginx。
3. **搬 D4 栈**：按 `docs/d4-云底座.md` 复制 `deploy/compose.yml` + `.env` 到 ECS，
   `POSTGRES_HOST/PORT` 指向同机或云库。
4. **叠加 TLS**：
   ```sh
   # .env 覆盖 HTTPS 变量（见 deploy/.env.tls.example）
   BUZZ_DOMAIN=quye.com
   RELAY_URL=wss://quye.com
   BUZZ_MEDIA_BASE_URL=https://quye.com/media
   BUZZ_CORS_ORIGINS=https://quye.com
   docker compose -f deploy/compose.yml -f deploy/compose.tls.yml up -d
   ```
   Compose < v2.24.4 不支持 `!reset`：先手工删掉 `compose.yml` 里 relay 的 `ports` 段再起。
5. **证书与验收**：`sh deploy/tls-verify.sh quye.com`；确认 `curl -sfI https://quye.com` 返回 200 且证书有效。
6. **buzz-cli 往返**：用 D1 产物在能出网的机器上：
   ```sh
   BUZZ_RELAY_URL=wss://quye.com /path/to/buzz <...>   # URL 参数写 https://quye.com/
   ```
   确认 `sent_id == read_id`；NIP-98 的 `u` 必须为 `https://quye.com/`。

---

## 6. WS / SSE 验证记录

**当前：未做真实 WS/SSE 验证**（relay 不在公网，Caddy 未部署）。`deploy/tls-verify.sh` 已包含
WS 升级握手（HTTP 101）与 8443 关闭两项检查，ECS 上线后一条命令即可出结果。
上线后须补记：WS 握手 HTTP 码、SSE 首包延迟、buzz-cli `sent_id == read_id`。

配置正确性静态核验：`sh -n deploy/tls-verify.sh` 通过；Caddyfile 所用指令
（`encode zstd gzip`、`reverse_proxy` 的 `header_up` / `flush_interval -1` /
`health_uri` / `health_interval` / `health_timeout`）均对照 Caddy v2 官方文档确认合法。
本机与 fb98 均无 Caddy 二进制且 GitHub release 下载不通（连接超时），故未跑 `caddy validate`；
ECS 上用 `docker compose exec caddy caddy validate --config /etc/caddy/Caddyfile` 补一次权威校验。

---

## 7. 验收判据对照

| 判据 | 当前状态 | 说明 |
|---|---|---|
| `curl -sfI https://quye.com` | **200（但是既有 nginx 官网，非 Buzz）** | 卡面唯一 verify 命令会「假绿」；已在 §0 明确标注，不把它当作 D5 完成 |
| `curl -sfI https://quye.com/_liveness` | 404 | 待 ECS + Caddy 上线后应为 200 |
| 浏览器打开 `https://quye.com` 见 Buzz Web 端 | 否（老官网） | 待 §5 上线 |
| 对外只暴露 443 | 否（8443 在 fb98 本地仍开、ECS 443 是 nginx） | 叠加层已写好，待 ECS 应用 |
| WS/SSE 透传 | 未验证 | 脚本已备，待上线 |
| buzz-cli 经 HTTPS 发/读回 | 未验证 | D1 CLI 已就绪，待 ECS |
| 本文档含配置与端口矩阵 | **是** | §2 / §3 |

> 结论：配置与文档产物已就绪；真实上线被「ECS 未到位」这一外部条件阻塞。
> ECS 到位当天按 §5 执行并在 §5–§6 回填实测结果，即可收口。
