"""管家接 OK脚本管家：开始队列走网关并只启动一次；状态只读其 state.json 与日志。"""
import json
import shutil
from datetime import datetime

import pytest

from module.api.config_service import ROOT
from module.steward import TaskChange
from module.steward import okmanager
from module.steward.gate import Steward


def write_manager(root, queued, azurpilot_dir=None):
    scripts = {
        'maa': {'QueueTask': '' if 'maa' in queued else None, 'LocalDirectory': r'D:\MAA'},
        'azurpilot': {'QueueTask': '' if 'azurpilot' in queued else None,
                      'LocalDirectory': str(azurpilot_dir or r'D:\elsewhere')},
    }
    state = {'Scripts': scripts, 'AddedProjectIds': ['maa', 'azurpilot'],
             'Scheduling': {'Times': [{'TimeOfDay': '04:00'}]}, 'LastCompletedQueueLogicalDate': '2026-12-20'}
    root.mkdir(parents=True, exist_ok=True)
    (root / 'state.json').write_text(json.dumps(state), encoding='utf-8-sig')
    logs = root / 'logs'
    logs.mkdir(exist_ok=True)
    day = datetime.now().strftime('%Y%m%d')
    (logs / f'system-{day}.log').write_text('[04:00:00] [系统] 队列开始\n[04:30:00] [系统] 队列完成\n',
                                            encoding='utf-8-sig')


@pytest.fixture
def gate(tmp_path, monkeypatch):
    (tmp_path / 'config/steward').mkdir(parents=True)
    shutil.copyfile(ROOT / 'config/steward/policy.yaml', tmp_path / 'config/steward/policy.yaml')
    manager = tmp_path / 'OK-Manager'
    monkeypatch.setattr(okmanager, 'ROOT', manager)
    launched = []
    monkeypatch.setattr(okmanager, 'launch', launched.append)
    return Steward(tmp_path), manager, launched


def run_queue(steward):
    return steward.submit('okmanager', 'okmanager', [TaskChange('okmanager', '@queue.run', True, None)])


def test_run_queue_passes_gate_and_starts_manager_once(gate):
    steward, manager, launched = gate
    write_manager(manager, queued={'maa'})

    result = run_queue(steward)

    assert result['state'] == 'applied'
    assert result['result']['queued_projects'] == ['maa']
    assert launched == [manager]
    record = json.loads((steward.audit.path).read_text(encoding='utf-8').splitlines()[-1])
    assert record['event'] == 'applied' and record['game'] == 'okmanager'


def test_empty_queue_fails_without_starting_and_stop_switch_blocks(gate):
    steward, manager, launched = gate
    write_manager(manager, queued=set())
    with pytest.raises(RuntimeError, match='队列是空的'):
        run_queue(steward)

    write_manager(manager, queued={'maa'})
    steward.stop_path.write_text('', encoding='utf-8')
    assert run_queue(steward)['state'] == 'disabled'
    assert launched == []


def test_status_reports_queue_and_flags_this_azurpilot(gate):
    _, manager, _ = gate
    write_manager(manager, queued={'maa', 'azurpilot'}, azurpilot_dir=okmanager.AZURPILOT_ROOT)

    status = okmanager.status(running=True)

    assert [(p['id'], p['queued'], p['is_azurpilot']) for p in status['projects']] == [
        ('maa', True, False), ('azurpilot', True, True)]
    assert status['scheduled_times'] == 1
    assert status['recent_logs']['system'][-1].endswith('队列完成')
    assert okmanager.queued_azurpilot() == ['azurpilot']
