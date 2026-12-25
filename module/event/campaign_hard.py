"""活动困难图通关：自动配队，每张困难图打通一次，打输就换下一套更强的队。

配队写在 EventHard_Fleets 里，按章节分，每章从省油到强排好几套：

    C:
    - 1: [战列 武藏/安土, 航母 怨仇, 战列 前卫, 重巡 莫斯科, 驱逐 北风, 轻巡 虎]
      2: [白皮航母 突击者, ~, ~, 白皮驱逐 卡辛/唐斯]

每队六格，先后排再前排，都从左到右。一格写「舰种 舰名/候补舰名」，不放的写 ~。
1 队跨队支援，2 队负责打完所有战斗。每个槽位能放什么舰种由游戏限制，进船坞后只会列出合要求的船。
"""
import re

import yaml

from module.base.button import Button
from module.config.config import TaskEnd
from module.event.base import EventBase
from module.exception import GameStuckError, ScriptEnd
from module.logger import logger
from module.map.assets import (
    FLEET_1_CLEAR,
    FLEET_2_CLEAR,
    FLEET_PREPARATION,
    MAP_PREPARATION,
    MAP_PREPARATION_HARD,
)
from module.retire.assets import DOCK_CHECK
from module.retire.dock import CARD_GRIDS, Dock
from module.retire.scanner import FleetNameScanner
from module.ui.assets import BACK_ARROW

SLOT_X = (433, 535, 638, 749, 852, 953)
SLOT_Y = {1: 215, 2: 330}
SHIP_TYPE = {'战列': 'bb', '航母': 'cv', '重巡': 'ca', '轻巡': 'cl', '驱逐': 'dd', '维修': 'repair'}


def parse_slot(text):
    """解析一格配队。

    Args:
        text (str): 如 '战列 武藏/安土'、'白皮驱逐 卡辛'

    Returns:
        tuple[dict, list[str]]: 船坞筛选条件，按优先顺序排的舰名
    """
    ship_type, names = text.split(maxsplit=1)
    dock_filter = {'index': SHIP_TYPE[ship_type.removeprefix('白皮')]}
    if ship_type.startswith('白皮'):
        dock_filter.update(rarity='common', extra='can_limit_break')
    return dock_filter, names.split('/')


class HardFleet(Dock):
    """在困难图编队页上清空并填满舰队。"""

    def _hard_fleet_clear(self, fleet):
        # 困难图的空槽位也有加号，FleetOperator.clear() 会一直当成有船，所以只点一次
        self.device.click(FLEET_1_CLEAR if fleet == 1 else FLEET_2_CLEAR)
        for _ in self.loop(timeout=3):
            self.handle_popup_confirm('HARD_FLEET_CLEAR')

    def _hard_slot_fill(self, button, text, used):
        """从槽位进船坞，放上第一艘能用的船。

        舰名从船坞卡片上认，不用船坞的搜索框：模拟器上弹不出输入法时搜索会失败。

        Returns:
            str: 放上的舰名，一艘都没有时为空。
        """
        dock_filter, names = parse_slot(text)
        self.ui_click(button, check_button=DOCK_CHECK, appear_button=FLEET_PREPARATION,
                      additional=self.handle_game_tips, skip_first_screenshot=True)
        self.dock_favourite_set(False, wait_loading=False)
        self.dock_sort_method_dsc_set(True, wait_loading=False)
        self.dock_filter_set(**dock_filter)
        found = {}
        for (_, _, card), name in zip(CARD_GRIDS.generate(), FleetNameScanner().scan(self.device.image)):
            found.setdefault(name, card)
        name = next((n for n in names if n in found and n not in used), '')
        if name:
            self.dock_select_one(found[name])
        # 筛选会留在船坞里，用完要还原，否则影响后面的退役和换船
        self.dock_filter_set()
        if name:
            self.dock_select_confirm(check_button=FLEET_PREPARATION)
        else:
            logger.warning(f'[困难图] 船坞里没找到 {text}')
            self.dock_quit()
        return name

    def hard_fleet_set(self, fleets):
        """按一套配队填满两支舰队。

        Args:
            fleets (dict[int, list[str]]): 队号到六格配队

        Returns:
            bool: 是否每一格都放上了

        Pages:
            in: FLEET_PREPARATION
            out: FLEET_PREPARATION
        """
        used = []
        for fleet, slots in fleets.items():
            logger.hr(f'困难图配 {fleet} 队', level=2)
            self._hard_fleet_clear(fleet)
            for x, text in zip(SLOT_X, slots):
                if text:
                    area = (x - 30, SLOT_Y[fleet] - 28, x + 30, SLOT_Y[fleet] + 22)
                    button = Button(area=area, color=(), button=area, name=f'HARD_FLEET_{fleet}_{x}')
                    used.append(self._hard_slot_fill(button, text, used))
        logger.attr('困难图配队', used)
        return all(used)


