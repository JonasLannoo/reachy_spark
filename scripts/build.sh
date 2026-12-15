#!/usr/bin/env bash
# Build the pipeline image: pinned + patched upstream source, upstream
# Dockerfile.arm64, then the DGX Spark overlay (docker/Dockerfile.spark).
# Extra arguments go to `docker compose build`, e.g. scripts/build.sh --no-cache
set -euo pipefail
cd "$(dirname "$0")/.."
scripts/fetch-upstream.sh
docker compose --profile build build "$@" pipeline-base
docker compose build "$@" pipeline console
for img in $(docker compose --profile build config --images | grep -v llama.cpp | sort -u); do
  docker image ls --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' "$img"
done
