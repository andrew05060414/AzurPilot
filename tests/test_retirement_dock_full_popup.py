"""「船坞已满」弹窗渐入时背景先变暗，不能当成游戏提示点掉。"""
from unittest.mock import Mock

import pytest

from module.retire.retirement import Retirement


@pytest.mark.parametrize('dock_full', [True, False])
def test_dimmed_background_is_rechecked_before_closing_tips(dock_full):
    handler = Retirement.__new__(Retirement)
    handler.device = Mock()
    handler.retirement_appear = Mock(side_effect=[False, dock_full])
    handler.game_tips_appear = Mock(return_value=True)
    handler.handle_game_tips = Mock(return_value=True)
    handler._unable_to_enhance = True
    handler.appear_then_click = Mock(return_value=True)
    handler.interval_clear = handler.interval_reset = Mock()
    handler.map_cat_attack_timer = Mock()

    handler.handle_retirement()

    handler.device.screenshot.assert_called_once_with()
    assert handler.handle_game_tips.called is not dock_full
    assert handler.appear_then_click.called is dock_full
