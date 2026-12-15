# Simulated Reachy Mini (for testing the console)

This test robot behaves like a Reachy Mini on the network, without hardware:

- **The real `reachy-mini` 1.12.0 daemon** in `--mockup-sim` mode. It provides
  the REST API on port 8000, mDNS discovery (`_reachy-mini._tcp`), app
  start/stop, moves and live state.
- **A stand-in conversation app**, `reachy_mini_conversation_app_sim`. The daemon
  starts it like any app. It serves the same JSON-RPC methods and notifications
  as the Reachy Mini Conversation App v1.3.1 on `ws://<host>:7860/rpc`, with
  state kept in memory.

  It has no microphone, speaker or speech:
  - after `backend.config`, it only checks that the configured voice endpoint
    answers `/v1/realtime/capabilities`;
  - `conversation.say` produces fake transcript and turn notifications.

It tests the console and the network path. It does not test the real
conversation app or a physical robot.

```bash
cd tests/robot-sim
docker build -t reachy-voice/robot-sim:dev .
docker run -d --name robot-sim --network host reachy-voice/robot-sim:dev   # ports 8000 + 7860
python3 ../console_check.py --console http://<spark-ip>:8090 --robot sim-reachy --moves
docker rm -f robot-sim
```

Host networking is needed for mDNS. Ports 8000 and 7860 must be free on the
host. It appears in the console as "sim-reachy" with a "simulation" badge.
