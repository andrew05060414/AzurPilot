import importlib
import json
import sys
import types
from dataclasses import dataclass
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

GACHA_RULE = '{game: arknights, task: "Toolbox-Gacha*", tier: deny}'


@dataclass(frozen=True)
class ConfigChange:
    game: str
    path: str
    old: Any
    new: Any


@dataclass(frozen=True)
class TaskChange:
    game: str
    task: str
    enable: bool | None
    next_run: str | None


@dataclass(frozen=True)
class Decision:
    tier: str
    rule: str | None
    reason: str


def decide(change):
    """Stands in for the gate's policy.decide with the contract's arknights gacha rule."""
    if isinstance(change, TaskChange) and change.task.startswith("Toolbox-Gacha"):
        return Decision("deny", GACHA_RULE, "禁止抽卡")
    return Decision("free", None, "允许")


@pytest.fixture
def maa(monkeypatch, tmp_path):
    policy = types.ModuleType("module.steward.policy")
    policy.ConfigChange, policy.TaskChange, policy.decide = ConfigChange, TaskChange, decide
    monkeypatch.setitem(sys.modules, "module.steward.policy", policy)
    monkeypatch.setenv("MAA_REMOTE_USER", "steward-test")
    for name in ("module.steward.maa", "module.steward.maa.remote"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    module = importlib.import_module("module.steward.maa")
    gui = tmp_path / "gui.new.json"
    fight = {"TaskType": "Fight", "StagePlan": ["SSReopen-UR"], "UseStone": False,
             "UseMedicine": False, "UseExpiringMedicine": False}
    gui.write_text(json.dumps({"Current": "Default", "Configurations": {"Default": {"TaskQueue": [fight]}}}),
                   encoding="utf-8")
    monkeypatch.setattr(module, "GUI_CONFIG", gui)
    return module


def poll(maa):
    client = TestClient(Starlette(routes=maa.routes))
    reply = client.post("/steward/maa/getTask", json={"user": "steward-test", "device": "dev-1"})
    assert reply.status_code == 200
    return reply.json()["tasks"]


def test_gacha_is_refused_and_never_reaches_maa(maa):
    result = maa.maa_run_task("Toolbox-GachaOnce")

    assert result["tier"] == "deny"
    assert result["rule"] == GACHA_RULE
    assert poll(maa) == []


def test_fight_with_stage_is_served_to_maa_once(maa):
    result = maa.maa_run_task("Fight", stage="1-7")

    assert result["tier"] == "free"
    served = poll(maa)
    assert [(t["type"], t.get("params")) for t in served] == [
        ("Settings-Stage1", "1-7"),
        ("LinkStart-Combat", None),
    ]
    assert poll(maa) == []
