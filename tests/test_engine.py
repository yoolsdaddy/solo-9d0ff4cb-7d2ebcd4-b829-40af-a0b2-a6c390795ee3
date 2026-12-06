"""离组演练引擎的单元 / 场景测试（标准库 unittest，无第三方依赖）。

运行：
    python3 -m unittest discover -s tests -v
或使用项目虚拟环境：
    /tmp/drill-venv/bin/python -m unittest discover -s tests -v
"""

import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import (  # noqa: E402
    DEFAULT_CONFIG,
    DrillEngine,
    EngineError,
    format_clock,
)


class EngineTestBase(unittest.TestCase):
    def setUp(self):
        self.engine = DrillEngine()

    def round_for(self, port_id, group_id="g-main"):
        snap = self.engine.snapshot()
        pg = next(p for p in snap["port_groups"]
                  if p["port_id"] == port_id and p["group_id"] == group_id)
        return pg["last_round"], pg


class TestInitialState(EngineTestBase):
    def test_topology_and_clock(self):
        snap = self.engine.snapshot()
        self.assertEqual(snap["now"], 0.0)
        self.assertEqual(snap["clock_text"], "08:00:00.0")
        self.assertEqual(len(snap["terminals"]), 8)
        self.assertEqual(len(snap["ports"]), 4)
        self.assertEqual(snap["config"], DEFAULT_CONFIG)
        # 初始样例终端全部在组
        self.assertTrue(all(t["member"] for t in snap["terminals"]))
        # 有终端的端口-组组合初始转发；无终端的组合标记 absent
        p1main = next(p for p in snap["port_groups"] if p["key"] == "p1|g-main")
        p3main = next(p for p in snap["port_groups"] if p["key"] == "p3|g-main")
        p3sem = next(p for p in snap["port_groups"] if p["key"] == "p3|g-seminar")
        self.assertTrue(p1main["tracked"] and p1main["forwarding"])
        self.assertFalse(p3main["tracked"] and p3main["forwarding"])
        self.assertTrue(p3sem["tracked"] and p3sem["forwarding"])
        self.assertTrue(any(e["kind"] == "system" for e in snap["events"]))

    def test_clock_format(self):
        self.assertEqual(format_clock(0), "08:00:00.0")
        self.assertEqual(format_clock(1.5), "08:00:01.5")
        self.assertEqual(format_clock(3661.25), "09:01:01.2")


class TestSamePortKeep(EngineTestBase):
    """核心诉求：一台退出，同端口其他接收机延时回报后继续看。"""

    def test_remaining_members_report_in_window_and_stream_continues(self):
        e = self.engine
        e.leave("t-a1")  # P1 投影离组，t0=0，查询立即发出
        r, pg = self.round_for("p1")
        self.assertEqual(r["status"], "verifying")
        self.assertEqual(r["start_t"], 0.0)
        self.assertEqual(r["query_t"], 0.0)
        self.assertEqual(r["response_deadline"], 3.0)
        self.assertEqual(r["stop_at_t"], 8.0)
        self.assertTrue(pg["active_round"])

        # T+0.7：学生机02（延时 0.7s）回报，落在 W=3s 窗口内
        e.advance(0.7)
        r, pg = self.round_for("p1")
        self.assertEqual(r["status"], "kept")
        self.assertEqual(r["outcome"], "report")
        self.assertAlmostEqual(r["end_t"], 0.7, places=3)
        self.assertTrue(pg["forwarding"], "核对通过后端口必须继续转发")
        accepted = [rp for rp in r["reports"] if rp["accepted"]]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["terminal_id"], "t-a3")

        # 继续推进，其他终端的迟到定时回报不应再改变结论，也不应停转
        e.advance(5.0)
        r, pg = self.round_for("p1")
        self.assertEqual(r["status"], "kept")
        self.assertTrue(pg["forwarding"])
        self.assertEqual(e.stats["stop_count"], 0)

        # 发帧：P1 仍送达，且收件终端是剩下的 t-a2/t-a3
        frame = e.send_frame("g-main")
        p1 = next(d for d in frame["deliveries"] if d["port_id"] == "p1")
        self.assertEqual(p1["state"], "delivered")
        self.assertEqual(set(p1["member_ids"]), {"t-a2", "t-a3"})
        # g-main 相关端口 P1/P2/P4 都在初始成员状态
        self.assertEqual(frame["delivered_ports"], 3)
        self.assertEqual(frame["candidate_ports"], 3)

        # 时间线里能查到 query 与 keep 事件
        kinds = [ev["kind"] for ev in e.snapshot()["events"]]
        self.assertIn("query", kinds)
        self.assertIn("keep", kinds)


