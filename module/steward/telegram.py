"""Telegram approval channel for steward operations tiered ``ask``.

``TelegramApprover.submit`` sends Andrew one message per pending operation with
批准 / 拒绝 buttons. ``TelegramApprover.start`` runs a long-polling thread that
turns his button presses into ``gate.apply_pending`` / ``gate.reject_pending``.

The bot token and chat id are secrets: they never reach a log line, an
exception message, or the repository.
"""
import json
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from module.logger import logger

DEFAULT_BOTS_PATH = r"D:\Data\secrets\telegram-bots-arknights.json"
DEFAULT_CHAT_PATH = r"D:\Data\secrets\telegram-andrew-chat.txt"
DEFAULT_BOT_NAME = "antix_emperor_bot"
APPROVER_NAME = "andrew@telegram"
POLL_TIMEOUT = 30

Decide = Callable[[str, str], dict]


@dataclass(frozen=True)
class TelegramConfig:
    token: str
    chat_id: int

    def __repr__(self) -> str:
        return "TelegramConfig(<redacted>)"


def load_config() -> TelegramConfig:
    """Read the bot token and Andrew's chat id from the secrets directory.

    Overridable with ``STEWARD_TELEGRAM_BOTS``, ``STEWARD_TELEGRAM_BOT`` and
    ``STEWARD_TELEGRAM_CHAT``.
    """
    bots_path = os.environ.get("STEWARD_TELEGRAM_BOTS", DEFAULT_BOTS_PATH)
    bot_name = os.environ.get("STEWARD_TELEGRAM_BOT", DEFAULT_BOT_NAME)
    chat_path = os.environ.get("STEWARD_TELEGRAM_CHAT", DEFAULT_CHAT_PATH)
    bots = json.loads(Path(bots_path).read_text(encoding="utf-8"))["bots"]
    chat_id = int(Path(chat_path).read_text(encoding="utf-8").strip())
    return TelegramConfig(token=bots[bot_name]["token"], chat_id=chat_id)


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _format_change(change: Any) -> str:
    if hasattr(change, "path"):
        return f"{change.path}: {change.old!r} → {change.new!r}"
    parts = []
    if change.enable is not None:
        parts.append("启用" if change.enable else "停用")
    if change.next_run is not None:
        parts.append(f"下次运行 {change.next_run}")
    return f"{change.task}: {'，'.join(parts) or '无变化'}"


def format_message(op: Any) -> str:
    expires = _parse_time(op.expires_at).astimezone().strftime("%m-%d %H:%M")
    lines = [f"[{op.game}] {op.summary}", ""]
    lines += [f"• {_format_change(c)}" for c in op.changes]
    lines += ["", f"有效期至 {expires}", f"编号 {op.operation_id}"]
    return "\n".join(lines)


def _format_result(action: str, result: dict) -> str:
    verb = "已批准" if action == "approve" else "已拒绝"
    status = result.get("status") or result.get("error")
    return f"{verb}（{status}）" if status else verb


def _default_apply(operation_id: str, approver: str) -> dict:
    from module.steward import gate
    return gate.apply_pending(operation_id, approver)


def _default_reject(operation_id: str, approver: str) -> dict:
    from module.steward import gate
    return gate.reject_pending(operation_id, approver)


class TelegramApiError(Exception):
    pass


class TelegramApprover:
    """``gate.Approver`` that asks Andrew on Telegram."""

    def __init__(
        self,
        config: TelegramConfig | None = None,
        apply: Decide = _default_apply,
        reject: Decide = _default_reject,
        session: requests.Session | None = None,
    ):
        self._config = config or load_config()
        self._actions = {"approve": apply, "reject": reject}
        self._session = session or requests.Session()
        self._expires: dict[str, datetime] = {}
        self._lock = threading.Lock()
        self._offset: int | None = None
        self._stop = threading.Event()

    def _call(self, method: str, http_timeout: float = 10, **payload) -> Any:
        url = f"https://api.telegram.org/bot{self._config.token}/{method}"
        try:
            resp = self._session.post(url, json=payload, timeout=http_timeout)
            body = resp.json()
        except (requests.RequestException, ValueError) as e:
            # Exception text from requests embeds the URL, which holds the token.
            raise TelegramApiError(f"{method}: {type(e).__name__}") from None
        if not body.get("ok"):
            raise TelegramApiError(f"{method}: {body.get('error_code')} {body.get('description')}")
        return body["result"]

    def submit(self, op: Any) -> None:
        text = format_message(op)
        keyboard = {"inline_keyboard": [[
            {"text": "批准", "callback_data": f"approve:{op.operation_id}"},
            {"text": "拒绝", "callback_data": f"reject:{op.operation_id}"},
        ]]}
        self._call("sendMessage", chat_id=self._config.chat_id, text=text, reply_markup=keyboard)
        with self._lock:
            self._expires[op.operation_id] = _parse_time(op.expires_at)
        logger.info(f"Steward approval requested on Telegram: {op.operation_id}")

    def send_text(self, text: str) -> bool:
        """Send a plain message such as the daily report; Telegram caps one message at 4096 characters."""
        self._call("sendMessage", chat_id=self._config.chat_id, text=text[:4096])
        return True

    def handle_update(self, update: dict) -> None:
        callback = update.get("callback_query")
        if not callback:
            return
        if callback.get("from", {}).get("id") != self._config.chat_id:
            self._call("answerCallbackQuery", callback_query_id=callback["id"], text="无权限")
            return
        action, _, operation_id = (callback.get("data") or "").partition(":")
        if action not in self._actions:
            self._call("answerCallbackQuery", callback_query_id=callback["id"])
            return

        with self._lock:
            expires = self._expires.get(operation_id)
        if expires and datetime.now(timezone.utc) >= expires:
            self._call("answerCallbackQuery", callback_query_id=callback["id"], text="已过期")
            return

        result = self._actions[action](operation_id, APPROVER_NAME)
        outcome = _format_result(action, result)
        logger.info(f"Steward operation {operation_id} {action} via Telegram: {result}")
        self._call("answerCallbackQuery", callback_query_id=callback["id"], text=outcome)

        with self._lock:
            self._expires.pop(operation_id, None)
        message = callback["message"]
        self._call(
            "editMessageText",
            chat_id=self._config.chat_id,
            message_id=message["message_id"],
            text=f"{message.get('text', '')}\n\n结果：{outcome}",
        )

    def poll_once(self) -> None:
        updates = self._call(
            "getUpdates",
            http_timeout=POLL_TIMEOUT + 10,
            offset=self._offset,
            timeout=POLL_TIMEOUT,
            allowed_updates=["callback_query"],
        )
        if self._stop.is_set():
            # 停止期间收到的点击不确认，留给下一个进程处理。
            return
        for update in updates:
            self._offset = update["update_id"] + 1
            try:
                self.handle_update(update)
            except Exception as e:
                # One bad callback (gate error, API hiccup) must not stop the poll thread.
                logger.warning(f"Steward Telegram callback failed: {type(e).__name__}: {e}")

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except TelegramApiError as e:
                logger.warning(f"Steward Telegram poll failed: {e}")
                self._stop.wait(5)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="steward-telegram", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
