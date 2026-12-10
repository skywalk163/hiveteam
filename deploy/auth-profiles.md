# 认证档位：演示档（demo） / 收紧档（hardened）

> 任务：T-0722（P4 安全打磨第一条判据「收紧认证后演示仍正常」）
> 关联：D6 三类身份（`docs/d6-身份体系.md`）、D8 双密钥分签（`docs/d8-双密钥分签方案.md`）、
> D9 频道生命周期（`docs/d9-频道生命周期.md`）、D7 上线记录（`docs/d7-ecs-上线记录.md` §8）
> 检查脚本：`scripts/p4_auth_check.sh` ｜ 人工验证清单：`docs/p4-认证档位.md`

---

## 0. 为什么是「档位」而不是「一个开关」

线上栈现在**为演示放开**：`BUZZ_REQUIRE_AUTH_TOKEN=false` + `BUZZ_REQUIRE_RELAY_MEMBERSHIP=false`，
任何人知道 relay 地址就能连上来订阅频道、读事件。评审看一眼 `.env` 就会问三件事——
**谁能发、谁能读、怎么吊销**。这三件事不是一个布尔值能答的，靠手工改 `.env` 试错也不可复现。

所以把认证相关键收成**两个互斥的档位**，一个档位标记 `BUZZ_AUTH_PROFILE` 说清"现在哪一档"，
一组取值跟着整体切换。档位混用（比如只翻了 `BUZZ_REQUIRE_AUTH_TOKEN` 却忘了成员制）
会被 `scripts/p4_auth_check.sh` 判 FAIL，而不是留一个"看起来收紧了"的假象。

---

## 1. 档位总表（一眼看清）

| 键 | demo（宽松演示档） | hardened（收紧档） | relay 是否读它 |
| --- | --- | --- | --- |
| `BUZZ_AUTH_PROFILE` | `demo` | `hardened` | **不读**（本仓库的档位标记，给人 + 检查脚本看） |
| `BUZZ_REQUIRE_AUTH_TOKEN` | `false` | `true` | 读：连接/读取是否强制 NIP-42 认证 |
| `BUZZ_REQUIRE_RELAY_MEMBERSHIP` | `false` | `true` | 读：非成员是否被挡在 relay 外 |
| `BUZZ_ALLOW_NIP_OA_AUTH` | `true` | `false` | 读：是否接受 NIP-OA owner 代签 |

三个开关在 `.env.example` 里**同属「认证档位」一组**。`deploy/compose.yml` 的
`relay.environment` **刻意不重复这四个键**，让 `env_file: .env` 成为唯一来源 ——
原因见 §6（这是个真实的坑，写兜底值会把收紧档静默覆盖回宽松档）。

---

## 2. 逐开关影响面（谁能连 / 谁能发 / 谁能读）

### 2.1 `BUZZ_REQUIRE_AUTH_TOKEN`

| | demo = `false` | hardened = `true` |
| --- | --- | --- |
| **谁能连** | 任何能到 relay 地址的客户端，匿名 WebSocket 也连得上 | 任何客户端都要先完成 **NIP-42**（`kind:22242` 挑战应答），没认证的连接读不到内容 |
| **谁能发** | 写入本来就要 **NIP-98** 签名（HTTP 路径）或已签名事件（WS），匿名**发不了**；差别在读侧 | 只有认证过的身份能发，且事件作者必须等于认证身份 |
| **谁能读** | **匿名可读**——这正是评审会质疑的点 | 只有认证身份可读；非成员读不到任何频道 |
| **看板 / SSE** | 不受影响（`/api/*` 走 `dashboard-api:8099`，是独立只读服务，不经过 relay 认证） | 不受影响（同上） |
| **演示闭环** | 正常 | 见 `docs/p4-认证档位.md` §3：`buzz-cli` 必须带 `BUZZ_PRIVATE_KEY` 且 `RELAY_URL` 与 relay 的 `relay` tag 逐字相同 |

**回滚**：改回 `false` → `docker compose up -d`（restart relay）→ 约 10s 生效。
回滚不丢数据（开关只影响访问控制，不动事件表）。

### 2.2 `BUZZ_REQUIRE_RELAY_MEMBERSHIP`

