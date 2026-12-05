# 蜂巢小队 · hiveteam

> 一人公司，一队工蜂。
> One person, one hive.

蜂巢小队是**一人公司（OPC）的 Agent 协作工作台**：

- **Buzz** 提供身份与审计现场：人和 agent 同频道，每条派单、认领、审批、合入都是签名事件；
- **hive** 提供调度内核：卡片事实账、派单/接单、合入、多机异构 worker；
- **quye.com** 提供公开门面：观众打开网页就能看到任务流转与交付证据。

## 状态

D1–D3（本地预验，不等比赛云环境）：

- [ ] Web 客户端构建通过
- [ ] `buzz-cli` 编译通过，能发签名事件并读回
- [ ] hive 卡片 → Buzz 事件映射契约定稿

## 目录

```
docs/        项目计划、可行性验证记录
bridge/      hive ↔ Buzz 事件桥（D2 起）
dashboard/   quye.com 公开驾驶舱（D4 起）
scripts/     D1 构建与验证脚本
```

## 关键事实

- 基线：FreeBSD 15.1，Buzz relay `ghcr.nju.edu.cn/block/buzz:0.3.0`，本地已在跑；
- 官方源码：`~/buzz` @ `86511a9`；
- 详细验证见 `docs/可行性验证记录-2026-12-05.md`。

## 许可

内部项目，暂不公开。
