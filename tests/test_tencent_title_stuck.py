"""离线验证应用宝登录数据失效后标题页与弹窗的误点死循环（PX-3438）。"""

import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import module.config.server as server

# 游戏资源须在导入前选定服务器。
server.server = 'cn'

from module.base.utils import load_image
from module.exception import ChannelAccountLoginRequiredError, GameStuckError
from module.handler.assets import GET_MISSION, LOGIN_CHECK
from module.handler.login import LoginHandler
from module.ui.page import page_main
from module.ui.ui import UI
from tests.test_tencent_channel_login_required import make_ui

FIXTURES = Path(__file__).parent / 'fixtures' / 'tencent_login_expired'
TITLE = load_image(str(FIXTURES / 'title.png'))
POPUP = load_image(str(FIXTURES / 'popup.png'))
MAIN = load_image(page_main.check_button.file)
URGENT_COMMISSION = load_image(GET_MISSION.file)


class Replay:
    """逐帧回放截图，每帧推进 2 秒；帧用完后停在最后一帧。"""

    def __init__(self, cls, frames, start=100.0, **kwargs):
        self.ui = make_ui(cls=cls, image=frames[0], **kwargs)
        self.frames = frames
        self.index = 0
        self.time = start
        self.clicks = []
        self.ui.device.click.side_effect = lambda button, **_: self.clicks.append(button.name)
        self.ui.device.screenshot.side_effect = self.screenshot
        self.ui.device.stuck_timer_long.limit = 195
        self.ui.device.stuck_timeout_override.side_effect = lambda **_: nullcontext()
        for name in ('handle_cn_user_agreement', 'handle_popup_confirm', 'ui_page_main_popups',
                     'ui_page_os_popups', 'handle_story_skip'):
            setattr(self.ui, name, Mock(return_value=False))

    def screenshot(self):
        if self.index > 200:
            raise AssertionError('400 秒仍未退出循环')
        self.ui.device.image = self.frames[min(self.index, len(self.frames) - 1)]
        self.index += 1
        self.time += 2.0

    def run(self, func):
        with patch('module.base.timer.time', side_effect=lambda: self.time):
            return func(self.ui)


class UrgentCommissionTests(unittest.TestCase):
    def test_login_expired_popup_is_not_urgent_commission(self):
        replay = Replay(UI, [POPUP])
        self.assertTrue(GET_MISSION.match(POPUP, offset=(30, 30)))
        self.assertFalse(replay.run(lambda ui: ui.handle_urgent_commission()))
        self.assertEqual(replay.clicks, [])

    def test_real_urgent_commission_and_other_channels_are_still_clicked(self):
        for name, image, package in (
            ('tencent_commission', URGENT_COMMISSION, 'com.tencent.tmgp.bilibili.blhx'),
            ('other_channel_popup', POPUP, 'com.bilibili.azurlane'),
        ):
            with self.subTest(case=name):
                replay = Replay(UI, [image], package=package)
                self.assertTrue(replay.run(lambda ui: ui.handle_urgent_commission()))
                self.assertEqual(replay.clicks, [GET_MISSION.name])


class TitleStuckTests(unittest.TestCase):
    def setUp(self):
        LoginHandler._login_title_stuck_idle.clear()

    def login(self, frames, minute):
        """在指定分钟执行一次登录，返回回放对象与登录异常。"""
        replay = Replay(LoginHandler, frames, start=100.0 + minute * 60)
        with patch('module.handler.login.logger.info') as info:
            try:
                replay.run(lambda ui: ui.handle_app_login())
                error = None
            except (GameStuckError, ChannelAccountLoginRequiredError) as exc:
                error = exc
                self.assertNotIn('[登录] 登录成功', [c.args[0] for c in info.call_args_list])
        self.assertLessEqual(len(replay.clicks), 20)
        return replay, error

    def test_login_stuck_for_an_hour_requires_human(self):
        for name, frame in (('title', TITLE), ('popup', POPUP)):
            with self.subTest(case=name):
                # 2026-12-23 实机连败约 34 分钟后自行恢复，一小时内只能重启，不能停机。
                for minute in (0, 25, 50):
                    self.assertIsInstance(self.login([frame], minute)[1], GameStuckError)
                self.assertIsInstance(self.login([frame], 62)[1], ChannelAccountLoginRequiredError)

    def test_successful_login_restarts_the_hour(self):
        for minute in (0, 25):
            self.assertIsInstance(self.login([TITLE], minute)[1], GameStuckError)
        # 点击确定后弹窗消失，随后进入主界面。
        replay, error = self.login([TITLE] * 3 + [POPUP] * 3 + [TITLE] * 3 + [MAIN], 45)
        self.assertIsNone(error)
        self.assertIn(GET_MISSION.name, replay.clicks)
        self.assertIsInstance(self.login([TITLE], 62)[1], GameStuckError)

    def test_slow_login_beyond_observed_maximum_is_not_interrupted(self):
        # 近三个月 2286 次成功登录中，自动登录最慢 58 秒、点击 8 次。
        replay = Replay(LoginHandler, [TITLE] * 40 + [MAIN])
        replay.run(lambda ui: ui.handle_app_login())
        self.assertGreater(replay.clicks.count(LOGIN_CHECK.name), 8)

    def test_unknown_page_recovery_stops_clicking_title(self):
        for name, frame in (('title', TITLE), ('popup', POPUP)):
            with self.subTest(case=name):
                replay = Replay(UI, [frame])

                def recover(ui):
                    while True:
                        ui.device.screenshot()
                        ui.ui_additional()

                with self.assertRaises(GameStuckError):
                    replay.run(recover)
                self.assertLessEqual(len(replay.clicks), 20)


if __name__ == '__main__':
    unittest.main()
