"""硬件写表子系统的单元测试（标准库 unittest，无第三方依赖）。

重点覆盖题目要求的两条自测路径：
  * 写表途中端口再变（旧笔按旧快照完成 -> 自动补发 -> 最终追平，路径切换）；
  * 指定下一笔写表失败 -> 写表结果 failed -> 重试 -> 成功并恢复硬件转发。
另外覆盖初始同步、写表耗时/参数校验、重试校验、每帧每端口仅一份等不变量，
以及内置剧本 F/G。
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import DrillEngine, EngineError  # noqa: E402

G_MAIN = "g-main"
P4_MAIN = "p4|g-main"
P1_MAIN = "p1|g-main"
P2_MAIN = "p2|g-main"
P3_SEM = "p3|g-seminar"

INITIAL_KEYS = sorted([P1_MAIN, P2_MAIN, P4_MAIN, P3_SEM])
AFTER_P4_STOP = sorted([P1_MAIN, P2_MAIN, P3_SEM])


class HwTestBase(unittest.TestCase):
    def setUp(self):
        self.e = DrillEngine()

    def hw(self):
        return self.e.snapshot()["hw"]

    def write(self, wid):
        return next(w for w in self.hw()["writes"] if w["id"] == wid)

    def frame(self, group=G_MAIN):
        return self.e.send_frame(group)

    def delivered(self, frame):
        return {d["port_id"]: d for d in frame["deliveries"] if d["delivered"]}


class TestInitialHardwareState(HwTestBase):
    def test_baseline_table_matches_initial_list_and_frames_go_hardware(self):
        hw = self.hw()
        self.assertEqual(hw["desired_keys"], INITIAL_KEYS)
        self.assertEqual(hw["installed_keys"], INITIAL_KEYS)
        self.assertTrue(hw["synced"])
        self.assertIsNone(hw["active_write"])
        # W0000 基线一笔成功
        base = hw["writes"][-1]
        self.assertEqual(base["id"], "W0000")
        self.assertEqual(base["status"], "success")
        self.assertEqual(base["reason"], "baseline")
        self.assertEqual(base["target_keys"], INITIAL_KEYS)

        f = self.frame()
        self.assertEqual(f["data_path"], "hardware")
        self.assertEqual(f["path_summary"], {"hardware": 3, "software": 0})
        for d in f["deliveries"]:
            if d["delivered"]:
                self.assertEqual(d["path"], "hardware")
                self.assertEqual(d["copy_count"], 1)
                self.assertIn("硬件已装名单", d["path_reason"])

        f_sem = self.frame("g-seminar")
        p3 = self.delivered(f_sem)["p3"]
        self.assertEqual(p3["path"], "hardware")
        self.assertEqual(f_sem["path_summary"], {"hardware": 1, "software": 0})

    def test_hw_duration_config_validation(self):
        self.e.update_config(hw_write_duration=1.5)
        self.assertEqual(self.hw()["duration"], 1.5)
        for bad in (0.01, 31, "abc", -1):
            with self.assertRaises(EngineError):
                self.e.update_config(hw_write_duration=bad)
        # 只影响之后新建的写表：先把 H 调成 5，停转产生的写表耗时应为 5
        self.e.update_config(hw_write_duration=5.0)
        self.e.leave("t-d1")
        self.e.advance(8.0)  # T+8 停转，W0001 预计 T+13 完成
        w = self.write("W0001")
        self.assertEqual(w["duration"], 5.0)
        self.assertAlmostEqual(w["finish_at"], 13.0, places=3)


class TestStopTriggersWriteAndPathSwitch(HwTestBase):
    def test_stop_write_lag_then_converge_restores_hardware(self):
        e = self.e
        e.update_config(3.0, 8.0, 2.0)
        e.leave("t-d1")
        e.advance(8.0)  # T+8 P4 停转

        hw = self.hw()
        self.assertFalse(hw["synced"])
        self.assertEqual(hw["desired_keys"], AFTER_P4_STOP)
        self.assertEqual(hw["installed_keys"], INITIAL_KEYS)  # 旧表仍含 P4
        self.assertEqual(hw["stale_keys"], [P4_MAIN])
        self.assertIsNotNone(hw["active_write"])
        w1 = hw["active_write"]
        self.assertEqual(w1["id"], "W0001")
        self.assertEqual(w1["reason"], "stop")
        self.assertEqual(w1["status"], "pending")
        self.assertAlmostEqual(w1["created_t"], 8.0, places=3)
        self.assertAlmostEqual(w1["finish_at"], 10.0, places=3)
        self.assertEqual(w1["target_keys"], AFTER_P4_STOP)

        # 停转瞬间发帧：P4 不送达；P1/P2 因表未同步走软件，每端口一份
        f = self.frame()
        got = self.delivered(f)
        self.assertEqual(set(got), {"p1", "p2"})
        self.assertEqual(f["path_summary"], {"hardware": 0, "software": 2})
        self.assertTrue(all(d["copy_count"] == (1 if d["delivered"] else 0)
                            for d in f["deliveries"]))
        p1 = got["p1"]
        self.assertEqual(p1["path"], "software")
        self.assertIn("W0001", p1["path_reason"])

        # 推进到写表完成 T+10：成功装新名单 -> 同步 -> 记录恢复时刻
        e.advance(2.0)
        hw = self.hw()
        self.assertTrue(hw["synced"])
        self.assertEqual(hw["installed_keys"], AFTER_P4_STOP)
        self.assertIsNone(hw["active_write"])
        self.assertAlmostEqual(hw["last_resume_t"], 10.0, places=3)
        self.assertEqual(hw["last_resume_clock"], "08:00:10.0")
        self.assertEqual(hw["resume_count"], 1)
        self.assertEqual(self.write("W0001")["status"], "success")
        self.assertEqual(e.stats["hw_write_success"], 1)

        f = self.frame()
        self.assertEqual(f["data_path"], "hardware")
        self.assertEqual(f["path_summary"], {"hardware": 2, "software": 0})
        self.assertEqual(set(self.delivered(f)), {"p1", "p2"})

        # 时间线有完整的 名单变更/写表开始/成功/恢复硬件 事件
        kinds = [ev["kind"] for ev in e.snapshot()["events"]]
        for kind in ("hw_change", "hw_write", "hw_write_ok", "hw_resume"):
            self.assertIn(kind, kinds)
        resume_ev = [ev for ev in e.snapshot()["events"] if ev["kind"] == "hw_resume"][0]
        self.assertAlmostEqual(resume_ev["resume_t"], 10.0, places=3)


class TestPortChangesMidWrite(HwTestBase):
    """题目要求的自测之一：写表途中端口再变。"""

    def test_port_rejoins_while_write_in_flight_then_catchup_converges(self):
        e = self.e
        e.update_config(3.0, 8.0, 2.0)

        # T+8：P4 停转 -> W0001 写 3 条旧（新）名单，T+10 完成
        e.leave("t-d1")
        e.advance(8.0)
        w1 = self.write("W0001")
        self.assertEqual(w1["target_keys"], AFTER_P4_STOP)
        self.assertIsNotNone(self.hw()["active_write"])

        # T+9：写表途中 P4 重新入组（恢复），当前名单回到 4 条 v2
        e.advance(1.0)
        e.join("t-d1")
        hw = self.hw()
        self.assertEqual(hw["desired_version"], 2)
        self.assertEqual(hw["desired_keys"], INITIAL_KEYS)
        active = hw["active_write"]
        self.assertEqual(active["id"], "W0001")  # 仍是同一笔，没有并发新笔
        self.assertEqual(active["mid_changes"], 1)
        self.assertEqual(active["mid_change_keys"], [P4_MAIN])

        # 途中发帧：P4 已应转发，但整表未同步 -> 3 个端口全部软件，且各一份
        f_mid = self.frame()
        got = self.delivered(f_mid)
        self.assertEqual(set(got), {"p1", "p2", "p4"})
        self.assertEqual(f_mid["path_summary"], {"hardware": 0, "software": 3})
        self.assertEqual(sum(d["copy_count"] for d in f_mid["deliveries"]), 3)
        self.assertEqual(got["p4"]["member_ids"], ["t-d1"])
        self.assertIn("W0001", got["p4"]["path_reason"])

        # T+10：W0001 按发起时快照（不含 P4）成功；引擎发现落后 -> 自动补发 W0002
        e.advance(1.0)
        hw = self.hw()
        self.assertEqual(self.write("W0001")["status"], "success")
        self.assertEqual(hw["installed_keys"], AFTER_P4_STOP)  # 旧快照落地
        self.assertFalse(hw["synced"])
        self.assertIsNotNone(hw["active_write"])
        w2 = hw["active_write"]
        self.assertEqual(w2["id"], "W0002")
        self.assertEqual(w2["reason"], "catchup")
        self.assertEqual(w2["target_version"], 2)
        self.assertEqual(w2["target_keys"], INITIAL_KEYS)
        self.assertAlmostEqual(w2["created_t"], 10.0, places=3)
        self.assertAlmostEqual(w2["finish_at"], 12.0, places=3)

        # T+10 发帧：W0002 在途，P4 仍走软件
        f_catch = self.frame()
        self.assertEqual(f_catch["path_summary"], {"hardware": 0, "software": 3})

        # T+12：W0002 成功，当前名单装好 -> 恢复硬件，恢复时刻=T+12
        e.advance(2.0)
        hw = self.hw()
        self.assertTrue(hw["synced"])
        self.assertEqual(hw["installed_keys"], INITIAL_KEYS)
        self.assertAlmostEqual(hw["last_resume_t"], 12.0, places=3)
        self.assertEqual(hw["resume_count"], 1)
        self.assertEqual(self.write("W0002")["status"], "success")

        f_end = self.frame()
        self.assertEqual(f_end["path_summary"], {"hardware": 3, "software": 0})
        # 关键不变量：最终帧仍只向当时应转发的 3 个 g-main 端口各送一份
        self.assertEqual(sum(d["copy_count"] for d in f_end["deliveries"]), 3)

        # 时间线能检索到“途中再变”与自动补发说明
        messages = " ".join(ev["message"] for ev in e.snapshot()["events"])
        self.assertIn("途中", messages)
        self.assertIn("自动补发", messages)

    def test_two_changes_during_one_write_are_both_recorded(self):
        """同一笔在途期间名单经历“停转 -> 恢复 -> 再停转”两次变化，标记计数为 2。"""
        e = self.e
        e.update_config(3, 8, 30.0)  # 写表耗时很长，保证 W0001 始终在途
        e.leave("t-d1")
        e.advance(8.0)   # T+8 首次停转 P4，W0001 @8 -> @38
        self.assertEqual(self.hw()["active_write"]["id"], "W0001")

        e.advance(1.0)   # T+9
        e.join("t-d1")   # 途中变化 1：P4 恢复
        self.assertEqual(self.write("W0001")["mid_changes"], 1)

        e.leave("t-d1")  # 再次离组，开启新一轮核对（t0=T+9）
        e.advance(8.0)   # T+17：新一轮 D=8 到期，P4 再次停转 -> 途中变化 2
        w1 = self.write("W0001")
        self.assertEqual(w1["status"], "pending")
        self.assertEqual(w1["mid_changes"], 2)
        self.assertEqual(self.hw()["active_write"]["id"], "W0001")  # 仍单飞，无并发新笔

        # 推进到 W0001 完成（T+38）：其快照内容恰好等于当前名单（P4 最终仍移除）-> 追平
        e.advance(21.0)  # T+38
        hw = self.hw()
        self.assertEqual(self.write("W0001")["status"], "success")
        self.assertTrue(hw["synced"])
        json.dumps(e.snapshot(), ensure_ascii=False)


class TestWriteFailureAndRetry(HwTestBase):
    """题目要求的自测之二：指定下一笔写表失败，失败后可重试。"""

    def test_armed_next_write_fails_then_retry_succeeds(self):
        e = self.e
        e.update_config(3.0, 8.0, 1.0)
        self.assertTrue(self.hw()["synced"])

        # 先注入失败，再制造停转写表
        e.arm_hw_failure(True)
        self.assertTrue(self.hw()["fail_armed"])
        e.leave("t-d1")
        e.advance(8.0)  # T+8 停转，W0001 @8 -> @9

        # 在途帧走软件
        f_pending = self.frame()
        self.assertEqual(f_pending["path_summary"], {"hardware": 0, "software": 2})

        e.advance(1.0)  # T+9 W0001 到期 -> 注入失败
        hw = self.hw()
        w1 = self.write("W0001")
        self.assertEqual(w1["status"], "failed")
        self.assertTrue(w1["fail_injected"])
        self.assertIsNotNone(w1["error"])
        self.assertIsNone(hw["active_write"])
        # 一次性开关已消耗
        self.assertFalse(hw["fail_armed"])
        # 已装名单保持初始旧镜像（仍含 P4），没有被失败笔改写
        self.assertEqual(hw["installed_keys"], INITIAL_KEYS)
        self.assertFalse(hw["synced"])
        self.assertEqual(e.stats["hw_write_failed"], 1)

        # 失败后发帧：策略仍走软件，path_reason 点名失败笔
        f_fail = self.frame()
        self.assertEqual(f_fail["path_summary"], {"hardware": 0, "software": 2})
        p1 = self.delivered(f_fail)["p1"]
        self.assertEqual(p1["path"], "software")
        self.assertIn("W0001", p1["path_reason"])

        # 重试 W0001 -> W0002（第 2 次尝试），写当前最新名单（3 条），H=1s
        w2 = e.retry_hw_write("W0001")
        self.assertEqual(w2["id"], "W0002")
        self.assertEqual(w2["attempt"], 2)
        self.assertEqual(w2["reason"], "retry")
        self.assertEqual(w2["retried_from"], "W0001")
        self.assertEqual(w2["target_keys"], AFTER_P4_STOP)
        self.assertAlmostEqual(w2["created_t"], 9.0, places=3)
        self.assertAlmostEqual(w2["finish_at"], 10.0, places=3)
        self.assertEqual(e.stats["hw_retry_count"], 1)

        # 重试在途帧仍软件
        f_retry_pending = self.frame()
        self.assertEqual(f_retry_pending["path_summary"], {"hardware": 0, "software": 2})

        e.advance(1.0)  # T+10 W0002 成功
        hw = self.hw()
        self.assertEqual(self.write("W0002")["status"], "success")
        self.assertTrue(hw["synced"])
        self.assertEqual(hw["installed_keys"], AFTER_P4_STOP)
        self.assertAlmostEqual(hw["last_resume_t"], 10.0, places=3)
        self.assertEqual(hw["resume_count"], 1)
        self.assertEqual(e.stats["hw_write_success"], 1)

        f_ok = self.frame()
        self.assertEqual(f_ok["path_summary"], {"hardware": 2, "software": 0})
        self.assertEqual(set(self.delivered(f_ok)), {"p1", "p2"})

        # 时间线包含失败与恢复硬件事件
        kinds = [ev["kind"] for ev in e.snapshot()["events"]]
        self.assertIn("hw_write_fail", kinds)
        self.assertIn("hw_resume", kinds)

    def test_failure_arm_is_one_shot(self):
        """注入只作用于下一笔完成的写表；再下一笔正常成功。"""
        e = self.e
        e.update_config(3, 8, 1.0)
        e.arm_hw_failure(True)
        e.leave("t-d1")
        e.advance(9.0)  # T+9：W0001 失败
        self.assertEqual(self.write("W0001")["status"], "failed")
        self.assertFalse(self.hw()["fail_armed"])
        # 重试 W0002 不应再失败
        e.retry_hw_write()
        e.advance(1.0)  # T+10
        self.assertEqual(self.write("W0002")["status"], "success")
        self.assertTrue(self.hw()["synced"])

    def test_disarm_cancels_injection(self):
        e = self.e
        e.arm_hw_failure(True)
        e.arm_hw_failure(False)
        self.assertFalse(self.hw()["fail_armed"])
        e.update_config(3, 8, 1.0)
        e.leave("t-d1")
        e.advance(9.0)
        self.assertEqual(self.write("W0001")["status"], "success")

    def test_retry_validation(self):
        e = self.e
        # 没有失败记录
        with self.assertRaises(EngineError):
            e.retry_hw_write()
        # 未知 id
        with self.assertRaises(EngineError):
            e.retry_hw_write("W9999")
        # 对成功笔重试
        with self.assertRaises(EngineError):
            e.retry_hw_write("W0000")

        e.update_config(3, 8, 2.0)
        e.arm_hw_failure(True)
        e.leave("t-d1")
        e.advance(8.0)  # W0001 在途
        # 在途时不能重试
        with self.assertRaises(EngineError):
            e.retry_hw_write("W0001")
        e.advance(2.0)  # W0001 失败 @10
        # 正常重试
        w2 = e.retry_hw_write("W0001")
        self.assertEqual(w2["id"], "W0002")
        # 已有重试子笔后，不能再对旧笔重复重试；在途也不能再重试
        with self.assertRaises(EngineError):
            e.retry_hw_write("W0001")
        with self.assertRaises(EngineError):
            e.retry_hw_write()
        e.advance(2.0)  # W0002 成功 @12，已同步
        # 同步后无需重试
        with self.assertRaises(EngineError):
            e.retry_hw_write("W0002")

    def test_retry_latest_failed_without_id(self):
        e = self.e
        e.update_config(3, 8, 1.0)
        e.arm_hw_failure(True)
        e.leave("t-d1")
        e.advance(9.0)  # W0001 failed
        w = e.retry_hw_write()  # 缺省重试最近失败
        self.assertEqual(w["retried_from"], "W0001")
        e.advance(1.0)
        self.assertTrue(self.hw()["synced"])


class TestFrameCopyInvariantAcrossDrill(HwTestBase):
    def test_every_frame_one_copy_per_currently_forwarding_port(self):
        e = self.e
        # 场景 B 全程：三台同刻离组（回报均因已离组无效），T+8 准点停 P1，
        # 默认 H=2s 的写表在 T+10 追平。
        e.leave("t-a1")
        e.leave("t-a2")
        e.leave("t-a3")
        e.advance(1.0)   # T+1：0.7/1.2s 回报到达但终端均已离组 -> 无效
        e.advance(3.0)   # T+4：2.0s 回报无效、窗口结束
        e.advance(4.0)   # T+8：P1 准点停转，W0001 发起（T+10 完成）
        e.advance(2.0)   # T+10：W0001 成功，硬件追平
        snap = e.snapshot()
        self.assertAlmostEqual(snap["now"], 10.0, places=3)
        f = e.send_frame(G_MAIN)
        # g-main 当前应转发：P2、P4（P1 已停）
        self.assertEqual({d["port_id"] for d in f["deliveries"] if d["delivered"]}, {"p2", "p4"})
        self.assertEqual(sum(d["copy_count"] for d in f["deliveries"]), 2)
        self.assertEqual(f["path_summary"], {"hardware": 2, "software": 0})

    def test_frame_during_verifying_keeps_port_and_software_when_table_dirty(self):
        """核对期间名单不变（P1 仍转发），若另有写表未同步则路径为软件，但投递集合不变。"""
        e = self.e
        e.update_config(3, 8, 2.0)
        # 先制造 P4 停转写表
        e.leave("t-d1")
        e.advance(8.0)  # W0001 @10 在途
        # 此刻让 P1 投影离组进入核对（P1 名单未变）
        e.leave("t-a1")
        f = e.send_frame(G_MAIN)
        got = self.delivered(f)
        # P1/P2 仍在（核对中 forwarding=True），P4 停转不在
        self.assertEqual(set(got), {"p1", "p2"})
        # 因 W0001 在途，全部软件
        self.assertEqual(f["path_summary"], {"hardware": 0, "software": 2})


class TestHwScenarios(HwTestBase):
    def test_scenario_f_mid_change(self):
        result = self.e.run_scenario("hw-lag-mid-change")
        s = result["snapshot"]
        hw = s["hw"]
        self.assertEqual(len(result["steps"]), 11)
        self.assertAlmostEqual(s["now"], 12.0, places=3)
        self.assertTrue(hw["synced"])
        self.assertAlmostEqual(hw["last_resume_t"], 12.0, places=3)
        ids = [(w["id"], w["status"], w.get("reason")) for w in hw["writes"]]
        self.assertIn(("W0001", "success", "stop"), ids)
        self.assertIn(("W0002", "success", "catchup"), ids)
        w1 = next(w for w in hw["writes"] if w["id"] == "W0001")
        self.assertEqual(w1["mid_changes"], 1)
        # 最后一帧全硬件
        last_frame = s["frames"][0]
        self.assertEqual(last_frame["path_summary"], {"hardware": 3, "software": 0})
        # 场景步骤文本包含关键核对点
        text = "\n".join(st["detail"] for st in result["steps"])
        self.assertIn("T+12.0s", text)
        self.assertIn("途中", text)

    def test_scenario_g_failure_retry(self):
        result = self.e.run_scenario("hw-write-fail-retry")
        s = result["snapshot"]
        hw = s["hw"]
        self.assertEqual(len(result["steps"]), 10)
        self.assertAlmostEqual(s["now"], 10.0, places=3)
        self.assertTrue(hw["synced"])
        self.assertAlmostEqual(hw["last_resume_t"], 10.0, places=3)
        w1 = next(w for w in hw["writes"] if w["id"] == "W0001")
        w2 = next(w for w in hw["writes"] if w["id"] == "W0002")
        self.assertEqual(w1["status"], "failed")
        self.assertTrue(w1["fail_injected"])
        self.assertEqual(w2["status"], "success")
        self.assertEqual(w2["retried_from"], "W0001")
        last_frame = s["frames"][0]
        self.assertEqual(last_frame["path_summary"], {"hardware": 2, "software": 0})
        text = "\n".join(st["detail"] for st in result["steps"])
        self.assertIn("重试", text)
        self.assertIn("失败", text)

    def test_hw_state_serializable_inside_big_scenario_suite(self):
        # 与既有 5 剧本混跑：每个剧本 reset 后 HW 状态全新
        for name in ("keep-after-leave", "all-leave-stop", "join-during-check",
                     "restore-after-stop", "late-report",
                     "hw-lag-mid-change", "hw-write-fail-retry"):
            result = self.e.run_scenario(name)
            json.dumps(result["snapshot"], ensure_ascii=False)
            self.assertIn("hw", result["snapshot"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
