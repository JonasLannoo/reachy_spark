# Simulated Reachy Mini for testing the console without a robot.
#   * the real reachy-mini 1.12.0 daemon in --mockup-sim mode (REST API, mDNS, apps)
#   * a stand-in conversation app with the same JSON-RPC methods as
#     reachy_mini_conversation_app v1.3.1 (no audio; it only checks that the
#     configured voice endpoint answers)
# See tests/robot-sim/README.md.
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-venv python3-gi python3-cairo gir1.2-glib-2.0 gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv --system-site-packages /opt/venv
ENV PATH=/opt/venv/bin:$PATH
RUN pip install --no-cache-dir reachy-mini==1.12.0
COPY sim_app /opt/sim_app
RUN pip install --no-cache-dir /opt/sim_app
ENV ROBOT_NAME=sim-reachy
CMD ["sh", "-c", "exec reachy-mini-daemon --mockup-sim --headless --no-media --fastapi-host 0.0.0.0 --robot-name \"$ROBOT_NAME\" --no-preload-datasets"]
