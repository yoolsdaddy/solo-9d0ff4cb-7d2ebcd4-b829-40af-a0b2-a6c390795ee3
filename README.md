# 教室直播 IPv4 组播 · 离组 + 硬件写表演练台（Flask + Docker Compose）

教室直播走 IPv4 组播。目标场景：**一台接收机从交换机某端口退出时，同一端口后面的其他接收机必须继续收看**。
本项目用 Flask 实现一个可交互的“离组核对”演练台：网页可设置**应答时长 W** 与**停转时限 D**，
让 8 台样例终端入组 / 离组、推进虚拟时钟；交换机按端口处理通知、发查询、收集延时回报，
并在无人回报时按“本轮首条离组 + D”停流；停转后入组立即恢复。还可以发送样例直播帧，
直观看到每一帧送达哪些端口，并随时查看查询时刻与停转时刻。

在此基础上新增**硬件写表演练**（针对“硬件表更新滞后，网管要核对主课堂直播实际送到了哪些端口”）：
- 软件维护**当前转发名单**（按离组核对状态机实时计算），交换机硬件维护**已装名单**（最近一笔成功写表的镜像）；
- 入组恢复 / 离组核对停转导致当前名单变化时，自动发起一笔**全量硬件写表**，写表耗时 **H（可设置，默认 2s）**，
  沿用同一个虚拟时钟推进；写表在途期间端口再变会被记录，旧笔按发起时快照写完后自动补发追平；
- 可**指定下一笔写表失败**（一次性故障注入），失败后硬件表保持旧名单，可在网页上**重试**（写当前最新名单）；
- 数据面路径策略严格按题目约定：**已装名单 = 当前名单且无在途写表 → 每端口这一份走硬件；
  写表在途 / 失败 / 已装过时 → 走软件按当前名单兜底**；当前名单装好的那一刻记录为
  **恢复硬件转发时刻**。每帧只向当时应转发的端口各送一份，网页逐端口显示路径（硬件 / 软件）、
  写表结果与恢复时刻，时间线新增“硬件写表”过滤类别。
- 新增一键剧本 **F（写表途中端口再变）** 与 **G（写表失败 + 重试）**，并配套 15 个引擎用例、
  5 个 HTTP 用例、21 项新增活体核验与 32 项 jsdom 交互冒烟。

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

> 本仓库开发/自测环境没有 Docker CLI 与守护进程（无 socket、非 root），因此镜像未在本机实际构建；
> 但容器使用的启动命令 `gunicorn -w 1 -k gthread --threads 8 ... app.wsgi:app`
> 已在本机用同版本 gunicorn 27.0.1（Python 3.11 + Flask 3.1.3）原样启动，
> 并通过 44 项 unittest、38 项活体核验与 32 项 jsdom 页面冒烟，详见第 8 节。
> 在有 Docker 的机器上 `docker compose up --build` 后，直接打开演练页，
> 点左列「场景 F / G」即可演示硬件写表滞后、途中端口再变、失败与重试。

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

> 本环境实测时系统 Python 3.11 没有 pip/Flask，遂用 `get-pip.py` 引导 pip 后
> `pip install --target /tmp/drill-pkgs Flask==3.1.3 gunicorn==27.0.1 pyyaml`，
> 再以 `PYTHONPATH=/tmp/drill-pkgs` 运行全部测试与 gunicorn（与 Dockerfile 同一启动命令）。

可选的前端 DOM 行为冒烟（需要 jsdom，不进入项目依赖）：

```bash
mkdir -p /tmp/jsdom-env && cd /tmp/jsdom-env && npm install jsdom@24
# 先按第 1 节启动服务（或用等价 gunicorn 命令），然后：
NODE_PATH=/tmp/jsdom-env/node_modules node scripts/jsdom_smoke.js http://127.0.0.1:5000
# 脚本会先 POST /api/clock/reset 再加载真实页面，驱动 H 配置 / 故障注入 /
# 离组推进 / 写表失败 / 重试 / 剧本 F / 过滤，共 32 项断言并检查控制台错误。
```

## 3. 网页操作指南

