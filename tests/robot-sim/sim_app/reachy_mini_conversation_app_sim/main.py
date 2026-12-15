"""Stand-in conversation app for the robot simulator (testing only).

It runs as a real Reachy Mini app (the daemon starts and stops it) and serves
the same JSON-RPC methods and notifications as reachy_mini_conversation_app
v1.3.1 on ws://<robot>:7860/rpc, with in-memory state. It has no audio: after
``backend.config`` it only checks that the voice endpoint's
/v1/realtime/capabilities answers, and ``conversation.say`` produces fake
transcript/turn notifications.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx
from reachy_mini import ReachyMini, ReachyMiniApp
from reachy_mini.apps.jsonrpc_server import JsonRpcServer
from reachy_mini.io.jsonrpc import JsonRpcError

VOICES = ["Aiden", "Ryan", "Dylan", "Eric", "Ono_Anna", "Serena", "Sohee", "Uncle_Fu", "Vivian"]
LEVELS = ("when_necessary", "when_sure", "when_unsure", "every_sentence")


class SimConversationApp(ReachyMiniApp):
    custom_app_url = "http://0.0.0.0:7860/"
    request_media_backend = "no_media"

    def __init__(self) -> None:
        super().__init__()
        self.state: dict[str, Any] = {
            "hf_connection_mode": "deployed", "hf_direct_host": None, "hf_direct_port": None,
            "backend_connected": False, "backend_connection_state": "disconnected", "backend_error": None,
            "personality": "default", "startup": "default", "voice": "Aiden", "language": "auto",
            "profile_languages": {}, "memory_enabled": True, "local_vad_enabled": False,
            "local_barge_in_enabled": True, "gestures_enabled": True, "gestures_level": "when_sure",
            "vision_enabled": False, "muted": False,
        }
        self.personalities: dict[str, dict[str, Any]] = {
            "default": {"instructions": "You are Reachy Mini, a friendly robot.", "greeting": "Hi!",
                        "tools_text": "dance\nplay_emotion\nmove_head\n", "voice": None},
            "noir_detective": {"instructions": "Reply like a 1940s noir detective.", "greeting": "",
                               "tools_text": "dance\nplay_emotion\n", "voice": "Ryan"},
        }
        self.facts = [{"id": "f1", "text": "The user likes robots."}]
        self.history: list[dict[str, Any]] = []
        self.seq = 0
        self.rpc = JsonRpcServer()
        self._register()
        assert self.settings_app is not None
        self.rpc.mount(self.settings_app)

    # ------------------------------------------------------------------ helpers
    def _status(self) -> dict[str, Any]:
        s = self.state
        return {
            "backend": "huggingface", "has_key": True, "has_hf_connection": True,
            "hf_connection_mode": s["hf_connection_mode"], "hf_direct_host": s["hf_direct_host"],
            "hf_direct_port": s["hf_direct_port"], "can_proceed": True, "requires_restart": False,
            "personality": s["personality"], "voice": s["voice"], "language": s["language"],
            "memory_enabled": s["memory_enabled"], "local_vad_enabled": s["local_vad_enabled"],
            "local_barge_in_enabled": s["local_barge_in_enabled"], "gestures_enabled": s["gestures_enabled"],
            "gestures_level": s["gestures_level"], "vision_enabled": s["vision_enabled"],
            "backend_connected": s["backend_connected"], "backend_connection_state": s["backend_connection_state"],
            "backend_error": s["backend_error"], "simulated": True,
        }

    def _event(self, method: str, params: dict[str, Any]) -> None:
        self.seq += 1
        payload = {**params, "seq": self.seq}
        if method == "conversation.transcript":
            self.history.append({"method": method, "params": payload})
        self.rpc.broadcast_threadsafe(method, payload)

    def _check_backend(self) -> None:
        s = self.state
        s["backend_connection_state"] = "connecting"
        self._event("conversation.phase", {"phase": "connecting", "reason": "backend_config_changed"})
        url = f"http://{s['hf_direct_host']}:{s['hf_direct_port']}/v1/realtime/capabilities"
        try:
            httpx.get(url, timeout=5).raise_for_status()
            s.update(backend_connected=True, backend_connection_state="connected", backend_error=None)
        except httpx.HTTPError as exc:
            s.update(backend_connected=False, backend_connection_state="error", backend_error=f"{url}: {exc}")
        self._event("conversation.phase", {"phase": s["backend_connection_state"], "reason": "backend"})

    def _fake_turn(self, text: str) -> None:
        self._event("conversation.turn", {"state": "speaking"})
        words = text.split()
        for i in range(1, len(words) + 1, 3):
            self._event("conversation.transcript", {"role": "assistant", "text": " ".join(words[:i]), "final": False})
            time.sleep(0.15)
        self._event("conversation.transcript", {"role": "assistant", "text": text, "final": True})
        self._event("conversation.turn", {"state": "listening"})

    # ------------------------------------------------------------------ JSON-RPC methods
    def _register(self) -> None:  # noqa: C901 - flat list of small handlers
        r, s = self.rpc.register, self.state

        def need(params: dict[str, Any], key: str) -> Any:
            if key not in params:
                raise JsonRpcError(f"missing '{key}'", reason="invalid_params", code=-32602)
            return params[key]

        r("conversation.status", lambda p: self._status())
        r("conversation.history", lambda p: {"events": list(self.history)})

        def say(p: dict[str, Any]) -> dict[str, Any]:
            text = str(need(p, "text")).strip()
            threading.Thread(target=self._fake_turn, args=(text,), daemon=True).start()
            return {"ok": True}
        r("conversation.say", say)

        def interrupt(p: dict[str, Any]) -> dict[str, Any]:
            self._event("conversation.turn", {"state": "listening", "reason": "interrupted"})
            return {"ok": True}
        r("conversation.interrupt", interrupt)

        def mic(p: dict[str, Any]) -> dict[str, Any]:
            if "muted" in p:
                s["muted"] = bool(p["muted"])
            return {"muted": s["muted"]}
        r("conversation.mic", mic)

        def backend_config(p: dict[str, Any]) -> dict[str, Any]:
            if p.get("hf_mode") != "local":
                raise JsonRpcError("simulator only supports local mode", reason="invalid_hf_mode", code=-32602)
            s.update(hf_connection_mode="local", hf_direct_host=str(need(p, "hf_host")),
                     hf_direct_port=int(p.get("hf_port") or 8765), backend_connected=False)
            threading.Thread(target=self._check_backend, daemon=True).start()
            return {"ok": True, "message": "Connection saved. Reconnecting backend.", **self._status()}
        r("backend.config", backend_config)

        def p_list(p: dict[str, Any]) -> dict[str, Any]:
            return {"choices": list(self.personalities), "current": s["personality"], "startup": s["startup"],
                    "locked": False, "locked_to": None}
        r("personalities.list", p_list)

        def entry(name: str) -> dict[str, Any]:
            if name not in self.personalities:
                raise JsonRpcError(f"unknown personality {name!r}", reason="unknown_personality", code=-32000)
            pers = self.personalities[name]
            return {**pers, "voice": pers["voice"] or "Aiden", "uses_default_voice": pers["voice"] is None}
        r("personalities.load", lambda p: entry(str(need(p, "name"))))
        r("personalities.all", lambda p: {**p_list(p), "personalities": [
            {**entry(n), "name": n, "avatar_id": n} for n in self.personalities]})

        def p_apply(p: dict[str, Any]) -> dict[str, Any]:
            name = str(need(p, "name"))
            entry(name)
            s["personality"] = name
            s["voice"] = self.personalities[name]["voice"] or "Aiden"
            if p.get("persist"):
                s["startup"] = name
            return {"ok": True, "status": f"Applied personality {name}.", "startup": s["startup"]}
        r("personalities.apply", p_apply)

        def p_save(p: dict[str, Any]) -> dict[str, Any]:
            name = str(need(p, "name")).strip()
            self.personalities[name] = {"instructions": str(p.get("instructions", "")),
                                        "greeting": str(p.get("greeting") or ""),
                                        "tools_text": str(p.get("tools_text") or ""), "voice": p.get("voice")}
            return {"ok": True, "choices": list(self.personalities)}
        r("personalities.save", p_save)

        def p_delete(p: dict[str, Any]) -> dict[str, Any]:
            name = str(need(p, "name"))
            if name in ("default", s["personality"]):
                raise JsonRpcError("cannot delete this personality", reason="not_deletable", code=-32000)
            self.personalities.pop(name, None)
            return {"ok": True, "choices": list(self.personalities)}
        r("personalities.delete", p_delete)
        r("personalities.set_default", lambda p: (s.update(startup=str(need(p, "name"))), {"ok": True, "startup": s["startup"]})[1])
        r("personalities.avatar", lambda p: {"name": p.get("name"), "avatar_id": p.get("name"), "svg": ""})

        r("voices.list", lambda p: list(VOICES))
        r("voices.current", lambda p: {"voice": s["voice"]})

        def v_apply(p: dict[str, Any]) -> dict[str, Any]:
            s["voice"] = str(need(p, "voice"))
            return {"ok": True, "status": f"Voice changed to {s['voice']}."}
        r("voices.apply", v_apply)

        def v_save(p: dict[str, Any]) -> dict[str, Any]:
            v_apply(p)
            self.personalities[s["personality"]]["voice"] = s["voice"]
            return {"ok": True, "status": f"Saved voice {s['voice']} for {s['personality']}."}
        r("voices.save", v_save)

        def l_get(p: dict[str, Any]) -> dict[str, Any]:
            return {"language": s["language"], "default_language": "auto", "profile": s["personality"],
                    "profile_language": s["profile_languages"].get(s["personality"]), "choices": []}
        r("language.get", l_get)

        def l_set(p: dict[str, Any]) -> dict[str, Any]:
            lang = str(need(p, "language")).lower()
            if p.get("scope") == "profile":
                s["profile_languages"][s["personality"]] = lang
            s["language"] = lang
            return {**l_get(p), "message": f"Language set to {lang}."}
        r("language.set", l_set)

        r("gestures.set_enabled", lambda p: (s.update(gestures_enabled=bool(need(p, "enabled"))), {"enabled": s["gestures_enabled"]})[1])

        def g_level(p: dict[str, Any]) -> dict[str, Any]:
            level = p.get("level")
            if level not in LEVELS:
                raise JsonRpcError(f"level must be one of {', '.join(LEVELS)}", reason="invalid_params", code=-32602)
            s["gestures_level"] = level
            return {"level": level}
        r("gestures.set_level", g_level)

        def speech(p: dict[str, Any]) -> dict[str, Any]:
            for key in ("local_vad_enabled", "local_barge_in_enabled"):
                if key in p:
                    s[key] = bool(p[key])
            return {"local_vad_enabled": s["local_vad_enabled"], "local_barge_in_enabled": s["local_barge_in_enabled"],
                    "message": "Saved.", "requires_restart": False}
        r("speech.config", speech)

        r("memory.list", lambda p: {"facts": list(self.facts), "max_facts": 50, "enabled": s["memory_enabled"]})

        def m_forget(p: dict[str, Any]) -> dict[str, Any]:
            removed = next((f for f in self.facts if f["id"] == p.get("id")), None)
            self.facts = [f for f in self.facts if f is not removed]
            return {"ok": True, "removed": removed, "applied_live": True}
        r("memory.forget", m_forget)
        r("memory.clear", lambda p: (self.facts.clear(), {"ok": True, "applied_live": True})[1])
        r("memory.set_enabled", lambda p: (s.update(memory_enabled=bool(need(p, "enabled"))), {"enabled": s["memory_enabled"], "applied_live": True})[1])
        r("vision.get", lambda p: {"enabled": s["vision_enabled"], "forced_off": False})
        r("vision.set", lambda p: (s.update(vision_enabled=bool(need(p, "enabled"))), {"enabled": s["vision_enabled"], "forced_off": False})[1])
        r("tool_spaces.list", lambda p: {"spaces": []})
        r("profile_tools.get", lambda p: {"profile": s["personality"], "enabled_tools": []})
        r("rfid.status", lambda p: {"available": False})

    def run(self, reachy_mini: ReachyMini, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            stop_event.wait(1.0)


if __name__ == "__main__":
    app = SimConversationApp()
    try:
        app.wrapped_run()
    except KeyboardInterrupt:
        app.stop()
