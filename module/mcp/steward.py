"""AI 管家专用的 MCP 工具集：只读工具加经网关判定的写工具，不含任何设备输入。"""
from module.api.protocol import ApiError
from module.mcp.device_contract import DeviceOperationError
from module.mcp.registry import (ANY_JSON, INSTANCE, NEXT_STEP, REVISION, TOOL_BY_NAME, ToolSpec,
                                 input_schema, object_schema, output_schema)
from module.mcp.tools import ToolResult, Tools, brief
from module.steward import ConfigChange, TaskChange
from module.steward import gate
from module.steward.audit import is_secret, redact_values
from module.steward.planner import StewardLoop
from module.steward.tell import Teller

READ_TOOLS = ('azurpilot_list_instances', 'azurpilot_get_context', 'azurpilot_search_config',
              'azurpilot_get_config', 'azurpilot_get_logs',
              'azurpilot_get_statistics', 'azurpilot_observe_device')
GATE_NOTE = ('每项修改由服务端策略文件判定：禁止项整单拒绝（POLICY_DENIED），需审批项返回 status=pending '
             '和 operation_id 并等待 Andrew 批准，其余直接执行并留审计。不要换说法重试被拒绝的修改。')
DECISION = object_schema({
    'target': {'type': 'string'}, 'tier': {'type': 'string', 'enum': ['free', 'ask', 'deny']},
    'rule': {'type': ['string', 'null']}, 'reason': {'type': 'string'},
}, ['target', 'tier', 'rule', 'reason'])
GATED_OUTPUT = output_schema({
    'instance': INSTANCE, 'revision': REVISION, 'dry_run': {'type': 'boolean'},
    'changes': {'type': 'array', 'items': object_schema({
        'path': {'type': 'string'}, 'before': ANY_JSON, 'after': ANY_JSON,
    }, ['path', 'before', 'after'])},
    'instance_status': {'type': 'string'},
    'summary': {'type': 'string'}, 'expires_at': {'type': 'string'},
    'decisions': {'type': 'array', 'items': DECISION},
    'next_step': NEXT_STEP,
}, pending=True)


def without_request_id(name):
    schema = TOOL_BY_NAME[name].input
    properties = {key: value for key, value in schema['properties'].items() if key != 'request_id'}
    return {**schema, 'properties': properties}