页面分两列、七个区块（右侧第 4 块帧投递下方为新增的硬件写表演练卡）：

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
   ✕ 已停转（含原因与停转时刻）、– 该端口无此组终端；每张送达卡右上角有路径徽标
   **⚙ 硬件**（青绿）或 **⇄ 软件**（琥珀），并附一段路径原因（点名在途/失败的写表笔号与预计完成时刻）；
   帧摘要给出 `硬件 ×N / 软件 ×M`，下方保留最近 8 帧（含 HW/SW 计数）可回看。
   投递集合始终等于“当时应转发端口”，每端口 `copy_count=1`，不会因双平面产生重复副本。
5. **硬件写表演练卡（位于帧投递卡正下方，`HW` 徽标）**，自上而下：
   - **策略条**：硬件走已装名单、软件兜底当前名单、失败可重试三条规则；
   - **写表耗时 H** 输入（0.2–30s，默认 2s）+「应用耗时」（只对之后新建的写表生效），
     以及「⚡ 指定下一笔写表失败」开关（武装后红色呼吸高亮，下一笔**完成**的写表判失败并一次性自动解除）；
   - **同步横幅**：`已同步·硬件转发`（绿）/ `写表 Wxxxx 进行中`（琥珀，含目标版本、表项数、
     预计完成时刻与按虚拟时钟计算的进度条）/ `写表失败·软件兜底`（红，含错误与重试入口）/ `已装过时`（灰）；
   - **两份名单对照**：软件当前名单（带 vN 版本）与硬件已装名单逐键 chips，
     缺失项标琥珀、已装但应移除项标红删除线，下方列出“待写入 / 待移除”差异；
   - **恢复硬件转发时刻**：每次“过时→追平”显示 `T+Xs · 墙钟` 与累计恢复次数，未恢复时明确显示“尚未恢复”；
   - **写表结果记录**：每笔 W000x（含 W0000 初始基线）一行，展示第几次尝试、触发原因
     （停转 / 入组恢复 / 途中再变自动补发 / 重试）、发起与结果时刻、耗时、目标版本与表项数、
     `⚠ 途中再变 ×N`、失败原因，失败行内有「↻ 重试此笔」，卡头还有「↻ 重试最近失败笔」。
   - 端口卡片的每个组播徽标尾部也有 `HW` / `SW` 小标，可在拓扑上直接核对各端口当前承载路径。
6. **核对轮次 · 查询与停转时刻**：每一轮一张卡，高亮展示
   **首条离组 t0、查询时刻（=t0）、应答截止 t0+W、停转时限 t0+D、实际停转时刻、结论时刻**，
   并用时间轴标出应答窗口 / 等待段 / 各类事件标记；还列出每条离组通知与每份回报
   （有效 ✓ / 无效 ✕ 及原因）。
7. **事件时间线**：全量事件（入组、离组、同轮后续离组、查询、回报、窗口结束、继续送流、
   停转、恢复、**名单变更 / 写表开始 / 写表成功 / 写表失败 / 恢复硬件 / 故障注入**、发帧、参数、系统），
   可按「入/离组、查询/应答、结论/停转/恢复、**硬件写表**、直播帧」过滤，
   每条都带仿真秒与墙钟时刻。

左列底部提供 **7 个一键场景剧本**（自动重置→操作→推进→发帧，并弹出逐步执行记录）：

| 剧本 | 验证的关键路径 |
| --- | --- |
| A 同端口他机延时回报，继续看 | P1 投影离组，学生机 0.7s/2.0s 回报，0.7s 即核对通过，帧仍到 P1 |
| B 同端口全部离组，超时停转 | P1 三台同刻离组共用 t0=0，回报均因已离组无效，T+8.0s 准点停 P1 |
| C 核对期间新入组，立即保留 | P2 投影离组后 0.5s 重新入组，轮次以 `join` 结束，不触发停转 |
| D 停转后入组，立即恢复 | P4 唯一终端离组→T+8 停转→入组→不推进时钟即恢复，帧立即送达 |
| E 应答时长过短，迟到回报无效 | W=1s、D=5s、终端延时 2.6s；回报超窗被判无效，T+5s 停 P2 |
| **F 硬件写表滞后 · 途中端口再变** | H=2s：P4 T+8 停转→W0001@T+10；T+9 写表途中 P4 再入组（标记 mid_changes）；W0001 按旧 3 条快照成功后自动补发 W0002；T+12 当前 4 条装好，恢复硬件；全程每帧每端口一份，路径 SW→HW |
| **G 写表失败注入 · 失败后重试** | H=1s 且武装下一笔失败：P4 T+8 停转→W0001 于 T+9 落 failed、旧表不变、帧走软件；重试生成 W0002（第 2 次尝试，写当前 3 条名单），T+10 成功并记录恢复硬件时刻；末帧 P1/P2 全硬件 |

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

