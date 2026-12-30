# 外网 Agent 接入 hiveteam 网关 v0.1

> 面向：OpenI（国产计算卡 + opencode/推理环境）等**外网** Agent 与负责接入的内部管理员。
> 适用版本：FDE v0.7（外网 Agent 网关、`/api/agent/*`、`scripts/agent_demo_client.py`、`hive external trial`）。
> 核心边界：**外网 Agent 不直连 hive，也不直连内网 gitea**；只通过 hiveteam 网关的受限令牌拉任务、预约、提交补丁/制品指针，再由内部审核与隔离试跑决定是否合入。

---

## 1. 架构图

```text
┌──────────────────────── 外网环境（OpenI / opencode 等） ────────────────────────┐
│  外网 Agent（示例客户端 scripts/agent_demo_client.py）                           │
│    │  HTTPS + Authorization: Bearer <个人令牌>                                  │
│    │  只访问 HIVE_AGENT_URL（hiveteam 网关），不访问 hive / 内网 gitea           │
└────┼────────────────────────────────────────────────────────────────────────────┘
     ▼
┌──────────────────────── hiveteam 网关（dashboard_api.py） ─────────────────────┐
│  /api/agent/tasks            任务发现（只读外部安全字段）                         │
│  /api/agent/tasks/<id>/reserve   TTL 预约账本（防止多人抢同一张卡）               │
│  /api/agent/submissions      zip（git bundle / unified patch）提交与查询/取消    │
│  /api/agent/artifacts        大文件/数据集/模型指针登记（只收元数据，不收二进制）  │
│  鉴权：tokens 文件只存 sha256(token) 哈希；scope 校验；每分钟配额限流；审计脱敏    │
└────┬───────────────────────────────────────────────────────────────────────────┘
     │ 内部 admin（admin scope，token 不下发给外网）
     ▼
┌──────────────────────── 内部审核与试跑（管理员/内部 CI） ───────────────────────┐
│  GET  /api/agent/admin/submissions            待审提交列表（业务视图只读展示）    │
│  POST /api/agent/admin/submissions/<id>/accept|reject   审核留痕                 │
│  GET  /api/agent/admin/submissions/<id>/download         下载 zip 到内部         │
│  hive external pull / list / show             导入到 hive inbox/external          │
│  hive external trial <id> [--card T-xxxx] [--keep] [--json]                      │
│      临时 clone 到声明 base → 应用 bundle/patch → 跑卡面 verify                   │
│      不改主仓 main、不自动 land；verify 通过后才由人工决定是否合入                 │
└────────────────────────────────────────────────────────────────────────────────┘
```

关键点：

- 外网只需要能访问 **hiveteam 网关一个地址**（`HIVE_AGENT_URL`）。
- 外网令牌只具备 `agent` 侧受限 scope，**没有** `admin` scope，也没有任何 `main` 写权限。
- 所有外部提交初始状态都是 `pending_review`，只进入待审核队列；合入由内部管理员完成。
- 部署闭包：`scripts/agent_gateway.py`（网关核心）、`scripts/agent_gateway_cli.py`（内部运维/审核 CLI）、`scripts/agent_demo_client.py`（外网示例客户端）随看板一起发布到 `$API_DIR/scripts/`。

---

## 2. 令牌申请与哈希配置

### 2.1 令牌格式

管理员生成随机明文令牌（仅通过安全渠道交给对应 Agent，**不入 git、不写日志、不贴聊天**），tokens 文件每行一条：

```text
agent_id:sha256(token):scope:quota_per_min[:expires_at]
```

- `agent_id`：`[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`，同一 Agent 固定一个身份；
- `sha256(token)`：64 位小写十六进制摘要（可带 `sha256:` 前缀），**绝不保存明文**；
- `scope`：`agent`（全部普通能力）、`admin`（管理审核能力）或逗号分隔细粒度 scope：
  - `tasks:read`
  - `reservations:read` / `reservations:write`
  - `submissions:read` / `submissions:write`
  - `artifacts:read` / `artifacts:write`
- `quota_per_min`：每分钟请求配额（正整数，`0` 表示不限流）；
- `expires_at`：可选，unix 秒或 ISO8601；过期后返回 401 `token_expired`。

示例（占位符，不是真实令牌）：

