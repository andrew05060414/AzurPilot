"""装备自动强化：逐艘检查编队舰船身上的装备，按 1 级为单位强化到目标等级。

花费都在点击前核对，任何一项读不清就跳过这件装备：
- 物资：当前物资减去本次花费不能低于 EquipEnhance_CoinReserve。
- 材料：每一格都要读到「拥有/需要」且够用。
- 金色部件：游戏要求逐格点「+」确认，只有打开 EquipEnhance_UseGoldParts 才会点。
"""
import re

import cv2
import numpy as np

from module.base.button import Button, ButtonGrid
from module.base.timer import Timer
from module.campaign.campaign_status import CampaignStatus
from module.equipment.assets import (EQUIP_ENHANCE_CHECK, EQUIP_ENHANCE_START, EQUIPMENT_OPEN,
                                     FLEET_DETAIL_ENTER_FLAGSHIP, UPGRADE_ENTER, UPGRADE_QUIT)
from module.equipment.equipment_change import EQUIP_INFO_BAR, EQUIPMENT_GRID
from module.equipment.fleet_equipment import FleetEquipment
from module.logger import logger
from module.ocr.ocr import Digit, DigitCounter

# 强化页顶部一排是当前舰船的装备，空槽不占位置
ENHANCE_EQUIPMENTS = ButtonGrid(
    origin=(345, 87), delta=(122.75, 0), button_shape=(105, 105), grid_shape=(5, 1), name='ENHANCE_EQUIPMENTS')
# 选中的装备大图，切换装备时用来等画面稳定
ENHANCE_EQUIPMENT_ICON = Button(
    area=(350, 285, 450, 385), color=(), button=(350, 285, 450, 385), name='ENHANCE_EQUIPMENT_ICON')
ENHANCE_MATERIALS = ButtonGrid(
    origin=(366, 522), delta=(116, 0), button_shape=(84, 84), grid_shape=(5, 1), name='ENHANCE_MATERIALS')
# 金色部件右上角的白色「+」，确认后消失
ENHANCE_MATERIAL_PLUS = ButtonGrid(
    origin=(436, 525), delta=(116, 0), button_shape=(5, 14), grid_shape=(5, 1), name='ENHANCE_MATERIAL_PLUS')
ENHANCE_MATERIAL_COUNT = ButtonGrid(
    origin=(368, 583), delta=(116, 0), button_shape=(80, 21), grid_shape=(5, 1), name='ENHANCE_MATERIAL_COUNT')
OCR_ENHANCE_LEVEL = Digit(
    Button(area=(349, 347, 384, 365), color=(), button=(349, 347, 384, 365), name='OCR_ENHANCE_LEVEL'),
    letter=(255, 255, 255), threshold=160)
OCR_ENHANCE_COST = Digit(
    Button(area=(824, 643, 892, 669), color=(), button=(824, 643, 892, 669), name='OCR_ENHANCE_COST'),
    letter=(255, 255, 255), threshold=128)

MAX_LEVEL = 13


