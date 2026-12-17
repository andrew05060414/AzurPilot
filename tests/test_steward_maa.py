import importlib
import json
import sys

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

@pytest.fixture
def maa(monkeypatch, tmp_path):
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
    client = TestClient(Starlette(routes=maa.routes), client=("127.0.0.1", 50000))
    reply = client.post("/steward/maa/getTask", json={"user": "steward-test", "device": "dev-1"})
    assert reply.status_code == 200
    return reply.json()["tasks"]


def test_gacha_is_refused_and_never_reaches_maa(maa):
    result = maa.maa_run_task("Toolbox-GachaOnce")

    assert result["tier"] == "deny"
    assert "Toolbox-Gacha*" in result["rule"]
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