| | demo = `false` | hardened = `true` |
| --- | --- | --- |
| **谁能连** | 任何认证/匿名连接都放行（不查 relay 成员表） | 只有 **relay 成员**能连；非成员连接被拒（NIP-43 成员制） |
| **谁能发** | 非成员也能发（只要签名有效） | 只有成员能发 |
| **谁能读** | 非成员也能读 | 只有成员能读 |
| **前置条件** | 无 | **必须先做成员登记**（人 / agent / bridge 三把 pubkey 都要进成员表，见 §4.2），否则收紧瞬间自己也被挡在外面 |
| **频道级权限** | 与 `private` 频道成员表**叠加**：private 频道本来就只有成员能读（D9 已落地） | 同上，relay 成员 ∧ 频道成员，两道都过 |

**回滚**：改回 `false` → restart relay。**注意**：回滚只放开 relay 成员检查，
private 频道的成员表仍在，匿名读者依旧读不到 private 频道内容（这是 D9 的既有行为，不是本档位引入的）。

### 2.3 `BUZZ_ALLOW_NIP_OA_AUTH`

| | demo = `true` | hardened = `false` |
| --- | --- | --- |
| **谁能连** | 带 NIP-OA（owner 授权 agent）tag 的身份也能认证 | 只认**主体自己的 nsec**；代签 tag 不再被接受 |
| **谁能发** | owner 可以授权 agent 代签（agent 用 owner 的授权链发事件） | 谁发事件就必须是谁的密钥签名，代签一律拒绝 |
| **谁能读** | 同左（认证通过即可读） | 同左 |
| **吊销语义** | ⚠ **弱点**：代签链上吊销 agent 的钥不彻底，旧授权在有效期内仍可用 | 吊销 = 从频道/relay 移除该 pubkey，立即失效（D6 §4 的预案成立） |
| **影响面** | 演示期图省事（一把钥跑通三类身份） | 收紧后 **agent / bridge 必须各自持独立 nsec**（D6 已备好三把） |

**回滚**：改回 `true` → restart relay。回滚**不需要**动密钥；但既然收紧档已经跑过
独立密钥（D6/D8 的三把钥），回滚只是"允许代签"，不会破坏已有的独立签名。

> **为什么收紧档必须关 NIP-OA**：这一档的目的就是"吊销可追溯"。代签链让
> "谁签的" 和 "谁授权的" 分离，吊销一侧不彻底 —— 与 `docs/d6-身份体系.md` §4
> 的轮换预案冲突。演示档开着是为了少配两把钥，是**已知取舍**，不是遗漏。

---

## 3. 收紧后各子系统是否仍可用（结论先行）

| 子系统 | 收紧后 | 依据 / 说明 |
| --- | --- | --- |
| **看板（`/dashboard` 静态页）** | ✅ 仍可用 | Caddy 直接发静态文件，不经 relay 认证 |
| **看板 API（`/api/summary`、`/api/card/*`）** | ✅ 仍可用 | `dashboard-api:8099` 是独立只读聚合服务，读的是 `hive status` 快照，不连 relay |
| **看板 SSE（`/api/stream`）** | ✅ 仍可用 | 同上；Caddy `flush_interval -1` 保证不缓冲（D5/D3 已验） |
| **relay Web 端（`/`、`/assets/*`）** | ✅ 页面能打开 | 静态资源不鉴权；**登录/发消息**需要 NIP-42（收紧后必须带钥） |
| **演示闭环（派单 → 接单 → land 留痕）** | ⚠ 需按 §4 备好身份 | 三个主体各自持钥 + 进成员表；`RELAY_URL` 与 relay 的 `relay` tag 逐字一致 |
| **匿名读者订阅频道** | ❌ 按设计不再可用 | 这正是收紧的目的 |
| **频道读权限** | ✅ 维持 D9 语义 | private 频道仍按频道成员表；收紧档在其上再加一层 relay 成员制 |

**没有任何一项"因为收紧而坏掉"需要靠放宽开关来救**。唯一会断的是匿名访问——那是预期结果。

---

## 4. 切到收紧档的操作步骤（可回滚）

### 4.1 前置检查（不满足就别切）

```sh
# 1) 三把独立密钥就位（D6 纪律：700 目录 / 600 文件 / 绝不入库）
ls -l "$HOME/.hiveteam/keys/d6-human.key" \
      "$HOME/.hiveteam/keys/d6-agent.key" \
      "$HOME/.hiveteam/keys/d6-bridge.key"

# 2) 三把密钥都能在同一 relay 上完成 NIP-42（D6 §3 的方法）
D6_RELAY_WS=wss://<你的域名> D6_RELAY_TAG=wss://<你的域名> \
  sh scripts/d6-identity.sh --no-publish

# 3) 三把 pubkey 都已是 relay 成员（成员制前置，缺一个就会把自己挡在外面）
```

