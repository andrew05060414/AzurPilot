#!/usr/bin/env python3
"""ALAS / MAA 只读定时巡检（PX-2039）。

对 ALAS / MAA 只读：运行 alas_maintenance_probe.py --live（WebUI /healthz、adb devices -l、
SSH 端口连通、读日志），读取 ALAS / MAA 日志尾部和 tasklist。绝不启停或点击，不改配置。
巡检会写入自己的状态和日志，并通过 Multica 建告警票。

行为：
- 正常时不输出、不发消息。
- 发现异常 -> 计算指纹 -> 新指纹才用 multica CLI 建一张票；同一指纹在冷却期内不重复建票。
- 指纹连续 2 轮不再出现 -> 视为已恢复，清掉状态；但 24 小时冷却不随恢复清零（P2-1）：
  同一指纹恢复后又在冷却期内复发，只记日志不再建票，冷却过后再出现才重新告警。
  关闭开关 ALAS_PATROL_FLAP_COOLDOWN=0（或 false / off）即恢复「恢复后立刻可重新建票」的旧行为。

卸载： schtasks /delete /tn "AI-ALAS-Patrol" /f
状态： D:\\Data\\alas-patrol\\state.json    日志： D:\\Logs\\alas-patrol\\patrol.log
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ALAS_ROOT = Path(os.environ.get("ALAS_PATROL_ALAS_ROOT", r"D:\模拟器\AzurPilot"))
MAA_ROOT = Path(os.environ.get("ALAS_PATROL_MAA_ROOT", r"D:\模拟器\MAA-win-x64"))
STATE_PATH = Path(os.environ.get("ALAS_PATROL_STATE", r"D:\Data\alas-patrol\state.json"))
LOG_PATH = Path(os.environ.get("ALAS_PATROL_LOG", r"D:\Logs\alas-patrol\patrol.log"))
DEFAULT_INSTANCE = "ap"
COOLDOWN_HOURS = 24
RECOVER_AFTER_CLEAN_RUNS = 2
FLAP_COOLDOWN_ENV = "ALAS_PATROL_FLAP_COOLDOWN"
STUCK_WINDOW_MIN = 60
STUCK_MIN_COUNT = 3
LOG_RETENTION_BYTES = 1_000_000

SECRET_RE = re.compile(
    r"""(?i)\b(token|password|passwd|secret|api[_-]?key|authorization)["']?\s*[=:]\s*"""
    r"""(?:bearer\s+\S+|"[^"]*"|'[^']*'|\S+)"""
)
WAIT_RE = re.compile(r"\[AzurPilot\] 等待直到 (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) 执行任务")
LINE_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
MAA_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
MAA_FULL_TS_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{3})?)\]")
MAA_CALLBACK_RE = re.compile(r"Assistant::append_callback \| (\w+)")
MAA_IDLE_CALLBACKS = {"AllTasksCompleted", "TaskChainStopped"}
MAA_BUSY_CALLBACKS = {"TaskChainStart", "TaskChainCompleted", "TaskChainError", "TaskChainExtraInfo",
                      "SubTaskStart", "SubTaskCompleted", "SubTaskError", "SubTaskExtraInfo"}
MAA_BUSY_STALE = timedelta(minutes=30)
# MAA Core 正常运行时也会打的 [ERR]（PX-2387 / PX-2571，2026-11~12 asst.log 实机核对），整行消息精确匹配才过滤：
# - FightSeries-OldMethodFlag：国服 tasks.json 故意不定义这个旧连战方式探针，每次配置连战都成对报一次
# - set_specific_support_unit：任务队列初始化时没指定助战干员的常态提示
# - MedicineCounterTaskPlugin：理智药界面减号图标识别失败后回退，紧接着正常开始行动
# - VisionHelper::correct_rect image is empty：公招识别单次空图后正常完成 OCR 与公招流程
# - FightTimesTaskPlugin::analyze_stage_series：剿灭等不支持连战关卡探测失败后正常回退单次作战
MAA_BENIGN_ERRORS = frozenset({
    "Unknown task: FightSeries-OldMethodFlag",
    "Task FightSeries-OldMethodFlag not found",
    "asst::BattleFormationTask::set_specific_support_unit | Current support unit usage is not "
    "SupportUnitUsage::Specific",
    "asst::MedicineCounterTaskPlugin::init_count medicine reduce icon analyze failed",
    "asst::VisionHelper::correct_rect image is empty",
    "asst::FightTimesTaskPlugin::analyze_stage_series unable to match series icon",
})
# 带可变参数但格式固定的无害 MAA [ERR]（PX-2571），同样要求整行严格匹配，不放过同类其它故障：
# - Unknown subProfessionId：资源热更先于 Core 枚举更新时 BattleDataConfig::parse 启动打一次
# - LoadLibrary failed ... nx_device/15.0/... GetLastError()=126：MuMu 12 先探 15.0 失败后立即回退 12.0
MAA_BENIGN_PATTERNS = (
    re.compile(r"^Unknown subProfessionId: [A-Za-z0-9_.-]+ for oper: \S.*$"),
    re.compile(
        r"^LoadLibrary failed\[filename=(?:[^\[\]]+[/\\])?nx_device[/\\]15\.0[/\\]shell[/\\]sdk[/\\]"
        r"external_renderer_ipc\.dll\] \[GetLastError\(\)=126\]$"
    ),
)
# MAA 正常退出（gui.log 有退出记录、进程已不在）前这段时间里的断连 [ERR] 是关模拟器 / 关 MAA 的连带现象
MAA_EXIT_GRACE = timedelta(seconds=60)
MAA_GUI_EXITED = ("Shutdown called by `OnClose`", "MaaAssistantArknights GUI exited")
MAA_GUI_STARTED = "MaaAssistantArknights GUI started"
# 只在干活时才出现的日志类告警：干净几轮后不清记录，冷却期内复发不重复建票（PX-2387）
COOLDOWN_STICKY_PREFIXES = ("maa:err:",)
STDERR_SUMMARY_CHARS = 300
# 服务端按同标题去重活跃票（PX-2547）：MAA 报错标题带分组哈希，各分组互不相同
ACTIVE_DUPLICATE_RE = re.compile(r"Active duplicate issue exists:\s*(PX-\d+)")
MAA_UNKNOWN_STALE = timedelta(hours=6)
SCROLL_ERROR = "GameStuckError: Scroll drag page error."
STALLED_REASONS = {
    "task_error", "heartbeat_expired", "heartbeat_absent",
}
# WebUI 不可用说明 ALAS / Launcher 没在跑：心跳必然停在旧日志、模拟器也多半没人拉起，
# 这些都是 alas:webui_down 的衍生现象，不再单独建票（PX-2385）。
WEBUI_DERIVED_REASONS = {"heartbeat_expired", "heartbeat_absent"}
HOST_ALERTS = {"alas:webui_down", "alas:ssh_unreachable"}
WAKE_STARTED = "[AzurPilot] 长时间等待后启动模拟器"
WARMUP_DONE = "[预热] 提前启动完成"
TASK_STARTED = "[AzurPilot] 调度器: 开始任务"
SCHEDULER_STARTED = "[AzurPilot] 启动调度器循环:"
# WebUI 手动停止后 module/runtime/scheduler_stop.py 写的收尾块（PX-2452）：调度器已干净退出，心跳停更是预期。
MANUAL_STOP_MARKERS = ("手动停止收尾", "[WebUI-停止收尾]", "[停止后操作]")
MANUAL_STOP_EMULATOR_CLOSED = ("[停止后操作] close_emulator", "[WebUI-停止收尾] 模拟器已关闭")
# 停止收尾之后再出现这些，说明调度器又跑起来了，手动停止抑制立刻失效。
SCHEDULER_ACTIVE_MARKERS = (SCHEDULER_STARTED, TASK_STARTED, "<<< 应用重启 >>>",
                            WAKE_STARTED, WARMUP_DONE)
