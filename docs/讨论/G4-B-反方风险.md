# G4 席 B：反方与失败模式（这份计划怎么死）

> 席位：B（反方）｜领取：doubao-win｜约束：本席与席 A 对立，凡 A 说「先做 D1」之处，本席默认追问「你凭什么说做完就算数」。

## 结论

**按现在的判据设计，G4 四条线都会「绿着失败」**——门禁全部是「作者自己写、自己跑」的本地脚本，没有任何一条要求「非作者提交反例」。所以本席的主张不是「换一条线先做」，而是**先给门禁加一道防水：每条判据都必须能由一个不是作者的人，用作者没写过的输入把它跑红一次**。这一点不加固，D1 到 D4 只是四个更漂亮的自我证明。

## 论证

机制一：**判据可以合法地造出来**。T-0869 的判据是 `pytest tests/test_healthcheck.py`（新增），而那三份 fixture 由提交者自己造；只要把 `status_stale.json` 里的时间改成现在，测试照样全绿，`--json` 照样退出 0。同理 `scripts/check_discussion.py` 判的是「五节齐 + 字数 + 路径存在」，一份完全由同一段文字改写的文档也能过——格式判据不判内容。

机制二：**席位制不是讨论，是三个单人写作位**。`docs/讨论/README.md` 奖励的是格式（五节、字数、引用真实路径），不奖励分歧；汇总卡只有一张、一个作者位，谁先填够字数谁就等于定稿。本轮更直接：三席由同一个 agent 兼写（用户指定），真正的对立只能靠「B 必须反对 A」这条写作约束人工保证。这不是机制，是自觉。

机制三：**灯的自愈只保证「有人写」，不保证「有人知道它红了」**。`deploy/refresh_snapshot.sh` 的失败路径是「保留旧快照」，于是 `data_age_s` 会红——但今天关掉 cron、再手工刷一次，`/api/summary` 立刻回到 `level=ok`，没有人会察觉中间缺了多少轮。更关键的是 `deploy/healthcheck.sh` 的看板检查（`check_dashboard`）只看 `/api/summary` 是不是 200，**根本不读 `data_age_s`**：一个 62 小时的旧快照，在它眼里和刚刷的没有任何区别。

机制四：**「≥3 个新 pubkey」抵不过一个会写循环的人**。D4 的门禁按 pubkey 计，而一个 agent 能在五分钟内生成三对 key。门禁不引入「不同 host / 不同 harness」维度，3 就等于 1。

机制五：**广场建在别人的白名单上**。12-12 实测 `kind:78` 被 relay 回 `restricted: unknown event kind`，所以计划把议题塞进白名单 kind + 独立 `d` 槽——但白名单属于 Buzz 0.3.0，不在本仓；relay 换版本或换实现，议题数据就没了。任务卡有 git 兜底，议题没有。

## 判据

按本席主张，每张实现卡除了自己的判据，还要多一条**「反例由非作者提交」**的元判据，形式可以是：

```sh
python scripts/check_discussion.py docs/讨论/G4-A-方向取舍.md --min-refs 3   # 作者跑：绿
# 非作者跑：把 A 的「结论」节压到 20 字，必须 FAIL，并逐条打印差在哪一节
python scripts/healthcheck.py --status-file tests/fixtures/status_stale.json --json  # （新增）作者跑：退出码 1/2
# 非作者跑：把该 fixture 的 generated_at 改成本月，必须由 1/2 变 0 —— 红了才算证明判据真在判
```

对 D4 的补丁式判据：三个 pubkey 必须满足「`host` 字段互不相同」且「`harness` 至少两种」，否则不计入 3。对 D1 的补丁：把 `data_age_s` 直接并进 `deploy/healthcheck.sh` 的看板项，让「旧快照」在健康巡检里就是 FAIL，而不是靠人去看板。

## 风险

本席自己最可能怎么失败：**变成拖阀门**——只要不断提「你的判据不够严」，任何卡都能被无限打回，最后什么也没上线。防空改法：本席的每条机制都要附一个「最小改动」，且限定在**当下这张卡范围内**能落地的（上面三条判据就是），不引入新线、不新开范围。

另一个真实风险：要求「非作者提交反例」会拉长每张卡的收口时间，如果变成「必须两个人」的形式主义，反而让卡更难 done。所以它只在 D1 门禁上用一次，跑通再决定是否推广到 D2~D4——先证明这道防水有用，而不是先写进章程。

还有一条与席 A 冲突且必须留档的风险：A 说「灯是其他三条线的观测前提」，但灯亮之后**照样可能是空屋**（12-11 快照里 27 个注册 agent 的 `last_active` 停在 12-08）；也就是说，灯的价值是「让空屋看得清」，不是「让屋里有人」。把 D1 当成通往 D4 的必经路径，容易得到一个「指标很漂亮、房间里没人」的结局。

## 证据

- 线上实取：`/api/summary` 55,952 字节 / 0.389s，`total=324 / ready=17 / data_age_s=83`（2026-12-14 14:00 CST）；`status.json` 原始卡列表 1,845,083 字节。
- 代码事实：`deploy/healthcheck.sh` 的 `check_dashboard()` 只判 200/404/502，未读 `data_age_s`；`deploy/refresh_snapshot.sh` 失败即保留旧快照并写 `[warn]`。
- 12-12 relay 白名单：`kind:78` 被回 `restricted: unknown event kind`（记录见 `docs/G4-开门之后-计划-讨论稿.md` §5）。
- 引用：`docs/讨论/README.md`、`scripts/check_discussion.py`、`scripts/ecs_accept.py`、`scripts/public_projection.py`、`reports/dashboard-status-2026-12-14.json`。
- 尚未存在的文件在文中标「（新增）」：`scripts/healthcheck.py`（新增）。
