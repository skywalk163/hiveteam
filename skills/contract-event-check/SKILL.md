# contract-event-check

**能力**：`contract` —— 回放一份卡片↔签名事件的契约样例，回答「这条事件还合契约吗」。

## 什么时候用它

- 改过 `contracts/events.schema.json`、`contracts/debate.schema.json` 或 `contracts/fixtures/*.json` 之后；
- 别的技能/服务说要「发一条事件」，先拿这关验一遍，省得发出去再回滚；
- 怀疑某次契约漂移（字段改名、kind 增删、verify 规则变化）导致线上投影出错。

## 它做什么

1. 用 `contracts/events.schema.json` 校验事件外壳与 `content` 分型；
2. 按 NIP-01 重算事件 id、独立验签；
3. 查标签语义（`h` / `e` / `t` / `p` 与签名者一致）；
4. 查幂等（同一 `idem` 必须是同一个 id）；
5. 查文档锚点：每个 kind 能指到 ARCHITECTURE / NOSTR 的具体章节；
6. 校验 debate v0（45003 分型、轮次不跳、claim 引用、judge 必须是人）。

## 怎么跑

```
python3 scripts/validate_contract.py
```

退出码 0 = 全过；非 0 = 有检查失败，逐条打印。**只读**：不写文件、不联网、不发事件。

## 输入 / 输出

- 输入：目标任务 id（可选，用于把报告归到某张卡）。
- 输出：`{ok, checks[], failed[]}` —— 每条检查的名字、结论、失败原因。

## 安全

无网络、不改仓、不执行仓外代码；失败只报告，不自动改契约文件。契约变更要走人审。

## 证据

- 校验口径：`docs/p4-技能注册表.md`
- 契约文档：`docs/事件映射契约.md`
- 自测：`tests/test_skills_manifest.py`（哈希与字段）、`scripts/validate_contract.py` 自身的 31 项检查
