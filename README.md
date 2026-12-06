# 教室直播 IPv4 组播 · 离组演练台（Flask + Docker Compose）

教室直播走 IPv4 组播。目标场景：**一台接收机从交换机某端口退出时，同一端口后面的其他接收机必须继续收看**。
本项目用 Flask 实现一个可交互的“离组核对”演练台：网页可设置**应答时长 W** 与**停转时限 D**，
让 8 台样例终端入组 / 离组、推进虚拟时钟；交换机按端口处理通知、发查询、收集延时回报，
并在无人回报时按“本轮首条离组 + D”停流；停转后入组立即恢复。还可以发送样例直播帧，
直观看到每一帧送达哪些端口，并随时查看查询时刻与停转时刻。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
# 在项目根目录（含 docker-compose.yml）
docker compose up --build
# 浏览器打开
http://localhost:5000
```

- 镜像基于 `python:3.12-slim`，依赖见 `requirements.txt`（Flask + gunicorn）。
- 容器内以 gunicorn 单 worker + 8 线程运行 `app.wsgi:app`；演练状态保存在进程内存，
  引擎用 `RLock` 保证线程安全，因此**必须保持 1 个 worker**（compose 已固定）。
- 自带 `HEALTHCHECK`：`GET /api/health`。
- 停止：`docker compose down`。

> 本仓库开发/自测环境没有 Docker 守护进程，因此镜像未在本机实际构建；
> 但容器使用的启动命令 `gunicorn ... app.wsgi:app` 已在本机用同版本 gunicorn 27.0.1
> （Python 3.11 + Flask 3.1.3）原样启动并通过全部核验，详见第 6 节与第 8 节。

## 2. 本地直接运行（无需 Docker）

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 方式 A：Flask 自带服务器（开发）
python run.py                 # http://127.0.0.1:5000

# 方式 B：与容器相同的 gunicorn 入口
gunicorn -w 1 -k gthread --threads 8 -b 0.0.0.0:5000 app.wsgi:app
```

引擎核心 `app/engine.py` 不依赖 Flask，可用系统 Python 直接跑测试：

```bash
python3 -m unittest discover -s tests -v
```

一键自测（单元 + API 集成 + JS 语法；若服务已启动则追加活体核验）：

```bash
PYTHON=/tmp/drill-venv/bin/python BASE_URL=http://127.0.0.1:5000 bash scripts/selftest.sh
```

## 3. 网页操作指南

页面分两列、六个区块：

1. **演练参数**：设置应答时长 W（默认 3s，范围 0.2–60）与停转时限 D（默认 8s，范围 0.2–120），
   校验 `D ≥ W`；参数只对**之后新建的核对轮次**生效。
2. **虚拟时钟**：显示 `T+秒` 与对应的上课墙钟（基准 08:00:00）。
   支持「推进 +步长」（步长可改）、`+1s`、`+5s`、「推进到下一事件」和「▶ 自动推进」
   （约每 0.9s 推进一个步长，可暂停；切到后台标签页自动暂停）。
3. **端口与样例终端拓扑**：4 个交换机端口卡片，每张卡片列出该端口下的终端、所属组播组、
   在线状态、可编辑的「应答延时」，以及「入组 / 离组」按钮；端口头部的彩色徽标实时显示
   `转发中 / 核对中 / 已停转 / 无样例终端`。
4. **样例直播帧投递**：选择组播组（`239.10.1.10 主课堂直播` 或 `239.10.1.11 分组研讨直播`），
   点「发送一帧样例直播数据」，立即得到 4 个端口的投递卡片：✓ 送达（含当前在线终端名）、
   ✕ 已停转（含原因与停转时刻）、– 该端口无此组终端；下方保留最近 8 帧可回看。
5. **核对轮次 · 查询与停转时刻**：每一轮一张卡，高亮展示
   **首条离组 t0、查询时刻（=t0）、应答截止 t0+W、停转时限 t0+D、实际停转时刻、结论时刻**，
   并用时间轴标出应答窗口 / 等待段 / 各类事件标记；还列出每条离组通知与每份回报
   （有效 ✓ / 无效 ✕ 及原因）。
