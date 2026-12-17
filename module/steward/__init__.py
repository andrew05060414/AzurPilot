"""AI 管家的共享数据形状；字段含义见同目录 CONTRACT.md。"""
from dataclasses import dataclass
from typing import Any, Literal

Tier = Literal["free", "ask", "deny"]


@dataclass(frozen=True)
class ConfigChange:
    """一条配置修改；azurlane 的 path 是 Task.Group.Arg。"""
    game: str
    path: str
    old: Any
    new: Any


@dataclass(frozen=True)
class TaskChange:
    """启用、停用或排期一个任务；以 ``@`` 开头的 task 是实例动作（如 ``@instance.start``）。"""
    game: str
    task: str
    enable: bool | None
    next_run: str | None


Change = ConfigChange | TaskChange


@dataclass(frozen=True)
class Decision:
    tier: Tier
    rule: str | None
    reason: str


@dataclass
class PendingOperation:
    operation_id: str
    game: str
    summary: str
    changes: list[Change]
    created_at: str
    expires_at: str
    instance: str = ''
