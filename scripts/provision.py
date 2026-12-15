"""Download the pinned model assets of the voice stack into ./cache.

Runs inside the pipeline image (it needs huggingface_hub and internet access):

    docker compose --profile provision run --rm provision                    # active selection
    docker compose --profile provision run --rm provision --blocks a,b      # specific blocks
    docker compose --profile provision run --rm provision --all             # every runnable block

Assets come from stack/catalog.yaml: the ``common_assets`` plus the assets of
the selected blocks. The default selection is the console's default configuration, from
state/stacks.json (written by the console), or else the catalog defaults.
The console passes --blocks for robot stacks.

For every Hugging Face repo it downloads the pinned commit and writes
``refs/main`` to that commit. The services run with ``HF_HUB_OFFLINE=1``, so
unqualified ``from_pretrained("org/repo")`` calls resolve to the pinned
snapshot and never reach the Hub.

Silero VAD is loaded upstream with ``torch.hub.load("snakers4/silero-vad:master")``.
torch.hub reuses ``$TORCH_HOME/hub/snakers4_silero-vad_master`` when it exists,
so the pinned commit is unpacked there.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

import yaml
from huggingface_hub import constants, snapshot_download

DEPLOY = Path(os.environ.get("DEPLOY_DIR", "/deploy"))
CATALOG = DEPLOY / "stack" / "catalog.yaml"
STACKS = DEPLOY / "state" / "stacks.json"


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
    print(f"[hf] {repo_id}@{revision[:12]} -> {path} ({size / 1e9:.2f} GB), refs/main pinned", flush=True)


def pin_torch_hub(entry: dict) -> None:
    owner, name = entry["repo"].split("/")
    hub_dir = Path(os.environ.get("TORCH_HOME", Path.home() / ".cache" / "torch")) / "hub"
    target = hub_dir / f"{owner}_{name}_{entry['ref_used_by_code']}"
    marker = target / ".pinned_commit"
    if marker.exists() and marker.read_text().strip() == entry["commit"]:
        print(f"[torch.hub] {entry['repo']} already pinned at {entry['commit'][:12]} in {target}", flush=True)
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
    print(f"[torch.hub] {entry['repo']}@{entry['commit'][:12]} ({entry.get('tag', '')}) -> {target}", flush=True)


def selected_block_ids(catalog: dict, args: argparse.Namespace) -> list[str]:
    blocks = {b["id"]: b for b in catalog["blocks"]}
    if args.all:
        return [b["id"] for b in catalog["blocks"] if not b.get("requires_extra")]
    if args.blocks:
        ids = [s.strip() for s in args.blocks.split(",") if s.strip()]
    else:
        # The default configuration (written by the console), else the catalog defaults.
        selection = dict(catalog["defaults"])
        if STACKS.exists():
            default = json.loads(STACKS.read_text()).get("stacks", {}).get("default", {})
            selection.update(default.get("selection", {}))
        ids = list(selection.values())
    unknown = [i for i in ids if i not in blocks]
    if unknown:
        raise SystemExit(f"unknown block(s): {', '.join(unknown)}")
    return ids


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--blocks", help="comma-separated block ids (default: active selection)")
    parser.add_argument("--all", action="store_true", help="every block that the current image can run")
    args = parser.parse_args()

    catalog = yaml.safe_load(CATALOG.read_text())
    blocks = {b["id"]: b for b in catalog["blocks"]}
    ids = selected_block_ids(catalog, args)
    print(f"provisioning blocks: {', '.join(ids)}", flush=True)

    assets = list(catalog.get("common_assets", []))
    for block_id in ids:
        assets.extend(blocks[block_id].get("assets", []))

    for entry in assets:
        if entry["type"] == "hf":
            pin_hf(entry)
        elif entry["type"] == "torch_hub":
            pin_torch_hub(entry)
        else:
            raise SystemExit(f"unknown asset type {entry['type']!r}")
    print("provisioning complete", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
