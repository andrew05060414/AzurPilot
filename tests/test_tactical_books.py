"""战术学院选书与快速完成的回归，构造内存实例，不连接设备。"""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from module.base.utils import load_image
from module.map.map_grids import SelectedGrids
from module.tactical.tactical_class import SKILL_EXP, RewardTacticalClass


class FakeBook:
    def __init__(self, name, tier, exp_value):
        self.name = name
        self.tier = tier
        self.exp_value = exp_value
        genre, tier_str, *same = name.split('_')
        self.genre_str = genre
        self.tier_str = tier_str
        self.same_str = 'same' if same else 'unknown'

    def __str__(self):
        return self.name


def books_choose(books, tactical_filter, exp_ocr):
    """跑一次选书，返回最终点选的教材名。"""
    instance = object.__new__(RewardTacticalClass)
    instance.config = SimpleNamespace(
        Tactical_TacticalFilter=tactical_filter,
        ControlExpOverflow_Enable=True,
        ControlExpOverflow_T4Allow=100,
        ControlExpOverflow_T3Allow=500,
        ControlExpOverflow_T2Allow=200,
        ControlExpOverflow_T1Allow=200,
    )
    instance.device = SimpleNamespace(image=None, click=Mock(), click_record_clear=Mock())
    instance.books = SelectedGrids(books)
    instance._tactical_books_get = Mock(return_value=True)
    selected = []
    instance._tactical_book_select = lambda book, **kw: selected.append(str(book)) or True
    with patch.object(SKILL_EXP, 'ocr', return_value=exp_ocr):
        instance._tactical_books_choose()
    return selected[-1]


class TestBooksChoose(unittest.TestCase):
    BOOKS = [
        FakeBook('Red_T4_Exp', 4, 3000), FakeBook('Blue_T4', 4, 1500),
        FakeBook('Red_T3_Exp', 3, 1200), FakeBook('Blue_T3', 3, 800),
        FakeBook('Red_T1_Exp', 1, 150), FakeBook('Blue_T1', 1, 100),
    ]

    def test_first_fallback_respects_overflow_filter(self):
        # 2026-12-16 实机：溢出过滤只剩 T1，过滤器回落到 first 时却点了被过滤掉的红色彩书
        chosen = books_choose(self.BOOKS, 'SameBlueT4 > SameT3 > first', (5800, 0, 5800))
        self.assertEqual(chosen, 'Red_T1_Exp')

    def test_filter_hit_unchanged(self):
        chosen = books_choose(self.BOOKS, 'SameBlueT4 > SameT3 > first', (100, 5700, 5800))
        self.assertEqual(chosen, 'Red_T3_Exp')


class TestBookSelectPopup(unittest.TestCase):
    def test_continue_study_popup_is_not_clicked_through(self):
        # 2026-12-17 实机：「学习完成，是否继续学习」盖住选书页，隔着弹窗连点教材直到 GameTooManyClickError
        instance = object.__new__(RewardTacticalClass)
        instance.config = SimpleNamespace()
        instance.interval_timer = {}
        image = load_image(str(Path(__file__).parent / 'fixtures' / 'tactical_continue_popup' / 'popup.png'))
        click = Mock(side_effect=[None, None, RuntimeError('隔着弹窗连点教材')])
        instance.device = SimpleNamespace(image=image, click=click, screenshot=lambda: None,
                                          stuck_record_add=lambda button: None)
        book = SimpleNamespace(check_selected=lambda image: False, button=None)
        self.assertFalse(instance._tactical_book_select(book))
        click.assert_not_called()


class TestExpOcr(unittest.TestCase):
    def test_slash_read_as_seven(self):
        # 2026-12-16 实机：`4100/5800` 的斜杠被识别成 7，得到 410075800
        self.assertEqual(SKILL_EXP.after_process('410075800'), '4100/5800')

    def test_plausible_value_kept(self):
        self.assertEqual(SKILL_EXP.after_process('10075800'), '1007/5800')


def rapid(slot_setting, appear_slots):
    """返回快速完成点在了哪一位（0 起），没点返回 None。"""
    instance = object.__new__(RewardTacticalClass)
    instance.config = SimpleNamespace(Tactical_RapidTrainingSlot=slot_setting)
    instance.device = SimpleNamespace(click=Mock())
    instance.interval_clear = Mock()
    tried = []

    def appear(button, offset, interval):
        slot = (offset[0] + 20) // 220
        tried.append(slot)
        return slot in appear_slots

    instance.appear = appear
    if not instance.handle_rapid_training():
        return None
    return tried[-1]


class TestRapidTraining(unittest.TestCase):
    def test_fixed_slot_unchanged(self):
        self.assertEqual(rapid('slot_1', {0, 1}), 0)
        self.assertIsNone(rapid('slot_1', {1}))
        self.assertIsNone(rapid('do_not_use', {0}))

    def test_in_order_moves_to_next_slot(self):
        self.assertEqual(rapid('in_order', {0, 2}), 0)
        self.assertEqual(rapid('in_order', {2, 3}), 2)
        self.assertIsNone(rapid('in_order', set()))


if __name__ == '__main__':
    unittest.main()