### 4.1 硬件写表与双平面路径选择（本次新增）

键仍是 `(端口, 组播组)`；**软件当前名单** `desired` = 所有 `tracked 且 forwarding=True` 的键
（初始为 P1/P2/P4 的 `239.10.1.10` 与 P3 的 `239.10.1.11`，共 4 条）。
**硬件已装名单** `installed` 是最近一笔成功写表装入的全量镜像，重置时由基线笔 `W0000`
在 T+0 预装为同一份名单。

```
当前名单 desired 因停转(False) / 入组恢复(True) 变化
   │  hw_desired_version += 1，记 hw_change（列出新增/移除键）
   ▼
写表器单飞（同一时刻至多一笔 hw_write_done 定时器）
   ├─ 空闲：创建 W000x（reason=stop/restore），捕获 target_version + target_keys 快照，
   │        finish_at = now + H（H=config.hw_write_duration，默认 2s，范围 0.2–30）
   └─ 在途：不新建笔，只在该笔上 mid_changes += 1、记录变化键（“写表途中端口再变”）
   │
   ▼ 虚拟时钟推进到 finish_at（_on_hw_write_done）
   ├─ fail_next 武装中（一次性）：本笔 status=failed，记错误；installed 不变；
   │        武装自动解除；等待 POST /api/hw/retry（或网页「重试此笔」）
   │        └─ 重试创建新笔（attempt+1，retried_from=旧笔，目标=【当前】名单，耗时取当前 H）
   └─ 成功：installed ← 该笔 target_keys，installed_version ← target_version
        ├─ installed == desired：hw_converged=True，记录 hw_last_resume_t
        │     （= 本笔完成时刻）并产生 hw_resume 事件（“恢复硬件转发时刻”）
        └─ installed != desired（旧快照落后于途中的新变化）：自动创建 reason=catchup
              的下一笔，继续追到当前名单（无需人工干预）
```

帧路径决策（`send_frame` 内，对每个“当前应转发”的端口键）：

```
hardware_path_enabled = (无在途写表) 且 (installed 集合 == desired 集合)
对每个 delivered 端口：path = "hardware" if hardware_path_enabled else "software"
```

- 投递集合与旧版完全一致：只含 `state=delivered`（当前名单内）的端口；停转端口 `stopped`、
  无拓扑端口 `absent`，都**不产生副本**；每个送达端口 `copy_count=1`。
- 因此任何一帧都满足“只向当时应转发的端口各送一份”；路径可能在不同帧之间随写表完成而切换
  （演示中典型序列：`SW×2/3 →（写表成功追平）→ HW×2/3`；失败重试期间持续 `SW`）。
- 采用**整表世代同步**口径：只要当前名单的写表尚未成功落地（在途 / 失败 / 旧快照补发中），
  本帧所有应转发端口的这一份都由软件兜底；只有当前名单整表装好后才整体恢复硬件。
  名单逐键差异仍在 HW 面板完整列出，便于网管核对“硬件实际装了什么”。
- 写表定时器与 IGMP 定时器共用同一最小堆与 `_Timer.seq` 排序，同刻按入堆顺序处理；
  写表完成回调内可能级联压入 catch-up 定时器，`advance` 的 while 循环会在同一目标时刻窗口内继续处理。
