import { api, el, fill, $, $all, chip, toast, busy, markNav, languageName, followJob, ROBOT_SVG } from "./common.js";

markNav("robots");
const robotId = new URLSearchParams(location.search).get("id");
if (!robotId) location.href = "index.html";
const enc = encodeURIComponent(robotId);
let info = null;          // /api/info (stack voices/languages, Spark addresses)
let robot = null;         // /api/robots/<id>
let status = null;        // conversation.status
let markReady;
const ready = new Promise((resolve) => { markReady = resolve; });  // page data loaded

// ======================================================================= JSON-RPC over the console bridge
class Rpc {
  constructor(url) {
    this.url = url;
    this.pending = new Map();
    this.handlers = new Set();
    this.stateHandlers = new Set();
    this.nextId = 1;
    this.isOpen = false;
    this.delay = 1000;
    this.lastError = null;
    this.connect();
  }
  connect() {
    const ws = new WebSocket(this.url);
    this.ws = ws;
    ws.onopen = () => { this.isOpen = true; this.delay = 1000; this.lastError = null; this.emitState(); };
    ws.onmessage = (event) => {
      let msg;
      try { msg = JSON.parse(event.data); } catch { return; }
      if (msg.id !== undefined && this.pending.has(msg.id)) {
        const { resolve, reject, timer } = this.pending.get(msg.id);
        clearTimeout(timer);
        this.pending.delete(msg.id);
        if (msg.error) reject(Object.assign(new Error(msg.error.message || "JSON-RPC error"), { rpc: msg.error }));
        else resolve(msg.result);
      } else if (msg.method) {
        if (msg.method === "console.bridge_error") this.lastError = msg.params?.message;
        for (const handler of this.handlers) handler(msg.method, msg.params || {});
      }
    };
    ws.onclose = () => {
      const wasOpen = this.isOpen;
      this.isOpen = false;
      for (const { reject, timer } of this.pending.values()) { clearTimeout(timer); reject(new Error("connection to the robot app closed")); }
      this.pending.clear();
      this.emitState();
      setTimeout(() => this.connect(), wasOpen ? 1000 : this.delay);
      this.delay = Math.min(this.delay * 2, 8000);
    };
  }
  reconnectNow() { this.delay = 1000; try { this.ws.close(); } catch { /* ignore */ } }
  emitState() { for (const handler of this.stateHandlers) handler(this.isOpen); }
  call(method, params = {}, timeout = 20000) {
    if (!this.isOpen) return Promise.reject(new Error("The conversation app is not reachable. Press “Start conversation” first."));
    const id = `page-${this.nextId++}`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error(`${method}: no answer`)); }, timeout);
      this.pending.set(id, { resolve, reject, timer });
      this.ws.send(JSON.stringify({ jsonrpc: "2.0", id, method, params }));
    });
  }
}

