"""ALAS / MAA 看门狗：什么情况下拉起什么。"""

import importlib.util
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_dev = Path(__file__).resolve().parents[1] / "dev_tools"
sys.path.insert(0, str(_dev))
_spec = importlib.util.spec_from_file_location("alas_keepalive", _dev / "alas_keepalive.py")
keepalive = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(keepalive)

NOW = datetime(2026, 12, 18, 3, 0, 0)
HEALTHY = {"off": set(), "webui_ok": True, "alas_status": "running", "launcher_running": True,
           "manual_stop": False, "maa_running": True}


class KeepaliveTest(unittest.TestCase):
    def test_dead_programs_are_started_and_off_switch_wins(self):
        dead = {**HEALTHY, "webui_ok": False, "alas_status": None,
                "launcher_running": False, "maa_running": False}
        self.assertEqual(keepalive.decide(HEALTHY, {}, NOW), [])
        self.assertEqual(keepalive.decide(dead, {}, NOW), ["start_launcher", "start_maa"])
        self.assertEqual(keepalive.decide({**dead, "off": {"keepalive"}}, {}, NOW), [])

    def test_launcher_it_opened_gets_scheduler_started_despite_old_manual_stop(self):
        state = {}
        down = {**HEALTHY, "webui_ok": False, "alas_status": None, "launcher_running": False}
        up = {**HEALTHY, "alas_status": "stopped", "manual_stop": True}
        keepalive.decide(down, state, NOW)
        self.assertEqual(keepalive.decide(up, state, NOW), ["start_scheduler"])
        keepalive.decide(HEALTHY, state, NOW)
        self.assertEqual(keepalive.decide(up, state, NOW), [])

    def test_scheduler_restart_respects_manual_stop_and_daily_cap(self):
        stopped = {**HEALTHY, "alas_status": "error"}
        self.assertEqual(keepalive.decide({**stopped, "manual_stop": True}, {}, NOW), [])
        state = {}
        done = [keepalive.decide(stopped, state, NOW + timedelta(minutes=5 * i)) for i in range(8)]
        self.assertEqual(sum(a == ["start_scheduler"] for a in done), keepalive.SCHEDULER_STARTS_PER_DAY)


if __name__ == "__main__":
    unittest.main()
