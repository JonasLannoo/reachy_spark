"""Find Reachy Mini robots on the LAN: mDNS (_reachy-mini._tcp) plus robots added by address."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx
from zeroconf import IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

SERVICE_TYPE = "_reachy-mini._tcp.local."
logger = logging.getLogger(__name__)


def _decode(props: dict[bytes, bytes | None]) -> dict[str, str]:
    out = {}
    for key, value in props.items():
        k = key.decode(errors="replace") if isinstance(key, bytes) else str(key)
        out[k] = value.decode(errors="replace") if isinstance(value, bytes) else ("" if value is None else str(value))
    return out


class Discovery:
    def __init__(self, state_dir: Path, daemon_port: int) -> None:
        self._state_file = state_dir / "robots.json"
        self._daemon_port = daemon_port
        self._robots: dict[str, dict[str, Any]] = {}
        self._azc: AsyncZeroconf | None = None
        self._browser: AsyncServiceBrowser | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self.mdns_error: str | None = None
        self.last_refresh: float | None = None
        for entry in self._load_manual():
            self._robots[entry["id"]] = {**entry, "source": "manual", "online": None}

    # ------------------------------------------------------------------ persistence of manual robots
    def _load_manual(self) -> list[dict[str, Any]]:
        try:
            return json.loads(self._state_file.read_text())
        except (OSError, ValueError):
            return []

    def _save_manual(self) -> None:
        manual = [{k: r[k] for k in ("id", "name", "host", "port")} for r in self._robots.values()
                  if r.get("source") == "manual"]
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        self._state_file.write_text(json.dumps(manual, indent=2) + "\n")

    # ------------------------------------------------------------------ mDNS
    async def start(self) -> None:
        try:
            self._azc = AsyncZeroconf(ip_version=IPVersion.V4Only)
            self._start_browser()
        except Exception as exc:  # noqa: BLE001
            self.mdns_error = f"mDNS unavailable: {exc}"
            logger.warning(self.mdns_error)

    def _start_browser(self) -> None:
        assert self._azc is not None
        self._browser = AsyncServiceBrowser(self._azc.zeroconf, [SERVICE_TYPE], handlers=[self._on_change])

    async def stop(self) -> None:
        if self._browser:
            await self._browser.async_cancel()
        if self._azc:
            await self._azc.async_close()

    def _on_change(self, zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange) -> None:
        if state_change is ServiceStateChange.Removed:
            for robot in self._robots.values():
                if robot.get("mdns_name") == name:
                    robot["mdns_gone"] = True
            return
        task = asyncio.ensure_future(self._resolve(zeroconf, service_type, name))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _resolve(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        info = AsyncServiceInfo(service_type, name)
        if not await info.async_request(zeroconf, 3000):
            return
        props = _decode(info.properties or {})
        addresses = info.parsed_addresses(IPVersion.V4Only)
        if props.get("address") in addresses:  # the robot's own idea of its LAN address first
            addresses.remove(props["address"])
            addresses.insert(0, props["address"])
        host = addresses[0] if addresses else None
        if not host:
            return
        robot_id = props.get("unit_id") or name
        robot = self._robots.get(robot_id) or self._by_host(host) or {}
        if robot.get("id") and robot["id"] != robot_id:
            self._robots.pop(robot["id"], None)
        robot.update({
            "id": robot_id,
            "name": props.get("robot_name") or name.split(".")[0],
            "host": host,
            "port": info.port or self._daemon_port,
            "addresses": addresses,
            "model": props.get("model"),
            "version": props.get("version"),
            "unit_id": props.get("unit_id"),
            "mdns_name": name,
            "mdns_gone": False,
            "source": "mdns" if robot.get("source") != "manual" else "manual",
            "last_seen": time.time(),
        })
        self._robots[robot_id] = robot
        if robot["source"] == "manual":
            self._save_manual()

    def _by_host(self, host: str) -> dict[str, Any] | None:
        return next((r for r in self._robots.values() if r.get("host") == host), None)

    # ------------------------------------------------------------------ probing
    async def probe(self, robot: dict[str, Any]) -> dict[str, Any]:
        await self._probe_host(robot)
        if not robot.get("online"):
            # A robot announced on several interfaces (e.g. a simulator on a host with Docker
            # bridges) may have been resolved to an address that does not answer: try the others.
            for address in [a for a in robot.get("addresses", []) if a != robot["host"]]:
                candidate = {**robot, "host": address}
                await self._probe_host(candidate)
                if candidate.get("online"):
                    robot.update(candidate)
                    break
        return robot

    async def _probe_host(self, robot: dict[str, Any]) -> dict[str, Any]:
        base = f"http://{robot['host']}:{robot['port']}/api"
        try:
            async with httpx.AsyncClient(timeout=2.5) as client:
                status = (await client.get(f"{base}/daemon/status")).json()
                try:
                    app = (await client.get(f"{base}/apps/current-app-status")).json()
                except (httpx.HTTPError, ValueError):
                    app = None
            robot.update({
                "online": True,
                "error": None,
                "daemon_state": status.get("state"),
                "name": status.get("robot_name") or robot.get("name"),
                "version": status.get("version") or robot.get("version"),
                "wireless": status.get("wireless_version"),
                "simulation": bool(status.get("simulation_enabled") or status.get("mockup_sim_enabled")),
                "hardware_id": status.get("hardware_id"),
                "app": ({"name": (app.get("info") or {}).get("name"), "state": app.get("state")}
                        if isinstance(app, dict) else None),
            })
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            robot.update({"online": False, "error": f"no answer from {robot['host']}:{robot['port']} ({type(exc).__name__})"})
        robot["probed_at"] = time.time()
        return robot

    async def refresh(self, wait: float = 3.0) -> list[dict[str, Any]]:
        """Send fresh mDNS queries, wait for answers, then check every robot over REST."""
        if self._azc is not None:
            if self._browser:
                await self._browser.async_cancel()
            self._start_browser()
            await asyncio.sleep(wait)
        await asyncio.gather(*(self.probe(r) for r in list(self._robots.values())))
        self.last_refresh = time.time()
        return self.list()

    def list(self) -> list[dict[str, Any]]:
        return sorted(self._robots.values(), key=lambda r: (not r.get("online"), r.get("name") or "", r["host"]))

    def get(self, robot_id: str) -> dict[str, Any] | None:
        return self._robots.get(robot_id)

    async def add_manual(self, host: str, port: int) -> dict[str, Any]:
        existing = self._by_host(host)
        if existing:
            return await self.probe(existing)
        robot = {"id": f"{host}:{port}", "name": host, "host": host, "port": port, "source": "manual"}
        self._robots[robot["id"]] = robot
        await self.probe(robot)
        self._save_manual()
        return robot

    def remove(self, robot_id: str) -> bool:
        robot = self._robots.pop(robot_id, None)
        if robot and robot.get("source") == "manual":
            self._save_manual()
        return robot is not None
