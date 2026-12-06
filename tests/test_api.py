"""Flask HTTP 层集成测试：用 Flask 测试客户端跑完整 API 流程。

没有安装 Flask 的解释器会自动跳过本文件（引擎逻辑由 test_engine.py 覆盖）。
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import flask  # noqa: F401
    from app import create_app
    HAS_FLASK = True
except ImportError:  # 纯标准库环境
    HAS_FLASK = False


@unittest.skipUnless(HAS_FLASK, "当前解释器未安装 Flask")
class TestFlaskAPI(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.testing = True
        self.client = self.app.test_client()

    def test_page_and_health(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("离组演练台".encode(), resp.data)
        resp = self.client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])

    def test_full_drill_flow_over_http(self):
        # 初始状态
        resp = self.client.get("/api/state")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.get_json()["terminals"]), 8)

        # 非法参数 -> 400
        resp = self.client.post("/api/config", json={"response_window": 9, "stop_deadline": 3})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])

        # 应用参数
        resp = self.client.post("/api/config", json={"response_window": 3, "stop_deadline": 8})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["snapshot"]["config"]["stop_deadline"], 8.0)

        # P1 一台离组
        resp = self.client.post("/api/terminals/t-a1/leave")
        self.assertEqual(resp.status_code, 200)
        rnd = resp.get_json()["round"]
        self.assertEqual(rnd["status"], "verifying")
        self.assertEqual(rnd["query_t"], 0.0)

        # 推进 1s -> t-a3 回报，轮次保留
        resp = self.client.post("/api/clock/advance", json={"seconds": 1})
        snap = resp.get_json()["snapshot"]
        p1 = next(p for p in snap["port_groups"] if p["key"] == "p1|g-main")
        self.assertEqual(p1["last_round"]["status"], "kept")
        self.assertTrue(p1["forwarding"])

        # 发帧 -> P1 送达
        resp = self.client.post("/api/frame", json={"group_id": "g-main"})
        self.assertEqual(resp.status_code, 200)
        frame = resp.get_json()["frame"]
        p1_delivery = next(d for d in frame["deliveries"] if d["port_id"] == "p1")
        self.assertEqual(p1_delivery["state"], "delivered")

        # 时间线中包含查询与继续事件，且全部可 JSON 序列化
        events = snap["events"]
        self.assertTrue(any(e["kind"] == "query" for e in events))
        self.assertTrue(any(e["kind"] == "keep" for e in events))
        json.dumps(snap, ensure_ascii=False)

    def test_stop_and_restore_over_http(self):
        self.client.post("/api/terminals/t-d1/leave")
        resp = self.client.post("/api/clock/advance", json={"seconds": 8})
        p4 = next(p for p in resp.get_json()["snapshot"]["port_groups"]
                  if p["key"] == "p4|g-main")
        self.assertEqual(p4["last_round"]["status"], "stopped")
        self.assertFalse(p4["forwarding"])

        resp = self.client.post("/api/frame", json={})
        p4 = next(d for d in resp.get_json()["frame"]["deliveries"] if d["port_id"] == "p4")
        self.assertEqual(p4["state"], "stopped")

        resp = self.client.post("/api/terminals/t-d1/join")
        self.assertEqual(resp.status_code, 200)
        p4 = next(p for p in resp.get_json()["snapshot"]["port_groups"]
                  if p["key"] == "p4|g-main")
        self.assertTrue(p4["forwarding"])

        resp = self.client.post("/api/frame", json={})
        p4 = next(d for d in resp.get_json()["frame"]["deliveries"] if d["port_id"] == "p4")
        self.assertEqual(p4["state"], "delivered")

    def test_scenario_endpoint(self):
        resp = self.client.post("/api/scenario/all-leave-stop")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(len(data["scenario"]["steps"]), 4)
        p1 = next(p for p in data["snapshot"]["port_groups"] if p["key"] == "p1|g-main")
        self.assertEqual(p1["last_round"]["status"], "stopped")

        resp = self.client.post("/api/scenario/bad-name")
        self.assertEqual(resp.status_code, 400)

    def test_reset_endpoint(self):
        self.client.post("/api/terminals/t-a1/leave")
        resp = self.client.post("/api/clock/reset")
        snap = resp.get_json()["snapshot"]
        self.assertEqual(snap["now"], 0.0)
        self.assertEqual(snap["rounds"], [])
        self.assertTrue(all(t["member"] for t in snap["terminals"]))


@unittest.skipUnless(HAS_FLASK, "当前解释器未安装 Flask")
class TestHardwareWriteAPI(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.app.testing = True
        self.client = self.app.test_client()

    def hw(self, resp):
        return resp.get_json()["snapshot"]["hw"]

    def test_state_contains_hw_block_and_frame_has_path(self):
        resp = self.client.get("/api/state")
        hw = resp.get_json()["hw"]
        self.assertIn("writes", hw)
        self.assertTrue(hw["synced"])
        self.assertEqual(hw["desired_keys"],
                         ["p1|g-main", "p2|g-main", "p3|g-seminar", "p4|g-main"])

        resp = self.client.post("/api/frame", json={"group_id": "g-main"})
        frame = resp.get_json()["frame"]
        self.assertEqual(frame["data_path"], "hardware")
        self.assertEqual(frame["path_summary"], {"hardware": 3, "software": 0})
        self.assertTrue(all(d["path"] == "hardware" for d in frame["deliveries"]
                            if d["delivered"]))

    def test_config_accepts_hw_write_duration(self):
        resp = self.client.post("/api/config", json={"hw_write_duration": 0.5})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["snapshot"]["config"]["hw_write_duration"], 0.5)
        bad = self.client.post("/api/config", json={"hw_write_duration": 999})
        self.assertEqual(bad.status_code, 400)

    def test_fail_arm_and_retry_over_http(self):
        # 配置 1s 写表；注入下一笔失败；P4 离组并推进 8+1s
        self.client.post("/api/config", json={"response_window": 3, "stop_deadline": 8,
                                              "hw_write_duration": 1.0})
        resp = self.client.post("/api/hw/fail-arm", json={"armed": True})
        self.assertTrue(self.hw(resp)["fail_armed"])

        self.client.post("/api/terminals/t-d1/leave")
        self.client.post("/api/clock/advance", json={"seconds": 8})
        # 停转后、写表在途：帧走软件
        fr = self.client.post("/api/frame", json={"group_id": "g-main"}).get_json()["frame"]
        self.assertEqual(fr["path_summary"], {"hardware": 0, "software": 2})

        adv = self.client.post("/api/clock/advance", json={"seconds": 1}).get_json()
        hw = adv["snapshot"]["hw"]
        w1 = next(w for w in hw["writes"] if w["id"] == "W0001")
        self.assertEqual(w1["status"], "failed")
        self.assertFalse(hw["fail_armed"])

        # 失败后重试
        resp = self.client.post("/api/hw/retry", json={"write_id": "W0001"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["write"]["id"], "W0002")
        # 在途重复重试 -> 400
        dup = self.client.post("/api/hw/retry", json={"write_id": "W0001"})
        self.assertEqual(dup.status_code, 400)

        self.client.post("/api/clock/advance", json={"seconds": 1})
        state = self.client.get("/api/state").get_json()
        self.assertTrue(state["hw"]["synced"])
        self.assertAlmostEqual(state["hw"]["last_resume_t"], 10.0, places=3)
        fr = self.client.post("/api/frame", json={"group_id": "g-main"}).get_json()["frame"]
        self.assertEqual(fr["path_summary"], {"hardware": 2, "software": 0})

    def test_mid_write_port_change_over_http(self):
        self.client.post("/api/config", json={"hw_write_duration": 2.0})
        self.client.post("/api/terminals/t-d1/leave")
        self.client.post("/api/clock/advance", json={"seconds": 8})   # T+8 停转 W0001@10
        self.client.post("/api/clock/advance", json={"seconds": 1})    # T+9
        self.client.post("/api/terminals/t-d1/join")                  # 途中再变
        adv = self.client.post("/api/clock/advance", json={"seconds": 1}).get_json()  # T+10 W1 done
        hw = adv["snapshot"]["hw"]
        self.assertEqual(hw["active_write"]["id"], "W0002")          # 自动补发
        self.assertEqual(hw["active_write"]["reason"], "catchup")
        adv = self.client.post("/api/clock/advance", json={"seconds": 2}).get_json()  # T+12
        hw = adv["snapshot"]["hw"]
        self.assertTrue(hw["synced"])
        self.assertAlmostEqual(hw["last_resume_t"], 12.0, places=3)

    def test_retry_without_failure_returns_400(self):
        resp = self.client.post("/api/hw/retry", json={})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
