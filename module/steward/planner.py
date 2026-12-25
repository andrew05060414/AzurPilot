"""管家的规划循环：读目标和状态 → 规划器给出调整 → 逐条过网关 → 写日报。

三处可以单独替换：
- ``Planner`` 决定做什么。默认 :class:`LlmPlanner`，以后接 JEV 之类的决策服务只需实现 ``plan``。
- ``Game`` 提供某个游戏的状态、可调项和提交入口。目前只有碧蓝航线，MAA 照此实现即可接入。
- 权限不在这里判断：规划器说什么都要经过 ``gate.Steward.submit``，由 policy.yaml 决定。

目标在 config/steward/goals.yaml（本机文件，不入库），日报在 log/steward/reports/。
"""
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

import yaml

from module.steward import ConfigChange, TaskChange
from module.steward.gate import INSTANCE_ACTIONS, Steward

logger = logging.getLogger('azurpilot-steward')

MAX_ACTIONS = 10
CHECK_SECONDS = 60
#: 规划器看得到的配置组；编队、潜艇等细项只在用户点名时由对话里的 AI 改
PLAN_GROUPS = ('EventGeneral', 'TaskBalancer', 'StopCondition', 'Campaign', 'CoinRush', 'EquipEnhance', 'StorageFull')
SYSTEM_PROMPT = """你是碧蓝航线挂机脚本的管家。根据用户目标和当前状态，决定要不要调整配置或任务排期。
只输出一个 JSON 对象，不要 Markdown：
{"summary": "两三句中文，说明目标进展和这次为什么这样调整",
 "actions": [{"path": "可调项里的 path", "value": 新值, "reason": "中文理由"},
             {"task": "任务名", "enabled": true 或 false, "reason": "中文理由"}]}
规则：
- 状态已经符合目标就返回空 actions，不要为了有动作而调整。
- path 和 task 只能取自 settings 和 tasks；value 的类型和选项要和 settings 一致。
- tier=ask 的项会发给用户审批，只在目标确实需要时提出；pending 里已经在等审批的不要重复提。
- 任何情况都不能花钻石。
- 最多 10 条 actions。"""


@dataclass
class Goals:
    enabled: bool = False
    plan_only: bool = True
    instance: str = 'alas'
    run_at: list[str] = field(default_factory=lambda: ['09:00', '21:00'])
    goals: list[str] = field(default_factory=list)


class Planner(Protocol):
    def plan(self, request: dict) -> dict:
        """输入 {goals, state, tasks, settings, pending}，返回 {summary, actions}。"""


class Game(Protocol):
    def request(self) -> dict: ...

    def planner(self) -> Planner: ...

    def submit(self, action: dict, dry_run: bool) -> dict: ...


class LlmPlanner:
    """用实例「调试设置」里配置的 OpenAI 兼容接口做规划。"""

    def __init__(self, api_key: str, api_base: str, model: str):
        self.api_key, self.api_base, self.model = api_key, api_base, model

    def plan(self, request, prompt=SYSTEM_PROMPT, image=None, timeout=120, retries=2):
        """image 是游戏画面的 data URL，给了就和文字一起发。"""
        from openai import OpenAI
        from module.llm import client_headers

        client = OpenAI(api_key=self.api_key, base_url=self.api_base, max_retries=retries,
                        default_headers=client_headers(self.api_base))
        content = json.dumps(request, ensure_ascii=False, default=str)
        if image:
            content = [{'type': 'text', 'text': content}, {'type': 'image_url', 'image_url': {'url': image}}]
        response = client.chat.completions.create(model=self.model, timeout=timeout, messages=[
            {'role': 'system', 'content': prompt},
            {'role': 'user', 'content': content},
        ])
        return parse_plan(response.choices[0].message.content)


def parse_plan(text: str) -> dict:
    """从模型输出里取出 JSON 对象。"""
    match = re.search(r'\{.*\}', text or '', re.S)
    if not match:
        raise ValueError('规划器没有返回 JSON')
    plan = json.loads(match.group())
    if not isinstance(plan.get('actions', []), list):
        raise ValueError('规划器返回的 actions 不是列表')
    return plan


