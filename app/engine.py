"""教室 IPv4 组播 · 离组演练引擎。

本模块与 Web 框架解耦，只负责维护演练状态与虚拟时钟推进，便于直接做单元测试。

语义模型（严格对应题目约定）
----------------------------
* 课堂直播走 IPv4 组播（示例地址 239.10.1.10 / 239.10.1.11）。
* 一台组播交换机按 **端口** 接收入组 / 离组通知；终端挂在某个端口下。
* 每个 ``(端口, 组播组)`` 同时只允许存在一个“核对轮次”：

  1. 本轮首条离组通知到达时刻记为 ``t0``（本轮起点），交换机**立即发查询**，
     查询时刻即 ``t0``，并记录在案。
  2. 查询发给该端口下**仍在组内**的样例终端；每个终端按自己的 ``answer_delay``
     延时后产生一条回报事件（由虚拟时钟驱动）。
  3. 应答窗口长度为网页设置的 ``response_window``（应答时长 W）。
  4. 窗口内出现有效成员回报，**或**核对期间出现新入组通知 -> 端口继续送流，
     本轮核对以 ``kept`` 结束。
  5. 到 ``t0 + stop_deadline``（停转时限 D，自**本轮首条离组**起算）仍无有效
     回报 -> 交换机在该时刻停止向该端口送流（状态 ``stopped``）。
  6. 同一轮内的后续离组只追加通知记录，**不重置**起点与两个时限。
  7. 停转之后收到入组通知 -> 立即恢复转发（``restore``），无需推进时钟。
* “发送一帧样例直播数据”是即时动作：按当前各端口转发状态计算投递端口清单。

时钟是虚拟秒，由 API / 网页显式推进；引擎内部用最小堆调度
``report / window_end / stop_check / hw_write_done`` 四类定时事件。

硬件写表子系统（名单双平面）
----------------------------
* **软件当前名单（desired list）**：状态机算出的、此刻应当转发的
  ``(端口, 组播组)`` 集合；入组恢复 / 核对停转会改变它。
* **硬件已装名单（installed table）**：硬件表中最近一笔**成功**写表装入的
  名单镜像；写表耗时为 ``hw_write_duration``（H 秒），沿用同一虚拟时钟堆
  调度 ``hw_write_done`` 事件。
* 名单变化且写表器空闲时，立即发起一笔全量名单写表（记录目标版本/快照、
  发起与预计完成时刻）；在途期间名单再变只标记“途中再变”，该笔仍按发起
  时快照写入，成功后若已装名单仍落后则自动补发下一笔（catch-up）。
* 可一次性指定“下一笔写表失败”：该笔完成时落为 failed，已装名单不变；
  之后可人工 retry，重试写当前最新名单。
* 每帧只向**当时应转发**的端口各送一份：已装名单 == 当前名单且无在途写表
  时该份走 ``hardware``；写表在途 / 失败 / 已装过时走 ``software`` 兜底。
  最近一次“过时 → 同步”的完成时刻记为硬件恢复转发时刻。
"""

from __future__ import annotations

import copy
import heapq
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

#: 虚拟时钟的墙钟基准：T+0 对应 08:00:00，方便把仿真时刻读成“上课时间”。
SIM_CLOCK_BASE_SECONDS = 8 * 3600

#: 事件日志上限（一次演练会话内保留最近若干条）。
MAX_EVENTS = 1200
MAX_FRAMES = 100


