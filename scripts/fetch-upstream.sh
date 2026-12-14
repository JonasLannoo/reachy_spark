#!/usr/bin/env bash
# Clone (or re-pin) the upstream Hugging Face speech-to-speech source that the
# pipeline image is built from, and apply the approved deployment patches in
# ./patches. The checkout lives in ./upstream (git-ignored).
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck disable=SC1091
[ -f .env ] && set -a && . ./.env && set +a
S2S_REPO="${S2S_REPO:-https://github.com/huggingface/speech-to-speech}"
S2S_REVISION="${S2S_REVISION:-1b8347d18ecbced7d2dccbc9f8f8750a8da8998d}"
DEST=upstream/speech-to-speech

if [ ! -d "$DEST/.git" ]; then
  mkdir -p upstream
  git clone --quiet "$S2S_REPO" "$DEST"
fi
git -C "$DEST" fetch --quiet origin "$S2S_REVISION" 2>/dev/null || git -C "$DEST" fetch --quiet origin
# Reset to the pinned commit, discarding earlier patch applications.
git -C "$DEST" -c advice.detachedHead=false checkout --quiet --force "$S2S_REVISION"
git -C "$DEST" clean -fdq

for p in patches/*.patch; do
  [ -e "$p" ] || continue
  git -C "$DEST" apply --whitespace=nowarn "$PWD/$p"
  echo "applied $p"
done
echo "speech-to-speech pinned at $(git -C "$DEST" rev-parse HEAD)"
git -C "$DEST" diff --stat