class TestAllLeaveStop(EngineTestBase):
    def test_no_report_stops_exactly_at_first_leave_plus_deadline(self):
        e = self.engine
        e.leave("t-a1")
        e.leave("t-a2")
        e.leave("t-a3")  # 同轮三条离组，同一时刻 T+0
        r, _ = self.round_for("p1")
        self.assertEqual(r["leave_count"], 3)
        self.assertEqual(len(r["leaves"]), 3)
        self.assertEqual(r["start_t"], 0.0)

        # 推进到应答窗口结束：仍未停转
        e.advance(3.0)
        r, pg = self.round_for("p1")
        self.assertEqual(r["status"], "verifying")
        self.assertTrue(pg["forwarding"])
        self.assertIsNotNone(r["window_end_t"])

        # 回报定时器触发时终端均已离组 -> 无效
        e.advance(1.0)  # 到 T+4，覆盖 0.7/2.0 的回报
        r, pg = self.round_for("p1")
        self.assertEqual(r["status"], "verifying")
        self.assertTrue(all(not rp["accepted"] for rp in r["reports"]))

        # 到停转时限 T+8 准点停
        e.advance(4.0)  # 到 T+8
        r, pg = self.round_for("p1")
        self.assertEqual(r["status"], "stopped")
        self.assertEqual(r["outcome"], "no_report")
        self.assertAlmostEqual(r["stop_t"], 8.0, places=3)
        self.assertFalse(pg["forwarding"])

        stop_events = [ev for ev in e.snapshot()["events"] if ev["kind"] == "stop"]
        self.assertEqual(len(stop_events), 1)
        self.assertIn("T+0.0s", stop_events[0]["message"])
        self.assertIn("T+8.0s", stop_events[0]["message"])

        # 停转后发帧：P1 不送达，P2/P4 正常
        frame = e.send_frame("g-main")
        p1 = next(d for d in frame["deliveries"] if d["port_id"] == "p1")
        self.assertEqual(p1["state"], "stopped")
        self.assertIn("已", p1["reason"])
        delivered = {d["port_id"] for d in frame["deliveries"] if d["delivered"]}
        self.assertEqual(delivered, {"p2", "p4"})

    def test_later_leave_reuses_first_leave_anchor(self):
        """T+0 首离，T+2 后续离组；停转点必须仍是 T+0+D=6 而不是 T+8。"""
        e = self.engine
        e.update_config(1.0, 6.0)
        e.set_terminal_delay("t-a2", 3.0)
        e.set_terminal_delay("t-a3", 3.0)  # 都落在 W=1s 窗口外
        e.leave("t-a1")                     # t0 = 0
        e.advance(2.0)                      # T+2：窗口结束，无有效回报
        e.leave("t-a2")                      # 同轮后续离组 @2
        r, _ = self.round_for("p1")
        self.assertEqual(r["leave_count"], 2)
        self.assertEqual(r["start_t"], 0.0)
        self.assertEqual(r["stop_at_t"], 6.0)

        e.advance(4.0)                       # 到 T+6 -> 停
        r, pg = self.round_for("p1")
        self.assertEqual(r["status"], "stopped")
        self.assertAlmostEqual(r["stop_t"], 6.0, places=3)
        self.assertFalse(pg["forwarding"])


