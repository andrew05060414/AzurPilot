"""离线验证腾讯应用宝渠道服登出后微信/QQ登录页拦截与调度器安全停机（PX-2409）。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import numpy as np

import module.config.server as server

# 游戏资源须在导入前选定服务器。
server.server = 'cn'

from alas import AzurLaneAutoScript
from module.base.utils import load_image
from module.exception import ChannelAccountLoginRequiredError
from module.handler.assets import LOGIN_CHECK
from module.handler.login import LoginHandler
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
        login = make_ui(cls=LoginHandler)
        expired_image = build_tencent_expired_login_image()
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
        with patch('module.base.timer.time', side_effect=lambda: clock[0]):
            with self.assertRaises(ChannelAccountLoginRequiredError):
                login._handle_app_login()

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


if __name__ == '__main__':
    unittest.main()
