"""Console settings, read from the environment and the project's .env file."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a docker-compose style .env file (KEY=VALUE, # comments)."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def set_env_value(path: Path, key: str, value: str | None) -> None:
    """Set (or remove, when value is None) one KEY in a .env file, keeping the rest."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out, found = [], False
    for line in lines:
        if line.strip().startswith(f"{key}="):
            found = True
            if value is not None:
                out.append(f"{key}={value}")
            continue
        out.append(line)
    if not found and value is not None:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


@dataclass(frozen=True)
class Settings:
    project_dir: Path
    port: int
    password: str
    app_name: str
    app_port: int
    daemon_port: int

    @property
    def env_file(self) -> Path:
        return self.project_dir / ".env"

    @property
    def catalog_file(self) -> Path:
        return self.project_dir / "stack" / "catalog.yaml"

    @property
    def state_dir(self) -> Path:
        return self.project_dir / "state"

    @property
    def blocks_file(self) -> Path:
        return self.project_dir / "compose.blocks.yaml"

    @property
    def cache_dir(self) -> Path:
        return self.project_dir / "cache"

    def env(self) -> dict[str, str]:
        return read_env_file(self.env_file)

    @property
    def voice_port(self) -> int:
        return int(self.env().get("VOICE_PORT") or 8765)


def load_settings() -> Settings:
    project_dir = Path(os.environ.get("PROJECT_DIR") or Path(__file__).resolve().parents[2])
    env = read_env_file(project_dir / ".env")

    def get(key: str, default: str) -> str:
        return os.environ.get(key) or env.get(key) or default

    return Settings(
        project_dir=project_dir,
        port=int(get("CONSOLE_PORT", "8090")),
        password=get("CONSOLE_PASSWORD", ""),
        app_name=get("ROBOT_CONVERSATION_APP", "reachy_mini_conversation_app"),
        app_port=int(get("ROBOT_APP_PORT", "7860")),
        daemon_port=int(get("ROBOT_DAEMON_PORT", "8000")),
    )
