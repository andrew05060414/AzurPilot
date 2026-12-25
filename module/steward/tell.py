"""一句话管家：Andrew 说一句，模型看状态、设置和当前画面定出修改，逐条过网关；整句可以一次撤回。

权限和规划循环完全一样，由 policy.yaml 决定。入口有两个：管家 MCP 的 azurpilot_steward_tell / _undo，
和只接受本机直连的 HTTP（见 routes）。批准审批单只走后者，不给 MCP，免得 AI 自己批自己。
"""
import asyncio
import json

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from module.api.protocol import ApiError
from module.runtime.launcher import is_local_request
from module.steward import ConfigChange, TaskChange
from module.steward.gate import INSTANCE_ACTIONS, at_path
from module.steward.planner import STATUS_LABELS, AzurLaneGame, StewardLoop, action_log, submit_all

#: MCP 工具一次最多跑 90 秒，截图和写入还要留时间
MODEL_SECONDS = 60
PROMPT = """你是碧蓝航线挂机脚本的管家。Andrew 对你说了一句话（said），照他的意思办。
只输出一个 JSON 对象，不要 Markdown：
{"say": "回他的话，一两句中文，像朋友发消息，先说结论",
 "actions": [{"path": "settings 里的 path", "value": 新值, "reason": "中文理由"},
             {"task": "任务名", "enabled": true 或 false, "next_run": "YYYY-MM-DD HH:MM:SS", "reason": "中文理由"}],
 "goals": ["改完之后的完整长期目标"]}
规则：
- 只问情况就在 say 里回答，actions 留空。依据是 state、settings 和附带的游戏画面（screen_at 是截图时间），看不出来就直说。
- 只改他这句话要的，没提到的不动。话有歧义、猜错代价又大时，在 say 里问清楚，actions 留空。
- 系统会另外列出每条修改的执行结果，say 里不要逐条复述，也不要说已经改好了。
- path 和 task 只能取自 settings 和 tasks；value 的类型和选项要和 settings 一致。
- enabled 和 next_run 只写要改的那个。「现在就打」是把 next_run 设成 now；「今晚先别打」是把 next_run 推后，不是停用。
- 停掉整个挂机用 task "@instance.stop"，重新开始用 "@instance.start"，不用写 enabled。
- goals 只在他说的是以后一直要遵守的要求时才写，在原有 goals 上增删，沿用他的原话；一次性的事不要写。
- tier=ask 的修改会先等他批准。
- 任何情况都不能花钻石。最多 10 条 actions。"""