6. **事件时间线**：全量事件（入组、离组、同轮后续离组、查询、回报、窗口结束、继续送流、
   停转、恢复、发帧、参数、系统），可按「入/离组、查询/应答、结论/停转/恢复、直播帧」过滤，
   每条都带仿真秒与墙钟时刻。

左列底部提供 **5 个一键场景剧本**（自动重置→操作→推进→发帧，并弹出逐步执行记录）：

| 剧本 | 验证的关键路径 |
| --- | --- |
| A 同端口他机延时回报，继续看 | P1 投影离组，学生机 0.7s/2.0s 回报，0.7s 即核对通过，帧仍到 P1 |
| B 同端口全部离组，超时停转 | P1 三台同刻离组共用 t0=0，回报均因已离组无效，T+8.0s 准点停 P1 |
| C 核对期间新入组，立即保留 | P2 投影离组后 0.5s 重新入组，轮次以 `join` 结束，不触发停转 |
| D 停转后入组，立即恢复 | P4 唯一终端离组→T+8 停转→入组→不推进时钟即恢复，帧立即送达 |
| E 应答时长过短，迟到回报无效 | W=1s、D=5s、终端延时 2.6s；回报超窗被判无效，T+5s 停 P2 |

## 4. 核对状态机（实现语义）

状态以 `(端口, 组播组)` 为键；交换机**只按端口**接收通知，不感知终端以外的拓扑细节。

```
正常转发 forwarding=True
   │  收到第 1 条离组通知 @ t0
   ▼
核对轮次 R（verifying）
   ├─ 记录 start_t=t0；立即产生 query 事件，query_t=t0
   ├─ 向该端口下仍在组内的终端各排一个 report 定时器：t0 + terminal.answer_delay
   ├─ 排 window_end 定时器 @ t0 + W（仅记录“窗口结束”）
   └─ 排 stop_check 定时器 @ t0 + D
   │
   ├─ 有效回报到达（终端仍在组 且 report_t ≤ t0+W）
   │        └─► kept / outcome=report，forwarding 保持 True，轮次结束
   ├─ 核对期间收到新入组通知
   │        └─► kept / outcome=join，forwarding 保持 True，轮次结束
   │
   ├─ 窗口结束仍无有效回报：记录窗口事件，继续等到 D
   └─ stop_check @ t0+D 仍 verifying
            └─► stopped / outcome=no_report，forwarding=False，记录 stop 时刻

stopped forwarding=False
   │  收到入组通知（任意终端）
   ▼
立即 forwarding=True，记录 restore（无需推进时钟）
```

关键约定：

- **同轮后续离组**：只追加离组记录，`start_t / response_deadline / stop_at_t` 全部不变
  （“后续离组沿用同一起点”）。
- 定时事件在虚拟时钟推进时按时间序处理；同一时刻**回报优先于停转判定**（堆排序带序号），
  因此边界时刻的有效回报不会被误停。
- 回报到达时若终端已离组，或晚于应答截止，记为无效回报并在轮次卡/时间线中说明原因。
- 轮次结束后残留的定时器触发时直接丢弃（带轮次 id 与状态校验）。
- 发帧是即时动作，按当前 `forwarding` 状态与在线成员计算投递清单，不推进时钟。

样例拓扑：

| 端口 | 位置 | 终端（组 / 应答延时） |
| --- | --- | --- |
| P1 | 教室 A 接入 | 投影 t-a1（239.10.1.10 / 1.2s）、学生机01 t-a2（/2.0s）、学生机02 t-a3（/0.7s） |
| P2 | 教室 B 接入 | 投影 t-b1（239.10.1.10 / 1.4s）、学生机01 t-b2（/2.6s） |
| P3 | 录播教室 | 主播机 t-c1（239.10.1.11 / 0.9s）、观摩终端 t-c2（/1.7s） |
| P4 | 教务办公区 | 值班终端 t-d1（239.10.1.10 / 1.1s，P4 唯一成员） |

