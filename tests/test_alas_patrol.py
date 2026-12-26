"""ALAS/MAA 只读巡检：去重、合法等待抑制、卡死归类（PX-2039）。"""

import importlib.util
import json
import os
import tarfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_spec = importlib.util.spec_from_file_location("alas_patrol", Path(__file__).resolve().parents[1] / "dev_tools" / "alas_patrol.py")
patrol = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(patrol)

NOW = datetime(2026, 11, 23, 20, 15, 0)
STUCK = ["2026-11-23 20:10:00.000 | ERROR | [错误] 游戏状态无法推进", "异常：GameStuckError: Scroll drag page error."]
MAA_SUBTASK = ('[2026-11-23 10:06:51.075][INF][Px1][Tx1] Assistant::append_callback | SubTaskStart {"task":"Return"}\n'
               "[2026-11-23 10:06:52.175][TRC][Px1][Tx1] ready to sleep 500\n")
MAA_ALL_DONE = ("[2026-11-23 10:06:52.685][INF][Px1][Tx1] Assistant::append_callback | "
                'AllTasksCompleted {"finished_tasks":[10,11],"taskchain":"SwitchTheme"}\n')


class PatrolTest(unittest.TestCase):
    def test_sleeping_scheduler_is_not_stalled(self):
        lines = ["2026-11-23 19:42:56.278 | INFO | [AzurPilot] 等待直到 2026-11-23 20:12:27 执行任务 `Commission`"]
        self.assertTrue(patrol.scheduler_is_sleeping(lines, datetime(2026, 11, 23, 20, 14)))
        self.assertFalse(patrol.scheduler_is_sleeping(lines, datetime(2026, 11, 23, 20, 40)))

    def test_repeated_stuck_grouped_and_threshold(self):
        self.assertEqual(patrol.stuck_findings(STUCK * 2, NOW), [])
        f = patrol.stuck_findings(STUCK * 3, NOW)
        self.assertEqual(len(f), 1)
        self.assertIn("Scroll drag page error", f[0]["title"])

    def test_old_errors_outside_window_ignored(self):
        old = ["2026-11-23 10:10:00.000 | ERROR | [错误] 游戏状态无法推进", "异常：GameStuckError: x"]
        self.assertEqual(patrol.stuck_findings(old * 5, NOW), [])

    def test_dedup_then_recover_then_realert(self):
        # 旧行为：恢复后立刻复发会重新建票；ALAS_PATROL_FLAP_COOLDOWN=0 即回到这条路径。
        f = patrol.finding("alas:test", "WARNING", "t", "d", ["a"])
        state = {"open": {}}
        with patch.dict(os.environ, {patrol.FLAP_COOLDOWN_ENV: "0"}):
            self.assertEqual(len(patrol.decide([f], state, NOW)), 1)
            self.assertEqual(len(patrol.decide([f], state, datetime(2026, 11, 23, 20, 25))), 0)
            patrol.decide([], state, datetime(2026, 11, 23, 20, 35))
            patrol.decide([], state, datetime(2026, 11, 23, 20, 45))
            self.assertEqual(state["open"], {})
            self.assertEqual(state.get("recovered_cooldown", {}), {})
            self.assertEqual(len(patrol.decide([f], state, datetime(2026, 11, 23, 20, 55))), 1)

    def test_flap_within_cooldown_does_not_reticket(self):
        # P2-1：同一指纹恢复后又在 24 小时内复发，只记日志不建票（patrol.log 里 78b95620a56e 在 21 小时内建了两张）
        f = patrol.finding("alas:test", "WARNING", "t", "d", ["a"])
        state = {"open": {}}
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"), \
                patch.dict(os.environ, {patrol.FLAP_COOLDOWN_ENV: "1"}):
            self.assertEqual(len(patrol.decide([f], state, NOW)), 1)
            patrol.decide([], state, datetime(2026, 11, 23, 20, 35))
            patrol.decide([], state, datetime(2026, 11, 23, 20, 45))
            self.assertEqual(state["open"], {})
            self.assertIn(f["fingerprint"], state["recovered_cooldown"])
            self.assertEqual(patrol.decide([f], state, datetime(2026, 11, 23, 20, 55)), [])
            self.assertNotIn(f["fingerprint"], state["recovered_cooldown"])
            self.assertEqual(state["open"][f["fingerprint"]]["alerted_at"], NOW.isoformat(timespec="seconds"))
            self.assertIn("冷却期内复发", (Path(directory) / "patrol.log").read_text(encoding="utf-8"))
            # 再恢复再复发，仍在最初那次建票后的 24 小时内
            patrol.decide([], state, datetime(2026, 11, 23, 21, 5))
            patrol.decide([], state, datetime(2026, 11, 23, 21, 35))
            self.assertEqual(patrol.decide([f], state, datetime(2026, 11, 24, 3, 0)), [])

    def test_flap_after_cooldown_tickets_again(self):
        f = patrol.finding("alas:test", "WARNING", "t", "d", ["a"])
        state = {"open": {}}
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"):
            self.assertEqual(len(patrol.decide([f], state, NOW)), 1)
            patrol.decide([], state, datetime(2026, 11, 23, 20, 35))
            patrol.decide([], state, datetime(2026, 11, 23, 20, 45))
            later = NOW + timedelta(hours=patrol.COOLDOWN_HOURS, minutes=1)
            self.assertEqual(len(patrol.decide([f], state, later)), 1)
            self.assertEqual(state["recovered_cooldown"], {})

    def test_flap_cooldown_is_per_fingerprint(self):
        a = patrol.finding("alas:a", "WARNING", "a", "d", ["x"])
        b = patrol.finding("alas:b", "WARNING", "b", "d", ["x"])
        state = {"open": {}}
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"):
            patrol.decide([a], state, NOW)
            patrol.decide([], state, datetime(2026, 11, 23, 20, 35))
            patrol.decide([], state, datetime(2026, 11, 23, 20, 45))
            self.assertEqual([x["key"] for x in patrol.decide([a, b], state, datetime(2026, 11, 23, 20, 55))],
                             ["alas:b"])

    def test_switch_off_ignores_existing_recovered_cooldown(self):
        f = patrol.finding("alas:test", "WARNING", "t", "d", ["a"])
        state = {"open": {}, "recovered_cooldown": {f["fingerprint"]: {"key": "alas:test",
                                                                       "alerted_at": NOW.isoformat(timespec="seconds")}}}
        with patch.dict(os.environ, {patrol.FLAP_COOLDOWN_ENV: "off"}):
            self.assertEqual(len(patrol.decide([f], state, datetime(2026, 11, 23, 20, 55))), 1)

    def test_secrets_redacted(self):
        self.assertNotIn("abc123", patrol.sanitize("token=abc123 ok"))

    def test_log_payloads_are_not_exported(self):
        headers = STUCK[0]
        lines = [headers, '异常：GameStuckError: Authorization: Bearer test-only-credential'] * 3
        findings = patrol.stuck_findings(lines, NOW)
        self.assertEqual(len(findings), 1)
        self.assertNotIn("test-only-credential", json.dumps(findings))
        self.assertNotIn("test-only-credential", patrol.sanitize(lines[1]))
        with TemporaryDirectory() as directory:
            maa_log = Path(directory) / "asst.log"
            maa_log.write_text("[2026-11-23 20:10:00] [ERR] arbitrary test-only-payload",
                               encoding="utf-8")
            with patch.object(patrol, "maa_process_running", return_value=False):
                findings = patrol.maa_findings(maa_log, NOW)
        self.assertEqual(len(findings), 1)
        self.assertNotIn("test-only-payload", json.dumps(findings))

    def _maa_stale(self, asst: str | None, gui: str | None, age_hours: float) -> list[dict]:
        with TemporaryDirectory() as directory:
            maa_log = Path(directory) / "asst.log"
            if asst is not None:
                maa_log.write_text(asst, encoding="utf-8")
                mtime = (NOW.timestamp() - age_hours * 3600)
                os.utime(maa_log, (mtime, mtime))
            if gui is not None:
                (Path(directory) / "gui.log").write_text(gui, encoding="utf-8")
            with patch.object(patrol, "maa_process_running", return_value=True):
                findings = patrol.maa_findings(maa_log, NOW)
        return [f for f in findings if f["key"] == "maa:log_stale"]

    def test_maa_idle_after_all_tasks_completed_is_not_stale(self):
        # PX-2371：10:06 整轮收尾后等 18:00 定时，静默 > 6 小时属于正常待机
        asst = MAA_SUBTASK + MAA_ALL_DONE
        gui = ("[2026-11-23 10:06:52.690][INF][RunningState]           <2> Idle: false to true\n"
               "[2026-11-23 15:08:42.317][INF][RunningState]           <53> Idle state confirmed after 3 checks.\n")
        self.assertEqual(self._maa_stale(asst, gui, 10), [])
        self.assertEqual(self._maa_stale(asst, None, 10), [], "gui.log 缺失时只看 asst.log")
        stopped = MAA_SUBTASK + ("[2026-11-23 10:06:52.685][INF][Px1][Tx1] Assistant::append_callback | "
                                 'TaskChainStopped {"taskchain":"StartUp"}\n')
        self.assertEqual(self._maa_stale(stopped, None, 10), [])

    def test_maa_task_in_progress_and_log_stalled_is_stale(self):
        found = self._maa_stale(MAA_ALL_DONE + MAA_SUBTASK, None, 1)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["severity"], "WARNING")
        self.assertEqual(self._maa_stale(MAA_ALL_DONE + MAA_SUBTASK, None, 0.2), [], "任务中短暂安静不告警")

    def test_maa_gui_running_after_completion_wins_by_timestamp(self):
        gui = "[2026-11-23 18:00:00.100][INF][RunningState]           <2> Idle: true to false\n"
        self.assertEqual(len(self._maa_stale(MAA_SUBTASK + MAA_ALL_DONE, gui, 1)), 1)
        # 定时任务刚开始：gui.log 2 分钟前切到运行中，asst.log 还停在 8 小时前，不算停更
        gui_just_started = "[2026-11-23 20:13:00.000][INF][RunningState]           <2> Idle: true to false\n"
        self.assertEqual(self._maa_stale(MAA_SUBTASK + MAA_ALL_DONE, gui_just_started, 8), [])
        gui_idle = "[2026-11-23 10:30:00.000][INF][RunningState]           <2> Idle: false to true\n"
        self.assertEqual(self._maa_stale(MAA_ALL_DONE + MAA_SUBTASK, gui_idle, 1), [])

    def test_maa_unknown_state_falls_back_to_six_hours(self):
        plain = "[2026-11-23 10:00:00.000][TRC][Px1][Tx1] ready to sleep 500\n"
        self.assertEqual(self._maa_stale(plain, None, 5), [])
        found = self._maa_stale(plain, None, 7)
        self.assertEqual([f["severity"] for f in found], ["INFO"])
        self.assertEqual(self._maa_stale(None, MAA_ALL_DONE, 10), [], "asst.log 缺失不告警")

    def test_malformed_log_timestamp_does_not_hide_valid_findings(self):
        self.assertEqual(len(patrol.stuck_findings(["2026-99-23 20:10:00.000 | ERROR"] + STUCK * 3, NOW)), 1)

    def test_partial_delivery_keeps_only_successful_alerts_in_state(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root / "fixture.json"
            # WebUI 离线时模拟器掉线不再单独告警（PX-2385），这里用 SSH 不通凑出「实例级 + 主机级」两张票
            fixture.write_text(json.dumps({"alas_summary": {
                "emulator": {"online": False}, "stalled_reasons": ["ssh_unreachable"],
            }}), encoding="utf-8")
            state = root / "custom" / "state.json"
            args = ["--fixture", str(fixture), "--state", str(state), "--alas-log", str(root / "alas.txt"),
                    "--maa-log", str(root / "asst.log"), "--now", str(NOW)]
            with patch.object(patrol, "LOG_PATH", root / "patrol.log"):
                with patch.object(patrol, "post", side_effect=[None, patrol.PatrolCommandError("failed")]) as post:
                    self.assertEqual(patrol.main(args), 1)
                    self.assertEqual(post.call_args.args[2], state.parent)
                data = json.loads(state.read_text(encoding="utf-8"))
                records = data["instances"]["ap"]["open"].values()
                self.assertEqual([record["key"] for record in records], ["alas:emulator_offline"])
                self.assertEqual(data["open"], {})
                with patch.object(patrol, "post") as post:
                    self.assertEqual(patrol.main(args), 0)
                    post.assert_called_once()
                    self.assertEqual(post.call_args.args[0]["key"], "alas:ssh_unreachable")

    def test_live_probe_decodes_chinese_and_uses_selected_instance(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            tools = root / "dev_tools"
            tools.mkdir()
            (tools / "alas_maintenance_probe.py").write_text(
                'import json, sys\n'
                'print(json.dumps({"summary": {"消息": "告警", "argv": sys.argv[1:]}}, ensure_ascii=False))\n',
                encoding="utf-8",
            )
            with patch.object(patrol, "ALAS_ROOT", root), patch.dict(os.environ, {"PYTHONIOENCODING": "cp936"}):
                summary = patrol.run_probe("+08:00", "ap.test")
        self.assertEqual(summary["消息"], "告警")
        self.assertIn("--instance=ap.test", summary["argv"])

    def test_dry_run_does_not_write_explicit_state(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state.json"
            prior = '{"open": {}}\n'
            state.write_text(prior, encoding="utf-8")
            args = ["--dry-run", "--state", str(state)]
            with patch.object(patrol, "LOG_PATH", root / "patrol.log"), \
                 patch.object(patrol, "ALAS_ROOT", root), patch.object(patrol, "MAA_ROOT", root), \
                 patch.object(patrol, "run_probe", return_value={"webui": {"available": False}}) as probe, \
                 patch.object(patrol, "post") as post:
                self.assertEqual(patrol.main(args), 0)
                probe.assert_called_once_with(patrol.local_offset(), "ap")
                self.assertTrue(post.call_args.args[1])
            self.assertEqual(state.read_text(encoding="utf-8"), prior)

    def test_instance_logs_include_both_dates_but_not_other_instances(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "log"
            log.mkdir()
            old_stuck = "\n".join(STUCK).replace("20:10:00", "23:50:00") + "\n"
            wait = "2026-11-23 23:55:00 | INFO | [AzurPilot] 等待直到 2026-11-24 02:00:00 执行任务 `Commission`\n"
            (log / "2026-11-23_ap.txt").write_text(old_stuck * 2 + wait, encoding="utf-8")
            current = log / "2026-11-24_ap.txt"
            now = datetime(2026, 11, 24, 0, 10)
            self.assertTrue(patrol.scheduler_is_sleeping(patrol.alas_log_lines(root, "ap", now, None), now))
            new_stuck = "\n".join(STUCK).replace("2026-11-23 20:10:00", "2026-11-24 00:05:00")
            current.write_text(new_stuck + "\n", encoding="utf-8")
            (log / "2026-11-24_alas.txt").write_text("other instance\n", encoding="utf-8")
            lines = patrol.alas_log_lines(root, "ap", now, None)
            self.assertEqual(len(patrol.stuck_findings(lines, now)), 1)
            self.assertNotIn("other instance", lines)
            self.assertEqual(patrol.alas_log_lines(root, "ap", now, current), new_stuck.splitlines())

    def test_degraded_alerts_report_ssh_or_missing_heartbeat_without_webui_duplicate(self):
        for reason in ("ssh_unreachable", "heartbeat_absent"):
            with self.subTest(reason=reason):
                summary = {"state": "degraded", "stalled_reasons": [reason]}
                key = "alas:ssh_unreachable" if reason == "ssh_unreachable" else "alas:stalled:heartbeat_absent"
                self.assertEqual([f["key"] for f in patrol.alas_findings(summary, [], NOW)],
                                 [key])
        summary = {"state": "degraded", "stalled_reasons": ["webui_unavailable"],
                   "webui": {"available": False}}
        self.assertEqual([f["key"] for f in patrol.alas_findings(summary, [], NOW)], ["alas:webui_down"])

    def test_expected_emulator_shutdown_preserves_other_alerts_until_wakeup(self):
        lines = [
            "2026-11-23 20:00:00 | INFO | [AzurPilot] 等待直到 2026-11-24 01:00:00 执行任务 `Commission`",
            "2026-11-23 20:00:01 | INFO | [AzurPilot] 等待期间已关闭模拟器",
        ]
        summary = {"state": "stalled", "emulator": {"online": False},
                   "stalled_reasons": ["heartbeat_expired", "emulator_offline", "ssh_unreachable"]}
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines, NOW)],
                             ["alas:ssh_unreachable"])
        lines.append("2026-11-24 00:50:00 | INFO | [AzurPilot] 长时间等待后启动模拟器")
        self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines, datetime(2026, 11, 24, 0, 51))],
                         ["alas:emulator_offline", "alas:ssh_unreachable", "alas:stalled:heartbeat_expired"])
        lines.append("2026-11-24 00:52:00 | INFO | [预热] 提前启动完成（模拟器/游戏 + 登录成功）")
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines, datetime(2026, 11, 24, 0, 58))],
                             ["alas:emulator_offline", "alas:ssh_unreachable"])
        lines.append("2026-11-24 01:00:00 | INFO | [AzurPilot] 调度器: 开始任务 `Commission`")
        self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines, datetime(2026, 11, 24, 1, 1))],
                         ["alas:emulator_offline", "alas:ssh_unreachable", "alas:stalled:heartbeat_expired"])

    # ------------------------------------------------------------ PX-2452 WebUI 手动停止
    PX2451_STOP = [
        "2026-11-30 12:52:51.743 | INFO | [AzurPilot] 调度器: 开始任务 `OpsiCrossMonth`",
        "2026-11-30 12:53:16.554 | INFO | [配置] 绑定任务 ['General', 'Alas', 'RunParams']      ",
        "════════════════════════ 手动停止收尾 ════════════════════════",
        "2026-11-30 12:53:16.556 | INFO | 手动停止收尾                                   ",
        "2026-11-30 12:53:16.557 | INFO | [停止后操作] stay_there                        ",
        "2026-11-30 12:53:16.558 | INFO | [WebUI-停止收尾] 保持当前游戏状态              ",
        "═══════════════════════════════════════════════════════════════",
    ]
    STOP_NOW = datetime(2026, 11, 30, 13, 23, 1)
    EXPIRED = {"state": "stalled", "stalled_reasons": ["heartbeat_expired"],
               "webui": {"available": True}, "emulator": {"online": True}}

    def test_px2451_manual_stop_does_not_report_heartbeat_expired(self):
        self.assertEqual(patrol.manual_stop_state(self.PX2451_STOP), (True, False))
        with patch.object(patrol, "log") as log:
            self.assertEqual(patrol.alas_findings(self.EXPIRED, self.PX2451_STOP, self.STOP_NOW), [])
        log.assert_any_call("ALAS 已通过 WebUI 手动停止，不告警心跳：heartbeat_expired")

    def test_manual_stop_keeps_host_and_real_stuck_alerts(self):
        summary = {**self.EXPIRED, "stalled_reasons": ["heartbeat_expired", "task_error", "ssh_unreachable"]}
        stuck = ["2026-11-30 13:20:00.000 | ERROR | [错误] 游戏状态无法推进",
                 "异常：GameStuckError: Scroll drag page error."] * 3
        with patch.object(patrol, "log"):
            keys = [f["key"] for f in patrol.alas_findings(summary, stuck + self.PX2451_STOP, self.STOP_NOW)]
        self.assertEqual(keys[:2], ["alas:ssh_unreachable", "alas:stalled:task_error"])
        self.assertTrue(keys[2].startswith("alas:stuck:"))
        down = {**self.EXPIRED, "webui": {"available": False}}
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(down, self.PX2451_STOP, self.STOP_NOW)],
                             ["alas:webui_down"])

    def test_manual_stop_with_close_emulator_reports_nothing(self):
        for closing in (["2026-11-30 12:53:16.557 | INFO | [停止后操作] close_emulator"],
                        ["2026-11-30 12:53:16.557 | INFO | [停止后操作] close_emulator",
                         "2026-11-30 12:53:20.000 | INFO | [WebUI-停止收尾] 模拟器已关闭"],
                        ["2026-11-30 12:53:20.000 | INFO | [WebUI-停止收尾] 模拟器已关闭"]):
            with self.subTest(closing=closing):
                lines = self.PX2451_STOP[:4] + closing
                self.assertEqual(patrol.manual_stop_state(lines), (True, True))
                summary = {**self.EXPIRED, "emulator": {"online": False}}
                with patch.object(patrol, "log"):
                    self.assertEqual(patrol.alas_findings(summary, lines, self.STOP_NOW), [])
                self.assertEqual(patrol.unobserved_keys(summary, None, {}, []),
                                 frozenset({"alas:emulator_offline"}))

    def test_manual_stop_without_closing_still_reports_emulator_offline(self):
        summary = {**self.EXPIRED, "emulator": {"online": False}}
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(summary, self.PX2451_STOP, self.STOP_NOW)],
                             ["alas:emulator_offline"])

    def test_manual_stop_during_wait_with_closed_emulator_stays_quiet_after_target(self):
        lines = ["2026-11-30 12:00:00 | INFO | [AzurPilot] 等待直到 2026-11-30 13:00:00 执行任务 `Commission`",
                 "2026-11-30 12:00:01 | INFO | [AzurPilot] 等待期间已关闭模拟器"] + self.PX2451_STOP[2:]
        summary = {**self.EXPIRED, "emulator": {"online": False}}
        with patch.object(patrol, "log"):
            self.assertEqual(patrol.alas_findings(summary, lines, self.STOP_NOW), [])
        self.assertEqual(patrol.manual_stop_state(lines[:2]), (False, False))
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines[:2], self.STOP_NOW)],
                             ["alas:emulator_offline", "alas:stalled:heartbeat_expired"])

    def test_restart_after_manual_stop_reenables_heartbeat_alert(self):
        for restart in ("2026-11-30 16:48:20.068 | INFO | [AzurPilot] 启动调度器循环: alas",
                        "2026-11-30 16:48:30.000 | INFO | [AzurPilot] 调度器: 开始任务 `Commission`",
                        "2026-11-30 16:48:30.000 | INFO | <<< 应用重启 >>>",
                        "2026-11-30 16:48:30.000 | INFO | [AzurPilot] 等待直到 2026-11-30 16:50:00 执行任务 `Commission`"):
            with self.subTest(restart=restart):
                lines = self.PX2451_STOP + ["START", restart, "2026-11-30 16:49:00.000 | INFO | [服务器] cn"]
                self.assertEqual(patrol.manual_stop_state(lines), (False, False))
                self.assertEqual([f["key"] for f in patrol.alas_findings(
                    self.EXPIRED, lines, datetime(2026, 11, 30, 17, 30))], ["alas:stalled:heartbeat_expired"])

    def test_restart_discards_previous_scheduler_wait(self):
        """QA-001：旧等待未到期、手动停止后重启、首个任务前卡住，仍要报心跳过期和模拟器掉线。"""
        old_wait = ["2026-11-30 12:00:00 | INFO | [AzurPilot] 等待直到 2026-11-30 18:00:00 执行任务 `Commission`",
                    "2026-11-30 12:00:01 | INFO | [AzurPilot] 等待期间已关闭模拟器"] + self.PX2451_STOP[2:]
        started = "2026-11-30 16:48:20.068 | INFO | [AzurPilot] 启动调度器循环: alas"
        now = datetime(2026, 11, 30, 17, 30)
        self.assertEqual(patrol.scheduler_wait(old_wait + [started]), (None, False))
        for online, expected in ((True, ["alas:stalled:heartbeat_expired"]),
                                 (False, ["alas:emulator_offline", "alas:stalled:heartbeat_expired"])):
            with self.subTest(online=online):
                summary = {**self.EXPIRED, "emulator": {"online": online}}
                self.assertEqual([f["key"] for f in patrol.alas_findings(summary, old_wait + [started], now)],
                                 expected)
        # 新调度器自己进入等待时照常按新的等待抑制。
        new_wait = "2026-11-30 16:48:30 | INFO | [AzurPilot] 等待直到 2026-11-30 18:00:00 执行任务 `Commission`"
        with patch.object(patrol, "log"):
            self.assertEqual(patrol.alas_findings(self.EXPIRED, old_wait + [started, new_wait], now), [])
        # 一直没重启：等待中关掉的模拟器过了原唤醒时间仍保持静默。
        summary = {**self.EXPIRED, "emulator": {"online": False}}
        with patch.object(patrol, "log"):
            self.assertEqual(patrol.alas_findings(summary, old_wait, datetime(2026, 11, 30, 18, 30)), [])

    def test_standalone_task_after_manual_stop_reenables_heartbeat_alert(self):
        """QA-003：停止后 WebUI 单独跑仓库统计，不走调度器循环；卡住时心跳过期要照报。"""
        task = ["2026-11-30 16:50:00.000 | INFO | 仓库统计",
                "2026-11-30 16:50:05.000 | INFO | [UI] 导航到 page_storage"]
        now = datetime(2026, 11, 30, 17, 30)
        for extra in (task, ["═" * 20, "START", "═" * 20] + task, ["START"]):
            with self.subTest(extra=extra):
                lines = self.PX2451_STOP + extra
                self.assertEqual(patrol.manual_stop_state(lines), (False, False))
                self.assertEqual([f["key"] for f in patrol.alas_findings(self.EXPIRED, lines, now)],
                                 ["alas:stalled:heartbeat_expired"])

    ONEOFF_FINISHED = ["═" * 20, "START", "═" * 20,
                       "2026-11-30 16:50:00.000 | INFO | 仓库统计",
                       "2026-11-30 16:50:05.000 | INFO | [UI] 导航到 page_storage",
                       "2026-11-30 16:53:00.000 | INFO | [alas] exited. Reason: Finish", ""]

    def test_finished_standalone_task_after_stop_returns_to_quiet(self):
        """QA-004：停止后单独跑完的任务正常退出，实例回到无 worker 的静止状态。"""
        now = datetime(2026, 11, 30, 17, 30)
        for extra in (self.ONEOFF_FINISHED, self.ONEOFF_FINISHED * 2):
            with self.subTest(n=len(extra)):
                lines = self.PX2451_STOP + extra
                self.assertEqual(patrol.manual_stop_state(lines), (True, False))
                with patch.object(patrol, "log"):
                    self.assertEqual(patrol.alas_findings(self.EXPIRED, lines, now), [])

    def test_unfinished_or_scheduler_worker_after_stop_still_alerts(self):
        now = datetime(2026, 11, 30, 17, 30)
        unfinished = self.ONEOFF_FINISHED[:5]
        scheduler_exit = ["START", "2026-11-30 16:48:20.068 | INFO | [AzurPilot] 启动调度器循环: alas",
                          "2026-11-30 16:53:00.000 | INFO | [alas] exited. Reason: Finish"]
        cases = {
            "第二个任务没跑完": self.PX2451_STOP + self.ONEOFF_FINISHED + unfinished,
            "调度器循环退出": self.PX2451_STOP + scheduler_exit,
            "之前没有手动停止": self.PX2451_STOP[:2] + self.ONEOFF_FINISHED,
        }
        for name, lines in cases.items():
            with self.subTest(name):
                self.assertEqual(patrol.manual_stop_state(lines), (False, False))
                self.assertEqual([f["key"] for f in patrol.alas_findings(self.EXPIRED, lines, now)],
                                 ["alas:stalled:heartbeat_expired"])

    def test_task_after_close_emulator_stop_revokes_expected_shutdown(self):
        lines = self.PX2451_STOP[:4] + ["2026-11-30 12:53:16.557 | INFO | [停止后操作] close_emulator",
                                        "2026-11-30 12:53:20.000 | INFO | [WebUI-停止收尾] 模拟器已关闭"]
        self.assertEqual(patrol.manual_stop_state(lines + self.ONEOFF_FINISHED), (True, False))
        summary = {**self.EXPIRED, "emulator": {"online": False}}
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(
                summary, lines + self.ONEOFF_FINISHED, datetime(2026, 11, 30, 17, 30))], ["alas:emulator_offline"])

    def test_stop_block_own_logs_are_not_new_activity(self):
        """goto_main 收尾会先点击再写「已返回主页面」，这些都属于收尾块本身。"""
        lines = self.PX2451_STOP[:4] + [
            "2026-11-30 12:53:16.557 | INFO | [停止后操作] goto_main",
            "2026-11-30 12:53:17.000 | INFO | [设备-控制] 点击 (1249,   35) @ GOTO_MAIN",
            "2026-11-30 12:53:19.000 | INFO | [WebUI-停止收尾] 已返回主页面",
            "═" * 20,
        ]
        self.assertEqual(patrol.manual_stop_state(lines), (True, False))
        with patch.object(patrol, "log"):
            self.assertEqual(patrol.alas_findings(self.EXPIRED, lines, self.STOP_NOW), [])

    def test_worker_start_discards_previous_scheduler_wait(self):
        lines = ["2026-11-30 12:00:00 | INFO | [AzurPilot] 等待直到 2026-11-30 18:00:00 执行任务 `Commission`",
                 "2026-11-30 12:00:01 | INFO | [AzurPilot] 等待期间已关闭模拟器"] + self.PX2451_STOP[2:] + \
                ["START", "2026-11-30 16:50:00.000 | INFO | 仓库统计"]
        self.assertEqual(patrol.scheduler_wait(lines), (None, False))
        summary = {**self.EXPIRED, "emulator": {"online": False}}
        self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines, datetime(2026, 11, 30, 17, 30))],
                         ["alas:emulator_offline", "alas:stalled:heartbeat_expired"])

    def _write_old_stop_log(self, root: Path, kind: str, lines: list[str]) -> None:
        (root / "log" / "bak").mkdir(parents=True)
        text = ("\n".join(lines) + "\n").encode("utf-8")
        if kind == "txt":
            (root / "log" / "2026-11-30_alas.txt").write_bytes(text)
        elif kind == "bak-txt":  # logger.expire() 的 copy 模式
            (root / "log" / "bak" / "2026-11-30_alas.txt").write_bytes(text)
        elif kind == "zip":
            with zipfile.ZipFile(root / "log" / "bak" / "2026-11-30_alas.zip", "w") as archive:
                archive.writestr("2026-11-30_alas.txt", text)
        else:
            src = root / "2026-11-30_alas.txt"
            src.write_bytes(text)
            older = root / "2026-11-29_alas.txt"
            older.write_text("2026-11-29 10:00:00 | INFO | [AzurPilot] 调度器: 开始任务 `Commission`\n", encoding="utf-8")
            with tarfile.open(root / "log" / "bak" / "2026-11-29~2026-11-30_alas.tar.bz2", "w:bz2") as archive:
                archive.add(older, arcname=older.name)
                archive.add(src, arcname=src.name)
            src.unlink()
            older.unlink()
        # 别的实例、更新但非本实例的日志不能被误读
        (root / "log" / "2026-12-01_farm.txt").write_text("2026-12-01 09:00:00 | INFO | x\n", encoding="utf-8")

    def test_manual_stop_older_than_two_days_does_not_refile(self):
        """QA-002：停止后实例不再写日志，两天后停止收尾块只在旧日志或归档里，也不能重新误报。"""
        for kind in ("txt", "bak-txt", "zip", "tar"):
            for reason in ("heartbeat_expired", "heartbeat_absent"):
                with self.subTest(kind=kind, reason=reason), TemporaryDirectory() as directory:
                    root = Path(directory)
                    self._write_old_stop_log(root, kind, self.PX2451_STOP)
                    summary = {**self.EXPIRED, "stalled_reasons": [reason]}
                    posted, _ = self._run_main(root, [summary] * 2, ["2026-12-02 13:00:00", "2026-12-04 13:00:00"])
                    self.assertEqual(posted, [])

    def test_old_log_without_stop_still_alerts_after_two_days(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_old_stop_log(root, "zip", self.PX2451_STOP[:2])
            posted, _ = self._run_main(root, [self.EXPIRED], ["2026-12-02 13:00:00"])
            self.assertEqual(posted, ["alas:stalled:heartbeat_expired"])
        with TemporaryDirectory() as directory:
            posted, _ = self._run_main(Path(directory), [self.EXPIRED], ["2026-12-02 13:00:00"])
            self.assertEqual(posted, ["alas:stalled:heartbeat_expired"], "完全没有日志时照旧告警")

    def test_real_stall_without_stop_marker_still_alerts(self):
        lines = self.PX2451_STOP[:2] + ["2026-11-30 12:53:17.000 | INFO | [设备-控制] 点击 (1249, 35) @ GOTO_MAIN"]
        self.assertEqual(patrol.manual_stop_state(lines), (False, False))
        self.assertEqual([f["key"] for f in patrol.alas_findings(self.EXPIRED, lines, self.STOP_NOW)],
                         ["alas:stalled:heartbeat_expired"])

    def test_main_px2451_replay_posts_nothing(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "log").mkdir()
            (root / "log" / "2026-11-30_alas.txt").write_text("\n".join(self.PX2451_STOP) + "\n", encoding="utf-8")
            posted, _ = self._run_main(root, [self.EXPIRED] * 2, ["2026-11-30 13:23:01", "2026-11-30 13:53:01"])
            self.assertEqual(posted, [])
            with (root / "log" / "2026-11-30_alas.txt").open("a", encoding="utf-8") as f:
                f.write("2026-11-30 16:48:20.068 | INFO | [AzurPilot] 启动调度器循环: alas\n")
            posted, _ = self._run_main(root, [self.EXPIRED], ["2026-11-30 17:30:00"])
            self.assertEqual(posted, ["alas:stalled:heartbeat_expired"])

    def test_state_isolates_alas_instances_and_keeps_host_alerts_shared(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state.json"
            args = ["--state", str(state), "--now", str(NOW)]
            webui_down = {"webui": {"available": False}}
            failed = {**webui_down, "state": "stalled", "stalled_reasons": ["task_error"]}
            maa = patrol.finding("maa:log_stale", "INFO", "t", "d", [])
            with patch.object(patrol, "LOG_PATH", root / "patrol.log"), \
                 patch.object(patrol, "ALAS_ROOT", root), patch.object(patrol, "post") as post, \
                 patch.object(patrol, "run_probe", side_effect=[failed, failed, webui_down, webui_down]), \
                 patch.object(patrol, "maa_findings", return_value=[maa]):
                self.assertEqual(patrol.main(args), 0)
                for _ in range(3):
                    self.assertEqual(patrol.main(args + ["--instance", "farm"]), 0)
            alerts = [call.args[0] for call in post.call_args_list]
            self.assertEqual([alert.get("instance") for alert in alerts], ["ap", None, None, "farm"])
            self.assertEqual([alert["key"] for alert in alerts].count("alas:webui_down"), 1)
            self.assertNotEqual(alerts[0]["fingerprint"], alerts[3]["fingerprint"])
            self.assertIn("ALAS 实例：farm", patrol.render(alerts[3]))
            data = json.loads(state.read_text(encoding="utf-8"))
            self.assertIn(maa["fingerprint"], data["open"])
            self.assertIn(alerts[0]["fingerprint"], data["instances"]["ap"]["open"])
            self.assertEqual(data["instances"]["farm"]["open"], {})

    def test_emulator_offline_cooldown_does_not_cross_instances(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "log"
            log.mkdir()
            (log / "2026-11-23_ap.txt").write_text(
                "2026-11-23 20:00:00 | INFO | [AzurPilot] 等待直到 2026-11-23 23:30:00 执行任务 `Commission`\n"
                "2026-11-23 20:00:01 | INFO | [AzurPilot] 等待期间已关闭模拟器\n",
                encoding="utf-8",
            )
            args = ["--state", str(root / "state.json"), "--maa-log", str(root / "asst.log")]
            offline = {"state": "stalled", "emulator": {"online": False},
                       "stalled_reasons": ["emulator_offline"]}
            with patch.object(patrol, "ALAS_ROOT", root), patch.object(patrol, "LOG_PATH", root / "patrol.log"), \
                 patch.object(patrol, "run_probe", return_value=offline), patch.object(patrol, "post") as post:
                self.assertEqual(patrol.main(args + ["--instance", "ap", "--now", str(NOW)]), 0)
                post.assert_not_called()
                self.assertEqual(patrol.main(args + ["--instance", "farm", "--now", str(NOW)]), 0)
                self.assertEqual(post.call_count, 1)
                self.assertEqual(patrol.main(args + ["--instance", "ap", "--now", "2026-11-23 23:45:00"]), 0)
            alerts = [call.args[0] for call in post.call_args_list]
            self.assertEqual([(f["instance"], f["key"]) for f in alerts],
                             [("farm", "alas:emulator_offline"), ("ap", "alas:emulator_offline")])

    def test_legacy_cooldown_is_preserved_only_for_confirmed_instance(self):
        key = "alas:stalled:task_error,webui_unavailable"
        record = {"key": key, "alerted_at": NOW.isoformat(), "clean_runs": 1}
        state = {"open": {patrol.fingerprint(key): record}}
        patrol.prepare_state(state, None)
        self.assertIn(patrol.fingerprint("alas:webui_down"), state["open"])
        self.assertIn(patrol.fingerprint("alas:stalled:task_error"), state["legacy_alas"])
        self.assertEqual(state["instances"], {})
        patrol.prepare_state(state, "alas")
        key = "alas:stalled:task_error"
        records = state["instances"]["alas"]["open"]
        fp = patrol.instance_fingerprint("alas", key)
        self.assertEqual(records[fp], {**record, "key": key})
        alert = {**patrol.finding(key, "WARNING", "t", "d", []), "fingerprint": fp}
        self.assertEqual(patrol.decide([alert], state["instances"]["alas"], NOW), [])
        self.assertEqual(state["legacy_alas"], {})

    # ------------------------------------------------------------ PX-2385
    def test_webui_down_suppresses_derived_heartbeat_and_emulator_alerts(self):
        for reason in ("heartbeat_expired", "heartbeat_absent"):
            with self.subTest(reason=reason):
                summary = {"state": "stalled", "webui": {"available": False}, "emulator": {"online": False},
                           "stalled_reasons": ["emulator_offline", "webui_unavailable", reason]}
                with patch.object(patrol, "log"):
                    self.assertEqual([f["key"] for f in patrol.alas_findings(summary, [], NOW)],
                                     ["alas:webui_down"])
        summary = {"state": "stalled", "webui": {"available": False}, "emulator": {"online": False},
                   "stalled_reasons": ["webui_unavailable", "heartbeat_expired", "task_error", "ssh_unreachable"]}
        with patch.object(patrol, "log"):
            alerts = patrol.alas_findings(summary, STUCK * 3, NOW)
            keys = [f["key"] for f in alerts]
        # 只抑制衍生现象：task_error、SSH、重复卡住仍照常报
        self.assertEqual(keys[:3], ["alas:webui_down", "alas:ssh_unreachable", "alas:stalled:heartbeat_expired,task_error"])
        self.assertIn("task_error", alerts[2]["title"])
        self.assertNotIn("heartbeat_expired", alerts[2]["title"])
        self.assertNotIn("heartbeat_expired", alerts[2]["detail"])
        self.assertTrue(keys[3].startswith("alas:stuck:"))

    def test_webui_up_still_reports_real_stalls(self):
        for reason in ("heartbeat_expired", "task_error"):
            with self.subTest(reason=reason):
                summary = {"state": "stalled", "webui": {"available": True}, "stalled_reasons": [reason]}
                self.assertEqual([f["key"] for f in patrol.alas_findings(summary, [], NOW)],
                                 [f"alas:stalled:{reason}"])

    def test_configured_serial_decides_emulator_online(self):
        ark = {"serial": "127.0.0.1:16480", "state": "device"}
        summary = {"webui": {"available": True},
                   "emulator": {"online": True, "serial": "127.0.0.1:16480", "devices_found": [ark]}}
        found = patrol.alas_findings(summary, [], NOW, "127.0.0.1:16448")
        self.assertEqual([f["key"] for f in found], ["alas:emulator_offline"])
        self.assertIn("127.0.0.1:16448", found[0]["detail"])
        for state, keys in (("device", []), ("offline", ["alas:emulator_offline"])):
            with self.subTest(state=state):
                both = {**summary, "emulator": {**summary["emulator"], "devices_found": [
                    ark, {"serial": "127.0.0.1:16448", "state": state}]}}
                self.assertEqual([f["key"] for f in patrol.alas_findings(both, [], NOW, "127.0.0.1:16448")], keys)
        # 没配置串口或探针没给设备列表：沿用探针自己的 online
        self.assertEqual(patrol.alas_findings(summary, [], NOW, None), [])
        self.assertEqual(patrol.alas_findings({"emulator": {"online": True}}, [], NOW, "127.0.0.1:16448"), [])
        lines = ["2026-11-23 20:00:00 | INFO | [AzurPilot] 等待直到 2026-11-24 01:00:00 执行任务 `Commission`",
                 "2026-11-23 20:00:01 | INFO | [AzurPilot] 等待期间已关闭模拟器"]
        self.assertEqual(patrol.alas_findings(summary, lines, NOW, "127.0.0.1:16448"), [], "合法关模拟器仍不告警")

    def test_instance_serial_reads_config_and_tolerates_bad_input(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertIsNone(patrol.instance_serial(root, "alas"), "配置目录缺失")
            (root / "config").mkdir()
            config = root / "config" / "alas.json"
            cases = [
                (json.dumps({"Alas": {"Emulator": {"Serial": " 127.0.0.1:16448 "}}}), "127.0.0.1:16448"),
                (json.dumps({"Alas": {"Emulator": {"Serial": "auto"}}}), None),
                (json.dumps({"Alas": {"Emulator": {"Serial": ""}}}), None),
                (json.dumps({"Alas": {"Emulator": {"Serial": 16448}}}), None),
                (json.dumps({"Alas": {"Emulator": "x"}}), None),
                (json.dumps({"Alas": None}), None),
                (json.dumps([1]), None),
                ("{not json", None),
            ]
            for text, expected in cases:
                with self.subTest(text=text):
                    config.write_text(text, encoding="utf-8")
                    self.assertEqual(patrol.instance_serial(root, "alas"), expected)
            self.assertIsNone(patrol.instance_serial(root, "other"))

    def _run_main(self, root: Path, summaries: list[dict], now_list: list[str], instance: str = "alas"):
        args = ["--state", str(root / "state.json"), "--maa-log", str(root / "asst.log"), "--instance", instance]
        with patch.object(patrol, "ALAS_ROOT", root), patch.object(patrol, "LOG_PATH", root / "patrol.log"), \
             patch.object(patrol, "run_probe", side_effect=summaries), patch.object(patrol, "post") as post:
            for now in now_list:
                self.assertEqual(patrol.main(args + ["--now", now]), 0)
        return [call.args[0]["key"] for call in post.call_args_list], \
            json.loads((root / "state.json").read_text(encoding="utf-8"))

    def test_webui_down_preserves_mixed_stall_cooldown(self):
        key = "alas:stalled:heartbeat_expired,task_error"
        mixed = {"state": "stalled", "stalled_reasons": ["task_error", "heartbeat_expired"]}
        down = {"webui": {"available": False}}
        times = [f"2026-11-23 {h}:15:00" for h in range(18, 23)]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            posted, _ = self._run_main(root, [down, mixed], times[:2])
            self.assertEqual(posted, ["alas:webui_down", key])
            posted, data = self._run_main(root, [{**mixed, **down}] * 2 + [mixed], times[2:])
            self.assertEqual(posted, [])
            records = data["instances"]["alas"]["open"]
            self.assertEqual(list(records), [patrol.instance_fingerprint("alas", key)])
            self.assertEqual(next(iter(records.values()))["alerted_at"], "2026-11-23T19:15:00")

    def test_new_task_error_during_webui_outage_still_posts(self):
        heartbeat = {"state": "stalled", "stalled_reasons": ["heartbeat_expired"]}
        down = {**heartbeat, "webui": {"available": False}}
        mixed = {**down, "stalled_reasons": ["heartbeat_expired", "task_error"]}
        times = [f"2026-11-23 {h}:15:00" for h in range(18, 22)]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self._run_main(root, [heartbeat, down], times[:2])
            posted, _ = self._run_main(root, [mixed, mixed], times[2:])
            self.assertEqual(posted, ["alas:stalled:heartbeat_expired,task_error"])

    def test_webui_down_replay_px2373_posts_nothing_new(self):
        # 11-28 重启后 ALAS 未启动：webui_down 已在冷却期，升级巡检后不能再补发 heartbeat_expired
        down = {"state": "stalled", "webui": {"available": False}, "emulator": {"online": False},
                "stalled_reasons": ["emulator_offline", "webui_unavailable", "heartbeat_expired"]}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fp = patrol.fingerprint("alas:webui_down")
            (root / "state.json").write_text(json.dumps({"open": {fp: {
                "key": "alas:webui_down", "first_seen": "2026-11-23T10:00:00", "last_seen": "2026-11-23T10:00:00",
                "alerted_at": "2026-11-23T10:00:00", "clean_runs": 0}}}), encoding="utf-8")
            posted, _ = self._run_main(root, [down] * 3, [str(NOW), "2026-11-23 21:15:00", "2026-11-23 22:15:00"])
        self.assertEqual(posted, [])

    def test_webui_down_freezes_instance_records_until_webui_returns(self):
        stalled = {"state": "stalled", "webui": {"available": True}, "emulator": {"online": False},
                   "stalled_reasons": ["emulator_offline", "heartbeat_expired", "task_error"]}
        down = {"state": "stalled", "webui": {"available": False}, "emulator": {"online": False},
                "stalled_reasons": ["emulator_offline", "webui_unavailable", "heartbeat_expired"]}
        healthy = {"state": "healthy", "webui": {"available": True}, "emulator": {"online": True},
                   "stalled_reasons": []}
        times = [f"2026-11-23 {h}:15:00" for h in range(18, 24)]
        with TemporaryDirectory() as directory:
            posted, data = self._run_main(Path(directory), [stalled, down, down, down, stalled], times[:5])
        self.assertEqual(posted, ["alas:emulator_offline", "alas:stalled:heartbeat_expired,task_error",
                                  "alas:webui_down"], "WebUI 离线 3 轮后恢复、问题仍在：不重发实例级告警")
        records = data["instances"]["alas"]["open"].values()
        self.assertEqual(sorted(r["key"] for r in records),
                         ["alas:emulator_offline", "alas:stalled:heartbeat_expired,task_error"])
        self.assertTrue(all(r["clean_runs"] == 0 for r in records))
        with TemporaryDirectory() as directory:
            _, data = self._run_main(Path(directory), [stalled, down, healthy, healthy], times[:4])
        self.assertEqual(data["instances"]["alas"]["open"], {}, "WebUI 恢复且健康：2 轮后清掉")

    def test_main_uses_instance_serial_when_other_emulator_is_online(self):
        ark = {"webui": {"available": True}, "emulator": {
            "online": True, "serial": "127.0.0.1:16480",
            "devices_found": [{"serial": "127.0.0.1:16480", "state": "device"}]}}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config").mkdir()
            (root / "config" / "alas.json").write_text(
                json.dumps({"Alas": {"Emulator": {"Serial": "127.0.0.1:16448"}}}), encoding="utf-8")
            posted, _ = self._run_main(root, [ark], [str(NOW)])
            self.assertEqual(posted, ["alas:emulator_offline"])
            posted, _ = self._run_main(root, [ark], [str(NOW)], instance="farm")
            self.assertEqual(posted, [], "没有实例配置时沿用探针结果")

    # ------------------------------------------------------------ PX-2385 QA-002 / QA-003
    def test_webui_down_task_error_gaining_heartbeat_is_not_refiled(self):
        # QA-002：离线第一轮只有 task_error，下一轮心跳自然过期，不能换成组合 key 再建票
        down = {"state": "stalled", "webui": {"available": False}, "emulator": {"online": True}}
        task = {**down, "stalled_reasons": ["webui_unavailable", "task_error"]}
        task_hb = {**down, "stalled_reasons": ["webui_unavailable", "task_error", "heartbeat_expired"]}
        back = {"state": "stalled", "webui": {"available": True}, "emulator": {"online": True},
                "stalled_reasons": ["task_error"]}
        times = [f"2026-11-29 {h}:15:00" for h in range(18, 23)]
        with TemporaryDirectory() as directory:
            posted, data = self._run_main(Path(directory), [task, task_hb, task_hb, back, back], times)
        self.assertEqual(posted, ["alas:stalled:task_error", "alas:webui_down"])
        self.assertEqual([r["key"] for r in data["instances"]["alas"]["open"].values()], ["alas:stalled:task_error"])

    def test_webui_down_mixed_record_covers_task_error_only_round(self):
        # QA-001 不回退：已报 heartbeat_expired,task_error，离线后本轮只剩 task_error 也不重发
        key = "alas:stalled:heartbeat_expired,task_error"
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "state.json").write_text(json.dumps({"open": {}, "instances": {"alas": {"open": {
                patrol.instance_fingerprint("alas", key): {
                    "key": key, "first_seen": "2026-11-29T17:15:00", "last_seen": "2026-11-29T17:15:00",
                    "alerted_at": "2026-11-29T17:15:00", "clean_runs": 0}}}}}), encoding="utf-8")
            only_task = {"state": "stalled", "webui": {"available": False},
                         "stalled_reasons": ["webui_unavailable", "task_error"]}
            posted, data = self._run_main(root, [only_task] * 2, ["2026-11-29 18:15:00", "2026-11-29 19:15:00"])
        self.assertEqual(posted, ["alas:webui_down"])
        self.assertEqual([r["key"] for r in data["instances"]["alas"]["open"].values()], [key])

    def test_offline_stall_key_only_merges_same_task_reasons(self):
        records = {"a": {"key": "alas:stalled:heartbeat_expired", "alerted_at": "2026-11-29T18:00:00"},
                   "b": {"key": "alas:stalled:heartbeat_absent", "alerted_at": "2026-11-29T18:00:00"}}
        for key in ("alas:stalled:task_error", "alas:stalled:heartbeat_expired,task_error"):
            with self.subTest(key=key):
                self.assertEqual(patrol.offline_stall_key(key, records), key, "纯心跳记录不能压住新 task_error")
        self.assertEqual(patrol.offline_stall_key("alas:stalled:heartbeat_expired", records),
                         "alas:stalled:heartbeat_expired", "没有任务类原因时不合并")
        self.assertEqual(patrol.offline_stall_key("alas:stuck:0123456789abcdef", records), "alas:stuck:0123456789abcdef")

    def test_webui_up_does_not_merge_heartbeat_change(self):
        up = {"state": "stalled", "webui": {"available": True}, "emulator": {"online": True}}
        times = ["2026-11-29 18:15:00", "2026-11-29 19:15:00"]
        with TemporaryDirectory() as directory:
            posted, _ = self._run_main(Path(directory), [
                {**up, "stalled_reasons": ["task_error"]},
                {**up, "stalled_reasons": ["task_error", "heartbeat_expired"]}], times)
        self.assertEqual(posted, ["alas:stalled:task_error", "alas:stalled:heartbeat_expired,task_error"],
                         "WebUI 在线时心跳变化按事实告警")

    def _emu(self, *serials: str) -> dict:
        return {"state": "healthy", "webui": {"available": True}, "stalled_reasons": [], "emulator": {
            "online": bool(serials), "serial": serials[0] if serials else "auto",
            "devices_found": [{"serial": s, "state": "device"} for s in serials]}}

    def test_selector_resolves_to_real_adb_serial(self):
        keys = lambda summary, serial: [f["key"] for f in patrol.alas_findings(summary, [], NOW, serial)]
        for selector in ("bluestacks5-hyperv", "bluestacks4-hyperv-2"):
            with self.subTest(selector=selector), \
                 patch.object(patrol, "bluestacks_hyperv_serial", return_value="127.0.0.1:5565") as resolve:
                self.assertEqual(keys(self._emu("127.0.0.1:5565"), selector), [])
                self.assertEqual(keys(self._emu("127.0.0.1:16480"), selector), ["alas:emulator_offline"])
                resolve.assert_called_with(selector)
        self.assertEqual(keys(self._emu("127.0.0.1:58526"), "wsa-0"), [])
        self.assertEqual(keys(self._emu("127.0.0.1:16480"), "wsa-0"), ["alas:emulator_offline"])
        # 解析失败：回退探针自己的 online，不拿原始选择器字符串比对
        with patch.object(patrol, "bluestacks_hyperv_serial", return_value=None):
            self.assertEqual(keys(self._emu("127.0.0.1:5565"), "bluestacks5-hyperv"), [])
            self.assertEqual(keys(self._emu(), "bluestacks5-hyperv"), ["alas:emulator_offline"])

    def test_explicit_serial_pairs_and_fallbacks(self):
        keys = lambda summary, serial: [f["key"] for f in patrol.alas_findings(summary, [], NOW, serial)]
        self.assertEqual(keys(self._emu("127.0.0.1:16480"), "127.0.0.1:16448"), ["alas:emulator_offline"])
        self.assertEqual(keys(self._emu("127.0.0.1:16480", "127.0.0.1:16448"), "127.0.0.1:16448"), [])
        for config, device in (("emulator-5554", "127.0.0.1:5555"), ("127.0.0.1:5555", "emulator-5554"),
                               ("127.0.0.1:5619", "emulator-5618"), ("16448", "127.0.0.1:16448"),
                               ("127.0.0.1：16448", "127.0.0.1:16448")):
            with self.subTest(config=config):
                self.assertEqual(keys(self._emu(device), config), [])
        self.assertEqual(keys(self._emu("emulator-5620"), "127.0.0.1:5621"), ["alas:emulator_offline"],
                         "超出配对范围不按同一台算")
        for config in ("auto", "azurpilot_android", "http://127.0.0.1:7912"):
            with self.subTest(config=config):
                self.assertEqual(keys(self._emu("127.0.0.1:16480"), config), [], "非 adb serial 回退探针结果")
        self.assertEqual(keys({"webui": {"available": True}, "emulator": {"online": True}}, "127.0.0.1:16448"), [])

    def test_odd_port_digits_normalize_or_fall_back(self):
        # PX-2555：上标数字曾让 int() 抛 ValueError 整轮崩溃；全角、前导零拼出的串口和 adb 对不上而误报离线
        keys = lambda summary, serial: [f["key"] for f in patrol.alas_findings(summary, [], NOW, serial)]
        for config in ("１６４４８", "016448", "127.0.0.1:１６４４８", "127.0.0.1:016448", "127.0.0.1：０１６４４８",
                       "16448", "127.0.0.1:16448"):
            with self.subTest(config=config):
                self.assertEqual(patrol.adb_serial(config), "127.0.0.1:16448")
                self.assertEqual(keys(self._emu("127.0.0.1:16448"), config), [])
                self.assertEqual(keys(self._emu("127.0.0.1:16480"), config), ["alas:emulator_offline"],
                                 "规范后仍按真实串口判离线")
        self.assertEqual(patrol.adb_serial("emulator-５５５４"), "emulator-5554")
        self.assertEqual(patrol.adb_serial("5555.16384"), "127.0.0.1:16384")
        huge = "9" * 5000
        for config in ("1644²", "127.0.0.1:1644²", "127.0.0.1:", "127.0.0.1:-1", "127.0.0.1:0",
                       "127.0.0.1:70000", "emulator-", "emulator-5554²", "１２７.0.0.1:16448",
                       "-1", "0", "1000", "65536", "70000", "+16448", "emulator-0", "emulator--1",
                       huge, f"127.0.0.1:{huge}", f"emulator-{huge}", f"{'0' * 5000}16448"):
            with self.subTest(config=config):
                self.assertIsNone(patrol.adb_serial(config))
                self.assertEqual(keys(self._emu("127.0.0.1:16480"), config), [], "认不了回退探针 online")
                self.assertEqual(keys(self._emu(), config), ["alas:emulator_offline"], "探针说离线照报")
        self.assertEqual(patrol.revise_serial(f"5555.{huge}"), f"5555.{huge}")
        self.assertEqual(patrol.serial_pair(f"127.0.0.1:{huge}"), {f"127.0.0.1:{huge}"})
        with patch.object(patrol, "bluestacks_hyperv_serial", return_value="127.0.0.1:05565"):
            self.assertEqual(patrol.adb_serial("bluestacks5-hyperv"), "127.0.0.1:5565")
        self.assertEqual(patrol.port_number("６５５３５"), 65535)
        for text in ("", "0", "65536", "²", "+1", " 1", huge):
            with self.subTest(text=text):
                self.assertIsNone(patrol.port_number(text))

    def test_main_survives_superscript_serial(self):
        healthy = {"state": "healthy", "webui": {"available": True}, "stalled_reasons": [],
                   "emulator": {"online": True, "serial": "127.0.0.1:16448",
                                "devices_found": [{"serial": "127.0.0.1:16448", "state": "device"}]}}
        huge = "9" * 5000
        for serial, expected in (("1644²", []), ("１６４４８", []), ("016448", []),
                                 ("-1", []), ("0", []), ("70000", []), ("+16448", []),
                                 (huge, []), (f"127.0.0.1:{huge}", []),
                                 ("127.0.0.1:16480", ["alas:emulator_offline"])):
            with self.subTest(serial=serial), TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "config").mkdir()
                (root / "config" / "alas.json").write_text(
                    json.dumps({"Alas": {"Emulator": {"Serial": serial}}}, ensure_ascii=False), encoding="utf-8")
                posted, _ = self._run_main(root, [healthy], ["2026-11-23 20:15:00"])
                self.assertEqual(posted, expected)
                self.assertNotIn("ERROR", (root / "patrol.log").read_text(encoding="utf-8"))

    def test_bluestacks_hyperv_serial_reads_registry_and_conf_read_only(self):
        import sys
        import types
        with TemporaryDirectory() as directory:
            (Path(directory) / "bluestacks.conf").write_text(
                'bst.instance.Pie64.status.adb_port="5565"\nbst.instance.Rvc64_1.status.adb_port="5575"\n',
                encoding="utf-8")
            values = {r"SOFTWARE\BlueStacks_nxt_cn": {"UserDefinedDir": directory},
                      r"SOFTWARE\BlueStacks_bgp64_hyperv\Guests\Android_2\Config": {"BstAdbPort": 5585}}

            class Key:
                def __init__(self, _root, name):
                    if name not in values:
                        raise FileNotFoundError(name)
                    self.name = name

                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

            fake = types.SimpleNamespace(HKEY_LOCAL_MACHINE=0, OpenKey=Key,
                                         QueryValueEx=lambda key, name: (values[key.name][name], 1))
            with patch.dict(sys.modules, {"winreg": fake}):
                cases = {"bluestacks5-hyperv": "127.0.0.1:5565", "bluestacks5-hyperv-1": "127.0.0.1:5575",
                         "bluestacks5-hyperv-9": None, "bluestacks4-hyperv-2": "127.0.0.1:5585",
                         "bluestacks4-hyperv": None}
                for selector, expected in cases.items():
                    with self.subTest(selector=selector):
                        self.assertEqual(patrol.bluestacks_hyperv_serial(selector), expected)
            with patch.dict(sys.modules, {"winreg": None}):
                self.assertIsNone(patrol.bluestacks_hyperv_serial("bluestacks5-hyperv"), "非 Windows 环境回退")


    # ---------------------------------------------------------------- PX-2387
    def _maa_err_keys(self, asst: str, gui: str | None = None, running: bool = True,
                      now: datetime = NOW) -> list[str]:
        with TemporaryDirectory() as directory:
            maa_log = Path(directory) / "asst.log"
            maa_log.write_text(asst, encoding="utf-8")
            if gui is not None:
                (Path(directory) / "gui.log").write_text(gui, encoding="utf-8")
            with patch.object(patrol, "maa_process_running", return_value=running):
                findings = patrol.maa_findings(maa_log, now)
        return [f["key"] for f in findings if f["key"].startswith("maa:err:")]

    def test_known_benign_maa_errors_are_filtered(self):
        benign = [
            "Unknown task: FightSeries-OldMethodFlag",
            "Task FightSeries-OldMethodFlag not found",
            "asst::BattleFormationTask::set_specific_support_unit | Current support unit usage is not "
            "SupportUnitUsage::Specific",
            "asst::MedicineCounterTaskPlugin::init_count medicine reduce icon analyze failed",
            "Unknown subProfessionId: mechanizedrifleman for oper: 罗兰",
            "Unknown subProfessionId: skybreaker for oper: THRM-EX",
            r"LoadLibrary failed[filename=D:\模拟器\MuMuPlayer-12.0\nx_device/15.0/shell/sdk/external_renderer_ipc.dll] "
            "[GetLastError()=126] ",
            r"LoadLibrary failed[filename=C:\MuMu\nx_device\15.0\shell\sdk\external_renderer_ipc.dll] "
            "[GetLastError()=126]",
            "LoadLibrary failed[filename=nx_device/15.0/shell/sdk/external_renderer_ipc.dll] [GetLastError()=126]",
            "asst::VisionHelper::correct_rect image is empty",
            "asst::FightTimesTaskPlugin::analyze_stage_series unable to match series icon",
        ]
        asst = "".join(f"[2026-11-23 20:10:01.581][ERR][Px22880][Tx17964] {msg}\n" for msg in benign)
        self.assertEqual(self._maa_err_keys(asst), [])
        # 白名单与正则都是整行精确匹配：变体、其它版本/DLL 或同类非白名单报错不能被吞掉
        non_benign = [
            "Unknown task: FightSeries-OldMethodFlag-Extra",
            "Unknown subProfessionId:  for oper: 罗兰",
            "Unknown subProfessionId: mechanizedrifleman for oper: ",
            "Unknown professionId: sniper for oper: 罗兰",
            r"LoadLibrary failed[filename=D:\模拟器\MuMuPlayer-12.0\nx_device/12.0/shell/sdk/external_renderer_ipc.dll] "
            "[GetLastError()=126]",
            r"LoadLibrary failed[filename=D:\模拟器\MuMuPlayer-12.0\nx_device/15.0/shell/sdk/external_renderer_ipc.dll] "
            "[GetLastError()=193]",
            r"LoadLibrary failed[filename=D:\模拟器\MAA-win-x64\onnxruntime.dll] [GetLastError()=126]",
            r"LoadLibrary failed[filename=D:\模拟器\MuMuPlayer-12.0\nx_device/15.0/shell/sdk/other.dll] "
            "[GetLastError()=126]",
            r"LoadLibrary failed[filename=foo_nx_device/15.0/shell/sdk/external_renderer_ipc.dll] "
            "[GetLastError()=126]",
            "image is empty",
            "asst::VisionHelper::correct_rect roi out of bounds",
            "asst::FightTimesTaskPlugin::analyze_stage_series unable to match series icon extra",
        ]
        for msg in non_benign:
            with self.subTest(msg=msg):
                self.assertEqual(len(self._maa_err_keys(
                    f"[2026-11-23 20:10:01.581][ERR][Px1][Tx1] {msg}\n")), 1)

    def test_px2567_real_log_benign_errors_filtered_while_real_error_alerts(self):
        asst = (
            "[2026-12-03 03:39:45.833][ERR][Px92888][Tx17716] Unknown subProfessionId: mechanizedrifleman for oper: 罗兰\n"
            "[2026-12-03 04:00:18.634][INF][Px92888][Tx14730] Loading library"
            r"[filename=D:\模拟器\MuMuPlayer-12.0\nx_device/15.0/shell/sdk/external_renderer_ipc.dll]" "\n"
            "[2026-12-03 04:00:18.634][ERR][Px92888][Tx14730] LoadLibrary failed"
            r"[filename=D:\模拟器\MuMuPlayer-12.0\nx_device/15.0/shell/sdk/external_renderer_ipc.dll] "
            "[GetLastError()=126] \n"
            "[2026-12-03 04:00:18.638][INF][Px92888][Tx14730] Successfully loaded MuMu external renderer library "
            r"from:  D:\模拟器\MuMuPlayer-12.0\nx_device/12.0/shell/sdk/external_renderer_ipc" "\n"
            "[2026-12-03 04:02:25.819][ERR][Px92888][Tx12443] asst::VisionHelper::correct_rect image is empty\n"
            "[2026-12-03 04:08:06.899][ERR][Px92888][Tx12443] "
            "asst::FightTimesTaskPlugin::analyze_stage_series unable to match series icon\n"
        )
        now = datetime(2026, 12, 3, 4, 10, 0)
        self.assertEqual(self._maa_err_keys(asst, now=now), [])
        # 若真实 12.0 回退也失败或出现其它真报错，仍必须告警
        fallback_failed = asst + (
            "[2026-12-03 04:00:18.639][ERR][Px92888][Tx14730] LoadLibrary failed"
            r"[filename=D:\模拟器\MuMuPlayer-12.0\nx_device/12.0/shell/sdk/external_renderer_ipc.dll] "
            "[GetLastError()=126]\n"
        )
        self.assertEqual(len(self._maa_err_keys(fallback_failed, now=now)), 1)

    def test_real_maa_errors_still_alert(self):
        real = [
            "read timeout",
            "connect failed",
            "Failed to write to minitouch, try restart minitouch and re-write",
            "Failed to write to IOHandlerWin32, err 232",
            "Sub error and not ignored Recruit-Entry",
            "asst::DepotRecognitionTask::analyze_basic_items failed to match DepotAllTab",
        ]
        asst = "".join(f"[2026-11-23 20:10:0{i}.000][ERR][Px1][Tx1] {msg}\n" for i, msg in enumerate(real))
        # 夹一条已知噪音：只滤噪音，真实故障一条不少
        asst += "[2026-11-23 20:10:09.000][ERR][Px1][Tx1] Task FightSeries-OldMethodFlag not found\n"
        self.assertEqual(len(self._maa_err_keys(asst)), len(real))

    def test_disconnect_errors_right_before_normal_exit_are_ignored(self):
        # PX-2396：先关模拟器、10 秒后正常关掉 MAA，退出前的断连 [ERR] 不再建票
        asst = ("[2026-11-23 20:10:24.100][ERR][Px1][Tx1] Failed to write to IOHandlerWin32, err 232\n"
                "[2026-11-23 20:10:31.000][ERR][Px1][Tx1] minitoucher is not initialized\n"
                "[2026-11-23 20:10:35.000][ERR][Px1][Tx1] read timeout\n")
        exited = ("[2026-11-23 20:10:35.792][INF][Bootstrapper]           <2> Shutdown called by `OnClose`\n"
                  "[2026-11-23 20:10:36.423][INF][Bootstrapper]           <2> MaaAssistantArknights GUI exited\n")
        self.assertEqual(self._maa_err_keys(asst, exited, running=False), [])
        # 退出前很久的报错仍要告警
        early = "[2026-11-23 20:05:00.000][ERR][Px1][Tx1] connect failed\n"
        self.assertEqual(len(self._maa_err_keys(early + asst, exited, running=False)), 1)
        # 进程还在跑：照常告警
        self.assertEqual(len(self._maa_err_keys(asst, exited, running=True)), 3)
        restarted = exited + ("[2026-11-23 20:12:00.000][INF][Bootstrapper]           <2> "
                              "MaaAssistantArknights GUI started\n")
        self.assertEqual(len(self._maa_err_keys(asst, restarted, running=False)), 3, "之后重开又崩溃")
        # 没有正常退出记录（崩溃）或 gui.log 缺失：照常告警
        crashed = "[2026-11-23 20:10:20.000][INF][RunningState]           <2> Idle: true to false\n"
        self.assertEqual(len(self._maa_err_keys(asst, crashed, running=False)), 3)
        self.assertEqual(len(self._maa_err_keys(asst, None, running=False)), 3)

    def test_maa_err_cooldown_survives_clean_rounds(self):
        # PX-2492 / PX-2499：同一指纹 6 小时后又建票，因为两轮干净巡检就清了记录、丢了 24 小时冷却
        f = patrol.finding("maa:err:c8ce5f1d2ad53773", "WARNING", "t", "d", ["a"])
        state = {"open": {}}
        self.assertEqual(len(patrol.decide([f], state, NOW)), 1)
        for hour in (21, 22, 23):
            patrol.decide([], state, datetime(2026, 11, 23, hour, 15))
        self.assertIn(f["fingerprint"], state["open"])
        self.assertEqual(patrol.decide([f], state, datetime(2026, 11, 24, 2, 15)), [])
        patrol.decide([], state, datetime(2026, 11, 24, 21, 0))
        patrol.decide([], state, datetime(2026, 11, 24, 21, 30))
        self.assertEqual(state["open"], {}, "冷却过后照常恢复")
        self.assertEqual(len(patrol.decide([f], state, datetime(2026, 11, 24, 22, 0))), 1)

    def test_post_failure_keeps_sanitized_stderr_summary(self):
        stderr = ("Error: server returned 503 for PX-2493 [AzurPilot] MAA 日志报错\n"
                  "token=test-only-secret " + "x" * 600)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            result = patrol.subprocess.CompletedProcess([], 1, stdout=None, stderr=stderr)
            with patch.object(patrol.subprocess, "run", return_value=result) as run, \
                 patch.object(patrol, "LOG_PATH", root / "patrol.log"):
                f = patrol.finding("maa:err:x", "WARNING", "t", "d", ["a"])
                with self.assertRaises(patrol.PatrolCommandError) as ctx:
                    patrol.post(f, False, root)
                self.assertEqual(run.call_args.kwargs["stderr"], patrol.subprocess.PIPE)
                self.assertEqual(run.call_args.kwargs["timeout"], 60)
                message = str(ctx.exception)
                self.assertIn("exit 1: Error: server returned 503 for PX-2493", message)
                self.assertNotIn("test-only-secret", message)
                self.assertNotIn("\n", message)
                self.assertLessEqual(len(message), len("multica issue create exit 1: ") + 300)
                fixture = root / "fixture.json"
                fixture.write_text(json.dumps({"alas_summary": {"stalled_reasons": ["ssh_unreachable"]}}),
                                   encoding="utf-8")
                args = ["--fixture", str(fixture), "--state", str(root / "state.json"), "--alas-log",
                        str(root / "alas.txt"), "--maa-log", str(root / "asst.log"), "--now", str(NOW)]
                self.assertEqual(patrol.main(args), 1)
                logged = (root / "patrol.log").read_text(encoding="utf-8")
                self.assertIn("ERROR multica issue create exit 1: Error: server returned 503", logged)
                self.assertNotIn("test-only-secret", logged)

    # ---------------------------------------------------------------- PX-2547：服务端同标题去重
    class FakeServer:
        """模拟 multica 服务端：活跃票同标题就拒绝（exit 1 + duplicate 原文），可选注入其它失败。"""

        def __init__(self, fail_with=None):
            self.active = {}
            self.calls = []
            self.unsubscribed = []
            self.fail_with = fail_with

        def run(self, cmd, **kwargs):
            if cmd[1:4] == ["issue", "subscriber", "remove"]:
                self.unsubscribed.append(cmd[4:])
                return patrol.subprocess.CompletedProcess(cmd, 0)
            title = cmd[cmd.index("--title") + 1]
            self.calls.append(title)
            if self.fail_with:
                return patrol.subprocess.CompletedProcess(cmd, 1, stdout=None, stderr=self.fail_with)
            if title in self.active:
                return patrol.subprocess.CompletedProcess(cmd, 1, stdout=None, stderr=(
                    f"Error: Active duplicate issue exists: {self.active[title]} {title} (status: todo). "
                    "Set allow_duplicate=true or use --allow-duplicate to create another.\n"))
            self.active[title] = f"PX-{9000 + len(self.active)}"
            return patrol.subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"id": f"id-{self.active[title]}"}), stderr="")

    def _maa_round(self, root, server, errors, now):
        stamp = (now - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M")
        (root / "asst.log").write_text("".join(
            f"[{stamp}:0{i}.000][ERR][Px1][Tx1] {msg}\n" for i, msg in enumerate(errors)), encoding="utf-8")
        fixture = root / "fixture.json"
        fixture.write_text(json.dumps({"alas_summary": {}}), encoding="utf-8")
        args = ["--fixture", str(fixture), "--state", str(root / "state.json"), "--alas-log",
                str(root / "alas.txt"), "--maa-log", str(root / "asst.log"),
                "--now", now.strftime("%Y-%m-%d %H:%M:%S")]
        with patch.object(patrol, "maa_process_running", return_value=True), \
             patch.object(patrol, "maa_stale_finding", return_value=None), \
             patch.object(patrol.subprocess, "run", side_effect=server.run):
            return patrol.main(args)

    def test_multiple_new_maa_err_groups_in_one_round_all_post(self):
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"):
            root, server = Path(directory), self.FakeServer()
            errors = ["read timeout", "connect failed", "Sub error and not ignored Recruit-Entry"]
            self.assertEqual(self._maa_round(root, server, errors, NOW), 0)
            self.assertEqual(len(server.calls), 3)
            self.assertEqual(len(set(server.calls)), 3, "每个分组标题互不相同")
            self.assertEqual(len(server.active), 3, "三张票都建出来")
            self.assertTrue(all(t.startswith("[AzurPilot] MAA 日志报错（分组 ") for t in server.calls))
            # 下一轮同样的报错：冷却期内一次建票都不发
            later = datetime(2026, 11, 23, 20, 45, 0)
            self.assertEqual(self._maa_round(root, server, errors, later), 0)
            self.assertEqual(len(server.calls), 3)
            self.assertNotIn("ERROR", (root / "patrol.log").read_text(encoding="utf-8"))

    def test_new_ticket_unsubscribes_its_creator(self):
        # PX-827：巡检票不该因为借用 Andrew 的登录就把后续进展推进他收件箱
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"):
            root, server = Path(directory), self.FakeServer()
            self.assertEqual(self._maa_round(root, server, ["read timeout"], NOW), 0)
            self.assertEqual(server.unsubscribed, [["id-PX-9000"]])

    def test_new_maa_err_group_posts_while_older_group_ticket_open(self):
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"):
            root, server = Path(directory), self.FakeServer()
            self.assertEqual(self._maa_round(root, server, ["read timeout"], NOW), 0)
            later = datetime(2026, 11, 23, 20, 45, 0)
            self.assertEqual(self._maa_round(root, server, ["read timeout", "connect failed"], later), 0)
            self.assertEqual(len(server.active), 2, "旧分组的票还开着，新分组照样建出")

    def test_maa_err_open_ticket_after_cooldown_is_tracked_not_retried(self):
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"):
            root, server = Path(directory), self.FakeServer()
            self.assertEqual(self._maa_round(root, server, ["read timeout"], NOW), 0)
            # 25 小时后同组复发，旧票还没关：服务端拒绝，视为已跟踪、退出码 0
            day_after = datetime(2026, 11, 24, 21, 15, 0)
            self.assertEqual(self._maa_round(root, server, ["read timeout"], day_after), 0)
            self.assertEqual(len(server.calls), 2)
            logged = (root / "patrol.log").read_text(encoding="utf-8")
            self.assertIn("已有活跃同标题票 PX-9000", logged)
            self.assertNotIn("ERROR", logged)
            # 再下一轮：重新进入冷却，不再发起建票
            self.assertEqual(self._maa_round(root, server, ["read timeout"], datetime(2026, 11, 24, 21, 45)), 0)
            self.assertEqual(len(server.calls), 2)

    def test_non_duplicate_create_failure_still_fails_and_retries(self):
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"):
            root = Path(directory)
            broken = self.FakeServer(fail_with="Error: server returned 503\n")
            self.assertEqual(self._maa_round(root, broken, ["read timeout"], NOW), 1)
            healthy = self.FakeServer()
            self.assertEqual(self._maa_round(root, healthy, ["read timeout"], datetime(2026, 11, 23, 20, 45)), 0)
            self.assertEqual(len(healthy.active), 1, "上一轮失败没记进冷却，下一轮重试建出")

    def test_webui_down_with_open_ticket_is_tracked_not_retried(self):
        # PX-3083：旧票还开着时，webui_down 不能每轮 exit 1 重试刷屏。
        server = self.FakeServer()
        alert = patrol.finding("alas:webui_down", "ERROR", "[AzurPilot] ALAS WebUI 健康探针失败", "d", ["a"])
        server.active[alert["title"]] = "PX-3083"
        state = {"open": {}}
        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"), \
                patch.object(patrol.subprocess, "run", side_effect=server.run):
            def deliver(f):
                patrol.post(f, False, Path(directory))

            patrol.decide([alert], state, NOW, deliver)
            patrol.decide([alert], state, NOW + timedelta(minutes=30), deliver)
        self.assertEqual(len(server.calls), 1)
        self.assertIn(alert["fingerprint"], state["open"])

    def test_duplicate_on_instance_alert_still_fails(self):
        # 实例级标题不含实例名，duplicate 不能当已跟踪吞掉
        result = patrol.subprocess.CompletedProcess(
            [], 1, stdout=None, stderr="Error: Active duplicate issue exists: PX-1 [AzurPilot] ALAS SSH 端口无法连接")
        with TemporaryDirectory() as directory, \
             patch.object(patrol.subprocess, "run", return_value=result), \
             patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"):
            f = patrol.finding("alas:ssh_unreachable", "WARNING", "t", "d", ["a"])
            with self.assertRaises(patrol.PatrolCommandError):
                patrol.post(f, False, Path(directory))

    def test_maa_err_groups_sharing_hash_prefix_still_post_separately(self):
        # PX-2547 F1：两组完整哈希不同但前 8 位相同，也要各建一张票，不能被 duplicate 吞掉
        groups = {"read timeout": "99555abac19be293", "connect failed": "99555aba0e723850"}

        def fake_group(message):
            return next(g for text, g in groups.items() if text in message)

        with TemporaryDirectory() as directory, patch.object(patrol, "LOG_PATH", Path(directory) / "patrol.log"), \
             patch.object(patrol, "log_group", side_effect=fake_group):
            root, server = Path(directory), self.FakeServer()
            self.assertEqual(self._maa_round(root, server, list(groups), NOW), 0)
            self.assertEqual(len(server.active), 2)
            for group in groups.values():
                self.assertTrue(any(group in title for title in server.active), group)
            self.assertNotIn("已有活跃同标题票", (root / "patrol.log").read_text(encoding="utf-8"))

    def test_maa_err_title_stable_per_group_and_unique_across_groups(self):
        def titles(asst):
            with TemporaryDirectory() as directory:
                maa_log = Path(directory) / "asst.log"
                maa_log.write_text(asst, encoding="utf-8")
                with patch.object(patrol, "maa_process_running", return_value=True), \
                     patch.object(patrol, "maa_stale_finding", return_value=None):
                    return sorted(f["title"] for f in patrol.maa_findings(maa_log, NOW))
        # 只差数字：同一分组、同一标题
        same = titles("[2026-11-23 20:10:01.000][ERR][Px1][Tx1] Failed to write to IOHandlerWin32, err 232\n"
                      "[2026-11-23 20:10:02.000][ERR][Px1][Tx1] Failed to write to IOHandlerWin32, err 10054\n")
        self.assertEqual(len(same), 1)
        # 前缀相同的长报错：分组不同、标题不同
        prefix = "asst::DepotRecognitionTask::analyze_basic_items failed to match "
        diff = titles(f"[2026-11-23 20:10:01.000][ERR][Px1][Tx1] {prefix}DepotAllTab\n"
                      f"[2026-11-23 20:10:02.000][ERR][Px1][Tx1] {prefix}DepotMaterialTab\n")
        self.assertEqual(len(diff), 2)
        self.assertNotEqual(diff[0], diff[1])
        # 标题不带报错原文
        self.assertTrue(all("Depot" not in t for t in diff))

    def test_maa_process_running_reads_gbk_tasklist_bytes(self):
        not_running = "信息: 没有运行的任务匹配指定标准。\r\n".encode("gbk")
        running = "\r\nMAA.exe                      22880 Console                    1    312,456 K\r\n".encode("gbk")
        for stdout, expected in ((not_running, False), (running, True)):
            result = patrol.subprocess.CompletedProcess([], 0, stdout=stdout, stderr=b"")
            with self.subTest(expected=expected), \
                 patch.object(patrol.subprocess, "run", return_value=result) as run:
                self.assertIs(patrol.maa_process_running(), expected)
                self.assertNotIn("text", run.call_args.kwargs)
                self.assertNotIn("encoding", run.call_args.kwargs)

    # ------------------------------------------------------------ PX-2945 服务器维护等待
    PX2944_MAINTENANCE = [
        "2026-12-09 21:00:10.801 | WARNING | [处理器-热更新] 账号已登出，可能是因为服务器维护或另一个登录将账号踢下线",
        "2026-12-09 21:00:38.819 | WARNING | [AzurPilot] GameStuckError: 1/10",
        "2026-12-09 21:00:48.900 | INFO | [AzurPilot] 调度器: 开始任务 `Restart`",
        "2026-12-09 21:01:55.198 | INFO | [登录] 登录成功",
        "2026-12-09 21:06:09.251 | ERROR | [错误] 游戏状态无法推进",
        "异常：GameTooManyClickError: [设备-点击] 按钮点击次数过多: LOGIN_CHECK",
        "2026-12-09 21:06:18.022 | WARNING | [AzurPilot] GameStuckError: 2/10",
        "2026-12-09 21:06:28.160 | INFO | [AzurPilot] 调度器: 结束任务 `Restart`",
        "2026-12-09 21:06:28.163 | INFO | [AzurPilot] 任务 `Restart` 遇到可恢复错误，不计入失败限制",
        '2026-12-09 21:06:29.203 | INFO | [服务器检查] 服务器 "皇家巡游" 暂不可用（maintenance）。',
        "2026-12-09 21:06:29.206 | INFO | 服务器检查器将在 120s 后重试。",
        '2026-12-09 21:08:30.203 | INFO | [服务器检查] 服务器 "皇家巡游" 暂不可用（maintenance）。',
        "2026-12-09 21:08:30.206 | INFO | 服务器检查器将在 240s 后重试。",
        '2026-12-09 21:12:31.374 | INFO | [服务器检查] 服务器 "皇家巡游" 暂不可用（maintenance）。',
        "2026-12-09 21:12:31.376 | INFO | 服务器检查器将在 360s 后重试。",
        "2026-12-09 21:13:27.472 | INFO | 网络时间已校准: ntp.aliyun.com, offset=0.041s",
        '2026-12-09 21:18:32.387 | INFO | [服务器检查] 服务器 "皇家巡游" 暂不可用（maintenance）。',
        "2026-12-09 21:18:32.390 | INFO | 服务器检查器将在 480s 后重试。",
    ]

    def test_px2944_server_maintenance_wait_suppresses_task_error_and_heartbeat(self):
        # 274s 后（仅 task_error）与 417s 后（task_error + heartbeat_expired）均不告警
        t_274s = datetime(2026, 12, 9, 21, 23, 6)
        t_417s = datetime(2026, 12, 9, 21, 25, 29)
        only_error = {"state": "stalled", "stalled_reasons": ["task_error"],
                      "webui": {"available": True}, "emulator": {"online": True}}
        both = {**only_error, "stalled_reasons": ["task_error", "heartbeat_expired"]}

        self.assertEqual(patrol.server_maintenance_wait(self.PX2944_MAINTENANCE, t_274s),
                         (datetime(2026, 12, 9, 21, 18, 32), 480, "maintenance"))
        for now, summary, expected_reason in (
            (t_274s, only_error, "task_error"),
            (t_417s, both, "heartbeat_expired,task_error"),
        ):
            with self.subTest(now=now), patch.object(patrol, "log") as mock_log:
                self.assertEqual(patrol.alas_findings(summary, self.PX2944_MAINTENANCE, now), [])
                self.assertTrue(
                    any("ALAS 正在等待服务器维护结束" in call.args[0] and expected_reason in call.args[0]
                        for call in mock_log.call_args_list)
                )

        # 穿插在维护行之间或之后的 NTP 校时辅助行（含折行续行）不影响识别
        with_aux_after = self.PX2944_MAINTENANCE + [
            "2026-12-09 21:20:00.100 | INFO | 网络时间已校准: ntp.aliyun.com, offset=0.032s",
            "2026-12-09 21:21:00.100 | WARNING | NTP 校时失败，继续使用上次校准结果（未阻塞调度）: ntp.aliyun.com:",
            "         timed out",
            "",
        ]
        with_aux_between = self.PX2944_MAINTENANCE[:-1] + [
            "2026-12-09 21:18:32.388 | INFO | 网络时间已校准: ntp.aliyun.com, offset=0.030s",
            self.PX2944_MAINTENANCE[-1],
        ]
        for variant in (with_aux_after, with_aux_between):
            with patch.object(patrol, "log"):
                self.assertEqual(patrol.alas_findings(both, variant, t_417s), [])

        # 端到端 main 回放：两轮均不建票且不写脏告警记录
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "log").mkdir()
            (root / "log" / "2026-12-09_alas.txt").write_text(
                "\n".join(self.PX2944_MAINTENANCE) + "\n", encoding="utf-8"
            )
            posted, data = self._run_main(
                root, [only_error, both], ["2026-12-09 21:23:06", "2026-12-09 21:25:29"]
            )
            self.assertEqual(posted, [])
            self.assertEqual(data["instances"]["alas"]["open"], {})

    def test_server_maintenance_gateway_fallback_and_non_maintenance_network_error(self):
        for status in ("maintenance", "unopened", "unknown"):
            with self.subTest(status=status):
                lines = [
                    "2026-12-09 21:26:30.000 | WARNING | Get status_code 521. Response is ...",
                    f'2026-12-09 21:26:33.487 | INFO | [服务器检查] 服务器 "皇家巡游" 暂不可用（游戏网关 {status}）。',
                    "2026-12-09 21:26:33.489 | INFO | 服务器检查器将在 600s 后重试。",
                ]
                summary = {"state": "stalled", "stalled_reasons": ["task_error", "heartbeat_expired"],
                           "webui": {"available": True}, "emulator": {"online": True}}
                now = datetime(2026, 12, 9, 21, 35, 0)
                self.assertEqual(patrol.server_maintenance_wait(lines, now),
                                 (datetime(2026, 12, 9, 21, 26, 33), 600, status))
                with patch.object(patrol, "log"):
                    self.assertEqual(patrol.alas_findings(summary, lines, now), [])

        # API 和游戏网关都失败导致的网络故障重试，不能误判成维护等待
        net_fail = self.PX2944_MAINTENANCE + [
            "2026-12-09 21:26:33.100 | ERROR | 服务器检查 API 和游戏网关均暂时不可用。",
            "2026-12-09 21:26:33.200 | ERROR | 网络不可用，请检查网络状态。",
            "2026-12-09 21:26:33.300 | INFO | 服务器检查器将在 600s 后重试。",
        ]
        now = datetime(2026, 12, 9, 21, 32, 0)
        self.assertIsNone(patrol.server_maintenance_wait(net_fail, now))
        summary = {"state": "stalled", "stalled_reasons": ["heartbeat_expired"],
                   "webui": {"available": True}, "emulator": {"online": True}}
        self.assertEqual([f["key"] for f in patrol.alas_findings(summary, net_fail, now)],
                         ["alas:stalled:heartbeat_expired"])

    def test_server_maintenance_wait_expires_when_checker_stalls(self):
        lines = self.PX2944_MAINTENANCE + [
            '2026-12-09 21:26:33.487 | INFO | [服务器检查] 服务器 "皇家巡游" 暂不可用（maintenance）。',
            "2026-12-09 21:26:33.489 | INFO | 服务器检查器将在 600s 后重试。",
        ]
        summary = {"state": "stalled", "stalled_reasons": ["heartbeat_expired"],
                   "webui": {"available": True}, "emulator": {"online": True}}
        # 恰好 600s + 300s（900s）仍在宽限边界内；超过 1s（901s）即失活并告警
        at_limit = datetime(2026, 12, 9, 21, 41, 33)
        past_limit = datetime(2026, 12, 9, 21, 41, 34)
        with patch.object(patrol, "log"):
            self.assertEqual(patrol.alas_findings(summary, lines, at_limit), [])
        self.assertIsNone(patrol.server_maintenance_wait(lines, past_limit))
        self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines, past_limit)],
                         ["alas:stalled:heartbeat_expired"])
        # 超过宽限且同时带 task_error 时，两种原因都恢复告警
        both = {**summary, "stalled_reasons": ["heartbeat_expired", "task_error"]}
        self.assertEqual([f["key"] for f in patrol.alas_findings(both, lines, past_limit)],
                         ["alas:stalled:heartbeat_expired,task_error"])

    def test_server_maintenance_suppression_clears_on_recovery_or_new_activity(self):
        now = datetime(2026, 12, 9, 21, 25, 0)
        summary = {"state": "stalled", "stalled_reasons": ["task_error", "heartbeat_expired"],
                   "webui": {"available": True}, "emulator": {"online": True}}
        breakers = [
            '2026-12-09 21:20:00.000 | INFO | [服务器检查] 服务器 "皇家巡游" 可用（normal）。',
            '2026-12-09 21:20:00.000 | INFO | [服务器检查] 服务器 "皇家巡游" 可用（游戏网关 normal）。',
            "2026-12-09 21:20:01.000 | INFO | [AzurPilot] 服务器或网络已恢复。重启游戏客户端",
            "2026-12-09 21:20:02.000 | INFO | [AzurPilot] 调度器: 开始任务 `Restart`",
            "2026-12-09 21:19:00.000 | INFO | [AzurPilot] 等待直到 2026-12-09 21:19:30 执行任务 `Commission`",
            "START",
            "2026-12-09 21:20:05.000 | ERROR | [错误] 游戏状态无法推进",
        ]
        for extra in breakers:
            with self.subTest(extra=extra), patch.object(patrol, "log"):
                lines = self.PX2944_MAINTENANCE + [extra]
                self.assertIsNone(patrol.server_maintenance_wait(lines, now))
                self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines, now)],
                                 ["alas:stalled:heartbeat_expired,task_error"])

        # 维护后转入未到期的调度器合法等待：维护抑制失效（不再抑制 task_error），但合法休眠仍抑制 heartbeat_expired
        sleeping = self.PX2944_MAINTENANCE + [
            "2026-12-09 21:20:02.000 | INFO | [AzurPilot] 等待直到 2026-12-09 21:22:00 执行任务 `Commission`"
        ]
        self.assertIsNone(patrol.server_maintenance_wait(sleeping, now))
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(summary, sleeping, now)],
                             ["alas:stalled:task_error"])

        # 维护期间手动停止：转由 manual_stop 抑制心跳，但不再抑制 task_error
        stopped = self.PX2944_MAINTENANCE + self.PX2451_STOP[2:]
        self.assertIsNone(patrol.server_maintenance_wait(stopped, now))
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(summary, stopped, now)],
                             ["alas:stalled:task_error"])

    def test_server_maintenance_wait_keeps_host_and_emulator_alerts(self):
        now = datetime(2026, 12, 9, 21, 25, 0)
        webui_down = {"state": "stalled", "webui": {"available": False}, "emulator": {"online": False},
                      "stalled_reasons": ["webui_unavailable", "emulator_offline", "task_error", "heartbeat_expired"]}
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(webui_down, self.PX2944_MAINTENANCE, now)],
                             ["alas:webui_down"])
        emu_and_ssh = {"state": "stalled", "webui": {"available": True}, "emulator": {"online": False},
                       "stalled_reasons": ["emulator_offline", "ssh_unreachable", "task_error", "heartbeat_expired"]}
        with patch.object(patrol, "log"):
            self.assertEqual([f["key"] for f in patrol.alas_findings(emu_and_ssh, self.PX2944_MAINTENANCE, now)],
                             ["alas:emulator_offline", "alas:ssh_unreachable"])

    def test_server_maintenance_wait_freezes_existing_stall_cooldown_without_breaking_webui_freeze(self):
        # 维护前已有真实 task_error 在冷却中：维护等待 2 轮不误清冷却记录，开服后若故障仍在仍受冷却保护、健康 2 轮后照常清除
        task_err = {"state": "stalled", "webui": {"available": True}, "emulator": {"online": True},
                    "stalled_reasons": ["task_error"]}
        both = {**task_err, "stalled_reasons": ["task_error", "heartbeat_expired"]}
        healthy = {"state": "healthy", "webui": {"available": True}, "emulator": {"online": True},
                   "stalled_reasons": []}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            log_path = root / "log" / "2026-12-09_alas.txt"
            log_path.parent.mkdir()
            log_path.write_text("2026-12-09 20:30:00.000 | ERROR | [错误] 游戏状态无法推进\n", encoding="utf-8")
            posted, _ = self._run_main(root, [task_err], ["2026-12-09 20:35:00"])
            self.assertEqual(posted, ["alas:stalled:task_error"])

            # 进入维护等待跑 2 轮：冷却记录被冻结，不计 clean_runs，不重发告警
            log_path.write_text("\n".join(self.PX2944_MAINTENANCE) + "\n", encoding="utf-8")
            posted, data = self._run_main(root, [task_err, both], ["2026-12-09 21:23:06", "2026-12-09 21:25:29"])
            self.assertEqual(posted, [])
            records = data["instances"]["alas"]["open"]
            self.assertEqual([r["key"] for r in records.values()], ["alas:stalled:task_error"])
            self.assertEqual(next(iter(records.values()))["clean_runs"], 0)

            # 开服恢复后同一故障仍在：24h 冷却期内不重复建票；恢复健康 2 轮后正常清除
            with log_path.open("a", encoding="utf-8") as f:
                f.write("2026-12-09 21:30:00.000 | INFO | [AzurPilot] 服务器或网络已恢复。重启游戏客户端\n")
            posted, data = self._run_main(
                root, [task_err, healthy, healthy],
                ["2026-12-09 21:35:00", "2026-12-09 21:45:00", "2026-12-09 21:55:00"],
            )
            self.assertEqual(posted, [])
            self.assertEqual(data["instances"]["alas"]["open"], {})

    def test_px2945_qa001_daily_summary_logs_do_not_break_or_extend_maintenance_wait(self):
        """QA-001：维护等待期间独立 [日报] 线程写日志（含折行与推送成功）不打断抑制，也不延长重试截止时间。"""
        base = self.PX2944_MAINTENANCE + [
            '2026-12-10 00:26:53.487 | INFO | [服务器检查] 服务器 "皇家巡游" 暂不可用（maintenance）。',
            "2026-12-10 00:26:53.489 | INFO | 服务器检查器将在 600s 后重试。",
        ]
        # 实机格式 3 行日报日志（含折行续行）
        daily_unconfigured = base + [
            "2026-12-10 00:30:00.195 | INFO | [日报] 已到达 cn:2026-12-10:2000 触发时间，开始生成每日总结",
            "         （独立后台线程执行）",
            "2026-12-10 00:30:00.335 | INFO | [日报] 开始处理 cn:2026-12-10:2000",
            "2026-12-10 00:30:00.361 | WARNING | [日报] OnePush 配置不可用，本期日报未发送",
        ]
        # 开启 OnePush 推送成功的日报日志序列
        daily_sent = base + [
            "2026-12-10 00:30:00.195 | INFO | [日报] 已到达 cn:2026-12-10:2000 触发时间，开始生成每日总结",
            "2026-12-10 00:30:08.505 | INFO | [日报] 发送 OnePush（第 1 次）",
            "2026-12-10 00:30:09.100 | INFO | 推送通知成功",
            "2026-12-10 00:30:09.102 | INFO | [日报] 每日总结推送成功",
        ]
        now_in_window = datetime(2026, 12, 10, 0, 32, 0)
        for lines in (daily_unconfigured, daily_sent):
            self.assertEqual(patrol.server_maintenance_wait(lines, now_in_window),
                             (datetime(2026, 12, 10, 0, 26, 53), 600, "maintenance"))
            for state in ("stalled", "degraded"):
                for reasons in (["task_error"], ["task_error", "heartbeat_expired"]):
                    with self.subTest(state=state, reasons=reasons, n=len(lines)), patch.object(patrol, "log"):
                        summary = {"state": state, "stalled_reasons": reasons,
                                   "webui": {"available": True}, "emulator": {"online": True}}
                        self.assertEqual(patrol.alas_findings(summary, lines, now_in_window), [])

        # 即使最近一条 [日报] 日志距 now 不足 300s，只要距离重试行超过 600s + 300s（900s），抑制必须失活
        late_daily = base + [
            "2026-12-10 00:40:00.195 | INFO | [日报] 已到达 cn:2026-12-10:2000 触发时间，开始生成每日总结",
            "2026-12-10 00:40:00.361 | WARNING | [日报] OnePush 配置不可用，本期日报未发送",
        ]
        at_limit = datetime(2026, 12, 10, 0, 41, 53)
        past_limit = datetime(2026, 12, 10, 0, 41, 54)
        self.assertIsNotNone(patrol.server_maintenance_wait(late_daily, at_limit))
        self.assertIsNone(patrol.server_maintenance_wait(late_daily, past_limit))
        summary = {"state": "stalled", "stalled_reasons": ["task_error", "heartbeat_expired"],
                   "webui": {"available": True}, "emulator": {"online": True}}
        self.assertEqual([f["key"] for f in patrol.alas_findings(summary, late_daily, past_limit)],
                         ["alas:stalled:heartbeat_expired,task_error"])

    def test_px3624_room_not_downloaded_is_not_task_error(self):
        # 真机日志：Aegir 房间资源没下载，宿舍计划跳过互动后正常结束，调度器继续等待下一个任务
        start = "2026-12-26 14:00:05.679 | INFO | [AzurPilot] 调度器: 开始任务 `PrivateQuarters`"
        benign = "2026-12-26 14:00:12.236 | ERROR | [宿舍计划-互动] 无法进入 Aegir 的房间，请先下载所需资源"
        end = "2026-12-26 14:00:12.276 | INFO | [AzurPilot] 调度器: 结束任务 `PrivateQuarters`"
        wait = "2026-12-26 14:00:12.311 | INFO | [AzurPilot] 等待直到 2026-12-26 14:48:37 执行任务 `Commission`"
        stuck = "2026-12-26 14:00:11.000 | ERROR | [错误] 游戏状态无法推进"
        now = datetime(2026, 12, 26, 14, 23, 2)
        summary = {"state": "stalled", "stalled_reasons": ["heartbeat_expired", "task_error"],
                   "webui": {"available": True}, "emulator": {"online": True}}
        for lines, expected in (
            ([start, benign, end, wait], []),
            ([start, stuck, benign, end, wait], ["alas:stalled:task_error"]),
            ([start, benign, end, stuck, wait], ["alas:stalled:task_error"]),
            ([start, benign], ["alas:stalled:heartbeat_expired,task_error"]),
        ):
            with self.subTest(lines=lines), patch.object(patrol, "log"):
                self.assertEqual([f["key"] for f in patrol.alas_findings(summary, lines, now)], expected)


if __name__ == "__main__":
    unittest.main()
