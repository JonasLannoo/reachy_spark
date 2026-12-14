#!/usr/bin/env python3
"""Realtime WebSocket smoke test for the Reachy Mini voice backend.

Emulates the official Reachy Mini Conversation App (v1.3.1, Hugging Face
"local" connection): the same session.update shape (native-rate ``audio/pcm``
in and out, ``server_vad`` with ``interrupt_response``, input transcription,
voice, function tools) and a microphone that streams 16 kHz PCM16 continuously
in real time, silence included.

Checks
  1. basic turn:  user transcript, non-empty synthesized audio, response.done=completed
  2. barge-in:    a second utterance streamed during a long reply cancels it
                  (response.done=cancelled, no further audio for it) and the
                  next turn is transcribed and answered to completion

Dependencies: Python >= 3.10 and ``websockets`` (present in the pipeline image).
Exit status 0 only when every selected check passes.
"""

from __future__ import annotations

import argparse
import array
import asyncio
import base64
import json
import math
import os
import sys
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import websockets

RATE = 16000  # the app's native-rate PCM16 mode (format.rate = None)
FRAME_MS = 20
FRAME_BYTES = RATE * 2 * FRAME_MS // 1000

# Tool shapes like the app's (`move_head`, `play_emotion`); the test never executes them.
APP_LIKE_TOOLS = [
    {
        "type": "function",
        "name": "move_head",
        "description": "Queue a head pose change (left/right/up/down/front).",
        "parameters": {
            "type": "object",
            "properties": {"direction": {"type": "string", "enum": ["left", "right", "up", "down", "front"]}},
            "required": ["direction"],
        },
    },
    {
        "type": "function",
        "name": "play_emotion",
        "description": "Play a recorded emotion clip.",
        "parameters": {
            "type": "object",
            "properties": {"emotion": {"type": "string", "description": "Name of the emotion to play."}},
            "required": ["emotion"],
        },
    },
]

INSTRUCTIONS = (
    "You are Reachy Mini, a small friendly robot. Keep answers short and conversational. "
    "Only call a tool when the user explicitly asks for a movement or an emotion. "
    # Test-only: guarantees the barge-in check interrupts a reply that is still being
    # generated (the server can only cancel in-progress responses).
    "Exception: when the user asks for a story, tell one of at least 250 words."
)


def load_pcm16(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (RATE, 1, 2):
            raise SystemExit(f"{path}: expected 16 kHz mono PCM16 WAV")
        return w.readframes(w.getnframes())


def rms_dbfs(pcm: bytes) -> float:
    samples = array.array("h", pcm[: len(pcm) - len(pcm) % 2])
    if not samples:
        return -math.inf
    mean_sq = sum(s * s for s in samples) / len(samples)
    return 20 * math.log10(math.sqrt(mean_sq) / 32768) if mean_sq else -math.inf


@dataclass
class Response:
    id: str
    created_at: float
    audio: bytearray = field(default_factory=bytearray)
    first_audio_at: float | None = None
    transcript: str = ""
    status: str | None = None
    reason: str | None = None
    done_at: float | None = None
    audio_after_done: int = 0


class Session:
    def __init__(self, ws, log_events: bool):
        self.ws = ws
        self.log_events = log_events
        self.t0 = time.monotonic()
        self.events: list[tuple[float, dict]] = []
        self.responses: dict[str, Response] = {}
        self.order: list[str] = []
        self.transcripts: list[tuple[float, str]] = []
        self.errors: list[dict] = []
        self.cond = asyncio.Condition()
        self.mic: asyncio.Queue[bytes] = asyncio.Queue()
        self.mic_busy_until = 0.0

    def now(self) -> float:
        return time.monotonic() - self.t0

    async def send(self, event: dict) -> None:
        await self.ws.send(json.dumps(event))

    async def reader(self) -> None:
        async for raw in self.ws:
            ev = json.loads(raw)
            t = self.now()
            et = ev.get("type", "")
            if et != "response.output_audio.delta":
                self.events.append((t, ev))
                if self.log_events:
                    print(f"  [{t:7.2f}s] {et}", file=sys.stderr)
            if et == "response.created":
                rid = ev["response"]["id"]
                self.responses.setdefault(rid, Response(rid, t))
                self.order.append(rid)
            elif et == "response.output_audio.delta":
                r = self.responses.setdefault(ev["response_id"], Response(ev["response_id"], t))
                if r.done_at is not None:
                    r.audio_after_done += 1
                r.audio.extend(base64.b64decode(ev["delta"]))
                r.first_audio_at = r.first_audio_at or t
            elif et == "response.output_audio_transcript.done":
                r = self.responses.get(ev.get("response_id", ""))
                if r:
                    r.transcript = ev.get("transcript", "")
            elif et == "response.done":
                resp = ev["response"]
                r = self.responses.setdefault(resp["id"], Response(resp["id"], t))
                r.status = resp.get("status")
                r.reason = (resp.get("status_details") or {}).get("reason")
                r.done_at = t
            elif et == "conversation.item.input_audio_transcription.completed":
                self.transcripts.append((t, ev.get("transcript", "")))
            elif et == "error":
                self.errors.append(ev)
                print(f"  [{t:7.2f}s] server error: {ev.get('error')}", file=sys.stderr)
            async with self.cond:
                self.cond.notify_all()

    async def microphone(self) -> None:
        """Stream 20 ms frames in real time: queued speech first, silence otherwise."""
        silence = bytes(FRAME_BYTES)
        pending = b""
        next_t = time.monotonic()
        while True:
            if not pending and not self.mic.empty():
                pending = self.mic.get_nowait()
            frame, pending = (pending[:FRAME_BYTES], pending[FRAME_BYTES:]) if pending else (silence, b"")
            frame = frame.ljust(FRAME_BYTES, b"\0")
            await self.send({"type": "input_audio_buffer.append", "audio": base64.b64encode(frame).decode()})
            next_t += FRAME_MS / 1000
            await asyncio.sleep(max(0.0, next_t - time.monotonic()))

    def speak(self, pcm: bytes) -> float:
        """Queue an utterance; returns its session-relative start time."""
        start = max(self.now(), self.mic_busy_until)
        self.mic_busy_until = start + len(pcm) / (RATE * 2)
        self.mic.put_nowait(pcm)
        return start

    async def wait_for(self, predicate, timeout: float, what: str):
        async with self.cond:
            try:
                return await asyncio.wait_for(self.cond.wait_for(predicate), timeout)
            except asyncio.TimeoutError:
                raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}") from None


