"""Download the pinned model assets into the shared cache volume.

Runs inside the pipeline image (it needs huggingface_hub and internet access):

    docker compose --profile provision run --rm provision

For every Hugging Face repo in models.lock.json it downloads the pinned commit
and writes ``refs/main`` to that commit. The services run with
``HF_HUB_OFFLINE=1``, so unqualified ``from_pretrained("org/repo")`` calls
resolve to the pinned snapshot and never reach the Hub.

Silero VAD is loaded upstream with ``torch.hub.load("snakers4/silero-vad:master")``.
torch.hub reuses ``$TORCH_HOME/hub/snakers4_silero-vad_master`` when it exists,
so the pinned commit is unpacked there.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from huggingface_hub import constants, snapshot_download

LOCK = Path(os.environ.get("MODELS_LOCK", "/deploy/models.lock.json"))


def pin_hf(entry: dict) -> None:
    repo_id, revision = entry["repo_id"], entry["revision"]
    path = snapshot_download(
        repo_id=repo_id,
        revision=revision,
        allow_patterns=entry.get("allow_patterns"),
    )
    repo_dir = Path(constants.HF_HUB_CACHE) / ("models--" + repo_id.replace("/", "--"))
    refs = repo_dir / "refs"
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "main").write_text(revision)
    size = sum(f.stat().st_size for f in Path(path).rglob("*") if f.is_file())
    print(f"[hf] {repo_id}@{revision[:12]} -> {path} ({size / 1e9:.2f} GB), refs/main pinned")


def pin_torch_hub(entry: dict) -> None:
    owner, name = entry["repo"].split("/")
    hub_dir = Path(os.environ.get("TORCH_HOME", Path.home() / ".cache" / "torch")) / "hub"
    target = hub_dir / f"{owner}_{name}_{entry['ref_used_by_code']}"
    marker = target / ".pinned_commit"
    if marker.exists() and marker.read_text().strip() == entry["commit"]:
        print(f"[torch.hub] {entry['repo']} already pinned at {entry['commit'][:12]} in {target}")
        return
    url = f"https://github.com/{entry['repo']}/archive/{entry['commit']}.zip"
    with urllib.request.urlopen(url, timeout=120) as resp:
        data = resp.read()
    hub_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=hub_dir) as tmp:
        zipfile.ZipFile(io.BytesIO(data)).extractall(tmp)
        (extracted,) = Path(tmp).iterdir()
        if target.exists():
            shutil.rmtree(target)
        extracted.rename(target)
    marker.write_text(entry["commit"] + "\n")
    print(f"[torch.hub] {entry['repo']}@{entry['commit'][:12]} ({entry.get('tag', '')}) -> {target}")


def main() -> int:
    lock = json.loads(LOCK.read_text())
    for entry in lock.get("huggingface", []):
        pin_hf(entry)
    for entry in lock.get("torch_hub", []):
        pin_torch_hub(entry)
    print("provisioning complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