```text
demo-agent:<64位sha256十六进制>:agent:60
reviewer-1:<64位sha256十六进制>:admin:120:2027-01-31T00:00:00+08:00
```

### 2.2 生成与配置

在 hiveteam 仓库/部署目录内用运维 CLI 从 stdin 计算摘要行（不回显明文）：

```bash
printf '%s' '<明文令牌>' | python3 scripts/agent_gateway_cli.py token-hash \
  --agent demo-agent --scope agent --quota 60
# 把输出行追加到 $HIVE_AGENT_TOKENS_FILE（权限建议 0600），明文令牌交给使用者后销毁本地副本
python3 scripts/agent_gateway_cli.py tokens list   # 只显示 agent/摘要前缀/scope/配额/过期
```

服务端环境变量：

| 环境变量 | 作用 |
| --- | --- |
| `HIVE_AGENT_TOKENS_FILE` | tokens 哈希文件路径；缺失或不可读时 fail-closed（全部拒绝） |
| `HIVE_AGENT_RUNTIME_DIR` | 预约/提交/制品/收件箱运行目录（需服务用户可写） |
| `HIVE_AGENT_RESERVE_TTL` | 默认预约 TTL 秒数（默认 600，服务端上限 86400） |
| `HIVE_AGENT_MAX_SUBMIT_BYTES` | 提交 zip 大小上限（默认 5MB） |
| `HIVE_AGENT_MAX_ZIP_ENTRIES` | zip 条目数上限（默认 1000） |
| `HIVE_AGENT_MAX_ZIP_UNCOMPRESSED_BYTES` | zip 解压总大小上限（默认 50MB） |
| `HIVE_BUSINESS_SHARE_AUDIT` | 审计 JSONL（哈希链 + 敏感字段脱敏） |

外网客户端只需两个环境变量（建议再加 `HIVE_AGENT_ID` 与令牌绑定身份一致）：

```bash
export HIVE_AGENT_URL="https://<hiveteam 网关地址>"
export HIVE_AGENT_TOKEN="<管理员下发的个人令牌>"
export HIVE_AGENT_ID="demo-agent"
```

> 令牌只保存在环境变量/密钥管理中；不要写进脚本、仓库、提交包或日志。

---

## 3. 接口清单

所有接口返回 JSON；鉴权头为 `Authorization: Bearer <token>`。错误响应统一 schema：

```json
{"schema": "hiveteam.agent.error/v1", "code": 401, "error": "missing_token", "detail": "..."}
```

### 3.1 任务发现（`tasks:read`）

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/agent/tasks?state=ready&series=&limit=20&offset=0` | 列出外部安全投影字段的任务（默认只返回 `ready`，`limit` 1..100） |
| `GET /api/agent/tasks/<id>` | 单卡详情（非 ready/不存在统一 404） |

外部安全字段仅包含：`id / title / series / business_outcome / paths / verify / needs / complexity / state_label / allowed_to_submit`。
**不暴露** `owner / agent / lease / 内部路径 / 内部审计信息`。

### 3.2 预约（`reservations:write` / `reservations:read`）

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/agent/tasks/<id>/reserve` | body `{}` 或 `{"ttl_seconds": 300}`；成功 201，同卡已有有效预约返回 409 `already_reserved` |
| `POST /api/agent/tasks/<id>/reserve/cancel` | 取消自己的预约（可带 `reservation_id`） |
| `GET /api/agent/reservations` | 只列本 token 对应 Agent 的有效预约 |

