"""离线验证客户端强更跳转外部浏览器/商店/安装器时的检测与调度器安全停机（PX-2973）。"""

import collections
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import numpy as np

import module.config.server as server

# 游戏资源须在导入前选定服务器。
server.server = 'cn'

from alas import AzurLaneAutoScript
from module.base.timer import Timer
from module.base.utils import load_image
from module.config.config import TaskEnd
from module.device.device import Device
from module.device.method.adb import Adb
from module.exception import (
    ChannelAccountLoginRequiredError,
    GameClientUpdateRequiredError,
    GameNotRunningError,
    GameStuckError,
    RequestHumanTakeover,
)
from module.handler.assets import LOGIN_CHECK, LOGIN_GAME_UPDATE
from module.handler.login import LoginHandler, is_external_update_package
from module.ui.page import page_main

GAME_PACKAGE = 'com.tencent.tmgp.bilibili.blhx'


def build_login_update_image():
    """基于 LOGIN_GAME_UPDATE 资产区域构造可稳定命中的 1280x720 更新弹窗画面。"""
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    source = load_image(LOGIN_GAME_UPDATE.file)
    x1, y1, x2, y2 = LOGIN_GAME_UPDATE.area
    image[y1:y2, x1:x2] = source[y1:y2, x1:x2]
    return image


def make_login_handler(package=GAME_PACKAGE, server_name='cn', login_wait_timeout=30):
    login = object.__new__(LoginHandler)
    login.config = SimpleNamespace(
        SERVER=server_name,
        BUTTON_OFFSET=(30, 30),
        data={
            'Alas': {'Emulator': {'PackageName': package}},
            'Restart': {'Restart': {'LoginWaitTimeout': login_wait_timeout}},
        },
    )
    login.device = Mock(
        image=np.zeros((720, 1280, 3), dtype=np.uint8),
        package=package,
    )
    login.device.app_current.return_value = package
    login.interval_timer = {}
    login.handle_bilibili_login_record = Mock(return_value=False)
    login.is_tencent_channel_login_required = Mock(return_value=False)
    login.handle_emulator_ad = Mock(return_value=False)
    login.handle_cn_user_agreement = Mock(return_value=False)
    login.handle_popup_confirm = Mock(return_value=False)
    login.handle_urgent_commission = Mock(return_value=False)
    login.ui_page_main_popups = Mock(return_value=False)
    return login


def make_device_with_stuck_checks(package=GAME_PACKAGE, current_package_fn=None):
    device = Device.__new__(Device)
    device.package = package
    device.image = np.zeros((720, 1280, 3), dtype=np.uint8)
    device.detect_record = set()
    device.click_record = collections.deque(maxlen=50)
    device._prev_fingerprint = None
    device.screenshot_interval_set = Mock()
    device.get_orientation = Mock()
    device.click = Mock(side_effect=lambda *args, **kwargs: device.stuck_record_clear())
    if current_package_fn is None:
        device.app_current = Mock(return_value=package)
    else:
        device.app_current = Mock(side_effect=current_package_fn)
    device.app_is_running = Mock(side_effect=lambda: device.app_current() == package)
    return device


class ClientUpdatePackageDetectionTests(unittest.TestCase):
    def test_detects_browsers_stores_and_installers(self):
        for pkg in (
            'com.android.chromium',
            'com.android.chrome',
            'com.android.browser',
            'com.tencent.android.qqdownloader',
            'com.android.vending',
            'com.android.packageinstaller',
            'com.google.android.packageinstaller',
            ' com.UCMobile ',
            'com.taptap.global',
            'com.android.chrome.beta2',
        ):
            with self.subTest(package=pkg):
                self.assertTrue(is_external_update_package(pkg, game_package=GAME_PACKAGE))

    def test_excludes_game_package_launchers_and_invalid_values(self):
        for pkg in (
            GAME_PACKAGE,
            'com.bilibili.azurlane',
            'com.android.launcher3',
            'com.mumu.launcher',
            'com.netease.mumu.launcher',
            'com.taptapfoo',
            '',
            '   ',
            None,
        ):
            with self.subTest(package=pkg):
                self.assertFalse(is_external_update_package(pkg, game_package=GAME_PACKAGE))


