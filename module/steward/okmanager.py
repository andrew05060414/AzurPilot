"""管家接 OK脚本管家（ok-oldking/ok-manager）：只读状态 + 经网关的「开始队列」。

OK脚本管家没有 MCP 或 HTTP 接口，唯一的外部入口是 ``ScriptManager.App.exe --run-queue``：
已在运行时通过命名管道通知主实例按当前「加入队列」开关跑一遍；没运行时直接以该参数启动。
状态只读它的 ``state.json`` 和 ``logs/``，从不写它的文件。
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

GAME = 'okmanager'
RUN_QUEUE = '@queue.run'
EXECUTABLE = 'ScriptManager.App.exe'
ROOT = Path(os.environ.get('AZURPILOT_OKMANAGER_DIR') or r'D:\模拟器\OK-Manager')
AZURPILOT_ROOT = Path(__file__).resolve().parents[2]
LOG_TAIL = 15


def read_state(root: Path) -> dict:
    path = root / 'state.json'
    if not path.is_file():
        raise FileNotFoundError(f'找不到 OK脚本管家：{path}')
    return json.loads(path.read_text(encoding='utf-8-sig'))


def is_running() -> bool:
    import psutil
    for process in psutil.process_iter(['name']):
        if (process.info.get('name') or '').lower() == EXECUTABLE.lower():
            return True
    return False


def same_dir(a, b) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except (OSError, TypeError):
        return False


def projects(state: dict) -> list[dict]:
    scripts = state.get('Scripts') or {}
    result = []
    for pid in state.get('AddedProjectIds') or []:
        item = scripts.get(pid) or {}
        result.append({'id': pid, 'queued': item.get('QueueTask') is not None,
                       'local_directory': item.get('LocalDirectory'),
                       'is_azurpilot': same_dir(item.get('LocalDirectory'), AZURPILOT_ROOT)})
    return result


def tail(path: Path, lines: int) -> list[str]:
    text = path.read_text(encoding='utf-8-sig', errors='replace')
    return [line for line in text.splitlines() if line.strip()][-lines:]


def recent_logs(root: Path, lines: int = LOG_TAIL) -> dict:
    day = datetime.now().strftime('%Y%m%d')
    logs = {}
    for path in sorted((root / 'logs').glob(f'*-{day}.log')):
        logs[path.name.removesuffix(f'-{day}.log')] = tail(path, lines)
    return logs


def status(root: Path | None = None, running=None) -> dict:
    root = Path(root or ROOT)
    state = read_state(root)
    schedule = state.get('Scheduling') or {}
    return {
        'directory': str(root),
        'running': is_running() if running is None else running,
        'projects': projects(state),
        'scheduled_times': len(schedule.get('Times') or []),
        'last_completed_queue_date': state.get('LastCompletedQueueLogicalDate'),
        'recent_logs': recent_logs(root),
    }


def queued_azurpilot(root: Path | None = None) -> list[str]:
    """管家队列里指向本 AzurPilot 目录的项目：和本进程的调度器会抢同一份配置。"""
    return [item['id'] for item in projects(read_state(Path(root or ROOT)))
            if item['queued'] and item['is_azurpilot']]


def launch(root: Path) -> None:
    exe = root / EXECUTABLE
    if not exe.is_file():
        raise FileNotFoundError(f'找不到 {exe}')
    flags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    subprocess.Popen([str(exe), '--run-queue'], cwd=str(root), creationflags=flags, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def execute(changes: list, root: Path | None = None) -> dict:
    """网关调用：执行已判定的 OK脚本管家操作。"""
    root = Path(root or ROOT)
    for change in changes:
        if getattr(change, 'task', None) != RUN_QUEUE:
            raise ValueError(f'OK脚本管家不支持的操作：{change}')
    queued = [item['id'] for item in projects(read_state(root)) if item['queued']]
    if not queued:
        raise RuntimeError('OK脚本管家的队列是空的：先在管家里打开项目的「加入队列」开关')
    launch(root)
    return {'instance': GAME, 'queued_projects': queued,
            'instance_status': f"已让 OK脚本管家开始队列：{'、'.join(queued)}"}
