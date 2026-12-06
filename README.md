# 蜂巢小队 · hiveteam

> 一人公司，一队工蜂。
> One person, one hive.

蜂巢小队是**一人公司（OPC）的 Agent 协作工作台**：

- **Buzz** 提供身份与审计现场：人和 agent 同频道，每条派单、认领、审批、合入都是签名事件；
- **hive** 提供调度内核：卡片事实账、派单/接单、合入、多机异构 worker；
- **quye.com** 提供公开门面：观众打开网页就能看到任务流转与交付证据。

## 状态

D1–D3（本地预验，不等比赛云环境）：

- [x] Web 客户端构建通过（T-0648，`docs/d1-证据.md`）
- [x] `buzz-cli` 编译通过，能发签名事件并读回（T-0648，往返 `sent_id == read_id`）
- [x] hive 卡片 → Buzz 事件映射契约定稿（T-0649 v0，`docs/事件映射契约.md`）
- [x] bridge 只读投影最小骨架（T-0650，`docs/d3-只读投影.md`）
- [x] D1–D3 系列验收（T-0651，`docs/d1d3-验收.md`）

## 目录

```
docs/        项目计划、可行性验证记录、D1–D3 证据与验收
contracts/   事件映射契约 v0：schema + 真实签名 fixture
bridge/      hive ↔ Buzz 事件桥（D2 起）
dashboard/   quye.com 公开驾驶舱（D4 起）
scripts/     D1 构建与验证脚本 + D1–D3 验收入口
```

已知偏差与环境事实（非阻塞，见 `docs/d1d3-验收.md` §4）：fb98 自访问 relay 走本地正向代理；上游 `86511a9` 在 FreeBSD 缺 `keyring`，CLI 经 shadow 副本编译；bridge 暂用单一服务密钥签名，待 D8 分签。

## 关键事实

- 基线：FreeBSD 15.1，Buzz relay `ghcr.nju.edu.cn/block/buzz:0.3.0`，本地已在跑；
- 官方源码：`~/buzz` @ `86511a9`；
- 详细验证见 `docs/可行性验证记录-2026-12-05.md`。

## 许可

内部项目，暂不公开。