class Teller:
    def __init__(self, loop: StewardLoop):
        self.loop, self.tools, self.steward = loop, loop.tools, loop.steward

    def tell(self, said: str, dry_run: bool = False, planner=None) -> dict:
        """照一句话调整，返回 {say, actions, goals, text}。急停时不动。"""
        with self.loop.lock:
            self.check_stop()
            goals = self.loop.goals()
            game = AzurLaneGame(self.tools, goals.instance)
            image, taken = self.tools.screenshot(goals.instance)
            request = {'said': said, 'goals': goals.goals, **game.request(everything=True), 'screen_at': taken,
                       'pending': [op.summary for op in self.steward.list_pending()]}
            plan = (planner or game.planner()).plan(
                request, PROMPT, image, timeout=MODEL_SECONDS, retries=0)
            actions = submit_all(game, plan.get('actions', []), dry_run)
            names = {item.get('path') or item['task']: item['name'] for item in request['settings'] + request['tasks']}
            for action in actions:
                target = action.get('path') or action.get('task') or ''
                task = target.split('.')[0] if action.get('path') else target
                action['name'] = '·'.join(dict.fromkeys([names.get(task, task), names.get(target, target)]))
            record = {'said': said, 'say': plan.get('say', ''), 'dry_run': dry_run, **action_log(actions)}
            if plan.get('goals') and plan['goals'] != goals.goals:
                record['goals'] = plan['goals']
                if not dry_run:
                    record['goals_before'] = goals.goals
                    self.loop.set_goals(goals=plan['goals'])
            self.steward.audit.append('tell', actor='steward', instance=goals.instance, **record)
        return {'say': record['say'], 'actions': actions, 'goals': record.get('goals'),
                'text': describe(record, actions)}

    def undo(self) -> dict:
        """撤回最近一次还没撤过的修改（一句话或一轮规划）。之后又被改过的设置保持现状。"""
        with self.loop.lock:
            self.check_stop()
            records = self.steward.audit.records()
            undone = {item['target'] for item in records if item['event'] == 'undone'}
            batch = next((item for item in reversed(records)
                          if item['event'] in ('tell', 'cycle') and item['ts'] not in undone
                          and (item.get('applied') or item.get('operations') or 'goals_before' in item)), None)
            if batch is None:
                raise RuntimeError('没有可以撤回的修改')
            for operation_id in batch['operations']:
                self.steward.decide_pending(operation_id, 'undo', approve=False)
            applied = batch['applied'] + [change for item in self.steward.audit.records() if item['event'] == 'approved'
                                          and item['operation_id'] in batch['operations']
                                          for change in item['result'].get('changes', [])]
            instance = batch['instance']
            configs = self.tools.services()[0]
            data, _ = configs.read(instance)
            values, switches, skipped = {}, [], []
            for item in reversed(applied):
                path = item['path']
                if path in INSTANCE_ACTIONS:
                    switches.append('@instance.start' if path == '@instance.stop' else '@instance.stop')
                elif values.get(path, at_path(data, path)) == item['after']:
                    values[path] = item['before']
                else:
                    skipped.append(path)
            changes = [ConfigChange('azurlane', path, at_path(data, path), value) for path, value in values.items()]
            game = AzurLaneGame(self.tools, instance)
            switches = [name for name in switches if not game.unchanged(TaskChange('azurlane', name, None, None))]
            changes += [TaskChange('azurlane', name, None, None) for name in switches]
            if changes:
                self.steward.execute('azurlane', instance, changes, None, dry_run=False)
            if 'goals_before' in batch and self.loop.goals().goals == batch['goals']:
                self.loop.set_goals(goals=batch['goals_before'])
            restored = [*values, *switches]
            self.steward.audit.append('undone', actor='steward', instance=instance, target=batch['ts'],
                                      restored=restored, skipped=skipped)
        what = f"「{batch['said']}」" if 'said' in batch else '上一轮规划'
        text = f'{what}已撤回，改回 {len(restored)} 项'
        if skipped:
            names = [f"{configs.translate(f'Task.{task}.name')}·{configs.translate(f'{group}.{name}.name')}"
                     for task, group, name in (path.split('.') for path in skipped)]
            text += f"；{'、'.join(names)} 后来又变过，没动"
        return {'restored': restored, 'skipped': skipped, 'text': text}

    def check_stop(self):
        if self.steward.disabled():
            raise RuntimeError('管家已急停（config/steward/STOP 存在），先删掉这个文件')


def describe(record: dict, actions: list[dict]) -> str:
    """回给 Andrew 的整段文字：一句话加每条修改的真实结果。"""
    lines = [record['say']]
    for item in actions:
        new = []
        if 'path' in item:
            new.append(f"改成 {item.get('value')}")
        elif item.get('enabled') is not None:
            new.append('启用' if item['enabled'] else '停用')
        if item.get('next_run'):
            new.append(f"下次 {item['next_run']}")
        lines.append(f"• [{STATUS_LABELS[item['status']]}] {item['name']} {'，'.join(new)}".rstrip())
        if item['status'] == 'rejected':
            lines.append(f"  原因：{item['detail']}")
    if record.get('goals'):
        lines.append(f"• 长期目标：{'；'.join(record['goals'])}")
    return '\n'.join(lines)


def routes(get_tools):
    """本机 HTTP 入口，给微信里的 COO 用；get_tools 异步返回 StewardTools。"""
    def local(action):
        async def endpoint(request: Request):
            if not is_local_request(request):
                return JSONResponse({'error': '只接受本机直连'}, status_code=403)
            body = json.loads(await request.body() or '{}')
            tools = await get_tools()
            try:
                return JSONResponse(await asyncio.to_thread(action, tools, body))
            except (RuntimeError, ApiError) as error:
                return JSONResponse({'error': str(error)}, status_code=409)
        return endpoint

    def pending(tools, body):
        return {'pending': [{'operation_id': op.operation_id, 'summary': op.summary, 'expires_at': op.expires_at}
                            for op in tools.steward.list_pending()]}

    return [
        Route('/steward/tell', local(lambda tools, body: tools.teller.tell(body['said'], body.get('dry_run', False))),
              methods=['POST']),
        Route('/steward/undo', local(lambda tools, body: tools.teller.undo()), methods=['POST']),
        Route('/steward/pending', local(pending), methods=['GET']),
        Route('/steward/decide', local(lambda tools, body: tools.steward.decide_pending(
            body['operation_id'], body['approver'], body['approve'])), methods=['POST']),
    ]