## 5. HTTP API

所有写接口返回 `{"ok": true, "snapshot": <完整状态>}`（个别动作额外返回 `round`/`frame`/`scenario`）；
业务校验失败返回 HTTP 400 与 `{"ok": false, "error": "..."}`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 演练网页 |
| GET | `/api/health` | 健康检查 |
| GET | `/api/state` | 完整快照（时钟、参数、拓扑、轮次、事件、帧、统计） |
| POST | `/api/config` | `{"response_window":3,"stop_deadline":8}` |
| POST | `/api/terminals/<id>/join` / `leave` | 终端入组 / 离组 |
| POST | `/api/terminals/<id>/delay` | `{"delay":1.5}` 修改应答延时 |
| POST | `/api/clock/advance` | `{"seconds":1}` 推进虚拟时钟并处理到期事件 |
| POST | `/api/clock/next` | 推进到最近一个定时事件 |
| POST | `/api/clock/reset` | 恢复初始样例 |
| POST | `/api/frame` | `{"group_id":"g-main"}` 发一帧并返回端口投递结果 |
| POST | `/api/scenario/<name>` | 执行内置剧本（见上表 id） |

快速 curl 示例：

```bash
curl -s localhost:5000/api/clock/reset -X POST
curl -s localhost:5000/api/terminals/t-a1/leave -X POST
curl -s localhost:5000/api/clock/advance -X POST -H 'Content-Type: application/json' -d '{"seconds":1}'
curl -s localhost:5000/api/frame -X POST -H 'Content-Type: application/json' -d '{"group_id":"g-main"}'
```

## 6. 目录结构

```
/workspace
├── Dockerfile              # python:3.12-slim + gunicorn 单 worker
├── docker-compose.yml      # 5000:5000 + healthcheck
├── requirements.txt        # Flask 3.1.3 / gunicorn 27.0.1（本机实测版本）
├── run.py                  # 本地 python run.py 入口
├── app/
│   ├── __init__.py         # create_app 工厂（Flask 延迟导入，引擎可独立测试）
│   ├── engine.py           # 纯 Python 演练引擎：状态机 + 虚拟时钟 + 事件堆 + 剧本
│   ├── routes.py          # Flask 蓝图 / JSON API / 页面
│   └── wsgi.py             # gunicorn 入口 app.wsgi:app
├── templates/index.html    # 单页界面
├── static/css/style.css    # 控制台风格样式（响应式）
├── static/js/app.js        # 原生 JS：渲染、轮询动作、自动推进、过滤、弹窗
├── scripts/
│   ├── e2e_check.py        # 对运行中服务的 17 项标准库端到端核验
│   └── selftest.sh         # 单元 + API + JS 语法 + 可选活体核验
└── tests/
    ├── test_engine.py      # 19 个引擎用例（状态机/边界/并发/5 剧本）
    └── test_api.py         # 5 个 Flask 测试客户端用例（无 Flask 时自动跳过）
```

## 7. 设计说明与简化取舍

- 这是**教学演练模型**，不是真实 IGMP 协议栈：没有构造/解析 IGMP 报文，也没有实现
  健壮性变量里的多次组特定查询（MQR / 多轮 Query）。题目把核对抽象为
  “首离触发一轮查询 + 一个应答窗口 + 一个自首离起算的停转时限”，本实现严格按此语义，
  并在 README/页面规则中写明。每个核对轮次对应一次查询记录；同轮后续离组不重复开轮、
  不重置计时。
- 时钟为**虚拟时钟**，完全由网页/API 推进，保证演练可暂停、可复盘、可确定性测试；
  「自动推进」只是前端按固定步长周期性调用 advance。
- 状态保存在单进程内存（无数据库），`docker compose up` 即得全新演练环境；
  gunicorn 固定 1 worker + 线程，引擎内 RLock 保护。若未来要多副本/多 worker，
  需把引擎状态外置（Redis/DB）或改为单 worker 进程内事件循环。