class AzurLaneGame:
    """通过管家 MCP 工具集读写碧蓝航线实例。"""

    def __init__(self, tools, instance: str):
        self.tools, self.instance = tools, instance

    def planner(self) -> LlmPlanner:
        data, _ = self.tools.services()[0].read(self.instance)
        error = data['Alas']['Error']
        return LlmPlanner(error['LlmApiKey'], error['LlmApiBase'], error['LlmModel'])

    def request(self, everything=False):
        """规划器看到的状态和可调项；everything 时连停用任务和编队等细项也列出来。"""
        configs, _ = self.tools.services()
        context = self.tools.tool_get_context({'instance': self.instance}).payload
        data, _ = configs.read(self.instance)
        decide, label = self.tools.steward.decide, configs.translate
        tasks, settings = [], []
        for task, groups in configs.args.items():
            values = data.get(task, {})
            enabled = values.get('Scheduler', {}).get('Enable')
            if enabled is not None:
                tier = decide(TaskChange('azurlane', task, not enabled, None)).tier
                if tier != 'deny':
                    tasks.append({'task': task, 'name': label(f'Task.{task}.name'), 'enabled': enabled, 'tier': tier})
            if enabled is False and not everything:
                continue
            for group in groups if everything else PLAN_GROUPS:
                if group == 'Scheduler':
                    continue
                for name, arg in groups.get(group, {}).items():
                    path, value = f'{task}.{group}.{name}', values.get(group, {}).get(name)
                    tier = decide(ConfigChange('azurlane', path, value, value)).tier
                    if tier == 'deny' or arg.get('display') == 'hide':
                        continue
                    setting = {'path': path, 'name': label(f'{group}.{name}.name'), 'value': value, 'tier': tier}
                    if arg.get('option') and len(arg['option']) <= 12:
                        setting['options'] = arg['option']
                    settings.append(setting)
        return {
            'now': datetime.now().strftime('%Y-%m-%d %H:%M'),
            'state': {key: context.get(key) for key in
                      ('instance_status', 'current_task', 'resources', 'schedule', 'recent_error')},
            'tasks': tasks, 'settings': settings,
        }

    def submit(self, action, dry_run):
        if action.get('path'):
            data, _ = self.tools.services()[0].read(self.instance)
            old = self.tools.at_path(data, action['path'])
            if old == action.get('value'):
                return {'status': 'unchanged', 'detail': '已经是这个值'}
            change = ConfigChange('azurlane', action['path'], old, action.get('value'))
        else:
            change = TaskChange('azurlane', action['task'], action.get('enabled'), action.get('next_run'))
            if self.unchanged(change):
                return {'status': 'unchanged', 'detail': '已经是这个状态'}
        result = self.tools.gated(self.instance, [change], dry_run=dry_run)
        outcome = {'status': 'preview' if dry_run else result.payload['status'], 'detail': result.summary}
        if outcome['status'] == 'success':
            outcome['applied'] = result.payload.get('changes') or [{'path': change.task}]
        if outcome['status'] == 'pending':
            outcome['operation_id'] = result.payload['operation_id']
        return outcome

    def unchanged(self, change: TaskChange) -> bool:
        configs, runtime = self.tools.services()
        if change.task in INSTANCE_ACTIONS:
            running = runtime.overview(self.instance)['status'] == 'running'
            return running == (INSTANCE_ACTIONS[change.task] == 'start')
        scheduler = configs.read(self.instance)[0].get(change.task, {}).get('Scheduler', {})
        return change.enable in (None, scheduler.get('Enable')) and change.next_run in (None, scheduler.get('NextRun'))


def submit_all(game: Game, actions: list[dict], dry_run: bool) -> list[dict]:
    """逐条提交；单条被策略拒绝或写错路径不影响其余调整，原因留在 detail 里。"""
    results = []
    for action in actions[:MAX_ACTIONS]:
        try:
            outcome = game.submit(action, dry_run)
        except Exception as error:
            outcome = {'status': 'rejected', 'detail': getattr(error, 'message', None) or str(error)}
        results.append({**action, **outcome})
    return results


def action_log(actions: list[dict]) -> dict:
    """写进审计的字段；applied 和 operations 是撤回的依据。"""
    return {'actions': [{'target': item.get('path') or item.get('task'), 'status': item['status']}
                        for item in actions],
            'applied': [change for item in actions for change in item.get('applied', [])],
            'operations': [item['operation_id'] for item in actions if 'operation_id' in item]}


