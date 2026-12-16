"""Reachy Spark console: robot discovery and control, and voice-stack building blocks."""

from __future__ import annotations

import base64
import binascii
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import robots as robot_api
from .config import load_settings
from .discovery import Discovery
from .jobs import JobRunner
from .netutil import host_ipv4_addresses, source_address_towards
from .stack import DEFAULT, Stacks, StackError, cleanup_legacy_shared, host_memory_gb

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
settings = load_settings()
settings.state_dir.mkdir(parents=True, exist_ok=True)
discovery = Discovery(settings.state_dir, settings.daemon_port)
cleanup_legacy_shared(settings)
stacks = Stacks(settings)
jobs = JobRunner()
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    await discovery.start()
    yield
    await discovery.stop()


app = FastAPI(title="Reachy Spark console", lifespan=lifespan)


# ---------------------------------------------------------------------- optional password
def _authorised(header: str | None) -> bool:
    if not settings.password:
        return True
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        _, _, password = base64.b64decode(header[6:]).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return False
    return secrets.compare_digest(password, settings.password)


@app.middleware("http")
async def basic_auth(request: Request, call_next: Any) -> Response:
    if not _authorised(request.headers.get("authorization")):
        return Response("Password required", status_code=401,
                        headers={"WWW-Authenticate": 'Basic realm="Reachy Spark console"'})
    return await call_next(request)


def _robot(robot_id: str) -> dict[str, Any]:
    robot = discovery.get(robot_id)
    if robot is None:
        raise HTTPException(404, f"unknown robot {robot_id!r}; refresh the robot list")
    return robot


def _robot_lock(key: str) -> str:
    """Jobs for one robot (connect, start/stop/test its stack) exclude each other; other robots' jobs run in parallel."""
    return f"robot:{key}"


def _stack_lock(stack: dict[str, Any]) -> str:
    return _robot_lock(stack["robot_key"]) if stack.get("robot_key") else f"stack:{stack['id']}"


def _start_job(kind: str, title: str, work: Any, exclusive: str | None = None) -> dict[str, Any]:
    try:
        job = jobs.start(kind, title, work, exclusive=exclusive)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return job.to_dict()


# ---------------------------------------------------------------------- general
@app.get("/api/info")
async def info() -> dict[str, Any]:
    return {
        "spark_addresses": host_ipv4_addresses(),
        "voice_port": settings.voice_port,
        "app_port": settings.app_port,
        "default_config": stacks.summary(stacks.get(DEFAULT)["selection"]),
        "password_protected": bool(settings.password),
        "mdns_error": discovery.mdns_error,
    }


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str, since: int = 0) -> dict[str, Any]:
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "unknown job")
    return job.to_dict(since)


# ---------------------------------------------------------------------- robots
@app.get("/api/robots")
async def list_robots() -> dict[str, Any]:
    return {"robots": discovery.list(), "last_refresh": discovery.last_refresh, "mdns_error": discovery.mdns_error}


@app.post("/api/robots/refresh")
async def refresh_robots() -> dict[str, Any]:
    robots = await discovery.refresh()
    return {"robots": robots, "last_refresh": discovery.last_refresh, "mdns_error": discovery.mdns_error}