const rpc = new Rpc(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/robots/${enc}/rpc`);
const rest = (method, path, body) => api(`/api/robots/${enc}/rest/${path}`, { method, body });

// ======================================================================= header + connection
async function loadRobot() {
  robot = await api(`/api/robots/${enc}`);
  document.title = `${robot.name || robot.host} · Reachy Spark`;
  fill($("#robot-title"), el("span", { html: ROBOT_SVG }),
    el("div", {}, el("h1", {}, robot.name || robot.host), el("div.muted.small.mono", {}, `${robot.host}:${robot.port}`)));
  renderStackLine();
  fill($("#robot-badges"), 
    robot.online ? chip("Robot online", "ok", true) : chip("Robot not reachable", "bad", true),
    robot.daemon_state ? chip(`daemon ${robot.daemon_state}`) : null,
    robot.simulation ? chip("simulation", "warn") : null,
    robot.version ? chip(`v${robot.version}`) : null);
}

function renderStackLine() {
  const st = robot.stack;
  const names = st.summary.names || {};
  const blocks = [names.llm, names.stt, names.tts].filter(Boolean).join(" · ");
  const stateChip = !st.exists ? chip("not created yet")
    : st.running ? chip("running", "ok", true) : st.state === "starting" ? chip("starting", "info", true) : chip("stopped", "", true);
  fill($("#stack-line"),
    el("strong", {}, "Voice stack: "), stateChip, " ",
    st.exists ? `port ${st.port} · ${blocks} ` : `created from the default configuration (${blocks}) `,
    st.exists ? el("a", { href: `stack.html?stack=${encodeURIComponent(st.id)}` }, "edit building blocks →") : null,
    st.pending_changes ? el("div", {}, chip("configuration changed", "warn"), " restart the stack to apply it: ",
      el("a", { href: `stack.html?stack=${encodeURIComponent(st.id)}` }, "Voice stacks page")) : null);
  $("#stop-stack").style.display = st.exists && st.state !== "stopped" ? "" : "none";
}

function fillSparkHosts() {
  const select = $("#spark-host");
  const auto = robot?.suggested_spark_address;
  fill(select, el("option", { value: "" }, auto ? `Automatic (${auto})` : "Automatic"),
    ...info.spark_addresses.map((a) => el("option", { value: a.address }, `${a.address} (${a.interface})`)));
}

function sparkAddresses() { return new Set((info?.spark_addresses || []).map((a) => a.address)); }

function renderBackendLine() {
  const line = $("#backend-line");
  if (!rpc.isOpen) {
    fill(line, chip("App not running", "warn"), " ",
      rpc.lastError ? "The conversation app does not answer on port 7860. " : "", "Press “Start conversation” to start it and connect it to this robot's voice stack.");
    $("#connect").textContent = "▶ Start conversation";
    return;
  }
  if (!status) { line.textContent = "Reading the app status…"; return; }
  const target = `ws://${status.hf_direct_host}:${status.hf_direct_port}/v1/realtime`;
  const ownPort = robot?.stack?.exists ? robot.stack.port : null;
  const toThisSpark = status.hf_connection_mode === "local" && sparkAddresses().has(status.hf_direct_host)
    && (ownPort === null || Number(status.hf_direct_port) === ownPort);
  const parts = [];
  if (robot?.stack?.exists && !robot.stack.running) {
    fill(line, chip(robot.stack.state === "starting" ? "Voice stack starting" : "Voice stack stopped", "warn", true),
      " Press “Start conversation” to start it and reconnect the robot.");
    $("#connect").textContent = "▶ Start conversation";
    return;
  }
  if (status.backend_connected && toThisSpark) parts.push(chip("Talking to its own stack on this Spark", "ok", true), " ", el("code", {}, target));
  else if (status.hf_connection_mode !== "local") parts.push(chip("Uses Hugging Face cloud", "warn"), " Press the button to switch it to this Spark.");
  else if (!toThisSpark) parts.push(chip("Points at another server", "warn"), " ", el("code", {}, target));
  else parts.push(chip(status.backend_connection_state || "not connected", "warn"), " ", el("code", {}, target),
    status.backend_error ? el("div.small", {}, status.backend_error) : "");
  fill(line, ...parts);
  $("#connect").textContent = status.backend_connected && toThisSpark ? "↻ Reconnect" : "▶ Start conversation";
}

let connecting = false;
async function startConversation() {
  if (connecting) return;
  connecting = true;
  const button = $("#connect");
  try {
    button.disabled = true;
    const job = await api(`/api/robots/${enc}/connect`, { method: "POST", body: { spark_host: $("#spark-host").value } });
    await followJob($("#connect-job"), job, {
      onDone: (state) => {
        toast(state.status === "succeeded" ? "Conversation is running on this Spark" : "Could not start the conversation", state.status === "succeeded" ? "ok" : "error");
        rpc.reconnectNow();
        loadRobot().then(() => { if (activeTab === "persona") tabLoaders.persona(); }).catch(() => {});
      },
    });
  } catch (err) {
    toast(err.message, "error");
  } finally {
    button.disabled = false;
    connecting = false;
  }
}
$("#connect").addEventListener("click", startConversation);

$("#stop-stack").addEventListener("click", async () => {
  if (!(await confirmDialog("Stop this robot's voice stack? The robot cannot talk until it is started again (open this page or press Start conversation)."))) return;
  try {
    const job = await api(`/api/stacks/${encodeURIComponent(robot.stack.id)}/stop`, { method: "POST" });
    await followJob($("#connect-job"), job);
    await loadRobot();
  } catch (err) { toast(err.message, "error"); }
});

rpc.stateHandlers.add((open) => {
  fill($("#rpc-state"), open ? chip("app control connected", "ok", true) : chip("app control offline", "", true));
  renderBackendLine();
  if (open) ready.then(onAppConnected);
});

// ======================================================================= conversation tab
const transcript = $("#transcript");
const lastBubble = { user: null, assistant: null };

