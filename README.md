# reachy_spark: a local voice backend for Reachy Mini on NVIDIA DGX Spark

This repo runs a fully local, OpenAI-Realtime-compatible voice backend for
[Reachy Mini Wireless](https://huggingface.co/reachy-mini) on an NVIDIA DGX Spark.
The robot runs Pollen's official
[Reachy Mini Conversation App](https://github.com/pollen-robotics/reachy_mini_conversation_app)
in **Local** connection mode and keeps its own microphone, speaker and movement.
The Spark runs all speech and language inference in Docker Compose, with no cloud,
no API keys and no internet once it is set up.

## Architecture

### Runtime: one conversation turn

```mermaid
flowchart LR
  subgraph ROBOT["Reachy Mini Wireless"]
    direction TB
    MIC["Microphone"]
    APP["Reachy Mini Conversation App<br/>Local connection mode"]
    SPK["Speaker"]
    MOVE["Head and antennas<br/>gestures, emotions, dances"]
    MIC --> APP
    APP --> SPK
    APP --> MOVE
  end

  subgraph SPARK["NVIDIA DGX Spark: DGX OS + Docker Compose"]
    direction LR
    subgraph PIPE["pipeline container: HF speech-to-speech serve"]
      direction TB
      WS["Realtime WebSocket server<br/>OpenAI Realtime protocol<br/>port 8765, /v1/realtime"]
      VAD["Silero VAD v6.2.1<br/>speech detection, barge-in"]
      TURN["Smart Turn v3.2<br/>end-of-turn model, ONNX"]
      STT["Parakeet TDT 0.6B v3<br/>speech-to-text"]
      LLMC["LLM client<br/>OpenAI Responses API"]
      TTS["Qwen3-TTS 1.7B CustomVoice<br/>GGML, CUDA 13 build"]
      WS --> VAD --> TURN --> STT --> LLMC --> TTS --> WS
    end
    subgraph LLAMA["llama container: llama.cpp server-cuda13"]
      GEMMA["Gemma 4 E4B Instruct<br/>Q4_0 GGUF<br/>/v1/responses"]
    end
    LLMC <-->|"backend network<br/>internal, no egress"| GEMMA
    CACHE[("./cache<br/>pinned model weights<br/>HF_HUB_OFFLINE=1")]
    GPU[["GB10 GPU, CUDA 13<br/>nvidia-container-toolkit"]]
    CACHE -.-> PIPE
    CACHE -.-> LLAMA
    GPU -.-> PIPE
    GPU -.-> LLAMA
  end

  APP <-->|"Wi-Fi or LAN WebSocket<br/>PCM16 16 kHz audio both ways<br/>transcripts, tool calls"| WS

  classDef robot fill:#fff4e5,stroke:#e8a33d,color:#000
  classDef svc fill:#e8f1fd,stroke:#3b7dd8,color:#000
  classDef infra fill:#eef7ee,stroke:#4a9a4a,color:#000
  class MIC,APP,SPK,MOVE robot
  class WS,VAD,TURN,STT,LLMC,TTS,GEMMA svc
  class CACHE,GPU infra
```

1. **Robot to Spark:** the robot streams microphone audio over one WebSocket, using
   the OpenAI Realtime protocol.
2. **Speech detection and transcription:** Silero detects speech, and Smart Turn
   decides when you have finished talking. Parakeet then transcribes.
3. **Reply:** Gemma writes the reply, or asks the app to call a tool, such as an
   emotion or a dance.
4. **Speech out:** Qwen3-TTS speaks the reply, and the audio streams back to the
   robot.
5. **Interrupting:** if you start talking while Reachy speaks, the VAD cancels the
   reply (barge-in).
6. **On the robot:** the app plays the audio, moves the head with speech-driven
   gestures, and runs any tool calls.

### Build, provision and test

```mermaid
flowchart TB
  subgraph SRC["Pinned inputs, downloaded once during setup"]
    direction LR
    GH["huggingface/speech-to-speech<br/>commit 1b8347d"]
    PATCH["patches/0001<br/>uv constraint: wandb 0.16 or newer"]
    CUDA["nvidia/cuda 12.8.1 cuDNN runtime<br/>Ubuntu 24.04, by digest"]
    WHEEL["qwentts-cpp-python 0.5.0+cu130<br/>aarch64 wheel, SHA-256 checked"]
    GHCR["ghcr.io llama.cpp server-cuda13<br/>by digest"]
    HUB["Hugging Face Hub<br/>revisions in models.lock.json"]
    SILERO["snakers4/silero-vad<br/>commit 7e30209"]
  end

  subgraph BUILD["scripts/build.sh"]
    direction TB
    B1["fetch-upstream.sh<br/>git checkout + git apply"]
    B2["upstream Dockerfile.arm64<br/>uv sync, torch 2.11 cu130"]
    B3["docker/Dockerfile.spark<br/>GB10 overlay"]
    B1 --> B2 --> B3
  end

  GH --> B1
  PATCH --> B1
  CUDA --> B2
  WHEEL --> B3
  B3 --> IMG["image<br/>reachy-voice/s2s-pipeline"]

  HUB --> PROV["provision service<br/>scripts/provision.py"]
  SILERO --> PROV
  PROV --> CACHE[("./cache<br/>refs/main pinned")]

  IMG --> UP["docker compose up -d<br/>llama + pipeline, runs offline"]
  GHCR --> UP
  CACHE --> UP

  subgraph TEST["scripts/smoke-test.sh"]
    direction TB
    T1["isolated project reachy-voice-test<br/>no published port"]
    T2["offline overlay<br/>internal network only, egress check"]
    T3["realtime_smoke.py + WAV fixtures<br/>transcript, audio, barge-in"]
    T1 --> T3
    T2 --> T3
  end
  IMG -.-> TEST
  CACHE -.-> TEST

  SETUP{{"scripts/setup.sh runs it all:<br/>preflight, build, provision, test, start"}}
  SETUP -.-> BUILD
  SETUP -.-> PROV
  SETUP -.-> TEST
  SETUP -.-> UP
```

### Technology stack

| Layer | Technology | Role |
|---|---|---|
| Robot | Reachy Mini Wireless, Reachy Mini Conversation App | Microphone, speaker and movement. Runs tool calls, gestures, emotions and dances |
| Protocol | OpenAI Realtime API over WebSocket, PCM16 16 kHz | One duplex session between the robot and the Spark |
| Voice server | Hugging Face `speech-to-speech` (`serve`) | Realtime server: turn-taking, barge-in, pipeline orchestration |
| Voice activity | Silero VAD v6.2.1 (torch.hub) + Smart Turn v3.2 (ONNX Runtime) | Detects speech and the end of the user's turn |
| Speech-to-text | NVIDIA Parakeet TDT 0.6B v3 (nano-parakeet, PyTorch) | Multilingual transcription |
| Language model | Gemma 4 E4B Instruct, Q4_0 GGUF, on llama.cpp `server-cuda13` | Replies and tool calls, via the OpenAI Responses API |
| Text-to-speech | Qwen3-TTS 12 Hz 1.7B CustomVoice, GGML (qwentts-cpp-python, CUDA 13) | Streaming speech synthesis |
| Runtime | Docker Compose, NVIDIA Container Toolkit, CUDA 13, PyTorch 2.11 cu130 | Containers on the GB10 GPU. Internal LLM network, one published port |
| Hardware | NVIDIA DGX Spark (GB10, aarch64, 128 GB unified memory) | Runs everything locally |
| Reproducibility | Git commit pins, image digests, `models.lock.json`, SHA-256 wheel check, `HF_HUB_OFFLINE` | Same inputs on every install, no internet at runtime |
| Testing | Bash + Python `websockets`, WAV fixtures, Compose test and offline overlays | End-to-end voice tests without the robot |

### Services

| Service | What it runs | Exposure |
|---|---|---|
| `pipeline` | Hugging Face [`speech-to-speech`](https://github.com/huggingface/speech-to-speech) `serve`: Realtime WebSocket, Silero VAD v6.2.1, Smart Turn v3.2, Parakeet TDT 0.6B v3 (STT), Qwen3-TTS 12Hz 1.7B CustomVoice (GGML, BF16) | **port 8765 only**, on every host interface (wired and Wi-Fi) |
| `llama` | llama.cpp `server-cuda13` with Gemma 4 E4B Instruct Q4_0 GGUF (2 slots × 32k context, reasoning off) | internal Compose network only: no published port, no egress |

Both services run on the GB10 GPU (about 14 GB in total). They load pinned
assets from `./cache` with `HF_HUB_OFFLINE=1`.

## Requirements

- **An NVIDIA DGX Spark** (or another GB10 / aarch64 + CUDA 13 machine) running
  DGX OS. The stock install already has these; validated with:
  - NVIDIA driver 580.x (CUDA 13.0);
  - Docker with the Compose v2 plugin;
  - `nvidia-container-toolkit`.
- **Docker access** for your user (`docker` group) or root.
- **About 60 GB of free disk:** images about 16 GB, models about 16 GB, plus build cache.
- **Internet access during setup only:** GitHub, Hugging Face, ghcr.io, Docker Hub
  and PyPI.
- **A Reachy Mini Wireless** with the Conversation App, on a network that can reach
  the Spark on TCP 8765.

## Quick start

On the Spark:

```bash
git clone https://github.com/JonasLannoo/reachy_spark.git
cd reachy_spark
scripts/setup.sh
```

`setup.sh` runs these steps, and each can also be run by hand:

1. Preflight checks: arch, Docker, disk, port 8765.
2. `cp .env.example .env`, if no `.env` exists yet.
3. `scripts/build.sh`:
   - clones `huggingface/speech-to-speech` at the pinned commit into `upstream/`;
   - applies `patches/`;
   - builds the upstream `Dockerfile.arm64` image, then the Spark overlay
     `docker/Dockerfile.spark`.
4. `docker compose pull llama`, then `nvidia-smi -L` inside a container to check GPU access.
5. `docker compose --profile provision run --rm provision` downloads the pinned
   models into `./cache`.
6. `scripts/smoke-test.sh`: the end-to-end voice test, in an isolated project.
7. `docker compose up -d`, then prints the endpoint URLs.

The first run takes roughly 30–60 minutes, mostly for the build and the download.
After that, the stack starts in about a minute and works without internet.

Then point the robot at the Spark (see [Robot-side setup](#robot-side-setup)).

## Day-to-day commands

```bash
docker compose ps                      # status
docker compose logs -f pipeline        # logs (or: llama)
docker compose restart pipeline        # e.g. to free the session slot
docker compose down                    # stop
docker compose up -d                   # start (waits for llama to be healthy first)
```

Both services use `restart: unless-stopped`, so they come back after a reboot
unless you stopped them.

## Robot-side setup

1. **Find the Spark's address** on the network the robot uses: `setup.sh` prints
   them, or run `ip -4 addr`. For a Wi-Fi-only setup, use the Spark's Wi-Fi
   address.
2. **Keep the address stable:** give the Spark a DHCP reservation on your router,
   or a static IP. Otherwise the robot's setting goes stale when the lease changes.
3. **Point the app at the Spark:** in the Conversation App's web UI, open
   **Settings → Connection → Local**, enter `<spark-ip>:8765` and save. The app
   reconnects, and Reachy greets you.
4. **Or set it in the app's `.env`** on the robot instead:
   ```env
   HF_REALTIME_CONNECTION_MODE=local
   HF_REALTIME_WS_URL=ws://<spark-ip>:8765/v1/realtime
   ```
5. **Recommended: turn off the camera.** Start the app with `--no-camera` or set
   `REACHY_MINI_CAMERA_ENABLED=false`. This Gemma deployment is text-only
   (`--no-mmproj`), so the camera tool cannot work.
6. **Check the connection:** `docker compose logs pipeline` on the Spark should show
   `Client session_… connected`.

To check reachability from the robot (or any device on the same network):
`curl http://<spark-ip>:8765/v1/realtime/capabilities`

The server has **one session slot** (`--num_pipelines 1`). While the robot is
connected, other clients get `session_limit_reached`.

### Network notes
- **Bind address:** `VOICE_BIND_IP=0.0.0.0` (the default) publishes port 8765 on all
  interfaces. Pinning it to one IP makes Docker refuse to start the pipeline whenever
  that address is missing: cable unplugged, or Wi-Fi not up yet at boot.
- **Client isolation:** some networks (guest, campus and IoT Wi-Fi) block traffic
  between clients, or between wired and wireless subnets. If `curl` from the robot
  fails while it works on the Spark itself, check that first.
- **Wired and Wi-Fi on the same subnet:** if both are connected to the same subnet,
  replies to traffic that arrives on the Wi-Fi address may leave through the wired
  NIC, because it has the lower route metric. Most networks accept this. If a Wi-Fi
  client cannot connect while the cable is in, either:
  - use the wired address;
  - unplug the cable;
  - add a source-based route for the Wi-Fi address.
- **Port:** set `VOICE_PORT` in `.env` to publish the endpoint on another host port,
  and use that port in the robot's URL.
- **Firewall:** the stack does not change the host firewall. If you run one, allow
  TCP 8765 from the robot.

## Tests

```bash
scripts/smoke-test.sh            # isolated project, containers recreated, normal networking
scripts/smoke-test.sh --offline  # same, every container on an internal-only network (no egress)
python3 scripts/realtime_smoke.py --url ws://<spark-ip>:8765/v1/realtime   # from another host (pip install websockets)
```

- **Isolated project:** `smoke-test.sh` starts its own Compose project
  (`reachy-voice-test`) with no published port. It never takes the production
  session slot and does not touch host networking.
- **What it checks:** `compose config`, GPU processes, a real LLM reply from the
  pipeline container to `llama`, and, with `--offline`, that neither container can
  reach the internet.
- **The Realtime test:** `realtime_smoke.py` sends the same `session.update` as the
  app (native-rate `audio/pcm` both ways, which is 16 kHz PCM16; `gpt-4o-transcribe`
  with language `auto`; `server_vad` with `interrupt_response: true`; voice `Aiden`;
  function tools). It streams the WAV fixtures in `tests/fixtures/` as a real-time
  microphone and checks:
  - the basic turn produces a transcript, audio and `completed`;
  - a barge-in during a long reply gives `cancelled`/`turn_detected`, no audio after
    the cancel, and the next turn is transcribed and completed.
- **Results:** each run writes `tests/output/<online|offline>/report.json` and WAVs.

The fixtures are 16 kHz mono PCM16 speech, generated with a desktop
text-to-speech voice.

These tests exercise the server with recorded audio. They do not test a physical
robot's microphone, speaker or movement.

## Pinned versions

| Item | Pin |
|---|---|
| speech-to-speech source | `1b8347d18ecbced7d2dccbc9f8f8750a8da8998d` (main, 2026-12-10) + `patches/0001-uv-constrain-wandb.patch` |
| pipeline images | `reachy-voice/s2s-upstream:1b8347d` (upstream `Dockerfile.arm64`, base `nvidia/cuda:12.8.1-cudnn-runtime-ubuntu24.04`) → `reachy-voice/s2s-pipeline:1b8347d-spark` (`docker/Dockerfile.spark`) |
| Python stack | torch 2.11.0+cu130, transformers 5.18.0, nano-parakeet 0.2.1, faster-qwen3-tts 0.5.4, qwentts-cpp-python 0.5.0+cu130, openai 3.48.0. Full list: `pins-pipeline-freeze.txt` |
| llama.cpp | `ghcr.io/ggml-org/llama.cpp:server-cuda13@sha256:bb35e42e…` (build 13186, commit d3178706c) |
| LLM | `ggml-org/gemma-4-E4B-it-GGUF@8903cb40` `gemma-4-E4B-it-Q4_0.gguf` |
| STT | `nvidia/parakeet-tdt-0.6b-v3@541d1f99` |
| TTS | `Serveurperso/Qwen3-TTS-GGUF@b7ee2e8c` (talker 1.7B CustomVoice + 12 Hz tokenizer, BF16). Wheel: `andito/qwentts-cpp-python-wheels@c7d8345b`, SHA-256 checked |
| Smart Turn | `pipecat-ai/smart-turn-v3@f766f81d` `smart-turn-v3.2-cpu.onnx` |
| Silero VAD | `snakers4/silero-vad@7e30209a` (v6.2.1), unpacked as the torch.hub `master` cache |

Model revisions are listed in `models.lock.json`. `provision` downloads them and
points each repo's `refs/main` at the pinned commit.

**Reproducibility caveat:** upstream `speech-to-speech` ships no `uv.lock`, so the
Python dependencies are resolved at build time. `pins-pipeline-freeze.txt` records
the versions of the validated build. If a later build behaves differently, compare
against it with:

```bash
docker run --rm --entrypoint uv reachy-voice/s2s-pipeline:1b8347d-spark pip freeze | diff pins-pipeline-freeze.txt -
```

A from-scratch rebuild two days after validation pulled newer patch/minor
releases of five packages: fastapi, uvicorn, filelock, flatbuffers and
platformdirs. torch, transformers, the speech packages and all models were
identical, and the online and offline tests passed.

## Changes from upstream

1. **`patches/0001-uv-constrain-wandb.patch`** adds one line to upstream `pyproject.toml`:
   `constraint-dependencies = ["wandb>=0.16"]`. Upstream has no `uv.lock`, so `uv sync`
   resolves every extra. The `nemo` extra pulls `wandb 0.13.0rc1` → `pathtools`, which
   imports `imp` (removed in Python 3.12). This breaks the upstream Docker build on all
   platforms, v1.1.0 included.
2. **`docker/Dockerfile.spark`** is upstream's documented DGX Spark step, applied as an
   overlay. It replaces the PyPI `qwentts-cpp-python` wheel (CUDA 12.8, built for
   sm_75/86/90/120, which aborts on GB10) with the CUDA 13 ARM64 build. It also points
   `LD_LIBRARY_PATH` at the venv's CUDA 13 runtime, which the torch cu130 wheels ship.
3. **Compose settings:**
   - **API key placeholder:** the pipeline passes `--responses_api_api_key local-no-key`.
     Upstream passes `""`, which the openai 3.x SDK rejects. llama.cpp has no key and
     ignores it.
   - **llama.cpp flags:** the GGUF loads with `-m` from the cache, plus `--no-mmproj`
     and `--reasoning off`, per upstream's llama.cpp guide.
   - **TTS backend:** GGML (the upstream default). `--qwen3_tts_backend torch` currently
     fails upstream: `qwen-tts-hf 0.1.1.post1` with `transformers 5.18` raises
     `MimiConfig has no rope_theta`.

## Repository layout

| Path | Purpose |
|---|---|
| `compose.yaml` | Production stack (`llama`, `pipeline`), plus `provision` / `smoke` / `pipeline-base` profiles |
| `compose.test.yaml`, `compose.offline.yaml` | Test overlays: no published port; no egress |
| `.env.example` | All pins and tunables; copy to `.env` |
| `models.lock.json` | Pinned model repos, revisions and files |
| `docker/Dockerfile.spark` | GB10 overlay on the upstream image |
| `patches/` | Patches applied to upstream source before building |
| `scripts/` | `setup.sh`, `build.sh`, `fetch-upstream.sh`, `provision.py`, `smoke-test.sh`, `realtime_smoke.py` |
| `tests/fixtures/` | WAV fixtures for the Realtime test |

`cache/` (models), `upstream/` (cloned source), `.env` and `tests/output/` are
created locally and are git-ignored.

## Optional Reachy features that still need internet

The voice pipeline is local, but these Conversation App features are not:
- the web search, weather and Pollen knowledge tools (Hugging Face MCP Spaces);
- `get_time` without an explicit timezone (ipwho.is lookup);
- the first download of the emotion recordings dataset, the speech-gesture model and
  the app's own local Silero model. All go to the robot's cache and work offline
  afterwards. Dances are bundled with the app and need nothing;
- `deployed` connection mode and Hugging Face sign-in;
- software update checks.

## Known limitations

- **One concurrent session.** Restart `pipeline` if a stale client holds the slot.
- **Camera / vision tools don't work:** the LLM is text-only.
- **Emotion and dance tool calls** depend on Gemma 4 E4B choosing to call the app's
  tools. They are not covered by the smoke test.
- **Qwen3-TTS backend:** only the GGML backend works at the pinned upstream commit.

## Validation (reference run, 2026-12-12)

| Test | Result |
|---|---|
| Host: DGX Spark, aarch64, GB10 sm_121, driver 580.196.07 / CUDA 13.0, Docker 29, Compose v5.2.0 | ✅ |
| GPU from a container: `nvidia-smi -L` and a real workload (bf16 matmul, 20.8 TFLOPS) | ✅ |
| `docker compose config` (production and test overlays) | ✅ |
| llama.cpp on GPU (≈6.9 GB VRAM, 62 tok/s) answering over the internal network; port 8080 not reachable from the LAN | ✅ |
| Pipeline on GPU (≈6.7 GB VRAM); Qwen3-TTS GGML cu130 on GB10: 0.42 s to first audio, faster than real time | ✅ |
| Realtime: transcript, synthesized audio, `response.done` completed (isolated, 3 runs) | ✅ |
| Realtime barge-in: old reply `cancelled`/`turn_detected` in 0.66–0.76 s, no late audio, next turn completed | ✅ |
| Recreated containers with intact caches and egress blocked: same voice test (2 runs) | ✅ |
| LAN: full Realtime test from another host to the Spark's wired address | ✅ |
| From-scratch `git clone` + `scripts/setup.sh` (no-cache build, fresh model download), then `smoke-test.sh` online and `--offline` (2026-12-14) | ✅ |
| Physical robot end to end: microphone, speaker, movement, barge-in on the robot | ⏸ not yet verified; fixture tests do not cover it |

## License

The deployment files in this repo are licensed under Apache-2.0 (see `LICENSE`).
Upstream projects and model weights keep their own licenses: check each model card
before use.
