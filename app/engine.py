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
``report / window_end / stop_check`` 三类定时事件。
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
}

LIMITS = {
    "response_window": (0.2, 60.0),
    "stop_deadline": (0.2, 120.0),
    "answer_delay": (0.0, 30.0),
    "advance": (0.0, 3600.0),
}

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
            }

            self._add_event(
                "system",
                "演练环境已初始化：4 个交换机端口、8 台样例终端全部入组，虚拟时钟归零（08:00:00.0）。",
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
                     stop_deadline: Any = None) -> dict[str, Any]:
        """更新应答时长 / 停转时限；只对**之后新建**的核对轮次生效。"""
        with self._lock:
            cfg = dict(self.config)
            if response_window is not None:
                cfg["response_window"] = self._number(
                    response_window, "应答时长", *LIMITS["response_window"])
            if stop_deadline is not None:
                cfg["stop_deadline"] = self._number(
                    stop_deadline, "停转时限", *LIMITS["stop_deadline"])
            if cfg["stop_deadline"] < cfg["response_window"] - 1e-9:
                raise EngineError("停转时限不能小于应答时长：应答窗口必须包含在停转时限之内。")
            self.config = cfg
            self._add_event(
                "config",
                f"演练参数已更新：应答时长 W={cfg['response_window']:g}s，"
                f"停转时限 D={cfg['stop_deadline']:g}s（对新一轮核对生效）。",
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

    # ------------------------------------------------------------- 样例帧
    def send_frame(self, group_id: Optional[str] = None) -> dict[str, Any]:
        """发送一帧样例直播数据，返回各端口投递结果（即时，不推进时钟）。"""
        with self._lock:
            gid = group_id or GROUPS[0]["id"]
            group = self._group(gid)
            now = self.now
            self.frame_seq += 1
            fid = f"F{self.frame_seq:04d}"

            deliveries: list[dict[str, Any]] = []
            delivered_ports = 0
            for port in PORTS:
                key = self._key(port["id"], gid)
                has_topology = self.tracked[key]
                fwd = bool(self.forwarding[key])
                members = [t for t in self.terminals
                           if t.port_id == port["id"] and t.group_id == gid and t.member]
                rnd = self._active_round(key)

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
                    "member_ids": [t.id for t in members],
                    "member_names": [t.name for t in members],
                })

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
            }
            self.frames.append(frame)
            if len(self.frames) > MAX_FRAMES:
                del self.frames[: len(self.frames) - MAX_FRAMES]
            self.stats["frame_count"] += 1
            self.stats["frame_port_deliveries"] += delivered_ports

            self._add_event(
                "frame",
                f"发出一帧样例直播数据 {fid}（{group['addr']} {group['name']}，1400B）："
                f"送达 {delivered_ports}/{frame['candidate_ports']} 个相关端口"
                f"（全部 4 个端口中 {delivered_ports} 个收到）。",
                frame_id=fid, group_id=gid,
                delivered_ports=delivered_ports,
            )
            return frame

    @staticmethod
    def _outcome_text(outcome: Optional[str]) -> str:
        return {"report": "成员回报", "join": "核对期新入组",
                "no_report": "无人回报"}.get(outcome or "", outcome or "")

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
                "scenarios": [{"id": k, **v} for k, v in SCENARIOS.items()],
            }
            return copy.deepcopy(payload)
