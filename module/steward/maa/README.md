# Steward MAA adapter (PX-3174)

The steward drives Arknights through MAA's own remote-control protocol. AzurPilot hosts
two HTTP endpoints; the MAA GUI polls them. Every action goes through `policy.decide`.

## Why remote control

Checked against the local install `D:\模拟器\MAA-win-x64` (MAA.exe 6.23.4, read-only):

| Path | Verdict |
|---|---|
| (a) Remote control (MAA polls `getTask`, posts `reportStatus`) | **Chosen.** Built into this MAA version: `gui.new.json` has `Gui.RemoteControl.{RemoteControlGetTaskEndpointUri, RemoteControlReportStatusUri, RemoteControlUserIdentity, RemoteControlPollIntervalMs}`, and `MAA.dll` carries every type we need (`LinkStart-Combat/-Recruiting/-Base/-Mall/-Mission`, `Settings-Stage1`, `StopTask`, `HeartBeat`). MAA keeps owning the emulator connection, its config, and its run loop. We add two routes and an in-memory queue. |
| (b) maa-cli | Not installed. A second MAA with its own TOML config and its own emulator connection. More parts, and it fights the GUI for the device. |
| (c) MaaCore Python bindings (`Python/asst`) | Shipped, and they take full task params. But they load `MaaCore.dll` into the AzurPilot process and open a second controller on the emulator next to the GUI. A native crash takes AzurPilot down with it. |
| (d) Edit `gui.new.json`, then launch MAA.exe | Races the GUI, which rewrites that file while it runs. Brittle, and it writes MAA's config. |

Cost of (a): a LinkStart type runs the task **as configured in the MAA GUI**. The protocol
carries no medicine, originium or expedite parameters. The only parameter we send is the
stage (`Settings-Stage1`). So the adapter reads `gui.new.json` (read-only) before each run
and turns any spending switch that is on into a `ConfigChange`, which the policy gates.

## Task model

| Steward name | MAA remote type | Spending switches read from the GUI task |
|---|---|---|
| `Fight` (optional `stage`) | `Settings-Stage1` then `LinkStart-Combat` | `UseStone`, `UseMedicine`, `UseExpiringMedicine` |
| `Recruit` | `LinkStart-Recruiting` | `UseExpedited` |
| `Infrast` | `LinkStart-Base` | none |
| `Mall` | `LinkStart-Mall` | none |
| `Award` | `LinkStart-Mission` | none |
| stop | `StopTask` (immediate) | none |

Anything else (for example `Toolbox-GachaOnce`) still goes to `policy.decide` so the
attempt is audited, then is refused because it is not on the whitelist.

## One-time MAA setup (done by Andrew in the MAA GUI)

Settings → Remote control:

- Get task endpoint: `http://127.0.0.1:<azurpilot port>/steward/maa/getTask`
- Report status endpoint: `http://127.0.0.1:<azurpilot port>/steward/maa/reportStatus`
- User identity: the same value as the `MAA_REMOTE_USER` environment variable of the
  AzurPilot server. Polls with any other identity get HTTP 403. Unset means every poll is refused.

MAA warns that plain HTTP is unsafe. Both ends are on 127.0.0.1, so the traffic stays on the machine.