STEWARD_SPECS = (
    ToolSpec('azurpilot_patch_config', 'patch_config',
             '修改一个或多个配置字段（先用 azurpilot_get_config 取 revision）。' + GATE_NOTE,
             without_request_id('azurpilot_patch_config'), GATED_OUTPUT, destructive=True),
    ToolSpec('azurpilot_set_task_schedule', 'set_task_schedule',
             '设置任务的启用状态和下次运行时间（YYYY-MM-DD HH:mm:ss），至少提供一项。' + GATE_NOTE,
             without_request_id('azurpilot_set_task_schedule'), GATED_OUTPUT, destructive=True),
    ToolSpec('azurpilot_start_instance', 'start_instance',
             '启动实例的调度进程；成功不表示任务已完成。' + GATE_NOTE,
             input_schema({'instance': INSTANCE}, ['instance']), GATED_OUTPUT),
    ToolSpec('azurpilot_stop_instance', 'stop_instance',
             '停止实例的工作进程，会中断正在执行的任务。' + GATE_NOTE,
             input_schema({'instance': INSTANCE}, ['instance']), GATED_OUTPUT, destructive=True),
    ToolSpec('azurpilot_steward_list_pending', 'steward_list_pending',
             '列出等待 Andrew 审批的操作；审批在手机上完成，本工具只读。',
             input_schema(), output_schema({'pending': {'type': 'array', 'items': {'type': 'object'}}}),
             readonly=True, idempotent=True),
)
MAA_OUTPUT = output_schema({'result': {'type': 'object'}})
LOOP_SPECS = (
    ToolSpec('azurpilot_steward_get_goals', 'steward_get_goals',
             '读取管家的长期目标、是否每天自动规划、运行时间。',
             input_schema(), MAA_OUTPUT, readonly=True, idempotent=True),
    ToolSpec('azurpilot_steward_set_goals', 'steward_set_goals',
             '更新管家的长期目标，只改传入的字段。goals 是完整列表，用 Andrew 的原话，例如「这周活动 PT 刷满，物资别低于 5 万」。'
             '目标不会放宽权限，规划出的每项修改仍由策略文件判定。',
             input_schema({'goals': {'type': 'array', 'items': {'type': 'string', 'maxLength': 500}, 'maxItems': 20},
                           'enabled': {'type': 'boolean', 'description': '是否按 run_at 每天自动规划'},
                           'plan_only': {'type': 'boolean',
                                         'description': '定时规划只出日报、不改设置；默认 true，Andrew 同意后才能改成 false'},
                           'instance': INSTANCE,
                           'run_at': {'type': 'array', 'maxItems': 6,
                                      'items': {'type': 'string', 'pattern': '^([01][0-9]|2[0-3]):[0-5][0-9]$'}}}),
             MAA_OUTPUT),
    ToolSpec('azurpilot_steward_run_cycle', 'steward_run_cycle',
             '马上跑一轮规划：读目标和状态，给出调整并生成日报。dry_run=true 只预演不写入。' + GATE_NOTE,
             input_schema({'dry_run': {'type': 'boolean', 'default': True}}), MAA_OUTPUT, destructive=True),
    ToolSpec('azurpilot_steward_tell', 'steward_tell',
             '把 Andrew 的一句话原样交给管家，例如「今晚先别打主线，多跑点委托」「物资留到 8 万」「现在什么情况」。'
             '管家看状态、设置和当前游戏画面，自己定出修改并执行。管碧蓝航线优先用它，不必自己找配置路径。' + GATE_NOTE,
             input_schema({'said': {'type': 'string', 'minLength': 1, 'maxLength': 1000},
                           'dry_run': {'type': 'boolean', 'default': False}}, ['said']),
             MAA_OUTPUT, destructive=True),
    ToolSpec('azurpilot_steward_undo', 'steward_undo',
             '撤回最近一次「一句话」或一轮规划做的全部修改；连续调用会一次次往前撤。',
             input_schema(), MAA_OUTPUT, destructive=True),
)
MAA_SPECS = (
    ToolSpec('azurpilot_maa_status', 'maa_status',
             '明日方舟 MAA 的远程控制状态：待取任务、最近结果、MAA 界面里的关卡计划和花费开关。',
             input_schema(), MAA_OUTPUT, readonly=True, idempotent=True),
    ToolSpec('azurpilot_maa_run_task', 'maa_run_task',
             '让 MAA 按其界面配置运行一项白名单任务（Fight 可指定关卡如 1-7）。' + GATE_NOTE,
             input_schema({'name': {'type': 'string', 'enum': ['Fight', 'Recruit', 'Infrast', 'Mall', 'Award']},
                           'stage': {'type': 'string'}}, ['name']), MAA_OUTPUT),
    ToolSpec('azurpilot_maa_stop', 'maa_stop', '停止 MAA 当前任务。' + GATE_NOTE,
             input_schema(), MAA_OUTPUT),
)
OKM_SPECS = (
    ToolSpec('azurpilot_okm_status', 'okm_status',
             'OK脚本管家（多游戏脚本队列）的只读状态：是否在运行、已添加的项目和哪些加入了队列、'
             '定时计划数、上次跑完队列的日期、今天各日志的最后几行。',
             input_schema(), MAA_OUTPUT, readonly=True, idempotent=True),
    ToolSpec('azurpilot_okm_run_queue', 'okm_run_queue',
             '让 OK脚本管家按界面里「加入队列」的项目和顺序跑一遍队列（管家没开会先打开）。'
             '只负责启动，跑没跑完用 azurpilot_okm_status 看。队列里有本 AzurPilot 且调度器正在运行时拒绝，'
             '避免两个调度器抢同一份配置。' + GATE_NOTE,
             input_schema(), GATED_OUTPUT),
)
STEWARD_BY_NAME = {**{name: TOOL_BY_NAME[name] for name in READ_TOOLS},
                   **{spec.name: spec for spec in STEWARD_SPECS + LOOP_SPECS + MAA_SPECS + OKM_SPECS}}


