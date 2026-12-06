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

    print(f"\n共 {checks} 项核验，失败 {len(failures)} 项。")
    if failures:
        print("失败项：" + "；".join(failures))
        return 1
    print("全部端到端核验通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