class ClientUpdateLoginFlowTests(unittest.TestCase):
    def test_click_login_game_update_then_redirect_to_browser_raises_client_update_error(self):
        """正例：点击 LOGIN_GAME_UPDATE 后跳转外部浏览器并停留确认窗口，抛出强更停机异常。"""
        login = make_login_handler()
        update_image = build_login_update_image()
        browser_image = np.full((720, 1280, 3), 240, dtype=np.uint8)
        clock = [100.0]

        def screenshot():
            count = login.device.screenshot.call_count
            if count > 15:
                self.fail('跳转浏览器后未在确认窗口结束时抛出 GameClientUpdateRequiredError')
            clock[0] += 1.2
            if count == 1:
                login.device.image = update_image.copy()
                login.device.app_current.return_value = GAME_PACKAGE
            else:
                login.device.image = browser_image.copy()
                login.device.app_current.return_value = 'com.android.chromium'

        login.device.screenshot.side_effect = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            with self.assertRaises(GameClientUpdateRequiredError) as ctx:
                login._handle_app_login()

        self.assertEqual(ctx.exception.package, 'com.android.chromium')
        self.assertIn('com.android.chromium', str(ctx.exception))
        self.assertEqual(login.device.click.call_args_list, [call(LOGIN_GAME_UPDATE)])
        self.assertIs(login.device._client_update_required_error, ctx.exception)
        self.assertIs(login.config._client_update_required_error, ctx.exception)

    def test_click_login_game_update_with_small_wait_timeout_detects_before_game_not_running(self):
        """小 LoginWaitTimeout 下静止浏览器画面先完成强更确认，不被误判为 GameNotRunningError。"""
        login = make_login_handler(login_wait_timeout=1)
        update_image = build_login_update_image()
        browser_image = np.full((720, 1280, 3), 240, dtype=np.uint8)
        current_pkg = [GAME_PACKAGE]
        device = make_device_with_stuck_checks(
            package=GAME_PACKAGE,
            current_package_fn=lambda: current_pkg[0],
        )
        login.device = device
        clock = [100.0]
        shots = []

        def screenshot():
            if len(shots) > 12:
                self.fail('LoginWaitTimeout=1 时未抛出 GameClientUpdateRequiredError')
            clock[0] += 1.05
            shots.append(clock[0])
            if len(shots) == 1:
                current_pkg[0] = GAME_PACKAGE
                device.image = update_image.copy()
            else:
                current_pkg[0] = 'com.android.chromium'
                device.image = browser_image.copy()
            device.stuck_record_check()
            device._check_image_stuck()
            return device.image

        device.screenshot = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            device.stuck_timer = Timer(60, count=60).start()
            device.stuck_timer_long = Timer(195, count=195).start()
            device._stuck_image_timer = Timer(30, count=0)
            with self.assertRaises(GameClientUpdateRequiredError) as ctx:
                login.handle_app_login()

        self.assertEqual(ctx.exception.package, 'com.android.chromium')
        self.assertEqual(device._stuck_image_timer.limit, 30)

    def test_click_login_game_update_staying_in_game_hot_update_succeeds(self):
        """负例：点击 LOGIN_GAME_UPDATE 后留在游戏内热更新，不误报强更并正常登录主界面。"""
        login = make_login_handler()
        update_image = build_login_update_image()
        hot_update_image = np.full((720, 1280, 3), 60, dtype=np.uint8)
        login_image = load_image(LOGIN_CHECK.file)
        main_image = load_image(page_main.check_button.file)
        clock = [100.0]

        def screenshot():
            count = login.device.screenshot.call_count
            if count > 25:
                self.fail('正常热更新流程未在主界面确认后退出')
            clock[0] += 1.0
            login.device.app_current.return_value = GAME_PACKAGE
            if count == 1:
                login.device.image = update_image.copy()
            elif count in (2, 3, 4, 5):
                login.device.image = hot_update_image.copy()
            elif count == 6:
                login.device.image = login_image.copy()
            else:
                login.device.image = main_image.copy()

        login.device.screenshot.side_effect = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            self.assertTrue(login._handle_app_login())

        self.assertEqual(
            login.device.click.call_args_list,
            [call(LOGIN_GAME_UPDATE), call(LOGIN_CHECK)],
        )

    def test_new_layout_update_prompt_is_confirmed(self):
        """2026-12-24 实机「更新提示」弹窗（PX-3497）：点中「确定」并继续登录到主界面。"""
        login = make_login_handler()
        prompt_image = load_image('./tests/fixtures/login_update_dialog/update_prompt_cn.png')
        main_image = load_image(page_main.check_button.file)
        clock = [100.0]
        clicked = []
        login.device.click.side_effect = lambda button, **kwargs: clicked.append(button.button)

        def screenshot():
            if login.device.screenshot.call_count > 15:
                self.fail('未点击更新弹窗的「确定」')
            clock[0] += 1.0
            login.device.image = (main_image if clicked else prompt_image).copy()

        login.device.screenshot.side_effect = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            self.assertTrue(login._handle_app_login())

        self.assertEqual(len(clicked), 1)
        x1, y1, x2, y2 = clicked[0]
        # 截图中「确定」按钮的实际范围
        self.assertTrue(698 <= x1 < x2 <= 876 and 447 <= y1 < y2 <= 499, clicked[0])

    def test_transient_single_external_frame_does_not_false_trigger(self):
        """负例：点击 LOGIN_GAME_UPDATE 后仅瞬时出现 1 帧外部包名，回到游戏后取消判定。"""
        login = make_login_handler()
        update_image = build_login_update_image()
        login_image = load_image(LOGIN_CHECK.file)
        main_image = load_image(page_main.check_button.file)
        clock = [100.0]

        def screenshot():
            count = login.device.screenshot.call_count
            if count > 25:
                self.fail('瞬时过渡帧误阻断了正常登录流程')
            clock[0] += 1.0
            if count == 1:
                login.device.app_current.return_value = GAME_PACKAGE
                login.device.image = update_image.copy()
            elif count == 2:
                login.device.app_current.return_value = 'com.android.chromium'
                login.device.image = np.full((720, 1280, 3), 240, dtype=np.uint8)
            elif count == 3:
                login.device.app_current.return_value = GAME_PACKAGE
                login.device.image = login_image.copy()
            else:
                login.device.app_current.return_value = GAME_PACKAGE
                login.device.image = main_image.copy()

        login.device.screenshot.side_effect = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            self.assertTrue(login._handle_app_login())

        self.assertEqual(
            login.device.click.call_args_list,
            [call(LOGIN_GAME_UPDATE), call(LOGIN_CHECK)],
        )

    def test_crash_to_launcher_after_update_click_keeps_game_not_running_recovery(self):
        """负例：点击 LOGIN_GAME_UPDATE 后游戏闪退回桌面 launcher，保持原有 GameNotRunningError。"""
        login = make_login_handler(login_wait_timeout=2)
        update_image = build_login_update_image()
        launcher_image = np.full((720, 1280, 3), 30, dtype=np.uint8)
        current_pkg = [GAME_PACKAGE]
        device = make_device_with_stuck_checks(
            package=GAME_PACKAGE,
            current_package_fn=lambda: current_pkg[0],
        )
        login.device = device
        clock = [100.0]
        shots = []

        def screenshot():
            if len(shots) > 15:
                self.fail('闪退回桌面后未按原逻辑抛出 GameNotRunningError')
            clock[0] += 1.1
            shots.append(clock[0])
            if len(shots) == 1:
                current_pkg[0] = GAME_PACKAGE
                device.image = update_image.copy()
            else:
                current_pkg[0] = 'com.mumu.launcher'
                device.image = launcher_image.copy()
            device.stuck_record_check()
            device._check_image_stuck()
            return device.image

        device.screenshot = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            device.stuck_timer = Timer(60, count=60).start()
            device.stuck_timer_long = Timer(195, count=195).start()
            device._stuck_image_timer = Timer(30, count=0)
            with self.assertRaises(GameNotRunningError):
                login.handle_app_login()

    def test_without_update_click_exit_to_launcher_or_browser_keeps_game_not_running(self):
        """负例：未点击 LOGIN_GAME_UPDATE 时退回桌面或浏览器，保持原有 GameNotRunningError。"""
        for pkg in ('com.android.launcher3', 'com.android.chromium'):
            with self.subTest(package=pkg):
                login = make_login_handler(login_wait_timeout=2)
                static_image = np.full((720, 1280, 3), 45, dtype=np.uint8)
                device = make_device_with_stuck_checks(
                    package=GAME_PACKAGE,
                    current_package_fn=lambda p=pkg: p,
                )
                login.device = device
                clock = [100.0]

                def screenshot():
                    clock[0] += 1.1
                    device.image = static_image.copy()
                    device.stuck_record_check()
                    device._check_image_stuck()
                    return device.image

                device.screenshot = screenshot
                with patch('module.base.timer.time', side_effect=lambda: clock[0]):
                    device.stuck_timer = Timer(60, count=60).start()
                    device.stuck_timer_long = Timer(195, count=195).start()
                    device._stuck_image_timer = Timer(30, count=0)
                    with self.assertRaises(GameNotRunningError):
                        login.handle_app_login()

    def test_stale_game_frame_timeout_on_browser_redirect_enters_confirmation_f1(self):
        """F1 回归：点击更新后旧游戏画面静止超时且切到 Chromium 时，转入多帧确认并抛出强更停机异常。"""
        login = make_login_handler(login_wait_timeout=1)
        update_image = build_login_update_image()
        last_game_frame = np.full((720, 1280, 3), 60, dtype=np.uint8)
        browser_image = np.full((720, 1280, 3), 240, dtype=np.uint8)
        clock = [100.0]
        frame = [0]
        device = make_device_with_stuck_checks(
            package=GAME_PACKAGE,
            current_package_fn=lambda: GAME_PACKAGE if frame[0] < 4 else 'com.android.chromium',
        )
        login.device = device

        def screenshot():
            frame[0] += 1
            clock[0] += 1.1
            if frame[0] > 15:
                self.fail('旧游戏画面静止触发外跳后未在确认窗口结束时抛出 GameClientUpdateRequiredError')
            if frame[0] == 1:
                device.image = update_image.copy()
            elif frame[0] <= 4:
                device.image = last_game_frame.copy()
            else:
                device.image = browser_image.copy()
            device.stuck_record_check()
            device._check_image_stuck()
            return device.image

        device.screenshot = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            device.stuck_timer = Timer(60, count=60).start()
            device.stuck_timer_long = Timer(195, count=195).start()
            device._stuck_image_timer = Timer(30, count=0)
            with self.assertRaises(GameClientUpdateRequiredError) as ctx:
                login.handle_app_login()

        self.assertEqual(ctx.exception.package, 'com.android.chromium')
        self.assertEqual(device.click.call_args_list, [call(LOGIN_GAME_UPDATE)])
        # 必须走过多帧确认（至少在首帧发现外跳的第 4 帧之后）才抛出
        self.assertGreater(frame[0], 4)

    def test_stale_game_frame_timeout_on_transient_browser_then_return_to_game_recovers_f1(self):
        """F1 边界：截图静止超时瞬间仅出现 1 帧浏览器，随后回到游戏继续登录不误报强更。"""
        login = make_login_handler(login_wait_timeout=1)
        update_image = build_login_update_image()
        last_game_frame = np.full((720, 1280, 3), 60, dtype=np.uint8)
        login_image = load_image(LOGIN_CHECK.file)
        main_image = load_image(page_main.check_button.file)
        clock = [100.0]
        frame = [0]
        device = make_device_with_stuck_checks(
            package=GAME_PACKAGE,
            current_package_fn=lambda: 'com.android.chromium' if frame[0] == 4 else GAME_PACKAGE,
        )
        login.device = device

        def screenshot():
            frame[0] += 1
            clock[0] += 1.1
            if frame[0] > 20:
                self.fail('瞬时浏览器过渡帧返回游戏后未正常登录至主界面')
            if frame[0] == 1:
                device.image = update_image.copy()
            elif frame[0] <= 4:
                device.image = last_game_frame.copy()
            elif frame[0] == 5:
                device.image = login_image.copy()
            else:
                # LoginWaitTimeout=1 下模拟主界面正常动画变化，避免静态夹具先触发 GameStuckError
                animated_main = main_image.copy()
                animated_main[0:64, 0:64] = (frame[0] * 37) % 255
                device.image = animated_main
            device.stuck_record_check()
            device._check_image_stuck()
            return device.image

        device.screenshot = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            device.stuck_timer = Timer(60, count=60).start()
            device.stuck_timer_long = Timer(195, count=195).start()
            device._stuck_image_timer = Timer(30, count=0)
            login.handle_app_login()

        self.assertEqual(
            device.click.call_args_list,
            [call(LOGIN_GAME_UPDATE), call(LOGIN_CHECK)],
        )

    def test_hot_update_adb_focus_null_treated_as_empty_sample_f2(self):
        """F2 回归：热更新期间 ADB 返回 mCurrentFocus=null 且重试耗尽时，视为无结果采样不中断登录。"""
        login = make_login_handler()
        update_image = build_login_update_image()
        hot_update_image = np.full((720, 1280, 3), 60, dtype=np.uint8)
        login_image = load_image(LOGIN_CHECK.file)
        main_image = load_image(page_main.check_button.file)
        clock = [100.0]
        device = login.device

        def shell(command):
            if device.screenshot.call_count == 2:
                return 'mCurrentFocus=null' if command[1] == 'window' else ''
            return f'mCurrentFocus=Window{{123abc u0 {GAME_PACKAGE}/.MainActivity}}'

        device.adb_shell = Mock(side_effect=shell)
        device.app_current = lambda: Adb.app_current_adb(device)

        def screenshot():
            count = device.screenshot.call_count
            clock[0] += 1.1
            if count > 18:
                self.fail('热更新期间单次前台查询失败后未正常完成登录')
            if count == 1:
                device.image = update_image.copy()
            elif count == 2:
                device.image = hot_update_image.copy()
            elif count == 3:
                device.image = login_image.copy()
            else:
                device.image = main_image.copy()

        device.screenshot.side_effect = screenshot
        with (
            patch('module.base.timer.time', side_effect=lambda: clock[0]),
            patch('module.device.method.retry.time.sleep'),
        ):
            self.assertTrue(login._handle_app_login())

        self.assertEqual(
            device.click.call_args_list,
            [call(LOGIN_GAME_UPDATE), call(LOGIN_CHECK)],
        )

    def test_stale_timeout_with_app_current_failure_still_raises_game_not_running_f2(self):
        """F2 边界：截图静止已触发 GameNotRunningError 且前台查询失败时，不吞掉原异常。"""
        login = make_login_handler(login_wait_timeout=1)
        update_image = build_login_update_image()
        last_game_frame = np.full((720, 1280, 3), 60, dtype=np.uint8)
        clock = [100.0]
        frame = [0]

        def current_pkg():
            if frame[0] >= 4:
                raise RequestHumanTakeover('app_current_adb() 重试失败')
            return GAME_PACKAGE

        device = make_device_with_stuck_checks(package=GAME_PACKAGE)
        device.app_current = Mock(side_effect=current_pkg)
        device.app_is_running = Mock(side_effect=lambda: frame[0] < 4)
        login.device = device

        def screenshot():
            frame[0] += 1
            clock[0] += 1.1
            device.image = update_image.copy() if frame[0] == 1 else last_game_frame.copy()
            device.stuck_record_check()
            device._check_image_stuck()
            return device.image

        device.screenshot = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            device.stuck_timer = Timer(60, count=60).start()
            device.stuck_timer_long = Timer(195, count=195).start()
            device._stuck_image_timer = Timer(30, count=0)
            with self.assertRaises(GameNotRunningError):
                login.handle_app_login()