class StewardLoop:
    """每天按 run_at 跑一轮；也可以随时手动跑。"""

    def __init__(self, tools, steward: Steward):
        self.tools, self.steward = tools, steward
        self.goals_path = steward.directory / 'goals.yaml'
        self.reports = steward.audit.path.parent / 'reports'
        self.lock = threading.Lock()

    def goals(self) -> Goals:
        if not self.goals_path.is_file():
            return Goals()
        return Goals(**(yaml.safe_load(self.goals_path.read_text(encoding='utf-8')) or {}))

    def set_goals(self, **changes) -> Goals:
        goals = Goals(**{**vars(self.goals()), **changes})
        for item in goals.run_at:
            datetime.strptime(item, '%H:%M')
        self.goals_path.write_text(yaml.safe_dump(vars(goals), allow_unicode=True, sort_keys=False),
                                   encoding='utf-8')
        self.steward.audit.append('goals', actor='steward', goals=vars(goals))
        return goals

    def run(self, planner: Planner | None = None, game: Game | None = None, dry_run: bool = False) -> dict:
        """跑一轮规划并返回 {summary, actions, report, path}。急停时不规划。"""
        with self.lock:
            goals = self.goals()
            if self.steward.disabled():
                raise RuntimeError('管家已急停（config/steward/STOP 存在），不运行规划')
            if not goals.goals:
                raise RuntimeError('还没有目标，先用 azurpilot_steward_set_goals 设置')
            game = game or AzurLaneGame(self.tools, goals.instance)
            request = {'goals': goals.goals, **game.request(),
                       'pending': [op.summary for op in self.steward.list_pending()]}
            plan = (planner or game.planner()).plan(request)
            actions = submit_all(game, plan.get('actions', []), dry_run)
            report = format_report(goals, request, plan.get('summary', ''), actions, dry_run)
            path = self.save(report)
            self.steward.audit.append('cycle', actor='steward', dry_run=dry_run, report=str(path),
                                      instance=goals.instance, **action_log(actions))
        return {'summary': plan.get('summary', ''), 'actions': actions, 'report': report, 'path': str(path)}

    def save(self, report: str) -> Path:
        self.reports.mkdir(parents=True, exist_ok=True)
        path = self.reports / f"{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.md"
        path.write_text(report, encoding='utf-8')
        return path

    # ---- 定时 ----
    def due(self, now: datetime, last: datetime) -> bool:
        """上次检查到现在之间是否跨过了某个 run_at。"""
        goals = self.goals()
        if not goals.enabled:
            return False
        for item in goals.run_at:
            clock = datetime.strptime(item, '%H:%M')
            if last < now.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0) <= now:
                return True
        return False

    def run_scheduled(self):
        """跑一轮并把日报发出去；plan_only 时只预演不写入。失败也要让 Andrew 知道，不能悄悄停掉。"""
        try:
            text = self.run(dry_run=self.goals().plan_only)['report']
        except Exception as error:
            logger.exception('[Steward] 规划循环失败')
            text = f'管家这一轮没跑成：{type(error).__name__}'
        try:
            self.steward.approver.send_text(text)
        except Exception:
            logger.exception('[Steward] 日报发送失败')

    def run_forever(self, stop: threading.Event):
        last = datetime.now()
        while not stop.wait(CHECK_SECONDS):
            now = datetime.now()
            try:
                due = self.due(now, last)
            except (TypeError, ValueError, yaml.YAMLError):
                logger.exception('[Steward] goals.yaml 无法解析')
                due = False
            if due:
                self.run_scheduled()
            last = now

    def start(self) -> threading.Event:
        stop = threading.Event()
        threading.Thread(target=self.run_forever, args=(stop,), name='steward-loop', daemon=True).start()
        return stop


STATUS_LABELS = {'success': '已执行', 'pending': '等你批准', 'rejected': '没执行',
                 'preview': '预演，未写入', 'unchanged': '无需改动'}


def format_report(goals: Goals, request: dict, summary: str, actions: list[dict], dry_run: bool) -> str:
    """日报正文，纯文本，Telegram 和文件共用。"""
    lines = [f"管家日报 {request.get('now', '')}{'（预演）' if dry_run else ''}", '', '目标']
    lines += [f'• {goal}' for goal in goals.goals]
    resources = request.get('state', {}).get('resources') or {}
    shown = [f"{item['label']} {item['value']}" for key, item in resources.items()
             if key in ('Oil', 'Coin', 'Gem', 'Cube', 'Pt') and item.get('value') is not None]
    if shown:
        lines += ['', '资源', '，'.join(shown)]
    lines += ['', '进展', summary or '规划器没有给出说明']
    lines += ['', '调整' if actions else '这一轮没有调整']
    for item in actions:
        target = f"{item['path']} → {item.get('value')}" if item.get('path') else \
            f"{item.get('task')} {'启用' if item.get('enabled') else '停用'}"
        lines.append(f"• [{STATUS_LABELS[item['status']]}] {target}：{item.get('reason', '')}")
        if item['status'] == 'rejected':
            lines.append(f"  原因：{item['detail']}")
    pending = request.get('pending') or []
    if pending:
        lines += ['', '还在等你批准']
        lines += [f'• {item}' for item in pending]
    return '\n'.join(lines)
