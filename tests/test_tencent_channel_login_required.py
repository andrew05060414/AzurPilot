"""离线验证腾讯应用宝渠道服登出后微信/QQ登录页拦截与调度器安全停机（PX-2409）。"""

import collections
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
import numpy as np

import module.config.server as server

# 游戏资源须在导入前选定服务器。
server.server = 'cn'

from alas import AzurLaneAutoScript
from module.base.timer import Timer
from module.base.utils import load_image
from module.campaign.fleet_selection import FleetSelectionMixin
from module.config.config import TaskEnd
from module.device.device import Device
from module.event.campaign_sp import CampaignSP
from module.exception import (
    ChannelAccountLoginRequiredError, FleetManagementError, GameStuckError, RequestHumanTakeover,
)
from module.handler.assets import LOGIN_CHECK
from module.handler.login import LoginHandler
from module.meowfficer.score_task import run_meowfficer_score
from module.scheduler.oil_control import NativeOilControl
from module.scheduler.runtime import SchedulerRuntime
from module.ui.page import page_main
from module.ui.ui import UI


def build_tencent_expired_login_image(include_wechat=True, include_qq=True, include_criware=True):
    """基于 LOGIN_CHECK 标准 1280x720 画面构造腾讯应用宝微信/QQ登录页图像。"""
    image = load_image(LOGIN_CHECK.file).copy()
    if not include_criware:
        image[640:720, 1200:1280] = 0
    # 绘制底部深色条与微信(绿)/QQ(蓝)登录按钮色块（中间留出白色图标文字区模拟实机占比）
    image[550:605, 430:850] = (40, 42, 48)
    if include_wechat:
        image[557:598, 451:628] = (26, 172, 91)
        image[568:588, 465:525] = (255, 255, 255)
    if include_qq:
        image[557:598, 650:828] = (69, 125, 202)
        image[568:588, 665:725] = (255, 255, 255)
    return image


def build_tencent_login_modal():
    image = (load_image(LOGIN_CHECK.file) * 0.3).astype(np.uint8)
    image[200:520, 302:978] = 255
    image[317:375, 320:959] = (0, 151, 253)
    image[394:450, 320:959] = (42, 200, 100)
    return image


def make_ui(cls=UI, image=None, package='com.tencent.tmgp.bilibili.blhx', server_name='cn'):
    ui = object.__new__(cls)
    ui.config = SimpleNamespace(
        SERVER=server_name,
        BUTTON_OFFSET=(30, 30),
        data={'Alas': {'Emulator': {'PackageName': package}}},
    )
    ui.device = Mock(
        image=build_tencent_expired_login_image() if image is None else image.copy()
    )
    ui.interval_timer = {}
    return ui


