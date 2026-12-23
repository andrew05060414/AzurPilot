"""管家后台线程由 WebUI 生命周期启停：不等首次 /mcp 请求，只起一份，关闭后退出。"""
import threading
import time

import pytest
from starlette.testclient import TestClient

from module.api.app import create_app
from module.runtime import mcp_auth
from module.steward import gate
from tests.test_api import fixture

NAMES = ('steward-loop', 'steward-telegram')


def running():
    return sorted(thread.name for thread in threading.enumerate() if thread.name in NAMES)


@pytest.fixture
def telegram(monkeypatch):
    """替掉外部的 Telegram 接口：没有新消息，也不读真实令牌。"""
    from module.steward import telegram as module
    monkeypatch.setattr(module, 'load_config', lambda: module.TelegramConfig('token', 1))

    def call(self, method, **payload):
        time.sleep(0.05)
        return []
    monkeypatch.setattr(module.TelegramApprover, '_call', call)
    monkeypatch.setattr(gate.STEWARD, 'approver', gate.STEWARD.approver)


def test_webui_lifespan_owns_one_copy_of_each_thread(tmp_path, monkeypatch, telegram):
    monkeypatch.setenv(mcp_auth.STEWARD_TOKEN_ENV, 'steward-token')
    monkeypatch.setenv('AZURPILOT_STEWARD_TELEGRAM', '1')
    from module.mcp import server_sse
    server_sse.create_app(manage_runtime=False)
    assert running() == []

    application = create_app(root=fixture(tmp_path), password='', manage_runtime=False)
    with TestClient(application) as client:
        assert running() == sorted(NAMES)
        client.get('/mcp/unknown')
        assert running() == sorted(NAMES)

    deadline = time.monotonic() + 5
    while running() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert running() == []