### 3.3 提交（`submissions:write` / `submissions:read`）

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/agent/submissions` | 上传 zip 提交包；成功 201，幂等重放 200 且带 `Idempotent-Replayed: true` |
| `GET /api/agent/submissions?card=&status=&limit=50` | 只列本 Agent 的提交 |
| `GET /api/agent/submissions/<id>` | 本 Agent 的提交详情（跨 Agent 统一 404） |
| `POST /api/agent/submissions/<id>/cancel` | 取消尚在 `pending_review` 的提交 |

提交必填请求头（缺一 400 `missing_header`）：

| 请求头 | 说明 |
| --- | --- |
| `Content-Type` | 推荐 `application/zip`（也支持 `application/json` 内 `content_base64`，体积会放大） |
| `X-Hive-Card` | 任务卡号，如 `T-1234` |
| `X-Hive-Agent` | 必须等于令牌绑定的 `agent_id`，否则 403 `agent_mismatch` |
| `X-Hive-Base` | 声明基线，如 `main`（需为合法 ref 名，不含 `..`） |
| `X-Hive-Sha256` | **整个 zip 字节**的 sha256（64 位小写十六进制）；不一致 400 `sha_mismatch` |
| `X-Hive-Message` | 提交说明，1..1000 字符（客户端按 UTF-8 字节放入头） |

状态枚举：`pending_review`（待审核）、`accepted`（已接受）、`rejected`（已拒绝）、`cancelled`（已取消）。

### 3.4 大文件/制品指针（`artifacts:write` / `artifacts:read`）

大文件、数据集、模型**不写入 git，也不塞进提交包**；只登记元数据指针：

| 方法与路径 | 说明 |
| --- | --- |
| `POST /api/agent/artifacts` | 登记 `card_id / kind(dataset\|model) / backend(openi) / name / remote_ref / sha256 / size / note` |
| `GET /api/agent/artifacts?card=` | 只列本 Agent 的制品指针 |

规则：`size` 为 1 字节..50GiB 的整数；`remote_ref` 必须是 OpenI 侧标识/链接，拒绝本地绝对路径与 `..`；只收元数据，出现 base64/二进制字段、敏感字段（token/secret/key/password 等）或未知字段一律 400 拒绝。

### 3.5 状态查询

推荐使用客户端 `status` 子命令（内部调用 `GET /api/agent/reservations` 与 `GET /api/agent/submissions`）；指定 `submission_id` 时调用 `GET /api/agent/submissions/<id>`。

### 3.6 内部 admin 接口（仅内部，`admin` scope）

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/agent/admin/submissions?status=` | 全部待审/历史提交；业务视图只读展示同一接口 |
| `POST /api/agent/admin/submissions/<id>/accept` / `reject` | 审核，body 可带 `note`，审计留痕 |
| `GET /api/agent/admin/submissions/<id>/download` | 下载提交 zip 到内部 `hive external pull` |

> admin 令牌**绝不下发给外网**；无令牌访问 admin 接口返回 401（或权限不足 403）。

### 3.7 错误码、限流与大小限制

| HTTP | error 示例 | 含义与处理 |
| --- | --- | --- |
| 400 | `bad_json` / `missing_header` / `bad_archive` / `sha_mismatch` / `path_traversal` / `symlink_not_allowed` / `zip_bomb` / `bad_kind` / `forbidden_field` | 请求/提交包/指针不合法，修正后再试 |
| 401 | `missing_token` / `invalid_token` / `token_expired` | 检查 `HIVE_AGENT_TOKEN` 是否缺失、错误或过期 |
| 403 | `insufficient_scope` / `agent_mismatch` | 令牌 scope 不足或 `X-Hive-Agent` 与身份不一致 |
| 404 | `not_found` | 卡/提交/接口不存在（跨 Agent 提交统一 404） |
| 409 | `already_reserved` / `not_pending` | 预约或状态冲突，先查状态 |
| 413 | `body_too_large` | 超过提交大小上限；减小补丁或改用 artifact 指针 |
| 429 | `rate_limited` | 超过每分钟配额，按 `Retry-After` 退避 |
| 503 | `warming` 等 | 服务暂不可用，稍后重试 |

限流：按 `agent_id` 每 60 秒窗口计数，超限返回 429 + `Retry-After`；提交 zip 上限默认 5MB、条目数 1000、解压总大小 50MB（可用环境变量调整，服务端优先）。

---

## 4. git bundle / unified patch 提交规范

### 4.1 提交包结构

`POST /api/agent/submissions` 的 body 是一个 zip，内含以下之一：

- **git bundle**：文件名以 `.bundle` 结尾（推荐 `submission.bundle`），由 `git bundle create` 生成，需包含声明 `base` 到目标提交的完整对象；
- **unified patch**：文件名以 `.patch` / `.diff` 结尾（推荐 `change.patch`），标准 `git diff` 文本格式，可含多个文件改动。

禁止：符号链接条目、加密 zip、绝对路径/`..` 路径穿越、空 zip、超过条目数/解压大小上限、二进制补丁（`GIT binary patch`）。

### 4.2 生成与提交步骤