# 每个 worker（调度器循环或 WebUI 单独跑的任务）构造 AzurLaneAutoScript 时写 logger.hr('Start', level=0)。
WORKER_START_BANNER = "START"
# process_manager._run_process() 在 worker 正常结束时写的标记（如 `[alas] exited. Reason: Finish`）。
WORKER_FINISHED = "exited. Reason: Finish"
TASK_ENDED = "[AzurPilot] 调度器: 结束任务"
# 任务内部会打 ERROR、但任务照常结束的已知提示（PX-3624），整行消息精确匹配：
# - 宿舍计划：目标舰娘的房间资源没下载，取消下载弹窗后跳过互动，每天 14:00 一次
TASK_BENIGN_ERROR_RE = re.compile(r"\[宿舍计划-互动\] 无法进入 .+ 的房间，请先下载所需资源")
TASK_ERROR_LINE_RE = re.compile(r"\| (?:ERROR|CRITICAL) \| (?P<message>.*)$")
# 与 alas_maintenance_probe.TASK_ERROR_PATTERNS 对应：不带 ERROR 级别也会让探针报 task_error 的内容。
TASK_ERROR_MARKERS = ("[错误]", "GameStuckError")
# ServerChecker 维护等待识别（PX-2945）：参考 module/server_checker.py 与 alas.py:3091-3097。
# 仅在尾部停在配对的「暂不可用 + 将在 <N>s 后重试」且未超 N + 300s 时抑制 heartbeat_expired 与进入前遗留的 task_error。
SERVER_UNAVAILABLE_RE = re.compile(
    r'\[服务器检查\] 服务器 "[^"\r\n]+" 暂不可用（(?:游戏网关 )?(?P<status>maintenance|unopened|unknown)）。'
)
SERVER_AVAILABLE_RE = re.compile(r'\[服务器检查\] 服务器 "[^"\r\n]+" 可用（[^）\r\n]+）。')
SERVER_RETRY_RE = re.compile(r"服务器检查器将在 (\d+)s 后重试。")
SERVER_RECOVERED = "[AzurPilot] 服务器或网络已恢复。重启游戏客户端"
SERVER_WAIT_IGNORED_MARKERS = (
    "网络时间已校准:",
    "NTP 校时失败，",
    "NTP 后台线程启动失败，",
    "[日报]",
    "| INFO | 推送通知成功",
)
SERVER_WAIT_GRACE = timedelta(seconds=300)
SERVER_RETRY_MAX_SECONDS = 3600
SERVER_MAINTENANCE_SUPPRESSED_REASONS = frozenset({"heartbeat_expired", "task_error"})
# 实例日志 / 归档：2026-11-30_alas.txt、bak/2026-11-30_alas.zip、bak/2026-11-24~2026-11-30_alas.tar.bz2
INSTANCE_LOG_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:~(\d{4}-\d{2}-\d{2}))?_(.+?)(\.txt|\.zip|\.tar\.\w+)$")


class PatrolCommandError(RuntimeError):
    pass


def sanitize(text: str) -> str:
    return SECRET_RE.sub(lambda m: m.group(1) + "=<redacted>", text)


