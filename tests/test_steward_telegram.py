from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from module.steward.telegram import TelegramApprover, TelegramConfig

ANDREW = 1000000001


@dataclass
class ConfigChange:
    game: str
    path: str
    old: Any
    new: Any


@dataclass
class PendingOperation:
    operation_id: str
    game: str
    summary: str
    changes: list
    created_at: str
    expires_at: str


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class FakeTelegram:
    """Stands in for api.telegram.org at the requests.Session boundary."""

    def __init__(self):
        self.calls = []

    def post(self, url, json, timeout):
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, json))
        result = {"message_id": 42} if method == "sendMessage" else True
        return FakeResponse({"ok": True, "result": result})

    def answers(self):
        return [p.get("text") for m, p in self.calls if m == "answerCallbackQuery"]

    def edits(self):
        return [p["text"] for m, p in self.calls if m == "editMessageText"]


def make_op(operation_id, expires_in):
    now = datetime.now(timezone.utc)
    return PendingOperation(
        operation_id=operation_id,
        game="azurlane",
        summary="调整指挥喵购买数量",
        changes=[ConfigChange("azurlane", "Meowfficer.Meowfficer.BuyAmount", 1, 5)],
        created_at=now.isoformat(),
        expires_at=(now + expires_in).isoformat(),
    )


def press(user_id, data):
    return {"update_id": 1, "callback_query": {
        "id": "cb", "from": {"id": user_id}, "data": data,
        "message": {"message_id": 42, "chat": {"id": user_id}, "text": "原消息"},
    }}


def test_callbacks_only_act_for_andrew_before_expiry():
    telegram = FakeTelegram()
    applied = []
    approver = TelegramApprover(
        TelegramConfig(token="t", chat_id=ANDREW),
        apply=lambda op_id, who: applied.append(op_id) or {"status": "applied"},
        reject=lambda op_id, who: {"status": "rejected"},
        session=telegram,
    )
    approver.submit(make_op("live", timedelta(hours=1)))
    approver.submit(make_op("stale", timedelta(seconds=-1)))

    sent = [p for m, p in telegram.calls if m == "sendMessage"][0]
    assert "Meowfficer.Meowfficer.BuyAmount: 1 → 5" in sent["text"]
    assert sent["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "approve:live"

    approver.handle_update(press(999, "approve:live"))
    approver.handle_update(press(ANDREW, "approve:stale"))
    assert applied == []
    assert telegram.answers() == ["无权限", "已过期"]
    assert telegram.edits() == []

    approver.handle_update(press(ANDREW, "approve:live"))
    assert applied == ["live"]
    assert telegram.answers()[-1] == "已批准（applied）"
    assert telegram.edits() == ["原消息\n\n结果：已批准（applied）"]