function addTranscript({ role, text, final }) {
  if (!text) return;
  $("#transcript-empty").style.display = "none";
  const kind = role === "user" ? "user" : "assistant";
  let bubble = lastBubble[kind];
  if (!bubble || !bubble.classList.contains("partial")) {
    bubble = el(`div.bubble.${kind}`);
    transcript.append(bubble);
    lastBubble[kind] = bubble;
  }
  bubble.textContent = text;
  bubble.classList.toggle("partial", !final);
  transcript.scrollTop = transcript.scrollHeight;
}

const turnLabels = { listening: ["Listening", "ok"], thinking: ["Thinking…", "info"], speaking: ["Speaking", "info"], idle: ["Idle", ""] };
function setTurn(state) {
  const [label, kind] = turnLabels[state] || [state || "–", ""];
  $("#turn-state").replaceWith(Object.assign(chip(label, kind, true), { id: "turn-state" }));
}

const eventsLog = $("#events");
function logEvent(method, params) {
  if (method === "conversation.level" || method === "conversation.vad") return;
  eventsLog.textContent += `${new Date().toLocaleTimeString()}  ${method}  ${JSON.stringify(params)}\n`;
  eventsLog.scrollTop = eventsLog.scrollHeight;
}

rpc.handlers.add((method, params) => {
  logEvent(method, params);
  if (method === "conversation.transcript") addTranscript(params);
  else if (method === "conversation.turn") setTurn(params.state);
  else if (method === "conversation.phase") refreshStatus().catch(() => {});
});

async function loadHistory() {
  const { events } = await rpc.call("conversation.history");
  fill(transcript, );
  lastBubble.user = lastBubble.assistant = null;
  for (const event of events || []) if (event.method === "conversation.transcript") addTranscript({ ...event.params, final: true });
}

function renderConvStatus() {
  const s = status || {};
  const yes = (v) => (v ? "on" : "off");
  fill($("#conv-status"), 
    el("dt", {}, "Personality"), el("dd", {}, s.personality || "–"),
    el("dt", {}, "Voice"), el("dd", {}, s.voice || "–"),
    el("dt", {}, "Language"), el("dd", {}, languageName(s.language)),
    el("dt", {}, "Voice stack"), el("dd", {}, s.hf_connection_mode === "local" ? `${s.hf_direct_host}:${s.hf_direct_port}` : s.hf_connection_mode || "–"),
    el("dt", {}, "Connection"), el("dd", {}, s.backend_connected ? "connected" : s.backend_connection_state || "–"),
    el("dt", {}, "Gestures"), el("dd", {}, `${yes(s.gestures_enabled)} (${(s.gestures_level || "").replaceAll("_", " ")})`),
    el("dt", {}, "Memory"), el("dd", {}, yes(s.memory_enabled)));
}

async function refreshStatus() {
  status = await rpc.call("conversation.status");
  renderBackendLine();
  renderConvStatus();
  renderBehaviour();
  return status;
}

$("#mic").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const current = await rpc.call("conversation.mic");
  const next = await rpc.call("conversation.mic", { muted: !current.muted });
  renderMic(next.muted);
}));
function renderMic(muted) {
  const b = $("#mic");
  b.textContent = muted ? "🔇 Microphone muted" : "🎤 Microphone on";
  b.classList.toggle("on", !muted);
}
$("#interrupt").addEventListener("click", (e) => busy(e.currentTarget, () => rpc.call("conversation.interrupt")));
$("#say").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const text = $("#say-text").value.trim();
  if (!text) throw new Error("Type something for Reachy to say.");
  await rpc.call("conversation.say", { text });
  toast("Sent to Reachy", "ok");
}));

// ======================================================================= personality, voice, language
let personas = { choices: [], current: null };
let allPersonas = [];

// The robot's own voice stack (or what it gets on its first Start conversation).
function stackSummary() { return robot?.stack?.summary || { voices: [], languages: [], names: {} }; }
function stackVoices() { return stackSummary().voices || []; }

async function loadPersonas() {
  personas = await rpc.call("personalities.list");
  const select = $("#persona-select");
  fill(select, ...personas.choices.map((name) => el("option", { value: name, selected: name === personas.current }, name)));
  $("#persona-startup").textContent = personas.locked
    ? `This app is locked to “${personas.locked_to}”.`
    : `Starts with: ${personas.startup || "default"}`;
  const all = await rpc.call("personalities.all");
  allPersonas = all.personalities || [];
  fill($("#edit-select"), el("option", { value: "" }, "— choose a personality to edit —"),
    ...allPersonas.map((p) => el("option", { value: p.name }, p.name)));
}