class TestJoinAndRestore(EngineTestBase):
    def test_join_during_verification_ends_round(self):
        e = self.engine
        e.leave("t-b1")                      # P2，剩余 t-b2 延时 2.6
        e.advance(0.5)
        e.join("t-b1")                       # 核对期间重新入组 @0.5
        r, pg = self.round_for("p2")
        self.assertEqual(r["status"], "kept")
        self.assertEqual(r["outcome"], "join")
        self.assertAlmostEqual(r["end_t"], 0.5, places=3)
        self.assertTrue(pg["forwarding"])

        e.advance(10.0)                      # 覆盖原 2.6s 回报与 8s 停转
        r, pg = self.round_for("p2")
        self.assertEqual(r["status"], "kept")
        self.assertTrue(pg["forwarding"])
        self.assertEqual(e.stats["stop_count"], 0)
        self.assertTrue(any(ev["kind"] == "keep" and ev["outcome"] == "join"
                            for ev in e.snapshot()["events"]))

        frame = e.send_frame("g-main")
        p2 = next(d for d in frame["deliveries"] if d["port_id"] == "p2")
        self.assertEqual(p2["state"], "delivered")

    def test_join_after_stop_restores_immediately(self):
        e = self.engine
        e.leave("t-d1")                      # P4 唯一成员
        e.advance(8.0)                       # T+8 停转
        r, pg = self.round_for("p4")
        self.assertEqual(r["status"], "stopped")
        self.assertFalse(pg["forwarding"])

        frame = e.send_frame("g-main")
        p4 = next(d for d in frame["deliveries"] if d["port_id"] == "p4")
        self.assertEqual(p4["state"], "stopped")

        e.join("t-d1")                       # 停转后入组，不推进时钟
        _, pg = self.round_for("p4")
        self.assertTrue(pg["forwarding"])
        restores = [ev for ev in e.snapshot()["events"] if ev["kind"] == "restore"]
        self.assertEqual(len(restores), 1)
        self.assertAlmostEqual(restores[0]["t"], 8.0, places=3)

        # 同一时刻立即发帧：P4 已恢复投递
        frame = e.send_frame("g-main")
        p4 = next(d for d in frame["deliveries"] if d["port_id"] == "p4")
        self.assertEqual(p4["state"], "delivered")
        self.assertEqual(p4["member_ids"], ["t-d1"])


class TestAnswerWindow(EngineTestBase):
    def test_late_report_beyond_window_is_rejected(self):
        e = self.engine
        e.update_config(1.0, 5.0)
        e.set_terminal_delay("t-b2", 2.6)
        e.leave("t-b1")
        e.advance(6.0)
        r, pg = self.round_for("p2")
        self.assertEqual(r["status"], "stopped")
        self.assertAlmostEqual(r["stop_t"], 5.0, places=3)
        self.assertFalse(pg["forwarding"])
        late = [rp for rp in r["reports"] if rp["terminal_id"] == "t-b2"]
        self.assertEqual(len(late), 1)
        self.assertFalse(late[0]["accepted"])
        self.assertEqual(late[0]["reason"], "beyond-window")

    def test_delay_zero_answers_immediately(self):
        e = self.engine
        e.set_terminal_delay("t-a3", 0.0)
        e.leave("t-a1")
        e.advance(0.01)
        r, _ = self.round_for("p1")
        self.assertEqual(r["status"], "kept")
        self.assertEqual(r["outcome"], "report")


class TestConfigAndValidation(EngineTestBase):
    def test_deadline_must_be_at_least_window(self):
        with self.assertRaises(EngineError):
            self.engine.update_config(5.0, 3.0)

    def test_range_and_type_validation(self):
        with self.assertRaises(EngineError):
            self.engine.update_config(0.01, 8.0)
        with self.assertRaises(EngineError):
            self.engine.update_config(3.0, 999)
        with self.assertRaises(EngineError):
            self.engine.update_config("abc", 8.0)
        with self.assertRaises(EngineError):
            self.engine.set_terminal_delay("t-a1", -1)
        with self.assertRaises(EngineError):
            self.engine.advance(-2)
        with self.assertRaises(EngineError):
            self.engine.leave("not-a-terminal")

    def test_duplicate_membership_actions_rejected(self):
        with self.assertRaises(EngineError):
            self.engine.leave("t-a1")
            self.engine.leave("t-a1")  # 已离组
        self.engine.join("t-a1")
        with self.assertRaises(EngineError):
            self.engine.join("t-a1")  # 已在组


class TestClockNext(EngineTestBase):
    def test_advance_to_next_walks_timers(self):
        e = self.engine
        # 没有任何离组 -> 没有定时事件
        out = e.advance_to_next()
        self.assertFalse(out["advanced"])

        e.leave("t-d1")  # 无剩余成员：只有 window_end@3 与 stop_check@8
        out = e.advance_to_next()
        self.assertTrue(out["advanced"])
        self.assertAlmostEqual(e.snapshot()["now"], 3.0, places=3)
        r, _ = self.round_for("p4")
        self.assertEqual(r["status"], "verifying")  # 窗口结束但未停

        out = e.advance_to_next()
        self.assertAlmostEqual(e.snapshot()["now"], 8.0, places=3)
        r, _ = self.round_for("p4")
        self.assertEqual(r["status"], "stopped")


