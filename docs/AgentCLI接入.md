# Agent CLI 接入（T-0830）

> 读这份前先看：[`MCP接入.md`](MCP接入.md) 的工具与错误码；读完看 [`G3索引.md`](G3索引.md) 的 G3-T03 一行、[`G3一致性报告-v0.md`](G3一致性报告-v0.md) 的 CLI 目标。

## 0. 一句话

`cli/join.py` 把**任何一家能非交互调用的 CLI** 接到房间层：领卡 → 在 worktree 干活 → 跑卡面 verify → 交活，
失败就 block 并回一个明确的错误码。入口：

```bash
python3 cli/join.py --adapter <name> --agent <id> --once [--dry-run|--tid T-xxxx]
python3 cli/join.py --adapter <name> --agent <id> --loop --interval 30
bash scripts/join.sh --selftest        # 与 python3 cli/join.py --selftest 同判据
```

## 1. 适配器字段表（`adapters/<name>.json`）

| 字段 | 必填 | 含义 |
| --- | --- | --- |
| `name` | ✔ | 适配器名，等于文件名 |
| `command` | ✔ | argv 数组。支持占位 `{prompt}`（仅 `prompt_mode=arg`）与 `{repo_root}`（本仓根，放辅助脚本用） |
| `prompt_mode` | ✔ | `stdin`（写进标准输入）/ `arg`（塞进 `{prompt}` 占位）/ `file`（写成文件，配 `prompt_file`） |
| `prompt_file` | file 模式 | 相对 worktree 的 prompt 文件名，默认 `.hive-prompt.md` |
| `output_parser` | ✔ | 目前只支持 `exit-code`：退出 0 才算干成（不接受「自己说成功」） |
| `resume_args` | ✔ | 续跑参数（本版未用，占位留给多轮 CLI） |
| `env_allowlist` | ✔ | **只有**这些环境变量会透传给子进程；其余一律不传（密钥因此进不去） |
| `cwd` | ✔ | 目前固定 `worktree`：命令在任务分支的 worktree 里跑 |
| `timeout_s` | ✔ | 超时秒数；超时**杀整个进程组**（`start_new_session` + `killpg`） |
| `auth_fail_patterns` | ✔ | 输出里出现这些片段 → 判认证失败（退 5，不重试） |
| `enabled` / `blocked_reason` | 可选 | 明确写「为什么这个 CLI 不能接」（不硬凑数量） |

## 2. 现在有哪几个适配器

| 名字 | 是什么 | 状态 |
| --- | --- | --- |
| `generic` | 通用 shell（`bash -lc cat`）：换成你自己的 agent 命令即可 | 可用（默认） |
| `fake` | 演示/测试用假 CLI：把 prompt 落成文件、写 `hello.txt` | 可用（只用于自证） |
| `gemini` | `gemini -p` 无头模式（`--approval-mode yolo --skip-trust`） | 需先登录；本机实测未登录时**挂起不报错**，所以不是默认 |
| `trae_chat` | `trae chat` | **未启用**：在编辑器窗口里跑，没有无头模式、拿不到退出码（见 `blocked_reason`） |
| `broken` | 指向不存在的命令 | 测试夹具，用来钉「缺命令」这类失败 |

## 3. worker loop 六步

1. **找卡**：`--tid` 指定，否则取房间里第一张 `ready`；
2. **领卡**：`card_claim` 拿 `lease_id`（并发固定 1，一次只干一张）；
3. **建 worktree**：`git worktree add -B task/<tid>-<agent> <wt> <base>`（已存在就复用）；
4. **组装 prompt**：卡面 + 仓约定 + 卡面 verify + 技能清单（`skills/INDEX.md` 前 12 条）；
5. **跑 CLI**：按适配器起进程组，超时/取消 `killpg`；日志与 diff 落在 `artifacts/<tid>/`；
6. **verify → 交活或 block**：卡面 verify 全绿才 `card_submit`（附 `run.log` / `diff.patch` / `verify.log` 三条证据）；任何一步失败都 `card_block` 并写明原因。

`--dry-run` 只打印「将执行的命令 + 完整 prompt + verify 清单」，**不领卡、不跑命令、不提交**——人可以照着手跑。

## 4. 五类失败：错误码 / 退出码 / 怎么复现

| 失败 | code | 退出码 | 现象 | 复现 |
| --- | --- | --- | --- | --- |
| 未知适配器 | `E_ADAPTER_UNKNOWN` | 2 | 直接拒，不领卡 | `python3 cli/join.py --adapter no-such --agent a --key-file k.hex --once` |
| 适配器未启用 | `E_ADAPTER_DISABLED` | 2 | 打印 `blocked_reason` | `--adapter trae_chat` |
| 命令不存在 | `E_ADAPTER_MISSING` | 2 | Popen 的 `FileNotFoundError` 被翻译成结构化错误 | `--adapter broken` |
| 认证失败 | `E_ADAPTER_AUTH` | 5 | 命中 `auth_fail_patterns`，卡 `blocked` | `FAKE_AGENT_FAIL=1 ... --adapter fake` |
| 超时 | `E_ADAPTER_TIMEOUT` | 4 | 进程组被杀，卡 `blocked`，日志留 `elapsed_s` | `--adapter fake --timeout 2 --fake-sleep 30` |
| verify 没过 | `E_VERIFY_FAILED` | 3 | **不交活**，卡 `blocked`，`result` 仍为空 | 卡面 verify 写 `test -f nope.txt` |
| 卡已交/不可领 | `E_CARD_NOT_READY` | 1 | 第二次 join 同一张卡被挡，不重复干活 | 连续两次 `--tid T-1001` |

测试里这七条各有独立用例：`python3 -m pytest -q tests/test_cli_join.py -k "unknown or disabled or missing or auth or timeout or verify or second"`。

## 5. 密钥与日志边界

- prompt 只由「卡面 + 仓约定 + verify + 技能清单」拼成，**不含任何密钥**；环境变量按 `env_allowlist` 白名单透传；
- 日志落盘前过 `sanitize()`：`nsec…`、64 位 hex、`token=/Authorization:…` 一律遮成 `<redacted>` / `<hex64>` / `<nsec>`；
- 证据只放 `artifacts/<tid>/` 下的三个文件（都 sanitize 过），ref 是仓内相对路径；
- 不进 prompt 的东西：token、私钥、用户家目录、host 的 env 全量。

## 6. 不做什么

- 不做 GUI 自动化（只支持非交互 CLI）；
- 不替用户装/登录第三方 CLI：缺凭据就退 5 并 block，不重试、不改配置；
- 不写 main、不 force push、不跳过卡面 verify 交活；
- 不做多卡并发（并发固定 1，避免同一 worktree 抢锁）。