def format_clock(t: float) -> str:
    """把仿真秒格式化为 ``HH:MM:SS.d``（基准 08:00:00）。"""
    total = SIM_CLOCK_BASE_SECONDS + max(0.0, float(t))
    hour = int(total // 3600)
    minute = int((total % 3600) // 60)
    second = total % 60
    return f"{hour:02d}:{minute:02d}:{second:04.1f}"


def t_label(t: float) -> str:
    """把仿真秒格式化为 ``T+12.3s``。"""
    return f"T+{float(t):.1f}s"


class EngineError(ValueError):
    """业务校验错误，Web 层映射为 HTTP 400。"""


@dataclass
class Terminal:
    """一个样例接收终端。"""

    id: str
    name: str
    port_id: str
    group_id: str
    answer_delay: float = 1.5
    member: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "port_id": self.port_id,
            "group_id": self.group_id,
            "answer_delay": round(float(self.answer_delay), 2),
            "member": bool(self.member),
        }


@dataclass(order=True)
class _Timer:
    """堆上的定时事件；同刻按 seq 排序，保证回报先于超时判定。"""

    at: float
    seq: int
    kind: str = field(compare=False)
    payload: dict[str, Any] = field(default_factory=dict, compare=False)


# ---------------------------------------------------------------------------
# 初始拓扑与参数（样例数据）
# ---------------------------------------------------------------------------

GROUPS: list[dict[str, str]] = [
    {
        "id": "g-main",
        "addr": "239.10.1.10",
        "name": "主课堂直播",
        "channel": "高三数学 · 复习课",
        "color": "#4f46e5",
    },
    {
        "id": "g-seminar",
        "addr": "239.10.1.11",
        "name": "分组研讨直播",
        "channel": "研讨室 · 互动画面",
        "color": "#0891b2",
    },
]

PORTS: list[dict[str, str]] = [
    {"id": "p1", "name": "P1", "label": "教室 A 接入端口", "location": "教学楼 3F-A"},
    {"id": "p2", "name": "P2", "label": "教室 B 接入端口", "location": "教学楼 3F-B"},
    {"id": "p3", "name": "P3", "label": "录播教室端口", "location": "报告厅 1F"},
    {"id": "p4", "name": "P4", "label": "教务办公区端口", "location": "行政楼 2F"},
]

# (id, 名称, 端口, 组, 收到查询后的延时应答秒数)
DEFAULT_TERMINALS: list[tuple[str, str, str, str, float]] = [
    ("t-a1", "教室A · 投影终端", "p1", "g-main", 1.2),
    ("t-a2", "教室A · 学生机01", "p1", "g-main", 2.0),
    ("t-a3", "教室A · 学生机02", "p1", "g-main", 0.7),
    ("t-b1", "教室B · 投影终端", "p2", "g-main", 1.4),
    ("t-b2", "教室B · 学生机01", "p2", "g-main", 2.6),
    ("t-c1", "录播室 · 主播机", "p3", "g-seminar", 0.9),
    ("t-c2", "录播室 · 观摩终端", "p3", "g-seminar", 1.7),
    ("t-d1", "教务区 · 值班终端", "p4", "g-main", 1.1),
]

DEFAULT_CONFIG: dict[str, float] = {
    "response_window": 3.0,  # 应答时长 W（秒）
    "stop_deadline": 8.0,    # 停转时限 D（秒，自首轮首条离组起）
    "hw_write_duration": 2.0,  # 硬件写表耗时 H（秒，沿虚拟时钟推进）
}

LIMITS = {
    "response_window": (0.2, 60.0),
    "stop_deadline": (0.2, 120.0),
    "hw_write_duration": (0.2, 30.0),
    "answer_delay": (0.0, 30.0),
    "advance": (0.0, 3600.0),
}

#: 硬件写表记录最多保留条数（含初始基线一笔）。
MAX_HW_WRITES = 120

# 一键剧本：name -> (标题, 说明)
SCENARIOS: dict[str, dict[str, str]] = {
    "keep-after-leave": {
        "title": "场景 A · 同端口他机延时回报，继续看",
        "desc": "P1 下投影终端离组，另外两台学生机在应答窗口内先后回报，端口保持送流。",
    },
    "all-leave-stop": {
        "title": "场景 B · 同端口全部离组，超时停转",
        "desc": "P1 三台终端先后离组且无人有效回报，自首条离组起满停转时限后停流。",
    },
    "join-during-check": {
        "title": "场景 C · 核对期间新入组，立即保留",
        "desc": "P2 投影离组、查询已发出，核对窗口内该终端重新入组，本轮立即结束并继续送流。",
    },
    "restore-after-stop": {
        "title": "场景 D · 停转后入组，立即恢复",
        "desc": "P4 唯一终端离组并超时停转；随后收到入组通知，端口立即恢复投递。",
    },
    "late-report": {
        "title": "场景 E · 应答时长过短，迟到回报无效",
        "desc": "把应答时长设为 1s，学生机 2.6s 后的回报落在窗口外，端口仍按停转时限停流。",
    },
    "hw-lag-mid-change": {
        "title": "场景 F · 硬件写表滞后，写表途中端口再变",
        "desc": "P4 停转触发写表（H=2s）；写表在途时 P4 又入组，旧笔按旧名单写入后自动补发，"
                "帧先走软件兜底，T+12s 当前名单装好后恢复硬件转发。",
    },
    "hw-write-fail-retry": {
        "title": "场景 G · 指定下一笔写表失败，失败后重试",
        "desc": "注入下一笔写表失败：P4 停转后的写表在 T+9s 落为失败、硬件旧表不变，"
                "帧全程走软件；点击重试，新写表 T+10s 成功并恢复硬件转发。",
    },
}


class DrillEngine:
    """演练状态机。所有公开方法线程安全（gunicorn 多线程下使用）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    # ------------------------------------------------------------------ 重置
    def reset(self) -> dict[str, Any]:
        """恢复到初始样例环境：时钟归零、参数默认、终端全部入组、清空记录。"""
        with self._lock:
            self.now: float = 0.0
            self.config: dict[str, float] = dict(DEFAULT_CONFIG)

            self.terminals: list[Terminal] = [
                Terminal(tid, name, pid, gid, delay)
                for tid, name, pid, gid, delay in DEFAULT_TERMINALS
            ]
            self.terminal_by_id: dict[str, Terminal] = {t.id: t for t in self.terminals}
            self.groups: dict[str, dict[str, str]] = {g["id"]: dict(g) for g in GROUPS}
            self.ports: dict[str, dict[str, str]] = {p["id"]: dict(p) for p in PORTS}

            self._heap: list[_Timer] = []
            self._timer_seq = 0

            self.events: list[dict[str, Any]] = []
            self._event_seq = 0

            self.rounds: dict[str, dict[str, Any]] = {}
            self.round_order: list[str] = []
            self.rounds_by_key: dict[str, list[str]] = {}
            self.active_round: dict[tuple[str, str], str] = {}
            self.last_round: dict[tuple[str, str], str] = {}
            self.round_seq = 0

            # key=(port_id, group_id) -> 交换机当前是否向该端口转发该组流
            self.forwarding: dict[tuple[str, str], bool] = {}
            # key -> 拓扑上是否存在挂在该端口、属于该组的样例终端
            self.tracked: dict[tuple[str, str], bool] = {}
            for port in PORTS:
                for group in GROUPS:
                    key = (port["id"], group["id"])
                    has_terminal = any(
                        t.port_id == port["id"] and t.group_id == group["id"]
                        for t in self.terminals
                    )
                    self.tracked[key] = has_terminal
                    self.forwarding[key] = has_terminal  # 初始样例全部在组

            self.frames: list[dict[str, Any]] = []
            self.frame_seq = 0

            self.stats: dict[str, int] = {
                "join_count": 0,
                "leave_count": 0,
                "query_count": 0,
                "keep_count": 0,
                "report_accepted": 0,
                "stop_count": 0,
                "restore_count": 0,
                "frame_count": 0,
                "frame_port_deliveries": 0,
                "frame_hw_copies": 0,
                "frame_sw_copies": 0,
                "hw_write_started": 0,
                "hw_write_success": 0,
                "hw_write_failed": 0,
                "hw_retry_count": 0,
                "hw_resume_count": 0,
            }

            # ---- 硬件转发双平面状态 -------------------------------------
            # 软件当前名单（应转发集合）的版本号与键列表；每次停转/恢复 +1。
            self.hw_desired_version: int = 0
            self.hw_desired_keys: list[str] = self._compute_desired_keys()
            # 硬件已装名单：最近一笔成功写表装入的键集合 / 目标版本。
            self.hw_installed_version: int = 0
            self.hw_installed_keys: set[str] = set(self.hw_desired_keys)
            # 写表记录（W0000 为初始基线）、按 id 索引、当前在途笔 id。
            self.hw_writes: list[dict[str, Any]] = []
            self.hw_writes_by_id: dict[str, dict[str, Any]] = {}
            self.hw_write_seq: int = 0
            self.hw_active_write_id: Optional[str] = None
            # 一次性故障注入：下一笔完成的写表判失败。
            self.hw_fail_armed: bool = False
            # 最近一次“过时 -> 同步、恢复硬件转发”的时刻。
            self.hw_last_resume_t: Optional[float] = None
            self.hw_last_resume_clock: Optional[str] = None
            # 初始硬件表与当前名单一致，数据面直接走硬件。
            self.hw_converged: bool = True
            self._hw_add_baseline_write()

            self._add_event(
                "system",
                "演练环境已初始化：4 个交换机端口、8 台样例终端全部入组，虚拟时钟归零（08:00:00.0）；"
                "硬件表已按初始转发名单装好 4 条端口-组表项，帧默认走硬件转发。",
                t=0.0,
            )
            return self.snapshot()

    # ------------------------------------------------------------- 基础工具
    @staticmethod
    def _number(value: Any, label: str, lo: float, hi: float) -> float:
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise EngineError(f"{label}必须是数字") from exc
        if not (lo <= num <= hi) or num != num:  # NaN 防御
            raise EngineError(f"{label}需在 {lo:g} ~ {hi:g} 秒之间")
        return round(num, 3)

    def _get_terminal(self, terminal_id: str) -> Terminal:
        term = self.terminal_by_id.get(terminal_id)
        if term is None:
            raise EngineError(f"未知样例终端：{terminal_id}")
        return term

    def _group(self, group_id: str) -> dict[str, str]:
        group = self.groups.get(group_id)
        if group is None:
            raise EngineError(f"未知组播组：{group_id}")
        return group

    def _port(self, port_id: str) -> dict[str, str]:
        port = self.ports.get(port_id)
        if port is None:
            raise EngineError(f"未知交换机端口：{port_id}")
        return port

    def _key(self, port_id: str, group_id: str) -> tuple[str, str]:
        return (port_id, group_id)

    def _members(self, key: tuple[str, str]) -> list[Terminal]:
        pid, gid = key
        return [t for t in self.terminals if t.port_id == pid and t.group_id == gid and t.member]

    def _add_event(self, kind: str, message: str, t: Optional[float] = None,
                   **extra: Any) -> dict[str, Any]:
        """追加一条时间线事件。``t`` 缺省取当前时钟（用户动作时刻）。"""
        self._event_seq += 1
        tt = round(float(self.now if t is None else t), 3)
        event: dict[str, Any] = {
            "id": self._event_seq,
            "t": tt,
            "clock": format_clock(tt),
            "kind": kind,
            "message": message,
        }
        event.update(extra)
        self.events.append(event)
        if len(self.events) > MAX_EVENTS:
            del self.events[: len(self.events) - MAX_EVENTS]
        return event

    def _push_timer(self, at: float, kind: str, payload: dict[str, Any]) -> None:
        self._timer_seq += 1
        heapq.heappush(self._heap, _Timer(at=round(float(at), 3), seq=self._timer_seq,
                                          kind=kind, payload=payload))

    def _active_round(self, key: tuple[str, str]) -> Optional[dict[str, Any]]:
        rid = self.active_round.get(key)
        return self.rounds.get(rid) if rid is not None else None

    # ------------------------------------------------------------- 参数配置
    def update_config(self, response_window: Any = None,
                     stop_deadline: Any = None,
                     hw_write_duration: Any = None) -> dict[str, Any]:
        """更新应答时长 / 停转时限 / 硬件写表耗时；均只对**之后新建**的对象生效。"""
        with self._lock:
            cfg = dict(self.config)
            if response_window is not None:
                cfg["response_window"] = self._number(
                    response_window, "应答时长", *LIMITS["response_window"])
            if stop_deadline is not None:
                cfg["stop_deadline"] = self._number(
                    stop_deadline, "停转时限", *LIMITS["stop_deadline"])
            if hw_write_duration is not None:
                cfg["hw_write_duration"] = self._number(
                    hw_write_duration, "硬件写表耗时", *LIMITS["hw_write_duration"])
            if cfg["stop_deadline"] < cfg["response_window"] - 1e-9:
                raise EngineError("停转时限不能小于应答时长：应答窗口必须包含在停转时限之内。")
            self.config = cfg
            self._add_event(
                "config",
                f"演练参数已更新：应答时长 W={cfg['response_window']:g}s，"
                f"停转时限 D={cfg['stop_deadline']:g}s（对新一轮核对生效）；"
                f"硬件写表耗时 H={cfg['hw_write_duration']:g}s（对之后新建的写表生效）。",
            )
            return self.snapshot()

    def set_terminal_delay(self, terminal_id: str, delay: Any) -> dict[str, Any]:
        with self._lock:
            term = self._get_terminal(terminal_id)
            term.answer_delay = self._number(delay, "应答延时", *LIMITS["answer_delay"])
            self._add_event(
                "config",
                f"{term.name} 收到查询后的延时应答调整为 {term.answer_delay:g}s。",
                terminal_id=term.id,
            )
            return self.snapshot()

    # ------------------------------------------------------------- 入组/离组
    def join(self, terminal_id: str) -> dict[str, Any]:
        """样例终端发送入组通知（停转状态下会触发立即恢复）。"""
        with self._lock:
            term = self._get_terminal(terminal_id)
            if term.member:
                raise EngineError(f"「{term.name}」当前已在组内，无需重复入组。")

            now = self.now
            term.member = True
            self.stats["join_count"] += 1
            group = self._group(term.group_id)
            port = self._port(term.port_id)
            event = self._add_event(
                "join",
                f"{term.name}（{port['name']}·{port['label']}）发送入组通知 → "
                f"加入组 {group['addr']}（{group['name']}）。",
                terminal_id=term.id,
                terminal_name=term.name,
                port_id=term.port_id,
                group_id=term.group_id,
            )

            key = self._key(term.port_id, term.group_id)
            rnd = self._active_round(key)
            if rnd is not None:
                # 核对期间新入组：继续送流并结束本轮核对。
                self._resolve_round(
                    rnd, "join", now,
                    f"核对期间收到「{term.name}」的新入组通知，交换机继续向 "
                    f"{port['name']} 转发 {group['addr']}，本轮核对结束。",
                    actor=term.id,
                )
            elif not self.forwarding[key]:
                # 已经停转：入组即恢复。
                self.forwarding[key] = True
                self.stats["restore_count"] += 1
                self._add_event(
                    "restore",
                    f"{port['name']} 此前已停止转发 {group['addr']}；收到「{term.name}」"
                    f"的入组通知，立即恢复向该端口送流（T+{now:.1f}s）。",
                    port_id=term.port_id,
                    group_id=term.group_id,
                    terminal_id=term.id,
                    restore_t=round(now, 3),
                )
                # 当前软件名单重新加入该表项 -> 硬件表需要写回新名单。
                self._hw_on_desired_changed(
                    reason="restore", key=key, t=now,
                    reason_text=f"{port['name']} 停转后入组恢复，重新装入 {group['addr']} 表项",
                )

            return {"ok": True, "event": event, "snapshot": self.snapshot()}

    def leave(self, terminal_id: str) -> dict[str, Any]:
        """样例终端发送离组通知；首条离组开启新一轮核对。"""
        with self._lock:
            term = self._get_terminal(terminal_id)
            if not term.member:
                raise EngineError(f"「{term.name}」当前不在组内，不能重复离组。")

            now = self.now
            term.member = False
            self.stats["leave_count"] += 1
            group = self._group(term.group_id)
            port = self._port(term.port_id)
            event = self._add_event(
                "leave",
                f"{term.name}（{port['name']}·{port['label']}）发送离组通知，退出组 "
                f"{group['addr']}（{group['name']}）。",
                terminal_id=term.id,
                terminal_name=term.name,
                port_id=term.port_id,
                group_id=term.group_id,
            )

            key = self._key(term.port_id, term.group_id)
            rnd = self._active_round(key)
            if rnd is None:
                rnd = self._start_round(key, now, event["id"], term.id, term.name)
            else:
                # 同轮后续离组：沿用本轮首条离组起点，不重置任何时限。
                rnd["leave_count"] += 1
                rnd["leaves"].append({
                    "t": round(now, 3),
                    "clock": format_clock(now),
                    "terminal_id": term.id,
                    "terminal_name": term.name,
                    "event_id": event["id"],
                })
                self._add_event(
                    "leave-round",
                    f"同轮第 {rnd['leave_count']} 条离组通知：起点仍沿用首条离组 "
                    f"T+{rnd['start_t']:.1f}s，查询与停转时限不变。",
                    t=now, round_id=rnd["id"],
                    port_id=term.port_id, group_id=term.group_id,
                )

            return {"ok": True, "event": event,
                    "round": self._round_dict(rnd), "snapshot": self.snapshot()}

    # ------------------------------------------------------------- 轮次状态机
    def _start_round(self, key: tuple[str, str], t0: float,
                     trigger_event_id: int, first_terminal_id: str,
                     first_terminal_name: str) -> dict[str, Any]:
        self.round_seq += 1
        rid = f"R{self.round_seq:03d}"
        pid, gid = key
        port = self.ports[pid]
        group = self.groups[gid]
        w = float(self.config["response_window"])
        d = float(self.config["stop_deadline"])
        response_deadline = round(t0 + w, 3)
        stop_at = round(t0 + d, 3)

        rnd: dict[str, Any] = {
            "id": rid,
            "key": f"{pid}|{gid}",
            "port_id": pid,
            "group_id": gid,
            "port_name": port["name"],
            "port_label": port["label"],
            "group_addr": group["addr"],
            "group_name": group["name"],
            # 时间锚点
            "start_t": round(t0, 3),          # 本轮首条离组（= 查询时刻）
            "query_t": round(t0, 3),          # 交换机发查询的时刻
            "response_window": w,
            "stop_deadline": d,
            "response_deadline": response_deadline,
            "stop_at_t": stop_at,             # 计划停转时刻 = t0 + D
            # 运行状态
            "status": "verifying",            # verifying | kept | stopped
            "outcome": None,                  # report | join | no_report
            "end_t": None,
            "window_end_t": None,
            "stop_t": None,
            "leave_count": 1,
            "queries": [{
                "t": round(t0, 3), "clock": format_clock(t0),
                "trigger_event_id": trigger_event_id,
            }],
            "leaves": [{
                "t": round(t0, 3), "clock": format_clock(t0),
                "terminal_id": first_terminal_id,
                "terminal_name": first_terminal_name,
                "event_id": trigger_event_id,
            }],
            "reports": [],
        }
        self.rounds[rid] = rnd
        self.round_order.append(rid)
        self.rounds_by_key.setdefault(rnd["key"], []).append(rid)
        self.active_round[key] = rid
        self.last_round[key] = rid
        self.stats["query_count"] += 1

        self._add_event(
            "query",
            f"交换机只按端口收到 {port['name']} 的离组通知，立即向该端口发送组特定查询 "
            f"{group['addr']}；应答时长 {w:g}s（截止 T+{response_deadline:.1f}s），"
            f"停转时限 {d:g}s（自首条离组 T+{t0:.1f}s 起，T+{stop_at:.1f}s 到期）。",
            t=t0, round_id=rid, port_id=pid, group_id=gid,
            query_t=round(t0, 3), response_deadline=response_deadline, stop_at_t=stop_at,
        )

        # 仍在组内的终端：收到查询后按各自延时安排回报。
        for term in self._members(key):
            at = round(t0 + float(term.answer_delay), 3)
            self._push_timer(at, "report", {"round_id": rid, "terminal_id": term.id})

        self._push_timer(response_deadline, "window_end", {"round_id": rid})
        self._push_timer(stop_at, "stop_check", {"round_id": rid})
        return rnd

    def _resolve_round(self, rnd: dict[str, Any], outcome: str, t: float,
                        message: str, **extra: Any) -> None:
        rnd["status"] = "kept"
        rnd["outcome"] = outcome
        rnd["end_t"] = round(t, 3)
        key = self._key(rnd["port_id"], rnd["group_id"])
        self.active_round.pop(key, None)
        self.forwarding[key] = True  # 核对期间/通过后始终继续送流
        self.stats["keep_count"] += 1
        if outcome == "report":
            self.stats["report_accepted"] += 1
        self._add_event(
            "keep", message, t=t, round_id=rnd["id"],
            outcome=outcome, end_t=rnd["end_t"], **extra,
        )

    # ------------------------------------------------------------- 时钟推进
    def advance(self, seconds: Any) -> dict[str, Any]:
        """把虚拟时钟向前推进 ``seconds`` 秒，并处理其间到期的定时事件。"""
        with self._lock:
            dt = self._number(seconds, "推进秒数", *LIMITS["advance"])
            target = round(self.now + dt, 3)
            processed = 0
            while self._heap and self._heap[0].at <= target + 1e-9:
                timer = heapq.heappop(self._heap)
                self._process_timer(timer)
                processed += 1
            self.now = target
            return {"ok": True, "advanced": dt, "processed": processed,
                    "snapshot": self.snapshot()}

    def advance_to_next(self) -> dict[str, Any]:
        """直接推进到最近一个定时事件时刻（没有待办事件时返回提示）。"""
        with self._lock:
            if not self._heap:
                return {"ok": True, "advanced": False,
                        "reason": "no-pending-timer", "snapshot": self.snapshot()}
            target = self._heap[0].at
            processed = 0
            while self._heap and self._heap[0].at <= target + 1e-9:
                timer = heapq.heappop(self._heap)
                self._process_timer(timer)
                processed += 1
            self.now = round(target, 3)
            return {"ok": True, "advanced": True, "to": target,
                    "processed": processed, "snapshot": self.snapshot()}

    def pending_timer_count(self) -> int:
        with self._lock:
            return len(self._heap)

    def _process_timer(self, timer: _Timer) -> None:
        if timer.kind == "report":
            self._on_report(timer.payload, timer.at)
        elif timer.kind == "window_end":
            self._on_window_end(timer.payload, timer.at)
        elif timer.kind == "stop_check":
            self._on_stop_check(timer.payload, timer.at)
        elif timer.kind == "hw_write_done":
            self._on_hw_write_done(timer.payload, timer.at)

    def _on_report(self, payload: dict[str, Any], rt: float) -> None:
        rnd = self.rounds.get(payload.get("round_id", ""))
        term = self.terminal_by_id.get(payload.get("terminal_id", ""))
        if rnd is None or rnd["status"] != "verifying" or term is None:
            return  # 轮次已结束：迟到的定时回报自然丢弃

        delay = float(term.answer_delay)
        record: dict[str, Any] = {
            "t": round(rt, 3), "clock": format_clock(rt),
            "terminal_id": term.id, "terminal_name": term.name,
            "delay": delay, "accepted": False, "reason": None,
        }

        if not term.member:
            record["reason"] = "terminal-left"
            rnd["reports"].append(record)
            self._add_event(
                "report",
                f"「{term.name}」对查询的延时应答到达（计划延时 {delay:g}s），"
                f"但该终端在此之前已离组，回报无效。",
                t=rt, round_id=rnd["id"], terminal_id=term.id, accepted=False,
            )
            return

        if rt > rnd["response_deadline"] + 1e-9:
            record["reason"] = "beyond-window"
            rnd["reports"].append(record)
            self._add_event(
                "report",
                f"「{term.name}」的回报于 {t_label(rt)} 到达，晚于应答窗口截止 "
                f"{t_label(rnd['response_deadline'])}（应答时长 {rnd['response_window']:g}s），"
                f"不计入本轮核对。",
                t=rt, round_id=rnd["id"], terminal_id=term.id, accepted=False,
            )
            return

        record["accepted"] = True
        rnd["reports"].append(record)
        self._resolve_round(
            rnd, "report", rt,
            f"收到「{term.name}」的成员回报（查询后延时 {delay:g}s，落在 "
            f"{rnd['response_window']:g}s 应答窗口内）→ 交换机继续向 "
            f"{rnd['port_name']} 送流，本轮核对结束。",
            actor=term.id, terminal_id=term.id, accepted=True,
        )

    def _on_window_end(self, payload: dict[str, Any], t: float) -> None:
        rnd = self.rounds.get(payload.get("round_id", ""))
        if rnd is None or rnd["status"] != "verifying":
            return
        rnd["window_end_t"] = round(t, 3)
        remain = max(0.0, rnd["stop_at_t"] - t)
        self._add_event(
            "window_end",
            f"应答窗口（{rnd['response_window']:g}s）结束，暂未收到有效成员回报；"
            f"继续核对，距停转时限 {t_label(rnd['stop_at_t'])} 还有 {remain:.1f}s。",
            t=t, round_id=rnd["id"],
        )

    def _on_stop_check(self, payload: dict[str, Any], t: float) -> None:
        rnd = self.rounds.get(payload.get("round_id", ""))
        if rnd is None or rnd["status"] != "verifying":
            return
        key = self._key(rnd["port_id"], rnd["group_id"])
        self.forwarding[key] = False
        rnd["status"] = "stopped"
        rnd["outcome"] = "no_report"
        rnd["end_t"] = round(t, 3)
        rnd["stop_t"] = round(t, 3)
        self.active_round.pop(key, None)
        self.stats["stop_count"] += 1
        self._add_event(
            "stop",
            f"本轮始终无有效回报：自首条离组 {t_label(rnd['start_t'])} 起经过 "
            f"{rnd['stop_deadline']:g}s，于 {t_label(t)} 停止向 {rnd['port_name']}"
            f"（{rnd['port_label']}）转发 {rnd['group_addr']}；"
            f"同轮后续离组沿用 {t_label(rnd['start_t'])} 起点。",
            t=t, round_id=rnd["id"], stop_t=round(t, 3), start_t=rnd["start_t"],
            port_id=rnd["port_id"], group_id=rnd["group_id"],
        )
        # 当前软件名单移除该表项 -> 硬件表需要写下新名单（写表耗时走虚拟时钟）。
        self._hw_on_desired_changed(
            reason="stop", key=key, t=t,
            reason_text=f"{rnd['port_name']} 核对超时停转，移除 {rnd['group_addr']} 表项",
        )

    # ------------------------------------------------------------- 硬件写表
    def _compute_desired_keys(self) -> list[str]:
        """软件当前转发名单：拓扑上有该组终端且状态机判定 forwarding 的端口-组键。"""
        keys: list[str] = []
        for port in PORTS:
            for group in GROUPS:
                key = self._key(port["id"], group["id"])
                if self.tracked.get(key) and self.forwarding.get(key, False):
                    keys.append(f"{port['id']}|{group['id']}")
        return sorted(keys)

    def _hw_key_label(self, key: str) -> str:
        """把 ``p1|g-main`` 渲染成 ``P1 · 239.10.1.10`` 供事件/界面阅读。"""
        pid, gid = key.split("|", 1)
        port = self.ports.get(pid, {})
        group = self.groups.get(gid, {})
        return f"{port.get('name', pid)} · {group.get('addr', gid)}"

    def _hw_add_baseline_write(self) -> dict[str, Any]:
        """重置后登记一笔 W0000 基线：初始硬件表与初始名单一致。"""
        keys = list(self.hw_desired_keys)
        job: dict[str, Any] = {
            "id": "W0000", "attempt": 0, "reason": "baseline",
            "reason_text": "演练初始化：硬件表按初始转发名单预装",
            "trigger_key": None, "retried_from": None,
            "created_t": 0.0, "created_clock": format_clock(0.0),
            "duration": 0.0, "finish_at": 0.0, "finish_clock": format_clock(0.0),
            "target_version": 0, "target_keys": keys, "target_count": len(keys),
            "status": "success", "result_t": 0.0, "result_clock": format_clock(0.0),
            "fail_injected": False, "error": None,
            "mid_changes": 0, "mid_change_keys": [],
        }
        self.hw_writes.append(job)
        self.hw_writes_by_id[job["id"]] = job
        return job

    def _hw_hardware_path_enabled(self) -> bool:
        """数据面路径策略：无在途写表且已装名单与当前名单完全一致才走硬件。"""
        if self.hw_active_write_id is not None:
            return False
        return set(self.hw_installed_keys) == set(self._compute_desired_keys())

    def _hw_latest_failed(self) -> Optional[dict[str, Any]]:
        for job in reversed(self.hw_writes):
            if job["status"] == "failed":
                return job
        return None

    def arm_hw_failure(self, armed: Any) -> dict[str, Any]:
        """打开 / 关闭“下一笔写表失败”的一次性故障注入开关。"""
        with self._lock:
            self.hw_fail_armed = bool(armed)
            if self.hw_fail_armed:
                msg = ("故障注入已就位：下一笔**完成**的硬件写表将返回失败（一次性，"
                       "触发后自动解除）；失败后可在写表记录中重试。")
            else:
                msg = "已取消下一笔写表失败注入；之后完成的写表将正常成功。"
            self._add_event("hw_arm", msg, t=self.now, armed=self.hw_fail_armed)
            return self.snapshot()

    def retry_hw_write(self, write_id: Optional[str] = None) -> dict[str, Any]:
        """重试指定（或最近一笔）失败写表；重试写入当前最新名单，耗时取当前 H。"""
        with self._lock:
            if self.hw_active_write_id is not None:
                raise EngineError("已有硬件写表任务在途，请等该笔完成后再重试。")
            old: Optional[dict[str, Any]] = None
            if write_id is not None:
                old = self.hw_writes_by_id.get(str(write_id))
                if old is None:
                    raise EngineError(f"未知写表记录：{write_id}")
                if old["status"] != "failed":
                    raise EngineError(f"写表 {old['id']} 当前不是失败状态，无需重试。")
                if any(w.get("retried_from") == old["id"] for w in self.hw_writes):
                    raise EngineError(f"写表 {old['id']} 已经发起过重试，请重试最新一笔失败记录。")
            else:
                old = self._hw_latest_failed()
                if old is None:
                    raise EngineError("当前没有失败的写表记录，无需重试。")
                if any(w.get("retried_from") == old["id"] for w in self.hw_writes):
                    raise EngineError("最近的失败写表已经重试，请查看最新写表记录。")
            if self._hw_hardware_path_enabled():
                raise EngineError("硬件已装名单与当前名单一致，无需重试写表。")
            assert old is not None
            self.stats["hw_retry_count"] += 1
            return self._hw_create_write(
                reason="retry", t=self.now,
                reason_text=f"人工重试 {old['id']}（原第 {old['attempt']} 次尝试失败）",
                trigger_key=old.get("trigger_key"), retry_of=old["id"],
                attempt=int(old["attempt"]) + 1,
            )

    def _hw_on_desired_changed(self, *, reason: str, key: tuple[str, str], t: float,
                               reason_text: str) -> None:
        """软件名单因停转/恢复变化：升版本、记差异事件，并驱动写表器跟上。"""
        self.hw_desired_version += 1
        new_keys = self._compute_desired_keys()
        old_set = set(self.hw_desired_keys)
        new_set = set(new_keys)
        added = sorted(new_set - old_set)
        removed = sorted(old_set - new_set)
        self.hw_desired_keys = new_keys
        self.hw_converged = False

        diff_parts: list[str] = []
        if added:
            diff_parts.append("新增 " + "、".join(self._hw_key_label(k) for k in added))
        if removed:
            diff_parts.append("移除 " + "、".join(self._hw_key_label(k) for k in removed))
        diff_text = "；".join(diff_parts) or "名单内容不变"
        self._add_event(
            "hw_change",
            f"软件当前转发名单更新到 v{self.hw_desired_version}（共 {len(new_keys)} 条）："
            f"{reason_text}。名单差异：{diff_text}。",
            t=t, reason=reason, trigger_key=f"{key[0]}|{key[1]}",
            hw_version=self.hw_desired_version, added_keys=added, removed_keys=removed,
        )
        self._hw_ensure_write(reason=reason, t=t,
                              trigger_key=f"{key[0]}|{key[1]}", reason_text=reason_text)

    def _hw_ensure_write(self, *, reason: str, t: float,
                         trigger_key: Optional[str], reason_text: str) -> dict[str, Any]:
        """写表器单飞：空闲则新建一笔；在途则在该笔上记录“途中再变”。"""
        active_id = self.hw_active_write_id
        if active_id is not None:
            job = self.hw_writes_by_id[active_id]
            job["mid_changes"] += 1
            if trigger_key and trigger_key not in job["mid_change_keys"]:
                job["mid_change_keys"].append(trigger_key)
            self._add_event(
                "hw_write",
                f"写表 {job['id']} 正在写表途中（计划 {t_label(job['finish_at'])} 出结果），"
                f"期间当前名单再次变化（第 {job['mid_changes']} 次）；该笔仍按发起时 "
                f"v{job['target_version']} 快照写入，完成后若已装名单落后将自动补发下一笔。",
                t=t, write_id=job["id"], mid_changes=job["mid_changes"],
            )
            return job
        return self._hw_create_write(reason=reason, t=t, trigger_key=trigger_key,
                                     reason_text=reason_text)

    def _hw_create_write(self, *, reason: str, t: float, reason_text: str,
                         trigger_key: Optional[str] = None,
                         retry_of: Optional[str] = None,
                         attempt: int = 1) -> dict[str, Any]:
        """创建一笔写表任务并把完成事件压入虚拟时钟堆。"""
        self.hw_write_seq += 1
        wid = f"W{self.hw_write_seq:04d}"
        duration = float(self.config["hw_write_duration"])
        target_keys = self._compute_desired_keys()
        finish_at = round(t + duration, 3)
        job: dict[str, Any] = {
            "id": wid,
            "attempt": int(attempt),
            "reason": reason,  # stop | restore | catchup | retry
            "reason_text": reason_text,
            "trigger_key": trigger_key,
            "retried_from": retry_of,
            "created_t": round(float(t), 3),
            "created_clock": format_clock(t),
            "duration": round(duration, 3),
            "finish_at": finish_at,
            "finish_clock": format_clock(finish_at),
            "target_version": self.hw_desired_version,
            "target_keys": list(target_keys),
            "target_count": len(target_keys),
            "status": "pending",  # pending | success | failed
            "result_t": None,
            "result_clock": None,
            "fail_injected": False,
            "error": None,
            "mid_changes": 0,
            "mid_change_keys": [],
        }
        self.hw_writes.append(job)
        self.hw_writes_by_id[wid] = job
        if len(self.hw_writes) > MAX_HW_WRITES:
            # 始终保留 W0000 基线，淘汰最老的真实写表记录。
            while len(self.hw_writes) > MAX_HW_WRITES:
                oldest = self.hw_writes[1] if self.hw_writes[0]["id"] == "W0000" else self.hw_writes[0]
                self.hw_writes.pop(self.hw_writes.index(oldest))
                self.hw_writes_by_id.pop(oldest["id"], None)
        self.hw_active_write_id = wid
        self.stats["hw_write_started"] += 1
        self._push_timer(finish_at, "hw_write_done", {"write_id": wid})
        retry_note = f"，重试自 {retry_of}" if retry_of else ""
        self._add_event(
            "hw_write",
            f"硬件表写表 {wid} 开始（第 {attempt} 次尝试{retry_note}）：写入当前名单 "
            f"v{self.hw_desired_version} 共 {len(target_keys)} 条表项，写表耗时 {duration:g}s，"
            f"沿虚拟时钟于 {t_label(finish_at)}（{format_clock(finish_at)}）出结果。",
            t=t, write_id=wid, attempt=attempt, reason=reason,
            finish_at=finish_at, target_version=self.hw_desired_version,
        )
        return job

    def _on_hw_write_done(self, payload: dict[str, Any], t: float) -> None:
        """写表定时事件到期：按注入开关判失败，否则把目标快照装入硬件表并核对是否追平。"""
        wid = payload.get("write_id", "")
        job = self.hw_writes_by_id.get(wid)
        if job is None or job["status"] != "pending":
            return  # 重置后旧定时器 / 重复事件自然丢弃
        job["result_t"] = round(t, 3)
        job["result_clock"] = format_clock(t)
        self.hw_active_write_id = None

        # 一次性故障注入：本笔失败，已装名单保持不变，等待人工重试。
        if self.hw_fail_armed:
            self.hw_fail_armed = False
            job["status"] = "failed"
            job["fail_injected"] = True
            job["error"] = "故障注入：硬件表写入事务返回失败（模拟表项下发超时 / 设备 NACK）"
            self.stats["hw_write_failed"] += 1
            self._add_event(
                "hw_write_fail",
                f"写表 {wid} 于 {t_label(t)} 失败：{job['error']}。硬件已装名单保持旧镜像，"
                f"当前各应转发端口的帧继续由软件按当前名单每端口送一份；可在写表记录中重试。",
                t=t, write_id=wid, fail_injected=True,
            )
            return

        job["status"] = "success"
        self.hw_installed_keys = set(job["target_keys"])
        self.hw_installed_version = job["target_version"]
        self.stats["hw_write_success"] += 1
        self._add_event(
            "hw_write_ok",
            f"写表 {wid} 于 {t_label(t)} 成功：硬件表已装入 {job['target_count']} 条表项"
            f"（目标名单 v{job['target_version']}，本笔耗时 {job['duration']:g}s）。",
            t=t, write_id=wid, target_version=job["target_version"],
        )

        desired_set = set(self._compute_desired_keys())
        if desired_set == self.hw_installed_keys:
            # 已装名单追上当前名单：恢复硬件转发并记录时刻。
            if not self.hw_converged:
                self.hw_converged = True
                self.hw_last_resume_t = round(t, 3)
                self.hw_last_resume_clock = format_clock(t)
                self.stats["hw_resume_count"] += 1
                self._add_event(
                    "hw_resume",
                    f"硬件表已跟上当前转发名单（v{self.hw_desired_version}，{len(desired_set)} 条）："
                    f"自 {t_label(t)}（{format_clock(t)}）起，各应转发端口的直播帧恢复走硬件转发；"
                    f"此前写表在途 / 未同步期间由软件按当前名单兜底，每帧每端口仅一份。",
                    t=t, resume_t=round(t, 3), resume_clock=format_clock(t),
                    hw_version=self.hw_desired_version,
                )
        else:
            # 本笔写的是发起时快照，途中名单又变：自动补发一笔写当前名单。
            missing = sorted(desired_set - self.hw_installed_keys)
            extra = sorted(self.hw_installed_keys - desired_set)
            self.hw_converged = False
            self._add_event(
                "hw_write",
                f"写表 {wid} 装入的 v{job['target_version']} 快照已落后于当前 "
                f"v{self.hw_desired_version}（待写入 {len(missing)} 条 / 待移除 {len(extra)} 条）；"
                f"自动补发下一笔写表，继续把硬件表追到新名单。",
                t=t, write_id=wid, catchup=True,
            )
            self._hw_create_write(
                reason="catchup", t=t,
                reason_text="上一笔写表途中名单再变后的自动补发",
            )

    # ------------------------------------------------------------- 样例帧
    def send_frame(self, group_id: Optional[str] = None) -> dict[str, Any]:
        """发送一帧样例直播数据，返回各端口投递结果（即时，不推进时钟）。"""
        with self._lock:
            gid = group_id or GROUPS[0]["id"]
            group = self._group(gid)
            now = self.now
            self.frame_seq += 1
            fid = f"F{self.frame_seq:04d}"

            # 本帧的数据面路径策略：硬件表已装当前名单且无在途写表 -> 硬件；
            # 否则所有“当前应转发”端口的这一份都由软件按当前名单兜底。
            hw_path = self._hw_hardware_path_enabled()
            active_hw = self.hw_writes_by_id.get(self.hw_active_write_id) if self.hw_active_write_id else None
            failed_hw = self._hw_latest_failed()

            deliveries: list[dict[str, Any]] = []
            delivered_ports = 0
            path_counts = {"hardware": 0, "software": 0}
            for port in PORTS:
                key = self._key(port["id"], gid)
                has_topology = self.tracked[key]
                fwd = bool(self.forwarding[key])
                members = [t for t in self.terminals
                           if t.port_id == port["id"] and t.group_id == gid and t.member]
                rnd = self._active_round(key)

                path: Optional[str] = None
                path_reason: Optional[str] = None
                if not has_topology:
                    state = "absent"
                    delivered = False
                    reason = "该端口下没有此组的样例终端，不参与本次投递"
                elif fwd:
                    state = "delivered"
                    delivered = True
                    delivered_ports += 1
                    if rnd is not None and rnd["status"] == "verifying":
                        reason = "离组核对进行中，端口仍按现有组播状态转发"
                    elif rnd is not None and rnd["status"] == "kept":
                        reason = f"本轮核对已通过（{self._outcome_text(rnd['outcome'])}），继续转发"
                    else:
                        reason = "端口组播转发状态正常"
                    # 每帧只向该端口送一份；这份走硬件还是软件由写表同步状态决定。
                    path = "hardware" if hw_path else "software"
                    path_counts[path] += 1
                    if hw_path:
                        path_reason = (
                            f"硬件已装名单与当前名单一致（已装 v{self.hw_installed_version}，"
                            f"{len(self.hw_installed_keys)} 条表项），本帧这一份走硬件转发。"
                        )
                    elif active_hw is not None:
                        path_reason = (
                            f"硬件写表 {active_hw['id']} 在途（目标 v{active_hw['target_version']}、"
                            f"{active_hw['target_count']} 条，预计 T+{active_hw['finish_at']:.1f}s 出结果），"
                            f"当前名单尚未装入；按演练策略本帧改走软件，按当前名单向 {port['name']} 送一份。"
                        )
                    elif failed_hw is not None and failed_hw["status"] == "failed":
                        path_reason = (
                            f"最近写表 {failed_hw['id']} 失败：{failed_hw['error'] or '写入失败'}；"
                            f"硬件表保持旧名单，本帧走软件按当前名单送一份，重试成功后恢复硬件。"
                        )
                    else:
                        path_reason = "硬件已装名单落后于当前名单，本帧走软件按当前名单兜底送一份。"
                else:
                    state = "stopped"
                    delivered = False
                    last = self.rounds.get(self.last_round.get(key, ""))
                    if last is not None and last.get("stop_t") is not None:
                        reason = f"已于 {t_label(last['stop_t'])} 核对超时停转，本帧不送达"
                    else:
                        reason = "端口当前未转发该组流"

                deliveries.append({
                    "port_id": port["id"],
                    "port_name": port["name"],
                    "port_label": port["label"],
                    "location": port["location"],
                    "state": state,
                    "delivered": delivered,
                    "reason": reason,
                    "path": path,
                    "path_reason": path_reason,
                    "copy_count": 1 if delivered else 0,
                    "member_ids": [t.id for t in members],
                    "member_names": [t.name for t in members],
                })

            if path_counts["hardware"] and path_counts["software"]:
                data_path = "mixed"
            elif path_counts["hardware"]:
                data_path = "hardware"
            elif path_counts["software"]:
                data_path = "software"
            else:
                data_path = "none"

            frame = {
                "id": fid,
                "seq": self.frame_seq,
                "t": round(now, 3),
                "clock": format_clock(now),
                "group_id": gid,
                "group_addr": group["addr"],
                "group_name": group["name"],
                "payload": f"样例直播帧 {fid} · H.264 关键帧 · 1400 B · UDP/IP 组播",
                "deliveries": deliveries,
                "delivered_ports": delivered_ports,
                "candidate_ports": sum(1 for d in deliveries if d["state"] != "absent"),
                "data_path": data_path,
                "path_summary": path_counts,
                "hw_synced_at_frame": bool(hw_path),
            }
            self.frames.append(frame)
            if len(self.frames) > MAX_FRAMES:
                del self.frames[: len(self.frames) - MAX_FRAMES]
            self.stats["frame_count"] += 1
            self.stats["frame_port_deliveries"] += delivered_ports
            self.stats["frame_hw_copies"] += path_counts["hardware"]
            self.stats["frame_sw_copies"] += path_counts["software"]

            if data_path == "hardware":
                path_text = f"路径全部硬件 ×{path_counts['hardware']}"
            elif data_path == "software":
                path_text = f"路径全部软件兜底 ×{path_counts['software']}"
            elif data_path == "mixed":
                path_text = (f"路径硬件 ×{path_counts['hardware']} / 软件 ×{path_counts['software']}")
            else:
                path_text = "无应转发端口"
            self._add_event(
                "frame",
                f"发出一帧样例直播数据 {fid}（{group['addr']} {group['name']}，1400B）："
                f"送达 {delivered_ports}/{frame['candidate_ports']} 个相关端口"
                f"（全部 4 个端口中 {delivered_ports} 个收到，每端口仅一份）；{path_text}。",
                frame_id=fid, group_id=gid,
                delivered_ports=delivered_ports,
                path_summary=dict(path_counts), data_path=data_path,
            )
            return frame

    @staticmethod
    def _outcome_text(outcome: Optional[str]) -> str:
        return {"report": "成员回报", "join": "核对期新入组",
                "no_report": "无人回报"}.get(outcome or "", outcome or "")

    @staticmethod
    def _frame_path_text(frame: dict[str, Any]) -> str:
        ps = frame.get("path_summary") or {}
        return (f"送达 {frame['delivered_ports']}/{frame['candidate_ports']} 个相关端口，"
                f"路径统计：硬件 ×{ps.get('hardware', 0)}、软件 ×{ps.get('software', 0)}（每端口仅一份）")

    # ------------------------------------------------------------- 一键剧本
    def run_scenario(self, name: str) -> dict[str, Any]:
        """执行内置剧本（同时被自测用例复用），返回步骤记录与最终快照。"""
        with self._lock:
            if name not in SCENARIOS:
                raise EngineError(f"未知剧本：{name}")
            meta = SCENARIOS[name]
            self.reset()
            steps: list[dict[str, Any]] = []

            def record(title: str, detail: str) -> None:
                steps.append({
                    "i": len(steps) + 1,
                    "t": round(self.now, 3),
                    "clock": format_clock(self.now),
                    "title": title,
                    "detail": detail,
                })

            def advance(seconds: float) -> None:
                self.advance(seconds)

            if name == "keep-after-leave":
                self.update_config(3.0, 8.0)
                record("设置参数", "应答时长 W=3.0s，停转时限 D=8.0s。")
                self.leave("t-a1")
                record("终端离组", "教室A·投影终端（P1 / 239.10.1.10）发出离组通知，"
                                  "交换机在 T+0.0s 发出查询。")
                advance(1.0)
                record("推进时钟 +1.0s", "学生机02 延时 0.7s 的回报在窗口内到达，核对通过；"
                                         "P1 继续送流。")
                self.send_frame("g-main")
                record("发送样例帧", "帧应送达 P1（剩余两台学生机）以及 P2、P4。")

            elif name == "all-leave-stop":
                self.update_config(3.0, 8.0)
                record("设置参数", "应答时长 W=3.0s，停转时限 D=8.0s。")
                self.leave("t-a1")
                self.leave("t-a2")
                self.leave("t-a3")
                record("P1 三台终端全部离组", "三条离组通知都在 T+0.0s；首轮起点 T+0.0s，"
                                              "后两条沿用同一起点。")
                advance(8.0)
                record("推进时钟 +8.0s", "离组终端的延时回报均无效，应答窗口结束仍无有效回报；"
                                         "T+8.0s 准点停止向 P1 转发。")
                self.send_frame("g-main")
                record("发送样例帧", "本帧不再送达 P1；P2、P4 正常收到。")

            elif name == "join-during-check":
                self.update_config(3.0, 8.0)
                record("设置参数", "应答时长 W=3.0s，停转时限 D=8.0s。")
                self.leave("t-b1")
                record("终端离组并查询", "教室B·投影（P2）离组，交换机 T+0.0s 查询；"
                                         "学生机01 计划 2.6s 后应答。")
                advance(0.5)
                record("推进时钟 +0.5s", "时钟到 T+0.5s，查询核对仍在进行。")
                self.join("t-b1")
                record("核对期间新入组", "教室B·投影重新发送入组通知，本轮立即以“新入组”结束，"
                                         "P2 继续送流。")
                advance(3.0)
                record("推进时钟 +3.0s", "原计划 2.6s 的回报到达时轮次已结束，被自然丢弃；"
                                         "不会触发停转。")
                self.send_frame("g-main")
                record("发送样例帧", "帧正常送达 P2。")

            elif name == "restore-after-stop":
                self.update_config(3.0, 8.0)
                record("设置参数", "应答时长 W=3.0s，停转时限 D=8.0s。")
                self.leave("t-d1")
                record("唯一终端离组", "教务区值班终端（P4 唯一成员）离组，P4 进入核对。")
                advance(8.0)
                record("推进时钟 +8.0s", "无任何回报，T+8.0s 停止向 P4 转发 239.10.1.10。")
                self.send_frame("g-main")
                record("发送样例帧", "该帧投递结果中 P4 为“已停转”，其余端口正常。")
                self.join("t-d1")
                record("停转后入组", "值班终端重新入组，P4 立即恢复转发（无需推进时钟）。")
                self.send_frame("g-main")
                record("再次发送样例帧", "P4 立即出现在投递端口清单中。")

            elif name == "late-report":
                self.update_config(1.0, 5.0)
                self.set_terminal_delay("t-b2", 2.6)
                record("设置参数与终端延时", "应答时长 W=1.0s、停转时限 D=5.0s；"
                                              "教室B 学生机01 应答延时 2.6s。")
                self.leave("t-b1")
                record("终端离组并查询", "教室B·投影离组，查询 T+0.0s 发出。")
                advance(6.0)
                record("推进时钟 +6.0s", "T+1.0s 窗口结束；T+2.6s 的回报因超出窗口被判无效；"
                                         "T+5.0s 停止向 P2 送流。")
                self.send_frame("g-main")
                record("发送样例帧", "P2 不在投递端口中。")

            elif name == "hw-lag-mid-change":
                self.update_config(3.0, 8.0, 2.0)
                record("设置参数", "W=3s、D=8s；硬件写表耗时 H=2s：每笔写表都沿虚拟时钟 2s 出结果。")
                self.leave("t-d1")
                record("P4 唯一终端离组", "教务区值班终端 t-d1（P4 / 239.10.1.10）离组，P4 进入核对。")
                advance(8.0)
                record("推进 +8.0s", "T+8.0s 无有效回报，P4 准点停转；软件当前名单移除 P4（v1，3 条），"
                                     "自动发起写表 W0001，预计 T+10.0s 完成。")
                f1 = self.send_frame("g-main")
                record("① 停转后立即发帧 @T+8.0s",
                       "P4 已停转、不在应转发名单；" + self._frame_path_text(f1) +
                       "——W0001 在途，P1/P2 这一份先走软件兜底。")
                advance(1.0)
                record("推进 +1.0s", "时钟到 T+9.0s，W0001 仍在途（T+10.0s 才到期）。")
                self.join("t-d1")
                record("② 写表途中 P4 重新入组 @T+9.0s",
                       "停转后入组立即恢复 P4，当前名单回到 4 条（v2）；W0001 被记录“途中再变”，"
                       "仍按发起时的 3 条快照写完，不打断本笔。")
                f2 = self.send_frame("g-main")
                record("③ 途中再变后发帧 @T+9.0s",
                       "P4 立即回到应转发端口清单，但当前名单尚未装进硬件表；" +
                       self._frame_path_text(f2) + "。")
                advance(1.0)
                record("推进 +1.0s",
                       "T+10.0s W0001 成功，装入的却是不含 P4 的 v1 旧快照；引擎核对发现已装表落后于 "
                       "v2，自动补发 W0002（4 条，H=2s，T+12.0s 完成）。")
                f3 = self.send_frame("g-main")
                record("④ 补发写表在途时发帧 @T+10.0s",
                       "W0002 在途，" + self._frame_path_text(f3) + "；硬件写表记录里可看到两笔结果与差异。")
                advance(2.0)
                record("推进 +2.0s",
                       "T+12.0s W0002 成功，硬件表装上当前 4 条名单；记录「恢复硬件转发时刻 T+12.0s」。")
                f4 = self.send_frame("g-main")
                record("⑤ 追平后发帧 @T+12.0s",
                       self._frame_path_text(f4) + "——全部应转发端口恢复硬件路径。")

            elif name == "hw-write-fail-retry":
                self.update_config(3.0, 8.0, 1.0)
                record("设置参数", "W=3s、D=8s；硬件写表耗时 H=1s，便于快速观察失败与重试。")
                self.arm_hw_failure(True)
                record("指定下一笔写表失败", "打开一次性故障注入：下一笔完成的写表（W0001）将返回失败，"
                                            "触发后开关自动解除。")
                self.leave("t-d1")
                advance(8.0)
                record("P4 离组并准点停转", "T+8.0s P4 停转，软件名单移除 P4（3 条）；"
                                            "自动发起 W0001（H=1s，T+9.0s 出结果）。")
                f1 = self.send_frame("g-main")
                record("① 写表在途发帧 @T+8.0s",
                       self._frame_path_text(f1) + "——写表未完成，路径为软件兜底。")
                advance(1.0)
                record("推进 +1.0s", "T+9.0s W0001 到期，按注入落为 failed：写表结果失败、"
                                     "硬件已装名单保持初始旧镜像（仍含 P4）；故障注入已一次性消耗。")
                f2 = self.send_frame("g-main")
                record("② 失败后发帧 @T+9.0s",
                       self._frame_path_text(f2) + "——写表失败 / 已装过时，帧继续走软件；"
                                                  "HW 面板与写表记录出现「重试此笔」。")
                w2 = self.retry_hw_write("W0001")
                record("③ 失败后重试",
                       f"对 W0001 发起第 2 次尝试 {w2['id']}：重试写入当前最新名单（3 条），"
                       f"H=1s，预计 T+{w2['finish_at']:.1f}s 成功。")
                f3 = self.send_frame("g-main")
                record("④ 重试在途发帧 @T+9.0s",
                       self._frame_path_text(f3) + "——W0002 尚未完成，仍走软件。")
                advance(1.0)
                record("推进 +1.0s", "T+10.0s W0002 成功，硬件表追上当前名单，"
                                    "记录恢复硬件转发时刻 T+10.0s。")
                f4 = self.send_frame("g-main")
                record("⑤ 重试成功后发帧 @T+10.0s",
                       self._frame_path_text(f4) + "——失败 → 软件兜底 → 重试成功 → 恢复硬件，链路完整。")

            return {
                "name": name,
                "title": meta["title"],
                "desc": meta["desc"],
                "steps": steps,
                "snapshot": self.snapshot(),
            }

    # ------------------------------------------------------------- 快照输出
    def _round_dict(self, rnd: dict[str, Any]) -> dict[str, Any]:
        data = copy.deepcopy(rnd)
        data["start_clock"] = format_clock(rnd["start_t"])
        data["query_clock"] = format_clock(rnd["query_t"])
        data["response_deadline_clock"] = format_clock(rnd["response_deadline"])
        data["stop_at_clock"] = format_clock(rnd["stop_at_t"])
        data["end_clock"] = format_clock(rnd["end_t"]) if rnd.get("end_t") is not None else None
        data["stop_clock"] = format_clock(rnd["stop_t"]) if rnd.get("stop_t") is not None else None
        data["status_text"] = {
            "verifying": "核对中",
            "kept": "继续送流",
            "stopped": "已停转",
        }[rnd["status"]]
        data["outcome_text"] = self._outcome_text(rnd.get("outcome"))
        return data

    def snapshot(self) -> dict[str, Any]:
        """返回完整、可 JSON 序列化的状态快照（深拷贝，供并发请求安全使用）。"""
        with self._lock:
            port_groups: list[dict[str, Any]] = []
            for port in PORTS:
                for group in GROUPS:
                    key = self._key(port["id"], group["id"])
                    active_rid = self.active_round.get(key)
                    last_rid = self.last_round.get(key)
                    port_groups.append({
                        "key": f"{port['id']}|{group['id']}",
                        "port_id": port["id"],
                        "port_name": port["name"],
                        "port_label": port["label"],
                        "location": port["location"],
                        "group_id": group["id"],
                        "group_addr": group["addr"],
                        "group_name": group["name"],
                        "group_color": group["color"],
                        "tracked": self.tracked[key],
                        "forwarding": bool(self.forwarding[key]),
                        "active_round": self._round_dict(self.rounds[active_rid])
                        if active_rid else None,
                        "last_round": self._round_dict(self.rounds[last_rid])
                        if last_rid else None,
                    })

            desired_set = set(self.hw_desired_keys)
            installed_set = set(self.hw_installed_keys)
            active_job = (self.hw_writes_by_id.get(self.hw_active_write_id)
                          if self.hw_active_write_id else None)
            hw_payload = {
                "duration": float(self.config["hw_write_duration"]),
                "fail_armed": bool(self.hw_fail_armed),
                "desired_version": self.hw_desired_version,
                "installed_version": self.hw_installed_version,
                "synced": self._hw_hardware_path_enabled(),
                "converged": bool(self.hw_converged),
                "desired_keys": list(self.hw_desired_keys),
                "installed_keys": sorted(installed_set),
                "pending_keys": sorted(desired_set - installed_set),
                "stale_keys": sorted(installed_set - desired_set),
                "active_write": copy.deepcopy(active_job) if active_job else None,
                "writes": [copy.deepcopy(w) for w in reversed(self.hw_writes)],
                "last_resume_t": self.hw_last_resume_t,
                "last_resume_clock": self.hw_last_resume_clock,
                "resume_count": self.stats["hw_resume_count"],
                "write_started": self.stats["hw_write_started"],
                "write_success": self.stats["hw_write_success"],
                "write_failed": self.stats["hw_write_failed"],
                "retry_count": self.stats["hw_retry_count"],
            }

            payload = {
                "now": round(self.now, 3),
                "clock_text": format_clock(self.now),
                "config": dict(self.config),
                "limits": {k: list(v) for k, v in LIMITS.items()},
                "groups": [dict(g) for g in GROUPS],
                "ports": [dict(p) for p in PORTS],
                "terminals": [t.to_dict() for t in self.terminals],
                "port_groups": port_groups,
                "rounds": [self._round_dict(self.rounds[rid]) for rid in self.round_order],
                "events": copy.deepcopy(self.events),
                "frames": [copy.deepcopy(f) for f in reversed(self.frames)],
                "stats": dict(self.stats),
                "pending_timers": len(self._heap),
                "hw": hw_payload,
                "scenarios": [{"id": k, **v} for k, v in SCENARIOS.items()],
            }
            return copy.deepcopy(payload)
