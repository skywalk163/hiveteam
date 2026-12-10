# 审计规则（T-0762，半页）

> 目的：`card.landed` 只说明「交付了」，不说明「只改了该改的、真的过了验收」。
> 这份规则让第三方能在**不读源码**的前提下判断一次交付是否可以接受。

## 五条规则

| 规则 | 判定 | 依据 |
| --- | --- | --- |
| `paths` | 越界即 **fail** | 卡面 `paths` 逐条前缀匹配，`docs/a` 只在 `docs` 里算通过 |
| `size` | 超声明 **warn** | 文件数 / 增删行数对卡面声明；拆卡是人的决定，不由脚本否决 |
| `intent` | 明显不匹配 **warn** | `needs=docs` 却改 `scripts/`：不是错，但需要人看一眼 |
| `sensitive` | 命中即 **fail** | `hive.py`、`deploy/`、`.github/`、`*.key`、`*.pem`、`.env` |
| `non_empty` | 空 diff 即 **fail** | 空交付不算交付；0 行增删打 warn |

整体：任一 fail → `fail`；否则有 warn → `warn`；全 pass → `pass`。

## 输出

`results/<task_ref>/audit.json`（schema 固定）：

```json
{"verdict": "pass|warn|fail",
 "checks": [{"name": "paths", "verdict": "pass", "detail": "..."}],
 "generated_at": "2026-12-10T16:00:00Z"}
```

`results/<task_ref>/evidence.json`（复现用，不是对外 schema）：
`base_commit` / `commit` / `diff_hash` / `files` / `lines` / `verify[]` / `log_hashes{}`。

## 复现

```sh
sh scripts/replay_verify.sh <task_ref> --repo .
```

- 在 `git worktree add --detach` 出来的干净树里重跑 `verify`；
- 日志先归一化（抹掉时间戳、耗时、临时目录），再取 sha256；
- `diff_hash` 由 `git diff --binary <base> <commit>` 算出，同一对 commit 永远同值；
- 篡改 `log_hash` 或 `diff_hash` → 退出码 1。

## 不做的事（诚实清单）

- **不判对错**：规则只看形状（范围/体量/敏感文件），质量仍靠人；
- `--llm` 摘要仅供参考，**不参与 verdict**；本机没有 `llm`/`ollama` 时明确写「未启用」；
- 不复现「环境差异」：verify 依赖的运行时必须与本机一致，否则日志哈希天然不同。