$("#persona-apply").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const result = await rpc.call("personalities.apply", { name: $("#persona-select").value, persist: $("#persona-persist").checked });
  toast(result.status || "Personality applied", "ok");
  await Promise.all([loadPersonas(), refreshStatus(), loadVoice()]);
}));

async function loadVoice() {
  const voices = stackVoices();
  const current = (await rpc.call("voices.current")).voice;
  const select = $("#voice-select");
  const note = $("#voice-note");
  if (!voices.length) {
    fill(select, el("option", {}, "(one voice per language)"));
    select.disabled = true;
    $("#voice-apply").disabled = $("#voice-save").disabled = true;
    note.textContent = `The active text-to-speech block (${stackSummary().names.tts}) has no selectable voices.`;
    return;
  }
  select.disabled = false;
  $("#voice-apply").disabled = $("#voice-save").disabled = false;
  const options = voices.includes(current) || !current ? voices : [current, ...voices];
  fill(select, ...options.map((v) => el("option", { value: v, selected: v === current },
    v + (voices.includes(v) ? "" : " (not offered by the current voice stack)"))));
  note.textContent = `Voices of ${stackSummary().names.tts}. Current: ${current || "default"}.`;
}
$("#voice-apply").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const r = await rpc.call("voices.apply", { voice: $("#voice-select").value });
  toast(r.status || "Voice changed", "ok"); await refreshStatus();
}));
$("#voice-save").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const r = await rpc.call("voices.save", { voice: $("#voice-select").value });
  toast(r.status || "Voice saved for this personality", "ok"); await refreshStatus();
}));

async function loadLanguage() {
  const lang = await rpc.call("language.get");
  const supported = stackSummary().languages || [];
  const codes = ["auto", ...supported];
  if (lang.language && !codes.includes(lang.language)) codes.push(lang.language);
  fill($("#language-select"), ...codes.map((code) => el("option", { value: code, selected: code === lang.language },
    languageName(code) + (code !== "auto" && !supported.includes(code) ? " — not supported by the current voice stack" : ""))));
  $("#language-note").textContent =
    `Languages offered are those both the speech-to-text (${stackSummary().names.stt}) and the text-to-speech (${stackSummary().names.tts}) handle. ` +
    `Personality “${lang.profile}”: ${lang.profile_language ? languageName(lang.profile_language) : "follows the general setting"}.`;
}
$("#language-apply").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const scope = $("input[name=lang-scope]:checked").value;
  const r = await rpc.call("language.set", { language: $("#language-select").value, scope });
  toast(r.message || "Language saved", "ok");
  await Promise.all([loadLanguage(), refreshStatus()]);
}));

// ---------- personality editor
function fillEditor(p) {
  $("#edit-name").value = p?.name || "";
  $("#edit-instructions").value = p?.instructions || "";
  $("#edit-greeting").value = p?.greeting || "";
  $("#edit-tools").value = p?.tools_text || "";
  const voices = stackVoices();
  const voice = p && !p.uses_default_voice ? p.voice : "";
  const options = ["", ...voices];
  if (voice && !voices.includes(voice)) options.push(voice);
  fill($("#edit-voice"), ...options.map((v) => el("option", { value: v, selected: v === voice }, v || "(default voice)")));
  $("#edit-note").textContent = p ? "" : "New personality: give it a name, instructions and tools.";
}
$("#edit-select").addEventListener("change", () => fillEditor(allPersonas.find((p) => p.name === $("#edit-select").value)));
$("#edit-new").addEventListener("click", () => { $("#edit-select").value = ""; fillEditor(null); });
$("#edit-save").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const name = $("#edit-name").value.trim();
  if (!name) throw new Error("Give the personality a name.");
  const voice = $("#edit-voice").value || null;
  await rpc.call("personalities.save", {
    name, instructions: $("#edit-instructions").value, greeting: $("#edit-greeting").value,
    tools_text: $("#edit-tools").value, voice, overwrite: true,
  });
  toast(`Saved “${name}”`, "ok");
  await loadPersonas();
}));
$("#edit-delete").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const name = $("#edit-name").value.trim();
  if (!name || !(await confirmDialog(`Delete the personality “${name}”?`))) return;
  await rpc.call("personalities.delete", { name });
  toast(`Deleted “${name}”`, "ok");
  fillEditor(null);
  await loadPersonas();
}));

