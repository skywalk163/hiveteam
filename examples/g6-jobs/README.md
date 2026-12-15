# 每日任务流水线（5 分钟上手）

把「公开的征集/任务公告」洗成一份规范化 JSON，供看板或沙盒消费。
**取不到就不写**：源失败或清洗后为空时退出码 3，不留半份假数据。

## 1. 跑起来（三条命令）

```bash
# 只看结果，不落盘
python examples/g6-jobs/fetch_jobs.py --dry-run

# 落到 examples/g6-jobs/out/jobs.json
python examples/g6-jobs/fetch_jobs.py

# 换真源：传一个公开 JSON 地址
python examples/g6-jobs/fetch_jobs.py --url https://example.org/jobs.json --limit 20
```

固定「今天」便于复现：`--now 2026-12-15`。

## 2. 输入形状

`--url` 指向的 JSON 可以是数组，也可以是 `{"jobs": [...]}`：

```json
{"jobs": [
  {"id": "g6-demo-001", "title": "任务标题", "org": "发布方",
   "url": "https://example.org/jobs/001", "deadline": "2026-12-28"}
]}
```

- `deadline` 允许 `null`：公告没写就是没写。
- `id` 重复时只留第一条，重复的计入丢弃数。

## 3. 输出形状

```json
{
  "generated_at": "2026-12-15T18:20:00+08:00",
  "source": "fixture:fixture-sample.json",
  "stats": {"total": 9, "open": 4, "due_soon": 1, "expired": 2, "missing_deadline": 1},
  "jobs": [
    {"id": "g6-demo-003", "title": "...", "org": "...", "url": "...",
     "deadline": "2026-12-01", "status": "expired"}
  ]
}
```

- 键名升序、两空格缩进、UTF-8、LF；先写临时文件再 `os.replace`，不会出现半截文件。
- `status` 只有四种：`open`（>7 天）、`due_soon`（≤7 天）、`expired`（已过）、`unknown`（没写截止）。
- 排序：按 `deadline` 升序，没截止的排最后；同日期按 `id`。

## 4. 这个数据能用来做什么（三条）

1. **演示「输入 → 处理 → 输出」**：沙盒页里贴一条 JSON，现场看 `status` 变化。
2. **做每日提醒**：把 `due_soon` 的条目挑出来，作为「今天该看什么」的清单。
3. **做数据质量练习**：故意喂缺字段的条目，看丢弃计数与 `unknown` 是否符合预期。

## 5. 不能做什么（三条）

1. **不能把夹具当真实公告发布**：夹具里的机构与链接都是 `example.org`，只用于形状演示。
2. **不能补截止日期**：公告没写就保留 `null`，不许按「一般都给两周」推算。
3. **不能抓需要登录/付费/未授权的数据**：只接公开 JSON；遇到需要同意条款的站点，先停下问人。

## 6. 退出码

| 码 | 含义 | 会不会写文件 |
|---|---|---|
| 0 | 成功 | 会（`--dry-run` 时不会） |
| 2 | 参数错（`--now` 非法、`--limit` 为负） | 不会 |
| 3 | 源取不到 / 数据为空 / 清洗后无可用条目 | 不会，并说明原因 |

## 7. 已知限制

- 不做分页与增量：一次取一份，靠上游给全量。
- 不做 URL 存活检查：链接是不是 404，要靠下面的消费方去点。
- 不做去重以外的合并：同一任务在两家机构发布，会算两条（`id` 不同）。