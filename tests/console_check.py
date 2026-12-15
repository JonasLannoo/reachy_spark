"""End-to-end check of the console against a robot (real or tests/robot-sim).

Calls, through the console, every REST path and JSON-RPC method the pages use:

    python tests/console_check.py --console http://<spark-ip>:8090 [--robot <name-or-host>] [--moves]

Needs `websockets` (pip install websockets). --moves also sends small head and
antenna moves, so only use it when the robot has room to move.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import urllib.parse
import urllib.request

import websockets

results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail[:140]}")


def http(base: str, method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            text = resp.read().decode()
            return resp.status, json.loads(text) if text else None
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text


def check_rest(base: str, rid: str, method: str, path: str, body=None, expect=lambda d: True) -> object:
    status, data = http(base, method, f"/api/robots/{rid}/rest/{path}", body)
    ok = status == 200 and expect(data)
    record(f"REST {method} {path}", ok, f"HTTP {status} {json.dumps(data)[:100]}")
    return data


async def rpc_checks(base: str, rid: str) -> None:
    url = base.replace("http", "ws", 1) + f"/api/robots/{rid}/rpc"
    async with websockets.connect(url) as ws:
        counter = 0
        notes: list[dict] = []

        async def call(method: str, params: dict | None = None):
            nonlocal counter
            counter += 1
            rid_ = f"chk-{counter}"
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid_, "method": method, "params": params or {}}))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 20))
                if msg.get("id") == rid_:
                    return msg
                notes.append(msg)

        async def check(method: str, params: dict | None = None, expect=lambda r: True) -> object:
            msg = await call(method, params)
            ok = "result" in msg and expect(msg["result"])
            record(f"RPC {method}", ok, json.dumps(msg.get("result", msg.get("error")))[:120])
            return msg.get("result")

        status = await check("conversation.status", expect=lambda r: "hf_connection_mode" in r)
        await check("conversation.history", expect=lambda r: "events" in r)
        await check("conversation.mic", expect=lambda r: "muted" in r)
        await check("personalities.list", expect=lambda r: isinstance(r.get("choices"), list))
        await check("personalities.all", expect=lambda r: isinstance(r.get("personalities"), list))
        await check("voices.current", expect=lambda r: "voice" in r)
        await check("voices.list", expect=lambda r: isinstance(r, list))
        await check("language.get", expect=lambda r: "language" in r)
        await check("vision.get", expect=lambda r: "enabled" in r)
        await check("memory.list", expect=lambda r: "facts" in r)
        if status and status.get("simulated"):
            # State-changing calls only against the simulator.
            await check("personalities.save", {"name": "console_check", "instructions": "Test.", "greeting": "",
                                               "tools_text": "dance\n", "voice": "Ryan", "overwrite": True})
            await check("personalities.apply", {"name": "console_check", "persist": False}, lambda r: r.get("ok"))
            await check("voices.apply", {"voice": "Vivian"}, lambda r: r.get("ok"))
            await check("language.set", {"language": "fr", "scope": "all"}, lambda r: r.get("language") == "fr")
            await check("gestures.set_level", {"level": "every_sentence"}, lambda r: r.get("level") == "every_sentence")
            await check("gestures.set_enabled", {"enabled": False}, lambda r: r.get("enabled") is False)
            await check("speech.config", {"local_barge_in_enabled": False})
            await check("memory.set_enabled", {"enabled": True})
            await check("personalities.apply", {"name": "default"}, lambda r: r.get("ok"))
            await check("personalities.delete", {"name": "console_check"}, lambda r: r.get("ok"))
            notes.clear()
            await check("conversation.say", {"text": "Hello from the console check"}, lambda r: r.get("ok"))
            await asyncio.sleep(2)
            while True:
                try:
                    notes.append(json.loads(await asyncio.wait_for(ws.recv(), 0.5)))
                except asyncio.TimeoutError:
                    break
            methods = {n.get("method") for n in notes}
            record("RPC notifications relayed (transcript + turn)",
                   {"conversation.transcript", "conversation.turn"} <= methods, ", ".join(sorted(m for m in methods if m)))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--console", required=True, help="e.g. http://10.15.211.247:8090")
    parser.add_argument("--robot", help="robot name or host (default: first online robot)")
    parser.add_argument("--moves", action="store_true", help="also send small head/antenna moves")
    args = parser.parse_args()
    base = args.console.rstrip("/")

    status, data = http(base, "POST", "/api/robots/refresh")
    robots = [r for r in data["robots"] if r.get("online")]
    record("robots refresh", status == 200 and bool(robots), f"{len(robots)} online robot(s)")
    if args.robot:
        robots = [r for r in robots if args.robot in (r.get("name"), r.get("host"))]
    if not robots:
        print("no robot to test")
        return 1
    robot = robots[0]
    rid = urllib.parse.quote(robot["id"], safe="")
    print(f"robot: {robot['name']} at {robot['host']}:{robot['port']}")

    status, job = http(base, "POST", f"/api/robots/{rid}/connect", {})
    record("connect job started", status == 200, str(job)[:100])
    while job.get("status") == "running":
        import time
        time.sleep(2)
        _, job = http(base, "GET", f"/api/jobs/{job['id']}")
    record("connect job", job["status"] == "succeeded",
           " / ".join(f"{s['text']}: {s['state']}" for s in job["steps"]) + (f" ERROR {job['error']}" if job["error"] else ""))

    check_rest(base, rid, "GET", "daemon/status", expect=lambda d: d.get("state") == "running")
    check_rest(base, rid, "GET", "motors/status", expect=lambda d: "mode" in d)
    check_rest(base, rid, "GET", "state/full", expect=lambda d: "head_pose" in d)
    check_rest(base, rid, "GET", "apps/current-app-status", expect=lambda d: d and d.get("state") == "running")
    check_rest(base, rid, "GET", "apps/list-available/installed", expect=lambda d: isinstance(d, list))
    check_rest(base, rid, "GET", "apps/startup-app", expect=lambda d: "startup_app" in d)
    check_rest(base, rid, "GET", "daemon/robot-name")
    check_rest(base, rid, "GET", "move/running", expect=lambda d: isinstance(d, list))
    if args.moves:
        check_rest(base, rid, "POST", "move/goto", {
            "head_pose": {"x": 0, "y": 0, "z": 0.005, "roll": 0, "pitch": 0.1, "yaw": 0.2},
            "antennas": [0.3, -0.3], "body_yaw": 0, "duration": 1, "interpolation": "minjerk"},
            expect=lambda d: "uuid" in d)
        check_rest(base, rid, "POST", "move/play/wake_up", expect=lambda d: "uuid" in d)

    asyncio.run(rpc_checks(base, rid))
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
