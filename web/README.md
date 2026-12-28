# 看板前端（T-0672）

给人看的单页看板：打开 `/dashboard` 就能一眼看懂系统在干什么。
纯 HTML + 内联 CSS/JS，**单文件、零依赖、可离线**，不引入 React/Vue/构建链。

## 文件

| 文件 | 作用 |
| --- | --- |
| `dashboard.html` | 页面本体（结构 / 样式 / 逻辑全在这一个文件里） |
| `sample-summary.json` | 示例数据，结构与 `/api/summary` 对齐；接口未就绪时页面自动用它 |
| `README.md` | 本文件：数据契约与联调说明 |

## 本地打开

```bash
# 在仓库根目录执行（必须走 HTTP，直接双击 file:// 读不到 json）
python3 -m http.server 8080 --directory web
# 浏览器打开 http://127.0.0.1:8080/dashboard.html
```

- `?demo=1`：强制只读示例数据，不访问接口，适合离线演示。
- 没有 `?demo=1` 且 `/api/summary` 不可用时，页面会自动降级到示例数据，并在顶部说明原因。

## 数据契约（给 T-0676 后端）

页面接受**三种**输入，字段名有容错，后端按下面第一种给最省事：

1. `GET /api/summary` 的聚合对象（推荐）；
2. `hive status --json` 的**原始数组**（页面自己聚合，联调前可先用真数据看效果）；
3. 只含 `cards` 的对象（页面自行补 counts / agents）。

推荐结构：

```json
{
  "generated_at": "2026-12-07T23:48:10+08:00",
  "counts": {"ready": 5, "assigned": 4, "running": 3, "submitted": 2,
             "done": 531, "shelved": 7, "blocked": 1, "closed": 2, "total": 555},
  "today": {"date": "2026-12-07", "done": 11},
  "cards": [
    {"id": "T-0672", "title": "……", "state": "running", "owner": "doubao-win",
     "priority": "P1", "repo": "hiveteam", "series": "hiveteam-d15d21",
     "updated_at": "2026-12-07T23:41:05+08:00",
     "finished_at": ""}
  ],
  "agents": [
    {"id": "doubao-win", "done": 50, "running": 1, "last_active": "2026-12-07T23:41:05+08:00"}
  ],
  "series": [
    {"name": "hiveteam-d15d21", "total": 8, "done": 2}
  ],
  "sync": {
    "hive": {"state": "up-to-date", "behind": false, "head_sha": "…", "remote_sha": "…", "sync_error": ""},
    "hiveteam": {"state": "up-to-date", "behind": false},
    "light": {"state": "behind", "behind": true, "behind_by": 2}
  },
  "events": [
    {"ts": "2026-12-07T23:41:05+08:00", "tid": "T-0672", "title": "……",
     "from": "assigned", "to": "running", "agent": "doubao-win"}
  ]
}
```

约定与容错：

- `state` 用 `ready / assigned / running / submitted / done`；`blocked / shelved / closed` 只计数、不占五列。
- `counts.total` 缺省时按各状态求和；`today.done` 缺省时按 `finished_at` 的北京时间日期现算。
- 卡片可只给最近的一批；`done` 列只渲染最近 12 张，页脚会注明总数，避免 500+ 方块刷屏。
- `sync` 支持按仓库名给对象，也接受单个 `sync_health` 对象（会显示成 `hive` 一盏灯）。
- 时间字段支持 ISO 8601 或 `YYYY-MM-DD HH:MM:SS`；页面统一显示「3 分钟前」这类相对时间。

## SSE 事件（`GET /api/stream`）

页面用 `EventSource('/api/stream')` 连接，`onerror` 后关闭并降级轮询，20 秒后再试。后端可以推以下几种 `data:` 帧，页面都认：

```text
data: {"type":"heartbeat"}

data: {"event":{"ts":"…","tid":"T-0672","title":"…","from":"assigned","to":"running","agent":"doubao-win"}}

data: {"summary": { …与 /api/summary 相同的完整快照… }}
```

- 收到 `summary`：整页替换；
- 收到 `event`：事件流立即追加、卡片先按 `from → to` 平移，1.5 秒后再拉一次 `/api/summary` 对齐；
- 心跳只刷新「实时连接」状态灯。

