"""Voice stacks: one shared stack plus one stack per robot, each with its own building blocks.

* The shared stack is the Compose project from compose.yaml (name ``reachy-voice``,
  port VOICE_PORT, override ``compose.blocks.yaml``). setup.sh starts it and
  plain ``docker compose`` commands manage it.
* A robot stack is the same compose.yaml started as project
  ``reachy-voice-<slug>`` with its own port (8766 and up) and override file
  ``state/stacks/<slug>/compose.blocks.yaml``. Each robot talks to its own
  llama + pipeline, so robots never share a session slot or a model choice.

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
from typing import Any

import httpx
import yaml

from .config import Settings, set_env_value
from .jobs import Job, JobFailed, run_command

SHARED = "shared"
SHARED_PROJECT = "reachy-voice"
COMPOSE_FILE_VALUE = "compose.yaml:compose.blocks.yaml"
RUNTIME_SERVICES = ("llama", "pipeline")
LLM_ALIAS = "${LLM_ALIAS:-local-gemma}"
ROBOT_PORTS = range(8766, 8800)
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
            "# Generated by the console (voice stack page). Do not edit by hand: change the\n"
            "# selection in the console, or edit stack/catalog.yaml and apply again.\n"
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
            return {"stacks": {}, "assignments": {}}

    def _save(self, registry: dict[str, Any]) -> None:
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._registry_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(registry, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._registry_file)

    def _migrate(self) -> None:
        """Make sure the shared stack exists; adopt the single-stack state of earlier versions."""
        registry = self._load()
        if SHARED in registry["stacks"]:
            return
        old = self.settings.state_dir / "stack-selection.json"
        legacy = json.loads(old.read_text()) if old.exists() else {}
        selection = dict(self.catalog()["defaults"])
        selection.update(legacy.get("selection", {}))
        registry["stacks"][SHARED] = {
            "id": SHARED, "kind": "shared", "name": "Shared stack", "project": SHARED_PROJECT,
            "selection": selection, "previous": legacy.get("previous"), "applied_at": legacy.get("applied_at"),
        }
        self._save(registry)
        old.unlink(missing_ok=True)

    def get(self, stack_id: str) -> dict[str, Any]:
        stack = self._load()["stacks"].get(stack_id)
        if stack is None:
            raise StackError(f"unknown stack {stack_id!r}")
        return self._with_runtime_fields(stack)

    def _with_runtime_fields(self, stack: dict[str, Any]) -> dict[str, Any]:
        stack = dict(stack)
        if stack["kind"] == "shared":
            stack["port"] = self.settings.voice_port
            stack["override"] = "compose.blocks.yaml"
        else:
            stack["override"] = f"state/stacks/{stack['id']}/compose.blocks.yaml"
        return stack

    def list(self) -> list[dict[str, Any]]:
        stacks = [self._with_runtime_fields(s) for s in self._load()["stacks"].values()]
        return sorted(stacks, key=lambda s: (s["kind"] != "shared", s["name"].lower()))

    @staticmethod
    def robot_key(robot: dict[str, Any]) -> str:
        """Stable identity of a robot across discovery methods."""
        return str(robot.get("unit_id") or robot.get("hardware_id") or robot.get("name") or robot["host"])

    def stack_for_robot(self, robot: dict[str, Any]) -> dict[str, Any] | None:
        registry = self._load()
        stack_id = registry["assignments"].get(self.robot_key(robot))
        stack = registry["stacks"].get(stack_id) if stack_id else None
        return self._with_runtime_fields(stack) if stack else None

    def _free_port(self, registry: dict[str, Any]) -> int:
        used = {s.get("port") for s in registry["stacks"].values()}
        for port in ROBOT_PORTS:
            if port in used:
                continue
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) != 0:
                    return port
        raise StackError(f"no free port left in {ROBOT_PORTS.start}-{ROBOT_PORTS.stop - 1}")

    def create_for_robot(self, robot: dict[str, Any]) -> dict[str, Any]:
        registry = self._load()
        key = self.robot_key(robot)
        if key in registry["assignments"]:
            return self.get(registry["assignments"][key])
        base = slugify(robot.get("name") or robot["host"])
        slug, n = base, 2
        while slug in registry["stacks"] or slug == SHARED:
            slug, n = f"{base}-{n}", n + 1
        shared = registry["stacks"][SHARED]
        stack = {
            "id": slug, "kind": "robot", "name": f"{robot.get('name') or robot['host']}",
            "project": f"{SHARED_PROJECT}-{slug}", "port": self._free_port(registry),
            "robot_key": key, "robot_name": robot.get("name"), "robot_host": robot["host"],
            "selection": dict(shared["selection"]), "previous": None, "applied_at": None, "created_at": time.time(),
        }
        registry["stacks"][slug] = stack
        registry["assignments"][key] = slug
        self._save(registry)
        return self._with_runtime_fields(stack)

    def _update(self, stack_id: str, **fields: Any) -> None:
        registry = self._load()
        registry["stacks"][stack_id].update(fields)
        self._save(registry)

    def _remove(self, stack_id: str) -> None:
        registry = self._load()
        registry["stacks"].pop(stack_id, None)
        registry["assignments"] = {k: v for k, v in registry["assignments"].items() if v != stack_id}
        self._save(registry)

    # ================================================================== docker compose
    def _compose(self, stack: dict[str, Any], *args: str) -> list[str]:
        base = ["docker", "compose", "--project-directory", str(self.settings.project_dir), "-p", stack["project"],
                "-f", "compose.yaml"]
        if (self.settings.project_dir / stack["override"]).exists():
            base += ["-f", stack["override"]]
        return base + list(args)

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
        return [
            {"service": i.get("Service"), "name": i.get("Name"), "state": i.get("State"),
             "health": i.get("Health"), "status": i.get("Status")}
            for i in items if i.get("Service") in RUNTIME_SERVICES or stack["kind"] == "shared"
        ]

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
        try:
            services, error = await self.compose_ps(stack), None
        except Exception as exc:  # noqa: BLE001
            services, error = [], str(exc)
        endpoint_ok = await self.capabilities(stack["port"]) is not None
        running = endpoint_ok and all(s["state"] == "running" for s in services if s["service"] in RUNTIME_SERVICES)
        return {"id": stack_id, "services": services, "compose_error": error, "endpoint_ok": endpoint_ok,
                "running": running, "port": stack["port"]}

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
                "applied": stack["selection"], "previous": stack.get("previous"), "active": self.summary(stack["selection"])}

    async def list_with_status(self) -> dict[str, Any]:
        stacks = self.list()
        statuses = await asyncio.gather(*(self.status(s["id"]) for s in stacks))
        out = []
        for stack, status in zip(stacks, statuses):
            out.append({**stack, "status": status, "summary": self.summary(stack["selection"])})
        return {"stacks": out, "memory": host_memory_gb()}

    # ================================================================== jobs
    async def _provision(self, job: Job, block_ids: list[str]) -> None:
        shared = self.get(SHARED)
        code = await self._run(job, shared, "--profile", "provision", "run", "--rm", "-T", "provision",
                               "--blocks", ",".join(block_ids), timeout=3 * 3600)
        if code != 0:
            raise JobFailed(f"downloading the models failed (exit {code}); is the Spark online?")

    def _write_override(self, stack: dict[str, Any], text: str | None) -> None:
        path = self.settings.project_dir / stack["override"]
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        if stack["kind"] == "shared":
            set_env_value(self.settings.env_file, "COMPOSE_FILE", COMPOSE_FILE_VALUE if text is not None else None)

    async def _wait_endpoint(self, job: Job, port: int, timeout: float = 120) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await self.capabilities(port) is not None:
                return True
            await asyncio.sleep(2)
        job.write(f"Realtime endpoint on port {port} did not answer /v1/realtime/capabilities")
        return False

    async def _up(self, job: Job, stack: dict[str, Any]) -> bool:
        code = await self._run(job, stack, "up", "-d", "--wait", "--wait-timeout", "900", *RUNTIME_SERVICES)
        return code == 0 and await self._wait_endpoint(job, stack["port"])

    def _check_memory(self, job: Job, stack: dict[str, Any], selection: dict[str, str], running: bool) -> None:
        need = self.memory_estimate_gb(selection)
        if running:  # the stack's current containers are replaced, so their memory comes back
            need -= self.memory_estimate_gb(stack["selection"])
        memory = host_memory_gb()
        job.write(f"memory: {memory['available_gb']} GB available of {memory['total_gb']} GB; "
                  f"this stack needs about {self.memory_estimate_gb(selection):.0f} GB")
        if memory["available_gb"] and memory["available_gb"] < need + MEMORY_MARGIN_GB:
            raise JobFailed(f"not enough free memory: about {need + MEMORY_MARGIN_GB:.0f} GB needed, "
                            f"{memory['available_gb']} GB available. Stop another stack first.")

    async def apply_job(self, job: Job, stack_id: str, selection: dict[str, str]) -> dict[str, Any]:
        stack = self.get(stack_id)
        step = job.step(f"Check the selection for {stack['name']}")
        chosen = self.validate(selection)
        selection = {slot: block["id"] for slot, block in chosen.items()}
        running = (await self.status(stack_id))["running"]
        self._check_memory(job, stack, selection, running)
        job.finish_step(step, detail=", ".join(f"{s}={b}" for s, b in selection.items()))

        missing = self.missing_blocks(chosen)
        step = job.step("Download models" if missing else "Models already downloaded")
        if missing:
            await self._provision(job, missing)
            if self.missing_blocks(chosen):
                raise JobFailed(f"assets still missing after download: {', '.join(self.missing_blocks(chosen))}")
        job.finish_step(step)

        step = job.step(f"Write {stack['override']}")
        path = self.settings.project_dir / stack["override"]
        old_text = path.read_text(encoding="utf-8") if path.exists() else None
        self._write_override(stack, self.render_override(selection, stack["name"]))
        job.finish_step(step)

        step = job.step(f"Start llama + pipeline on port {stack['port']} and wait until healthy (up to 15 min)")
        if not await self._up(job, stack):
            job.finish_step(step, "failed", "the new stack did not become healthy")
            rb = job.step("Roll back to the previous configuration")
            self._write_override(stack, old_text)
            ok = await self._up(job, stack) if (old_text is not None or stack["kind"] == "shared") else False
            job.finish_step(rb, "done" if ok else "failed",
                            "previous configuration is running again" if ok else "no working previous configuration")
            raise JobFailed("the selected blocks did not start" + ("; the previous configuration was restored" if ok else ""))
        job.finish_step(step, detail="endpoint is answering")

        previous = stack["selection"] if stack["selection"] != selection else stack.get("previous")
        self._update(stack_id, selection=selection, previous=previous, applied_at=time.time())
        return {"stack": self.get(stack_id), "active": self.summary(selection)}

    async def ensure_robot_stack(self, job: Job, robot: dict[str, Any]) -> dict[str, Any]:
        """Used by the robot connect flow: create the robot's stack if needed and make sure it runs."""
        stack = self.stack_for_robot(robot)
        created = stack is None
        if created:
            stack = self.create_for_robot(robot)
            job.write(f"created stack {stack['id']} (project {stack['project']}, port {stack['port']})")
        elif (await self.status(stack["id"]))["running"]:
            return stack
        chosen = self.validate(stack["selection"])
        self._check_memory(job, stack, stack["selection"], running=False)
        missing = self.missing_blocks(chosen)
        if missing:
            await self._provision(job, missing)
        path = self.settings.project_dir / stack["override"]
        if not path.exists():
            self._write_override(stack, self.render_override(stack["selection"], stack["name"]))
        if not await self._up(job, stack):
            raise JobFailed(f"the robot's voice stack ({stack['project']}) did not start; see the log")
        if created:
            self._update(stack["id"], applied_at=time.time())
        return self.get(stack["id"])

    async def stop_job(self, job: Job, stack_id: str) -> dict[str, Any]:
        stack = self.get(stack_id)
        step = job.step(f"Stop {stack['name']}")
        code = await self._run(job, stack, "stop", *RUNTIME_SERVICES, timeout=300)
        if code != 0:
            raise JobFailed(f"docker compose stop failed (exit {code})")
        job.finish_step(step)
        return {"stack": stack_id}

    async def start_job(self, job: Job, stack_id: str) -> dict[str, Any]:
        stack = self.get(stack_id)
        step = job.step(f"Start {stack['name']} on port {stack['port']}")
        self._check_memory(job, stack, stack["selection"], running=False)
        if not await self._up(job, stack):
            raise JobFailed("the stack did not become healthy; see the log")
        job.finish_step(step, detail="endpoint is answering")
        return {"stack": stack_id}

    async def delete_job(self, job: Job, stack_id: str) -> dict[str, Any]:
        stack = self.get(stack_id)
        if stack["kind"] == "shared":
            raise JobFailed("the shared stack cannot be deleted; stop it instead")
        step = job.step(f"Remove the containers of {stack['name']}")
        code = await self._run(job, stack, "down", "--remove-orphans", timeout=300)
        if code != 0:
            raise JobFailed(f"docker compose down failed (exit {code})")
        override = self.settings.project_dir / stack["override"]
        override.unlink(missing_ok=True)
        try:
            override.parent.rmdir()
        except OSError:
            pass
        self._remove(stack_id)
        job.finish_step(step, detail="the robot gets a fresh stack with the shared selection on its next Start conversation")
        return {"deleted": stack_id}

    async def smoke_job(self, job: Job, stack_id: str, offline: bool) -> dict[str, Any]:
        stack = self.get(stack_id)
        step = job.step(f"Voice test with the blocks of {stack['name']}" + (" (no internet)" if offline else ""))
        args = ["bash", "scripts/smoke-test.sh"] + (["--offline"] if offline else [])
        override = self.settings.project_dir / stack["override"]
        if override.exists():
            args += ["--blocks", stack["override"]]
        code = await run_command(job, *args, cwd=str(self.settings.project_dir), timeout=1800)
        if code != 0:
            job.finish_step(step, "failed", f"exit {code}")
            raise JobFailed("the voice test failed; see the log")
        job.finish_step(step, detail="passed")
        report = self.settings.project_dir / "tests" / "output" / ("offline" if offline else "online") / "report.json"
        return json.loads(report.read_text()) if report.exists() else {}
