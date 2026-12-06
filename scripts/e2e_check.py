#!/usr/bin/env python3
"""对正在运行的演练服务做端到端冒烟核验（只用标准库）。

用法：
    python3 scripts/e2e_check.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:5000

覆盖题目最关键的几条路径：
  1. 同端口一台离组、其余终端延时回报 -> 继续送流，帧仍到该端口；
  2. 同端口全部离组且无回报 -> 自首条离组起 D 秒准点停转，帧不再送达；
  3. 停转后入组 -> 立即恢复；
  4. 一键剧本接口可用。
"""

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:5000"
failures: list[str] = []
checks = 0


def call(method: str, path: str, body=None):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def check(name: str, condition: bool, detail: str = ""):
    global checks
    checks += 1
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(name)


def pg(snapshot, key):
    return next(p for p in snapshot["port_groups"] if p["key"] == key)


def delivery(frame, port_id):
    return next(d for d in frame["deliveries"] if d["port_id"] == port_id)


def main() -> int:
    status, health = call("GET", "/api/health")
    check("健康检查 200 且 ok", status == 200 and health.get("ok") is True, f"status={status} body={health}")

    # 首页是 HTML，单独取文本核验
    with urllib.request.urlopen(BASE + "/", timeout=10) as resp:
        html = resp.read().decode("utf-8")
    check("首页包含演练台标题与脚本引用",
          "离组演练台" in html and "/static/js/app.js" in html and "/static/css/style.css" in html)

    # ---- 路径 1：同端口他机继续看 -------------------------------------
    call("POST", "/api/clock/reset")
    call("POST", "/api/config", {"response_window": 3.0, "stop_deadline": 8.0})
    status, leave = call("POST", "/api/terminals/t-a1/leave")
    check("P1 投影离组返回轮次", status == 200 and leave["round"]["status"] == "verifying",
          f"status={status}")
    check("查询时刻=首离时刻 T+0", leave["round"]["query_t"] == 0.0)

    status, adv = call("POST", "/api/clock/advance", {"seconds": 1.0})
    snap = adv["snapshot"]
    p1 = pg(snap, "p1|g-main")
    r = p1["last_round"]
    check("推进 1s 后 P1 核对通过（成员回报）",
          r["status"] == "kept" and r["outcome"] == "report" and abs(r["end_t"] - 0.7) < 0.01,
          f"round={r}")
    check("P1 仍在转发", p1["forwarding"] is True)

    status, fr = call("POST", "/api/frame", {"group_id": "g-main"})
    frame = fr["frame"]
    d1 = delivery(frame, "p1")
    check("样例帧送达 P1 且收件人为剩余两台学生机",
          d1["state"] == "delivered" and set(d1["member_ids"]) == {"t-a2", "t-a3"},
          f"delivery={d1}")
    check("帧送达 3 个相关端口（P1/P2/P4）", frame["delivered_ports"] == 3,
          f"delivered={frame['delivered_ports']}")
    query_events = [e for e in snap["events"] if e["kind"] == "query"]
    stop_events = [e for e in snap["events"] if e["kind"] == "stop"]
    check("时间线记录了查询时刻且本轮无停转", len(query_events) == 1 and not stop_events)

    # ---- 路径 2：全部离组 -> 准点停转 ----------------------------------
    call("POST", "/api/clock/reset")
    for tid in ("t-a1", "t-a2", "t-a3"):
        st, _ = call("POST", f"/api/terminals/{tid}/leave")
        assert st == 200, tid
    status, adv = call("POST", "/api/clock/advance", {"seconds": 8.0})
    p1 = pg(adv["snapshot"], "p1|g-main")
    r = p1["last_round"]
    check("P1 三轮离组共用起点且 T+8 停转",
          r["leave_count"] == 3 and r["start_t"] == 0.0 and r["status"] == "stopped"
          and abs(r["stop_t"] - 8.0) < 1e-6, f"round={r}")
    check("P1 转发状态关闭", p1["forwarding"] is False)

    status, fr = call("POST", "/api/frame", {"group_id": "g-main"})
    d1 = delivery(fr["frame"], "p1")
    check("停转后样例帧不送达 P1", d1["state"] == "stopped", f"delivery={d1}")
    delivered = {d["port_id"] for d in fr["frame"]["deliveries"] if d["delivered"]}
    check("帧仍送达 P2/P4", delivered == {"p2", "p4"}, f"delivered={delivered}")

    # 非法参数被拒
    status, bad = call("POST", "/api/config", {"response_window": 9, "stop_deadline": 3})
    check("D<W 的参数返回 400", status == 400 and bad.get("ok") is False, f"status={status}")

    # ---- 路径 3：停转后入组立即恢复 ------------------------------------
    call("POST", "/api/clock/reset")
    call("POST", "/api/terminals/t-d1/leave")
    call("POST", "/api/clock/advance", {"seconds": 8.0})
    status, join = call("POST", "/api/terminals/t-d1/join")
    p4 = pg(join["snapshot"], "p4|g-main")
    check("停转后入组立即恢复转发（未推进时钟）", p4["forwarding"] is True,
          f"pg={p4}")
    status, fr = call("POST", "/api/frame", {"group_id": "g-main"})
    d4 = delivery(fr["frame"], "p4")
    check("恢复后帧立即送达 P4", d4["state"] == "delivered" and d4["member_ids"] == ["t-d1"],
          f"delivery={d4}")

    # ---- 路径 4：剧本接口 ---------------------------------------------
    status, sc = call("POST", "/api/scenario/late-report")
    check("剧本 E（迟到回报）执行并停转 P2",
          status == 200 and sc["scenario"]["name"] == "late-report"
          and pg(sc["snapshot"], "p2|g-main")["last_round"]["status"] == "stopped",
          f"status={status}")

    # ---- 路径 5：硬件写表 —— 失败注入 + 重试 ----------------------------
    call("POST", "/api/clock/reset")
    status, cfg = call("POST", "/api/config",
                       {"response_window": 3.0, "stop_deadline": 8.0,
                        "hw_write_duration": 0.5})
    check("HW 配置：写表耗时 H=0.5s 可设置",
          status == 200 and cfg["snapshot"]["config"]["hw_write_duration"] == 0.5,
          f"status={status} body={cfg}")

    status, st = call("GET", "/api/state")
    hw0 = st["hw"]
    check("HW 初始：已装名单=当前名单且有 W0000 基线",
          hw0["synced"] and hw0["desired_keys"] == hw0["installed_keys"]
          and hw0["writes"][-1]["id"] == "W0000" and hw0["writes"][-1]["status"] == "success",
          f"hw={hw0}")

    status, arm = call("POST", "/api/hw/fail-arm", {"armed": True})
    check("HW 故障注入开关可打开", status == 200 and arm["snapshot"]["hw"]["fail_armed"] is True)

    status, nofail = call("POST", "/api/hw/retry", {})
    check("HW 无失败记录时重试返回 400", status == 400 and nofail.get("ok") is False,
          f"status={status}")

    call("POST", "/api/terminals/t-d1/leave")
    status, adv = call("POST", "/api/clock/advance", {"seconds": 8.0})
    hw = adv["snapshot"]["hw"]
    w1 = hw["active_write"]
    check("HW P4 停转自动发起 W0001（H=0.5，T+8.5 完成）",
          w1 is not None and w1["id"] == "W0001" and w1["reason"] == "stop"
          and abs(w1["finish_at"] - 8.5) < 1e-6 and w1["target_count"] == 3,
          f"active={w1}")

    status, fr = call("POST", "/api/frame", {"group_id": "g-main"})
    frame = fr["frame"]
    check("HW 写表在途：P1/P2 两份均走软件",
          frame["path_summary"] == {"hardware": 0, "software": 2}, f"summary={frame['path_summary']}")
    d4 = delivery(frame, "p4")
    check("HW 停转端口 P4 不送达且 copy_count=0",
          d4["state"] == "stopped" and d4["delivered"] is False and d4["copy_count"] == 0)

    status, adv = call("POST", "/api/clock/advance", {"seconds": 1.0})
    hw = adv["snapshot"]["hw"]
    w1 = next(w for w in hw["writes"] if w["id"] == "W0001")
    check("HW 下一笔写表按注入失败且开关一次性解除",
          w1["status"] == "failed" and w1["fail_injected"] is True
          and hw["fail_armed"] is False and hw["active_write"] is None
          and hw["installed_keys"] == hw0["installed_keys"],
          f"w1={w1} armed={hw['fail_armed']}")

    status, fr = call("POST", "/api/frame", {"group_id": "g-main"})
    p1 = delivery(fr["frame"], "p1")
    check("HW 失败后帧走软件且说明点名 W0001",
          fr["frame"]["path_summary"] == {"hardware": 0, "software": 2}
          and p1["path"] == "software" and "W0001" in (p1.get("path_reason") or ""),
          f"p1={p1}")

    status, retry = call("POST", "/api/hw/retry", {"write_id": "W0001"})
    check("HW 失败笔可重试，生成 W0002 第 2 次尝试",
          status == 200 and retry["write"]["id"] == "W0002"
          and retry["write"]["attempt"] == 2 and retry["write"]["retried_from"] == "W0001",
          f"status={status} retry={retry}")
    status, dup = call("POST", "/api/hw/retry", {"write_id": "W0001"})
    check("HW 对已重试旧笔重复重试返回 400", status == 400, f"status={status}")

    call("POST", "/api/clock/advance", {"seconds": 1.0})  # T+10，W0002@9.5 已完成
    status, state = call("GET", "/api/state")
    hw = state["hw"]
    check("HW 重试成功后名单追平并记录恢复时刻 T+9.5",
          hw["synced"] and hw["write_failed"] == 1 and hw["retry_count"] == 1
          and abs(hw["last_resume_t"] - 9.5) < 1e-6,
          f"hw={hw}")
    status, fr = call("POST", "/api/frame", {"group_id": "g-main"})
    check("HW 恢复后帧全部走硬件",
          fr["frame"]["path_summary"] == {"hardware": 2, "software": 0},
          f"summary={fr['frame']['path_summary']}")

    # ---- 路径 6：写表途中端口再变（自动补发追平） ------------------------
    call("POST", "/api/clock/reset")
    call("POST", "/api/config", {"hw_write_duration": 1.0})
    call("POST", "/api/terminals/t-d1/leave")
    call("POST", "/api/clock/advance", {"seconds": 8.0})   # T+8 停转，W0001 @9
    call("POST", "/api/clock/advance", {"seconds": 0.5})    # T+8.5，W0001 仍在途
    status, join = call("POST", "/api/terminals/t-d1/join")  # T+8.5 P4 恢复，途中再变
    hw = join["snapshot"]["hw"]
    check("HW 途中再变：仍单飞 W0001 且 mid_changes=1",
          hw["active_write"] is not None and hw["active_write"]["id"] == "W0001"
          and hw["active_write"]["mid_changes"] == 1
          and hw["active_write"]["mid_change_keys"] == ["p4|g-main"],
          f"active={hw['active_write']}")

    status, fr = call("POST", "/api/frame", {"group_id": "g-main"})
    frame = fr["frame"]
    check("HW 途中再变发帧：P1/P2/P4 三份全软件且各一份",
          frame["path_summary"] == {"hardware": 0, "software": 3}
          and sum(d["copy_count"] for d in frame["deliveries"]) == 3
          and {d["port_id"] for d in frame["deliveries"] if d["delivered"]} == {"p1", "p2", "p4"},
          f"frame={frame['path_summary']}")

    status, adv = call("POST", "/api/clock/advance", {"seconds": 0.5})  # T+9 W1 完成
    hw = adv["snapshot"]["hw"]
    check("HW 旧笔按旧快照成功后自动补发 W0002(catchup)",
          next(w for w in hw["writes"] if w["id"] == "W0001")["status"] == "success"
          and hw["active_write"] is not None and hw["active_write"]["id"] == "W0002"
          and hw["active_write"]["reason"] == "catchup"
          and abs(hw["active_write"]["finish_at"] - 10.0) < 1e-6,
          f"hw={hw}")

    status, adv = call("POST", "/api/clock/advance", {"seconds": 1.0})  # T+10 W2 完成
    hw = adv["snapshot"]["hw"]
    check("HW 补发成功：T+10 追平并恢复硬件",
          hw["synced"] and abs(hw["last_resume_t"] - 10.0) < 1e-6
          and next(w for w in hw["writes"] if w["id"] == "W0002")["status"] == "success",
          f"hw={hw}")
    status, fr = call("POST", "/api/frame", {"group_id": "g-main"})
    frame = fr["frame"]
    check("HW 追平后最终帧 3 端口全硬件、总份数=3",
          frame["path_summary"] == {"hardware": 3, "software": 0}
          and sum(d["copy_count"] for d in frame["deliveries"]) == 3,
          f"frame={frame['path_summary']}")

    # 新剧本 F/G 可执行且关键结果正确
    status, sf = call("POST", "/api/scenario/hw-lag-mid-change")
    check("剧本 F（写表途中再变）执行并 T+12 恢复",
          status == 200 and sf["snapshot"]["hw"]["last_resume_t"] == 12.0
          and sf["snapshot"]["hw"]["synced"], f"status={status}")
    status, sg = call("POST", "/api/scenario/hw-write-fail-retry")
    check("剧本 G（失败重试）执行且 W0001 failed / W0002 success",
          status == 200 and sg["snapshot"]["hw"]["last_resume_t"] == 10.0
          and any(w["id"] == "W0001" and w["status"] == "failed" for w in sg["snapshot"]["hw"]["writes"])
          and any(w["id"] == "W0002" and w["status"] == "success" for w in sg["snapshot"]["hw"]["writes"]),
          f"status={status}")

    # 页面包含硬件写表区块与新脚本逻辑
    with urllib.request.urlopen(BASE + "/", timeout=10) as resp:
        html2 = resp.read().decode("utf-8")
    check("首页包含硬件写表卡片与过滤项",
          "硬件写表演练" in html2 and "hwWriteLog" in html2
          and "data-filter=\"hardware\"" in html2 and "api/hw/retry" in html2)

    print(f"\n共 {checks} 项核验，失败 {len(failures)} 项。")
    if failures:
        print("失败项：" + "；".join(failures))
        return 1
    print("全部端到端核验通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