- `reset()` 会清空全部写表记录并重建 `W0000` 基线、解除故障武装、时钟归零；剧本 F/G 内部先 reset 再编排。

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
| GET | `/api/state` | 完整快照（时钟、参数、拓扑、轮次、事件、帧、统计、**`hw` 硬件写表块**） |
| POST | `/api/config` | `{"response_window":3,"stop_deadline":8,"hw_write_duration":2}`（三项均可选，H 范围 0.2–30） |
| POST | `/api/terminals/<id>/join` / `leave` | 终端入组 / 离组（停转后入组会自动触发恢复写表） |
| POST | `/api/terminals/<id>/delay` | `{"delay":1.5}` 修改应答延时 |
| POST | `/api/clock/advance` | `{"seconds":1}` 推进虚拟时钟并处理到期事件（含写表完成） |
| POST | `/api/clock/next` | 推进到最近一个定时事件 |
| POST | `/api/clock/reset` | 恢复初始样例（含硬件表 W0000 基线、清写表/故障状态） |
| POST | `/api/frame` | `{"group_id":"g-main"}` 发一帧并返回端口投递结果（每端口含 `path`/`path_reason`/`copy_count`，帧级含 `data_path`/`path_summary`） |
| POST | `/api/hw/fail-arm` | `{"armed":true}` 打开/关闭“下一笔写表失败”一次性注入 |
| POST | `/api/hw/retry` | `{"write_id":"W0001"}` 重试指定失败笔；body 为 `{}` 时重试最近失败笔；在途/已同步/重复重试返回 400 |
| POST | `/api/scenario/<name>` | 执行内置剧本（A–G，见上表 id） |

`GET /api/state` 的 `hw` 块关键字段：`duration / fail_armed / desired_version / installed_version /
synced / desired_keys / installed_keys / pending_keys / stale_keys / active_write / writes（最新在前） /
last_resume_t / last_resume_clock / resume_count / write_started / write_success / write_failed / retry_count`。
每笔 write 记录：`id(W000x) / attempt / reason(baseline|stop|restore|catchup|retry) / reason_text /
created_t / finish_at / target_version / target_keys / target_count / status(pending|success|failed) /
result_t / fail_injected / error / mid_changes / mid_change_keys / retried_from`。

快速 curl 示例：

```bash
curl -s localhost:5000/api/clock/reset -X POST
curl -s localhost:5000/api/terminals/t-a1/leave -X POST
curl -s localhost:5000/api/clock/advance -X POST -H 'Content-Type: application/json' -d '{"seconds":1}'
curl -s localhost:5000/api/frame -X POST -H 'Content-Type: application/json' -d '{"group_id":"g-main"}'
```

硬件写表演练的最短 curl 链路（H=1s + 注入失败 + 重试）：

```bash
curl -s localhost:5000/api/clock/reset -X POST
curl -s localhost:5000/api/config -X POST -H 'Content-Type: application/json' \
  -d '{"response_window":3,"stop_deadline":8,"hw_write_duration":1}'
curl -s localhost:5000/api/hw/fail-arm -X POST -H 'Content-Type: application/json' -d '{"armed":true}'
curl -s localhost:5000/api/terminals/t-d1/leave -X POST
curl -s localhost:5000/api/clock/advance -X POST -H 'Content-Type: application/json' -d '{"seconds":8}'
curl -s localhost:5000/api/frame -X POST -H 'Content-Type: application/json' -d '{"group_id":"g-main"}' \
  | python3 -c 'import sys,json; f=json.load(sys.stdin)["frame"]; print(f["path_summary"], [(d["port_id"],d["path"]) for d in f["deliveries"] if d["delivered"]])'
curl -s localhost:5000/api/clock/advance -X POST -H 'Content-Type: application/json' -d '{"seconds":1}' \
  | python3 -c 'import sys,json; hw=json.load(sys.stdin)["snapshot"]["hw"]; print([(w["id"],w["status"]) for w in hw["writes"]][:3])'
curl -s localhost:5000/api/hw/retry -X POST -H 'Content-Type: application/json' -d '{"write_id":"W0001"}'
curl -s localhost:5000/api/clock/advance -X POST -H 'Content-Type: application/json' -d '{"seconds":1}' \
  | python3 -c 'import sys,json; hw=json.load(sys.stdin)["snapshot"]["hw"]; print(hw["synced"], hw["last_resume_t"])'
```

预期依次看到：在途帧 `{'hardware': 0, 'software': 2}`（P1/P2）；W0001 `failed`；
重试生成 W0002；推进后 `synced=True, last_resume_t=10.0`。

## 6. 目录结构

