"""管家写操作的唯一入口：按策略判定，free 直接执行，ask 进审批队列，deny 整单拒绝。

运行数据都在 config/steward/：pending.json 审批单，snapshots/ 写前快照，STOP 急停开关；
审计在 log/steward/audit.jsonl。审批渠道通过 :func:`set_approver` 注入（默认不通知）。
"""
import json
import logging
import shutil
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol

from module.steward import Change, ConfigChange, Decision, PendingOperation, TaskChange
from module.steward import policy
from module.steward.audit import AuditLog, change_dict, change_from_dict

logger = logging.getLogger('azurpilot-steward')

ROOT = Path(__file__).resolve().parents[2]
WRITE_EVENTS = {'applied', 'pending'}
STATE_LABELS = {'applied': '批准并执行', 'rejected': '拒绝', 'expired': '过期', 'failed': '执行失败'}
INSTANCE_ACTIONS = {'@instance.start': 'start', '@instance.stop': 'stop'}
KEEP_DECIDED = 200


class Approver(Protocol):
    def submit(self, op: PendingOperation) -> None: ...

    def send_text(self, text: str) -> bool: ...


class SilentApprover:
    """默认审批渠道：不通知，审批单留在队列里等人处理。"""

    def submit(self, op: PendingOperation) -> None:
        pass

    def send_text(self, text: str) -> bool:
        return False


def describe(change: Change) -> str:
    if isinstance(change, ConfigChange):
        return f'{change.path}: {change.old!r} → {change.new!r}'
    if change.task in INSTANCE_ACTIONS:
        return '启动实例' if INSTANCE_ACTIONS[change.task] == 'start' else '停止实例'
    if change.task == '@queue.run':
        return '开始 OK脚本管家队列'
    parts = [f'启用={change.enable}' if change.enable is not None else '',
             f'下次运行={change.next_run}' if change.next_run is not None else '']
    return f"任务 {change.task} {' '.join(part for part in parts if part)}"


def decision_view(change: Change, decision: Decision) -> dict:
    target = change.path if isinstance(change, ConfigChange) else change.task
    return {'target': target, 'tier': decision.tier, 'rule': decision.rule, 'reason': decision.reason}


def at_path(data, path):
    for part in path.split('.'):
        data = data[part]
    return data


def now():
    return datetime.now(timezone.utc)


