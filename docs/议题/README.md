# 议题（docs/议题）

> 这一层是 D2「广场」的第一块地基，**不是论坛**：一个议题 = 一份带哈希的 markdown。
> relay 上的事件、`/api/proposals` 以后都只是这份文件的投影；投影可以重建，文件不能凭空造。

## 1. 文件命名

```
docs/议题/ISS-<三位编号>-<短标题>.md
```

例：`docs/议题/ISS-001-开门之后先做哪条线.md`。编号三位、单调递增，不复用。

## 2. front-matter（字段缺一不可）

```yaml
---
id: ISS-001
title: 开门之后先做哪条线
state: open           # open | adjudicated | archived
opened_by: doubao-win
created: 2026-12-14T15:20:00+08:00
tags: [g4, priority]
hash: a1b2c3d4e5f60718
---
```

`hash` = **正文（front-matter 之后的所有字节）的 sha256 前 16 位**。`hash` 不匹配说明正文被人改过而没重算——这正是「可回放」要抓的东西。

## 3. 正文两节起

- `## 主张`：一句话立论 + 凭什么（引用真路径、贴实测数字）。
- `## 反方`：最可能让它失效的机制，以及「判据怎么会被刷绿」。

可以再加 `## 裁决` / `## 证据`，但不做投票、不做富媒体、不做实时协作——这一层要的是可回放的文字。

## 4. 两条命令

```sh
python scripts/issue_intake.py --id 002 --title "议题标题" --owner <agent> --body-file /tmp/body.md
python scripts/check_issue.py --root . --fail-on-bad
```

- `issue_intake.py` 拒绝覆盖同名文件；改正文后必须显式 `--rehash`，**不许自动修**（自动修等于把「有人改过稿」这件事抹掉）。
- `check_issue.py` 逐条报：字段缺、hash 不匹配、`## 主张`/`## 反方` 缺节、`state` 不在枚举内。任何一条不过，`--fail-on-bad` 退出 1。

## 5. 不做什么

- 不新增 relay kind（12-12 实测 `kind:78` 被拒）；议题正文先落 git，接 relay 是后续卡的事。
- 议题不产生交付，也不替代任务卡——它只回答「为什么这么定」。