// ======================================================================= behaviour
function renderBehaviour() {
  if (!status) return;
  $("#gestures-enabled").checked = !!status.gestures_enabled;
  $("#gestures-level").value = status.gestures_level || "when_sure";
  $("#local-vad").checked = !!status.local_vad_enabled;
  $("#local-barge").checked = !!status.local_barge_in_enabled;
  $("#memory-enabled").checked = !!status.memory_enabled;
}
function onToggle(selector, action) {
  $(selector).addEventListener("change", async (e) => {
    const input = e.currentTarget;
    input.disabled = true;
    try { await action(input); await refreshStatus(); }
    catch (err) { toast(err.message, "error"); input.checked = !input.checked; }
    finally { input.disabled = false; }
  });
}
onToggle("#gestures-enabled", (i) => rpc.call("gestures.set_enabled", { enabled: i.checked }));
$("#gestures-level").addEventListener("change", async (e) => {
  try { await rpc.call("gestures.set_level", { level: e.currentTarget.value }); toast("Gesture level saved", "ok"); }
  catch (err) { toast(err.message, "error"); }
});
onToggle("#local-vad", async (i) => { const r = await rpc.call("speech.config", { local_vad_enabled: i.checked }); $("#speech-note").textContent = r.message || ""; });
onToggle("#local-barge", async (i) => { const r = await rpc.call("speech.config", { local_barge_in_enabled: i.checked }); $("#speech-note").textContent = r.message || ""; });
onToggle("#memory-enabled", (i) => rpc.call("memory.set_enabled", { enabled: i.checked }));
onToggle("#vision-enabled", async (i) => { const r = await rpc.call("vision.set", { enabled: i.checked }); renderVision(r); });

function renderVision(v) {
  $("#vision-enabled").checked = !!v.enabled;
  $("#vision-enabled").disabled = !!v.forced_off;
  if (v.forced_off) $("#vision-note").textContent = "The camera is switched off in the app's startup settings.";
}

// ======================================================================= memory
async function loadMemory() {
  const m = await rpc.call("memory.list");
  const box = $("#memory-list");
  if (!m.facts?.length) {
    fill(box, el("p.muted", {}, m.enabled ? "Nothing remembered yet." : "Memory is switched off (Behaviour tab)."));
    return;
  }
  fill(box, el("p.muted.small", {}, `${m.facts.length} of at most ${m.max_facts} facts`),
    ...m.facts.map((f) => el("div.row.spread", { style: "border-bottom:1px solid var(--line);padding:8px 0" },
      el("span", {}, f.text ?? f.fact ?? f.content ?? JSON.stringify(f)),
      el("button.ghost", { onclick: async () => { await rpc.call("memory.forget", { id: f.id }); loadMemory(); } }, "Forget"))));
}
$("#memory-reload").addEventListener("click", (e) => busy(e.currentTarget, loadMemory));
$("#memory-clear").addEventListener("click", async (e) => {
  if (!(await confirmDialog("Forget everything Reachy remembers?"))) return;
  busy(e.currentTarget, async () => { await rpc.call("memory.clear"); await loadMemory(); });
});

// ======================================================================= robot controls (REST)
const deg = (r) => (r * 180) / Math.PI;
const rad = (d) => (d * Math.PI) / 180;
const fmt = (v, digits = 1) => (typeof v === "number" ? v.toFixed(digits) : "–");

async function loadDaemon() {
  const d = await rest("GET", "daemon/status");
  fill($("#daemon-status"), 
    el("dt", {}, "Name"), el("dd", {}, d.robot_name),
    el("dt", {}, "State"), el("dd", {}, d.state),
    el("dt", {}, "Version"), el("dd", {}, d.version || "–"),
    el("dt", {}, "Model"), el("dd", {}, d.wireless_version ? "Wireless" : "Lite"),
    el("dt", {}, "Wi-Fi address"), el("dd", {}, d.wlan_ip || "–"),
    el("dt", {}, "Simulation"), el("dd", {}, d.simulation_enabled || d.mockup_sim_enabled ? "yes" : "no"),
    d.error ? el("dt", {}, "Error") : null, d.error ? el("dd", {}, d.error) : null);
  $("#robot-name").value = d.robot_name || "";
  try { $("#motor-mode").textContent = `motors: ${(await rest("GET", "motors/status")).mode}`; } catch { /* daemon stopped */ }
}
$("#daemon-reload").addEventListener("click", (e) => busy(e.currentTarget, loadDaemon));
const restButton = (selector, method, path, message, after = loadDaemon) =>
  $(selector).addEventListener("click", (e) => busy(e.currentTarget, async () => { await rest(method, path); toast(message, "ok"); await after(); }));
