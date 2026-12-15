#!/usr/bin/env bash
# Repeatable voice smoke test in an isolated Compose project.
#
#   scripts/smoke-test.sh            # isolated stack, normal networking
#   scripts/smoke-test.sh --offline  # isolated stack with container egress blocked
#   scripts/smoke-test.sh --keep     # leave the test stack running afterwards
#   scripts/smoke-test.sh --blocks state/stacks/<robot>/compose.blocks.yaml
#                                    # test another stack's building blocks
#
# The test project (reachy-voice-test) publishes no ports, so it never competes
# with the robot for the production endpoint's session slot. Containers are
# force-recreated each run; ./cache is bind-mounted, so model caches persist.
set -euo pipefail
cd "$(dirname "$0")/.."

OFFLINE=0 KEEP=0 BLOCKS=state/stacks/default/compose.blocks.yaml
while [ $# -gt 0 ]; do
  case "$1" in
    --offline) OFFLINE=1 ;;
    --keep) KEEP=1 ;;
    --blocks) BLOCKS="$2"; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
  shift
done

FILES=(-f compose.yaml)
# Building blocks chosen in the console (stack page) override the default commands.
[ -f "$BLOCKS" ] && FILES+=(-f "$BLOCKS")
FILES+=(-f compose.test.yaml)
[ "$OFFLINE" = 1 ] && FILES+=(-f compose.offline.yaml)
DC=(docker compose -p reachy-voice-test --profile stack "${FILES[@]}")
OUT="tests/output/$([ "$OFFLINE" = 1 ] && echo offline || echo online)"

cleanup() { [ "$KEEP" = 1 ] || "${DC[@]}" down --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT

echo "== compose config"
"${DC[@]}" config --quiet

echo "== starting isolated stack (offline=$OFFLINE)"
"${DC[@]}" up -d --force-recreate --wait --wait-timeout 900 llama pipeline

echo "== GPU use"
if command -v nvidia-smi >/dev/null; then
  nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv,noheader
else
  echo "(nvidia-smi not available here; containers were started with GPU access)"
fi

if [ "$OFFLINE" = 1 ]; then
  echo "== egress check (must fail)"
  for svc in pipeline llama; do
    if "${DC[@]}" exec -T "$svc" sh -c 'command -v curl >/dev/null && curl -sS -m 5 -o /dev/null https://huggingface.co || python -c "import urllib.request; urllib.request.urlopen(\"https://huggingface.co\", timeout=5)"' >/dev/null 2>&1; then
      echo "FAIL: $svc reached the internet" >&2; exit 1
    fi
    echo "ok: $svc has no internet egress"
  done
fi

echo "== LLM reply over the internal network (pipeline -> llama)"
"${DC[@]}" exec -T pipeline python - <<'PY'
import json, urllib.request
req = urllib.request.Request(
    "http://llama:8080/v1/responses",
    data=json.dumps({"model": "local-gemma", "input": "Reply with one short sentence: what colour is the sky?"}).encode(),
    headers={"Content-Type": "application/json"},
)
d = json.load(urllib.request.urlopen(req, timeout=60))
text = " ".join(c["text"] for o in d["output"] for c in o.get("content", []) if c.get("type") == "output_text")
assert d["status"] == "completed" and text.strip(), d
print("LLM:", text.strip())
PY

echo "== Realtime WebSocket smoke test"
"${DC[@]}" run --rm -T --user "$(id -u):$(id -g)" smoke --url ws://pipeline:8765/v1/realtime --out "/deploy/$OUT"
