"""离线验证真实设备的重复操作阈值与模式识别，不连接设备。"""

import collections
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module.device.device import Device
from module.exception import GameStuckError, GameTooManyClickError


class ClickRecordTests(unittest.TestCase):
    def setUp(self):
        self.device = Device.__new__(Device)
        self.device.click_record = collections.deque(maxlen=Device.click_record.maxlen)
        self.device.loop_record = collections.deque(maxlen=Device.loop_record.maxlen)
        self.device.stuck_record_clear = Mock()
        self.enterContext(patch('module.device.device.show_function_call'))
        self.enterContext(patch('module.device.device.logger'))

    def repeat(self, names):
        for name in names:
            self.device.handle_control_check(name)

    def test_same_button_and_experience_page_trigger_at_fifty(self):
        for name in ('TEST_BUTTON', 'EXP_INFO_S'):
            with self.subTest(name=name):
                self.repeat([name] * 49)
                with self.assertRaisesRegex(GameTooManyClickError, '按钮点击次数过多'):
                    self.repeat([name])
                self.assertEqual(list(self.device.click_record), [])

    def test_alternating_pair_triggers_at_fifty_total_operations(self):
        self.repeat(['A', 'B'] * 24 + ['A'])
        with self.assertRaisesRegex(GameTooManyClickError, '两个按钮交替点击次数过多'):
            self.repeat(['B'])

    def test_two_frequent_buttons_without_an_alternating_pattern_are_allowed(self):
        self.repeat(['A'] * 25 + ['B'] * 25)
        self.assertEqual(len(self.device.click_record), 50)

    def test_another_operation_breaks_the_previous_repeat(self):
        self.repeat(['A'] * 49 + ['PROGRESS'] + ['A'] * 49)
        with self.assertRaises(GameTooManyClickError):
            self.repeat(['A'])

    def test_confirmed_state_progress_clears_both_repeat_patterns(self):
        for sequence in (['A'] * 49, ['A', 'B'] * 24 + ['A']):
            with self.subTest(sequence=sequence[:2]):
                self.repeat(sequence)
                self.device.click_record_clear()
                self.repeat(sequence)
                self.device.click_record_clear()

    def test_map_swipes_are_left_to_camera_progress_detection(self):
        self.repeat(['MAP_SWIPE_6_5'] * 60)
        self.repeat(['MAP_SWIPE_6_5', 'MAP_SWIPE_-6_-5'] * 30)
        self.repeat(['A'] * 49)
        with self.assertRaises(GameTooManyClickError):
            self.repeat(['A'])

    def test_empty_and_removed_records_are_safe(self):
        self.device.click_record_check()
        self.repeat(['A'] * 49)
        self.assertEqual(self.device.click_record_remove('A'), 49)
        self.device.click_record_check()
        self.repeat(['A'] * 49)


class ClickLoopTests(ClickRecordTests):
    """慢速来回点击：50 次阈值之前就能认出来，并先交给视觉模型。"""

    def setUp(self):
        super().setUp()
        self.device.config = SimpleNamespace(Error_VlmRecover=True)
        self.clock = self.enterContext(patch('module.device.device.time.monotonic', return_value=0.0))
        self.unstick = self.enterContext(patch('module.vlm_recover.unstick', return_value=True))

    def slow(self, names, seconds):
        for name in names:
            self.clock.return_value += seconds
            self.device.click_record_add(name)
            self.device.click_loop_check()

    def test_slow_alternating_clicks_call_the_model_once(self):
        self.slow(['A', 'B'] * 20, 2.4)
        self.unstick.assert_called_once()
        self.assertEqual(self.unstick.call_args.args[2], ['A', 'B'] * 6)
        self.assertEqual(list(self.device.click_record), [])

    def test_unsolved_loop_restarts_game(self):
        self.unstick.return_value = False
        with self.assertRaises(GameStuckError):
            self.slow(['A', 'B'] * 20, 2.4)

    def test_normal_patterns_are_left_alone(self):
        for names, seconds in ((['A', 'B'] * 40, 1.0), (['A', 'B', 'C', 'D'] * 20, 2.4),
                               (['MAP_SWIPE_6_5', 'A'] * 30, 2.4)):
            with self.subTest(names=names[:4]):
                self.device.click_record_clear()
                self.slow(names, seconds)
                self.unstick.assert_not_called()

    def test_disabled_only_logs(self):
        self.device.config.Error_VlmRecover = False
        self.slow(['A', 'B'] * 20, 2.4)
        self.unstick.assert_not_called()


if __name__ == '__main__':
    unittest.main()
