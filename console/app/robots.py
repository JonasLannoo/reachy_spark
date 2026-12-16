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


async def wake_robot(robot: dict[str, Any]) -> str:
    """Turn the motors on and play the daemon's wake-up move.

    The daemon's wake_up does nothing when the robot already stands awake at its initial pose, so
    this is safe to call after every stack start. It does not switch the motors on by itself, and
    the wireless robot boots asleep with its motors off, so they are enabled first.
    """
    _, motors = await rest(robot, "GET", "motors/status", timeout=5)
    mode = motors.get("mode") if isinstance(motors, dict) else None
    if mode != "enabled":
        code, data = await rest(robot, "POST", "motors/set_mode/enabled", timeout=10)
        if code != 200:
            raise JobFailed(f"enabling the motors failed: HTTP {code} {data}")
    code, data = await rest(robot, "POST", "move/play/wake_up", timeout=10)
    if code != 200:
        raise JobFailed(f"wake_up failed: HTTP {code} {data}")
    return "motors on, waking up" if mode != "enabled" else "motors already on (no move if already awake)"


async def wake_step(job: Job, robot: dict[str, Any]) -> None:
    step = job.step("Wake the robot up")
    try:
        job.finish_step(step, detail=await wake_robot(robot))
    except (httpx.HTTPError, JobFailed) as exc:
        job.finish_step(step, "warning", f"could not wake the robot: {exc}")


async def sleep_step(job: Job, stack: dict[str, Any], settings: Settings) -> None:
    """After a robot's stack stops: put the robot to sleep (the daemon's goto_sleep also turns the motors off)."""
    robot = {"host": stack["robot_host"], "port": stack.get("robot_port") or settings.daemon_port}
    step = job.step(f"Put {stack['name']} to sleep")
    try:
        code, data = await rest(robot, "POST", "move/play/goto_sleep", timeout=10)
        if code != 200:
            raise JobFailed(f"goto_sleep returned HTTP {code}: {data}")
        job.finish_step(step, detail="going to sleep (motors off once it is down)")
    except (httpx.HTTPError, JobFailed) as exc:
        job.finish_step(step, "warning", f"could not put the robot to sleep: {exc}")


async def sync_robot(job: Job, stack: dict[str, Any], settings: Settings, stacks: Stacks) -> None:
    """After a stack (re)start: reconnect the robot's app to it and align voice/language."""
    robot = {"host": stack["robot_host"], "port": stack.get("robot_port") or settings.daemon_port}
    step = job.step(f"Update robot {stack['name']}")
    try:
        await rpc_call(robot, settings, "conversation.status", timeout=5)
    except (OSError, websockets.WebSocketException, TimeoutError, RpcError):
        job.finish_step(step, "warning", "the robot's app is not reachable now; open the robot to connect it")
        return
    host = source_address_towards(robot["host"])
    await rpc_call(robot, settings, "backend.config", {"hf_mode": "local", "hf_host": host, "hf_port": stack["port"]}, timeout=20)
    detail = await align_voice_language(job, robot, settings, stacks.summary(stack["selection"]))
    job.finish_step(step, detail=f"reconnected to ws://{host}:{stack['port']}/v1/realtime; {detail}")
    await wake_step(job, robot)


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
        step = job.step("Start the robot daemon (and wake the robot up)")
        code, data = await rest(robot, "POST", "daemon/start", params={"wake_up": "true"}, timeout=60)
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

    step = job.step("Start the conversation app")
    _, current = await rest(robot, "GET", "apps/current-app-status")
    current_name = ((current or {}).get("info") or {}).get("name") if isinstance(current, dict) else None
    current_state = current.get("state") if isinstance(current, dict) else None
    if current_name == app_name and current_state in ("running", "starting"):
        job.finish_step(step, detail=f"already {current_state}")
    else:
        code, data = await rest(robot, "POST", f"apps/start-app/{app_name}", timeout=60)
        if code != 200:
            raise JobFailed(f"start-app returned HTTP {code}: {data}")
        for _ in range(90):
            _, current = await rest(robot, "GET", "apps/current-app-status")
            current_state = current.get("state") if isinstance(current, dict) else None
            if current_state == "running":
                break
            if current_state == "error":
                raise JobFailed(f"the app failed to start: {current.get('error')}")
            await asyncio.sleep(1)
        else:
            raise JobFailed(f"the app did not reach 'running' within 90 s (state {current_state})")
        job.finish_step(step, detail="running")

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

    await wake_step(job, robot)
    return {"app": app_name, "spark_host": host, "voice_port": voice_port, "stack": stack["id"], "status": app_status}