restButton("#wake-up", "POST", "move/play/wake_up", "Waking up");
restButton("#go-sleep", "POST", "move/play/goto_sleep", "Going to sleep");
restButton("#daemon-start", "POST", "daemon/start?wake_up=true", "Daemon started");
restButton("#daemon-restart", "POST", "daemon/restart", "Daemon restarting");
$("#daemon-stop").addEventListener("click", async (e) => {
  if (!(await confirmDialog("Stop the robot daemon? The robot goes to sleep and apps stop."))) return;
  busy(e.currentTarget, async () => { await rest("POST", "daemon/stop?goto_sleep=true"); toast("Daemon stopped", "ok"); await loadDaemon(); });
});
for (const b of $all("[data-motor]")) {
  b.addEventListener("click", (e) => busy(e.currentTarget, async () => {
    await rest("POST", `motors/set_mode/${b.dataset.motor}`); await loadDaemon();
  }));
}

const SLIDERS = [
  { key: "x", label: "Forward / back", unit: "mm", min: -20, max: 20, step: 1 },
  { key: "y", label: "Left / right", unit: "mm", min: -20, max: 20, step: 1 },
  { key: "z", label: "Up / down", unit: "mm", min: -20, max: 20, step: 1 },
  { key: "roll", label: "Tilt (roll)", unit: "°", min: -30, max: 30, step: 1 },
  { key: "pitch", label: "Nod (pitch)", unit: "°", min: -30, max: 30, step: 1 },
  { key: "yaw", label: "Turn head (yaw)", unit: "°", min: -60, max: 60, step: 1 },
  { key: "body_yaw", label: "Turn body", unit: "°", min: -90, max: 90, step: 1 },
  { key: "right", label: "Right antenna", unit: "°", min: -90, max: 90, step: 1 },
  { key: "left", label: "Left antenna", unit: "°", min: -90, max: 90, step: 1 },
];
const sliderBox = $("#pose-sliders");
for (const s of SLIDERS) {
  const input = el("input", { type: "range", min: s.min, max: s.max, step: s.step, value: 0, id: `pose-${s.key}` });
  const out = el("output", {}, `0 ${s.unit}`);
  input.addEventListener("input", () => { out.textContent = `${input.value} ${s.unit}`; });
  sliderBox.append(el("span", {}, s.label), input, out);
}
const pv = (k) => Number($(`#pose-${k}`).value);
async function goto(zero = false) {
  if (zero) for (const s of SLIDERS) { $(`#pose-${s.key}`).value = 0; $(`#pose-${s.key}`).dispatchEvent(new Event("input")); }
  await rest("POST", "move/goto", {
    head_pose: { x: pv("x") / 1000, y: pv("y") / 1000, z: pv("z") / 1000, roll: rad(pv("roll")), pitch: rad(pv("pitch")), yaw: rad(pv("yaw")) },
    antennas: [rad(pv("right")), rad(pv("left"))],
    body_yaw: rad(pv("body_yaw")),
    duration: Number($("#move-duration").value) || 1,
    interpolation: $("#move-interp").value,
  });
}
$("#move-go").addEventListener("click", (e) => busy(e.currentTarget, () => goto(false)));
$("#move-center").addEventListener("click", (e) => busy(e.currentTarget, () => goto(true)));
$("#move-stop").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const running = await rest("GET", "move/running");
  for (const m of running || []) await rest("POST", "move/stop", { uuid: m.uuid });
  toast(running?.length ? `Stopped ${running.length} move(s)` : "No move was running", "ok");
}));

let liveTimer = null;
async function pollLive() {
  try {
    const s = await rest("GET", "state/full");
    const p = s.head_pose || {};
    const a = s.antennas_position || [];
    fill($("#live-state"), 
      el("dt", {}, "Head position"), el("dd", {}, `x ${fmt((p.x ?? 0) * 1000)} · y ${fmt((p.y ?? 0) * 1000)} · z ${fmt((p.z ?? 0) * 1000)} mm`),
      el("dt", {}, "Head rotation"), el("dd", {}, `roll ${fmt(deg(p.roll ?? 0))}° · pitch ${fmt(deg(p.pitch ?? 0))}° · yaw ${fmt(deg(p.yaw ?? 0))}°`),
      el("dt", {}, "Body"), el("dd", {}, `${fmt(deg(s.body_yaw ?? 0))}°`),
      el("dt", {}, "Antennas"), el("dd", {}, `right ${fmt(deg(a[0] ?? 0))}° · left ${fmt(deg(a[1] ?? 0))}°`),
      el("dt", {}, "Motors"), el("dd", {}, s.control_mode || "–"));
  } catch (err) {
    fill($("#live-state"), el("dd.muted", {}, `No live state: ${err.message}`));
  }
}

