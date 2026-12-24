"""装备满仓：按稀有度逐级拆、不碰金色，商店里清完重新进店。"""
from types import SimpleNamespace

import pytest

from module.config.config import TaskEnd
from module.storage.storage import StorageHandler


class Storage(StorageHandler):
    """替掉拆解页的截图点击，只保留满仓处理的决策。"""

    def __init__(self, stock, rarity, popup=True):
        self.stock, self.popup, self.filters, self.delayed = stock, popup, [], False
        self.config = SimpleNamespace(StorageFull_DisassembleRarity=rarity, task_delay=self.task_delay,
                                      task_stop=self.task_stop)
        self.device = SimpleNamespace(screenshot=lambda: None, click=lambda button: None)

    def task_delay(self, server_update):
        self.delayed = server_update

    def task_stop(self, message):
        raise TaskEnd(message)

    def _storage_disassemble_equipment_execute(self, rarity=1, amount=40):
        self.filters.append(rarity)
        return min(self.stock.get(rarity, 0), amount)

    def appear(self, button, offset=0, interval=0, **kwargs):
        return button.name == 'EQUIPMENT_FULL' and self.popup

    def appear_then_click(self, button, *args, **kwargs):
        return False

    def ui_click(self, *args, **kwargs):
        pass


@pytest.mark.parametrize('stock, rarity, filters, total', [
    ({1: 99}, 'elite', [1], 40),
    ({1: 10, 2: 99}, 'elite', [1, 2], 40),
    ({3: 5, 4: 99, 5: 99}, 'elite', [1, 2, 3], 5),
    ({2: 99}, 'common', [1], 0),
    ({1: 99}, 'do_not_scrap', [], 0),
])
def test_disassembles_low_rarity_first_and_never_gold(stock, rarity, filters, total):
    storage = Storage(stock, rarity)
    assert storage.handle_storage_full()
    assert storage.filters == filters
    assert storage.storage_full_disassembled == total


def test_shop_restarts_task_after_cleanup_and_waits_when_nothing_to_scrap():
    cleaned, stuck = Storage({1: 99}, 'rare'), Storage({4: 99}, 'rare')
    for storage in (cleaned, stuck):
        with pytest.raises(TaskEnd):
            storage.handle_storage_full_in_shop()
    assert not cleaned.delayed and stuck.delayed
    assert Storage({}, 'rare', popup=False).handle_storage_full_in_shop() is False
