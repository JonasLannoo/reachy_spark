import { api, el, fill, $, chip, toast, busy, markNav, followJob, languageName } from "./common.js";

markNav("stack");
let stackId = new URLSearchParams(location.search).get("stack") || "default";
let stacksList = [];
let overview = null;     // /api/stacks/<id>
let selection = {};      // what the editor shows
let jobRunning = false;

const sid = () => encodeURIComponent(stackId);
const isDefault = () => overview?.stack.kind === "default";
const current = () => stacksList.find((s) => s.id === stackId);

// ======================================================================= stack cards
function stateChip(st) {
  if (st.kind === "default") return chip("template · not running", "info");
  const state = st.status.state;
  if (state === "running") return chip("running", "ok", true);
  if (state === "starting") return chip("starting", "info", true);
  return chip("stopped", "", true);
}

function cardButtons(st) {
  const selected = st.id === stackId;
  const edit = selected ? chip("editing below", "info") : el("button", { onclick: () => select(st.id) }, "Edit");
  if (st.kind === "default") return [edit];
  const state = st.status.state;
  const out = [edit];
  if (state === "stopped") {
    out.push(el("button.primary", { onclick: (e) => stackAction(e.currentTarget, st, "start") }, "▶ Start"));
    out.push(el("button.danger", { onclick: (e) => stackAction(e.currentTarget, st, "remove") }, "Remove"));
  } else {
    out.push(el(st.pending_changes ? "button.primary" : "button", { onclick: (e) => stackAction(e.currentTarget, st, "restart") },
      st.pending_changes ? "↻ Restart to apply" : "↻ Restart"));
    out.push(el("button.danger", { onclick: (e) => stackAction(e.currentTarget, st, "stop") }, "■ Stop"));
  }
  return out;
}

function stackCard(st) {
  const names = st.summary.names;
  const selected = st.id === stackId;
  const health = (st.status.services || []).map((s) => `${s.service}: ${s.health || s.state}`).join(" · ");
  return el("div.panel.robot-card", {
    style: selected ? "border-color: var(--brand); box-shadow: 0 0 0 3px #2563eb22" : "",
    onclick: () => select(st.id),
  },
  el("div.row.spread", {},
    el("div", {}, el("div.name", {}, st.kind === "default" ? "Default configuration" : st.name),
      el("div.muted.small", {}, st.kind === "default" ? "New robot stacks start with these blocks" : `Robot at ${st.robot_host || "?"}`)),
    stateChip(st)),
  st.pending_changes ? el("div", {}, chip("configuration changed · restart to apply", "warn")) : null,
  el("dl", {},
    st.kind === "robot" ? el("dt", {}, "Endpoint") : null, st.kind === "robot" ? el("dd", { class: "mono" }, `:${st.port}/v1/realtime`) : null,
    el("dt", {}, "LLM"), el("dd", {}, names.llm),
    el("dt", {}, "STT"), el("dd", {}, names.stt),
    el("dt", {}, "TTS"), el("dd", {}, names.tts),
    el("dt", {}, "Memory"), el("dd", {}, `≈ ${Math.round(st.summary.memory_estimate_gb)} GB when running`),
    health ? el("dt", {}, "Containers") : null, health ? el("dd.small", {}, health) : null),
  el("div.row", { onclick: (e) => e.stopPropagation() }, cardButtons(st)));
}

async function loadStacks() {
  const data = await api("/api/stacks");
  stacksList = data.stacks;
  if (!stacksList.some((s) => s.id === stackId)) stackId = "default";
  const robots = stacksList.filter((s) => s.kind === "robot");
  fill($("#stacks"), stacksList.map(stackCard),
    robots.length ? null : el("div.panel.empty", {}, el("strong", {}, "No robot stacks yet"),
      el("p.small", {}, "Open a robot on the ", el("a", { href: "index.html" }, "Robots page"), " to start its voice stack.")));
  const m = data.memory;
  $("#memory").textContent = m.total_gb ? `memory ${m.available_gb} GB free of ${m.total_gb} GB` : "";
  renderBar();
}

async function stackAction(button, st, action) {
  const text = {
    start: `Start the voice stack of ${st.name} on port ${st.port}? The robot is reconnected to it.`,
    restart: `Restart the voice stack of ${st.name}${st.pending_changes ? " with its new building blocks" : ""}? Its conversation drops for about a minute; the robot is reconnected and its voice and language are adjusted if the new blocks need it.`,
    stop: `Stop the voice stack of ${st.name}? This frees about ${Math.round(st.summary.memory_estimate_gb)} GB; the robot cannot talk until it is started again.`,
    remove: `Remove the voice stack of ${st.name}? Its configuration is forgotten; opening the robot again creates a new stack from the default configuration.`,
  }[action];
  if (!(await confirmDialog(`${action[0].toUpperCase()}${action.slice(1)}`, el("p", {}, text)))) return;
  const path = `/api/stacks/${encodeURIComponent(st.id)}${action === "remove" ? "" : "/" + action}`;
  await runJob(busy(button, () => api(path, { method: action === "remove" ? "DELETE" : "POST" })));
}