def session_update(language: str, voice: str) -> dict:
    native_pcm = {"type": "audio/pcm", "rate": None}
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "instructions": INSTRUCTIONS,
            "audio": {
                "input": {
                    "format": native_pcm,
                    "transcription": {"model": "gpt-4o-transcribe", "language": language},
                    "turn_detection": {"type": "server_vad", "interrupt_response": True},
                },
                "output": {"format": native_pcm, "voice": voice},
            },
            "tools": APP_LIKE_TOOLS,
            "tool_choice": "auto",
        },
    }


def save_wav(path: Path, pcm: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)


async def run(args) -> dict:
    fixtures = Path(args.fixtures)
    out = Path(args.out)
    report: dict = {"url": args.url, "checks": {}}
    async with websockets.connect(args.url, max_size=None, open_timeout=args.connect_timeout) as ws:
        s = Session(ws, args.verbose)
        reader = asyncio.create_task(s.reader())
        await s.wait_for(lambda: any(e["type"] == "session.created" for _, e in s.events), 15, "session.created")
        await s.send(session_update(args.language, args.voice))
        await s.wait_for(
            lambda: any(e["type"] in ("session.updated", "error") for _, e in s.events), 15, "session.updated"
        )
        if s.errors:
            raise AssertionError(f"session.update rejected: {s.errors[0]}")
        updated = next(e for _, e in s.events if e["type"] == "session.updated")["session"]
        report["effective_output_format"] = updated.get("audio", {}).get("output", {}).get("format")
        mic = asyncio.create_task(s.microphone())
        try:
            await _checks(args, s, fixtures, out, report)
        finally:
            mic.cancel()
            reader.cancel()
            await asyncio.gather(mic, reader, return_exceptions=True)
        report["server_errors"] = s.errors
    report["passed"] = all(c.get("passed") for c in report["checks"].values()) and not report["server_errors"]
    return report