class EventHard(HardFleet, EventBase):
    def load_campaign(self, *args, **kwargs):
        super().load_campaign(*args, **kwargs)

        class HardCampaign(self.module.Campaign):
            def combat_status(self, *args, **kwargs):
                # 打输一场就撤退换队，不拿残血硬打
                try:
                    super().combat_status(*args, **kwargs)
                except GameStuckError:
                    if not self.combat_result.defeated:
                        raise
                if self.combat_result.defeated:
                    self.withdraw()

        self.campaign.__class__ = HardCampaign

    def _open_stage(self, stage):
        """打开困难图的准备页。

        Returns:
            bool: 这张图是否已经打通过
        """
        self.load_campaign(stage, folder=self.config.Campaign_Event)
        self.device.screenshot()
        self.campaign.ensure_campaign_ui(self.stage, mode='hard')
        self.ui_click(self.campaign.ENTRANCE, appear_button=BACK_ARROW, skip_first_screenshot=True,
                      additional=self.campaign.handle_handover_conflict,
                      check_button=lambda: self.appear(MAP_PREPARATION, offset=(20, 20))
                      or self.appear(MAP_PREPARATION_HARD, offset=(20, 20)))
        for _ in self.loop():
            if self.campaign.handle_map_mode_switch('hard'):
                break
        self.campaign.map_get_info()
        return self.campaign.map_achieved_star_1

    def _open_fleet(self):
        for _ in self.loop():
            if self.appear(FLEET_PREPARATION, offset=(20, 50)):
                break
            if self.appear_then_click(MAP_PREPARATION, offset=(20, 20), interval=2):
                continue
            if self.appear_then_click(MAP_PREPARATION_HARD, offset=(20, 20), interval=2):
                continue

    def run(self, *args, **kwargs):
        fleets = yaml.safe_load(self.config.EventHard_Fleets)
        stages = [s.strip() for s in self.config.EventHard_StageFilter.split('>')]
        level = {}
        filled = None
        for name in stages:
            chapter = re.match('[A-Z]+', name).group()
            stage = self.convert_stages(name)
            try:
                cleared = self._open_stage(stage)
            except ScriptEnd:
                logger.info(f'[困难图] {name} 还没开放，明天再来')
                self.config.task_delay(server_update=True)
                self.config.task_stop()
            while not cleared:
                index = level.setdefault(chapter, 0)
                if index >= len(fleets[chapter]):
                    logger.critical(f'[困难图] {stage} 的配队都打不过，需要换更强的队')
                    self.config.Scheduler_Enable = False
                    self.config.task_stop()
                if filled != (chapter, index):
                    self._open_fleet()
                    filled = (chapter, index)
                    if not self.hard_fleet_set(fleets[chapter][index]):
                        level[chapter] += 1
                        cleared = self._open_stage(stage)
                        continue
                self.campaign.combat_result_reset()
                try:
                    super().run(name=stage, folder=self.config.Campaign_Event, mode='hard', total=1)
                except TaskEnd:
                    # 打完一张图时别的任务到点了，先看这张图打通没有
                    pass
                defeated = self.campaign.combat_result.defeated
                cleared = self._open_stage(stage)
                if not cleared and defeated:
                    logger.warning(f'[困难图] {stage} 没打过，换下一套队')
                    level[chapter] += 1
                elif not cleared:
                    # 石油不够等原因没打成，不算这套队打不过
                    if self.run_count:
                        self.config.task_delay(success=False)
                    self.config.task_stop()
            logger.info(f'[困难图] {stage} 已打通')
            if self.config.task_switched():
                self.config.task_stop()
        logger.hr('困难图全部打通', level=1)
        self.config.Scheduler_Enable = False