class TencentChannelLoginDetectionTests(unittest.TestCase):
    def test_centered_modal_with_dimmed_login_check(self):
        image = build_tencent_login_modal()
        for size in ((1280, 720), (1920, 1080), (960, 540)):
            with self.subTest(size=size):
                ui = make_ui(image=cv2.resize(image, size))
                self.assertTrue(ui.is_tencent_channel_login_required())

    def test_centered_modal_requires_title_both_buttons_and_login_check(self):
        for name, region, color in (
            ('title', np.s_[200:310, 302:978], 0),
            ('qq', np.s_[317:375, 320:959], 255),
            ('wechat', np.s_[394:450, 320:959], 255),
            ('wrong_color', np.s_[317:375, 320:959], (42, 200, 100)),
            ('criware', np.s_[620:, 1180:], 0),
        ):
            with self.subTest(case=name):
                image = build_tencent_login_modal()
                image[region] = color
                self.assertFalse(make_ui(image=image).is_tencent_channel_login_required())

    def test_detects_wechat_and_qq_buttons_on_login_screen(self):
        ui = make_ui()
        self.assertTrue(ui.is_tencent_channel_login_required())

    def test_normal_login_screen_is_not_flagged(self):
        ui = make_ui(image=load_image(LOGIN_CHECK.file))
        self.assertFalse(ui.is_tencent_channel_login_required())

    def test_missing_either_button_or_login_check_is_not_flagged(self):
        cases = (
            ('missing_wechat', dict(include_wechat=False, include_qq=True, include_criware=True)),
            ('missing_qq', dict(include_wechat=True, include_qq=False, include_criware=True)),
            ('missing_criware', dict(include_wechat=True, include_qq=True, include_criware=False)),
        )
        for name, kwargs in cases:
            with self.subTest(case=name):
                ui = make_ui(image=build_tencent_expired_login_image(**kwargs))
                self.assertFalse(ui.is_tencent_channel_login_required())

    def test_only_cn_tencent_package_is_checked(self):
        for package, server_name in (
            ('com.bilibili.azurlane', 'cn'),
            ('com.bilibili.blhx.m4399', 'cn'),
            ('com.tencent.tmgp.bilibili.blhx', 'en'),
        ):
            with self.subTest(package=package, server=server_name):
                ui = make_ui(package=package, server_name=server_name)
                self.assertFalse(ui.is_tencent_channel_login_required())
                ui.device.image = build_tencent_login_modal()
                self.assertFalse(ui.is_tencent_channel_login_required())

    def test_scaled_color_ratio_handles_1080p_without_error(self):
        image_720 = build_tencent_expired_login_image()
        # 简单最近邻放大到 1080p 验证缩放裁剪边界与比例计算稳定
        ys = (np.linspace(0, 719, 1080)).astype(int)
        xs = (np.linspace(0, 1279, 1920)).astype(int)
        image_1080 = image_720[np.ix_(ys, xs)]
        wx_ratio = UI._scaled_area_color_ratio(
            image_1080,
            UI._TENCENT_WECHAT_LOGIN_AREA,
            UI._TENCENT_WECHAT_LOGIN_COLOR,
            UI._TENCENT_LOGIN_COLOR_TOLERANCE,
        )
        qq_ratio = UI._scaled_area_color_ratio(
            image_1080,
            UI._TENCENT_QQ_LOGIN_AREA,
            UI._TENCENT_QQ_LOGIN_COLOR,
            UI._TENCENT_LOGIN_COLOR_TOLERANCE,
        )
        self.assertGreaterEqual(wx_ratio, UI._TENCENT_LOGIN_MIN_RATIO)
        self.assertGreaterEqual(qq_ratio, UI._TENCENT_LOGIN_MIN_RATIO)