### 4.2 备份 + 切档

```sh
# 0) 备份（回滚用；备份文件权限收紧，不入库）
cp deploy/.env deploy/.env.bak-$(date +%Y%m%d-%H%M%S)
chmod 600 deploy/.env.bak-*

# 1) 只改「认证档位」这一组，四行一起换（别只改一行）
#    BUZZ_AUTH_PROFILE=demo             -> hardened
#    BUZZ_REQUIRE_AUTH_TOKEN=false      -> true
#    BUZZ_REQUIRE_RELAY_MEMBERSHIP=false-> true
#    BUZZ_ALLOW_NIP_OA_AUTH=true        -> false
$EDITOR deploy/.env

# 2) 切档后先跑静态一致性检查（本地，不碰线上）
bash scripts/p4_auth_check.sh          # 期望 rc=0，逐项 PASS

# 3) 重建 relay 让新环境变量生效
docker compose -f deploy/compose.yml -f deploy/compose.ecs.yml \
               -f deploy/compose.tls.yml up -d relay

# 4) 按 docs/p4-认证档位.md §3 的人工清单逐条验证
```

### 4.3 回滚（一条命令级）

```sh
cp deploy/.env.bak-<时间戳> deploy/.env
bash scripts/p4_auth_check.sh          # 确认回到 demo 档且自洽
docker compose -f deploy/compose.yml -f deploy/compose.ecs.yml \
               -f deploy/compose.tls.yml up -d relay
```

回滚**不需要**动密钥、不需要清数据卷、不需要重建频道。开关只改访问控制。

---

## 5. 判定「现在到底在哪一档」

`BUZZ_AUTH_PROFILE` 是本仓库的标记，**relay 不读它** —— 所以不能只看这一行就下结论。
三处证据要一起看：

```sh
# ① 档位标记与开关取值是否自洽（本仓库口径）
bash scripts/p4_auth_check.sh

# ② relay 实际生效的值（不看 .env，看容器里真加载的）
docker compose -f deploy/compose.yml exec relay sh -c \
  'printf "%s\n" "$BUZZ_REQUIRE_AUTH_TOKEN" "$BUZZ_REQUIRE_RELAY_MEMBERSHIP" "$BUZZ_ALLOW_NIP_OA_AUTH"'

# ③ relay 自己怎么宣告（NIP-11 是权威）
curl -s -H 'Accept: application/nostr+json' https://<你的域名> | grep -E 'auth_required|restricted_writes'
```

②③ 与 ① 不一致时，**以 ②③ 为准**：说明 `.env` 改了但容器没重建，
或者 compose 覆盖层把值又改回去了（`compose.ecs.yml` / `compose.tls.yml` 都会覆盖 `relay.environment`）。

---

## 6. 为什么 compose 里**不**写这四个键（踩过的坑）

第一版实现写的是兜底形态：

```yaml
# ❌ 错的（本卡第一版就是这行）
BUZZ_REQUIRE_AUTH_TOKEN: ${BUZZ_REQUIRE_AUTH_TOKEN:-false}
```

看着像"漏配时保命"，实际是**把收紧档静默改回宽松档**。两条 compose 语义叠在一起造成的：

1. `environment:` 的优先级**高于** `env_file:` —— 同名键以 `environment:` 为准；
2. `${VAR:-默认}` 的插值取自 **project 目录的 `.env`**（或 `--env-file` 指定的文件），
   **不是** `deploy/.env`。

于是 `docker compose -f deploy/compose.yml up -d`（没带 `--env-file`）会：
把 `deploy/.env` 里整组切到 `hardened` 的值 **全部丢弃**，插值成兜底值 `false` 塞进容器。
容器里仍是 `BUZZ_REQUIRE_AUTH_TOKEN=false`，而 `deploy/.env` 明明白白写着 `true` ——
**这就是最坏的结果：「以为收紧了、其实还是匿名可读」。**

正确做法：**四个键一个字都不写进 `relay.environment`**，让 `env_file: .env` 成为唯一来源。
起栈必须带 `--env-file`（`deploy/golive.sh` 自带；手写时 `docker compose --env-file deploy/.env -f … up -d`）。

