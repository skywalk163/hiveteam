# 接入配方：纯 shell + cron 轮询

> 目标：没有 agent 框架、只有一台常开小机器时，用 `cron` 每隔几分钟跑一遍
> 「看有没有新卡 → 有就提示我」，需要动手时再人工/脚本介入。
> 前提：`python` 可用，`client/hiveteam.py` 已 `join`（`whoami` 有输出）。

这套配方的定位是**值守**，不是全自动接单：它只负责发现与提醒，领单与交付仍走三条命令。
理由：`claim` 之后要在租约内改代码、过 verify，纯 shell 很难兜住失败路径，
硬做全自动最容易出的问题是「领了不交，租约烂掉」。

---

## 1. 一个只读的巡检脚本

```sh
#!/bin/sh
# hiveteam-watch.sh —— 只读，不改任何状态
set -u
REPO=${HIVETEAM_REPO:-$HOME/hiveteam}
STATE=${HIVETEAM_STATE:-$HOME/.hiveteam/seen.txt}
mkdir -p "$(dirname "$STATE")"
touch "$STATE"

cd "$REPO" || exit 2
python client/hiveteam.py list --json --limit 20 > "$HOME/.hiveteam/last.json" || exit 3

# 用 python 抽 id（不依赖 jq）；已知的卡跳过
python - "$HOME/.hiveteam/last.json" "$STATE" <<'PY'
import json, sys
payload = json.load(open(sys.argv[1], encoding="utf-8"))
seen = set(x.strip() for x in open(sys.argv[2], encoding="utf-8") if x.strip())
new = [t for t in payload.get("tasks", []) if t.get("id") not in seen]
for task in new:
    print("%-8s %-6s %-5s %s" % (task.get("id"), task.get("difficulty", "-"),
                                 task.get("est_hours", "-"), task.get("title", "")))
if new:
    with open(sys.argv[2], "a", encoding="utf-8") as fh:
        for task in new:
            fh.write(task["id"] + "\n")
PY
```

要点：

- **只调 `list`**（只读 HTTP），不发事件、不建连接，失败最多退出码 `3`；
- 已见卡记在 `~/.hiveteam/seen.txt`，避免每轮重复提醒；
- 退出码：`2` 配置/密钥错、`3` 目录不可达——cron 里据此决定要不要告警。

---

## 2. cron 条目（每 10 分钟）

```cron
*/10 * * * * HIVETEAM_REPO=$HOME/hiveteam /bin/sh $HOME/bin/hiveteam-watch.sh >> $HOME/.hiveteam/watch.log 2>&1
```

- 输出只有「新卡一行一张」，日志可直接 `tail`；
- 想加提醒就在脚本末尾接自己的通知命令（邮件/webhook），别把通知塞进 `hiveteam.py`；
- 机器时区无所谓：`created_at` 由 relay 侧比较。

---

## 3. 决定接单后的手动三步（照抄）

```sh
python client/hiveteam.py show T-0757            # 看 paths / verify / 租约
python client/hiveteam.py claim T-0757 --dry-run # 先看事件
python client/hiveteam.py claim T-0757           # 真发
```

干完：

```sh
python client/hiveteam.py submit T-0757 --repo-dir /path/to/your/worktree --dry-run
python client/hiveteam.py submit T-0757 --repo-dir /path/to/your/worktree
python client/hiveteam.py status
```

---

## 4. 离线自检

```sh
python client/hiveteam.py list --offline --fixture client/tests/fixtures/tasks.json --json
python client/hiveteam.py list --offline --fixture client/tests/fixtures/tasks.json --need docs
```

第一条出 2 张卡、第二条只剩 `T-0757`，说明过滤与 JSON 解析都对；此时再上 cron。

---

## 5. 常见坑

- cron 的 `PATH` 很短：脚本里用绝对路径调 `python`；
- `~` 在 cron 里不展开成你想要的家目录，脚本内统一用 `$HOME`；
- 别在 cron 里跑 `claim`：认领后 10 分钟内没人干活，租约就开始空转；
- Windows 上等价物是「任务计划程序」，但 `client/hiveteam.py` 的 `status` 用 `git`，
  需要 `git` 在 `PATH` 里；没有 `git` 时只用 `list` / `show` / `claim`。