```
/workspace
├── Dockerfile              # python:3.12-slim + gunicorn 单 worker
├── docker-compose.yml      # 5000:5000 + healthcheck
├── requirements.txt        # Flask 3.1.3 / gunicorn 27.0.1（本机实测版本）
├── run.py                  # 本地 python run.py 入口
├── app/
│   ├── __init__.py         # create_app 工厂（Flask 延迟导入，引擎可独立测试）
│   ├── engine.py           # 纯 Python 演练引擎：核对状态机 + 虚拟时钟 + 事件堆 + 硬件写表双平面 + 7 剧本
│   ├── routes.py          # Flask 蓝图 / JSON API / 页面（含 /api/hw/fail-arm、/api/hw/retry）
│   └── wsgi.py             # gunicorn 入口 app.wsgi:app
├── templates/index.html    # 单页界面（含硬件写表演练卡、硬件写表过滤）
├── static/css/style.css    # 控制台风格样式（响应式 + HW 面板/路径徽标/进度条）
├── static/js/app.js        # 原生 JS：渲染、轮询动作、自动推进、过滤、弹窗、HW 面板与重试
├── scripts/
│   ├── e2e_check.py        # 对运行中服务的 38 项标准库端到端核验（含 21 项 HW）
│   ├── jsdom_smoke.js      # 可选 jsdom 真实页面交互冒烟（32 项断言，需自行 npm i jsdom）
│   └── selftest.sh         # 单元 + API + JS 语法 + 可选活体核验
└── tests/
    ├── test_engine.py      # 19 个原引擎用例（状态机/边界/并发/5 剧本）
    ├── test_hw_table.py    # 15 个硬件写表用例（含“途中再变”“失败重试”两条指定自测）
    └── test_api.py         # 10 个 Flask 测试客户端用例（5 原流程 + 5 HW API；无 Flask 自动跳过）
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
- **硬件写表是教学化的“整表世代”模型**：一笔写表对应一次全量名单镜像下发（而非逐表项寄存器写），
  写表耗时由虚拟时钟调度；写表器单飞 + “在途变更只标记、完成后自动补发”的语义，
  精确覆盖题目要求的“写表途中端口再变”。路径策略按题目原话实现为**整表同步口径**：
  只要当前名单的写表尚未成功落地，所有应转发端口的这一份都走软件；追平后才恢复硬件。
  真实交换机的表项可逐键独立下发、ASIC 与 CPU 路径可按流/按端口混合，本模型用 `hw` 块的
  `pending_keys/stale_keys` 逐键差异与每端口 `path` 字段保留了这层可观测性，便于后续细化为逐键写表。

## 8. 实测结果（本环境实际执行，含本次硬件写表改动）

环境：Linux x86_64（内核 6.8），Python 3.11.2（系统自带， initially 无 pip / venv / Flask），
Node v22.23.4 + npm 10.9.9；沙箱内**无 docker CLI、无 `/var/run/docker.sock`、无容器守护进程**，
当前用户 uid=1001 且无 sudo。联网 PyPI 可用，故用 `get-pip.py`（`HOME=/tmp/piphome`）引导 pip，
再 `pip install --target /tmp/drill-pkgs Flask==3.1.3 gunicorn==27.0.1 pyyaml`，
jsdom 24.1.3 装在 `/tmp/jsdom-env`（仅前端冒烟用）。

改动前基线：`python3 -m unittest discover -s tests` → `Ran 24 tests ... OK (skipped=5)`，
`PYTHONPATH=/tmp/drill-pkgs ...` → 24/24 OK，`node --check static/js/app.js` 通过。
改动后原有 24 个用例**未改断言即全部继续通过**（仅帧快照新增字段、config 新增键，向后兼容）。

1. **自动化测试（交付前全量核对）**
   - `PYTHONPATH=/tmp/drill-pkgs python3 -m unittest discover -s tests`
     → **`Ran 44 tests ... OK`**：`test_engine.py` 19 + `test_hw_table.py` 15（新增）
     + `test_api.py` 10（原 5 + 新增 HW API 5），全部通过。
   - 系统 Python（无 Flask）`python3 -m unittest discover -s tests`
     → **`Ran 44 tests ... OK (skipped=10)`**：34 个纯引擎用例（含 15 个 HW）全过，
     10 个 Flask 用例按设计 skip。
   - 新增 `tests/test_hw_table.py` 明确覆盖题目点名的两条自测：
     - **写表途中端口再变** `test_port_rejoins_while_write_in_flight_then_catchup_converges`：
       H=2s，T+8 P4 停转 → W0001（3 条目标，T+10 完成）；T+9 P4 重新入组，
       断言在途笔 `mid_changes=1 / mid_change_keys=['p4|g-main']` 且不产生并发新笔；
       T+9 帧 P1/P2/P4 三份全 `software`、`copy_count` 合计 3；T+10 W0001 按旧快照成功
       （已装=3 条）后自动补发 W0002(`catchup`, v2/4 条, T+12)；T+12 W0002 成功，
       `last_resume_t=12.0 / 08:00:12.0 / resume_count=1`；末帧 `hardware×3` 且总份数=3。
       另有 `test_two_changes_during_one_write_are_both_recorded` 验证同一笔在途经历
       “停转→恢复→再停转”两次变化时 `mid_changes=2`。
     - **写表失败重试** `test_armed_next_write_fails_then_retry_succeeds`：H=1s 且武装注入；
       T+9 W0001 到期落 `failed/fail_injected=True`、武装一次性解除、已装名单保持 4 条旧镜像；
       失败帧 P1/P2 走软件且 `path_reason` 点名 W0001；`retry_hw_write("W0001")` 生成
       W0002（`attempt=2, retried_from=W0001`，目标为当前 3 条）；T+10 W0002 成功，
       恢复时刻 T+10，末帧 `hardware×2`。另覆盖注入一次性、取消武装、在途/无失败/重复重试/
       同步后重试等 400 分支（`test_retry_validation`、`test_failure_arm_is_one_shot`、
       `test_disarm_cancels_injection`、`test_retry_latest_failed_without_id`）。
   - 其余 HW 用例覆盖：初始 W0000 基线与全硬件路径、H 参数范围校验且只影响新笔、
     停转写表滞后→追平恢复的完整时刻、每帧每端口一份不变量、核对期名单不变但写表脏时走软件、
     剧本 F/G 编排结果、7 剧本混跑后快照可 JSON 序列化。
2. **与容器完全相同的入口等价验证**：用 Dockerfile CMD 原样命令
   `PYTHONPATH=/tmp/drill-pkgs /tmp/drill-pkgs/bin/gunicorn -w 1 -k gthread --threads 8
   -b 127.0.0.1:5000 app.wsgi:app` 后台启动成功；
   `GET /api/health` → `{"ok":true,"service":"multicast-leave-drill",...}`；
   `GET /` → 200；`/static/js/app.js` → 200（41,556 B）；`/static/css/style.css` → 200（40,402 B）。
3. **活体端到端核验（对运行中的 gunicorn）**：
   `python3 scripts/e2e_check.py http://127.0.0.1:5000`
   → **`共 38 项核验，失败 0 项。全部端到端核验通过 ✅`**（原 17 项离组流程全部保留通过，
   新增 21 项 HW 核验）。HTTP 实测关键时序：H=0.5 失败链 W0001@T+8.5 失败 → 重试 W0002@T+9.5
   成功 → `last_resume_t=9.5`、恢复后 `path_summary={hardware:2}`；
   途中再变链 H=1：T+8 停转 W0001@9、T+8.5 入组（`mid_changes=1`）、T+9 旧笔成功并补发
   W0002@10、T+10 追平 `last_resume_t=10.0`、末帧 `hardware×3` 且 `copy_count` 合计 3；
   剧本 F 返回 `last_resume_t=12.0`、剧本 G 返回 W0001 failed / W0002 success 且 `last_resume_t=10.0`；
   首页 HTML 含 `硬件写表演练 / hwWriteLog / data-filter="hardware" / api/hw/retry`。
