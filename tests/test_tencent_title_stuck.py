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
    """逐帧回放截图，每帧推进 1 秒；帧用完后停在最后一帧。"""

    def __init__(self, cls, frames, device=None, **kwargs):
        self.ui = make_ui(cls=cls, image=frames[0], **kwargs)
        if device is not None:
            self.ui.device = device
        self.frames = frames
        self.index = 0
        self.time = 100.0
        self.clicks = []
        self.ui.device.click.side_effect = lambda button, **_: self.clicks.append(button.name)
        self.ui.device.screenshot.side_effect = self.screenshot
        self.ui.device.stuck_timer_long.limit = 195
        self.ui.device.stuck_timeout_override.side_effect = lambda **_: nullcontext()
        for name in ('handle_cn_user_agreement', 'handle_popup_confirm', 'ui_page_main_popups',
                     'ui_page_os_popups', 'handle_story_skip'):
            setattr(self.ui, name, Mock(return_value=False))

    def screenshot(self):
        if self.index > 400:
            raise AssertionError('400 秒仍未退出循环')
        self.ui.device.image = self.frames[min(self.index, len(self.frames) - 1)]
        self.index += 1
        self.time += 1.0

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
    def test_third_consecutive_stuck_login_requires_human(self):
        for name, frame in (('title', TITLE), ('popup', POPUP)):
            with self.subTest(case=name):
                device = None
                for expected in (GameStuckError, GameStuckError, ChannelAccountLoginRequiredError):
                    replay = Replay(LoginHandler, [frame], device=device)
                    device = replay.ui.device
                    with self.assertRaises(expected), patch('module.handler.login.logger.info') as info:
                        replay.run(lambda ui: ui.handle_app_login())
                    self.assertLessEqual(len(replay.clicks), 20)
                    self.assertNotIn('[登录] 登录成功', [c.args[0] for c in info.call_args_list])

    def test_successful_login_clears_previous_stuck_count(self):
        device = None
        for frames, expected in (
            ([TITLE], GameStuckError), ([TITLE], GameStuckError),
            # 确定后弹窗消失并进入主界面；LOADING 期间画面变暗、识别不到标题页。
            ([TITLE] * 3 + [POPUP] * 3 + [TITLE] * 3 + [MAIN], None),
            ([TITLE], GameStuckError),
        ):
            replay = Replay(LoginHandler, frames, device=device)
            device = replay.ui.device
            if expected is None:
                replay.run(lambda ui: ui.handle_app_login())
                self.assertIn(GET_MISSION.name, replay.clicks)
            else:
                with self.assertRaises(expected):
                    replay.run(lambda ui: ui.handle_app_login())

    def test_slow_login_beyond_observed_maximum_is_not_interrupted(self):
        # 近三个月 2286 次成功登录中，自动登录最慢 58 秒、点击 8 次。
        replay = Replay(LoginHandler, [TITLE] * 80 + [MAIN])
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
