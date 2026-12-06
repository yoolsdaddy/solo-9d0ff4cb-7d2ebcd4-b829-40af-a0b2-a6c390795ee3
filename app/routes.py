"""HTTP / JSON 路由：页面 + 演练控制 API。"""

from flask import Blueprint, current_app, jsonify, render_template, request

from .engine import EngineError

bp = Blueprint("main", __name__)


def engine():
    return current_app.extensions["drill_engine"]


def json_body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def error_response(exc: EngineError):
    return jsonify({"ok": False, "error": str(exc)}), 400


# ---------------------------------------------------------------- 页面
@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/api/health")
def health():
    return jsonify({
        "ok": True,
        "service": "multicast-leave-drill",
        "engine": "igmp-leave-state-machine",
        "now": engine().snapshot()["now"],
    })


@bp.get("/api/state")
def get_state():
    return jsonify(engine().snapshot())


# ---------------------------------------------------------------- 参数
@bp.post("/api/config")
def set_config():
    data = json_body()
    try:
        snapshot = engine().update_config(
            data.get("response_window"), data.get("stop_deadline"),
            data.get("hw_write_duration"),
        )
    except EngineError as exc:
        return error_response(exc)
    return jsonify({"ok": True, "snapshot": snapshot})


@bp.post("/api/terminals/<terminal_id>/delay")
def set_delay(terminal_id: str):
    data = json_body()
    try:
        snapshot = engine().set_terminal_delay(terminal_id, data.get("delay"))
    except EngineError as exc:
        return error_response(exc)
    return jsonify({"ok": True, "snapshot": snapshot})


# ---------------------------------------------------------------- 终端动作
@bp.post("/api/terminals/<terminal_id>/join")
def terminal_join(terminal_id: str):
    try:
        result = engine().join(terminal_id)
    except EngineError as exc:
        return error_response(exc)
    return jsonify(result)


@bp.post("/api/terminals/<terminal_id>/leave")
def terminal_leave(terminal_id: str):
    try:
        result = engine().leave(terminal_id)
    except EngineError as exc:
        return error_response(exc)
    return jsonify(result)


# ---------------------------------------------------------------- 时钟
@bp.post("/api/clock/advance")
def clock_advance():
    data = json_body()
    try:
        result = engine().advance(data.get("seconds", 1.0))
    except EngineError as exc:
        return error_response(exc)
    return jsonify(result)


@bp.post("/api/clock/next")
def clock_next():
    return jsonify(engine().advance_to_next())


@bp.post("/api/clock/reset")
def clock_reset():
    snapshot = engine().reset()
    return jsonify({"ok": True, "snapshot": snapshot})


# ---------------------------------------------------------------- 帧
@bp.post("/api/frame")
def send_frame():
    data = json_body()
    try:
        frame = engine().send_frame(data.get("group_id"))
    except EngineError as exc:
        return error_response(exc)
    return jsonify({"ok": True, "frame": frame, "snapshot": engine().snapshot()})


# ---------------------------------------------------------------- 硬件写表
@bp.post("/api/hw/fail-arm")
def hw_fail_arm():
    """打开 / 关闭“下一笔写表失败”的一次性故障注入。"""
    data = json_body()
    try:
        snapshot = engine().arm_hw_failure(data.get("armed", True))
    except EngineError as exc:
        return error_response(exc)
    return jsonify({"ok": True, "snapshot": snapshot})


@bp.post("/api/hw/retry")
def hw_retry():
    """重试指定失败写表（body 可带 ``write_id``；缺省重试最近一笔失败）。"""
    data = json_body()
    try:
        write = engine().retry_hw_write(data.get("write_id"))
    except EngineError as exc:
        return error_response(exc)
    return jsonify({"ok": True, "write": write, "snapshot": engine().snapshot()})


# ---------------------------------------------------------------- 剧本
@bp.post("/api/scenario/<name>")
def run_scenario(name: str):
    try:
        result = engine().run_scenario(name)
    except EngineError as exc:
        return error_response(exc)
    return jsonify({"ok": True, "scenario": result, "snapshot": result["snapshot"]})