4. **一键自测脚本**：`PYTHONPATH=/tmp/drill-pkgs BASE_URL=http://127.0.0.1:5000 bash scripts/selftest.sh`
   → `[1/3] Ran 44 tests ... OK`；`[2/3] static/js/app.js 语法 OK`；
   `[3/3] 共 38 项核验，失败 0 项`。
5. **真实页面 DOM 交互冒烟（jsdom 24 加载运行中的服务页面，驱动真实 fetch）**：
   `NODE_PATH=/tmp/jsdom-env/node_modules node scripts/jsdom_smoke.js http://127.0.0.1:5000`
   → **`jsdom 冒烟：32 项断言，失败 0 项。jsdom DOM 交互冒烟全部通过 ✅`**，
   页面运行期间 **零 jsdomError / 零 console.error**。覆盖：首屏 HW 面板（4+4 chips、W0000、
   HW 小标、7 个剧本按钮）→ 应用 H=0.5 → 武装注入（按钮 `is-armed`）→ P4 离组 → 步长 8 推进
   （在途横幅/进度条/W0001）→ 发帧出现 2 个 `软件` 徽标且 P4 stopped 无徽标 → +1s W0001
   失败行+重试按钮+失败横幅+“尚未恢复” → 失败后帧路径说明点名 W0001 → 点行内重试生成 W0002
   第 2 次 → +1s 同步、恢复行 `T+9.5s`、帧变 `硬件 ×2`、端口 SW 小标消失 → 剧本 F 弹窗 11 步、
   关闭后恢复行 `T+12.0s`、末帧 `硬件 ×3` → “硬件写表”过滤只显示 6 类 HW 标签事件 → 切回全部行数增加。
