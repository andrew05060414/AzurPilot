"""装备强化的放行判断，用国服真实强化页截图（+10，需要 35 个金色部件，花费 800 物资）。"""
from types import SimpleNamespace

import pytest

from module.base.utils import load_image
from module.equipment.enhance import OCR_ENHANCE_COST, OCR_ENHANCE_LEVEL, EquipEnhance


@pytest.mark.parametrize('target, gold_parts, coin, expected', [
    (10, True, 80000, '已到 +10'),
    (13, False, 80000, '需要金色部件'),
    (13, True, 50799, '低于底线 50000'),
    (13, True, 50800, ''),
])
def test_enhance_stops_at_level_gold_part_and_coin_limits(target, gold_parts, coin, expected):
    task = EquipEnhance.__new__(EquipEnhance)
    task.interval_timer = {}
    task.coin = coin
    task.config = SimpleNamespace(EquipEnhance_TargetLevel=target, EquipEnhance_UseGoldParts=gold_parts,
                                  EquipEnhance_CoinReserve=50000)
    task.device = SimpleNamespace(image=load_image('tests/fixtures/equip_enhance/gold_part_needed.png'),
                                  stuck_record_add=lambda button: None)
    level, cost = OCR_ENHANCE_LEVEL.ocr(task.device.image), OCR_ENHANCE_COST.ocr(task.device.image)
    assert (level, cost) == (10, 800)
    reason = task.enhance_block_reason(level, cost)
    assert expected in reason and bool(expected) == bool(reason)
