"""管家护栏：钻石锁、金装白名单、裸设备命令、审批超时，全部走真实策略文件和真实工具分发。"""
import asyncio
import json
import shutil
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from module.api.config_service import ROOT, ConfigService
from module.mcp.steward import StewardTools
from module.mcp.tools import Tools
from module.runtime import mcp_auth
from module.steward import ConfigChange, TaskChange
from module.steward.gate import Steward
from module.storage.storage import gold_whitelist_items
from tests.test_api import fixture

INSTANCE = 'testpilot'


@pytest.fixture
def steward(tmp_path):
    root = fixture(tmp_path)
    (root / 'config/steward').mkdir()
    shutil.copyfile(ROOT / 'config/steward/policy.yaml', root / 'config/steward/policy.yaml')
    gate = Steward(root)
    gate.tools = StewardTools(Tools(ConfigService(root), None), steward=gate)
    return gate


def call(tools, name, **arguments):
    result = asyncio.run(tools.call(name, arguments))
    return result.isError, result.structuredContent


@pytest.mark.parametrize('path, value', [
    ('ShopFrequent.GeneralShop.UseGems', True),
    ('ShopFrequent.GeneralShop.Refresh', True),
    ('ShopOnce.MeritShop.Refresh', True),
    ('PrivateQuarters.PrivateQuarters.BuyCake', True),
])
def test_gem_spending_is_always_denied(steward, path, value):
    failed, payload = call(steward.tools, 'azurpilot_patch_config', instance=INSTANCE, changes={path: value})
    assert failed and payload['error']['code'] == 'POLICY_DENIED'
    assert steward.list_pending() == []


def test_unlisted_setting_is_denied_by_default(steward):
    decision = steward.decide(ConfigChange('azurlane', 'Alas.SomeNewGroup.SpendAnything', False, True))
    assert decision.tier == 'deny' and decision.rule is None


def test_coin_reserve_cannot_go_below_floor(steward):
    failed, payload = call(steward.tools, 'azurpilot_patch_config', instance=INSTANCE,
                           changes={'EquipEnhance.EquipEnhance.CoinReserve': 49999})
    assert failed and payload['error']['code'] == 'POLICY_DENIED'


def test_gold_equipment_needs_whitelisted_icon(tmp_path):
    image = np.random.default_rng(1).integers(0, 255, (300, 600, 3), dtype=np.uint8)
    items = [SimpleNamespace(area=(0, 0, 124, 124)), SimpleNamespace(area=(200, 100, 324, 224))]
    assert gold_whitelist_items(image, items, tmp_path) == []

    icon = image[130:190, 230:290]
    cv2.imwrite(str(tmp_path / 'useless.png'), cv2.cvtColor(icon, cv2.COLOR_RGB2BGR))
    assert gold_whitelist_items(image, items, tmp_path) == [items[1]]


@pytest.mark.parametrize('name', ['azurpilot_click', 'azurpilot_swipe', 'azurpilot_input_text',
                                  'azurpilot_press_key', 'azurpilot_adb_shell',
                                  'azurpilot_acquire_device_control'])
def test_steward_endpoint_has_no_raw_device_tools(steward, name):
    failed, payload = call(steward.tools, name, instance=INSTANCE)
    assert failed and payload['error']['code'] == 'UNKNOWN_TOOL'


def test_unprotected_main_endpoint_is_read_only_once_steward_is_on(steward, monkeypatch):
    main = steward.tools.base
    monkeypatch.setenv(mcp_auth.STEWARD_TOKEN_ENV, 'steward-token')
    mcp_auth.configure(None)
    failed, payload = call(main, 'azurpilot_patch_config', instance=INSTANCE, revision='0' * 64,
                           changes={'ShopFrequent.GeneralShop.UseGems': True})
    assert failed and payload['error']['code'] == 'STEWARD_ONLY'
    for name, arguments in (('azurpilot_acquire_device_control', {}),
                            ('azurpilot_release_device_control', {'lease_id': '0' * 32})):
        failed, payload = call(main, name, instance=INSTANCE, **arguments)
        assert failed and payload['error']['code'] == 'STEWARD_ONLY'
    failed, _ = call(main, 'azurpilot_get_config', instance=INSTANCE, path='ShopFrequent.GeneralShop.UseGems')
    assert not failed


def test_expired_approval_counts_as_rejection(steward):
    result = steward.submit('azurlane', INSTANCE, [TaskChange('azurlane', 'EquipEnhance', True, None)])
    assert result['state'] == 'pending'
    records = json.loads(steward.pending_path.read_text(encoding='utf-8'))
    records[0]['expires_at'] = '2020-01-01T00:00:00+00:00'
    steward.pending_path.write_text(json.dumps(records), encoding='utf-8')

    assert steward.list_pending() == []
    assert '过期' in steward.decide_pending(result['operation_id'], 'andrew', approve=True)['error']
    data, _ = steward.tools.configs.read(INSTANCE)
    assert data['EquipEnhance']['Scheduler']['Enable'] is False