## 降级与状态

| 顶部状态 | 含义 |
| --- | --- |
| 实时连接 | SSE 已连上 |
| 轮询中 | SSE 断了，每 5 秒拉一次 `/api/summary`，顶部有黄色提示条 |
| 示例数据 | 接口不可用或 `?demo=1`，读 `sample-summary.json`，顶部蓝色说明 |
| 连接失败 | 接口和示例数据都读不到（通常是用了 `file://` 打开） |

埋点：`window.EventSource` 不存在（极老浏览器）时直接走轮询，不报错。

## 视图切换与 Discovery 徽章（T-1381）

- **平铺 / 按组**：流水线工具栏右侧「平铺 / 按组」切换；默认「平铺」保持原来的五列流水线不变。
- **按组视图**：按卡片 `series` 分组（没有 `series` 的归「未分组」），组头显示「组名 + 任务数 + 阻塞数」，组内卡片默认折叠，点组头展开/收起；没有带 `series` 的卡时显示空态提示。阻塞数优先取 `/api/summary` 的 `series[].blocked`，缺省回退按卡片 `blocked_reason` 非空 或 `state == "blocked"` 计数。按组视图下搜索/筛选照常可用，命中时自动展开对应组。
- **Discovery 小徽章**（不新增卡片、不改变卡片数量）：卡面 `discovery_status == "signed"` 显示 `✓ Discovery`；`pending` / `expired` 显示 `待 Discovery`；无 `discovery_status` 或 `unreferenced` 不显示。
- 卡片可选 FDE 字段（来自 `/api/summary` 白名单投影）：`discovery_status`、`business_outcome`、`demo_ref`、`blocked_reason`。

## 视觉约束

- 深色高对比、大字号（KPI 54px），保证投影仪上看得清；
- 中文标签，无术语；卡片悬浮 / 键盘聚焦显示标题；
- 尊重 `prefers-reduced-motion`（关掉动画）；
- 空状态有友好提示，不会出现空白面板。

## 首访路径（T-0813）

第一次打开会先给一次三步引导（这块屏幕讲什么 / 一张卡怎么走 / 点开看什么），走完记在 `localStorage` 的 `hiveteam.guide.v1`，之后不再自动弹；右上角「这是啥」随时能再打开，Esc 或点遮罩关闭。

- **搜索**：顶部搜索框按卡号、标题、agent、仓库、系列都能匹配，不区分大小写，`#T-0813` 也能直接粘；回车打开第一条命中，唯一命中会自动高亮并滚到它。
- **筛选**：「全部 / 进行中 / 待领取 / 已完成」四个快捷筛选，和搜索可以叠加；筛完没有结果时给明确空态，不会只剩空白列。
- **卡面**：每张卡显示卡号和标题，不再只有编号。
- **深链**：打开详情会把 `#T-0813` 写进地址栏，刷新或把链接发给别人都会直接打开这张卡；关闭详情清掉片段。首屏数据没到时会等数据落地再开，避免开出空壳。
- **试卡沙箱**：一张 `T-DEMO` 示例卡从就绪走到完成，只在页面上动 DOM，不发任何写请求，刷新即回到真实数据；面板上标了「示例，不写生产」。

页面里的四类观众话术（冷启动 / 断网 / 空数据 / 权限不足）统一在脚本的 `COPY` 里维护，**页面本身不出现任何调试命令**；本地预览仍然用上面的 `python3 -m http.server` 起服务，`?demo=1` 随时可离线演示。

浏览器里点一遍的走查脚本：`tests/visual/first_use_walkthrough.mjs`（需要本地 playwright，`PW_MODULE` 指向它即可）：

```bash
python3 -m http.server 8765 --directory web &
PW_MODULE=/path/to/playwright/index.mjs node tests/visual/first_use_walkthrough.mjs http://127.0.0.1:8765/dashboard.html
```

它覆盖引导、搜索、空态、筛选、深链刷新、沙箱无写请求、390×844 命中与 Tab 顺序，最后打印 `N 通过 / M 失败`。