async def _checks(args, s: Session, fixtures: Path, out: Path, report: dict) -> None:
    await asyncio.sleep(1.0)

    # 1. basic turn ------------------------------------------------------
    t_start = s.speak(load_pcm16(fixtures / "question_capital.wav"))
    speech_end = s.mic_busy_until
    await s.wait_for(lambda: s.transcripts, 60, "user transcript")
    user_text = s.transcripts[0][1]
    await s.wait_for(
        lambda: any(r.done_at and r.created_at >= t_start for r in s.responses.values()), 120, "response.done"
    )
    r1 = next(r for r in s.responses.values() if r.done_at and r.created_at >= t_start)
    save_wav(out / "basic_reply.wav", bytes(r1.audio))
    basic = {
        "user_transcript": user_text,
        "assistant_transcript": r1.transcript,
        "status": r1.status,
        "audio_seconds": round(len(r1.audio) / (RATE * 2), 2),
        "audio_rms_dbfs": round(rms_dbfs(bytes(r1.audio)), 1),
        "end_of_speech_to_first_audio_s": round(r1.first_audio_at - speech_end, 2) if r1.first_audio_at else None,
    }
    basic["passed"] = (
        "capital" in user_text.lower()
        and "france" in user_text.lower()
        and basic["audio_seconds"] >= 0.5
        and basic["audio_rms_dbfs"] > -50
        and r1.status == "completed"
    )
    report["checks"]["basic_turn"] = basic
    print(f"basic turn: {json.dumps(basic)}", file=sys.stderr)

    # 2. barge-in ----------------------------------------------------------
    if not args.skip_interrupt:
        # Let the client-side "playback" of the first reply finish before talking again.
        await asyncio.sleep(len(r1.audio) / (RATE * 2) + 1.0)
        n_transcripts = len(s.transcripts)
        t_long = s.speak(load_pcm16(fixtures / "request_long_story.wav"))
        await s.wait_for(
            lambda: any(r.first_audio_at and r.created_at >= t_long for r in s.responses.values()),
            120,
            "first audio of the long reply",
        )
        long_r = next(r for r in s.responses.values() if r.first_audio_at and r.created_at >= t_long)
        await asyncio.sleep(args.interrupt_after)
        if long_r.done_at is not None:
            raise AssertionError("the long reply finished before the interruption could be sent")
        t_int = s.speak(load_pcm16(fixtures / "interrupt_math.wav"))
        await s.wait_for(lambda: long_r.done_at is not None, 30, "cancellation of the long reply")
        await s.wait_for(lambda: len(s.transcripts) >= n_transcripts + 2, 60, "transcript of the interruption")
        int_text = s.transcripts[-1][1]
        await s.wait_for(
            lambda: any(r.done_at and r.created_at > long_r.done_at for r in s.responses.values()),
            120,
            "response.done for the next turn",
        )
        next_r = next(r for r in s.responses.values() if r.done_at and r.created_at > long_r.done_at)
        await asyncio.sleep(1.0)  # catch any late audio for the cancelled reply
        save_wav(out / "interrupted_reply.wav", bytes(long_r.audio))
        save_wav(out / "after_interrupt_reply.wav", bytes(next_r.audio))
        low = int_text.lower()
        barge = {
            "long_request_transcript": s.transcripts[n_transcripts][1],
            "cancelled_status": long_r.status,
            "cancelled_reason": long_r.reason,
            "cancel_latency_after_interrupt_start_s": round(long_r.done_at - t_int, 2),
            "cancelled_reply_audio_seconds_sent": round(len(long_r.audio) / (RATE * 2), 2),
            "audio_deltas_after_cancel": long_r.audio_after_done,
            "interrupt_transcript": int_text,
            "next_status": next_r.status,
            "next_assistant_transcript": next_r.transcript,
            "next_audio_seconds": round(len(next_r.audio) / (RATE * 2), 2),
        }
        barge["passed"] = (
            long_r.status == "cancelled"
            and long_r.done_at > t_int
            and long_r.audio_after_done == 0
            and ("two" in low or "2" in low)
            and next_r.status == "completed"
            and len(next_r.audio) > 0
        )
        report["checks"]["barge_in"] = barge
        print(f"barge-in: {json.dumps(barge)}", file=sys.stderr)


def main() -> int:
    here = Path(__file__).resolve().parent.parent
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.environ.get("REALTIME_URL", "ws://127.0.0.1:8765/v1/realtime"))
    p.add_argument("--fixtures", default=str(here / "tests" / "fixtures"))
    p.add_argument("--out", default=str(here / "tests" / "output"))
    p.add_argument("--language", default="auto", help="app default is 'auto'")
    p.add_argument("--voice", default="Aiden", help="app default voice")
    p.add_argument("--interrupt-after", type=float, default=0.5, help="seconds after first reply audio")
    p.add_argument("--skip-interrupt", action="store_true")
    p.add_argument("--connect-timeout", type=float, default=15)
    p.add_argument("-v", "--verbose", action="store_true", help="log every non-audio event")
    args = p.parse_args()
    try:
        report = asyncio.run(run(args))
    except AssertionError as exc:
        report = {"url": args.url, "passed": False, "failure": str(exc)}
    Path(args.out).mkdir(parents=True, exist_ok=True)
    (Path(args.out) / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    print("SMOKE TEST", "PASSED" if report["passed"] else "FAILED", file=sys.stderr)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
