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
from .stack import Stack, StackError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
settings = load_settings()
settings.state_dir.mkdir(parents=True, exist_ok=True)
discovery = Discovery(settings.state_dir, settings.daemon_port)
stack = Stack(settings)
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
        "stack": stack.active_summary(),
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


@app.get("/api/robots/{robot_id}")
async def robot_detail(robot_id: str) -> dict[str, Any]:
    robot = await discovery.probe(_robot(robot_id))
    return {**robot, "suggested_spark_address": source_address_towards(robot["host"])}


@app.post("/api/robots/{robot_id}/connect")
async def connect_robot(robot_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    robot = _robot(robot_id)
    spark_host = (payload.get("spark_host") or "").strip() or None
    return _start_job(
        "robot-connect", f"Connect {robot.get('name') or robot['host']}",
        lambda job: robot_api.connect_job(job, robot, settings, spark_host),
        exclusive=f"robot-{robot_id}",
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


# ---------------------------------------------------------------------- voice stack
@app.get("/api/stack")
async def stack_overview() -> dict[str, Any]:
    return stack.overview()


@app.get("/api/stack/status")
async def stack_status() -> dict[str, Any]:
    return await stack.status()


@app.post("/api/stack/preview")
async def stack_preview(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        return {"compose_override": stack.render_override(payload.get("selection") or {})}
    except StackError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/stack/apply")
async def stack_apply(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    selection = payload.get("selection") or {}
    try:
        stack.validate(selection)
    except StackError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _start_job("stack-apply", "Apply building blocks", lambda job: stack.apply_job(job, selection),
                      exclusive="stack")


@app.post("/api/stack/test")
async def stack_test(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    offline = bool(payload.get("offline"))
    title = "Voice test" + (" (offline)" if offline else "")
    return _start_job("stack-test", title, lambda job: stack.smoke_job(job, offline), exclusive="stack")


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
