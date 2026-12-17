"""Talk to one robot directly on the LAN: daemon REST API and the conversation app's JSON-RPC.

Nothing here goes through Pollen's central signalling server or any other
external service: REST is plain HTTP to the robot's daemon (port 8000) and
JSON-RPC is the app's own WebSocket (port 7860, path /rpc).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from typing import Any

import httpx
import websockets
from websockets.asyncio.client import connect as ws_connect

from .config import Settings
from .jobs import Job, JobFailed
from .netutil import source_address_towards
from .stack import Stacks

_ids = itertools.count(1)


class RpcError(RuntimeError):
    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(error.get("message") or str(error))
        self.error = error


def rest_base(robot: dict[str, Any]) -> str:
    return f"http://{robot['host']}:{robot['port']}/api"


def rpc_url(robot: dict[str, Any], settings: Settings) -> str:
    return f"ws://{robot['host']}:{settings.app_port}/rpc"


async def rest(robot: dict[str, Any], method: str, path: str, *, params: dict[str, Any] | None = None,
               body: Any = None, timeout: float = 10) -> tuple[int, Any]:
    url = f"{rest_base(robot)}/{path.lstrip('/')}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.request(method, url, params=params, json=body)
    try:
        data: Any = resp.json()
    except ValueError:
        data = resp.text
    return resp.status_code, data


async def rpc_call(robot: dict[str, Any], settings: Settings, method: str, params: dict[str, Any] | None = None,
                   timeout: float = 15) -> Any:
    """One JSON-RPC request over a short-lived connection (notifications are skipped)."""
    request_id = f"console-{next(_ids)}"
    async with ws_connect(rpc_url(robot, settings), open_timeout=5, max_size=None) as ws:
        await ws.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"{method}: no answer within {timeout:.0f} s")
            message = json.loads(await asyncio.wait_for(ws.recv(), remaining))
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise RpcError(message["error"])
            return message.get("result")


async def bridge(browser_ws: Any, robot: dict[str, Any], settings: Settings) -> None:
    """Relay text frames between a page and the app's /rpc WebSocket until either side closes."""
    try:
        upstream = await ws_connect(rpc_url(robot, settings), open_timeout=5, max_size=None)
    except (OSError, websockets.WebSocketException, TimeoutError) as exc:
        await browser_ws.send_text(json.dumps({
            "jsonrpc": "2.0", "method": "console.bridge_error",
            "params": {"message": f"cannot reach the conversation app at {rpc_url(robot, settings)}: {exc}"},
        }))
        await browser_ws.close(code=1011)
        return

    async def page_to_robot() -> None:
        while True:
            message = await browser_ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            if message.get("text") is not None:
                await upstream.send(message["text"])

    async def robot_to_page() -> None:
        async for frame in upstream:
            await browser_ws.send_text(frame if isinstance(frame, str) else frame.decode())

    tasks = [asyncio.create_task(page_to_robot()), asyncio.create_task(robot_to_page())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            if task.exception() and not isinstance(task.exception(), websockets.ConnectionClosed):
                raise task.exception()  # type: ignore[misc]
    finally:
        await upstream.close()
        try:
            await browser_ws.close()
        except RuntimeError:
            pass


# ---------------------------------------------------------------------- keeping the robot in sync with its stack
async def align_voice_language(job: Job, robot: dict[str, Any], settings: Settings, summary: dict[str, Any]) -> str:
    """If the stack's TTS/STT cannot do the robot's current voice or language, switch to ones it can."""
    notes = []
    voices = summary.get("voices") or []
    current = (await rpc_call(robot, settings, "voices.current", timeout=10)).get("voice")
    if voices and current not in voices:
        new_voice = summary.get("default_voice") or voices[0]
        await rpc_call(robot, settings, "voices.apply", {"voice": new_voice}, timeout=20)
        notes.append(f"voice {current} → {new_voice}")
    languages = summary.get("languages") or []
    language = (await rpc_call(robot, settings, "language.get", timeout=10)).get("language")
    if languages and language not in (None, "auto") and language not in languages:
        await rpc_call(robot, settings, "language.set", {"language": "auto", "scope": "all"}, timeout=20)
        notes.append(f"language {language} → automatic")
    detail = ", ".join(notes) if notes else "voice and language already supported"
    job.write(f"robot settings: {detail}")
    return detail


# Waking up and going to sleep. The Conversation App owns the motors while it runs (its movement
# loop streams head targets many times a second), so the console only moves the robot while the
# app is stopped: it wakes the robot just before starting the app, and stops the app just after
# putting the robot to sleep (the same order the app's own "go to sleep" uses).
INIT_HEAD_POSE = {"x": 0.0, "y": 0.0, "z": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
INIT_ANTENNAS = (-0.1745, 0.1745)  # the daemon's rest pose for the antennas
WAKE_DURATION_S = 3.0  # the daemon's wake_up takes ~1.5 s and ends with a fast head roll


async def motors_mode(robot: dict[str, Any]) -> str | None:
    _, motors = await rest(robot, "GET", "motors/status", timeout=5)
    return motors.get("mode") if isinstance(motors, dict) else None


async def wait_moves_done(robot: dict[str, Any], timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, running = await rest(robot, "GET", "move/running", timeout=5)
        if not running:
            return
        await asyncio.sleep(0.3)


async def gentle_wake(robot: dict[str, Any]) -> None:
    """Motors on (the daemon pins the targets to the present pose, so nothing jumps), then one slow move to the rest pose."""
    code, data = await rest(robot, "POST", "motors/set_mode/enabled", timeout=10)
    if code != 200:
        raise JobFailed(f"enabling the motors failed: HTTP {code} {data}")
    code, data = await rest(robot, "POST", "move/goto", timeout=10, body={
        "head_pose": INIT_HEAD_POSE, "antennas": list(INIT_ANTENNAS), "body_yaw": 0.0, "duration": WAKE_DURATION_S})
    if code != 200:
        raise JobFailed(f"moving to the rest pose failed: HTTP {code} {data}")
    await wait_moves_done(robot, WAKE_DURATION_S + 5)


async def current_app(robot: dict[str, Any]) -> tuple[str | None, str | None]:
    _, current = await rest(robot, "GET", "apps/current-app-status")
    if not isinstance(current, dict):
        return None, None
    return (current.get("info") or {}).get("name"), current.get("state")


async def stop_app(robot: dict[str, Any], timeout: float = 30) -> None:
    code, data = await rest(robot, "POST", "apps/stop-current-app", timeout=timeout)
    if code != 200:
        raise JobFailed(f"stop-current-app returned HTTP {code}: {data}")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        _, state = await current_app(robot)
        if state not in ("running", "starting", "stopping"):
            return
        await asyncio.sleep(0.5)


async def start_app_awake(job: Job, robot: dict[str, Any], app_name: str) -> None:
    """Make sure the robot is awake and the conversation app runs, waking it gently before the app starts."""
    step = job.step("Wake the robot up and start the conversation app")
    name, state = await current_app(robot)
    running = name == app_name and state in ("running", "starting")
    asleep = await motors_mode(robot) != "enabled"
    notes = []
    if running and asleep:
        # Never switch the motors on under a running app: it streams its own head targets, and
        # the head would jump to them at full speed. Stop it first (the daemon may lift the robot
        # to its rest pose itself when the app exits).
        await stop_app(robot)
        await asyncio.sleep(2)
        await wait_moves_done(robot, 10)
        running = False
        asleep = await motors_mode(robot) != "enabled"
        notes.append("app stopped while waking")
    if asleep:
        await gentle_wake(robot)
        notes.append(f"woke up ({WAKE_DURATION_S:.0f} s move to the rest pose)")
    if running:
        job.finish_step(step, detail="; ".join(notes + [f"app already {state}"]))
        return
    code, data = await rest(robot, "POST", f"apps/start-app/{app_name}", timeout=60)
    if code != 200:
        raise JobFailed(f"start-app returned HTTP {code}: {data}")
    for _ in range(90):
        _, state = await current_app(robot)
        if state == "running":
            break
        if state == "error":
            raise JobFailed("the app failed to start")
        await asyncio.sleep(1)
    else:
        raise JobFailed(f"the app did not reach 'running' within 90 s (state {state})")
    job.finish_step(step, detail="; ".join(notes + ["app running"]))


async def sleep_robot(robot: dict[str, Any], settings: Settings) -> str:
    """Stop the conversation app, then put the robot to sleep (motors off at the end).

    This order matters. When an app stops, the daemon lifts the robot back to its rest pose unless
    the head rests within 10 "magic mm" of the reference sleep pose, and a real robot can rest just
    outside that (one unit measured 10.2), so sleeping first and stopping the app after it would
    wake the robot right up again. Without an app nothing moves the robot after goto_sleep.
    """
    notes = []
    name, state = await current_app(robot)
    if name == settings.app_name and state in ("running", "starting"):
        await stop_app(robot)
        notes.append("conversation app stopped")
        await asyncio.sleep(2)  # the daemon's own post-app reset starts after a short debounce
        await wait_moves_done(robot, 10)
    if await motors_mode(robot) == "disabled":
        notes.append("already asleep")
    else:
        code, data = await rest(robot, "POST", "move/play/goto_sleep", timeout=10)
        if code != 200:
            raise JobFailed(f"goto_sleep returned HTTP {code}: {data}")
        await wait_moves_done(robot, 15)
        notes.append("asleep (motors off)")
    return "; ".join(notes)


async def sleep_step(job: Job, stack: dict[str, Any], settings: Settings) -> None:
    """After a robot's stack stops: stop its app (it cannot talk without a stack) and put it to sleep."""
    robot = {"host": stack["robot_host"], "port": stack.get("robot_port") or settings.daemon_port}
    step = job.step(f"Stop {stack['name']}'s conversation app and put it to sleep")
    try:
        job.finish_step(step, detail=await sleep_robot(robot, settings))
    except (httpx.HTTPError, JobFailed) as exc:
        job.finish_step(step, "warning", f"could not put the robot to sleep: {exc}")


async def sync_robot(job: Job, stack: dict[str, Any], settings: Settings, stacks: Stacks) -> None:
    """After a stack (re)start from the Voice stacks page: wake the robot, (re)connect its app, align voice/language."""
    robot = {"host": stack["robot_host"], "port": stack.get("robot_port") or settings.daemon_port,
             "name": stack["name"]}
    try:
        await connect_robot_side(job, robot, settings, None, stack, stacks)
    except (httpx.HTTPError, JobFailed, OSError, websockets.WebSocketException, TimeoutError, RpcError) as exc:
        job.write(f"robot not updated: {exc}")
        step = job.step(f"Update robot {stack['name']}")
        job.finish_step(step, "warning", f"the stack runs, but the robot was not updated ({exc}); open the robot to connect it")


# ---------------------------------------------------------------------- connect flow
async def find_conversation_app(robot: dict[str, Any], settings: Settings) -> str | None:
    code, data = await rest(robot, "GET", "apps/list-available/installed")
    if code != 200 or not isinstance(data, list):
        return None
    names = [a.get("name") for a in data if isinstance(a, dict)]
    if settings.app_name in names:
        return settings.app_name
    return next((n for n in names if n and "conversation" in n), None)


async def connect_job(job: Job, robot: dict[str, Any], settings: Settings, spark_host: str | None,
                      stacks: Stacks) -> dict[str, Any]:
    """Start this robot's own voice stack, start its conversation app and point the app at that stack."""

    step = job.step("Reach the robot daemon")
    try:
        code, status = await rest(robot, "GET", "daemon/status", timeout=5)
    except httpx.HTTPError as exc:
        raise JobFailed(f"the robot at {robot['host']}:{robot['port']} does not answer ({exc})") from exc
    if code != 200:
        raise JobFailed(f"daemon status returned HTTP {code}: {status}")
    job.finish_step(step, detail=f"daemon {status.get('state')}, version {status.get('version')}")

    if status.get("state") != "running":
        step = job.step("Start the robot daemon")
        code, data = await rest(robot, "POST", "daemon/start", params={"wake_up": "false"}, timeout=60)
        if code != 200:
            raise JobFailed(f"starting the daemon failed: HTTP {code} {data}")
        for _ in range(30):
            await asyncio.sleep(1)
            _, status = await rest(robot, "GET", "daemon/status")
            if status.get("state") == "running":
                break
        else:
            raise JobFailed(f"daemon did not reach 'running' (state {status.get('state')})")
        job.finish_step(step)

    step = job.step("Find the Reachy Mini Conversation App")
    app_name = await find_conversation_app(robot, settings)
    if not app_name:
        raise JobFailed("the conversation app is not installed on this robot; install it from the Reachy Mini app store")
    job.finish_step(step, detail=app_name)

    step = job.step("Start this robot's voice stack")
    existing = stacks.stack_for_robot(robot)
    stack = await stacks.ensure_robot_stack(job, robot)
    voice_port = stack["port"]
    job.finish_step(step, detail=f"{stack['project']} on port {voice_port}"
                    + (" (new, from the default configuration)" if existing is None else ""))

    return await connect_robot_side(job, robot, settings, spark_host, stack, stacks, app_name)


async def connect_robot_side(job: Job, robot: dict[str, Any], settings: Settings, spark_host: str | None,
                             stack: dict[str, Any], stacks: Stacks, app_name: str | None = None) -> dict[str, Any]:
    """With the stack running: wake the robot, start its app, point the app at the stack, align voice/language."""
    voice_port = stack["port"]
    if app_name is None:
        app_name = await find_conversation_app(robot, settings)
        if not app_name:
            raise JobFailed("the conversation app is not installed on this robot")
    await start_app_awake(job, robot, app_name)

    step = job.step("Open the app's control channel (JSON-RPC)")
    app_status = None
    last_error: Exception | None = None
    for _ in range(60):
        try:
            app_status = await rpc_call(robot, settings, "conversation.status", timeout=5)
            break
        except (OSError, websockets.WebSocketException, TimeoutError, RpcError) as exc:
            last_error = exc
            await asyncio.sleep(1)
    if app_status is None:
        raise JobFailed(f"no JSON-RPC answer on {rpc_url(robot, settings)}: {last_error}")
    job.finish_step(step)

    step = job.step("Point the app at this Spark's voice stack")
    host = spark_host or source_address_towards(robot["host"])
    if not host:
        raise JobFailed("could not work out which Spark address the robot can reach; choose one manually")
    current_target = (app_status.get("hf_connection_mode"), app_status.get("hf_direct_host"), app_status.get("hf_direct_port"))
    if current_target == ("local", host, voice_port):
        job.finish_step(step, detail=f"already ws://{host}:{voice_port}/v1/realtime")
    else:
        result = await rpc_call(robot, settings, "backend.config",
                                {"hf_mode": "local", "hf_host": host, "hf_port": voice_port}, timeout=20)
        job.finish_step(step, detail=f"ws://{host}:{voice_port}/v1/realtime — {result.get('message', 'saved')}")

    step = job.step("Wait for the app to connect to the voice stack")
    for _ in range(45):
        await asyncio.sleep(1)
        try:
            app_status = await rpc_call(robot, settings, "conversation.status", timeout=5)
        except (OSError, websockets.WebSocketException, TimeoutError, RpcError):
            continue  # the app may restart its backend
        if app_status.get("backend_connected"):
            job.finish_step(step, detail="connected")
            break
    else:
        state = (app_status or {}).get("backend_connection_state")
        error = (app_status or {}).get("backend_error")
        if error and "session slots" in error:
            job.finish_step(step, "warning",
                            f"port {voice_port} is taken by another client (probably another robot's app still set "
                            "to this address); stop that robot's app or point it at its own stack")
        else:
            job.finish_step(step, "warning", f"not connected yet (state {state}{', ' + error if error else ''})")

    step = job.step("Match the robot's voice and language to the stack")
    try:
        job.finish_step(step, detail=await align_voice_language(job, robot, settings, stacks.summary(stack["selection"])))
    except (OSError, websockets.WebSocketException, TimeoutError, RpcError) as exc:
        job.finish_step(step, "warning", f"could not check: {exc}")

    return {"app": app_name, "spark_host": host, "voice_port": voice_port, "stack": stack["id"], "status": app_status}