`scripts/p4_auth_check.sh` 会反向检查这一点：这四个键出现在 `relay.environment` 里即 FAIL。

> 顺带说明"为什么不能靠兜底值表达档位"：兜底值只能在**键缺失**时生效，
> 而这里的问题是键**存在但被覆盖**。要防这个只能靠"不写"，不能靠"写对兜底值"。

---

## 7. 检查脚本做了什么 / 不做什么

`scripts/p4_auth_check.sh` 是**纯静态**检查，跑在本地，**不连线上 relay**：

**做**（逐项 PASS/FAIL，任一 FAIL → rc=1）：

1. 三个认证键在 `deploy/.env.example` 里都在，且各有取值；
2. `BUZZ_AUTH_PROFILE` 的取值是 `demo` / `hardened` 之一；
3. `.env.example` 的开关取值与它声明的档位**自洽**（demo 档 = 三个宽松值，hardened 档 = 三个收紧值）；
4. `deploy/compose.yml` 的 `relay.environment` 里**没有**这四个键（`environment:` 会覆盖
   `env_file:`，写了就等于给收紧档埋了个静默回退，见 §6）；
5. `deploy/auth-profiles.md` 的档位表里出现的每个认证键，都在 `.env.example` 里存在
   （防"文档写了、模板没有"）；反之模板里的认证键也要在文档里有解释；
6. `docs/p4-认证档位.md` 存在，且包含人工验证清单标记。

**不做**（必须人做，脚本不假装能替）：

- 不改线上 `.env`、不重启容器、不连 relay；
- 不验证"收紧后演示是否仍正常"——那需要真实 relay + 三把真钥，见 `docs/p4-认证档位.md` §3；
- 不校验密钥内容（只校验键名与取值口径，永不读密钥值）。

**负向自检**（证明它不是恒绿）：故意从 `.env.example` 删掉 `BUZZ_REQUIRE_RELAY_MEMBERSHIP`
再跑，脚本必须 FAIL 并指出缺哪个键；恢复后重新 PASS。这一步写进了 `docs/p4-认证档位.md` §4。

---

## 8. 已知取舍与遗留

1. **`BUZZ_AUTH_PROFILE` 是本地约定，不是 relay 的协议字段**。relay 不读它，
   所以它只解决"人和脚本怎么达成一致"，解决不了"线上到底生效了没有"——
   后者只能靠 §5 的 ②③ 两处证据。这是有意为之：不发明 relay 不认识的配置项去糊弄自己。
2. **演示档开着 NIP-OA 是已知弱点**，不是遗漏。收紧档必须关（§2.3）。
3. **成员制（`BUZZ_REQUIRE_RELAY_MEMBERSHIP`）没有自动成员登记**：三把 pubkey 要人工进成员表。
   漏一个的表现是"那个身份突然 401/连接被拒"，排查入口见 `docs/p4-认证档位.md` §5。
4. **本文不声称线上已收紧**：截至本卡提交，线上仍是 demo 档（与 `docs/d7-ecs-上线记录.md` §8
   的 ⚠ 记录一致）。真正切档是人工动作，做完要在 `docs/p4-认证档位.md` §6 回填实测结果。
5. **`compose.ecs.yml` / `compose.tls.yml` 都可能覆盖 `relay.environment`**：改档后若 §5 的 ②③
   对不上，先看这两层有没有把值改回去（本卡不动这两层）。另外**起栈必须带 `--env-file`**，
   否则 `deploy/.env` 根本不参与插值（§6）。

---

## 9. 收紧档上线模板与 M0 门禁（T-0748）

- `deploy/.env.hardened.example` 是本档位的**唯一模板**，与 `deploy/.env.example` 只差 §1 的四行；
  从它生成 `deploy/.env` 可以证明“只切档、没夹带别的改动”。
- 校验命令：
  `P4_ENV_FILE=deploy/.env.hardened.example bash scripts/p4_auth_check.sh`。
- 分步上线手册、每步回滚动作与“【人执行】”边界见 `docs/m0-收紧档上线手册.md`；
  吊销演练脚本 `scripts/p4_revoke_drill.sh` 与实测记录 `docs/m0-吊销演练记录.md` 配套。
- CI 常驻门禁 `.github/workflows/m0-governance.yml` 会在 push / PR 上跑 demo 基线、
  hardened 模板、演示静态约定、吊销演练与 P5 核对。
