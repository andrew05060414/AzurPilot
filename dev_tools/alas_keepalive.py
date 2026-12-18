"""ALAS / MAA 看门狗：程序没了就拉起来。计划任务 AI-ALAS-Keepalive 每 5 分钟跑一次。

停用：在本脚本目录放空文件 keepalive.off（全部）、alas.off 或 maa.off；删掉即恢复。
只管「活着」，不改任何游戏配置；卡死类问题仍由 alas_patrol.py 建票。
"""
import json
import subprocess
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import alas_patrol as patrol

HERE = Path(__file__).resolve().parent
LAUNCHER = patrol.ALAS_ROOT / "alas-launcher.exe"
MAA = patrol.MAA_ROOT / "MAA.exe"
WEBUI = "127.0.0.1:25548"
INSTANCE = "alas"
STATE = HERE / "keepalive_state.json"
LOG = Path(r"D:\Logs\alas-patrol\keepalive.log")
SCHEDULER_STARTS_PER_DAY = 6  # 反复起不来就停手，避免一直重登游戏
NO_WINDOW = 0x08000000


def decide(seen: dict, state: dict, now: datetime) -> list[str]:
    """按观测到的现状决定动作，就地更新 state。"""
    off, actions = seen["off"], []
    if "keepalive" in off:
        return actions
    if "alas" not in off:
        if not seen["webui_ok"]:
            # 启动器以管理员运行，本任务杀不掉它；进程还在但网页不通只能靠 alas_patrol.py 建票
            if not seen["launcher_running"]:
                actions.append("start_launcher")
                state["just_launched"] = True
        elif seen["alas_status"] == "running":
            state.pop("just_launched", None)
        # 自己刚开的启动器要负责把调度器带起来；否则手动停止的不碰
        elif seen["alas_status"] in ("stopped", "error") and (state.get("just_launched") or not seen["manual_stop"]):
            recent = [t for t in state.get("starts", []) if now - datetime.fromisoformat(t) < timedelta(hours=24)]
            if len(recent) < SCHEDULER_STARTS_PER_DAY:
                actions.append("start_scheduler")
                recent.append(now.isoformat(timespec="seconds"))
            state["starts"] = recent
    if "maa" not in off and not seen["maa_running"]:
        actions.append("start_maa")
    return actions


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    if LOG.exists() and LOG.stat().st_size > 500_000:
        LOG.replace(LOG.with_suffix(".old.log"))
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%F %T} {msg}\n")


def running(*images: str) -> bool:
    for image in images:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"], capture_output=True,
                             timeout=20, creationflags=NO_WINDOW).stdout
        if image.encode().lower() in out.lower():
            return True
    return False


def webui_ok() -> bool:
    try:
        with urllib.request.urlopen(f"http://{WEBUI}/", timeout=10) as r:
            return r.status == 200
    except OSError:
        return False


def rpc(method: str, params: dict):
    from websockets.sync.client import connect
    with connect(f"ws://{WEBUI}/api/v1/ws", open_timeout=10, max_size=None) as ws:
        ws.send(json.dumps({"v": 1, "type": "request", "id": "keepalive", "method": method, "params": params}))
        for _ in range(50):
            reply = json.loads(ws.recv(timeout=60))
            if reply.get("id") == "keepalive":
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error']}")
                return reply.get("result")
    raise RuntimeError(f"{method}: 没有回应")


def observe(now: datetime) -> dict:
    off = {name for name in ("keepalive", "alas", "maa") if (HERE / f"{name}.off").exists()}
    ok = webui_ok()
    status = None
    if ok:
        status = next((i["status"] for i in rpc("instances.list", {}) if i["name"] == INSTANCE), None)
    lines = (patrol.alas_log_lines(patrol.ALAS_ROOT, INSTANCE, now, None)
             or patrol.latest_instance_log_lines(patrol.ALAS_ROOT, INSTANCE, now))
    return {"off": off, "webui_ok": ok, "alas_status": status,
            "launcher_running": running("alas-launcher.exe"),
            "manual_stop": patrol.manual_stop_state(lines)[0],
            # MAA 自更新时本体会短暂退出，这时不能再开一个
            "maa_running": running("MAA.exe", "MAA.Updater.exe")}


def act(action: str) -> None:
    # 经 explorer 启动：和双击一样，不挂在计划任务的作业对象下
    if action == "start_launcher":
        subprocess.Popen(["explorer.exe", str(LAUNCHER)])
    elif action == "start_maa":
        subprocess.Popen(["explorer.exe", str(MAA)])
    elif action == "start_scheduler":
        rpc("scheduler.start", {"instance": INSTANCE})


def main() -> int:
    now = datetime.now()
    try:
        state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
    except ValueError:
        state = {}
    try:
        seen = observe(now)
        actions = decide(seen, state, now)
        STATE.write_text(json.dumps(state), encoding="utf-8")
        for action in actions:
            log(f"{action} (webui_ok={seen['webui_ok']} alas={seen['alas_status']})")
            act(action)
        return 0
    except Exception as exc:
        log(f"ERROR {type(exc).__name__}: {exc}"[:300])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