class EquipEnhance(FleetEquipment, CampaignStatus):
    """编队装备强化。"""
    coin = 0
    upgraded = 0

    def materials_occupied(self):
        """有材料的格子序号；空格子只有很淡的叉线。"""
        return [index for index, button in enumerate(ENHANCE_MATERIALS.buttons)
                if np.std(self.image_crop(button, copy=False)) > 20]

    def materials_unconfirmed(self):
        """还带「+」、需要逐格确认的金色部件序号。"""
        return [index for index, button in enumerate(ENHANCE_MATERIAL_PLUS.buttons)
                if self.image_crop(button, copy=False).min(axis=2).max(axis=1).min() > 200]

    def materials_enough(self):
        """每格材料都读到「拥有/需要」且够用；读不出（不够时数字是红色）算不够。"""
        occupied = self.materials_occupied()
        for index in occupied:
            ocr = DigitCounter(ENHANCE_MATERIAL_COUNT.buttons[index], letter=(255, 255, 255), threshold=160,
                               name=f'OCR_ENHANCE_MATERIAL_{index}')
            current, _, total = ocr.ocr(self.device.image)
            if total <= 0 or current < total:
                return False
        return bool(occupied)

    def enhance_block_reason(self, level, cost):
        """当前选中的装备为什么不能再强化一级；可以强化时返回空字符串。

        Args:
            level (int): 识别到的强化等级。
            cost (int): 识别到的物资花费。

        Pages:
            in: EQUIP_ENHANCE_CHECK
        """
        if level > MAX_LEVEL:
            return f'等级读成 +{level}，读不清'
        if level >= self.config.EquipEnhance_TargetLevel:
            return f'已到 +{level}'
        if not self.match_template_color(EQUIP_ENHANCE_START, offset=(5, 5)):
            return f'+{level} 已是该装备上限'
        if cost <= 0:
            return '读不出物资花费'
        if self.coin - cost < self.config.EquipEnhance_CoinReserve:
            return f'物资 {self.coin} 减去 {cost} 会低于底线 {self.config.EquipEnhance_CoinReserve}'
        if self.materials_unconfirmed() and not self.config.EquipEnhance_UseGoldParts:
            return '需要金色部件，未开启使用金色部件'
        if not self.materials_enough():
            return '强化材料不够'
        return ''

    def enhance_confirm_gold_parts(self):
        """逐格点掉金色部件上的「+」。

        Returns:
            bool: 全部确认返回 True。

        Pages:
            in: EQUIP_ENHANCE_CHECK
            out: EQUIP_ENHANCE_CHECK
        """
        interval = Timer(1)
        for _ in self.loop(timeout=10):
            remain = self.materials_unconfirmed()
            if not remain:
                return True
            if interval.reached():
                self.device.click(ENHANCE_MATERIALS.buttons[remain[0]])
                interval.reset()
        return False

    def enhance_once(self):
        """点一次强化并关掉完成页。

        Returns:
            bool: 出现过完成页返回 True；超时返回 False。

        Pages:
            in: EQUIP_ENHANCE_CHECK
            out: EQUIP_ENHANCE_CHECK
        """
        finished = False
        self.interval_clear([EQUIP_ENHANCE_START, EQUIP_ENHANCE_CHECK])
        for _ in self.loop(timeout=15):
            if self.appear(EQUIP_ENHANCE_CHECK, offset=(5, 5)):
                if finished:
                    return True
                if self.appear_then_click(EQUIP_ENHANCE_START, offset=(5, 5), interval=6):
                    continue
            else:
                # 完成页盖住强化页，点左侧空白处关闭
                finished = True
                if self.is_interval_reached(EQUIP_ENHANCE_CHECK):
                    self.device.click(UPGRADE_QUIT)
        return False

    def is_interval_reached(self, button, interval=2):
        """按钮上次计时后是否已过 interval 秒，到时顺带重新计时。"""
        timer = self.get_interval_timer(button, interval=interval)
        if timer.reached():
            timer.reset()
            return True
        return False

    def enhance_equipment(self):
        """把当前选中的装备强化到目标等级或不能再强化为止。

        Pages:
            in: EQUIP_ENHANCE_CHECK
            out: EQUIP_ENHANCE_CHECK
        """
        while self.upgraded < self.config.EquipEnhance_MaxUpgrades:
            level = OCR_ENHANCE_LEVEL.ocr(self.device.image)
            cost = OCR_ENHANCE_COST.ocr(self.device.image)
            reason = self.enhance_block_reason(level, cost)
            if reason:
                logger.info(f'[装备-强化] 停止: {reason}')
                return
            if not self.enhance_confirm_gold_parts() or not self.enhance_once():
                logger.warning('[装备-强化] 强化没有完成，跳过这件装备')
                return
            self.wait_until_stable(ENHANCE_EQUIPMENT_ICON)
            after = OCR_ENHANCE_LEVEL.ocr(self.device.image)
            if after != level + 1:
                logger.warning(f'[装备-强化] 强化后等级从 +{level} 变为 +{after}，与预期不符，跳过这件装备')
                return
            self.coin -= cost
            self.upgraded += 1
            self.device.click_record_clear()
            logger.info(f'[装备-强化] +{level} -> +{after}，花费物资 {cost}，剩余约 {self.coin}')

    def enhance_ship(self):
        """强化当前舰船身上的装备。

        Pages:
            in: 舰船详情, EQUIPMENT_OPEN
            out: 舰船详情, EQUIPMENT_OPEN
        """
        # 空槽位边缘响应约为 0.4，有装备时在 40 以上
        occupied = [index for index, button in enumerate(EQUIPMENT_GRID.buttons)
                    if self.image_edge(button) > 10]
        if not occupied:
            logger.info('[装备-强化] 这艘船没有装备')
            return
        self.coin = self.get_coin()
        self.ui_click(appear_button=EQUIPMENT_OPEN, click_button=EQUIP_INFO_BAR[(occupied[0], 0)],
                      check_button=UPGRADE_ENTER)
        self.ui_click(click_button=UPGRADE_ENTER, check_button=EQUIP_ENHANCE_CHECK, skip_first_screenshot=True)
        for index in range(len(occupied)):
            self.device.click(ENHANCE_EQUIPMENTS.buttons[index])
            self.device.sleep(0.3)
            self.wait_until_stable(ENHANCE_EQUIPMENT_ICON)
            logger.attr('[装备-强化] 装备', index + 1)
            self.enhance_equipment()
        self.ui_click(click_button=UPGRADE_QUIT, check_button=EQUIPMENT_OPEN, appear_button=EQUIP_ENHANCE_CHECK,
                      skip_first_screenshot=True)

    def image_edge(self, button):
        """区域的平均边缘响应。"""
        return np.mean(np.abs(cv2.Sobel(self.image_crop(button, copy=False), 3, 1, 1)))

    def enhance_fleet(self, fleet):
        """强化一支编队。

        Pages:
            in: Any
            out: page_fleet
        """
        logger.hr(f'[装备-强化] 编队 {fleet}', level=1)
        self.fleet_enter(fleet)
        self.fleet_enter_ship(FLEET_DETAIL_ENTER_FLAGSHIP)
        self.equip_side_navbar_ensure(bottom=1)
        for _ in range(6):
            self.enhance_ship()
            if self.upgraded >= self.config.EquipEnhance_MaxUpgrades or not self.ship_view_next():
                break
        self.fleet_back()

    def run(self):
        """按配置强化编队装备。

        Pages:
            in: Any
            out: page_main
        """
        self.upgraded = 0
        fleets = [int(index) for index in re.findall(r'[1-6]', str(self.config.EquipEnhance_FleetIndex))]
        for fleet in fleets:
            self.enhance_fleet(fleet)
            if self.upgraded >= self.config.EquipEnhance_MaxUpgrades:
                logger.info(f'[装备-强化] 已强化 {self.upgraded} 次，达到单次上限')
                break
        logger.info(f'[装备-强化] 本次共强化 {self.upgraded} 次')
        self.ui_goto_main()
        self.config.task_delay(server_update=True)
