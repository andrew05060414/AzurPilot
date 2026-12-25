"""管家操作的审计日志（log/steward/audit.jsonl）与密钥脱敏。"""
import fnmatch
import json
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from module.steward import Change, ConfigChange, TaskChange

#: 任何对外展示（审计、管家端 get_config）都要遮住的配置路径
SECRET_PATTERNS = ('*.LlmApiKey', '*.LlmApiBase', '*OnePush*', '*RemoteSSH*', '*.Remote*Command',
                   '*Password*', '*Token*', '*Secret*')
MASK = '***'


def is_secret(path: str) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in SECRET_PATTERNS)


def redact_values(values, prefix: str = ''):
    """返回遮住密钥字段后的副本；prefix 是 values 所在的配置路径。"""
    if prefix and is_secret(prefix):
        return MASK if values not in (None, '') else values
    if isinstance(values, dict):
        return {key: redact_values(value, f'{prefix}.{key}' if prefix else key)
                for key, value in values.items()}
    return values


def change_dict(change: Change) -> dict:
    """序列化一项修改，审批单持久化与审计共用。"""
    return {'kind': 'config' if isinstance(change, ConfigChange) else 'task', **asdict(change)}


def change_from_dict(data: dict) -> Change:
    data = dict(data)
    kind = data.pop('kind')
    return ConfigChange(**data) if kind == 'config' else TaskChange(**data)


def redact_change(data: dict) -> dict:
    if data['kind'] == 'config' and is_secret(data['path']):
        return {**data, 'old': MASK, 'new': MASK}
    return data


class AuditLog:
    """追加写入的 JSONL；每行一个事件，时间为 UTC。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def append(self, event: str, **fields):
        if 'changes' in fields:
            fields['changes'] = [redact_change(item) for item in fields['changes']]
        record = {'ts': datetime.now(timezone.utc).isoformat(), 'event': event, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open('a', encoding='utf-8') as file:
                file.write(line + '\n')
        return record

    def records(self) -> list[dict]:
        """全部事件，旧的在前；写坏的行跳过。"""
        if not self.path.is_file():
            return []
        records = []
        with self.lock, self.path.open(encoding='utf-8') as file:
            for line in file:
                try:
                    record = json.loads(line)
                    datetime.fromisoformat(record['ts'])
                except (ValueError, KeyError):
                    continue
                records.append(record)
        return records

    def count_today(self, events: set[str], actor: str) -> int:
        """统计本地今天某个发起者的指定事件数，用于每日写入上限。"""
        today = datetime.now().astimezone().date()
        return sum(record.get('event') in events and record.get('actor') == actor
                   and datetime.fromisoformat(record['ts']).astimezone().date() == today
                   for record in self.records())
