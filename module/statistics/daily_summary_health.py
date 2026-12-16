"""从调度器日志提取日报的运行健康事实：报错、游戏重启、低心情出击、停摆时段。

日报的任务和资源统计来自数据库，但卡死、重启、红脸出击这类异常只记在日志里。
这里只读日志文本，不依赖游戏模块，读取失败时由调用方降级为「未采集」。
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

LINE_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+ \| (\w+) \| (.*)$')
ERROR_LEVELS = {'ERROR', 'CRITICAL'}
# [LLM] 是错误分析自身的失败，[UI] 是伴随报错的吐槽文案，都不是独立事件。
ERROR_NOISE_PREFIXES = ('[LLM]', '[UI]')
RESTART_MARK = '调度器: 开始任务 `Restart`'
LOW_EMOTION_MARK = '@ POPUP_CONFIRM_IGNORE_LOW_EMOTION'
MANUAL_STOP_MARK = '手动停止收尾'
WAIT_MARK = '等待直到'
SILENT_GAP = timedelta(minutes=60)
TOP_ERRORS = 5


def summarize_log_lines(lines: Iterable[str], start: datetime, end: datetime) -> dict:
    """统计窗口 [start, end) 内的异常事件。

    Args:
        lines (Iterable[str]): 调度器日志行，可跨多个日期文件按时间顺序拼接。
        start (datetime): 窗口开始（本机时间）。
        end (datetime): 窗口结束（本机时间）。

    Returns:
        dict: 报错分组、游戏重启与手动停止的时刻、低心情确认出击的次数与首末时刻、
            超过 60 分钟且不是调度器主动等待的无日志时段。时刻均为本机时间 HH:MM。
    """
    errors = Counter()
    error_last = {}
    restarts = []
    low_emotion = []
    manual_stops = []
    silent_gaps = []
    first = last = None
    last_message = ''

    for line in lines:
        match = LINE_RE.match(line.rstrip())
        if not match:
            continue
        at = datetime.strptime(match.group(1), '%Y-%m-%d %H:%M:%S')
        if at < start or at >= end:
            continue
        level, message = match.group(2), match.group(3).strip()
        clock = at.strftime('%H:%M')
        if last is not None and at - last >= SILENT_GAP and WAIT_MARK not in last_message:
            silent_gaps.append({
                'from': last.strftime('%H:%M'),
                'to': clock,
                'minutes': int((at - last).total_seconds() // 60),
            })
        first = first or at
        last, last_message = at, message

        if level in ERROR_LEVELS and message and not message.startswith(ERROR_NOISE_PREFIXES):
            errors[message] += 1
            error_last[message] = clock
        if RESTART_MARK in message:
            restarts.append(clock)
        if LOW_EMOTION_MARK in message:
            low_emotion.append(clock)
        if MANUAL_STOP_MARK in message:
            manual_stops.append(clock)

    return {
        'available': first is not None,
        'clock': '本机时间',
        'log_first': first.strftime('%Y-%m-%d %H:%M') if first else None,
        'log_last': last.strftime('%Y-%m-%d %H:%M') if last else None,
        'error_count': sum(errors.values()),
        'top_errors': [
            {'message': m, 'count': c, 'last_at': error_last[m]}
            for m, c in errors.most_common(TOP_ERRORS)
        ],
        'game_restart_times': restarts,
        'low_emotion_sorties': len(low_emotion),
        'low_emotion_first': low_emotion[0] if low_emotion else None,
        'low_emotion_last': low_emotion[-1] if low_emotion else None,
        'manual_stop_times': manual_stops,
        'silent_gaps': silent_gaps,
    }


def collect_health(log_dir: Path, instance: str, start: datetime, end: datetime) -> dict:
    """读取窗口覆盖到的每日日志文件并统计。"""
    lines = []
    day = start.date()
    while day <= end.date():
        path = Path(log_dir) / f'{day.isoformat()}_{instance}.txt'
        if path.exists():
            lines.extend(path.read_text(encoding='utf-8', errors='replace').splitlines())
        day += timedelta(days=1)
    return summarize_log_lines(lines, start, end)


__all__ = ['collect_health', 'summarize_log_lines']