6. **交付文件与打包核对**：所有 Python 文件 `py_compile` 通过（含新增测试与脚本）；
   `docker-compose.yml` 通过 PyYAML 解析且 `5000:5000`、build context、healthcheck/retries 字段正确；
   `Dockerfile` 的 CMD 数组通过 JSON 解析，仍为单 worker gthread 8 线程 + `app.wsgi:app`；
   `node --check` 对 `static/js/app.js` 与 `scripts/jsdom_smoke.js` 均通过。
   本次改动文件：`app/engine.py`、`app/routes.py`、`templates/index.html`、
   `static/js/app.js`、`static/css/style.css`、`scripts/e2e_check.py`、`tests/test_api.py`、
   `README.md`；新增 `tests/test_hw_table.py`、`scripts/jsdom_smoke.js`。

## 9. 余项与已知限制

- **本沙箱仍未实际执行 `docker compose build/up`**：环境中没有 docker CLI、守护进程与
  `/var/run/docker.sock`，且非 root、无 sudo，无法安装/启动 Docker。已用 Dockerfile 中
  **完全相同的 gunicorn 命令**在本机 Python 3.11 + Flask 3.1.3 + gunicorn 27.0.1 下启动并完成
  全部 API/活体/ DOM 核验，compose 与 Dockerfile 也做了 YAML/JSON 静态校验；
  但镜像构建（拉 `python:3.12-slim`、PyPI 安装）与 `docker compose up` 的端到端演示
  需在有 Docker 的环境按第 1 节执行一次（预期浏览器打开 http://localhost:5000 ，
  左侧点「场景 F/G」或按第 3 节手动操作即可演示）。
- **未做真实浏览器截图/视觉回归**：沙箱无 Chromium/Firefox；前端已通过 jsdom 32 项行为冒烟
  与 `node --check`，视觉细节（HW 面板在窄屏的名单对照单列化、进度条、徽标换行、时间线新标签）
  建议在真实浏览器里过一遍。
- **硬件写表为教学化模型**：一笔写表 = 一次全量名单镜像下发（带统一 H 耗时），路径策略采用
  “整表世代同步、未追平整表走软件”的保守口径；未建模逐表项独立写、ASIC/CPU 混合转发、
  写表队列串行化与真实设备 NACK/超时细节。`hw` 快照保留了逐键 `pending/stale` 差异与每端口
  `path`，如需更贴近真机可把 `_hw_create_write` 扩展为按差异键分批写并允许每键独立恢复时刻。
- 演练模型对真实 IGMP 仍做了教学化简化（单轮单查询、无报文编解码、无多查询/健壮性参数、
  无真正的网络组播数据流）；如需更贴近协议，可在 `engine.py` 的轮次模型上扩展
  多查询次数、MRD/MRQ 定时器与 IGMP 报文视图。
- `scripts/jsdom_smoke.js` 依赖的 jsdom 不在 `requirements.txt` / 镜像内（仅开发期可选冒烟），
  缺失时脚本会打印安装指引并以退出码 3 结束，不影响 `selftest.sh` 与容器运行。
- 状态仅存内存，重启容器即重置（演练场景这是期望行为）；无鉴权（本地教学工具）；
  必须保持 gunicorn 单 worker（compose 已固定 `-w 1`），引擎用 RLock 保护线程安全。
