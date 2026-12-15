"""Voice-stack building blocks: catalog, selection, compose override, apply/rollback."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import yaml

from .config import Settings, set_env_value
from .jobs import Job, JobFailed, run_command

COMPOSE_FILE_VALUE = "compose.yaml:compose.blocks.yaml"
RUNTIME_SERVICES = ("llama", "pipeline")
LLM_ALIAS = "${LLM_ALIAS:-local-gemma}"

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
    """A selection that cannot be applied."""


class Stack:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ------------------------------------------------------------------ catalog / state
    def catalog(self) -> dict[str, Any]:
        return yaml.safe_load(self.settings.catalog_file.read_text(encoding="utf-8"))

    def blocks(self) -> dict[str, dict[str, Any]]:
        return {b["id"]: b for b in self.catalog()["blocks"]}

    @property
    def _state_file(self) -> Path:
        return self.settings.state_dir / "stack-selection.json"

    def state(self) -> dict[str, Any]:
        if self._state_file.exists():
            return json.loads(self._state_file.read_text(encoding="utf-8"))
        return {}

    def applied_selection(self) -> dict[str, str]:
        """What the running stack uses: the last applied selection, else the catalog defaults."""
        selection = dict(self.catalog()["defaults"])
        selection.update(self.state().get("selection", {}))
        return selection

    def _write_state(self, selection: dict[str, str], previous: dict[str, str] | None) -> None:
        self.settings.state_dir.mkdir(parents=True, exist_ok=True)
        payload = {"selection": selection, "previous": previous, "applied_at": time.time()}
        self._state_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    # ------------------------------------------------------------------ validation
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

    # ------------------------------------------------------------------ assets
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

    # ------------------------------------------------------------------ compose override
    @staticmethod
    def llama_command(block: dict[str, Any]) -> list[str]:
        llama = block["llama"]
        repo_rev, filename = llama["model"].rsplit("/", 1)
        repo_id, _, revision = repo_rev.partition("@")
        model_path = f"/models/hub/models--{repo_id.replace('/', '--')}/snapshots/{revision}/{filename}"
        return ["-m", model_path, "--alias", LLM_ALIAS, "-ngl", "all", *[str(a) for a in llama.get("args", [])],
                "--host", "0.0.0.0", "--port", "8080"]

    def pipeline_command(self, chosen: dict[str, dict[str, Any]]) -> list[str]:
        args = list(PIPELINE_BASE_ARGS)
        for slot in ("stt", "tts", "turn"):
            args.extend(str(a) for a in chosen[slot].get("pipeline_args", []))
        return args

    def render_override(self, selection: dict[str, str]) -> str:
        chosen = self.validate(selection)
        doc = {
            "services": {
                "llama": {"command": self.llama_command(chosen["llm"])},
                "pipeline": {"command": self.pipeline_command(chosen)},
            }
        }
        header = (
            "# Generated by the console (stack page). Do not edit by hand: change the\n"
            "# selection in the console, or edit stack/catalog.yaml and apply again.\n"
            + "".join(f"#   {slot}: {block['id']}\n" for slot, block in chosen.items())
        )
        return header + yaml.safe_dump(doc, sort_keys=False, width=1000)

    # ------------------------------------------------------------------ summaries for the pages
    def active_summary(self) -> dict[str, Any]:
        """What the robot pages need to know about the running stack."""
        selection = self.applied_selection()
        blocks = self.blocks()
        chosen = {slot: blocks.get(block_id) for slot, block_id in selection.items()}
        tts, stt = chosen.get("tts") or {}, chosen.get("stt") or {}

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
            "names": {slot: (chosen[slot] or {}).get("name", block_id) for slot, block_id in selection.items()},
            "voices": list(tts.get("voices") or []),
            "default_voice": tts.get("default_voice"),
            "languages": languages,
            "tts_languages": tts_langs,
            "stt_languages": stt_langs,
        }

    def overview(self) -> dict[str, Any]:
        catalog = self.catalog()
        state = self.state()
        blocks = []
        for block in catalog["blocks"]:
            entry = dict(block)
            entry["downloaded"] = self.block_downloaded(block)
            entry["runnable"] = not block.get("requires_extra")
            blocks.append(entry)
        return {
            "slots": catalog["slots"],
            "defaults": catalog["defaults"],
            "blocks": blocks,
            "applied": self.applied_selection(),
            "previous": state.get("previous"),
            "applied_at": state.get("applied_at"),
            "customised": self.settings.blocks_file.exists(),
            "active": self.active_summary(),
        }

    # ------------------------------------------------------------------ docker compose
    def _compose(self, *args: str) -> list[str]:
        return ["docker", "compose", "--project-directory", str(self.settings.project_dir), *args]

    async def compose_ps(self) -> list[dict[str, Any]]:
        proc = await asyncio.create_subprocess_exec(
            *self._compose("ps", "--all", "--format", "json"),
            cwd=self.settings.project_dir, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(err.decode(errors="replace").strip() or "docker compose ps failed")
        text = out.decode().strip()
        if not text:
            return []
        if text.startswith("["):
            items = json.loads(text)
        else:
            items = [json.loads(line) for line in text.splitlines() if line.strip()]
        return [
            {"service": i.get("Service"), "name": i.get("Name"), "state": i.get("State"),
             "health": i.get("Health"), "status": i.get("Status"), "image": i.get("Image")}
            for i in items
        ]

    async def capabilities(self) -> dict[str, Any] | None:
        url = f"http://127.0.0.1:{self.settings.voice_port}/v1/realtime/capabilities"
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                return resp.json()
        except (httpx.HTTPError, ValueError):
            return None

    async def status(self) -> dict[str, Any]:
        try:
            services = await self.compose_ps()
            error = None
        except Exception as exc:  # noqa: BLE001
            services, error = [], str(exc)
        caps = await self.capabilities()
        return {"services": services, "compose_error": error, "endpoint_ok": caps is not None,
                "voice_port": self.settings.voice_port}

    # ------------------------------------------------------------------ jobs
    async def _provision(self, job: Job, block_ids: list[str]) -> None:
        code = await run_command(
            job, *self._compose("--profile", "provision", "run", "--rm", "-T", "provision",
                                "--blocks", ",".join(block_ids)),
            cwd=str(self.settings.project_dir), timeout=3 * 3600,
        )
        if code != 0:
            raise JobFailed(f"downloading the models failed (exit {code}); is the Spark online?")

    async def _write_override(self, text: str | None) -> None:
        path = self.settings.blocks_file
        if text is None:
            path.unlink(missing_ok=True)
            set_env_value(self.settings.env_file, "COMPOSE_FILE", None)
        else:
            path.write_text(text, encoding="utf-8")
            set_env_value(self.settings.env_file, "COMPOSE_FILE", COMPOSE_FILE_VALUE)

    async def _up(self, job: Job) -> int:
        return await run_command(
            job, *self._compose("up", "-d", "--wait", "--wait-timeout", "900", *RUNTIME_SERVICES),
            cwd=str(self.settings.project_dir), timeout=1200,
        )

    async def apply_job(self, job: Job, selection: dict[str, str]) -> dict[str, Any]:
        step = job.step("Check the selection")
        chosen = self.validate(selection)
        selection = {slot: block["id"] for slot, block in chosen.items()}
        previous = self.applied_selection()
        job.finish_step(step, detail=", ".join(f"{s}={b}" for s, b in selection.items()))

        missing = self.missing_blocks(chosen)
        step = job.step("Download models" if missing else "Models already downloaded")
        if missing:
            await self._provision(job, missing)
            still = self.missing_blocks(chosen)
            if still:
                raise JobFailed(f"assets still missing after download: {', '.join(still)}")
        job.finish_step(step)

        step = job.step("Write compose.blocks.yaml")
        old_text = self.settings.blocks_file.read_text(encoding="utf-8") if self.settings.blocks_file.exists() else None
        new_text = self.render_override(selection)
        await self._write_override(new_text)
        job.finish_step(step)

        step = job.step("Restart llama + pipeline and wait until healthy (up to 15 min)")
        code = await self._up(job)
        endpoint_ok = code == 0 and await self._wait_endpoint(job)
        if not endpoint_ok:
            job.finish_step(step, "failed", "the new stack did not become healthy")
            rb = job.step("Roll back to the previous configuration")
            await self._write_override(old_text)
            rb_code = await self._up(job)
            rb_ok = rb_code == 0 and await self._wait_endpoint(job)
            job.finish_step(rb, "done" if rb_ok else "failed",
                            "previous stack is running again" if rb_ok else "rollback also failed, check the log")
            raise JobFailed("the selected blocks did not start; the previous configuration was restored"
                            if rb_ok else "the selected blocks did not start and the rollback failed")
        job.finish_step(step, detail="endpoint is answering")

        self._write_state(selection, previous if previous != selection else self.state().get("previous"))
        return {"selection": selection, "active": self.active_summary()}

    async def _wait_endpoint(self, job: Job, timeout: float = 120) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await self.capabilities() is not None:
                return True
            await asyncio.sleep(2)
        job.write("Realtime endpoint did not answer /v1/realtime/capabilities")
        return False

    async def smoke_job(self, job: Job, offline: bool) -> dict[str, Any]:
        step = job.step("Run scripts/smoke-test.sh" + (" --offline" if offline else ""))
        args = ["bash", "scripts/smoke-test.sh"] + (["--offline"] if offline else [])
        code = await run_command(job, *args, cwd=str(self.settings.project_dir), timeout=1800)
        if code != 0:
            job.finish_step(step, "failed", f"exit {code}")
            raise JobFailed("the voice test failed; see the log")
        job.finish_step(step, detail="passed")
        report = self.settings.project_dir / "tests" / "output" / ("offline" if offline else "online") / "report.json"
        return json.loads(report.read_text()) if report.exists() else {}
