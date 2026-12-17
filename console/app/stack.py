"""Voice stacks: a default configuration (a template, never running) and one stack per robot.

* The default configuration is the selection of building blocks a robot's
  stack starts with. It does not run. Saving it writes
  ``state/stacks/default/compose.blocks.yaml``, which the voice test uses.
* A robot stack is compose.yaml's ``llama`` + ``pipeline`` services (profile
  ``stack``) started as Compose project ``reachy-voice-<slug>`` on its own port,
  with override ``state/stacks/<slug>/compose.blocks.yaml``. It is created and
  started when the robot's page is opened, and can then be stopped, started,
  restarted and reconfigured.

``selection`` is what a stack is configured with; ``running_selection`` is what
it was last started with. When they differ the page asks for a restart.
The registry lives in state/stacks.json.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx
import yaml

from .config import Settings, set_env_value
from .jobs import Job, JobFailed, run_command

DEFAULT = "default"
PROJECT_PREFIX = "reachy-voice"
PROFILE = "stack"
RUNTIME_SERVICES = ("llama", "pipeline")
LLM_ALIAS = "${LLM_ALIAS:-local-gemma}"
PORTS = range(8765, 8800)
# Measured on a DGX Spark (default blocks, one stack): pipeline 6.7 GB GPU + 5.8 GB RAM,
# llama 6.9 GB GPU + 2.8 GB RAM, so about 22 GB per stack.
PIPELINE_MEMORY_GB = 12.5
LLAMA_HOST_MEMORY_GB = 3.0
DEFAULT_LLM_MEMORY_GB = 8.0
MEMORY_MARGIN_GB = 6.0

PIPELINE_BASE_ARGS = [
    "speech-to-speech", "serve",
    "--host", "0.0.0.0",
    "--port", "8765",
    "--llm_backend", "responses-api",
    "--model_name", LLM_ALIAS,
    "--responses_api_base_url", "http://llama:8080/v1",
    # llama.cpp runs without --api-key; upstream's "" is rejected by the openai 3.x SDK.
    "--responses_api_api_key", "local-no-key",
    "--init_chat_prompt", "You are a helpful assistant",
]

AfterStart = Callable[[Job, dict[str, Any]], Awaitable[None]]


class StackError(ValueError):
    """A request that cannot be carried out (unknown stack, invalid selection, ...)."""


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:40] or "robot"


def host_memory_gb() -> dict[str, float]:
    """Host memory from /proc/meminfo (on GB10 the GPU uses the same unified memory)."""
    values: dict[str, float] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                values[key] = int(rest.split()[0]) / 1024 / 1024
    except OSError:
        pass
    return {"total_gb": round(values.get("MemTotal", 0), 1), "available_gb": round(values.get("MemAvailable", 0), 1)}


class Stacks:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # Jobs of different robots run in parallel; only the memory check, downloads and container
        # start are taken one stack at a time (the memory check must see the other stack running).
        self._start_lock = asyncio.Lock()
        self._migrate()

    # ================================================================== catalog
    def catalog(self) -> dict[str, Any]:
        return yaml.safe_load(self.settings.catalog_file.read_text(encoding="utf-8"))

    def blocks(self) -> dict[str, dict[str, Any]]:
        return {b["id"]: b for b in self.catalog()["blocks"]}

    def validate(self, selection: dict[str, str]) -> dict[str, dict[str, Any]]:
        catalog = self.catalog()
        blocks = {b["id"]: b for b in catalog["blocks"]}
        chosen: dict[str, dict[str, Any]] = {}
        for slot in catalog["slots"]:
            block_id = selection.get(slot) or catalog["defaults"][slot]
            block = blocks.get(block_id)
            if block is None:
                raise StackError(f"unknown block {block_id!r} for slot {slot!r}")
            if block["slot"] != slot:
                raise StackError(f"block {block_id!r} belongs to slot {block['slot']!r}, not {slot!r}")
            if block.get("requires_extra"):
                raise StackError(
                    f"{block['name']} needs the speech-to-speech extra '{block['requires_extra']}', "
                    "which the pipeline image does not include"
                )
            chosen[slot] = block
        return chosen

    def normalise(self, selection: dict[str, str]) -> dict[str, str]:
        return {slot: block["id"] for slot, block in self.validate(selection).items()}

    def asset_present(self, asset: dict[str, Any]) -> bool:
        cache = self.settings.cache_dir
        if asset["type"] == "torch_hub":
            owner, name = asset["repo"].split("/")
            marker = cache / "torch" / "hub" / f"{owner}_{name}_{asset['ref_used_by_code']}" / ".pinned_commit"
            return marker.exists() and marker.read_text().strip() == asset["commit"]
        repo_dir = cache / "huggingface" / "hub" / ("models--" + asset["repo_id"].replace("/", "--"))
        snapshot = repo_dir / "snapshots" / asset["revision"]
        if not snapshot.is_dir():
            return False
        patterns = asset.get("allow_patterns") or []
        literal = [p for p in patterns if not any(ch in p for ch in "*?[")]
        if literal:
            return all((snapshot / p).exists() for p in literal)
        return any(snapshot.iterdir())

    def block_downloaded(self, block: dict[str, Any]) -> bool:
        return all(self.asset_present(a) for a in block.get("assets", []))

    def missing_blocks(self, chosen: dict[str, dict[str, Any]]) -> list[str]:
        common_ok = all(self.asset_present(a) for a in self.catalog().get("common_assets", []))
        missing = [b["id"] for b in chosen.values() if not self.block_downloaded(b)]
        if not common_ok and not missing:
            missing = [next(iter(chosen.values()))["id"]]  # provisioning always includes common assets
        return missing

    def memory_estimate_gb(self, selection: dict[str, str]) -> float:
        llm = self.blocks().get(selection.get("llm", ""), {})
        return float(llm.get("vram_gb") or DEFAULT_LLM_MEMORY_GB) + LLAMA_HOST_MEMORY_GB + PIPELINE_MEMORY_GB

    @staticmethod
    def llama_command(block: dict[str, Any]) -> list[str]:
        llama = block["llama"]
        repo_rev, filename = llama["model"].rsplit("/", 1)
        repo_id, _, revision = repo_rev.partition("@")
        model_path = f"/models/hub/models--{repo_id.replace('/', '--')}/snapshots/{revision}/{filename}"
        return ["-m", model_path, "--alias", LLM_ALIAS, "-ngl", "all", *[str(a) for a in llama.get("args", [])],
                "--host", "0.0.0.0", "--port", "8080"]

    def render_override(self, selection: dict[str, str], stack_name: str = "") -> str:
        chosen = self.validate(selection)
        args = list(PIPELINE_BASE_ARGS)
        for slot in ("stt", "tts", "turn"):
            args.extend(str(a) for a in chosen[slot].get("pipeline_args", []))
        doc = {"services": {"llama": {"command": self.llama_command(chosen["llm"])},
                            "pipeline": {"command": args}}}
        header = (
            "# Generated by the console (voice stacks page). Do not edit by hand: change the\n"
            "# selection in the console, or edit stack/catalog.yaml and save again.\n"
            + (f"# Stack: {stack_name}\n" if stack_name else "")
            + "".join(f"#   {slot}: {block['id']}\n" for slot, block in chosen.items())
        )
        return header + yaml.safe_dump(doc, sort_keys=False, width=1000)

    def summary(self, selection: dict[str, str]) -> dict[str, Any]:
        """Names, voices and languages of a selection (what the robot pages offer)."""
        blocks = self.blocks()
        chosen = {slot: blocks.get(block_id) or {} for slot, block_id in selection.items()}
        tts, stt = chosen.get("tts", {}), chosen.get("stt", {})

        def langs(block: dict[str, Any]) -> list[str] | None:
            value = block.get("languages")
            return list(value) if isinstance(value, list) else None

        tts_langs, stt_langs = langs(tts), langs(stt)
        if tts_langs is not None and stt_langs is not None:
            languages = [code for code in tts_langs if code in stt_langs]
        else:
            languages = tts_langs or stt_langs or []
        return {
            "selection": selection,
            "names": {slot: chosen[slot].get("name", block_id) for slot, block_id in selection.items()},
            "voices": list(tts.get("voices") or []),
            "default_voice": tts.get("default_voice"),
            "languages": languages,
            "memory_estimate_gb": self.memory_estimate_gb(selection),
        }

    # ================================================================== registry
    @property
    def _registry_file(self) -> Path:
        return self.settings.state_dir / "stacks.json"

    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self._registry_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"stacks": {}, "assignments": {}, "ports": {}}

    def _save(self, registry: dict[str, Any]) -> None:
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._registry_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._registry_file)

    def _migrate(self) -> None:
        """Create the default configuration; convert state written by earlier versions."""
        registry = self._load()
        stacks = registry["stacks"]
        changed = False
        if DEFAULT not in stacks:
            selection = dict(self.catalog()["defaults"])
            old_shared = stacks.pop("shared", None)  # earlier versions ran a shared stack
            old_single = self.settings.state_dir / "stack-selection.json"
            if old_shared:
                selection.update(old_shared.get("selection", {}))
            elif old_single.exists():
                selection.update(json.loads(old_single.read_text()).get("selection", {}))
            old_single.unlink(missing_ok=True)
            stacks[DEFAULT] = {"id": DEFAULT, "kind": "default", "name": "Default configuration", "selection": selection}
            changed = True
        for stack in stacks.values():
            if stack["kind"] == "robot" and "running_selection" not in stack:
                stack["running_selection"] = stack["selection"] if stack.get("applied_at") else None
                changed = True
            if stack["kind"] == "robot" and stack.get("robot_key") and stack.get("port"):
                if registry.setdefault("ports", {}).get(stack["robot_key"]) != stack["port"]:
                    registry["ports"][stack["robot_key"]] = stack["port"]
                    changed = True
        if changed:
            self._save(registry)
        if not self.override_path(stacks[DEFAULT]).exists():
            self._write_override(stacks[DEFAULT], stacks[DEFAULT]["selection"])

    def _public(self, stack: dict[str, Any]) -> dict[str, Any]:
        stack = dict(stack)
        stack["override"] = f"state/stacks/{stack['id']}/compose.blocks.yaml"
        if stack["kind"] == "robot":
            running = stack.get("running_selection")
            stack["pending_changes"] = running is not None and running != stack["selection"]
        return stack

    def get(self, stack_id: str) -> dict[str, Any]:
        stack = self._load()["stacks"].get(stack_id)
        if stack is None:
            raise StackError(f"unknown stack {stack_id!r}")
        return self._public(stack)

    def list(self) -> list[dict[str, Any]]:
        stacks = [self._public(s) for s in self._load()["stacks"].values()]
        return sorted(stacks, key=lambda s: (s["kind"] != "default", s["name"].lower()))

    def override_path(self, stack: dict[str, Any]) -> Path:
        return self.settings.state_dir / "stacks" / stack["id"] / "compose.blocks.yaml"

    def _write_override(self, stack: dict[str, Any], selection: dict[str, str]) -> None:
        path = self.override_path(stack)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.render_override(selection, stack["name"]), encoding="utf-8")

    @staticmethod
    def robot_key(robot: dict[str, Any]) -> str:
        """Stable identity of a robot across discovery methods."""
        return str(robot.get("unit_id") or robot.get("hardware_id") or robot.get("name") or robot["host"])

    def stack_for_robot(self, robot: dict[str, Any]) -> dict[str, Any] | None:
        registry = self._load()
        stack_id = registry["assignments"].get(self.robot_key(robot))
        stack = registry["stacks"].get(stack_id) if stack_id else None
        return self._public(stack) if stack else None

    def _free_port(self, registry: dict[str, Any], key: str) -> int:
        """A port for this robot's stack: the one it had before, else one no other robot has used.

        A robot's Conversation App keeps retrying the stack address it was given, also after that
        stack was stopped or removed. Giving its port to another robot's stack would let the first
        robot take the new stack's only session slot, so ports stay with their robot when possible.
        """
        used = {s.get("port") for s in registry["stacks"].values()}
        remembered = registry.setdefault("ports", {})
        others = {p for k, p in remembered.items() if k != key}

        def free(port: int) -> bool:
            if port in used:
                return False
            with socket.socket() as sock:
                return sock.connect_ex(("127.0.0.1", port)) != 0

        if remembered.get(key) in PORTS and free(remembered[key]):
            return remembered[key]
        for avoid in (others, set()):  # fall back to another robot's old port only when nothing else is left
            for port in PORTS:
                if port not in avoid and free(port):
                    return port
        raise StackError(f"no free port left in {PORTS.start}-{PORTS.stop - 1}")

    def create_for_robot(self, robot: dict[str, Any]) -> dict[str, Any]:
        registry = self._load()
        key = self.robot_key(robot)
        if key in registry["assignments"] and registry["assignments"][key] in registry["stacks"]:
            return self.get(registry["assignments"][key])
        base = slugify(robot.get("name") or robot["host"])
        slug, n = base, 2
        while slug in registry["stacks"] or slug == DEFAULT:
            slug, n = f"{base}-{n}", n + 1
        stack = {
            "id": slug, "kind": "robot", "name": robot.get("name") or robot["host"],
            "project": f"{PROJECT_PREFIX}-{slug}", "port": self._free_port(registry, key),
            "robot_key": key, "robot_name": robot.get("name"), "robot_host": robot["host"],
            "robot_port": robot.get("port"),
            "selection": dict(registry["stacks"][DEFAULT]["selection"]), "running_selection": None,
            "created_at": time.time(),
        }
        registry["stacks"][slug] = stack
        registry["assignments"][key] = slug
        registry.setdefault("ports", {})[key] = stack["port"]
        self._save(registry)
        self._write_override(stack, stack["selection"])
        return self._public(stack)

    def _update(self, stack_id: str, **fields: Any) -> None:
        registry = self._load()
        registry["stacks"][stack_id].update(fields)
        self._save(registry)

    def _remove(self, stack_id: str) -> None:
        registry = self._load()
        registry["stacks"].pop(stack_id, None)
        registry["assignments"] = {k: v for k, v in registry["assignments"].items() if v != stack_id}
        self._save(registry)

    def save_config(self, stack_id: str, selection: dict[str, str]) -> dict[str, Any]:
        """Store a stack's selection (and its override file). Running containers are not touched."""
        stack = self.get(stack_id)
        selection = self.normalise(selection)
        self._update(stack_id, selection=selection)
        stack = self.get(stack_id)
        if stack["kind"] == "default" or stack.get("running_selection") is None:
            # Default config, or a robot stack that never ran: the file is not in use.
            self._write_override(stack, selection)
        return stack

    # ================================================================== docker compose
    def _compose(self, stack: dict[str, Any], *args: str) -> list[str]:
        return ["docker", "compose", "--project-directory", str(self.settings.project_dir), "-p", stack["project"],
                "--profile", PROFILE, "-f", "compose.yaml", "-f", str(self.override_path(stack)), *args]

    def _env(self, stack: dict[str, Any]) -> dict[str, str]:
        env = dict(os.environ)
        env["VOICE_PORT"] = str(stack["port"])
        return env

    async def _run(self, job: Job, stack: dict[str, Any], *args: str, timeout: float = 1200) -> int:
        return await run_command(job, *self._compose(stack, *args), cwd=str(self.settings.project_dir),
                                 timeout=timeout, env=self._env(stack))

    async def compose_ps(self, stack: dict[str, Any]) -> list[dict[str, Any]]:
        proc = await asyncio.create_subprocess_exec(
            *self._compose(stack, "ps", "--all", "--format", "json"), cwd=self.settings.project_dir,
            env=self._env(stack), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(err.decode(errors="replace").strip() or "docker compose ps failed")
        text = out.decode().strip()
        if not text:
            return []
        items = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.strip()]
        return [{"service": i.get("Service"), "state": i.get("State"), "health": i.get("Health"), "status": i.get("Status")}
                for i in items if i.get("Service") in RUNTIME_SERVICES]

    async def capabilities(self, port: int) -> dict[str, Any] | None:
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                resp = await client.get(f"http://127.0.0.1:{port}/v1/realtime/capabilities")
                resp.raise_for_status()
                return resp.json()
        except (httpx.HTTPError, ValueError):
            return None

    async def status(self, stack_id: str) -> dict[str, Any]:
        stack = self.get(stack_id)
        if stack["kind"] == "default":
            return {"id": stack_id, "services": [], "running": False, "state": "template"}
        try:
            services, error = await self.compose_ps(stack), None
        except Exception as exc:  # noqa: BLE001
            services, error = [], str(exc)
        endpoint_ok = await self.capabilities(stack["port"]) is not None
        up = [s for s in services if s["state"] == "running"]
        if endpoint_ok and len(up) == len(RUNTIME_SERVICES):
            state = "running"
        elif up:
            state = "starting"
        else:
            state = "stopped"
        return {"id": stack_id, "services": services, "compose_error": error, "endpoint_ok": endpoint_ok,
                "running": state == "running", "state": state, "port": stack["port"]}

    # ================================================================== pages
    def overview(self, stack_id: str) -> dict[str, Any]:
        catalog = self.catalog()
        stack = self.get(stack_id)
        blocks = []
        for block in catalog["blocks"]:
            entry = dict(block)
            entry["downloaded"] = self.block_downloaded(block)
            entry["runnable"] = not block.get("requires_extra")
            blocks.append(entry)
        return {"stack": stack, "slots": catalog["slots"], "defaults": catalog["defaults"], "blocks": blocks,
                "configured": stack["selection"], "running_selection": stack.get("running_selection"),
                "summary": self.summary(stack["selection"])}

    async def list_with_status(self) -> dict[str, Any]:
        stacks = self.list()
        statuses = await asyncio.gather(*(self.status(s["id"]) for s in stacks))
        out = [{**stack, "status": status, "summary": self.summary(stack.get("running_selection") or stack["selection"])}
               for stack, status in zip(stacks, statuses)]
        return {"stacks": out, "memory": host_memory_gb()}

    # ================================================================== jobs
    async def _provision(self, job: Job, block_ids: list[str]) -> None:
        code = await run_command(
            job, "docker", "compose", "--project-directory", str(self.settings.project_dir),
            "--profile", "provision", "run", "--rm", "-T", "provision", "--blocks", ",".join(block_ids),
            cwd=str(self.settings.project_dir), timeout=3 * 3600)
        if code != 0:
            raise JobFailed(f"downloading the models failed (exit {code}); is the Spark online?")

    async def _wait_endpoint(self, job: Job, port: int, timeout: float = 120) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await self.capabilities(port) is not None:
                return True
            await asyncio.sleep(2)
        job.write(f"Realtime endpoint on port {port} did not answer /v1/realtime/capabilities")
        return False

    async def _up(self, job: Job, stack: dict[str, Any], force: bool) -> bool:
        args = ["up", "-d", "--wait", "--wait-timeout", "900"] + (["--force-recreate"] if force else [])
        code = await self._run(job, stack, *args, *RUNTIME_SERVICES)
        return code == 0 and await self._wait_endpoint(job, stack["port"])

    def _check_memory(self, job: Job, selection: dict[str, str], freed_gb: float = 0) -> None:
        need = self.memory_estimate_gb(selection)
        memory = host_memory_gb()
        job.write(f"memory: {memory['available_gb']} GB available of {memory['total_gb']} GB; "
                  f"this stack needs about {need:.0f} GB")
        if memory["available_gb"] and memory["available_gb"] + freed_gb < need + MEMORY_MARGIN_GB:
            raise JobFailed(f"not enough free memory: about {need + MEMORY_MARGIN_GB:.0f} GB needed, "
                            f"{memory['available_gb']} GB available. Stop another robot's stack first.")

    async def start_job(self, job: Job, stack_id: str, *, restart: bool = False,
                        after_start: AfterStart | None = None) -> dict[str, Any]:
        """Start (or restart) a robot stack with its configured blocks; roll back on failure."""
        stack = self.get(stack_id)
        if stack["kind"] != "robot":
            raise JobFailed("the default configuration does not run; open a robot to start its stack")
        selection = stack["selection"]
        chosen = self.validate(selection)

        if self._start_lock.locked():
            job.write("another stack is starting; waiting for it to finish first")
        async with self._start_lock:
            result = await self._start_locked(job, stack_id, stack, selection, chosen, restart)
        if after_start is not None:  # outside the lock: other stacks may start meanwhile
            await after_start(job, self.get(stack_id))
        return result

    async def _start_locked(self, job: Job, stack_id: str, stack: dict[str, Any], selection: dict[str, str],
                            chosen: dict[str, dict[str, Any]], restart: bool) -> dict[str, Any]:
        was_running = (await self.status(stack_id))["state"] != "stopped"
        step = job.step(f"Check memory and models for {stack['name']}")
        freed = self.memory_estimate_gb(stack.get("running_selection") or selection) if was_running else 0
        self._check_memory(job, selection, freed)
        missing = self.missing_blocks(chosen)
        if missing:
            job.write(f"downloading: {', '.join(missing)}")
            await self._provision(job, missing)
            if self.missing_blocks(chosen):
                raise JobFailed(f"assets still missing after download: {', '.join(self.missing_blocks(chosen))}")
        job.finish_step(step, detail=", ".join(f"{s}={b}" for s, b in selection.items()))

        path = self.override_path(stack)
        old_text = path.read_text(encoding="utf-8") if path.exists() else None
        self._write_override(stack, selection)
        verb = "Restart" if (restart or was_running) else "Start"
        step = job.step(f"{verb} llama + pipeline on port {stack['port']} (first start of a model takes a minute)")
        if not await self._up(job, stack, force=restart):
            job.finish_step(step, "failed", "the stack did not become healthy")
            previous = stack.get("running_selection")
            if previous and previous != selection and old_text is not None:
                rb = job.step("Roll back to the configuration that ran before")
                path.write_text(old_text, encoding="utf-8")
                ok = await self._up(job, stack, force=False)
                job.finish_step(rb, "done" if ok else "failed",
                                "the previous blocks are running again; your new configuration is saved but not applied"
                                if ok else "rollback failed too, see the log")
                raise JobFailed("the new blocks did not start" + ("; the previous ones were restored" if ok else ""))
            raise JobFailed("the stack did not start; see the log")
        job.finish_step(step, detail="endpoint is answering")
        self._update(stack_id, running_selection=selection, started_at=time.time())
        return {"stack": self.get(stack_id), "summary": self.summary(selection)}

    async def ensure_robot_stack(self, job: Job, robot: dict[str, Any]) -> dict[str, Any]:
        """Used by the robot connect flow: create the robot's stack if needed and start it if it is not running."""
        stack = self.stack_for_robot(robot)
        if stack is None:
            stack = self.create_for_robot(robot)
            job.write(f"created stack {stack['id']} (project {stack['project']}, port {stack['port']}) "
                      "from the default configuration")
        else:
            self._update(stack["id"], robot_host=robot["host"], robot_port=robot.get("port"))
            if (await self.status(stack["id"]))["running"]:
                return stack
        await self.start_job(job, stack["id"])
        return self.get(stack["id"])

    async def stop_job(self, job: Job, stack_id: str) -> dict[str, Any]:
        stack = self.get(stack_id)
        if stack["kind"] != "robot":
            raise JobFailed("the default configuration does not run")
        step = job.step(f"Stop the voice stack of {stack['name']}")
        code = await self._run(job, stack, "stop", *RUNTIME_SERVICES, timeout=300)
        if code != 0:
            raise JobFailed(f"docker compose stop failed (exit {code})")
        job.finish_step(step, detail="memory freed; the robot cannot talk until the stack is started again")
        return {"stack": stack_id}

    async def delete_job(self, job: Job, stack_id: str) -> dict[str, Any]:
        stack = self.get(stack_id)
        if stack["kind"] != "robot":
            raise JobFailed("the default configuration cannot be removed")
        step = job.step(f"Remove the voice stack of {stack['name']}")
        code = await self._run(job, stack, "down", "--remove-orphans", timeout=300)
        if code != 0:
            raise JobFailed(f"docker compose down failed (exit {code})")
        path = self.override_path(stack)
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()
        except OSError:
            pass
        self._remove(stack_id)
        job.finish_step(step, detail="the robot gets a new stack from the default configuration when it is opened again")
        return {"deleted": stack_id}

    async def smoke_job(self, job: Job, stack_id: str, offline: bool) -> dict[str, Any]:
        stack = self.get(stack_id)
        if stack["kind"] == "default":
            self._write_override(stack, stack["selection"])
        chosen = self.validate(stack["selection"])
        missing = self.missing_blocks(chosen)
        if missing:
            step = job.step("Download models")
            await self._provision(job, missing)
            job.finish_step(step)
        test_file = self.override_path(stack)
        if stack["kind"] == "robot":  # test the configured blocks, even if not applied yet
            test_file = self.settings.state_dir / "stacks" / stack["id"] / "test.compose.blocks.yaml"
            test_file.write_text(self.render_override(stack["selection"], stack["name"]), encoding="utf-8")
        step = job.step(f"Voice test with the configured blocks of {stack['name']}" + (" (no internet)" if offline else ""))
        args = ["bash", "scripts/smoke-test.sh", "--blocks", str(test_file.relative_to(self.settings.project_dir))]
        args += ["--offline"] if offline else []
        code = await run_command(job, *args, cwd=str(self.settings.project_dir), timeout=1800)
        if code != 0:
            job.finish_step(step, "failed", f"exit {code}")
            raise JobFailed("the voice test failed; see the log")
        job.finish_step(step, detail="passed (in a separate test stack; the robot's stack was not touched)")
        report = self.settings.project_dir / "tests" / "output" / ("offline" if offline else "online") / "report.json"
        return json.loads(report.read_text()) if report.exists() else {}


def cleanup_legacy_shared(settings: Settings) -> None:
    """Earlier versions pointed COMPOSE_FILE at a root compose.blocks.yaml for the shared stack."""
    legacy = settings.project_dir / "compose.blocks.yaml"
    if legacy.exists():
        legacy.unlink()
        set_env_value(settings.env_file, "COMPOSE_FILE", None)
