"""按 config/steward/policy.yaml 判定管家的每一项修改。

判定只来自策略文件，不看提示词：规则自上而下首个命中生效，key/task 用 fnmatch 匹配，
未列出的一律按 ``default``（只能是 deny 或 ask）处理；文件缺失或格式错误时全部拒绝。
"""
import fnmatch
import threading
from dataclasses import dataclass
from pathlib import Path

import yaml

from module.steward import Change, ConfigChange, Decision, TaskChange, Tier

ROOT = Path(__file__).resolve().parents[2]
POLICY_PATH = ROOT / 'config/steward/policy.yaml'
TIERS = ('free', 'ask', 'deny')
TIER_LABELS = {'free': '直接执行', 'ask': '需要人工批准', 'deny': '禁止'}
SCHEDULER_ARGS = ('Enable', 'NextRun')
DEFAULT_LIMITS = {'daily_writes': 50, 'pending_hours': 24}


class PolicyError(ValueError):
    """策略文件内容不合法。"""


@dataclass(frozen=True)
class Rule:
    game: str
    kind: str
    pattern: str
    tier: Tier
    bounds: tuple[float | None, float | None] | None = None
    reason: str = ''

    @property
    def label(self):
        return f'{self.game} {self.kind}={self.pattern}'


@dataclass(frozen=True)
class Policy:
    default: Tier
    rules: tuple[Rule, ...]
    limits: dict

    @classmethod
    def parse(cls, data):
        """把 YAML 解析结果转成规则表；任何不合法的条目都让整份策略失效。"""
        if not isinstance(data, dict) or data.get('version') != 1:
            raise PolicyError('需要 version: 1')
        default = data.get('default', 'deny')
        if default not in ('deny', 'ask'):
            raise PolicyError('default 只能是 deny 或 ask')
        rules = []
        for index, item in enumerate(data.get('rules') or []):
            if not isinstance(item, dict) or item.get('tier') not in TIERS or not item.get('game'):
                raise PolicyError(f'第 {index + 1} 条规则缺少 game 或 tier 不合法')
            kinds = [kind for kind in ('key', 'task') if kind in item]
            if len(kinds) != 1 or not isinstance(item[kinds[0]], str):
                raise PolicyError(f'第 {index + 1} 条规则必须且只能有 key 或 task 之一')
            bounds = item.get('bounds')
            if bounds is not None:
                if not isinstance(bounds, dict) or not set(bounds) <= {'min', 'max'}:
                    raise PolicyError(f'第 {index + 1} 条规则的 bounds 只能含 min/max')
                bounds = (bounds.get('min'), bounds.get('max'))
            rules.append(Rule(str(item['game']), kinds[0], item[kinds[0]], item['tier'],
                              bounds, str(item.get('reason') or '')))
        limits = {**DEFAULT_LIMITS, **(data.get('limits') or {})}
        return cls(default, tuple(rules), limits)

    def decide(self, change: Change) -> Decision:
        """判定一项修改；Scheduler.Enable/NextRun 的配置修改按任务排期规则判定。"""
        if isinstance(change, ConfigChange):
            task, _, arg = change.path.partition('.Scheduler.')
            if arg in SCHEDULER_ARGS and '.' not in task:
                change = TaskChange(change.game, task,
                                    change.new if arg == 'Enable' else None,
                                    change.new if arg == 'NextRun' else None)
        if isinstance(change, TaskChange):
            kind, target, describe = 'task', change.task, f'任务 {change.task}'
        else:
            kind, target, describe = 'key', change.path, change.path
        for rule in self.rules:
            if rule.game != change.game or rule.kind != kind or not fnmatch.fnmatchcase(target, rule.pattern):
                continue
            if rule.bounds and isinstance(change, ConfigChange) and not within(change.new, rule.bounds):
                low, high = rule.bounds
                return Decision('deny', rule.label,
                                f'{describe} 的新值 {change.new!r} 超出允许范围 [{low}, {high}]')
            reason = f'{describe}：{rule.reason}' if rule.reason else f'{describe} {TIER_LABELS[rule.tier]}'
            return Decision(rule.tier, rule.label, reason)
        return Decision(self.default, None, f'{describe} 不在策略清单内，默认{TIER_LABELS[self.default]}')


def within(value, bounds):
    """数值是否落在闭区间内；布尔值和非数字都不算。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    low, high = bounds
    return (low is None or value >= low) and (high is None or value <= high)


_cache_lock = threading.Lock()
_cache: dict[Path, tuple[int, Policy]] = {}


def load(path: Path = POLICY_PATH) -> Policy:
    """读取策略文件；按修改时间缓存，改文件后无需重启即生效。"""
    path = Path(path)
    mtime = path.stat().st_mtime_ns
    with _cache_lock:
        cached = _cache.get(path)
        if cached and cached[0] == mtime:
            return cached[1]
    policy = Policy.parse(yaml.safe_load(path.read_text(encoding='utf-8')))
    with _cache_lock:
        _cache[path] = (mtime, policy)
    return policy


def decide(change: Change, path: Path = POLICY_PATH) -> Decision:
    """判定一项修改；策略文件读不到或不合法时拒绝。"""
    try:
        policy = load(path)
    except (OSError, PolicyError, yaml.YAMLError) as exc:
        return Decision('deny', None, f'策略文件不可用，一律拒绝：{exc}')
    return policy.decide(change)