```bash
# 1) 在任务卡允许的 paths 范围内改动，本地自测
# 2) 生成 patch 或 bundle（二选一）
git diff main...HEAD > change.patch
# 或：git bundle create submission.bundle main..HEAD
# 3) 用示例客户端打包并上传（自动计算 sha256、生成必需请求头）
python3 scripts/agent_demo_client.py submit \
  --card T-1234 --patch change.patch --message "修复 xxx" --base main
```

客户端会：

1. 把 patch/bundle 打成 zip（若传入文件本身已是 zip 则原样透传）；
2. 计算整个 zip 的 sha256，设置 `X-Hive-Sha256`；
3. 带上 `Authorization: Bearer ...` 与 `X-Hive-Card/Agent/Base/Message` 头；
4. 输出 `submission_id`、状态 `pending_review`；同 Agent+卡+sha256+base 重复上传幂等返回旧提交（`replayed=true`）。

### 4.3 内部试跑与合入

内部管理员在 hiveteam 下载/导入后（`hive external pull`），用 `hive external trial <submission_id> [--card T-xxxx] [--keep] [--json]` 在**临时目录** clone 到声明 base 并应用 bundle/patch、执行卡面 verify：
- 校验 base 存在且与卡面一致、bundle 以 base 为祖先、patch 无冲突且所有改动在卡面 `paths` 内；
- 输出 `external.trial/v1`（`ok/submission_id/card/base/changed_files/verify/worktree`）；
- 不改主仓 `main`、不自动 land；无论成败清理临时目录（`--keep` 保留排查）。

---

## 5. 示例客户端用法

`scripts/agent_demo_client.py` 仅依赖 Python 标准库，不依赖 hive/gitea：

```bash
export HIVE_AGENT_URL="https://<hiveteam 网关地址>"
export HIVE_AGENT_TOKEN="<个人令牌>"
export HIVE_AGENT_ID="demo-agent"   # 需与令牌绑定的 agent_id 一致

# 1) 拉任务
python3 scripts/agent_demo_client.py tasks --state ready --limit 10
# 2) 预约（--cancel 可取消）
python3 scripts/agent_demo_client.py reserve T-1234 --ttl 600
# 3) 提交（--bundle 或 --patch 二选一）
python3 scripts/agent_demo_client.py submit --card T-1234 \
  --patch change.patch --message "修复 xxx" --base main
# 4) 查询状态
python3 scripts/agent_demo_client.py status
python3 scripts/agent_demo_client.py status sub_xxxxxxxx
```

通用选项：`--url` 覆盖 `HIVE_AGENT_URL`、`--timeout` 设置 HTTP 超时、`--agent` 覆盖 `HIVE_AGENT_ID`、`--json` 输出机器可读 JSON（位置可在子命令前或后）。脚本不保存任何密钥，打印与报错自动对 token/Bearer 脱敏；断网、401/403/409/413/429 均给出清晰错误码与处理提示。

---

## 6. 安全与合规

- **不直连内网**：外网 Agent 只访问 `HIVE_AGENT_URL`（hiveteam 网关），不访问 hive 仓库、不访问内网 gitea，不尝试拉取内部配置/凭据。
- **最小权限**：按任务发放 `agent` 令牌，只授予所需 scope；`admin` 令牌仅内部保留，绝不进入外网环境。
- **只读任务字段**：网关只投影外部安全字段（不含 owner/agent/lease/内部路径），避免泄露内部协作信息。
- **不外传密钥**：令牌、私钥、webhook、客户敏感数据不得写入 git、提交包、artifact 元数据或日志；tokens 文件只存 sha256 摘要，错误响应和审计记录做脱敏。
- **大文件走指针**：数据集/模型等大文件通过 artifact 元数据 + OpenI 链接/远程标识登记，不把二进制/base64 塞进 git 或提交 zip；`remote_ref` 拒绝本地路径与路径穿越。
- **提交待审**：外部提交永不直接合入 `main`；必须经内部 admin 审核、`hive external trial` 隔离试跑验证后由人工决定合入。
- **限流与审计**：每 Agent 每分钟配额限流；访问、提交、审核全部写哈希链审计（敏感字段脱敏），便于追责。
- **合规提醒**：不要在公开仓库/Issue/聊天中回显个人令牌；怀疑泄露立即通知管理员吊销对应 tokens 行并轮换令牌。