class Steward:
    """一个根目录下的管家网关；模块级函数委托给默认实例。"""

    def __init__(self, root: Path = ROOT):
        self.directory = Path(root) / 'config/steward'
        self.policy_path = self.directory / 'policy.yaml'
        self.pending_path = self.directory / 'pending.json'
        self.stop_path = self.directory / 'STOP'
        self.snapshots = self.directory / 'snapshots'
        self.audit = AuditLog(Path(root) / 'log/steward/audit.jsonl')
        self.lock = threading.RLock()
        self.approver: Approver = SilentApprover()
        self.azurlane_services: Callable[[], tuple] | None = None

    # ---- 判定与限额 ----
    def decide(self, change: Change) -> Decision:
        return policy.decide(change, self.policy_path)

    def disabled(self) -> bool:
        return self.stop_path.exists()

    def limits(self) -> dict:
        try:
            return policy.load(self.policy_path).limits
        except (OSError, ValueError):
            return dict(policy.DEFAULT_LIMITS)

    # ---- 管家发起的请求 ----
    def submit(self, game: str, instance: str, changes: list[Change], *,
               revision: str | None = None, dry_run: bool = False, actor: str = 'steward') -> dict:
        """管家的一次写请求；返回 state 为 applied/pending/denied/disabled/limited/preview 的字典。"""
        serialized = [change_dict(change) for change in changes]
        if self.disabled():
            self.audit.append('disabled', actor=actor, game=game, instance=instance, changes=serialized)
            return {'state': 'disabled', 'reason': '管家已急停（config/steward/STOP 存在），所有写操作暂停'}
        decisions = [self.decide(change) for change in changes]
        views = [decision_view(change, decision) for change, decision in zip(changes, decisions)]
        denied = [decision.reason for decision in decisions if decision.tier == 'deny']
        if denied:
            self.audit.append('denied', actor=actor, game=game, instance=instance,
                              changes=serialized, decisions=views)
            return {'state': 'denied', 'reasons': denied, 'decisions': views}
        if dry_run:
            result = self.execute(game, instance, changes, revision, dry_run=True)
            return {'state': 'preview', 'decisions': views, 'result': result}
        with self.lock:
            cap = self.limits()['daily_writes']
            if self.audit.count_today(WRITE_EVENTS, actor) >= cap:
                self.audit.append('limited', actor=actor, game=game, instance=instance, changes=serialized)
                return {'state': 'limited', 'reason': f'今日管家写入已达上限 {cap} 次'}
            if any(decision.tier == 'ask' for decision in decisions):
                summary = f"{instance}：{'；'.join(describe(change) for change in changes)}"
                op = self.create_pending(game, summary, changes, instance, actor)
            else:
                try:
                    result = self.execute(game, instance, changes, revision, dry_run=False)
                except Exception as exc:
                    self.audit.append('failed', actor=actor, game=game, instance=instance,
                                      changes=serialized, error=str(exc))
                    raise
                self.audit.append('applied', actor=actor, game=game, instance=instance,
                                  changes=serialized, decisions=views, result=result)
                return {'state': 'applied', 'decisions': views, 'result': result}
        self.notify(op)
        return {'state': 'pending', 'operation_id': op.operation_id, 'expires_at': op.expires_at,
                'summary': op.summary, 'decisions': views}

    # ---- 审批队列 ----
    def load_records(self) -> list[dict]:
        if not self.pending_path.is_file():
            return []
        return json.loads(self.pending_path.read_text(encoding='utf-8'))

    def save_records(self, records: list[dict]):
        pending = [record for record in records if record['state'] == 'pending']
        decided = [record for record in records if record['state'] != 'pending'][-KEEP_DECIDED:]
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.pending_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(pending + decided, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.pending_path)

    def create_pending(self, game, summary, changes, instance='', actor='steward') -> PendingOperation:
        created = now()
        op = PendingOperation(uuid.uuid4().hex, game, summary, list(changes), created.isoformat(),
                              (created + timedelta(hours=self.limits()['pending_hours'])).isoformat(),
                              instance)
        with self.lock:
            records = self.load_records()
            records.append({'operation_id': op.operation_id, 'game': game, 'instance': instance,
                            'summary': summary, 'changes': [change_dict(change) for change in changes],
                            'created_at': op.created_at, 'expires_at': op.expires_at, 'state': 'pending'})
            self.save_records(records)
            self.audit.append('pending', actor=actor, game=game, instance=instance,
                              operation_id=op.operation_id, summary=summary,
                              changes=[change_dict(change) for change in changes])
        return op

    def notify(self, op: PendingOperation):
        try:
            self.approver.submit(op)
        except Exception:
            # 审批渠道故障不影响审批单本身，之后仍可通过 list_pending 处理。
            logger.exception('[Steward] 审批通知发送失败：%s', op.operation_id)

    @staticmethod
    def operation(record: dict) -> PendingOperation:
        return PendingOperation(record['operation_id'], record['game'], record['summary'],
                                [change_from_dict(item) for item in record['changes']],
                                record['created_at'], record['expires_at'], record.get('instance', ''))

    def list_pending(self) -> list[PendingOperation]:
        current = now()
        with self.lock:
            return [self.operation(record) for record in self.load_records()
                    if record['state'] == 'pending'
                    and datetime.fromisoformat(record['expires_at']) > current]

    def decide_pending(self, operation_id: str, approver: str, approve: bool) -> dict:
        """处理一张审批单；已处理过的单子只返回原结论，不重复执行。"""
        with self.lock:
            records = self.load_records()
            record = next((item for item in records if item['operation_id'] == operation_id), None)
            if record is None:
                return {'error': '审批单不存在'}
            if record['state'] != 'pending':
                return {'error': f"该审批单已{STATE_LABELS[record['state']]}，未重复处理"}
            op = self.operation(record)
            audit = {'actor': approver, 'game': op.game, 'instance': op.instance,
                     'operation_id': operation_id, 'changes': record['changes']}
            record.update(decided_at=now().isoformat(), decided_by=approver)
            if datetime.fromisoformat(op.expires_at) <= now():
                record['state'] = 'expired'
                self.save_records(records)
                self.audit.append('expired', **audit)
                return {'error': '审批单已过期，未执行'}
            if not approve:
                record['state'] = 'rejected'
                self.save_records(records)
                self.audit.append('rejected', **audit)
                return {'status': f'已拒绝：{op.summary}'}
            if self.disabled():
                return {'error': '管家已急停（config/steward/STOP 存在），未执行；审批单保留'}
            denied = [decision.reason for decision in map(self.decide, op.changes) if decision.tier == 'deny']
            if denied:
                record['state'] = 'rejected'
                self.save_records(records)
                self.audit.append('rejected', reasons=denied, **audit)
                return {'error': f"策略现已禁止，未执行：{'；'.join(denied)}"}
            try:
                result = self.execute(op.game, op.instance, op.changes, None, dry_run=False)
            except Exception as exc:
                record['state'] = 'failed'
                self.save_records(records)
                message = getattr(exc, 'message', None) or str(exc)
                self.audit.append('failed', error=message, **audit)
                return {'error': f'执行失败：{message}'}
            record['state'] = 'applied'
            self.save_records(records)
            self.audit.append('approved', result=result, **audit)
            return {'status': f'已执行：{op.summary}', 'result': result}

    # ---- 执行 ----
    def execute(self, game, instance, changes, revision, *, dry_run) -> dict:
        if game == 'azurlane':
            return self.execute_azurlane(instance, changes, revision, dry_run)
        if game == 'arknights':
            try:
                from module.steward.maa import execute
            except ImportError as exc:
                raise RuntimeError('明日方舟执行模块（module.steward.maa）尚未安装') from exc
            return execute(changes)
        if game == 'okmanager':
            from module.steward.okmanager import execute
            return execute(changes)
        raise ValueError(f'未知游戏：{game}')

    def execute_azurlane(self, instance, changes, revision, dry_run) -> dict:
        from module.api.protocol import ConfigChange as PatchChange

        if self.azurlane_services is None:
            raise RuntimeError('碧蓝航线服务尚未接入管家网关')
        configs, runtime = self.azurlane_services()
        patch, actions = [], []
        for change in changes:
            if isinstance(change, ConfigChange):
                patch.append(PatchChange(path=change.path, value=change.new, expected=change.old))
            elif change.task in INSTANCE_ACTIONS:
                actions.append(INSTANCE_ACTIONS[change.task])
            else:
                if change.enable is not None:
                    patch.append(PatchChange(path=f'{change.task}.Scheduler.Enable', value=change.enable))
                if change.next_run is not None:
                    patch.append(PatchChange(path=f'{change.task}.Scheduler.NextRun', value=change.next_run))
        result = {'instance': instance}
        if patch:
            before, current = configs.read(instance)
            if not dry_run:
                result['snapshot'] = self.snapshot(configs.path(instance), instance)
            after = configs.patch(instance, revision or current, patch, require_revision=True, dry_run=dry_run)
            result['revision'] = after['revision']
            result['changes'] = [{'path': item.path, 'before': at_path(before, item.path),
                                  'after': at_path(after['values'], item.path)} for item in patch]
        for action in [] if dry_run else actions:
            overview = runtime.start(instance) if action == 'start' else runtime.stop(instance)
            result['instance_status'] = overview['status']
        return result

    def snapshot(self, source: Path, instance: str) -> str:
        self.snapshots.mkdir(parents=True, exist_ok=True)
        target = self.snapshots / f"{instance}-{now().strftime('%Y%m%dT%H%M%S%fZ')}.json"
        shutil.copy2(source, target)
        return str(target)


STEWARD = Steward()


def set_approver(approver: Approver) -> None:
    STEWARD.approver = approver


def submit_pending(game: str, summary: str, changes: list[Change]) -> PendingOperation:
    """直接提交审批单（MAA 用）：持久化并通知审批渠道。"""
    op = STEWARD.create_pending(game, summary, changes)
    STEWARD.notify(op)
    return op


def apply_pending(operation_id: str, approver: str) -> dict:
    return STEWARD.decide_pending(operation_id, approver, approve=True)


def reject_pending(operation_id: str, approver: str) -> dict:
    return STEWARD.decide_pending(operation_id, approver, approve=False)


def list_pending() -> list[PendingOperation]:
    return STEWARD.list_pending()
