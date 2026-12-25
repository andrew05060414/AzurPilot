"""活动困难图：跳过已通关的图，打输换下一套队，没打成不算打输。"""
from types import SimpleNamespace

import pytest

from module.campaign.run import CampaignRun
from module.config.config import TaskEnd
from module.event.campaign_hard import EventHard, parse_slot

FLEETS = """
C:
- 1: [战列 武藏/安土, ~, ~, ~, ~, ~]
- 1: [战列 前卫, ~, ~, ~, ~, ~]
"""


def test_parse_slot():
    assert parse_slot('战列 武藏/安土') == ({'index': 'bb'}, ['武藏', '安土'])
    assert parse_slot('白皮驱逐 威廉·D·波特') == (
        {'index': 'dd', 'rarity': 'common', 'extra': 'can_limit_break'}, ['威廉·D·波特'])


def make_task(monkeypatch, results, cleared=()):
    """results 是每次出击的结果：win、lose 或 skip（没打成）。"""
    task = EventHard.__new__(EventHard)
    cleared, log, results = set(cleared), [], iter(results)

    def stop():
        raise TaskEnd

    task.config = SimpleNamespace(EventHard_Fleets=FLEETS, EventHard_StageFilter='C1 > C2', Campaign_Event='event',
                                  Scheduler_Enable=True, task_switched=lambda: False, task_stop=stop)
    task.campaign = SimpleNamespace(combat_result=SimpleNamespace(defeated=False), combat_result_reset=lambda: None)
    task.run_count = 0
    task.convert_stages = str.lower
    task._open_stage = lambda stage: stage in cleared
    task._open_fleet = lambda: None
    task.hard_fleet_set = lambda fleets: not log.append(fleets[1][0])

    def run(self, name, **kwargs):
        result = next(results)
        log.append(f'{name} {result}')
        self.campaign.combat_result.defeated = result == 'lose'
        if result == 'win':
            cleared.add(name)

    monkeypatch.setattr(CampaignRun, 'run', run)
    return task, log


def test_skip_cleared_and_change_fleet_on_defeat(monkeypatch):
    task, log = make_task(monkeypatch, ['lose', 'win'], cleared=['c1'])
    task.run()
    assert log == ['战列 武藏/安土', 'c2 lose', '战列 前卫', 'c2 win']
    assert task.config.Scheduler_Enable is False


def test_same_fleet_is_reused_in_one_chapter(monkeypatch):
    task, log = make_task(monkeypatch, ['win', 'win'])
    task.run()
    assert log == ['战列 武藏/安土', 'c1 win', 'c2 win']


@pytest.mark.parametrize('results, enable', [(['lose', 'lose'], False), (['skip'], True)])
def test_stop(monkeypatch, results, enable):
    task, _ = make_task(monkeypatch, results)
    with pytest.raises(TaskEnd):
        task.run()
    assert task.config.Scheduler_Enable is enable