class StewardTools(Tools):
    """与主端点共用配置、运行时和执行槽，但只暴露白名单工具，写操作全部经过网关。"""

    def __init__(self, base: Tools, steward: gate.Steward = gate.STEWARD):
        super().__init__(base.configs, base.runtime)
        self.base = base
        self.calls, self.devices, self.failed_devices = base.calls, base.devices, base.failed_devices
        self.steward = steward
        steward.azurlane_services = self.services
        self.loop = StewardLoop(self, steward)
        self.teller = Teller(self.loop)

    def writes_locked(self):
        return False

    def services(self):
        self.initialize()
        return self.configs, self.runtime

    def initialize(self):
        self.base.initialize()
        self.configs, self.runtime = self.base.configs, self.base.runtime

    def definitions(self):
        return [spec.as_tool() for spec in STEWARD_BY_NAME.values()]

    def resolve(self, name):
        return STEWARD_BY_NAME.get(name), None

    def gated(self, instance, changes, revision=None, dry_run=False, game='azurlane'):
        outcome = self.steward.submit(game, instance, changes, revision=revision, dry_run=dry_run)
        state = outcome['state']
        if state == 'denied':
            raise ApiError('POLICY_DENIED', '；'.join(outcome['reasons']), {'decisions': outcome['decisions']})
        if state == 'disabled':
            raise ApiError('DISABLED', outcome['reason'])
        if state == 'limited':
            raise ApiError('DAILY_LIMIT', outcome['reason'])
        if state == 'pending':
            payload = {'status': 'pending', 'instance': instance, 'operation_id': outcome['operation_id'],
                       'summary': outcome['summary'], 'expires_at': outcome['expires_at'],
                       'decisions': outcome['decisions'],
                       'next_step': {'tool': 'azurpilot_steward_list_pending',
                                     'reason': '等待 Andrew 审批，不要重复提交'}}
            return ToolResult(payload, f"需要 Andrew 批准，已提交审批单 {outcome['operation_id']}：{outcome['summary']}")
        result = outcome['result']
        payload = {'status': 'success', 'instance': instance, 'dry_run': dry_run,
                   'decisions': outcome['decisions'],
                   **{key: result[key] for key in ('revision', 'changes', 'instance_status') if key in result}}
        pairs = brief([f"{item['path']}: {item['before']!r} → {item['after']!r}"
                       for item in result.get('changes', [])], 5)
        verb = '校验通过，未写入' if dry_run else '已执行'
        return ToolResult(payload, f'{verb}（策略允许）：{pairs or result.get("instance_status", "")}')

    def tool_get_config(self, arguments):
        result = super().tool_get_config(arguments)
        payload = result.payload
        if 'values' in payload:
            payload['values'] = redact_values(payload['values'], payload.get('path') or '')
        if 'argument' in payload and isinstance(payload['argument'], dict):
            field = payload['argument']
            path = field.get('path') or ''
            field['value'] = redact_values(field.get('value'), path)
            field['default'] = redact_values(field.get('default'), path)
            if is_secret(path):
                result.summary = (
                    f"已读取 {payload['instance']} 配置 {path}（{field.get('display_name', path)}）= "
                    f"{field['value']!r}，writable={field.get('writable')}，revision={payload.get('revision')}"
                )
        if 'groups' in payload and isinstance(payload['groups'], dict):
            for group in payload['groups'].values():
                for field in (group.get('arguments') or {}).values():
                    path = field.get('path') or ''
                    field['value'] = redact_values(field.get('value'), path)
                    field['default'] = redact_values(field.get('default'), path)
        return result

    def tool_patch_config(self, arguments):
        instance = arguments['instance']
        data, _ = self.configs.read(instance)
        changes = [ConfigChange('azurlane', path, self.at_path(data, path), value)
                   for path, value in arguments['changes'].items()]
        return self.gated(instance, changes, arguments.get('revision'), arguments.get('dry_run', False))

    def tool_set_task_schedule(self, arguments):
        self.configs.path(arguments['instance'])
        change = TaskChange('azurlane', arguments['task'], arguments.get('enabled'), arguments.get('next_run'))
        return self.gated(arguments['instance'], [change])

    def tool_start_instance(self, arguments):
        self.configs.path(arguments['instance'])
        return self.gated(arguments['instance'], [TaskChange('azurlane', '@instance.start', True, None)])

    def tool_stop_instance(self, arguments):
        self.configs.path(arguments['instance'])
        return self.gated(arguments['instance'], [TaskChange('azurlane', '@instance.stop', False, None)])

    def tool_steward_list_pending(self, arguments):
        pending = [{'operation_id': op.operation_id, 'game': op.game, 'instance': op.instance,
                    'summary': op.summary, 'created_at': op.created_at, 'expires_at': op.expires_at}
                   for op in self.steward.list_pending()]
        return ToolResult({'status': 'success', 'pending': pending},
                          f'{len(pending)} 项等待审批' + (f"：{brief(op['summary'] for op in pending)}" if pending else ''))

    def tool_steward_get_goals(self, arguments):
        goals = vars(self.loop.goals())
        return ToolResult({'status': 'success', 'result': goals}, f"{len(goals['goals'])} 条目标")

    def tool_steward_set_goals(self, arguments):
        self.stop_guard()
        if 'instance' in arguments:
            self.configs.path(arguments['instance'])
        goals = vars(self.loop.set_goals(**arguments))
        return ToolResult({'status': 'success', 'result': goals}, f"目标已更新，共 {len(goals['goals'])} 条")

    def screenshot(self, instance):
        """现截一张游戏画面，返回 (data URL, 截图时间)；模拟器没开时返回 (None, None)，只看状态也能办事。"""
        try:
            raw = self._run_device_op('get_screenshot', instance, {'start_emulator': False})
        except (DeviceOperationError, ApiError):
            return None, None
        return f"data:image/jpeg;base64,{raw['image']}", raw['captured_at']

    def tool_steward_tell(self, arguments):
        return self.told(lambda: self.teller.tell(arguments['said'], arguments.get('dry_run', False)))

    def tool_steward_undo(self, arguments):
        return self.told(self.teller.undo)

    @staticmethod
    def told(action):
        try:
            result = action()
        except RuntimeError as exc:
            raise ApiError('CONFLICT', str(exc)) from exc
        return ToolResult({'status': 'success', 'result': result}, result['text'])

    def tool_steward_run_cycle(self, arguments):
        try:
            result = self.loop.run(dry_run=arguments.get('dry_run', True))
        except RuntimeError as exc:
            raise ApiError('CONFLICT', str(exc)) from exc
        return ToolResult({'status': 'success', 'result': result}, result['report'])

    def maa_result(self, result):
        if result.get('tier') == 'deny':
            raise ApiError('POLICY_DENIED', result.get('reason', ''), {'rule': result.get('rule')})
        if result.get('tier') == 'ask':
            return ToolResult({'status': 'pending', 'result': result},
                              f"需要 Andrew 批准，已提交审批单 {result.get('operation_id')}：{result.get('reason', '')}")
        return ToolResult({'status': 'success', 'result': result}, f"已排队给 MAA：{result.get('queued')}")

    def stop_guard(self):
        if self.steward.disabled():
            raise ApiError('DISABLED', '管家已被急停开关停用')

    def tool_maa_status(self, arguments):
        from module.steward import maa
        return ToolResult({'status': 'success', 'result': maa.maa_status()}, 'MAA 状态已读取')

    def tool_maa_run_task(self, arguments):
        from module.steward import maa
        self.stop_guard()
        return self.maa_result(maa.maa_run_task(arguments['name'], arguments.get('stage')))

    def tool_maa_stop(self, arguments):
        from module.steward import maa
        self.stop_guard()
        return self.maa_result(maa.maa_stop())

    def tool_okm_status(self, arguments):
        from module.steward import okmanager
        result = okmanager.status()
        queued = [item['id'] for item in result['projects'] if item['queued']]
        state = '运行中' if result['running'] else '未运行'
        return ToolResult({'status': 'success', 'result': result},
                          f"OK脚本管家{state}，队列：{'、'.join(queued) or '空'}")

    def tool_okm_run_queue(self, arguments):
        from module.steward import okmanager
        clash = okmanager.queued_azurpilot()
        _, runtime = self.services()
        busy = [item['name'] for item in runtime.instances() if item['status'] == 'running']
        if clash and busy:
            raise ApiError('CONFLICT', f"OK脚本管家队列里的 {'、'.join(clash)} 就是本 AzurPilot，"
                           f"而调度器 {'、'.join(busy)} 正在运行；先停调度器或把它移出管家队列")
        return self.gated(okmanager.GAME, [TaskChange(okmanager.GAME, okmanager.RUN_QUEUE, True, None)],
                          game=okmanager.GAME)