function select(id) {
  stackId = id;
  history.replaceState(null, "", `?stack=${encodeURIComponent(id)}`);
  fill($("#stacks"), stacksList.map(stackCard));
  loadOverview().catch((err) => toast(err.message, "error"));
}

// ======================================================================= block editor
function badgesFor(block, slot) {
  const out = [];
  const running = overview.running_selection && current()?.status.state !== "stopped";
  if (!isDefault() && running && overview.running_selection[slot] === block.id) out.push(chip("Running", "ok", true));
  if (overview.configured[slot] === block.id) out.push(chip("Saved", "info"));
  if (overview.defaults[slot] === block.id) out.push(chip("Catalog default"));
  if (!block.runnable) out.push(chip(`Needs image rebuild (${block.requires_extra})`, "bad"));
  else if (block.verified) out.push(chip("Tested", "ok"));
  else out.push(chip("Not tested yet", "warn"));
  if (block.runnable && block.assets?.length) out.push(block.downloaded ? chip("Downloaded") : chip(`Downloads ${block.size_gb ?? "?"} GB`, "info"));
  return out;
}

function details(block) {
  const parts = [];
  if (Array.isArray(block.languages)) {
    const names = block.languages.length > 12 ? `${block.languages.length} languages` : block.languages.map((c) => languageName(c).replace(/ \(.*\)$/, "")).join(", ");
    parts.push(`Languages: ${names}`);
  } else if (block.languages) parts.push("Languages: multilingual");
  if (block.voices?.length) parts.push(`Voices: ${block.voices.join(", ")}`);
  if (block.vram_gb) parts.push(`Memory ≈ ${block.vram_gb} GB`);
  if (block.license) parts.push(`Licence: ${block.license}`);
  return parts.map((p) => el("div.small.muted", {}, p));
}

function renderSlots() {
  const box = $("#slots");
  fill(box);
  for (const [slot, meta] of Object.entries(overview.slots)) {
    const tiles = overview.blocks.filter((b) => b.slot === slot).map((block) => {
      const choose = () => { if (block.runnable) { selection[slot] = block.id; renderSlots(); } };
      return el(`div.tile${selection[slot] === block.id ? ".selected" : ""}${block.runnable ? "" : ".disabled"}`, {
        role: "radio", tabindex: block.runnable ? "0" : "-1", "aria-checked": String(selection[slot] === block.id),
        title: block.runnable ? "" : `This block needs the speech-to-speech extra “${block.requires_extra}” in the pipeline image.`,
        onclick: choose, onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); choose(); } },
      }, el("span.radio"), el("div.title", {}, block.name), el("div.badges", {}, badgesFor(block, slot)),
      el("div.desc", {}, block.description || ""), ...details(block));
    });
    box.append(el("div.panel.slot", {}, el("h2", {}, meta.title), el("p.muted.small", { style: "margin:0" }, meta.description), el("div.tiles", {}, tiles)));
  }
  renderBar();
}

const slotsOf = () => Object.keys(overview.slots);
const unsaved = () => slotsOf().filter((slot) => selection[slot] !== overview.configured[slot]);
const blockName = (id) => overview.blocks.find((b) => b.id === id)?.name ?? id;

function renderPending() {
  const st = current();
  const box = $("#pending");
  if (isDefault() || !st?.pending_changes) { fill(box); return; }
  const diff = slotsOf().filter((slot) => overview.running_selection?.[slot] !== overview.configured[slot]);
  fill(box, el("div.panel", { style: "border-color:#fcd34d;background:#fffbeb" },
    el("div.row.spread", {},
      el("div", {}, el("strong", {}, "Saved changes are not running yet: "),
        diff.map((slot) => `${overview.slots[slot].title}: ${blockName(overview.running_selection[slot])} → ${blockName(overview.configured[slot])}`).join(" · ")),
      el("button.primary", { onclick: (e) => stackAction(e.currentTarget, st, "restart") }, "↻ Restart to apply"))));
}

function renderBar() {
  if (!overview) return;
  const changed = unsaved();
  const st = current();
  const running = st && st.kind === "robot" && st.status.state !== "stopped";
  $("#save").disabled = jobRunning || changed.length === 0;
  $("#reset").disabled = changed.length === 0;
  $("#test-online").disabled = $("#test-offline").disabled = jobRunning;
  const restartBtn = $("#save-restart");
  restartBtn.style.display = isDefault() ? "none" : "";
  restartBtn.textContent = running ? "Save & restart" : "Save & start";
  restartBtn.disabled = jobRunning || (changed.length === 0 && !st?.pending_changes && running);
  $("#save").textContent = isDefault() ? "Save default configuration" : "Save";
  if (!changed.length) {
    $("#changes").textContent = isDefault()
      ? "No unsaved changes. New robot stacks start with this configuration."
      : `No unsaved changes to ${overview.stack.name}.`;
  } else {
    const needsDownload = changed.some((slot) => {
      const b = overview.blocks.find((x) => x.id === selection[slot]);
      return b && b.assets?.length && !b.downloaded;
    });
    fill($("#changes"), el("strong", {}, `${changed.length} unsaved change${changed.length > 1 ? "s" : ""}: `),
      changed.map((slot) => `${overview.slots[slot].title} → ${blockName(selection[slot])}`).join(" · "),
      needsDownload ? el("div.small", {}, "Some blocks are downloaded when the stack starts (needs internet).") : null);
  }
  renderPending();
}