async function loadVolume() {
  const [spk, mic] = await Promise.allSettled([rest("GET", "volume/current"), rest("GET", "volume/microphone/current")]);
  for (const [res, id] of [[spk, "vol-speaker"], [mic, "vol-mic"]]) {
    if (res.status === "fulfilled") { $(`#${id}`).value = res.value.volume; $(`#${id}-v`).textContent = `${res.value.volume}%`; }
    else $(`#${id}-v`).textContent = "n/a";
  }
  try {
    const sounds = await rest("GET", "media/sounds");
    const names = Object.values(sounds || {}).find(Array.isArray) || [];
    fill($("#sound-select"), ...(names.length ? names : ["(no sounds)"]).map((n) => el("option", { value: n }, n)));
  } catch { fill($("#sound-select"), el("option", {}, "(sounds unavailable)")); }
}
for (const [id, path] of [["vol-speaker", "volume/set"], ["vol-mic", "volume/microphone/set"]]) {
  $(`#${id}`).addEventListener("input", (e) => { $(`#${id}-v`).textContent = `${e.currentTarget.value}%`; });
  $(`#${id}`).addEventListener("change", async (e) => {
    try { await rest("POST", path, { volume: Number(e.currentTarget.value) }); } catch (err) { toast(err.message, "error"); }
  });
}
$("#test-sound").addEventListener("click", (e) => busy(e.currentTarget, () => rest("POST", "volume/test-sound")));
$("#sound-play").addEventListener("click", (e) => busy(e.currentTarget, () => rest("POST", "media/play_sound", { file: $("#sound-select").value })));
$("#sound-stop").addEventListener("click", (e) => busy(e.currentTarget, () => rest("POST", "media/stop_sound")));

$("#dataset-list").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const dataset = $("#dataset").value.trim();
  const moves = await rest("GET", `move/recorded-move-datasets/list/${dataset}`);
  fill($("#moves"), ...(moves || []).map((name) => el("button", {
    onclick: (ev) => busy(ev.currentTarget, () => rest("POST", `move/play/recorded-move-dataset/${dataset}/${encodeURIComponent(name)}`)),
  }, name)));
  if (!moves?.length) toast("No moves found in this dataset", "error");
}));

async function loadApps() {
  const [current, installed, startup] = await Promise.all([
    rest("GET", "apps/current-app-status"), rest("GET", "apps/list-available/installed"), rest("GET", "apps/startup-app")]);
  fill($("#app-status"), 
    el("dt", {}, "Running app"), el("dd", {}, current?.info?.name || "none"),
    el("dt", {}, "State"), el("dd", {}, current?.state || "–"),
    current?.error ? el("dt", {}, "Error") : null, current?.error ? el("dd", {}, current.error) : null);
  const names = (installed || []).map((a) => a.name);
  fill($("#app-select"), ...names.map((n) => el("option", { value: n, selected: n === current?.info?.name }, n)));
  fill($("#startup-select"), el("option", { value: "" }, "(none)"),
    ...names.map((n) => el("option", { value: n, selected: n === startup?.startup_app }, n)));
}
$("#app-start").addEventListener("click", (e) => busy(e.currentTarget, async () => { await rest("POST", `apps/start-app/${$("#app-select").value}`); await loadApps(); }));
$("#app-restart").addEventListener("click", (e) => busy(e.currentTarget, async () => { await rest("POST", "apps/restart-current-app"); await loadApps(); }));
$("#app-stop").addEventListener("click", (e) => busy(e.currentTarget, async () => { await rest("POST", "apps/stop-current-app"); await loadApps(); }));
$("#startup-save").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  await rest("PUT", "apps/startup-app", { startup_app: $("#startup-select").value || null }); toast("Saved", "ok");
}));
$("#robot-name-save").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  await rest("POST", "daemon/robot-name", { name: $("#robot-name").value.trim() }); toast("Renamed", "ok"); await loadRobot();
}));

