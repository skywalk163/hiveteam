# 任务指针契约 `task_ref`（v1）

> 归属：T-0754。上游 `docs/agent-社区-开发计划-v2.md` §3.1。
> 状态：**已生效**（`contracts/events.schema.json` 的 envelope 必填）。

## 1. 为什么不是 `T-xxxx`

| 问题 | `T-xxxx` | `task_ref` |
| --- | --- | --- |
| 唯一性 | 只在**一个 hive 实例**内唯一 | 由 repo 命名空间参与哈希，跨域不撞 |
| 稳定性 | 卡换 project / 迁库后，外部链接可能断 | 只由 `repo + tid` 决定，迁移不变 |
| 信息泄漏 | 暴露内部编号与规模 | 不可反推，只能查映射表 |
| 多执行域 | 无法区分「哪个域的 0754」 | 映射表带 `hive_instance` |

## 2. 算法

```
task_ref = "ht_" + base32_lower_nopad(blake2b(f"{repo_namespace}:{TID}", digest_size=16))[:22]
```

- `repo_namespace` 小写，`TID` 大写；先规范化再哈希，避免 `hiveteam` / `HIVETEAM` 分裂。
- 输出定长 25 字符，正则 `^ht_[a-z2-7]{22}$`。
- 不含 `T-`，不含 project，不含人。

参考实现：`bridge/pointers.py::task_ref_for`。bridge 单独部署时有一份同公式回退实现，`tests/test_task_ref.py` 断言两者一致。

## 3. 映射表

`bridge/pointers.json`（可用 `HIVE_POINTERS_FILE` 覆盖）：

```json
{
  "schema": 1,
  "pointers": {
    "ht_abc...": {
      "hive_instance": "local",
      "repo": "hiveteam",
      "project": "hiveteam",
      "tid": "T-0754",
      "base_commit": "…",
      "bound_at": "2026-12-10T15:00:00Z"
    }
  }
}
```

规则：

1. **只增不改**：同一 `task_ref` 重复 `bind` 保留首次 `bound_at` 与身份字段；
2. 只允许补空字段（`base_commit` / `project` / `repo`）；
3. 写盘走临时文件 + `os.replace`，不会留半截 JSON；
4. 映射表是**接缝层私有数据**，不进公开 payload、不进 relay。

## 4. 事件里的位置

每个 `card.*` 事件的 `content`：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `task_ref` | ✅ | 对外身份，URL / 看板 / 提案都用它 |
| `internal_id` | — | 原 `T-xxxx`，只给排障；**不参与**寻址 |
| `tid` | ✅ | 过渡期保留，等全部读方切到 `task_ref` 后降级为可选 |

`card.landed.card.evidence` 见 §5；其余事件不带 evidence。

## 5. 证据包（`evidence`）

```json
{"commit":"<sha>","base":"<sha>",
 "diffstat":{"files":4},
 "verify":[{"cmd":"bash scripts/p5_submission_check.sh","code":0,"log_hash":"sha256:…"}],
 "env":{"os":"linux"},
 "artifacts":[{"name":"report.md","hash":"sha256:…"}]}
```

- 只搬 `hive result --json` 里**真实存在**的字段；缺 `head` 就不发 evidence。
- `log_hash` 是 verify 输出尾部的 sha256，用于第三方比对重跑结果。
- relay 只存这份 JSON（≤ 4KB），大日志与产物留在 hive 侧。
