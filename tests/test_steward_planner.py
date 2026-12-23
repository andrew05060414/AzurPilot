"""规划循环：固定的规划结果经真实网关落到临时实例，产出日报。"""
from datetime import datetime

import pytest

from module.steward.planner import AzurLaneGame, parse_plan
from tests.test_steward_guardrails import INSTANCE, steward  # noqa: F401

GOAL = '这周活动 PT 刷满，物资别低于 5 万'


class FixedPlanner:
    def __init__(self, actions):
        self.actions = actions

    def plan(self, request):
        self.request = request
        return {'summary': '物资充足，继续刷 PT', 'actions': self.actions}


class Game(AzurLaneGame):
    """临时实例没有调度进程，状态用固定值，读写配置仍走真实服务。"""

    def request(self):
        return {'now': '2026-12-22 21:00',
                'state': {'resources': {'Coin': {'label': '物资', 'value': 80444}}}, 'tasks': [], 'settings': []}


def test_cycle_applies_asks_and_refuses_by_policy(steward):  # noqa: F811
    loop = steward.tools.loop
    loop.set_goals(goals=[GOAL], instance=INSTANCE)
    planner = FixedPlanner([
        {'path': 'EventGeneral.TaskBalancer.CoinLimit', 'value': 50000, 'reason': '物资底线'},
        {'task': 'EquipEnhance', 'enabled': True, 'reason': '强化装备'},
        {'path': 'ShopFrequent.GeneralShop.UseGems', 'value': True, 'reason': '补物资'},
    ])
    result = loop.run(planner, Game(steward.tools, INSTANCE))

    assert planner.request['goals'] == [GOAL]
    assert [item['status'] for item in result['actions']] == ['success', 'pending', 'rejected']
    data, _ = steward.tools.configs.read(INSTANCE)
    assert data['EventGeneral']['TaskBalancer']['CoinLimit'] == 50000
    assert data['ShopFrequent']['GeneralShop']['UseGems'] is False
    for text in (GOAL, '物资 80444', '已执行', '等你批准', '没执行'):
        assert text in result['report']


def test_dry_run_and_stop_switch_write_nothing(steward):  # noqa: F811
    loop = steward.tools.loop
    loop.set_goals(goals=[GOAL], instance=INSTANCE)
    planner = FixedPlanner([{'path': 'EventGeneral.TaskBalancer.CoinLimit', 'value': 50000, 'reason': ''}])
    assert loop.run(planner, Game(steward.tools, INSTANCE), dry_run=True)['actions'][0]['status'] == 'preview'
    steward.stop_path.touch()
    with pytest.raises(RuntimeError, match='急停'):
        loop.run(planner, Game(steward.tools, INSTANCE))
    data, _ = steward.tools.configs.read(INSTANCE)
    assert data['EventGeneral']['TaskBalancer']['CoinLimit'] == 10000


@pytest.mark.parametrize('plan_only, limit', [(True, 10000), (False, 50000)])
def test_scheduled_run_writes_only_after_plan_only_is_turned_off(steward, monkeypatch, plan_only, limit):  # noqa: F811
    loop = steward.tools.loop
    loop.set_goals(goals=[GOAL], instance=INSTANCE, **({} if plan_only else {'plan_only': False}))
    planner = FixedPlanner([{'path': 'EventGeneral.TaskBalancer.CoinLimit', 'value': 50000, 'reason': ''}])
    monkeypatch.setattr(AzurLaneGame, 'request', Game.request)
    monkeypatch.setattr(AzurLaneGame, 'planner', lambda self: planner)
    loop.run_scheduled()
    assert len(list(loop.reports.glob('*.md'))) == 1
    data, _ = steward.tools.configs.read(INSTANCE)
    assert data['EventGeneral']['TaskBalancer']['CoinLimit'] == limit


def test_schedule_fires_once_per_slot_and_only_when_enabled(steward):  # noqa: F811
    loop = steward.tools.loop
    before, after = datetime(2026, 12, 22, 20, 59, 30), datetime(2026, 12, 22, 21, 0, 30)
    loop.set_goals(goals=[GOAL], run_at=['21:00'])
    assert not loop.due(after, before)
    loop.set_goals(enabled=True)
    assert loop.due(after, before)
    assert not loop.due(datetime(2026, 12, 22, 21, 1, 30), after)


def test_plan_is_read_from_fenced_model_output():
    assert parse_plan('```json\n{"summary": "好", "actions": []}\n```') == {'summary': '好', 'actions': []}
    with pytest.raises(ValueError):
        parse_plan('我觉得不用改')