class SchedulerClientUpdateHandlingTests(unittest.TestCase):
    def test_run_handles_client_update_required_without_restart(self):
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'alas'
        script._channel_float_done = True
        script.__dict__['config'] = Mock()
        script.config.cross_get.return_value = False
        script.config.Error_OnePushConfig = 'provider: null'
        script.save_error_log = Mock()
        script._restart_emulator_for_task = Mock()
        script._try_restart_emulator = Mock()
        script.__dict__['restart'] = Mock(
            side_effect=GameClientUpdateRequiredError(package='com.android.chromium')
        )

        with (
            patch('alas.logger.error_context') as error_context_mock,
            patch('alas.handle_notify') as handle_notify_mock,
            patch('alas.notify_webui') as notify_webui_mock,
        ):
            result = script.run('restart', skip_first_screenshot=True)

        self.assertFalse(result)
        self.assertTrue(script._client_update_required)
        script.save_error_log.assert_called_once()
        script.config.task_call.assert_not_called()
        script._restart_emulator_for_task.assert_not_called()
        script._try_restart_emulator.assert_not_called()
        error_context_mock.assert_called_once()
        self.assertIn('com.android.chromium', error_context_mock.call_args.kwargs['action'])
        self.assertIn('com.android.chromium', error_context_mock.call_args.kwargs['reason'])
        handle_notify_mock.assert_called_once()
        self.assertIn('com.android.chromium', handle_notify_mock.call_args.kwargs['content'])
        notify_webui_mock.assert_called_once()
        self.assertIn('com.android.chromium', notify_webui_mock.call_args.kwargs['content'])

    def test_loop_exits_cleanly_when_client_update_required_in_run(self):
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'alas'
        script.is_first_task = False
        script._daily_summary_enabled = False
        script.failure_record = {}
        script.task_restart_delays = {}
        script._watchdog_active = False
        script._watchdog_task_start = 0.0
        script._watchdog_task_name = ''
        script._log_source_watermark = Mock()
        script._start_watchdog = Mock()
        script._stop_daily_summary_scheduler = Mock()
        script._restart_emulator_for_task = Mock()
        script._try_restart_emulator = Mock()
        script.save_error_log = Mock()
        script.get_next_task = Mock(return_value='Restart')
        script.__dict__['device'] = Mock()
        script.__dict__['config'] = Mock(
            DailySummary_Enable=False,
            Backup_Enable=False,
            Error_HandleError=True,
            Error_TaskRestartLimit=0,
            Error_LlmAnalysis=False,
            Error_OnePushConfig='provider: null',
            EmulatorManagement_ScheduledEmulatorRestart=False,
            Scheduler_PushNotification=False,
        )
        script.__dict__['checker'] = Mock(
            is_available=Mock(return_value=True),
            is_recovered=Mock(return_value=False),
        )
        script.__dict__['restart'] = Mock(
            side_effect=GameClientUpdateRequiredError(package='com.android.chromium')
        )

        with (
            patch('module.config.utils.is_oobe_needed', return_value=False),
            patch('alas.logger.error_context'),
            patch('alas.handle_notify') as handle_notify_mock,
            patch('alas.notify_webui') as notify_webui_mock,
        ):
            result = script._loop()

        self.assertFalse(result)
        self.assertTrue(script._client_update_required)
        script.get_next_task.assert_called_once()
        script._stop_daily_summary_scheduler.assert_called_once()
        script.config.task_call.assert_not_called()
        script._restart_emulator_for_task.assert_not_called()
        script._try_restart_emulator.assert_not_called()
        handle_notify_mock.assert_called_once()
        notify_webui_mock.assert_called_once()

    def test_loop_catches_direct_client_update_required_exception(self):
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'alas'
        script.is_first_task = False
        script._daily_summary_enabled = False
        script.failure_record = {}
        script.task_restart_delays = {}
        script._watchdog_active = False
        script._watchdog_task_start = 0.0
        script._watchdog_task_name = ''
        script._log_source_watermark = Mock()
        script._start_watchdog = Mock()
        script._stop_daily_summary_scheduler = Mock()
        script._restart_emulator_for_task = Mock()
        script._try_restart_emulator = Mock()
        script.save_error_log = Mock()
        script.get_next_task = Mock(
            side_effect=GameClientUpdateRequiredError(package='com.android.vending')
        )
        script.__dict__['device'] = Mock()
        script.__dict__['config'] = Mock(
            DailySummary_Enable=False,
            Backup_Enable=False,
            Error_HandleError=True,
            Error_TaskRestartLimit=0,
            Error_LlmAnalysis=False,
            Error_OnePushConfig='provider: null',
            EmulatorManagement_ScheduledEmulatorRestart=False,
            Scheduler_PushNotification=False,
        )
        script.__dict__['checker'] = Mock(
            is_available=Mock(return_value=True),
            is_recovered=Mock(return_value=False),
        )

        with (
            patch('module.config.utils.is_oobe_needed', return_value=False),
            patch('alas.logger.error_context'),
            patch('alas.handle_notify') as handle_notify_mock,
            patch('alas.notify_webui') as notify_webui_mock,
        ):
            result = script._loop()

        self.assertFalse(result)
        self.assertTrue(script._client_update_required)
        script._stop_daily_summary_scheduler.assert_called_once()
        script.config.task_call.assert_not_called()
        script._try_restart_emulator.assert_not_called()
        handle_notify_mock.assert_called_once()
        notify_webui_mock.assert_called_once()

    def test_warmup_prestart_client_update_stops_without_scheduling_restart(self):
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'alas'
        script._account_login_required = False
        script._client_update_required = False
        script._warmup_measured_cold_seconds = None
        script._warmup_measured_game_only_seconds = None
        script.save_error_log = Mock()
        script.wait_until = Mock(return_value=True)
        script.__dict__['device'] = Mock(emulator_instance=None)
        now_time = datetime(2026, 12, 10, 4, 0, 0)
        task = SimpleNamespace(command='Commission', next_run=now_time + timedelta(hours=1))
        script.__dict__['config'] = Mock(
            Optimization_WhenTaskQueueEmpty='close_game',
            Optimization_WarmupEnable=True,
            Optimization_WarmupMinutes=15,
            Optimization_CloseEmulatorDuringLongWait=False,
            Error_OnePushConfig='provider: null',
            get_next=Mock(return_value=task),
        )
        script.__dict__['_program_runtime'] = Mock(next_task=Mock(return_value=None))

        with (
            patch('alas.current_time', return_value=now_time),
            patch('module.base.resource.release_resources'),
            patch('module.handler.login.LoginHandler.app_restart', side_effect=GameClientUpdateRequiredError(package='com.android.chromium')),
            patch('alas.logger.error_context'),
            patch('alas.handle_notify') as handle_notify_mock,
            patch('alas.notify_webui') as notify_webui_mock,
        ):
            next_task = script._get_next_task()

        self.assertIsNone(next_task)
        self.assertTrue(script._client_update_required)
        script.config.task_call.assert_not_called()
        handle_notify_mock.assert_called_once()
        notify_webui_mock.assert_called_once()

    def test_throw_site_latch_recovers_client_update_even_if_swallowed(self):
        """兜底：即使业务层吞掉或包装 GameClientUpdateRequiredError，_run() 仍强制干净停机。"""
        cases = (
            ('swallow_return', lambda exc: None),
            ('convert_to_task_end', lambda exc: (_ for _ in ()).throw(TaskEnd())),
            ('wrap_to_game_stuck', lambda exc: (_ for _ in ()).throw(GameStuckError('wrapped'))),
        )
        for case_name, handle_caught in cases:
            with self.subTest(case=case_name):
                script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
                script.config_name = 'alas'
                script._channel_float_done = True
                script._account_login_required = False
                script._client_update_required = False
                script.save_error_log = Mock()
                script._restart_emulator_for_task = Mock()
                script._try_restart_emulator = Mock()
                device = Mock(package=GAME_PACKAGE)
                config = Mock(Error_OnePushConfig='provider: null')
                config.cross_get.return_value = False
                script.__dict__['device'] = device
                script.__dict__['config'] = config

                login = object.__new__(LoginHandler)
                login.device = device
                login.config = config

                def buggy_task():
                    try:
                        login.raise_client_update_required(package='com.android.chromium')
                    except RequestHumanTakeover as exc:
                        handle_caught(exc)

                script.__dict__['commission'] = buggy_task

                with (
                    patch('alas.logger.error_context') as error_context_mock,
                    patch('alas.handle_notify') as handle_notify_mock,
                    patch('alas.notify_webui') as notify_webui_mock,
                ):
                    result = script.run('commission', skip_first_screenshot=True)

                self.assertFalse(result)
                self.assertTrue(script._client_update_required)
                script.config.task_call.assert_not_called()
                script._restart_emulator_for_task.assert_not_called()
                script._try_restart_emulator.assert_not_called()
                error_context_mock.assert_called_once()
                handle_notify_mock.assert_called_once()
                notify_webui_mock.assert_called_once()

    def test_scheduled_restart_classifier_excludes_manual_stop_exceptions(self):
        self.assertFalse(
            AzurLaneAutoScript._is_scheduled_restart_exception(
                GameClientUpdateRequiredError(package='com.android.chromium')
            )
        )
        self.assertFalse(
            AzurLaneAutoScript._is_scheduled_restart_exception(
                ChannelAccountLoginRequiredError('login expired')
            )
        )


if __name__ == '__main__':
    unittest.main()
