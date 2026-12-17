"""Steward surface for Arknights via MAA remote control: maa_status, maa_run_task, maa_stop.

Every action is turned into Changes, each Change goes through policy.decide, and only a
whitelisted action whose strictest tier is "free" reaches MAA. "ask" goes to the gate's
pending queue; the gate calls execute() once it is approved.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from module.steward import policy
from module.steward.maa.remote import REMOTE, MaaTask, routes
from module.steward.policy import ConfigChange, TaskChange

__all__ = ["maa_status", "maa_run_task", "maa_stop", "execute", "routes", "WHITELIST"]

GAME = "arknights"
GUI_CONFIG = Path(r"D:\模拟器\MAA-win-x64\config\gui.new.json")
STAGE_KEY = "Settings-Stage1"
STOP = "StopTask"
_STAGE = re.compile(r"[A-Za-z0-9-]{1,16}")
_RANK = {"free": 0, "ask": 1, "deny": 2}


@dataclass(frozen=True)
class TaskSpec:
    remote_type: str
    gui_type: str
    cost_flags: tuple[str, ...] = ()


WHITELIST = {
    "Fight": TaskSpec("LinkStart-Combat", "Fight", ("UseStone", "UseMedicine", "UseExpiringMedicine")),
    "Recruit": TaskSpec("LinkStart-Recruiting", "Recruit", ("UseExpedited",)),
    "Infrast": TaskSpec("LinkStart-Base", "Infrast"),
    "Mall": TaskSpec("LinkStart-Mall", "Mall"),
    "Award": TaskSpec("LinkStart-Mission", "Award"),
}
_RUNNABLE = {spec.remote_type for spec in WHITELIST.values()} | {STOP}
_COST_PATHS = {f"{s.gui_type}.{flag}" for s in WHITELIST.values() for flag in s.cost_flags}


class NotWhitelisted(ValueError):
    pass


def _gui_tasks() -> dict[str, dict] | None:
    """TaskType -> GUI task entry of MAA's current profile, or None when unreadable."""
    try:
        gui = json.loads(GUI_CONFIG.read_text(encoding="utf-8"))
        profile = gui["Configurations"][gui.get("Current", "Default")]
        return {t["TaskType"]: t for t in profile["TaskQueue"] if isinstance(t, dict) and "TaskType" in t}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _run_changes(name: str, stage: str | None) -> list:
    spec = WHITELIST.get(name)
    if spec is None:
        return [TaskChange(game=GAME, task=name, enable=True, next_run=None)]
    gui = _gui_tasks()
    entry = None if gui is None else gui.get(spec.gui_type, {})
    changes = []
    if stage is not None:
        plan = (entry or {}).get("StagePlan") or [None]
        changes.append(ConfigChange(game=GAME, path=STAGE_KEY, old=plan[0], new=stage))
    changes.append(TaskChange(game=GAME, task=spec.remote_type, enable=True, next_run=None))
    for flag in spec.cost_flags:
        # Unreadable GUI config counts every spending switch as on, so the run goes to "ask".
        value = True if entry is None else entry.get(flag, False)
        if value:
            changes.append(ConfigChange(game=GAME, path=f"{spec.gui_type}.{flag}", old=value, new=value))
    return changes


def _to_maa_tasks(changes: list) -> list[MaaTask]:
    tasks = []
    for change in changes:
        if isinstance(change, TaskChange) and change.task in _RUNNABLE:
            tasks.append(MaaTask(change.task))
        elif isinstance(change, ConfigChange) and change.path == STAGE_KEY:
            tasks.append(MaaTask(STAGE_KEY, params=str(change.new)))
        elif not (isinstance(change, ConfigChange) and change.path in _COST_PATHS):
            raise NotWhitelisted(getattr(change, "task", None) or getattr(change, "path", None))
    return tasks


def execute(changes: list) -> dict:
    """Queue already-decided changes for MAA. The gate calls this for an approved operation."""
    tasks = _to_maa_tasks(changes)
    REMOTE.enqueue(tasks)
    return {"queued": [t.to_wire() for t in tasks]}


def _act(changes: list, summary: str) -> dict:
    decisions = [policy.decide(c) for c in changes]
    worst = max(decisions, key=lambda d: _RANK[d.tier])
    verdict = {"tier": worst.tier, "rule": worst.rule, "reason": worst.reason}
    if worst.tier == "deny":
        return verdict
    try:
        _to_maa_tasks(changes)
    except NotWhitelisted as e:
        return {"tier": "deny", "rule": None, "reason": f"{e} 不在 MAA 白名单内"}
    if worst.tier == "ask":
        from module.steward import gate

        reasons = "；".join(d.reason for d in decisions if d.tier == "ask")
        op = gate.submit_pending(game=GAME, summary=f"{summary}（{reasons}）", changes=changes)
        return {**verdict, "operation_id": op.operation_id}
    return {**verdict, **execute(changes)}


def maa_run_task(name: str, stage: str | None = None) -> dict:
    """Run one MAA task as configured in the MAA GUI; Fight may override the stage."""
    if stage is not None and (name != "Fight" or not _STAGE.fullmatch(stage)):
        return {"tier": "deny", "rule": None, "reason": f"关卡参数无效：{name} {stage}"}
    summary = f"明日方舟：运行 {name}" + (f" 关卡 {stage}" if stage else "")
    return _act(_run_changes(name, stage), summary)


def maa_stop() -> dict:
    return _act([TaskChange(game=GAME, task=STOP, enable=False, next_run=None)], "明日方舟：停止当前 MAA 任务")


def maa_status() -> dict:
    gui = _gui_tasks() or {}
    fight = gui.get("Fight", {})
    return {
        **REMOTE.snapshot(),
        "gui": {
            "readable": bool(gui),
            "fight_stage_plan": fight.get("StagePlan"),
            "spending": {
                path: gui.get(path.split(".")[0], {}).get(path.split(".")[1], False)
                for path in sorted(_COST_PATHS)
            },
        },
    }
