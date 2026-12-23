# Steward contract (shared by parallel workers)

Goal: an AI "steward" manages Azur Lane (AzurPilot) and Arknights (MAA) from a one-sentence goal.
It may only act through a server-side gate. The gate decides every change from a policy file,
never from the prompt.

Design, tiers and guardrails: `docs/modules/infra/steward.md`.

Tickets: PX-3167 (parent), PX-3171 gate, PX-3172 Telegram approvals, PX-3174 MAA.

## File ownership

| Owner | Files |
|---|---|
| Gate (PX-3171) | `module/steward/__init__.py`, `module/steward/policy.py`, `module/steward/gate.py`, `module/steward/audit.py`, `config/steward/policy.yaml`, steward MCP endpoint wiring in `module/mcp/*`, `module/runtime/mcp_auth.py` |
| Telegram (PX-3172) | `module/steward/telegram.py` only |
| MAA (PX-3174) | `module/steward/maa/` only |

Touch nothing outside your row. If you need a change in another row, write it in your report.

## Data shapes

```python
Tier = Literal["free", "ask", "deny"]

@dataclass(frozen=True)
class ConfigChange:      # one patch_config entry
    game: str            # "azurlane" | "arknights"
    path: str            # "Task.Group.Arg" for azurlane; MAA task/setting name for arknights
    old: Any
    new: Any

@dataclass(frozen=True)
class TaskChange:        # enable/disable/schedule a task
    game: str
    task: str
    enable: bool | None
    next_run: str | None

Change = ConfigChange | TaskChange

@dataclass(frozen=True)
class Decision:
    tier: Tier
    rule: str | None     # the matching rule as written in policy.yaml, None if default
    reason: str          # human-readable Chinese one-liner

@dataclass
class PendingOperation:
    operation_id: str
    game: str
    summary: str          # Chinese one-liner for the phone
    changes: list[Change]
    created_at: str       # ISO8601 UTC
    expires_at: str
```

Gate API that other rows call (implemented by the gate worker):

```python
# module/steward/policy.py
def decide(change: Change) -> Decision            # loads config/steward/policy.yaml, unknown => deny

# module/steward/gate.py
def apply_pending(operation_id: str, approver: str) -> dict   # executes an approved op, audits it
def reject_pending(operation_id: str, approver: str) -> dict
def list_pending() -> list[PendingOperation]

class Approver(Protocol):
    def submit(self, op: PendingOperation) -> None: ...
    def send_text(self, text: str) -> bool: ...    # daily report
def set_approver(approver: Approver) -> None       # default: no-op, op just stays pending
```

Telegram worker implements an `Approver` plus a poll loop that calls `apply_pending` / `reject_pending`.
MAA worker calls `decide(...)` for every MAA action and routes `ask` through the same pending queue.

## policy.yaml shape

```yaml
version: 1
default: deny            # anything not listed is denied
rules:                   # first match wins; key is fnmatch over path or task
  - {game: azurlane, key: "ShopFrequent.GeneralShop.UseGems", tier: deny}
  - {game: azurlane, key: "Research.Research.UseCube", tier: free}
  - {game: azurlane, key: "Meowfficer.Meowfficer.BuyAmount", tier: free, bounds: {min: 0, max: 15}}
  - {game: arknights, task: "Toolbox-Gacha*", tier: deny}
```

## Andrew's decisions (2026-12-16)

- Gem (钻石) spending: deny everywhere.
- Cube (魔方) spending: free.
- Gold (SR+) equipment dismantle: only items on an Andrew-named list; anything else is `ask`.
- SR/SSR retire, Research.UseCube=always_use, GeneralShop.BuySkinBox: keep as is (intentional).
- Approval channel: Telegram. Bot token lives in `D:\Data\secrets\` and must never be printed or logged.
- The steward endpoint never exposes click/swipe/input_text/adb_shell/long_press/press_key.
- Never change emulator resolution or frame rate.
