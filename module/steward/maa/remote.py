"""MAA remote-control endpoint: MAA polls getTask and posts reportStatus.

Protocol: https://docs.maa.plus/en-us/protocol/remote-control-schema.html
"""
from __future__ import annotations

import os
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class MaaTask:
    type: str
    params: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def to_wire(self) -> dict:
        wire = {"id": self.id, "type": self.type}
        if self.params is not None:
            wire["params"] = self.params
        return wire


@dataclass(frozen=True)
class Report:
    task: MaaTask
    status: str
    at: str


class RemoteControl:
    """Each queued task is handed to MAA exactly once, so an MAA restart never re-runs a fight."""

    def __init__(self, user: str | None):
        self._user = user
        self._lock = threading.Lock()
        self._queued: list[MaaTask] = []
        self._running: dict[str, MaaTask] = {}
        self._reports: deque[Report] = deque(maxlen=20)
        self._last_poll_at: str | None = None
        self._device: str | None = None

    def accepts(self, user: str) -> bool:
        return bool(self._user) and user == self._user

    def enqueue(self, tasks: list[MaaTask]) -> None:
        with self._lock:
            self._queued.extend(tasks)

    def get_task(self, device: str) -> dict:
        with self._lock:
            self._last_poll_at, self._device = _now(), device
            batch, self._queued = self._queued, []
            self._running.update((t.id, t) for t in batch)
        return {"tasks": [t.to_wire() for t in batch]}

    def report(self, task_id: str, status: str) -> None:
        with self._lock:
            task = self._running.pop(task_id, None)
            if task is not None:
                self._reports.append(Report(task, status, _now()))

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "last_poll_at": self._last_poll_at,
                "device": self._device,
                "queued": [t.to_wire() for t in self._queued],
                "running": [t.to_wire() for t in self._running.values()],
                "recent": [
                    {**r.task.to_wire(), "status": r.status, "at": r.at}
                    for r in reversed(self._reports)
                ],
            }


REMOTE = RemoteControl(os.environ.get("MAA_REMOTE_USER"))


PROXY_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip", "forwarded")


def _local(request: Request) -> bool:
    """MAA runs on this machine; refuse anything relayed by a tunnel or reverse proxy."""
    from module.runtime.mcp_auth import is_loopback

    if any(name in request.headers for name in PROXY_HEADERS):
        return False
    return bool(request.client) and is_loopback(request.client.host)


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


async def _get_task(request: Request) -> Response:
    if not _local(request):
        return JSONResponse({"error": "local only"}, status_code=403)
    body = await _body(request)
    if not REMOTE.accepts(str(body.get("user", ""))):
        return JSONResponse({"error": "unknown user"}, status_code=403)
    return JSONResponse(REMOTE.get_task(str(body.get("device", ""))))


async def _report_status(request: Request) -> Response:
    if not _local(request):
        return JSONResponse({"error": "local only"}, status_code=403)
    body = await _body(request)
    if not REMOTE.accepts(str(body.get("user", ""))):
        return JSONResponse({"error": "unknown user"}, status_code=403)
    REMOTE.report(str(body.get("task", "")), str(body.get("status", "")))
    return JSONResponse({})


routes = [
    Route("/steward/maa/getTask", _get_task, methods=["POST"]),
    Route("/steward/maa/reportStatus", _report_status, methods=["POST"]),
]