def log(msg: str) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")
    try:
        if LOG_PATH.stat().st_size > LOG_RETENTION_BYTES:
            data = LOG_PATH.read_bytes()[-LOG_RETENTION_BYTES // 2:]
            LOG_PATH.write_bytes(data)
    except OSError:
        pass


def tail_text(path: Path, max_bytes: int = 2_000_000) -> list[str]:
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        data = f.read()
    return data.decode("utf-8", errors="replace").splitlines()


def fingerprint(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def finding(key: str, severity: str, title: str, detail: str, actions: list[str]) -> dict[str, Any]:
    return {"fingerprint": fingerprint(key), "key": key, "severity": severity, "title": title,
            "detail": sanitize(detail), "actions": actions}


def log_group(message: str) -> str:
    return hashlib.sha256(sanitize(message).encode("utf-8")).hexdigest()[:16]


def parse_log_time(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


# ---------------------------------------------------------------- ALAS
def scheduler_wait(log_lines: list[str]) -> tuple[datetime | None, bool]:
    emulator_closed = None
    for line in reversed(log_lines[-200:]):
        # 新 worker / 调度器启动后，上一个调度器的等待和关模拟器记录都作废（PX-2452 QA-001）。
        if TASK_STARTED in line or SCHEDULER_STARTED in line or is_worker_start(line):
            break
        if WARMUP_DONE in line:
            emulator_closed = False
        elif emulator_closed is None and WAKE_STARTED in line:
            break
        elif emulator_closed is None and "[AzurPilot] 等待期间已关闭模拟器" in line:
            emulator_closed = True
        m = WAIT_RE.search(line)
        if m:
            target = parse_log_time(m.group(1))
            if target is not None:
                return target, bool(emulator_closed)
    return None, False


def scheduler_is_sleeping(log_lines: list[str], now: datetime) -> bool:
    target, _ = scheduler_wait(log_lines)
    return target is not None and target + timedelta(minutes=5) > now


def is_worker_start(line: str) -> bool:
    return line.strip() == WORKER_START_BANNER


def is_scheduler_activity(line: str) -> bool:
    return (is_worker_start(line) or WAIT_RE.search(line) is not None
            or any(marker in line for marker in SCHEDULER_ACTIVE_MARKERS))


def server_maintenance_wait(log_lines: list[str], now: datetime) -> tuple[datetime, int, str] | None:
    """实例当前是否处于合法且未超时的服务器维护等待期，返回 (重试日志时间, 退避秒数, 状态)。

    仅当日志尾部停在配对的「[服务器检查] 服务器 "..." 暂不可用（...）。」与
    「服务器检查器将在 <N>s 后重试。」（中间或之后允许空行及 NTP 校时、[日报] 后台线程等非状态辅助行），
    之后未出现恢复信号、新调度/任务活动、手动停止或其它实质日志，且距离重试日志时间戳
    尚未超过 N + SERVER_WAIT_GRACE（300s）时才判定生效。
    """
    retry_ts: datetime | None = None
    retry_seconds: int | None = None
    pending_continuation = False
    for line in reversed(log_lines):
        if not line.strip():
            continue
        if (is_scheduler_activity(line) or SERVER_RECOVERED in line or WORKER_FINISHED in line
                or any(marker in line for marker in MANUAL_STOP_MARKERS)
                or SERVER_AVAILABLE_RE.search(line) is not None):
            return None
        ts_match = LINE_TS_RE.match(line)
        if not ts_match:
            pending_continuation = True
            continue
        if ("| ERROR |" not in line and "| CRITICAL |" not in line
                and any(marker in line for marker in SERVER_WAIT_IGNORED_MARKERS)):
            pending_continuation = False
            continue
        if pending_continuation:
            return None
        line_ts = parse_log_time(ts_match.group(1))
        if line_ts is None:
            return None
        if retry_ts is None:
            retry_match = SERVER_RETRY_RE.search(line)
            if not retry_match:
                return None
            seconds = parse_decimal_int(retry_match.group(1))
            if seconds is None or not 0 < seconds <= SERVER_RETRY_MAX_SECONDS:
                return None
            retry_ts, retry_seconds = line_ts, seconds
            continue
        unavail_match = SERVER_UNAVAILABLE_RE.search(line)
        if not unavail_match:
            return None
        if abs(retry_ts - line_ts) > timedelta(seconds=60):
            return None
        assert retry_seconds is not None
        if retry_ts > now + timedelta(minutes=1):
            return None
        if now - retry_ts <= timedelta(seconds=retry_seconds) + SERVER_WAIT_GRACE:
            return retry_ts, retry_seconds, unavail_match.group("status")
        return None
    return None


def strip_finished_standalone_tasks(log_lines: list[str]) -> list[str]:
    """去掉日志末尾已经正常结束的独立任务段（QA-004）。

    一段 = START 横幅 ... `exited. Reason: Finish`，中间没有调度器启动 / 开始任务 / 停止收尾。
    这种 worker 跑完就退出，实例回到它之前的状态；调度器循环退出（如账号需要登录）不算，照常告警。
    """
    end = len(log_lines)
    while True:
        j = end - 1
        while j >= 0 and not LINE_TS_RE.match(log_lines[j]) and not is_worker_start(log_lines[j]):
            j -= 1
        if j < 0 or WORKER_FINISHED not in log_lines[j]:
            return log_lines[:end]
        k = j - 1
        while k >= 0 and not is_worker_start(log_lines[k]):
            line = log_lines[k]
            if SCHEDULER_STARTED in line or TASK_STARTED in line or any(m in line for m in MANUAL_STOP_MARKERS):
                return log_lines[:end]
            k -= 1
        if k < 0:
            return log_lines[:end]
        end = k


def manual_stop_state(log_lines: list[str]) -> tuple[bool, bool]:
    """(是否处于 WebUI 手动停止, 停止收尾是否关了模拟器)。

    日志最后一段必须是停止收尾块：收尾块最后一行之后不能再有任何带时间戳的日志
    （WebUI 单独跑的仓库统计等任务不走调度器循环，只能靠「有新日志」判断，QA-003），
    也不能有 worker 启动横幅 / 调度器启动 / 开始任务 / 等待 / 应用重启。
    收尾块内部（如返回主页面时的点击）的日志在最后一个收尾标记之前，不算新活动。
    停止之后又单独跑完的任务先剥掉，回到停止状态（QA-004）；没跑完的照算新活动。
    """
    stripped = strip_finished_standalone_tasks(log_lines)
    # 停止后又跑过任务，模拟器已被重新用过，停止时「已关模拟器」不再作数。
    emulator_reused = len(stripped) != len(log_lines)
    log_lines = stripped
    last = None
    for i in range(len(log_lines) - 1, -1, -1):
        line = log_lines[i]
        if is_scheduler_activity(line):
            return False, False
        if any(marker in line for marker in MANUAL_STOP_MARKERS):
            last = i
            break
        if LINE_TS_RE.match(line):
            return False, False
    if last is None:
        return False, False
    closed = False
    for line in reversed(log_lines[:last + 1]):
        if is_scheduler_activity(line):
            break
        if any(marker in line for marker in MANUAL_STOP_EMULATOR_CLOSED):
            closed = True
    return True, closed and not emulator_reused


def alas_log_lines(root: Path, instance: str, now: datetime, override: Path | None) -> list[str]:
    days = (now - timedelta(days=1), now)
    paths = (override,) if override else tuple(root / "log" / f"{day:%Y-%m-%d}_{instance}.txt" for day in days)
    return [line for path in paths if path.is_file() for line in tail_text(path)]


def _archived_tail(path: Path, instance: str, max_bytes: int = 2_000_000) -> list[str]:
    """只读取归档包里日期最新的那份实例日志尾部。"""
    suffix = f"_{instance}.txt"
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            names = sorted(n for n in archive.namelist() if Path(n).name.endswith(suffix))
            data = archive.read(names[-1]) if names else b""
    else:
        with tarfile.open(path, "r:*") as archive:
            members = sorted((m for m in archive.getmembers() if m.isfile() and m.name.endswith(suffix)),
                             key=lambda m: Path(m.name).name)
            handle = archive.extractfile(members[-1]) if members else None
            data = handle.read() if handle else b""
    return data[-max_bytes:].decode("utf-8", errors="replace").splitlines()


def latest_instance_log_lines(root: Path, instance: str, now: datetime) -> list[str]:
    """近两天没有实例日志时（如手动停止好几天、旧日志已归档），读最近一份更早的实例日志，含 log/bak 归档。

    手动停止后实例不再写日志，停止收尾块只留在当时那份日志里；不读它就会在日期翻页后重新误报（QA-002）。
    """
    best: tuple[tuple[str, bool], Path] | None = None
    today = f"{now:%Y-%m-%d}"
    for directory in (root / "log", root / "log" / "bak"):
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            m = INSTANCE_LOG_RE.match(path.name)
            if not m or m.group(3) != instance:  # bak/ 里也可能是 copy 模式留下的 .txt
                continue
            day = m.group(2) or m.group(1)
            rank = (day, m.group(4) == ".txt")
            if day <= today and (best is None or rank > best[0]):
                best = (rank, path)
    if best is None:
        return []
    path = best[1]
    try:
        return tail_text(path) if path.suffix == ".txt" else _archived_tail(path, instance)
    except (OSError, EOFError, zipfile.BadZipFile, tarfile.TarError):
        return []


def only_benign_task_errors(log_lines: list[str]) -> bool:
    """最近一个任务只报过已知无害的 ERROR，且报错后已正常结束。

    只看探针同样读取的最后 200 行；遇到任何其它报错，或任务还没结束，都返回 False 照常告警。
    """
    ended = False
    found = False
    for line in reversed(log_lines[-200:]):
        if TASK_STARTED in line:
            break
        if TASK_ENDED in line:
            ended = True
            continue
        m = TASK_ERROR_LINE_RE.search(line)
        if m and ended and TASK_BENIGN_ERROR_RE.fullmatch(m["message"].strip()):
            found = True
        elif m or any(marker in line for marker in TASK_ERROR_MARKERS):
            return False
    return found


def stuck_findings(log_lines: list[str], now: datetime) -> list[dict[str, Any]]:
    """窗口内重复出现「游戏状态无法推进」，按异常文本归类。"""
    cutoff = now - timedelta(minutes=STUCK_WINDOW_MIN)
    groups: dict[str, tuple[str, int]] = {}
    pending = False
    for line in log_lines:
        m = LINE_TS_RE.match(line)
        if m:
            cur_ts = parse_log_time(m.group(1))
            pending = (cur_ts is not None and cutoff <= cur_ts <= now
                       and "游戏状态无法推进" in line and "ERROR" in line)
            continue
        if pending and line.startswith("异常："):
            exc = line.removeprefix("异常：").strip()
            group = log_group(exc)
            if exc == SCROLL_ERROR:
                label = SCROLL_ERROR
            else:
                label = "GameTooManyClickError" if exc.startswith("GameTooManyClickError:") else "GameStuckError"
            groups[group] = (label, groups.get(group, (label, 0))[1] + 1)
            pending = False
    out = []
    for group, (label, n) in groups.items():
        if n >= STUCK_MIN_COUNT:
            out.append(finding(
                f"alas:stuck:{group}", "WARNING",
                f"[AzurPilot] ALAS 重复卡住：{label}",
                f"最近 {STUCK_WINDOW_MIN} 分钟「游戏状态无法推进」出现 {n} 次，异常：{label}。"
                "详细信息见本地 ALAS 日志。",
                ["对照 PX-2039 里的归因，判断是不是脚本 bug；是脚本 bug 就开修复票并在独立 worktree 修。",
                 "不要重启 ALAS 或模拟器（第一阶段不做自动恢复）。"]))
    return out


def instance_serial(root: Path, instance: str) -> str | None:
    """只读取实例配置里的 Alas.Emulator.Serial；读不到、为空或为 auto 时返回 None。"""
    try:
        config = json.loads((root / "config" / f"{instance}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    emulator = (config.get("Alas") or {}).get("Emulator") if isinstance(config, dict) else None
    serial = emulator.get("Serial") if isinstance(emulator, dict) else None
    if not isinstance(serial, str) or serial.strip().lower() in {"", "auto"}:
        return None
    return serial.strip()


def parse_decimal_int(text: str) -> int | None:
    """只解析非负十进制数字串；非十进制或超过 Python int() 位数限制返回 None。"""
    if not text.isdecimal():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def port_number(text: str) -> int | None:
    """端口文本 → 1~65535 的整数；全角数字、前导零照常认，认不了返回 None。

    只认 str.isdecimal()（Unicode 十进制数字），并用 parse_decimal_int 拦截超长数字触发的
    ValueError，避免整轮巡检崩掉（PX-2555）。
    """
    number = parse_decimal_int(text)
    return number if number is not None and 0 < number < 65536 else None


def revise_serial(serial: str) -> str:
    """与 module/device/connection_attr.py 的 revise_serial 同规则：修正手填串口的常见笔误。

    数字判断统一走 parse_decimal_int，`1644²` 或超长数字等认不了的写法原样留给 adb_serial 回退（PX-2555）。
    """
    serial = serial.strip().replace(" ", "")
    serial = serial.replace("。", ".").replace("，", ".").replace(",", ".").replace("：", ":")
    serial = serial.replace("127.0.0.1.", "127.0.0.1:")
    if "." in serial:
        left, _, right = serial.partition(".")
        left_num, right_num = parse_decimal_int(left), parse_decimal_int(right)
        if left_num is not None and right_num is not None and 5500 < left_num < 6000 and 16300 < right_num < 20000:
            serial = right
    num = parse_decimal_int(serial)
    if num is not None and 1000 < num < 65536:
        serial = f"127.0.0.1:{num}"
    if "模拟" in serial:
        m = re.search(r"(127\.\d+\.\d+\.\d+:\d+)", serial)
        if m:
            serial = m.group(1)
    serial = serial.replace("12127.0.0.1", "127.0.0.1")
    return serial.replace("auto127.0.0.1", "127.0.0.1").replace("autoemulator", "emulator")


def serial_pair(serial: str) -> set[str]:
    """同 module/device/method/utils.py 的 get_serial_pair：127.0.0.1:5555+X 与 emulator-5554+X 是同一台设备。"""
    for prefix, offset in (("127.0.0.1:", 0), ("emulator-", 1)):
        rest = serial.removeprefix(prefix)
        if rest != serial:
            num = parse_decimal_int(rest)
            if num is not None and 0 <= num + offset - 5555 <= 64:
                port = num + offset
                return {f"127.0.0.1:{port}", f"emulator-{port - 1}"}
    return {serial}


def bluestacks_hyperv_serial(selector: str) -> str | None:
    """只读注册表 / bluestacks.conf 找蓝叠 Hyper-V 的动态 ADB 端口（规则同 connection_attr.py）。

    找不到或读不了返回 None；不连 adb、不写任何东西。
    """
    try:
        import winreg
        if selector.startswith("bluestacks4-hyperv"):
            folder = "Android" if selector == "bluestacks4-hyperv" else f"Android_{selector[19:]}"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                rf"SOFTWARE\BlueStacks_bgp64_hyperv\Guests\{folder}\Config") as key:
                port = str(winreg.QueryValueEx(key, "BstAdbPort")[0])
        else:
            suffix = "" if selector == "bluestacks5-hyperv" else "_" + re.escape(selector[19:])
            directory = None
            for name in (r"SOFTWARE\BlueStacks_nxt", r"SOFTWARE\BlueStacks_nxt_cn"):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, name) as key:
                        directory = winreg.QueryValueEx(key, "UserDefinedDir")[0]
                    break
                except OSError:
                    continue
            if directory is None:
                return None
            content = (Path(directory) / "bluestacks.conf").read_text(encoding="utf-8")
            m = re.search(rf'bst\.instance\.(?:Nougat64|Pie64|Rvc64){suffix}\.status\.adb_port="(\d+)"', content)
            if m is None:
                return None
            port = m.group(1)
    except (ImportError, OSError, ValueError):
        return None
    return f"127.0.0.1:{port}"


def adb_serial(serial: str) -> str | None:
    """把实例配置的 Serial 换成 adb devices 里会出现的真实 serial；换不出来返回 None（回退探针结果）。

    蓝叠 Hyper-V、WSA 填的是选择器而不是 serial，运行时才解析成 127.0.0.1:<port>（PX-2385 QA-003）。
    """
    serial = revise_serial(serial)
    if "bluestacks4-hyperv" in serial or "bluestacks5-hyperv" in serial:
        resolved = bluestacks_hyperv_serial(serial)
        return canonical_serial(resolved) if resolved else None
    if serial.startswith("wsa"):
        return "127.0.0.1:58526"
    if not serial or serial.lower() == "auto" or serial == "azurpilot_android" or "://" in serial:
        return None
    return canonical_serial(serial)


def canonical_serial(serial: str) -> str | None:
    """把端口规范成 adb devices 的写法（ASCII 十进制、无前导零）；端口认不了返回 None 回退探针结果。

    `127.0.0.1:１６４４８`、`127.0.0.1:016448` → `127.0.0.1:16448`；`127.0.0.1:1644²`、空端口、越界、
    纯数字或带符号数字（如 `-1`、`0`、`70000`）→ None。
    adb 列出的 serial 都是 ASCII，规范后还带非 ASCII 字符的也比对不上，同样回退（PX-2555）。
    """
    host, sep, port = serial.rpartition(":")
    if sep:
        number = port_number(port)
        if not host or number is None:
            return None
        serial = f"{host}:{number}"
    elif serial.startswith("emulator-"):
        number = port_number(serial.removeprefix("emulator-"))
        if number is None:
            return None
        serial = f"emulator-{number}"
    elif serial.lstrip("+-").isdecimal():
        return None
    return serial if serial.isascii() else None


def emulator_online(summary: dict[str, Any], serial: str | None) -> bool:
    """实例对应的模拟器是否在线。

    探针默认 serial=auto，只要有任意一台设备在线就报 online；同机还开着别的模拟器
    （如明日方舟）时会掩盖本实例模拟器掉线。配置了串口时先换成真实 adb serial，
    再在 devices_found 里核对（含 127.0.0.1:5555 / emulator-5554 这类配对）；换不出来沿用探针结果。
    """
    emu = summary.get("emulator") or {}
    devices = emu.get("devices_found")
    resolved = adb_serial(serial) if serial else None
    if resolved is None or not isinstance(devices, list):
        return bool(emu.get("online", True))
    names = serial_pair(resolved)
    return any(isinstance(d, dict) and d.get("serial") in names and d.get("state") == "device"
               for d in devices)


def alas_findings(summary: dict[str, Any], lines: list[str], now: datetime,
                  serial: str | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    state = summary.get("state")
    reasons = sorted({reason for reason in (summary.get("stalled_reasons") or [])
                      if isinstance(reason, str) and reason in STALLED_REASONS})
    webui_ok = (summary.get("webui") or {}).get("available", True)
    emu_ok = emulator_online(summary, serial)
    target, emulator_closed = scheduler_wait(lines)
    manual_stop, stop_closed_emulator = manual_stop_state(lines)
    maintenance_wait = server_maintenance_wait(lines, now)
    # 手动停止后调度器不会再按计划拉起模拟器，等待期间关掉的模拟器也一直算预期关闭。
    stop_closed_emulator = manual_stop and (stop_closed_emulator or emulator_closed)
    expected_offline = (emulator_closed and target is not None and target > now) or stop_closed_emulator

    if "heartbeat_expired" in reasons and scheduler_is_sleeping(lines, now):
        log("ALAS 心跳过期，但调度器在合法等待，不告警")
        reasons.remove("heartbeat_expired")
    if "task_error" in reasons and only_benign_task_errors(lines):
        log("ALAS 最近任务只有已知无害的报错且已正常结束，不告警 task_error")
        reasons.remove("task_error")
    hidden = [reason for reason in reasons if reason in WEBUI_DERIVED_REASONS] if manual_stop else []
    if hidden:
        # 停止后日志不再更新，心跳会先过期、旧日志归档后还会变成缺失，两种都是预期（QA-002）。
        log("ALAS 已通过 WebUI 手动停止，不告警心跳：" + ",".join(hidden))
        reasons = [reason for reason in reasons if reason not in WEBUI_DERIVED_REASONS]
    maintenance_hidden = (
        [reason for reason in reasons if reason in SERVER_MAINTENANCE_SUPPRESSED_REASONS]
        if maintenance_wait is not None else []
    )
    if maintenance_hidden:
        retry_ts, retry_seconds, status = maintenance_wait
        log(
            f"ALAS 正在等待服务器维护结束（状态={status}，{retry_ts:%H:%M:%S} 计划 {retry_seconds}s 后重试），"
            f"不告警：{','.join(maintenance_hidden)}"
        )
        reasons = [reason for reason in reasons if reason not in SERVER_MAINTENANCE_SUPPRESSED_REASONS]
    if stop_closed_emulator and not emu_ok:
        log("ALAS 手动停止时已关闭模拟器，不告警模拟器掉线")
    # WebUI 离线只隐藏衍生原因，不能让同一个故障换指纹绕过冷却。
    stalled_key = "alas:stalled:" + ",".join(reasons)
    if not webui_ok:
        out.append(finding("alas:webui_down", "WARNING", "[AzurPilot] ALAS WebUI 健康探针失败",
                           "WebUI /healthz 不可用，详细信息见本地探针输出。",
                           ["确认 alas-launcher 进程是否还在；只读检查，不要重启。"]))
        derived = [reason for reason in reasons if reason in WEBUI_DERIVED_REASONS]
        if derived or not emu_ok:
            log("ALAS WebUI 不可用，不再单独告警衍生现象：" + ",".join(derived + ([] if emu_ok else ["emulator_offline"])))
        reasons = [reason for reason in reasons if reason not in WEBUI_DERIVED_REASONS]
    if not emu_ok and not expected_offline and webui_ok:
        detail = (f"实例配置的模拟器 {serial} 不在 adb 在线设备里，详细信息见本地探针输出。" if serial
                  else "adb 未检测到在线设备，详细信息见本地探针输出。")
        out.append(finding("alas:emulator_offline", "WARNING", "[AzurPilot] 模拟器 ADB 不在线", detail,
                           ["确认 MuMu 是否被手动关闭或崩溃；需要 Andrew 在场时再处理。"]))
    if "ssh_unreachable" in (summary.get("stalled_reasons") or []):
        out.append(finding("alas:ssh_unreachable", "WARNING", "[AzurPilot] ALAS SSH 端口无法连接",
                           "SSH 端口连接失败，详细信息见本地探针输出。",
                           ["检查 SSH 服务状态和网络；不要自动重启服务。"]))
    if state in ("stalled", "degraded") and reasons:
        out.append(finding(
            stalled_key, "WARNING",
            "[AzurPilot] ALAS 实例运行受阻：" + ",".join(reasons),
            f"state={state}，原因={','.join(reasons)}。详细信息见本地探针输出。",
            ["在 WebUI 和日志里对照状态；若调度器死锁，需 Andrew 手动退出并重开 Launcher。"]))
    out.extend(stuck_findings(lines, now))
    return out


def run_probe(timezone_offset: str, instance: str) -> dict[str, Any]:
    py = ALAS_ROOT / ".venv" / "Scripts" / "python.exe"
    cmd = [str(py if py.exists() else sys.executable), "-B",
           str(ALAS_ROOT / "dev_tools" / "alas_maintenance_probe.py"),
           "--live", "--alas-root", str(ALAS_ROOT), f"--instance={instance}",
           f"--timezone-offset={timezone_offset}"]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding="utf-8", timeout=60,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        raise PatrolCommandError(f"probe exit {proc.returncode}")
    return json.loads(proc.stdout)["summary"]


# ---------------------------------------------------------------- MAA
def is_benign_maa_error(msg: str) -> bool:
    text = msg.strip()
    return text in MAA_BENIGN_ERRORS or any(pattern.fullmatch(text) for pattern in MAA_BENIGN_PATTERNS)


def maa_findings(maa_log: Path | None, now: datetime, window_min: int = 30) -> list[dict[str, Any]]:
    """MAA：运行状态（进程在跑但日志停更）和近期 [ERR] 行。MAA 没开不算故障。"""
    if not maa_log or not maa_log.exists():
        return []
    lines = tail_text(maa_log, 500_000)
    running = maa_process_running()
    exited_at = None if running else maa_normal_exit_time(maa_log.parent / "gui.log")
    cutoff = now - timedelta(minutes=window_min)
    errs: dict[str, int] = {}
    for line in lines:
        m = MAA_TS_RE.match(line)
        if not m or "[ERR]" not in line:
            continue
        event_time = parse_log_time(m.group(1))
        if event_time is None or not cutoff <= event_time <= now:
            continue
        if exited_at is not None and exited_at - MAA_EXIT_GRACE <= event_time <= exited_at:
            continue
        msg = re.sub(r"\[P\w+\]\[T\w+\]\s*", "", line.split("[ERR]", 1)[1])
        if is_benign_maa_error(msg):
            continue
        group = log_group(re.sub(r"\d+", "N", sanitize(msg)))
        errs[group] = errs.get(group, 0) + 1
    out = []
    for group, n in errs.items():
        out.append(finding(f"maa:err:{group}", "WARNING", maa_err_title(group),
                           f"最近 {window_min} 分钟 asst.log 同类 ERR 出现 {n} 次，详细信息见本地 MAA 日志。",
                           ["对照 MAA 当前任务；只读排查，不要重启 MAA。"]))
    if running:
        stale = maa_stale_finding(maa_log, lines, now)
        if stale:
            out.append(stale)
    return out


def maa_err_title(group: str) -> str:
    """每个 maa:err 分组一个固定标题：同组各轮相同，不同组互不相同（PX-2547）。

    只带分组哈希、不带报错原文：日志内容不出本机（见 test_log_payloads_are_not_exported），
    对应原文按哈希在本地 asst.log 里查。用完整分组哈希、不截短：标题与分组一一对应，
    否则前缀相同的两组会撞成同一标题，后一组被当成 duplicate 吞掉（PX-2547 F1）。
    """
    return f"[AzurPilot] MAA 日志报错（分组 {group}）"


def maa_normal_exit_time(gui_log: Path) -> datetime | None:
    """gui.log 最后一条启动 / 退出记录是正常退出时返回退出时间；之后又启动过、或没有记录（含崩溃）返回 None。"""
    if not gui_log.is_file():
        return None
    for line in reversed(tail_text(gui_log, 200_000)):
        m = MAA_FULL_TS_RE.match(line)
        if not m:
            continue
        if MAA_GUI_STARTED in line:
            return None
        if any(marker in line for marker in MAA_GUI_EXITED):
            return parse_log_time(m.group(1)[:19])
    return None


def maa_run_state(asst_lines: list[str], gui_lines: list[str]) -> tuple[str, datetime | None]:
    """MAA 当前是 busy / idle / unknown，以及这条状态信号的时间。

    取两份日志里时间最晚的那条运行状态信号。
    asst.log：任务链 / 子任务回调表示在跑；AllTasksCompleted、TaskChainStopped 表示整轮收尾。
    gui.log：RunningState 的 Idle 切换与「Idle state confirmed」。两份日志都没有信号时是 unknown。
    """
    latest: tuple[str, str] | None = None
    for lines, signal in ((asst_lines, _asst_signal), (gui_lines, _gui_signal)):
        for line in reversed(lines):
            m = MAA_FULL_TS_RE.match(line)
            state = signal(line) if m else None
            if m and state:
                if latest is None or m.group(1) > latest[0]:
                    latest = (m.group(1), state)
                break
    if latest is None:
        return "unknown", None
    return latest[1], parse_log_time(latest[0][:19])


def _asst_signal(line: str) -> str | None:
    m = MAA_CALLBACK_RE.search(line)
    if not m:
        return None
    if m.group(1) in MAA_IDLE_CALLBACKS:
        return "idle"
    return "busy" if m.group(1) in MAA_BUSY_CALLBACKS else None


def _gui_signal(line: str) -> str | None:
    if "[RunningState]" not in line:
        return None
    if "Idle: false to true" in line or "Idle state confirmed" in line:
        return "idle"
    return "busy" if "Idle: true to false" in line else None


def maa_stale_finding(maa_log: Path, asst_lines: list[str], now: datetime) -> dict[str, Any] | None:
    """MAA 进程在跑时判断日志停更是否异常。

    - 整轮已收尾（idle）：定时任务之间本来就静默 8~10 小时，不告警。
    - 任务进行中（busy）：MAA 跑任务时每秒都写 asst.log，停更超过 MAA_BUSY_STALE 即视为卡住。
    - 两份日志都看不出状态（unknown，含 gui.log 缺失且 asst.log 尾部没有回调）：退回 6 小时兜底。
    TaskChainError 不在这里告警：MAA 会跳过出错的任务链继续跑完一轮，最后仍以 AllTasksCompleted 收尾，
    多是关卡过期等配置问题；巡检只看「是否卡死」和 asst.log 的 [ERR] 行。
    """
    gui_log = maa_log.parent / "gui.log"
    gui_lines = tail_text(gui_log, 500_000) if gui_log.is_file() else []
    state, signal_at = maa_run_state(asst_lines, gui_lines)
    if state == "idle":
        return None
    # gui.log 刚切到运行中时 asst.log 可能还停在上一轮，停更时长从两者较晚的那个算起
    last_activity = datetime.fromtimestamp(maa_log.stat().st_mtime)
    if signal_at is not None and signal_at > last_activity:
        last_activity = signal_at
    age = now - last_activity
    if state == "busy" and age > MAA_BUSY_STALE:
        return finding("maa:log_stale", "WARNING", "[AzurPilot] MAA 任务进行中但日志长时间无更新",
                       f"MAA 最后一条运行状态为任务进行中，asst.log 距今 {age}。",
                       ["确认 MAA 是否卡在某个任务上；只读排查，不要重启 MAA。"])
    if state == "unknown" and age > MAA_UNKNOWN_STALE:
        return finding("maa:log_stale", "INFO", "[AzurPilot] MAA 进程在运行但日志 6 小时无更新",
                       f"asst.log 距今 {age}，日志里没有可判断空闲或运行中的状态记录。",
                       ["确认 MAA 是否卡在某个任务上。"])
    return None


def maa_process_running() -> bool:
    try:
        # 按字节比对：tasklist 输出系统代码页（中文系统是 GBK），用 UTF-8 解码会在读线程里抛 UnicodeDecodeError
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq MAA.exe", "/NH"], capture_output=True,
                           timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return b"MAA.exe" in r.stdout
    except Exception:
        return False


# ---------------------------------------------------------------- state / dedup
def load_state(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {"open": {}}


def instance_fingerprint(instance: str, key: str) -> str:
    return fingerprint(f"{instance}\0{key}")


def normalize_legacy_key(key: str) -> list[str]:
    if key.startswith("alas:stuck:"):
        group = key.removeprefix("alas:stuck:")
        if not re.fullmatch(r"[0-9a-f]{16}", group):
            return ["alas:stuck:" + log_group(group)]
    if key.startswith("alas:stalled:"):
        reasons = set(key.removeprefix("alas:stalled:").split(","))
        split_keys = []
        if "webui_unavailable" in reasons:
            split_keys.append("alas:webui_down")
        if "emulator_offline" in reasons:
            split_keys.append("alas:emulator_offline")
        if "ssh_unreachable" in reasons:
            split_keys.append("alas:ssh_unreachable")
        instance_reasons = reasons & STALLED_REASONS
        if instance_reasons:
            split_keys.append("alas:stalled:" + ",".join(sorted(instance_reasons)))
        return split_keys
    return [key]


def merge_record(records: dict[str, Any], fp: str, record: dict[str, Any], key: str) -> None:
    if fp not in records or record["alerted_at"] > records[fp]["alerted_at"]:
        records[fp] = {**record, "key": key}


def prepare_state(state: dict[str, Any], legacy_instance: str | None) -> None:
    shared = state.setdefault("open", {})
    instances = state.setdefault("instances", {})
    legacy = state.setdefault("legacy_alas", {})
    for fp, record in list(shared.items()):
        key = record.get("key", "")
        if key.startswith("alas:") and key not in HOST_ALERTS:
            del shared[fp]
            for new_key in normalize_legacy_key(key):
                records = shared if new_key in HOST_ALERTS else legacy
                merge_record(records, fingerprint(new_key), record, new_key)
    for instance, instance_state in instances.items():
        records = instance_state.setdefault("open", {})
        for fp, record in list(records.items()):
            key = record.get("key", "")
            new_keys = normalize_legacy_key(key)
            if key not in HOST_ALERTS and new_keys == [key]:
                continue
            del records[fp]
            for new_key in new_keys:
                if new_key in HOST_ALERTS:
                    merge_record(shared, fingerprint(new_key), record, new_key)
                else:
                    merge_record(records, instance_fingerprint(instance, new_key), record, new_key)
    if legacy_instance is not None:
        records = instances.setdefault(legacy_instance, {}).setdefault("open", {})
        for record in legacy.values():
            key = record["key"]
            merge_record(records, instance_fingerprint(legacy_instance, key), record, key)
        legacy.clear()


def flap_cooldown_enabled() -> bool:
    """恢复后复发也受 24 小时冷却约束（P2-1）；默认开，ALAS_PATROL_FLAP_COOLDOWN=0/false/off 关。"""
    return os.environ.get(FLAP_COOLDOWN_ENV, "1").strip().lower() not in {"0", "false", "off", "no"}


def decide(findings: list[dict[str, Any]], state: dict[str, Any], now: datetime,
           deliver: Callable[[dict[str, Any]], None] | None = None,
           unobserved: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """返回本轮要新发的告警；就地更新 state。"""
    to_post = []
    seen = {f["fingerprint"] for f in findings}
    open_ = state.setdefault("open", {})
    # 恢复后留下的冷却记录（与 open 分开存，不影响 offline_stall_key / unobserved_keys 读 open）
    recovered = state.setdefault("recovered_cooldown", {})
    for fp in [fp for fp, rec in recovered.items()
               if now - datetime.fromisoformat(rec["alerted_at"]) >= timedelta(hours=COOLDOWN_HOURS)]:
        del recovered[fp]
    flap = flap_cooldown_enabled()
    for f in findings:
        rec = open_.get(f["fingerprint"])
        if rec:
            rec["last_seen"] = now.isoformat(timespec="seconds")
            rec["clean_runs"] = 0
            last_alert = datetime.fromisoformat(rec["alerted_at"])
            if now - last_alert < timedelta(hours=COOLDOWN_HOURS):
                continue
            if deliver:
                deliver(f)
            rec["alerted_at"] = now.isoformat(timespec="seconds")
            to_post.append(f)
        else:
            cooled = recovered.pop(f["fingerprint"], None) if flap else None
            if cooled:
                # 同一指纹已恢复、又在冷却期内复发：不再建票，记录继续按原建票时间计冷却。
                hours = (now - datetime.fromisoformat(cooled["alerted_at"])).total_seconds() / 3600
                log(f"冷却期内复发，不重复建票 {f['fingerprint']} {f['title']}（距上次建票 {hours:.1f} 小时）")
                open_[f["fingerprint"]] = {"key": f["key"], "first_seen": now.isoformat(timespec="seconds"),
                                           "last_seen": now.isoformat(timespec="seconds"),
                                           "alerted_at": cooled["alerted_at"], "clean_runs": 0}
                continue
            if deliver:
                deliver(f)
            open_[f["fingerprint"]] = {"key": f["key"], "first_seen": now.isoformat(timespec="seconds"),
                                       "last_seen": now.isoformat(timespec="seconds"),
                                       "alerted_at": now.isoformat(timespec="seconds"), "clean_runs": 0}
            to_post.append(f)
    for fp in list(open_):
        if fp not in seen and open_[fp]["key"] not in unobserved:
            open_[fp]["clean_runs"] = open_[fp].get("clean_runs", 0) + 1
            if open_[fp]["clean_runs"] >= RECOVER_AFTER_CLEAN_RUNS and not cooldown_sticky(open_[fp], now):
                if flap and now - datetime.fromisoformat(open_[fp]["alerted_at"]) < timedelta(hours=COOLDOWN_HOURS):
                    recovered[fp] = {"key": open_[fp]["key"], "alerted_at": open_[fp]["alerted_at"]}
                del open_[fp]
    return to_post


def cooldown_sticky(record: dict[str, Any], now: datetime) -> bool:
    """MAA [ERR] 只在刷图时出现，30 分钟窗口一过就「干净」；冷却期内保留记录，免得下一轮刷图再建票。"""
    return (record.get("key", "").startswith(COOLDOWN_STICKY_PREFIXES)
            and now - datetime.fromisoformat(record["alerted_at"]) < timedelta(hours=COOLDOWN_HOURS))


def unobserved_keys(summary: dict[str, Any], serial: str | None, records: dict[str, Any],
                    alerts: list[dict[str, Any]], maintenance_waiting: bool = False) -> frozenset[str]:
    """本轮看不到真实状态的实例级告警 key：这些记录不计恢复，免得清掉后对同一件事重发。

    - 模拟器不在线却没报 emulator_offline：合法关模拟器等待中，或 WebUI 离线时被抑制。
    - WebUI 离线：带心跳原因的 alas:stalled:* 记录（含 heartbeat_expired,task_error 这类组合 key）冻结，
      等 WebUI 恢复后再按真实心跳决定是恢复还是继续冷却。
    - 服务器维护等待：带 heartbeat_expired / task_error 的 alas:stalled:* 记录冻结，
      避免维护等待期间把仍在冷却中的旧故障清掉而在开服后立刻重发。
    """
    keys = set()
    if not emulator_online(summary, serial) and all(a["key"] != "alas:emulator_offline" for a in alerts):
        keys.add("alas:emulator_offline")
    frozen_reasons: set[str] = set()
    if not (summary.get("webui") or {}).get("available", True):
        frozen_reasons.update(WEBUI_DERIVED_REASONS)
    if maintenance_waiting:
        frozen_reasons.update(SERVER_MAINTENANCE_SUPPRESSED_REASONS)
    if frozen_reasons:
        for record in records.values():
            key = record.get("key", "")
            if key.startswith("alas:stalled:") and frozen_reasons & set(key.split(":", 2)[2].split(",")):
                keys.add(key)
    return frozenset(keys)


def stall_core(key: str) -> frozenset[str]:
    """alas:stalled:* 去掉心跳衍生原因后剩下的任务类原因。"""
    if not key.startswith("alas:stalled:"):
        return frozenset()
    return frozenset(key.removeprefix("alas:stalled:").split(",")) - WEBUI_DERIVED_REASONS


def offline_stall_key(key: str, records: dict[str, Any]) -> str:
    """WebUI 离线时，任务类原因相同、只差心跳原因的已有记录算同一件事，沿用它的 key。

    心跳在离线期间会自然从新鲜变成过期，不能因此让同一条 task_error 换指纹再建票（QA-001 / QA-002）。
    纯心跳记录没有任务类原因，不会压住离线期间新出现的 task_error。
    """
    core = stall_core(key)
    if not core:
        return key
    same = [r for r in records.values() if stall_core(r.get("key", "")) == core]
    return max(same, key=lambda r: r.get("alerted_at", ""))["key"] if same else key


def render(f: dict[str, Any]) -> str:
    acts = "\n".join(f"{i}. {a}" for i, a in enumerate(f["actions"], 1))
    instance = f"- ALAS 实例：{f['instance']}\n" if "instance" in f else ""
    return (f"## 现象\n{f['detail']}\n\n## 建议动作（只读，不自动恢复）\n{acts}\n\n"
            f"## 元数据\n- 指纹：`{f['fingerprint']}`（同一指纹 {COOLDOWN_HOURS} 小时内不重复建票）\n"
            f"- 来源：巡检任务 AI-ALAS-Patrol，来自 PX-2039\n{instance}- key：`{f['key']}`\n")


def post(f: dict[str, Any], dry_run: bool, state_dir: Path) -> None:
    body = render(f)
    if dry_run:
        print(f"[DRY-RUN] 将建票：{f['title']}\n{body}")
        return
    cli = os.environ.get("MULTICA_CLI_PATH") or r"C:\Users\Andrew\AppData\Local\Programs\@multicadesktop\resources\app.asar.unpacked\resources\bin\multica.exe"
    with TemporaryDirectory(dir=state_dir) as directory:
        desc = Path(directory) / "alert.md"
        desc.write_text(body, encoding="utf-8")
        r = subprocess.run([cli, "issue", "create", "--title", f["title"], "--description-file", str(desc),
                            "--allow-external-file", "--assignee", "领航员-TB", "--output", "json"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                           text=True, encoding="utf-8", errors="replace",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        reason = sanitize(" ".join((r.stderr or "").split()))[:STDERR_SUMMARY_CHARS]
        duplicate = ACTIVE_DUPLICATE_RE.search(reason)
        if duplicate and (f["key"].startswith("maa:err:") or f["key"] == "alas:webui_down"):
            # 旧票还开着：那张票就在跟踪这件事，记一笔照常进入冷却，不每轮 exit 1 重试。
            # 只认标题本机唯一的告警（maa:err 按分组、本机唯一的 WebUI）；实例级标题不含实例名，吞掉会静默另一个实例的真故障。
            log(f"已有活跃同标题票 {duplicate.group(1)}，视为已跟踪 {f['fingerprint']} {f['title']}")
            return
        raise PatrolCommandError(f"multica issue create exit {r.returncode}" + (f": {reason}" if reason else ""))
    log(f"已建票 {f['fingerprint']} {f['title']}")
    # 巡检用的是 Andrew 的登录，平台会把他当建票人订阅；票归 TB，别让它的进展进他收件箱（PX-827）。
    # 退订失败只记一笔：票已经建好，不能让本轮当失败重试。
    try:
        subprocess.run([cli, "issue", "subscriber", "remove", json.loads(r.stdout)["id"]],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        log(f"退订建票人失败 {f['fingerprint']} {type(e).__name__}")


# ---------------------------------------------------------------- main
def local_offset() -> str:
    off = datetime.now().astimezone().utcoffset() or timedelta(0)
    mins = int(off.total_seconds() // 60)
    sign = "+" if mins >= 0 else "-"
    return f"{sign}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"


def instance_name(value: str) -> str:
    name = value.strip()
    if name in {"", ".", ".."} or re.search(r"""[\\/:*?"'<>|\x00-\x1f]""", name):
        raise argparse.ArgumentTypeError("无效的 ALAS 实例名")
    return name


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="不建票，只打印")
    ap.add_argument("--fixture", type=Path, help='夹具 JSON：{"alas_summary":{...}}，跳过真实探针')
    ap.add_argument("--instance", type=instance_name, default=DEFAULT_INSTANCE,
                    help="ALAS 实例名（默认 %(default)s；旧实例可使用 alas）")
    ap.add_argument("--alas-log", type=Path, help="覆盖 ALAS 日志路径（默认读取该实例昨天和今天的日志）")
    ap.add_argument("--maa-log", type=Path, help="覆盖 MAA asst.log 路径")
    ap.add_argument("--state", type=Path, help="覆盖状态文件路径")
    ap.add_argument("--legacy-state-instance", type=instance_name,
                    help="只在已知旧状态所属实例时指定；否则保留旧记录而不跨实例抑制告警")
    ap.add_argument("--now", help="覆盖当前时间 YYYY-MM-DD HH:MM:SS（测试用）")
    args = ap.parse_args(argv)

    now = datetime.strptime(args.now, "%Y-%m-%d %H:%M:%S") if args.now else datetime.now()
    state_path = args.state or STATE_PATH
    try:
        lines = alas_log_lines(ALAS_ROOT, args.instance, now, args.alas_log)
        if not lines and args.alas_log is None:
            lines = latest_instance_log_lines(ALAS_ROOT, args.instance, now)
            if lines:
                log("近两天没有实例日志，改读最近一份更早的实例日志判断是否手动停止")
        maa_log = args.maa_log or MAA_ROOT / "debug" / "asst.log"
        if args.fixture:
            summary = json.loads(args.fixture.read_text(encoding="utf-8"))["alas_summary"]
        else:
            summary = run_probe(local_offset(), args.instance)
        serial = instance_serial(ALAS_ROOT, args.instance)
        state = load_state(state_path)
        prepare_state(state, args.legacy_state_instance)
        instance_state = state["instances"].setdefault(args.instance, {})
        webui_ok = (summary.get("webui") or {}).get("available", True)
        maintenance_waiting = server_maintenance_wait(lines, now) is not None
        instance_alerts = []
        host_alerts = maa_findings(maa_log, now)
        for alert in alas_findings(summary, lines, now, serial):
            if alert["key"] in HOST_ALERTS:
                host_alerts.append(alert)
            else:
                if not webui_ok:
                    alert["key"] = offline_stall_key(alert["key"], instance_state.get("open", {}))
                alert["instance"] = args.instance
                alert["fingerprint"] = instance_fingerprint(args.instance, alert["key"])
                instance_alerts.append(alert)
        unobserved = unobserved_keys(summary, serial, instance_state.get("open", {}), instance_alerts,
                                     maintenance_waiting=maintenance_waiting)
        save = not args.dry_run
        if save:
            state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            def deliver(alert: dict[str, Any]) -> None:
                post(alert, args.dry_run, state_path.parent)

            posted = len(decide(instance_alerts, instance_state, now, deliver, unobserved))
            posted += len(decide(host_alerts, state, now, deliver))
        finally:
            if save:
                with TemporaryDirectory(dir=state_path.parent) as directory:
                    pending_state = Path(directory) / "state.json"
                    pending_state.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
                    pending_state.replace(state_path)
        log(f"ok findings={len(instance_alerts) + len(host_alerts)} posted={posted} dry_run={args.dry_run}")
        return 0
    except Exception as exc:  # 巡检自己坏了也要留痕，退出码非 0 让计划任务显示失败
        error = str(exc) if isinstance(exc, PatrolCommandError) else type(exc).__name__
        print(f"patrol error: {error}", file=sys.stderr)
        log(f"ERROR {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
