# OPC-Agent 协作总览（T-0911 ~ T-0915）

> 一页话：**AI 没有独立法律人格——权限可以下放，责任不能下放。** OPC 把权限交给 agent 之后，核心不是「让 agent 更自由地协作」，而是**让权限、责任、分润三者始终对齐**；最终签字负责的仍然是人。这套四件套把「平时按可逆性分级放行、对外动作单人钥确认、资金/承诺双人钥签字、跨 OPC 全程签名留痕、外部派单先人批、分润带证据调权」落成可离线复验的代码与门禁。

## 四件套索引

按使用顺序：**权限分层刹车 → 签名协作频道 → 只读起步 → 分润角色绑定**。

| 顺序 | 卡号 | 文档 | 模块 / 契约 | 一句话 |
| --- | --- | --- | --- | --- |
| 1 | T-0911 | [docs/权限分层刹车.md](权限分层刹车.md) | `governance/permissions.py`、`contracts/permissions.schema.json` | 操作按 L1/L2/L3 分级：L1 自动放行、L2 单人钥、L3 双人钥；未知一律 L3 拒 |
| 2 | T-0912 | [docs/跨OPC签名协作.md](跨OPC签名协作.md) | `comms/collab.py`、`contracts/collab-event.schema.json` | 跨 OPC 派发/交付/变更全程签名成链，不在签名频道里的不算数 |
| 3 | T-0914 | [docs/只读协作起步.md](只读协作起步.md) | `comms/onboarding.py`、`contracts/onboarding.schema.json` | 只读模式下外部派单先进人工队列，人钥批准后才派给 Worker |
| 4 | T-0913 | [docs/分润角色绑定.md](分润角色绑定.md) | `governance/splits.py`、`contracts/split-plan.schema.json` | 角色—agent—OPC—比例四元组，分配总额精确，调权带证据且旧版不变 |

端到端串联脚本：`scripts/opc_collab_demo.py`；回归：`tests/test_opc_collab_e2e.py`。

## 单页流程

1. **权限分层刹车（T-0911）**：agent 的日常动作先过 `permissions.decide`——`workspace.write` 属 L1 直接放行；`deliverable.send` 属 L2，没有审批拒绝、有 1 个人钥审批才通过；`split.trigger` 属 L3，1 签拒绝、两位不同人钥双签才通过。
2. **签名协作频道（T-0912）**：A 的获客 agent 签名 `dispatch` → B 的交付 agent 签名 `delivery`（必须带 `artifact_digest`）→ A 发起 `change_request` → 只能由对方 B 发 `change_accept`；`CollabLedger` 验链、`audit_events` 可复验，缺 `dispatch` 的交付或自确认一律不通过。
3. **只读协作起步（T-0914）**：B 的 `ReadOnlyGateway` 以 `read_only` 模式接收 A 的 `delegate`，先进 `pending_human`，无人批不能 `dispatch_to_worker`；B 的人钥 `approve_intake` 后才允许派给 Worker 且只派一次；只读方向可用 `export_output` 回传单向结果。
4. **分润角色绑定（T-0913）**：按 20/55/15/10 建立 acquisition / delivery / review / reserve 四角色计划（绑定 agent 与 OPC），用 Hamilton 最大余数法试算分配、总额与基数精确相等；带理由与证据把 delivery 调到 60%、review 调到 10% 生成 v2，v1 计划保持原样；`split.trigger` 再走 L3 双签门禁，只判定不执行资金。

## 最简操作清单

1. 先把 L3 操作（`quote.submit` / `order.confirm` / `scope.change` / `payment.trigger` / `split.trigger` / `contract.sign`）列为「需人工双签」，未登记操作按 L3 拒绝。
2. 约定跨 OPC 只认签名频道记录：派发、交付（带 `artifact_digest`）、变更请求与对方确认都要进 `CollabLedger`，没有记录的不算数。
3. 用只读模式 + 人工中转跑通第一个小任务：外部 `delegate` 先进人工队列，人钥批准后只派一次，结果单向回传。
4. 按「角色—agent—OPC—比例」签分润计划（默认 20/55/15/10），先校验与试算总额，不执行真实转账。
5. 有签名记录后再调角色权重：带理由与证据生成新版本，旧版计划保持不变，触发时再过 L3 双签门禁。

```sh
# 1) 四件套 + 端到端回归（离线、临时钥，期望全绿）
python -m pytest -q tests/test_opc_collab_e2e.py tests/test_permissions.py \
  tests/test_collab_channel.py tests/test_splits.py tests/test_readonly_onboarding.py

# 2) 一条命令跑完整演示：机器可读摘要（exit 0；任一步失败 exit 1；模块缺失/不一致 exit 2）
python scripts/opc_collab_demo.py --json

# 3) 人读步骤表（同样流程，适合演示时直接看）
python scripts/opc_collab_demo.py
```

`--json` 摘要固定为：`{ok, steps:[{name, ok, detail}], ledger:{thread, complete, event_ids}, split:{base_amount_minor, lines, version}, gates:{l1, l2, l3_one, l3_two}}`，不包含任何私钥。

## 边界声明

- **权限可以下放，责任不能下放**：AI 没有独立法律人格；签字与审批必须由人钥完成，`human_pubkeys` 之外（包括 agent 钥）不能充当审批人，也不把「审批人」放宽成任意签名者。
- **不碰真实资金**：分润模块只产出计划、分配试算与 `split.trigger` 门禁判定，不执行真实付款、分账或转账，不引入链上结算或真实资金托管，不连接支付系统。
- **不接 relay、不输出密钥**：演示与测试全部离线，只用 `keys.generate_secret()` 运行时临时钥；私钥不写入配置、日志、命令行参数或演示输出。
- **fail-closed**：未登记或配置非法的操作按 L3 处理并拒绝；只读模式下未获人批不派给 Worker；同一人重复签名只算 1 个有效审批。
- **不改既有治理行为**：不改 `governance/policy.py` 的 `OPS/DEFAULT_OPS`，不改 `governance/gate.py`、`governance/receipt.py` 的既有行为；不碰 `comms/`、`bridge/`、`web/` 既有模块（四件套新增文件除外）。
- **留痕可复验**：跨 OPC 交付/变更以签名链为准，分润调权必须有理由、证据引用并保留历史版本，旧版计划不可被原地修改。