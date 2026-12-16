"""Find Reachy Mini robots on the LAN: mDNS (_reachy-mini._tcp) plus robots added by address."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx
from zeroconf import IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

SERVICE_TYPE = "_reachy-mini._tcp.local."
# The robots' own OS announces itself as a workstation (avahi). Several robots on one network all
# start out as "reachy-mini.local"; avahi renames the later ones (reachy-mini-2.local, ...), but the
# daemon keeps announcing its service with the original host name. These host records are used to
# find a robot's real address when its service record points at another robot.
WORKSTATION_TYPE = "_workstation._tcp.local."
logger = logging.getLogger(__name__)


def _usable(address: str | None) -> bool:
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast)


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
        self._hosts: dict[str, list[str]] = {}  # robot-like workstation host name -> IPv4 addresses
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
        self._browser = AsyncServiceBrowser(self._azc.zeroconf, [SERVICE_TYPE, WORKSTATION_TYPE],
                                            handlers=[self._on_change])

    async def stop(self) -> None:
        if self._browser:
            await self._browser.async_cancel()
        if self._azc:
            await self._azc.async_close()

    def _on_change(self, zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange) -> None:
        if service_type == WORKSTATION_TYPE:
            if "reachy" not in name.lower():
                return
            if state_change is ServiceStateChange.Removed:
                self._hosts.pop(name, None)
                return
            coro = self._resolve_host(zeroconf, service_type, name)
        elif state_change is ServiceStateChange.Removed:
            for robot in self._robots.values():
                if robot.get("mdns_name") == name:
                    robot["mdns_gone"] = True
            return
        else:
            coro = self._resolve(zeroconf, service_type, name)
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _resolve_host(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        info = AsyncServiceInfo(service_type, name)
        if await info.async_request(zeroconf, 3000):
            self._hosts[name] = [a for a in info.parsed_addresses(IPVersion.V4Only) if _usable(a)]

    async def _resolve(self, zeroconf: Zeroconf, service_type: str, name: str) -> None:
        info = AsyncServiceInfo(service_type, name)
        if not await info.async_request(zeroconf, 3000):
            return
        props = _decode(info.properties or {})
        # Candidate addresses: the robot's own idea of its LAN address first, then whatever its
        # announced host name resolves to. Both can be wrong (127.0.0.1, or a host name that
        # another robot owns); probe() checks the answer against the robot's unit id.
        addresses = [a for a in [props.get("address"), *info.parsed_addresses(IPVersion.V4Only)] if _usable(a)]
        addresses = list(dict.fromkeys(addresses))
        robot_id = props.get("unit_id") or name
        robot = self._robots.get(robot_id) or self._manual_for_unit(robot_id) or {}
        if robot.get("id") and robot["id"] != robot_id:
            self._robots.pop(robot["id"], None)
        keep_host = robot.get("source") == "manual" or robot.get("host_verified")
        robot.update({
            "id": robot_id,
            "name": props.get("robot_name") or name.split(".")[0],
            "host": robot["host"] if keep_host and robot.get("host") else (addresses[0] if addresses else None),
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

    def _manual_for_unit(self, unit_id: str) -> dict[str, Any] | None:
        """A robot added by address that turned out to be this announced robot."""
        return next((r for r in self._robots.values()
                     if r.get("source") == "manual" and r.get("hardware_id") == unit_id), None)

    def _by_host(self, host: str) -> dict[str, Any] | None:
        return next((r for r in self._robots.values() if r.get("host") == host), None)

    # ------------------------------------------------------------------ probing
    async def probe(self, robot: dict[str, Any]) -> dict[str, Any]:
        """Check the robot over REST, making sure the address answers as *this* robot.

        A robot's announced address can be wrong: several robots announce the same host name, or
        a robot announces 127.0.0.1. When the unit id is known, every candidate address is probed
        until one answers with a matching hardware id.
        """
        expected = robot.get("unit_id")
        own = [a for a in dict.fromkeys([robot.get("host"), *robot.get("addresses", [])]) if a]
        others: list[str] = []
        if expected and robot.get("source") != "manual":
            others = [a for addrs in self._hosts.values() for a in addrs if a not in own]
        candidates = list(dict.fromkeys(own + others))
        mismatch: dict[str, Any] | None = None
        for address in candidates:
            candidate = {**robot, "host": address}
            await self._probe_host(candidate)
            if not candidate.get("online"):
                continue
            if expected and candidate.get("hardware_id") and candidate["hardware_id"] != expected:
                if address in own:
                    mismatch = mismatch or candidate  # its announced address belongs to another robot
                continue
            candidate["host_verified"] = bool(expected)
            robot.update(candidate)
            return robot
        robot["host_verified"] = False
        if mismatch:
            robot.update({
                "online": False, "daemon_state": None, "app": None,
                "error": (f"announced at {mismatch['host']}, but that address answers as another robot "
                          f"({mismatch.get('name')}); add this robot by IP address"),
            })
        elif not candidates:
            robot.update({"online": False, "error": "announced without a usable address; add this robot by IP address"})
        else:
            robot["host"] = robot.get("host") or candidates[0]
            await self._probe_host(robot)  # report the error of the primary address
        robot["probed_at"] = time.time()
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
        return sorted(self._robots.values(), key=lambda r: (not r.get("online"), r.get("name") or "", r.get("host") or ""))

    def get(self, robot_id: str) -> dict[str, Any] | None:
        return self._robots.get(robot_id)

    async def add_manual(self, host: str, port: int) -> dict[str, Any]:
        existing = self._by_host(host)
        if existing and existing.get("host_verified") is not False:
            return await self.probe(existing)
        robot = {"id": f"{host}:{port}", "name": host, "host": host, "port": port, "source": "manual"}
        await self._probe_host(robot)
        # The same robot may already be listed from mDNS (possibly with a wrong address): merge.
        announced = self._robots.get(robot.get("hardware_id") or "")
        if announced:
            announced.update({k: v for k, v in robot.items() if k != "id"})
            announced["host_verified"] = True
            robot = announced
        self._robots[robot["id"]] = robot
        self._save_manual()
        return robot

    def remove(self, robot_id: str) -> bool:
        robot = self._robots.pop(robot_id, None)
        if robot and robot.get("source") == "manual":
            self._save_manual()
        return robot is not None