class TestFrames(EngineTestBase):
    def test_frame_per_group_port_coverage(self):
        f_main = self.engine.send_frame("g-main")
        main_states = {d["port_id"]: d["state"] for d in f_main["deliveries"]}
        self.assertEqual(main_states, {"p1": "delivered", "p2": "delivered",
                                       "p3": "absent", "p4": "delivered"})
        f_sem = self.engine.send_frame("g-seminar")
        sem_states = {d["port_id"]: d["state"] for d in f_sem["deliveries"]}
        self.assertEqual(sem_states, {"p1": "absent", "p2": "absent",
                                      "p3": "delivered", "p4": "absent"})
        # 帧记录进入快照（最新在前）
        snap = self.engine.snapshot()
        self.assertEqual(len(snap["frames"]), 2)
        self.assertEqual(snap["frames"][0]["id"], "F0002")

    def test_frame_default_group(self):
        f = self.engine.send_frame()
        self.assertEqual(f["group_id"], "g-main")


class TestScenarios(EngineTestBase):
    def test_all_builtin_scenarios(self):
        expectations = {
            "keep-after-leave": lambda s: (
                s["snapshot"]["port_groups"] and
                next(p for p in s["snapshot"]["port_groups"] if p["key"] == "p1|g-main")
                ["last_round"]["outcome"] == "report"),
            "all-leave-stop": lambda s: (
                next(p for p in s["snapshot"]["port_groups"] if p["key"] == "p1|g-main")
                ["last_round"]["status"] == "stopped"),
            "join-during-check": lambda s: (
                next(p for p in s["snapshot"]["port_groups"] if p["key"] == "p2|g-main")
                ["last_round"]["outcome"] == "join"),
            "restore-after-stop": lambda s: (
                next(p for p in s["snapshot"]["port_groups"] if p["key"] == "p4|g-main")
                ["forwarding"] is True),
            "late-report": lambda s: (
                next(p for p in s["snapshot"]["port_groups"] if p["key"] == "p2|g-main")
                ["last_round"]["status"] == "stopped"),
        }
        for name, check in expectations.items():
            result = self.engine.run_scenario(name)
            self.assertEqual(len(result["steps"]) >= 4, True, name)
            self.assertTrue(check(result), f"剧本 {name} 断言失败")
            # 每个剧本都应留下查询事件与帧事件
            kinds = [e["kind"] for e in result["snapshot"]["events"]]
            self.assertIn("query", kinds, name)
            self.assertIn("frame", kinds, name)

    def test_unknown_scenario(self):
        with self.assertRaises(EngineError):
            self.engine.run_scenario("nope")

    def test_scenario_resets_previous_state(self):
        self.engine.leave("t-d1")  # P4 唯一成员 -> 超时停转
        self.engine.advance(8)
        self.assertEqual(self.engine.stats["stop_count"], 1)
        self.engine.run_scenario("keep-after-leave")
        snap = self.engine.snapshot()
        # 剧本内部先 reset 到 0（清掉前面 P4 的停转），再推进 +1s 完成演示
        self.assertAlmostEqual(snap["now"], 1.0, places=3)
        self.assertEqual(snap["stats"]["stop_count"], 0)
        self.assertEqual(len(snap["rounds"]), 1)  # 只有剧本 A 自己的一轮
        by_id = {t["id"]: t for t in snap["terminals"]}
        self.assertTrue(by_id["t-d1"]["member"])   # 剧本前的离组被 reset 还原
        self.assertFalse(by_id["t-a1"]["member"])   # 剧本 A 中 t-a1 确实离组


class TestConcurrency(EngineTestBase):
    def test_mixed_threads_do_not_corrupt_state(self):
        e = self.engine
        errors = []

        def worker(i):
            try:
                if i % 3 == 0:
                    # 多线程下同一终端的状态切换可能被别的线程抢先，
                    # 业务冲突（EngineError）属于预期，关键是状态不损坏。
                    try:
                        e.leave("t-d1")
                    except EngineError:
                        pass
                    try:
                        e.join("t-d1")
                    except EngineError:
                        pass
                elif i % 3 == 1:
                    e.advance(0.25)
                else:
                    e.send_frame("g-main")
                e.snapshot()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(worker, range(30)))
        self.assertEqual(errors, [])
        snap = e.snapshot()
        self.assertGreaterEqual(snap["now"], 0.0)
        # 快照可 JSON 序列化
        import json
        json.dumps(snap, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