async function loadOverview() {
  overview = await api(`/api/stacks/${sid()}`);
  selection = { ...overview.configured };
  const st = overview.stack;
  $("#editor-title").textContent = isDefault() ? "Building blocks · default configuration" : `Building blocks · ${st.name}`;
  $("#editor-sub").textContent = isDefault()
    ? "Not running. Every robot stack created from now on starts with these blocks; existing stacks keep their own."
    : `Robot ${st.robot_name || st.name} · port ${st.port} · Compose project ${st.project}. “Save” stores the blocks; they run after a restart.`;
  renderSlots();
}

// ======================================================================= actions
function confirmDialog(title, body) {
  $("#confirm-title").textContent = title;
  fill($("#confirm-text"), body);
  const dialog = $("#confirm");
  dialog.showModal();
  return new Promise((resolve) => {
    $("#confirm-yes").onclick = () => { dialog.close(); resolve(true); };
    $("#confirm-no").onclick = () => { dialog.close(); resolve(false); };
  });
}

async function runJob(promise) {
  let job;
  try { job = await promise; } catch (err) { toast(err.message, "error"); return; }
  if (!job) return;
  jobRunning = true;
  renderBar();
  $("#job-panel").style.display = "";
  $("#job-panel").scrollIntoView({ behavior: "smooth", block: "center" });
  const poller = setInterval(() => loadStacks().catch(() => {}), 5000);
  const state = await followJob($("#job"), job);
  clearInterval(poller);
  jobRunning = false;
  toast(state.status === "succeeded" ? `${job.title}: done` : `${job.title}: failed`, state.status === "succeeded" ? "ok" : "error");
  await loadStacks();
  await loadOverview();
}

async function save() {
  await api(`/api/stacks/${sid()}/config`, { method: "PUT", body: { selection } });
  await Promise.all([loadStacks(), loadOverview()]);
}

$("#save").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  await save();
  toast(isDefault() ? "Default configuration saved" : "Saved. Restart the stack to run the new blocks.", "ok");
}));
$("#save-restart").addEventListener("click", async () => {
  const st = current();
  const running = st.status.state !== "stopped";
  const changed = unsaved();
  const body = [
    changed.length ? el("ul", {}, changed.map((slot) => el("li", {}, `${overview.slots[slot].title}: ${blockName(overview.configured[slot])} → `, el("strong", {}, blockName(selection[slot]))))) : null,
    el("p.small.muted", {}, running
      ? `Only this robot's stack restarts (port ${st.port}). Its conversation drops for about a minute; the robot is reconnected and its voice and language are adjusted if needed. If the new blocks do not start, the running ones are restored.`
      : `The stack starts on port ${st.port} and the robot is connected to it.`),
  ];
  if (!(await confirmDialog(running ? `Save & restart ${st.name}?` : `Save & start ${st.name}?`, body))) return;
  try { if (changed.length) await save(); } catch (err) { toast(err.message, "error"); return; }
  runJob(api(`/api/stacks/${sid()}/${running ? "restart" : "start"}`, { method: "POST" }));
});
$("#reset").addEventListener("click", () => { selection = { ...overview.configured }; renderSlots(); });
$("#preview").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const { compose_override, file } = await api(`/api/stacks/${sid()}/preview`, { method: "POST", body: { selection } });
  $("#preview-title").textContent = file;
  $("#preview-text").textContent = compose_override;
  $("#preview-dialog").showModal();
}));
$("#preview-close").addEventListener("click", () => $("#preview-dialog").close());
$("#reload").addEventListener("click", (e) => busy(e.currentTarget, () => Promise.all([loadStacks(), loadOverview()])));
for (const [id, offline] of [["test-online", false], ["test-offline", true]]) {
  $(`#${id}`).addEventListener("click", async () => {
    if (unsaved().length) { toast("Save your changes first: the test uses the saved blocks.", "error"); return; }
    runJob(api(`/api/stacks/${sid()}/test`, { method: "POST", body: { offline } }));
  });
}

Promise.all([loadStacks(), loadOverview()]).catch((err) => toast(err.message, "error"));
setInterval(() => { if (!jobRunning) loadStacks().catch(() => {}); }, 15000);
