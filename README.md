# reachy_spark: a local voice backend for Reachy Mini on NVIDIA DGX Spark

This repo runs a fully local, OpenAI-Realtime-compatible voice backend for
[Reachy Mini Wireless](https://huggingface.co/reachy-mini) on an NVIDIA DGX Spark.
The robot runs Pollen's official
[Reachy Mini Conversation App](https://github.com/pollen-robotics/reachy_mini_conversation_app)
in **Local** connection mode and keeps its own microphone, speaker and movement.
The Spark runs all speech and language inference in Docker Compose, with no cloud,
no API keys and no internet once it is set up.

A web console on the Spark (`http://<spark-ip>:8090`) does three things:
- finds the robots on the network;
- starts their conversation app and connects it to the Spark;
- gives you every app setting and the robot's own controls.

It also lets you swap the stack's building blocks (LLM, speech-to-text,
text-to-speech, turn-taking) from a page.

## Architecture

![Reachy Mini to DGX Spark speech-to-speech architecture](docs/architecture.svg)

One conversation turn, robot → Spark → robot:

1. **Silero VAD** listens to the microphone audio that the Conversation App streams
   over a single WebSocket (OpenAI Realtime protocol, PCM16 16 kHz). It detects
   when you start and stop speaking.
2. **Smart Turn** decides whether you have actually finished your turn or are only
   pausing.
3. **Parakeet TDT** turns your speech into text.
4. **Gemma 4 E4B** (on llama.cpp, in its own container with no outside network)
   writes Reachy's reply. It can also call the app's tools: emotions, dances and
   head movements.
5. **Qwen3-TTS** speaks the reply. Audio streams back to the robot while it is still
   being generated, with the first audio about 0.2 s after you stop talking. If you
   talk over Reachy, the VAD cancels the reply (barge-in).

The robot plays the audio, moves its head with the speech, and runs any tool
calls. Everything on the Spark runs on the GB10 GPU from pinned local model files.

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
| Reproducibility | Git commit pins, image digests, `stack/catalog.yaml`, SHA-256 wheel check, `HF_HUB_OFFLINE` | Same inputs on every install, no internet at runtime |
| Testing | Bash + Python `websockets`, WAV fixtures, Compose test and offline overlays | End-to-end voice tests without the robot |

### Services

| Service | What it runs | Exposure |
|---|---|---|
| `pipeline` | Hugging Face [`speech-to-speech`](https://github.com/huggingface/speech-to-speech) `serve`: Realtime WebSocket, Silero VAD v6.2.1, Smart Turn v3.2, Parakeet TDT 0.6B v3 (STT), Qwen3-TTS 12Hz 1.7B CustomVoice (GGML, BF16) | **its Realtime port only** (8765 and up, one per robot), on every host interface (wired and Wi-Fi) |
| `llama` | llama.cpp `server-cuda13` with Gemma 4 E4B Instruct Q4_0 GGUF (2 slots × 32k context, reasoning off) | internal Compose network only: no published port, no egress |
| `console` | Web console (FastAPI + plain HTML/JS): robot discovery and control, per-robot voice stacks, building-block switching | port 8090 (host network, for mDNS) |

`llama` + `pipeline` form one **voice stack**. They never run on their own: the
console starts one stack per robot, on its own port, when you open that robot
(see [one voice stack per robot](#one-voice-stack-per-robot)). `docker compose up -d`
starts only the console. The models above are the default
[building blocks](#building-blocks); each robot's stack can use others.

A stack runs on the GB10 GPU (about 14 GB of GPU memory with the default blocks)
and loads pinned assets from `./cache` with `HF_HUB_OFFLINE=1`.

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
  the Spark on TCP 8765–8799 (one port per robot stack). The Spark must be able
  to reach the robot on TCP 8000 (daemon) and 7860 (app control).
- **A browser** on the same network for the console (TCP 8090).

## Quick start

On the Spark:

```bash
git clone https://github.com/JonasLannoo/reachy_spark.git
cd reachy_spark
scripts/setup.sh
```

`setup.sh` runs these steps, and each can also be run by hand:

1. Preflight checks: arch, Docker, disk, console port.
2. `cp .env.example .env`, if no `.env` exists yet.
3. `scripts/build.sh`:
   - clones `huggingface/speech-to-speech` at the pinned commit into `upstream/`;
   - applies `patches/`;
   - builds the upstream `Dockerfile.arm64` image, then the Spark overlay
     `docker/Dockerfile.spark`;
   - builds the console image (`console/`).
4. `docker compose pull llama`, then `nvidia-smi -L` inside a container to check GPU access.
5. `docker compose --profile provision run --rm provision` downloads the pinned
   models into `./cache`.
6. `scripts/smoke-test.sh`: the end-to-end voice test, in an isolated project.
7. `docker compose up -d` starts the console and prints its URLs.

The first run takes roughly 30–60 minutes, mostly for the build and the download.
After that, everything works without internet.

Then open the console at `http://<spark-ip>:8090` and pick your robot. Opening
the robot starts its own voice stack (about 30 s) and connects it. You can also
configure the robot by hand (see [Robot-side setup](#robot-side-setup)).

## Web console

`http://<spark-ip>:8090`. Everything goes directly over the local network from
the Spark to the robot. It uses no Pollen signalling server, no WebRTC and no
cloud service.

| Page | What you can do |
|---|---|
| **Robots** | See the robots that announce themselves with mDNS (`_reachy-mini._tcp`), with status, software version and running app. **↻ Refresh** sends a new query. Robots on networks that block mDNS can be added by IP address. Several robots on one network all announce the host name `reachy-mini.local` (and sometimes `address=127.0.0.1`); the console therefore checks every address against the robot's unit id and also tries the robots' renamed host names (`reachy-mini-2.local`, …). |
| **Robot** | Opening the page (or **Start conversation**) starts the daemon if needed, starts the robot's own voice stack (created from the default configuration on first use), starts the Conversation App (`POST /api/apps/start-app/…`), points it at that stack with the app's JSON-RPC `backend.config` (local mode, `ws://<spark-ip>:<stack port>/v1/realtime`) and waits until it is connected. If the stack's text-to-speech cannot do the robot's current voice or language, those are switched to ones it can. A sleeping robot is woken up just before the app starts: motors on, then one slow 3 s move to the rest pose (the console moves the robot only while the app is stopped, because the running app streams its own head targets). Starting or restarting a stack from the Voice stacks page does the same. Stopping or removing a robot's stack first stops its Conversation App (it cannot talk without a stack and would keep retrying it) and then puts the robot to sleep (`goto_sleep`, which ends with the motors off). In that order because the daemon lifts the robot back up when an app exits unless its head rests within 10 "magic mm" of the reference sleep pose, and a real robot can rest just outside that. **Stop voice stack** frees its memory. Then tabs for: **Conversation** (live transcript, mute, interrupt, make Reachy say something), **Personality & voice** (choose, create and edit personalities; voice; language), **Behaviour** (gestures, on-robot speech detection and barge-in, camera, memory), **Memory** (facts), **Robot controls** (the daemon's REST API: wake up/sleep, motors, head/body/antenna moves with live position, volume, sounds, recorded emotions, apps and startup app, name) and **Advanced** (raw JSON-RPC and REST calls, live event log). |
| **Voice stacks** | The **default configuration** (a template that never runs) and every robot's stack with state, port and memory. Robot stacks have **Start**, **Stop** and **Restart** buttons; **Restart to apply** is highlighted when the saved blocks differ from the running ones. For the selected stack or the default configuration: choose one block per stage, preview the generated Compose override, **Save** (or **Save & restart**), and run the voice test or offline voice test with its saved blocks in a separate test stack. |

### One voice stack per robot

Nothing runs until a robot needs it. The **default configuration** on the Voice
stacks page is only a template: it decides which building blocks a new robot
stack starts with.

When you open an online robot in the console:
- **First time:** its stack is created from the default configuration. It has
  its own `llama` and `pipeline` containers, its own Compose project
  (`reachy-voice-<robot>`), its own port (8765 and up) and its own building blocks.
- **Every time:** if the stack is not running, it starts, and the robot's
  Conversation App is pointed at it.
- **Several robots:** each talks to its own stack, so they can talk at the same
  time with different LLMs or voices. Robots are connected and their stacks
  started, stopped or tested independently; only the container starts queue up
  briefly, so each memory check sees the stacks that are already running.
- **Ports stay with their robot.** A robot's Conversation App keeps retrying its
  stack address even after that stack is stopped or removed, and a stack serves
  one session. So a robot gets back the port it had before, and a new robot gets
  a port no other robot has used (state/stacks.json, `ports`).

Editing a robot's stack:
- **Save** stores its new blocks.
- **Restart** (highlighted as **Restart to apply**) recreates only that stack
  with them. If they do not start, the blocks that ran before are restored.
- **After every start or restart**, the console reconnects the robot's app to
  its stack. If the new text-to-speech cannot do the robot's voice, the voice is
  switched to the new block's default. If the new blocks cannot do its language,
  the language goes back to automatic.

Other behaviour:
- **Robot pages** offer the voices and languages of the robot's own stack.
- **Memory, measured with the default blocks:** about 22 GB per stack (13.6 GB of
  GPU memory plus about 8.6 GB of process memory). A 121 GB Spark runs about four
  default stacks, or fewer with larger LLMs. The console checks free memory before
  starting a stack, and **Stop** frees it.
- **Restart policy:** stacks use `restart: unless-stopped`. Running stacks come
  back after a reboot; stopped ones stay stopped.

How the console reaches the robot:
- **Robot daemon REST API:** `http://<robot>:8000/api/...`, proxied by the
  console's backend.
- **Conversation App's JSON-RPC:** the WebSocket `ws://<robot>:7860/rpc`, bridged
  page ↔ console ↔ robot. It is the same protocol the app's own settings page uses.

**Security.** The console can start and stop stacks: it mounts the Docker socket and
only runs the fixed actions above. The robot's own API has no login. On a shared
network, set `CONSOLE_PASSWORD` in `.env` and restart with
`docker compose up -d console`; the browser then asks for it (any user name).

## Building blocks

`stack/catalog.yaml` lists the blocks per stage, each pinned to exact model
revisions, with:
- the llama.cpp flags or `speech-to-speech serve` flags it needs;
- the languages and voices it offers.

| Stage | Blocks in the catalog |
|---|---|
| Language model | Gemma 4 E4B Q4_0 (default), Gemma 4 E4B Q8_0, Gemma 4 12B Q4_0, Gemma 4 26B-A4B Q4_0 |
| Speech-to-text | Parakeet TDT 0.6B v3 (default), Whisper large-v3-turbo |
| Text-to-speech | Qwen3-TTS 1.7B CustomVoice GGML (default), Facebook MMS-TTS (en, nl, fr, de); OmniVoice, Supertonic and Kokoro are listed but need a pipeline image with their speech-to-speech extra |
| Turn-taking | Silero VAD + Smart Turn v3.2 (default), Silero VAD only |

What the console does when it (re)starts a robot stack (the same steps by hand):
1. **Download** the missing pinned assets:
   `docker compose --profile provision run --rm provision --blocks <ids>`.
2. **Write the stack's override file**, `state/stacks/<robot>/compose.blocks.yaml`.
   It replaces the `llama` and `pipeline` commands.
3. **Start or recreate only that stack:**
   ```bash
   VOICE_PORT=<port> docker compose -p reachy-voice-<robot> --profile stack -f compose.yaml \
       -f state/stacks/<robot>/compose.blocks.yaml up -d --wait llama pipeline
   ```
4. **Record it** in `state/stacks.json`, the registry of the default
   configuration, robot stacks, ports, saved and running selections, and robot
   assignments.

Voice-test a configuration with
`scripts/smoke-test.sh --blocks state/stacks/<robot or default>/compose.blocks.yaml`.
Without `--blocks`, it uses the default configuration.

To add a block, copy an entry in `stack/catalog.yaml`:
- pin the Hugging Face revision;
- list the files under `allow_patterns`;
- give the flags;
- set `verified: true` only after `scripts/smoke-test.sh` passed with it.

The console shows the new block when you reload the page.

## Day-to-day commands

Day to day you use the console; robot stacks are started and stopped there.
On the command line:

```bash
docker compose ps                                  # the console
docker compose logs -f console                     # console log
docker ps --filter name=reachy-voice-              # every robot stack's containers
docker compose -p reachy-voice-<robot> --profile stack logs -f pipeline   # one robot's stack (or: llama)
docker compose down                                # stop the console
docker compose up -d                               # start the console
```

The console and running robot stacks use `restart: unless-stopped`, so they come
back after a reboot unless you stopped them.

## Robot-side setup

The console does all of this for you when you open the robot. To do it by hand
instead, start one stack on `VOICE_PORT` (8765) without the console:
`docker compose --profile stack up -d`. Then:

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
python3 scripts/realtime_smoke.py --url ws://<spark-ip>:<stack-port>/v1/realtime   # from another host (pip install websockets)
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

### Console tests

`tests/console_check.py` drives the console from another machine (`pip install websockets`):
```bash
python3 tests/console_check.py --console http://<spark-ip>:8090 [--robot <name>] [--moves]
```
What it does:
- **Discovery and connect:** refreshes discovery and runs the connect flow;
- **REST:** calls the daemon REST paths the pages use;
- **JSON-RPC:** calls the app's JSON-RPC methods through the console's
  WebSocket bridge and checks that notifications are relayed.

State-changing calls are only made against the simulator.

`tests/robot-sim/` builds a simulated robot for testing without hardware:
- the real `reachy-mini` daemon in mockup mode;
- a stand-in conversation app with the same JSON-RPC methods.

See its README.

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

Model revisions are listed per building block in `stack/catalog.yaml`. `provision`
downloads the active blocks' assets and points each repo's `refs/main` at the
pinned commit.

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
| `compose.yaml` | Production stack (`llama`, `pipeline`, `console`), plus `provision` / `smoke` / `pipeline-base` profiles |
| `compose.test.yaml`, `compose.offline.yaml` | Test overlays: no published port; no egress |
| `.env.example` | All pins and tunables; copy to `.env` |
| `stack/catalog.yaml` | Building blocks per stage, with pinned model revisions and files |
| `console/` | Web console (backend `app/`, pages `static/`, `Dockerfile`) |
| `docker/Dockerfile.spark` | GB10 overlay on the upstream image |
| `patches/` | Patches applied to upstream source before building |
| `scripts/` | `setup.sh`, `build.sh`, `fetch-upstream.sh`, `provision.py`, `smoke-test.sh`, `realtime_smoke.py` |
| `tests/fixtures/` | WAV fixtures for the Realtime test |
| `tests/console_check.py`, `tests/robot-sim/` | Console end-to-end check and a simulated robot |
| `docs/architecture.svg` | The architecture illustration above |

These are created locally and git-ignored:
- `cache/` (models);
- `upstream/` (cloned source);
- `.env`;
- `state/` (stack registry, default configuration, per-robot overrides, added robots);
- `tests/output/`.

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

- **Idle movements.** While connected to a stack, the Conversation App (v1.3.1)
  starts a random idle action after 3 minutes without conversation, and every
  3 minutes after that: nothing (60 %), a dance (16 %), an emotion (16 %) or a
  head move (8 %). It has no setting for this; stop the robot's stack to stop it.
- **Voice names belong to the voice stack.** The Conversation App itself only
  knows Qwen3-TTS's 9 voice names. The console offers the active TTS block's
  voices instead. With a block that has no voices (MMS), the robot's voice
  setting is ignored by the server.

- **One concurrent session.** Restart `pipeline` if a stale client holds the slot.
- **Camera / vision tools don't work:** the LLM is text-only.
- **Emotion and dance tool calls** depend on Gemma 4 E4B choosing to call the app's
  tools. They are not covered by the smoke test.
- **Qwen3-TTS backend:** only the GGML backend works at the pinned upstream commit.

## Validation (reference runs, 2026-12-12 and 2026-12-15)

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
| Console: discovery via mDNS, connect flow (start app → `backend.config` → connected), daemon REST calls incl. moves, JSON-RPC methods through the WebSocket bridge, notification relay, from another host (`tests/console_check.py` against `tests/robot-sim`, 2026-12-15) | ✅ 35/35 |
| Console pages render in Chromium (robots, robot tabs, voice stack) against the simulator | ✅ |
| Block switching through the console, each followed by the voice test: Smart Turn off; Whisper large-v3-turbo + MMS-TTS; Gemma 4 26B-A4B; Gemma 4 12B; Gemma 4 E4B Q8_0; back to defaults (offline test) | ✅ all passed. Whisper + MMS: 6.6 s to first audio (others 0.2 s) |
| Per-robot stacks: two robots (simulators) each got their own stack; one switched to Gemma 4 12B and passed the voice test (1.0 s to first audio) while the other stack kept running | ✅ |
| Default configuration + stack lifecycle: opening a robot page started its stopped stack; first open creates a stack from the default configuration; Save marks "restart to apply"; Restart applied MMS and switched the robot's unsupported language to automatic, and back to Qwen fixed an unsupported voice to Aiden; Stop freed the memory; saving the default configuration starts nothing; voice test of the default configuration passed | ✅ |
| Console against a physical robot running the real Conversation App | ⏸ not yet verified |
| Physical robot end to end: microphone, speaker, movement, barge-in on the robot | ⏸ not yet verified; fixture tests do not cover it |

## License

The deployment files in this repo are licensed under Apache-2.0 (see `LICENSE`).
Upstream projects and model weights keep their own licenses: check each model card
before use.