// ======================================================================= advanced
const RPC_METHODS = ["conversation.status", "conversation.history", "conversation.say", "conversation.interrupt", "conversation.mic",
  "backend.config", "personalities.list", "personalities.all", "personalities.load", "personalities.apply", "personalities.save",
  "personalities.delete", "personalities.set_default", "personalities.avatar", "voices.list", "voices.current", "voices.apply",
  "voices.save", "language.get", "language.set", "gestures.set_enabled", "gestures.set_level", "speech.config", "memory.list",
  "memory.forget", "memory.clear", "memory.set_enabled", "vision.get", "vision.set", "tool_spaces.list", "tool_spaces.add",
  "tool_spaces.remove", "profile_tools.get", "profile_tools.save", "profile_tools.reset", "rfid.status"];
fill($("#rpc-methods"), ...RPC_METHODS.map((m) => el("option", { value: m })));
$("#raw-rpc").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  let params;
  try { params = JSON.parse($("#raw-params").value || "{}"); } catch { throw new Error("Params must be valid JSON"); }
  try { $("#raw-rpc-out").textContent = JSON.stringify(await rpc.call($("#raw-method").value.trim(), params), null, 2); }
  catch (err) { $("#raw-rpc-out").textContent = `ERROR ${err.message}\n${err.rpc ? JSON.stringify(err.rpc, null, 2) : ""}`; }
}));
$("#raw-rest").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const raw = $("#raw-body").value.trim();
  let body;
  if (raw) { try { body = JSON.parse(raw); } catch { throw new Error("Body must be valid JSON"); } }
  try { $("#raw-rest-out").textContent = JSON.stringify(await rest($("#raw-verb").value, $("#raw-path").value.trim().replace(/^\/+/, ""), body), null, 2); }
  catch (err) { $("#raw-rest-out").textContent = `HTTP ${err.status ?? ""} ${err.message}`; }
}));

// ======================================================================= tabs, dialogs, startup
const tabLoaders = {
  persona: () => Promise.all([loadPersonas(), loadVoice(), loadLanguage()]),
  memory: loadMemory,
  behaviour: async () => { await refreshStatus(); renderVision(await rpc.call("vision.get")); },
  robot: () => Promise.all([loadDaemon(), loadVolume(), loadApps()]),
};
let activeTab = "conversation";
for (const button of $all("#tabs button")) {
  button.addEventListener("click", () => showTab(button.dataset.tab));
}
function showTab(name) {
  activeTab = name;
  for (const b of $all("#tabs button")) b.classList.toggle("active", b.dataset.tab === name);
  for (const s of $all(".tab")) s.classList.toggle("active", s.id === `tab-${name}`);
  clearInterval(liveTimer);
  if (name === "robot") { pollLive(); liveTimer = setInterval(pollLive, 1000); }
  const loader = tabLoaders[name];
  if (loader && (name === "robot" || rpc.isOpen)) loader().catch((err) => toast(err.message, "error"));
  history.replaceState(null, "", `#${name}`);
}

function confirmDialog(text) {
  const dialog = $("#confirm");
  $("#confirm-text").textContent = text;
  dialog.showModal();
  return new Promise((resolve) => {
    $("#confirm-yes").onclick = () => { dialog.close(); resolve(true); };
    $("#confirm-no").onclick = () => { dialog.close(); resolve(false); };
  });
}

async function onAppConnected() {
  try {
    await refreshStatus();
    await loadHistory();
    renderMic((await rpc.call("conversation.mic")).muted);
    if (activeTab !== "conversation" && activeTab !== "robot" && activeTab !== "advanced") tabLoaders[activeTab]?.();
  } catch (err) {
    toast(err.message, "error");
  }
}

(async () => {
  try {
    [info] = await Promise.all([api("/api/info"), loadRobot()]);
    fillSparkHosts();
    fillEditor(null);
    renderBackendLine();
    renderConvStatus();
    const hash = location.hash.slice(1);
    if (hash && document.getElementById(`tab-${hash}`)) showTab(hash);
    // Opening an online robot starts its conversation stack (and connects the app) if it is not running.
    if (robot.online && !robot.stack.running) {
      toast(robot.stack.exists ? "Starting this robot's voice stack…" : "Creating and starting this robot's voice stack…");
      startConversation();
    }
  } catch (err) {
    toast(err.message, "error");
  } finally {
    markReady();
  }
})();
