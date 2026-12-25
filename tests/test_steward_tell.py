"""一句话管家：固定的模型回答经真实网关落到临时实例，再整句撤回。"""
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from module.steward.planner import AzurLaneGame
from module.steward.tell import routes
from tests.test_steward_guardrails import INSTANCE, steward  # noqa: F401
from tests.test_steward_planner import Game

LIMIT = 'EventGeneral.TaskBalancer.CoinLimit'


class Model:
    def __init__(self, *actions, **plan):
        self.answer = {'say': '好', 'actions': list(actions), **plan}

    def plan(self, request, prompt, image, **options):
        self.request, self.image = request, image
        return self.answer


@pytest.fixture
def teller(steward, monkeypatch):  # noqa: F811
    monkeypatch.setattr(AzurLaneGame, 'request', lambda self, everything: Game.request(self))
    monkeypatch.setattr(steward.tools, 'screenshot', lambda instance: ('data:image/jpeg;base64,AA', '20:50'))
    steward.tools.loop.set_goals(goals=['刷满活动 PT'], instance=INSTANCE)
    return steward.tools.teller


def read(teller, path):
    task, group, name = path.split('.')
    return teller.tools.configs.read(INSTANCE)[0][task][group][name]


def test_tell_follows_policy_and_undo_restores_the_whole_sentence(teller):
    model = Model({'path': LIMIT, 'value': 50000}, {'task': 'Commission', 'next_run': '2030-01-01 08:00:00'},
                  {'task': 'EquipEnhance', 'enabled': True}, {'path': 'ShopFrequent.GeneralShop.UseGems', 'value': True},
                  goals=['刷满活动 PT', '物资别低于 5 万'])
    before = read(teller, 'Commission.Scheduler.NextRun')
    result = teller.tell('物资以后都别低于 5 万，委托明早再跑', planner=model)

    assert model.request['said'].startswith('物资') and model.request['screen_at'] == '20:50' and model.image
    assert [item['status'] for item in result['actions']] == ['success', 'success', 'pending', 'rejected']
    assert read(teller, LIMIT) == 50000 and str(read(teller, 'Commission.Scheduler.NextRun')).startswith('2030')
    assert teller.loop.goals().goals == ['刷满活动 PT', '物资别低于 5 万']

    operation = teller.steward.list_pending()[0].operation_id
    assert 'result' in teller.steward.decide_pending(operation, 'andrew', approve=True)
    assert read(teller, 'EquipEnhance.Scheduler.Enable') is True

    assert teller.undo()['skipped'] == []
    assert read(teller, LIMIT) == 10000 and read(teller, 'Commission.Scheduler.NextRun') == before
    assert read(teller, 'EquipEnhance.Scheduler.Enable') is False
    assert teller.loop.goals().goals == ['刷满活动 PT']
    with pytest.raises(RuntimeError, match='没有可以撤回'):
        teller.undo()


def test_undo_goes_back_one_sentence_at_a_time_and_keeps_later_edits(teller):
    teller.tell('留 5 万', planner=Model({'path': LIMIT, 'value': 50000}))
    teller.tell('留 8 万', planner=Model({'path': LIMIT, 'value': 80000}))
    teller.tell('现在什么情况', planner=Model())
    teller.undo()
    assert read(teller, LIMIT) == 50000
    teller.steward.submit('azurlane', INSTANCE, [_change(teller, 60000)])
    undone = teller.undo()
    assert undone['skipped'] == [LIMIT] and '·' in undone['text'] and LIMIT not in undone['text']
    assert read(teller, LIMIT) == 60000


def test_stop_is_previewed_only_and_undo_skips_an_instance_already_restarted(teller, monkeypatch):
    calls, status = [], {'status': 'running'}
    runtime = teller.tools.services()[1]

    def switch(name, new):
        def act(instance):
            calls.append(name)
            status['status'] = new
            return dict(status)
        return act

    monkeypatch.setattr(runtime, 'overview', lambda instance: dict(status), raising=False)
    monkeypatch.setattr(runtime, 'stop', switch('stop', 'stopped'), raising=False)
    monkeypatch.setattr(runtime, 'start', switch('start', 'running'), raising=False)
    stop = Model({'task': '@instance.stop'})

    teller.tell('停掉挂机', dry_run=True, planner=stop)
    assert calls == []
    teller.tell('停掉挂机', planner=stop)
    assert teller.undo()['restored'] == ['@instance.start'] and calls == ['stop', 'start']
    teller.tell('停掉挂机', planner=stop)
    status['status'] = 'running'
    assert teller.undo()['restored'] == [] and calls == ['stop', 'start', 'stop']


def _change(teller, value):
    from module.steward import ConfigChange
    return ConfigChange('azurlane', LIMIT, read(teller, LIMIT), value)


def test_http_entry_is_local_only(teller):
    async def get_tools():
        return teller.tools

    app = Starlette(routes=routes(get_tools))
    local = TestClient(app, base_url='http://127.0.0.1:25548', client=('127.0.0.1', 5000))
    assert local.get('/steward/pending').json() == {'pending': []}
    assert local.post('/steward/undo').status_code == 409
    remote = TestClient(app, base_url='http://127.0.0.1:25548', client=('100.64.0.9', 5000))
    assert remote.get('/steward/pending').status_code == 403
