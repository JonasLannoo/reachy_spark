#!/usr/bin/env bash
# One-shot setup on a DGX Spark: preflight checks, build, provision, test, start.
#
#   scripts/setup.sh              # everything
#   scripts/setup.sh --no-test    # skip the smoke test
#
# Safe to re-run: Docker layer caches and ./cache are reused, so later runs only
# redo what changed. Needs internet for the build and the model download; the
# running stack does not.
set -euo pipefail
cd "$(dirname "$0")/.."

TEST=1
for a in "$@"; do
  case "$a" in
    --no-test) TEST=0 ;;
    *) echo "unknown option $a" >&2; exit 2 ;;
  esac
done

fail() { echo "ERROR: $*" >&2; exit 1; }

echo "== preflight"
[ "$(uname -m)" = aarch64 ] || fail "expected an aarch64 host (DGX Spark), got $(uname -m)"
command -v docker >/dev/null || fail "docker not found"
docker info >/dev/null 2>&1 || fail "cannot talk to Docker; add yourself to the docker group (then log in again) or run as root"
docker compose version >/dev/null 2>&1 || fail "the Docker Compose v2 plugin is required"
command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=name,driver_version --format=csv,noheader
free_gb=$(df -Pk . | awk 'NR==2 {print int($4/1024/1024)}')
[ "$free_gb" -ge 60 ] || fail "need about 60 GB free here (images ~16 GB + models ~16 GB + build cache), have ${free_gb} GB"

[ -f .env ] || { cp .env.example .env; echo "created .env from .env.example"; }
# The console mounts the project at the same absolute path, so record it.
if ! grep -q '^PROJECT_DIR=' .env; then
  printf '\n# Absolute path of this checkout (used by the console service)\nPROJECT_DIR=%s\n' "$(pwd)" >> .env
fi
mkdir -p state
PORT=$(sed -n 's/^VOICE_PORT=//p' .env | tail -1); PORT=${PORT:-8765}
if command -v ss >/dev/null && ss -ltnH "sport = :$PORT" | grep -q . \
   && ! docker compose ps --services --status running 2>/dev/null | grep -qx pipeline; then
  fail "port $PORT is already in use by another program (set VOICE_PORT in .env)"
fi
CPORT=$(sed -n 's/^CONSOLE_PORT=//p' .env | tail -1); CPORT=${CPORT:-8090}
if command -v ss >/dev/null && ss -ltnH "sport = :$CPORT" | grep -q . \
   && ! docker compose ps --services --status running 2>/dev/null | grep -qx console; then
  fail "port $CPORT is already in use by another program (set CONSOLE_PORT in .env)"
fi

echo "== build images (first run: roughly 20-40 min)"
scripts/build.sh
docker compose pull llama

echo "== GPU inside a container"
docker compose run --rm --no-deps --entrypoint nvidia-smi llama -L \
  || fail "containers cannot see the GPU; install/configure nvidia-container-toolkit"

echo "== download pinned models into ./cache (first run: ~16 GB)"
docker compose --profile provision run --rm provision

if [ "$TEST" = 1 ]; then
  echo "== smoke test (isolated project, no published ports)"
  scripts/smoke-test.sh
fi

echo "== start the stack"
docker compose up -d --wait --wait-timeout 900
docker compose ps

echo
echo "Console (robots + voice stack): open one of these in a browser on the same network:"
ip -4 -o addr show scope global | awk '$2 !~ /^(docker|br-|veth)/ {split($4, a, "/"); printf "  http://%s:'"$CPORT"'/   (%s)\n", a[1], $2}'
echo
echo "Realtime endpoint. Enter one of these in the Reachy Mini Conversation App"
echo "(Settings -> Connection -> Local) as <ip>:$PORT:"
ip -4 -o addr show scope global | awk '$2 !~ /^(docker|br-|veth)/ {split($4, a, "/"); printf "  ws://%s:'"$PORT"'/v1/realtime   (%s)\n", a[1], $2}'
