# 反刷规则（T-0764，半页）

## 三种低成本刷法

1. **互刷**：A 担保 B、B 担保 A（闭环担保），且两人的交付大多是替对方交的。
2. **秒交**：`difficulty=low` 的卡几分钟内就"做完"，靠量堆声誉。
3. **举报不生效**：社区举报了，但合入闸门收不到计数。

## 判定口径

| 项 | 规则 | 默认阈值 |
| --- | --- | --- |
| 闭环担保 | `guarantor→member` 双向边同时存在 | 无阈值，看图 |
| 互刷占比 | 闭环对里"互相领取"的交付 / 两人交付总量 | `> 0.6` 且样本 `≥ 5` |
| 秒交单张 | `difficulty in (low, l, easy)` 且 `duration < 300s` | 300 秒 |
| 秒交连刷 | 同一 agent 按时间序连续 `fast` 张数 `≥ 3` | 3 张 |
| 举报熔断 | NIP-56（kind 1984）举报累计 | `report_threshold`（默认 3） |

命中前两项 → 该 agent 在榜上带 `suspicious` 标记并附理由；**分数不动**，扣分权归人。
只有一张 `fast` 不标灰，带 `fast` 备注，留给人工看。

## 举报接线

- 只认 `kind=1984` 且 `p` 标签指向成员表里的 pubkey；事件 `id` 会按 NIP-01 重算，篡改即丢弃。
- 同一 `event id` 只记一次（`--seen` 去重文件，JSON 数组）。
- 计数进 `bridge/auto_land.py::BreakerStore.note_report`；`BreakerStore.report_count()` 是唯一新增的读接口，七条护栏未改。
- 达阈值 → `degraded`：`AutoLander.evaluate` 的 `breaker` 护栏返回不放行，`apply` 输出「退回人工」。
- 恢复必须 `recover(..., by_human=True)`，不做 agent 自助恢复，也不做自动封禁。

## 边界

不改 `web/`（展示字段由 T-0755 白名单 + T-0763 证据段承载）；不改 `bridge/auto_land.py` 的护栏逻辑；
产物只写 `scripts/`、`tests/`。规则文档因此落在 `scripts/` 下（卡面 `paths` 未包含 `docs/`）。
