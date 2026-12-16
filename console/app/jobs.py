"""Background jobs with a step log the pages can poll."""

from __future__ import annotations

import asyncio
import itertools
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

MAX_LOG_LINES = 4000


class JobFailed(Exception):
    """Raise inside a job to end it as failed with a readable message."""


@dataclass
class Job:
    id: str
    kind: str
    title: str
    status: str = "running"  # running | succeeded | failed
    started: float = field(default_factory=time.time)
    finished: float | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    result: Any = None
    error: str | None = None
    lock: str | None = None

    def step(self, text: str, state: str = "running") -> int:
        self.steps.append({"text": text, "state": state, "detail": ""})
        self.write(f"== {text}")
        return len(self.steps) - 1

    def finish_step(self, index: int, state: str = "done", detail: str = "") -> None:
        self.steps[index]["state"] = state
        self.steps[index]["detail"] = detail
        if detail:
            self.write(f"   {state}: {detail}")

    def write(self, line: str) -> None:
        self.log.append(line.rstrip("\n"))
        if len(self.log) > MAX_LOG_LINES:
            del self.log[: len(self.log) - MAX_LOG_LINES]

    def to_dict(self, since: int = 0) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "title": self.title,
            "status": self.status,
            "started": self.started,
            "finished": self.finished,
            "steps": self.steps,
            "log": self.log[since:],
            "log_length": len(self.log),
            "result": self.result,
            "error": self.error,
        }


class JobRunner:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._busy: set[str] = set()
        self._counter = itertools.count(1)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def running(self, kind_prefix: str) -> Job | None:
        for job in self._jobs.values():
            if job.status == "running" and job.kind.startswith(kind_prefix):
                return job
        return None

    def start(
        self, kind: str, title: str, work: Callable[[Job], Awaitable[Any]], exclusive: str | None = None
    ) -> Job:
        """Run ``work(job)`` in the background. ``exclusive`` names a lock shared by conflicting jobs."""
        if exclusive:
            if exclusive in self._busy:
                busy = next((j for j in self._jobs.values() if j.status == "running" and j.lock == exclusive), None)
                raise RuntimeError(f"another job is running for this robot: {busy.title if busy else exclusive}")
            self._busy.add(exclusive)
        job = Job(id=f"{next(self._counter)}-{uuid.uuid4().hex[:6]}", kind=kind, title=title)
        job.lock = exclusive
        self._jobs[job.id] = job

        async def _run() -> None:
            try:
                job.result = await work(job)
                job.status = "succeeded"
            except JobFailed as exc:
                job.status, job.error = "failed", str(exc)
                job.write(f"FAILED: {exc}")
            except Exception as exc:  # noqa: BLE001 - surface every error to the page
                job.status, job.error = "failed", f"{type(exc).__name__}: {exc}"
                job.write(f"FAILED: {job.error}")
            finally:
                for step in job.steps:
                    if step["state"] == "running":
                        step["state"] = "failed" if job.status == "failed" else "done"
                job.finished = time.time()
                if exclusive:
                    self._busy.discard(exclusive)

        asyncio.get_running_loop().create_task(_run())
        return job


async def run_command(job: Job, *argv: str, cwd: str | None = None, timeout: float = 3600,
                      env: dict[str, str] | None = None) -> int:
    """Run a command, streaming its output into the job log. Returns the exit code."""
    job.write("$ " + " ".join(argv))
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    assert proc.stdout is not None

    async def _pump() -> None:
        assert proc.stdout is not None
        async for raw in proc.stdout:
            job.write(raw.decode(errors="replace"))

    try:
        await asyncio.wait_for(_pump(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        job.write(f"(timed out after {timeout:.0f} s)")
    return await proc.wait()