- 前端无任何 CDN/构建依赖，离线容器内可直接运行。

## 8. 实测结果（本环境实际执行）

环境：Linux x86_64，Python 3.11.2（系统）+ 临时 venv（Flask 3.1.3、gunicorn 27.0.1），
Node v22.23.4；沙箱内**无 docker  CLI / 守护进程、无浏览器**。

1. **自动化测试**：`/tmp/drill-venv/bin/python -m unittest discover -s tests`
   → `Ran 24 tests ... OK`（19 个引擎用例 + 5 个 Flask API 用例，全部通过）。
   覆盖：同端口他机回报保流、全员离组 T+8 准点停转、T+2 后续离组仍锚定 T+0+D=6、
   核对期入组保留、停转后入组立即恢复、超窗迟到回报无效、参数校验、重复动作、
   时钟跳到下一事件、帧的端口/组覆盖、5 个剧本、6 线程混合操作不损坏状态且快照可 JSON 序列化。
   系统 Python（无 Flask）下 `python3 -m unittest discover -s tests` →
   19 个引擎用例通过，5 个 API 用例按设计 skip。
2. **容器入口等价验证**：用 Dockerfile 中完全相同的命令
   `gunicorn -w 1 -k gthread --threads 8 --bind 127.0.0.1:5000 app.wsgi:app` 启动成功，
   `GET /api/health` 返回 `{"ok":true,...}`，`GET /` 200（9.5KB），
   CSS/JS 静态资源 200（28KB / 27KB）。
3. **活体端到端**：`python3 scripts/e2e_check.py http://127.0.0.1:5000`
   → `共 17 项核验，失败 0 项。全部端到端核验通过 ✅`。
   其中实测剧本 B 快照：`R001 stopped/no_report，start=query=0.0s(08:00:00.0)，
   response_deadline=3.0，stop_at=stop_t=8.0s(08:00:08.0)，leave_count=3`，
   两份回报均为 `accepted=False / terminal-left`，停转后帧 `2/3` 相关端口送达、P1=stopped。
4. **前端 DOM 交互冒烟**：用 jsdom 24 加载真实服务页面并模拟点击
   （重置、非法参数、离组、推进、发帧、过滤、自动推进、剧本弹窗、改延时），
   驱动脚本断言 **30/30 通过，页面控制台零错误**；过程中发现并修复了一个真实样式类名
   不匹配（送达卡片 `delivery delivered` 与 CSS `.delivery.ok` 不一致，已统一为 `ok`）
   以及 `<dialog>` 关闭 API 的兼容兜底。`node --check static/js/app.js` 通过。
5. **交付文件校验**：`docker-compose.yml` 通过 YAML 解析且服务/端口/健康检查字段正确；
   `Dockerfile` 的 CMD 数组通过 JSON 解析；所有 Python 文件 `py_compile` 通过。

## 9. 余项与已知限制

- **未实际执行 `docker compose build/up`**：当前沙箱没有 docker 命令与守护进程，
  也无 root 安装；Dockerfile / compose 已按标准写法编写并做了语法/入口等价验证，
  但镜像构建（拉取 `python:3.12-slim`、PyPI 安装）需在有 Docker 的环境执行一次确认。
- **未做真实浏览器截图/视觉回归**：沙箱无 Chromium/Firefox 与系统图形库；
  前端已通过 jsdom 行为级冒烟与语法检查，视觉效果建议在浏览器中过一遍
  （重点看窄屏响应式与时间轴标记）。
- 演练模型对真实 IGMP 做了教学化简化（单轮单查询、无报文编解码、无多查询/健壮性参数、
  无真正的网络组播数据流）；如需更贴近协议，可在 `engine.py` 的轮次模型上扩展
  多查询次数、MRD/MRQ 定时器与 IGMP 报文视图。
- 状态仅存内存，重启容器即重置（演练场景这是期望行为）；无鉴权（本地教学工具）。