class TencentChannelLoginFlowTests(unittest.TestCase):
    def test_login_loop_raises_without_clicking_login_check(self):
        self.assert_login_stops(build_tencent_expired_login_image())

    def test_centered_modal_stops_login_after_confirmation(self):
        image = build_tencent_login_modal()
        image[620:, 1180:] = load_image(LOGIN_CHECK.file)[620:, 1180:]
        self.assert_login_stops(image)

    def assert_login_stops(self, expired_image):
        login = make_ui(cls=LoginHandler, image=expired_image)
        login.handle_cn_user_agreement = Mock(return_value=False)
        login.handle_popup_confirm = Mock(return_value=False)
        login.handle_urgent_commission = Mock(return_value=False)
        login.ui_page_main_popups = Mock(return_value=False)
        clock = [100.0]

        def screenshot():
            if login.device.screenshot.call_count > 10:
                self.fail('停在微信/QQ登录页时未在确认后抛出 ChannelAccountLoginRequiredError')
            clock[0] += 1.5
            login.device.image = expired_image.copy()

        login.device.screenshot.side_effect = screenshot
        with (
            patch('module.base.timer.time', side_effect=lambda: clock[0]),
            patch('module.handler.login.logger.info') as info,
        ):
            with self.assertRaises(ChannelAccountLoginRequiredError):
                login._handle_app_login()

        self.assertGreaterEqual(login.device.screenshot.call_count, 3)
        self.assertNotIn(call('[登录] 登录成功'), info.call_args_list)
        login.device.click.assert_not_called()

    def test_transient_single_frame_does_not_abort_normal_login(self):
        login = make_ui(cls=LoginHandler)
        expired_image = build_tencent_expired_login_image()
        normal_login_image = load_image(LOGIN_CHECK.file)
        main_image = load_image(page_main.check_button.file)
        login.handle_cn_user_agreement = Mock(return_value=False)
        login.handle_popup_confirm = Mock(return_value=False)
        login.handle_urgent_commission = Mock(return_value=False)
        login.ui_page_main_popups = Mock(return_value=False)
        clock = [100.0]

        def screenshot():
            count = login.device.screenshot.call_count
            if count > 20:
                self.fail('正常登录流程未在主界面确认后退出')
            clock[0] += 1.0
            if count == 1:
                login.device.image = expired_image.copy()
            elif count == 2:
                login.device.image = normal_login_image.copy()
            else:
                login.device.image = main_image.copy()

        login.device.screenshot.side_effect = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            self.assertTrue(login._handle_app_login())

        self.assertEqual(login.device.click.call_args_list, [call(LOGIN_CHECK)])

    def test_ui_additional_raises_instead_of_clicking_login_check(self):
        ui = make_ui()
        ui.ui_page_os_popups = Mock(return_value=False)
        ui.handle_popup_confirm = Mock(return_value=False)
        ui.handle_urgent_commission = Mock(return_value=False)
        ui.ui_page_main_popups = Mock(return_value=False)
        ui.handle_story_skip = Mock(return_value=False)

        with self.assertRaises(ChannelAccountLoginRequiredError):
            ui.ui_additional()

        ui.device.click.assert_not_called()

    def test_handle_app_login_with_1s_wait_timeout_detects_login_before_image_stuck(self):
        """F2 回归：Restart.LoginWaitTimeout=1 时，静止的微信/QQ登录页不得先触发 GameStuckError。"""
        expired_image = build_tencent_expired_login_image()
        login = object.__new__(LoginHandler)
        login.config = SimpleNamespace(
            SERVER='cn',
            BUTTON_OFFSET=(30, 30),
            data={
                'Alas': {'Emulator': {'PackageName': 'com.tencent.tmgp.bilibili.blhx'}},
                'Restart': {'Restart': {'LoginWaitTimeout': 1}},
            },
        )
        login.interval_timer = {}
        login.handle_cn_user_agreement = Mock(return_value=False)
        login.handle_popup_confirm = Mock(return_value=False)
        login.handle_urgent_commission = Mock(return_value=False)
        login.ui_page_main_popups = Mock(return_value=False)

        device = Device.__new__(Device)
        device.image = expired_image.copy()
        device.detect_record = set()
        device.click_record = collections.deque(maxlen=50)
        device._prev_fingerprint = None
        device.app_is_running = Mock(return_value=True)
        device.screenshot_interval_set = Mock()
        device.get_orientation = Mock()
        device.click = Mock()
        login.device = device
        clock = [100.0]

        def screenshot():
            if len(shots) > 12:
                self.fail('LoginWaitTimeout=1 时未在确认后抛出 ChannelAccountLoginRequiredError')
            clock[0] += 1.05
            shots.append(clock[0])
            device.image = expired_image.copy()
            device.stuck_record_check()
            device._check_image_stuck()
            return device.image

        shots = []
        device.screenshot = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            device.stuck_timer = Timer(60, count=60).start()
            device.stuck_timer_long = Timer(195, count=195).start()
            device._stuck_image_timer = Timer(30, count=0)
            with self.assertRaises(ChannelAccountLoginRequiredError):
                login.handle_app_login()

        device.click.assert_not_called()
        self.assertEqual(device._stuck_image_timer.limit, 30)

    def test_handle_app_login_with_1s_wait_timeout_still_triggers_stuck_on_non_login_image(self):
        """确认 F2 修复不会削弱非微信/QQ登录页的静止截图卡死检测。"""
        blank_image = np.zeros((720, 1280, 3), dtype=np.uint8)
        login = object.__new__(LoginHandler)
        login.config = SimpleNamespace(
            SERVER='cn',
            BUTTON_OFFSET=(30, 30),
            data={
                'Alas': {'Emulator': {'PackageName': 'com.tencent.tmgp.bilibili.blhx'}},
                'Restart': {'Restart': {'LoginWaitTimeout': 1}},
            },
        )
        login.interval_timer = {}
        login.handle_cn_user_agreement = Mock(return_value=False)
        login.handle_popup_confirm = Mock(return_value=False)
        login.handle_urgent_commission = Mock(return_value=False)
        login.ui_page_main_popups = Mock(return_value=False)

        device = Device.__new__(Device)
        device.image = blank_image.copy()
        device.detect_record = set()
        device.click_record = collections.deque(maxlen=50)
        device._prev_fingerprint = None
        device.app_is_running = Mock(return_value=True)
        device.screenshot_interval_set = Mock()
        device.get_orientation = Mock()
        device.click = Mock()
        login.device = device
        clock = [100.0]

        def screenshot():
            clock[0] += 1.05
            device.image = blank_image.copy()
            device.stuck_record_check()
            device._check_image_stuck()
            return device.image

        device.screenshot = screenshot
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            device.stuck_timer = Timer(60, count=60).start()
            device.stuck_timer_long = Timer(195, count=195).start()
            device._stuck_image_timer = Timer(30, count=0)
            with self.assertRaises(GameStuckError):
                login.handle_app_login()

        self.assertEqual(device._stuck_image_timer.limit, 30)