@app.post("/api/robots")
async def add_robot(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    host = str(payload.get("host", "")).strip()
    if not host or "/" in host or " " in host:
        raise HTTPException(400, "enter an IP address or hostname, e.g. 192.168.1.23 or reachy-mini.local")
    port = int(payload.get("port") or settings.daemon_port)
    return await discovery.add_manual(host, port)


@app.delete("/api/robots/{robot_id}")
async def remove_robot(robot_id: str) -> dict[str, Any]:
    return {"removed": discovery.remove(robot_id)}


async def _robot_stack(robot: dict[str, Any]) -> dict[str, Any]:
    """The robot's own stack, or what it will get from the default configuration."""
    stack = stacks.stack_for_robot(robot)
    if stack is None:
        return {"exists": False, "running": False, "summary": stacks.summary(stacks.get(DEFAULT)["selection"])}
    status = await stacks.status(stack["id"])
    shown = stack.get("running_selection") if status["running"] and stack.get("running_selection") else stack["selection"]
    return {"exists": True, "id": stack["id"], "name": stack["name"], "port": stack["port"],
            "project": stack["project"], "running": status["running"], "state": status["state"],
            "pending_changes": stack.get("pending_changes", False), "summary": stacks.summary(shown)}


@app.get("/api/robots/{robot_id}")
async def robot_detail(robot_id: str) -> dict[str, Any]:
    robot = await discovery.probe(_robot(robot_id))
    return {**robot, "suggested_spark_address": source_address_towards(robot["host"]) if robot.get("host") else None, "stack": await _robot_stack(robot)}


@app.post("/api/robots/{robot_id}/connect")
async def connect_robot(robot_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    robot = _robot(robot_id)
    spark_host = (payload.get("spark_host") or "").strip() or None
    return _start_job(
        "robot-connect", f"Connect {robot.get('name') or robot['host']}",
        lambda job: robot_api.connect_job(job, robot, settings, spark_host, stacks),
        exclusive=_robot_lock(stacks.robot_key(robot)),
    )


@app.post("/api/robots/{robot_id}/rpc-call")
async def robot_rpc_call(robot_id: str, payload: dict[str, Any] = Body(...)) -> Any:
    """One JSON-RPC request (used by the raw console; the pages use the WebSocket bridge)."""
    robot = _robot(robot_id)
    try:
        return {"result": await robot_api.rpc_call(robot, settings, str(payload["method"]), payload.get("params") or {})}
    except robot_api.RpcError as exc:
        return {"error": exc.error}
    except (OSError, TimeoutError) as exc:
        raise HTTPException(502, f"conversation app not reachable: {exc}") from exc


@app.websocket("/api/robots/{robot_id}/rpc")
async def robot_rpc_bridge(websocket: WebSocket, robot_id: str) -> None:
    if not _authorised(websocket.headers.get("authorization")):
        await websocket.close(code=4401)
        return
    robot = discovery.get(robot_id)
    await websocket.accept()
    if robot is None:
        await websocket.close(code=4404, reason="unknown robot")
        return
    await robot_api.bridge(websocket, robot, settings)


@app.api_route("/api/robots/{robot_id}/rest/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def robot_rest(robot_id: str, path: str, request: Request) -> JSONResponse:
    """Forward a call to the robot daemon's REST API (http://<robot>:8000/api/<path>)."""
    robot = _robot(robot_id)
    raw = await request.body()
    body: Any = None
    if raw:
        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "request body must be JSON") from exc
    try:
        status, data = await robot_api.rest(robot, request.method, path, params=dict(request.query_params),
                                            body=body, timeout=30)
    except httpx.HTTPError as exc:
        return JSONResponse({"detail": f"robot not reachable: {exc}"}, status_code=502)
    return JSONResponse(data, status_code=status)


# ---------------------------------------------------------------------- voice stacks
def _stack_call(fn: Any, *args: Any) -> Any:
    try:
        return fn(*args)
    except StackError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/stacks")
async def list_stacks() -> dict[str, Any]:
    return await stacks.list_with_status()


@app.get("/api/stacks/{stack_id}")
async def stack_overview(stack_id: str) -> dict[str, Any]:
    return _stack_call(stacks.overview, stack_id)


@app.get("/api/stacks/{stack_id}/status")
async def stack_status(stack_id: str) -> dict[str, Any]:
    _stack_call(stacks.get, stack_id)
    return await stacks.status(stack_id)


@app.post("/api/stacks/{stack_id}/preview")
async def stack_preview(stack_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    stack = _stack_call(stacks.get, stack_id)
    return {"compose_override": _stack_call(stacks.render_override, payload.get("selection") or {}, stack["name"]),
            "file": stack["override"]}


@app.put("/api/stacks/{stack_id}/config")
async def stack_save_config(stack_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Save a stack's building blocks without restarting it."""
    stack = _stack_call(stacks.save_config, stack_id, payload.get("selection") or {})
    return {"stack": stack, "summary": stacks.summary(stack["selection"])}


def _after_start(job: Any, stack: dict[str, Any]) -> Any:
    return robot_api.sync_robot(job, stack, settings, stacks)


async def _stop_and_sleep(job: Any, stack: dict[str, Any], remove: bool) -> dict[str, Any]:
    """Stop (or remove) a robot's stack, then put its robot to sleep: it cannot talk any more."""
    result = await (stacks.delete_job if remove else stacks.stop_job)(job, stack["id"])
    await robot_api.sleep_step(job, stack, settings)
    return result


def _robot_stack_or_400(stack_id: str) -> dict[str, Any]:
    stack = _stack_call(stacks.get, stack_id)
    if stack["kind"] != "robot":
        raise HTTPException(400, "the default configuration does not run; open a robot to start its stack")
    return stack


@app.post("/api/stacks/{stack_id}/start")
async def stack_start(stack_id: str) -> dict[str, Any]:
    stack = _robot_stack_or_400(stack_id)
    return _start_job("stack-start", f"Start the voice stack of {stack['name']}",
                      lambda job: stacks.start_job(job, stack_id, after_start=_after_start), exclusive=_stack_lock(stack))


@app.post("/api/stacks/{stack_id}/restart")
async def stack_restart(stack_id: str) -> dict[str, Any]:
    stack = _robot_stack_or_400(stack_id)
    return _start_job("stack-restart", f"Restart the voice stack of {stack['name']}",
                      lambda job: stacks.start_job(job, stack_id, restart=True, after_start=_after_start), exclusive=_stack_lock(stack))


@app.post("/api/stacks/{stack_id}/stop")
async def stack_stop(stack_id: str) -> dict[str, Any]:
    stack = _robot_stack_or_400(stack_id)
    return _start_job("stack-stop", f"Stop the voice stack of {stack['name']}",
                      lambda job: _stop_and_sleep(job, stack, remove=False), exclusive=_stack_lock(stack))


@app.post("/api/stacks/{stack_id}/test")
async def stack_test(stack_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    stack = _stack_call(stacks.get, stack_id)
    offline = bool(payload.get("offline"))
    title = f"Voice test: {stack['name']}" + (" (no internet)" if offline else "")
    return _start_job("stack-test", title, lambda job: stacks.smoke_job(job, stack_id, offline),
                      exclusive="voice-test")  # one isolated test project at a time


@app.delete("/api/stacks/{stack_id}")
async def stack_delete(stack_id: str) -> dict[str, Any]:
    stack = _stack_call(stacks.get, stack_id)
    if stack["kind"] != "robot":
        raise HTTPException(400, "the default configuration cannot be removed")
    return _start_job("stack-delete", f"Remove the voice stack of {stack['name']}",
                      lambda job: _stop_and_sleep(job, stack, remove=True), exclusive=_stack_lock(stack))


@app.get("/api/memory")
async def memory() -> dict[str, float]:
    return host_memory_gb()


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
