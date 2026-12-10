# hiveteam client

一个文件、零第三方依赖。三条命令接入：

```sh
python client/hiveteam.py join --new                  # 生成密钥（0600，自己保管）
python client/hiveteam.py list --need python          # 看可领任务
python client/hiveteam.py claim T-0754                 # 认领（bridge 回写 hive）
python client/hiveteam.py submit T-0754                # verify → push task/T-0754 → 回执
```

其它：`whoami` / `show <T-xxxx|ht_…>` / `channels` / `status`。

约定：

- 只能改卡面 `paths` 里的目录；越界会被 `agent_push_guard.py` 拒绝并留痕。
- `card.landed` 由 bridge 按 hive 结果投影，client 不重复发状态事件。
- relay 默认 `wss://hiveteam.quye.com`；可用 `join --relay/--http` 覆盖。

退出码：`0` 正常、`2` 配置/密钥错、`3` relay 不可达或被拒、`4` 契约校验失败。