class SchedulerAccountLoginHandlingTests(unittest.TestCase):
    def test_run_stops_without_scheduling_restart_or_emulator_reboot(self):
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
            side_effect=ChannelAccountLoginRequiredError('需要人工登录')
        )

        with (
            patch('alas.logger.error_context') as error_context_mock,
            patch('alas.handle_notify') as handle_notify_mock,
            patch('alas.notify_webui') as notify_webui_mock,
        ):
            result = script.run('restart', skip_first_screenshot=True)

        self.assertFalse(result)
        self.assertTrue(script._account_login_required)
        script.save_error_log.assert_called_once()
        script.config.task_call.assert_not_called()
        script._restart_emulator_for_task.assert_not_called()
        script._try_restart_emulator.assert_not_called()
        error_context_mock.assert_called_once()
        handle_notify_mock.assert_called_once()
        notify_webui_mock.assert_called_once()

    def test_loop_exits_cleanly_when_account_login_required(self):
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
        script.get_next_task = Mock(return_value='Restart')
        script.__dict__['device'] = Mock()
        script.__dict__['config'] = Mock(
            DailySummary_Enable=False,
            Backup_Enable=False,
            Error_HandleError=True,
            Error_TaskRestartLimit=0,
            Error_LlmAnalysis=False,
            EmulatorManagement_ScheduledEmulatorRestart=False,
            Scheduler_PushNotification=False,
        )
        script.__dict__['checker'] = Mock(
            is_available=Mock(return_value=True),
            is_recovered=Mock(return_value=False),
        )

        def fake_run(command):
            script._account_login_required = True
            return False

        script.run = Mock(side_effect=fake_run)

        with patch('module.config.utils.is_oobe_needed', return_value=False):
            result = script._loop()

        self.assertFalse(result)
        script._stop_daily_summary_scheduler.assert_called_once()
        script._restart_emulator_for_task.assert_not_called()
        script.config.task_call.assert_not_called()

    def test_save_error_log_and_notify_failure_still_stops_loop_without_restart(self):
        """F3 回归：保存错误现场或通知失败时仍须锁存停机，不得逃入全局异常重启分支。"""
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'alas'
        script.is_first_task = False
        script._channel_float_done = True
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
        script.save_error_log = Mock(side_effect=PermissionError('log/error is not writable'))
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
        script.config.cross_get.return_value = False
        script.__dict__['checker'] = Mock(
            is_available=Mock(return_value=True),
            is_recovered=Mock(return_value=False),
        )
        script.__dict__['restart'] = Mock(
            side_effect=ChannelAccountLoginRequiredError('需要人工登录')
        )

        with (
            patch('module.config.utils.is_oobe_needed', return_value=False),
            patch('alas.handle_notify', side_effect=RuntimeError('notify failed')),
            patch('alas.notify_webui', side_effect=RuntimeError('webui failed')),
        ):
            result = script._loop()

        self.assertFalse(result)
        self.assertTrue(script._account_login_required)
        script.save_error_log.assert_called_once()
        script._stop_daily_summary_scheduler.assert_called_once()
        script._restart_emulator_for_task.assert_not_called()
        script._try_restart_emulator.assert_not_called()
        script.config.task_call.assert_not_called()

    def test_wait_goto_main_account_login_required_stops_scheduler_before_next_task(self):
        """F1 回归：等待期间 goto_main 检测到登出时立即终止选任务并停机，不等待也不执行后续任务。"""
        now_time = datetime(2026, 11, 30, 5, 0, 0)
        future_task = SimpleNamespace(command='Commission', next_run=now_time + timedelta(minutes=10))
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'alas'
        script.is_first_task = False
        script._channel_float_done = True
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
        script.wait_until = Mock(return_value=True)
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
            Optimization_WhenTaskQueueEmpty='goto_main',
            Optimization_WarmupEnable=False,
            Optimization_CloseEmulatorDuringLongWait=False,
        )
        script.config.get_next.return_value = future_task
        script.config.cross_get.return_value = False
        script.__dict__['checker'] = Mock(
            is_available=Mock(return_value=True),
            is_recovered=Mock(return_value=False),
        )
        fake_runtime = SimpleNamespace(
            mode='native',
            next_task=Mock(return_value=None),
            oil_control=SimpleNamespace(running_task=None, select=Mock(side_effect=lambda t: t)),
            task_finished=Mock(),
        )
        script.__dict__['_program_runtime'] = fake_runtime
        script.__dict__['goto_main'] = Mock(
            side_effect=ChannelAccountLoginRequiredError('goto_main 检测到微信/QQ登录页')
        )
        script.__dict__['commission'] = Mock()

        with (
            patch('module.config.utils.is_oobe_needed', return_value=False),
            patch('alas.current_time', return_value=now_time),
            patch('alas.handle_notify'),
            patch('alas.notify_webui'),
        ):
            result = script._loop()

        self.assertFalse(result)
        self.assertTrue(script._account_login_required)
        script.wait_until.assert_not_called()
        script.__dict__['commission'].assert_not_called()
        script._stop_daily_summary_scheduler.assert_called_once()
        script._restart_emulator_for_task.assert_not_called()
        script.config.task_call.assert_not_called()
        # 停机锁存置位后，即使再次误调 _run() 也不应清除标志或执行任务
        self.assertFalse(script.run('commission', skip_first_screenshot=True))
        self.assertTrue(script._account_login_required)
        script.__dict__['commission'].assert_not_called()

    def test_oil_control_observe_account_login_required_returns_none_without_abort(self):
        """F1 扩展：清油检查期间检测到账号登出时直接返回 None，不 abort 也不继续派发原任务。"""
        script = SimpleNamespace(
            config_name='alas',
            stop_event=None,
            _account_login_required=False,
            config=Mock(),
        )
        script.config.cross_get.side_effect = lambda key, default=None: (
            True if key == 'General.OilControl.Enable' else default
        )
        script.config.is_task_enabled.return_value = False

        def fake_run(command):
            script._account_login_required = True
            return False

        script.run = Mock(side_effect=fake_run)
        runtime = SimpleNamespace(mode='native', script=script)
        oil_control = NativeOilControl(runtime)
        oil_control.abort = Mock()

        selected = oil_control.select('Commission')

        self.assertIsNone(selected)
        oil_control.abort.assert_not_called()

    def test_warmup_prestart_account_login_required_does_not_schedule_restart(self):
        """F1 扩展：预热阶段检测到账号登出时锁存停机，不安排 Restart。"""
        now_time = datetime(2026, 11, 30, 5, 0, 0)
        future_task = SimpleNamespace(command='Commission', next_run=now_time + timedelta(minutes=30))
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'alas'
        script._account_login_required = False
        script.save_error_log = Mock()
        script.wait_until = Mock(return_value=True)
        script._warmup_lead_seconds = Mock(return_value=300)
        script.__dict__['device'] = Mock()
        script.__dict__['config'] = Mock(
            Error_OnePushConfig='provider: null',
            Optimization_WhenTaskQueueEmpty='close_game',
            Optimization_WarmupEnable=True,
            Optimization_CloseEmulatorDuringLongWait=False,
        )
        script.config.get_next.return_value = future_task
        script.__dict__['_program_runtime'] = SimpleNamespace(
            mode='native',
            next_task=Mock(return_value=None),
            oil_control=SimpleNamespace(running_task=None, select=Mock(side_effect=lambda t: t)),
        )

        with (
            patch('alas.current_time', return_value=now_time),
            patch('alas.handle_notify'),
            patch('alas.notify_webui'),
            patch(
                'module.handler.login.LoginHandler.app_restart',
                side_effect=ChannelAccountLoginRequiredError('预热检测到微信/QQ登录页'),
            ),
        ):
            selected = script.get_next_task()

        self.assertIsNone(selected)
        self.assertTrue(script._account_login_required)
        script.config.task_call.assert_not_called()

    def test_scheduler_runtime_refresh_account_login_required_exits_next_task(self):
        """F1 扩展：卡片程序资源刷新期间检测到账号登出时立刻退出 next_task。"""
        script = SimpleNamespace(
            config_name='alas',
            _account_login_required=False,
            config=Mock(),
        )
        runtime = SchedulerRuntime.__new__(SchedulerRuntime)
        runtime.script = script
        runtime.mode = 'takeover'
        runtime.recovery_requested = False
        runtime.fault = ''
        runtime.fault_retry_at = None
        runtime.load_program = Mock(return_value=False)
        runtime.attach = Mock()
        runtime.context = Mock(return_value={})
        runtime.emit = Mock()
        runtime.engine = Mock(
            state=SimpleNamespace(status='running'),
            advance=Mock(return_value=SimpleNamespace(kind='refresh', payload={'resources': ['Oil']})),
        )

        def fake_refresh(names):
            script._account_login_required = True
            return False

        runtime.refresh = Mock(side_effect=fake_refresh)

        selected = runtime.next_task()

        self.assertIsNone(selected)
        runtime.engine.resume.assert_not_called()

    def test_fleet_selection_change_ship_propagates_account_login_to_run(self):
        """F4 回归：低耗换船 _change_ship 不得吞掉 ChannelAccountLoginRequiredError 或停用任务。"""
        script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
        script.config_name = 'alas'
        script._channel_float_done = True
        script._account_login_required = False
        script.save_error_log = Mock()
        script._restart_emulator_for_task = Mock()
        script._try_restart_emulator = Mock()
        script.__dict__['device'] = Mock()
        script.__dict__['config'] = Mock(
            Scheduler_Enable=True,
            Error_OnePushConfig='provider: null',
        )
        script.config.cross_get.return_value = False
        script.config.task_stop.side_effect = TaskEnd()

        selector = object.__new__(FleetSelectionMixin)
        selector.config = script.config
        selector.fleet_to_attack = 1
        selector.fleet_detail_enter_flagship = Mock()
        selector.fleet_detail_enter = Mock()
        selector.change_flagship_equip = False
        selector.change_vanguard_equip = False
        selector._fleet_detail_enter = Mock(
            side_effect=ChannelAccountLoginRequiredError('检测到微信/QQ登录页，需要人工登录')
        )
        script.__dict__['gems_farming'] = lambda: selector._change_ship('flagship')

        with (
            patch('alas.logger.error_context') as error_context_mock,
            patch('alas.handle_notify') as handle_notify_mock,
            patch('alas.notify_webui') as notify_webui_mock,
        ):
            result = script.run('gems_farming', skip_first_screenshot=True)

        self.assertFalse(result)
        self.assertTrue(script._account_login_required)
        self.assertTrue(script.config.Scheduler_Enable)
        script.config.task_stop.assert_not_called()
        script.config.task_call.assert_not_called()
        error_context_mock.assert_called_once()
        handle_notify_mock.assert_called_once()
        notify_webui_mock.assert_called_once()

    def test_campaign_sp_and_meowfficer_score_propagate_account_login_error(self):
        """F4 扩展：CampaignSP 与 run_meowfficer_score 的 RequestHumanTakeover 捕获不得吞掉账号登出异常。"""
        sp = object.__new__(CampaignSP)
        sp.config = Mock(Campaign_Name='SP', Campaign_Event='event_test')
        sp.run_count = 0
        with (
            patch('module.event.campaign_sp.os.path.exists', return_value=True),
            patch(
                'module.event.base.EventBase.run',
                side_effect=ChannelAccountLoginRequiredError('SP 检测到微信/QQ登录页'),
            ),
        ):
            with self.assertRaises(ChannelAccountLoginRequiredError):
                sp.run()
        sp.config.task_delay.assert_not_called()

        with patch(
            'module.meowfficer.score_task.MeowfficerScore.run',
            side_effect=ChannelAccountLoginRequiredError('评分任务检测到微信/QQ登录页'),
        ):
            with self.assertRaises(ChannelAccountLoginRequiredError):
                run_meowfficer_score(config=Mock(), device=Mock())

    def test_throw_site_latch_recovers_stop_signal_even_if_business_code_swallows_exception(self):
        """F4 兜底：即使未知业务层把 ChannelAccountLoginRequiredError 吞掉/转成 TaskEnd/包装成其他异常，_run() 仍强制停机。"""
        cases = (
            ('swallow_return', lambda exc: None),
            ('convert_to_task_end', lambda exc: (_ for _ in ()).throw(TaskEnd())),
            ('wrap_to_fleet_error', lambda exc: (_ for _ in ()).throw(FleetManagementError('wrapped'))),
            ('wrap_to_game_stuck', lambda exc: (_ for _ in ()).throw(GameStuckError('wrapped'))),
        )
        for case_name, handle_caught in cases:
            with self.subTest(case=case_name):
                script = AzurLaneAutoScript.__new__(AzurLaneAutoScript)
                script.config_name = 'alas'
                script._channel_float_done = True
                script._account_login_required = False
                script.save_error_log = Mock()
                script._restart_emulator_for_task = Mock()
                script._try_restart_emulator = Mock()
                device = Mock(image=build_tencent_expired_login_image())
                config = Mock(
                    SERVER='cn',
                    BUTTON_OFFSET=(30, 30),
                    Error_OnePushConfig='provider: null',
                    data={'Alas': {'Emulator': {'PackageName': 'com.tencent.tmgp.bilibili.blhx'}}},
                )
                config.cross_get.return_value = False
                script.__dict__['device'] = device
                script.__dict__['config'] = config

                ui = object.__new__(UI)
                ui.config = config
                ui.device = device
                ui.interval_timer = {}
                ui.ui_page_os_popups = Mock(return_value=False)
                ui.handle_popup_confirm = Mock(return_value=False)
                ui.handle_urgent_commission = Mock(return_value=False)
                ui.ui_page_main_popups = Mock(return_value=False)
                ui.handle_story_skip = Mock(return_value=False)

                def buggy_task():
                    try:
                        ui.ui_additional()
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
                self.assertTrue(script._account_login_required)
                script.config.task_call.assert_not_called()
                script._restart_emulator_for_task.assert_not_called()
                script._try_restart_emulator.assert_not_called()
                error_context_mock.assert_called_once()
                handle_notify_mock.assert_called_once()
                notify_webui_mock.assert_called_once()


if __name__ == '__main__':
    unittest.main()
