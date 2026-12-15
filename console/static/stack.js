import { api, el, fill, $, chip, toast, busy, markNav, followJob, languageName } from "./common.js";

markNav("stack");
let stackId = new URLSearchParams(location.search).get("stack") || "shared";
let stacksList = [];
let overview = null;
let selection = {};
let jobRunning = false;

const sid = () => encodeURIComponent(stackId);

// ======================================================================= stack cards
function stackCard(st) {
  const running = st.status.running;
  const names = st.summary.names;
  const selected = st.id === stackId;
  const services = st.status.services.filter((s) => s.service === "llama" || s.service === "pipeline");
  const health = services.map((s) => `${s.service}: ${s.health || s.state}`).join(" · ");
  return el("div.panel.robot-card", {
    style: selected ? "border-color: var(--brand); box-shadow: 0 0 0 3px #2563eb22" : "",
    onclick: () => select(st.id),
  },
  el("div.row.spread", {},
    el("div", {}, el("div.name", {}, st.name),
      el("div.muted.small", {}, st.kind === "shared" ? "Shared stack · manual setups" : `Robot stack · ${st.robot_host || ""}`)),
    running ? chip("running", "ok", true) : chip("stopped", "", true)),
  el("dl", {},
    el("dt", {}, "Endpoint"), el("dd", { class: "mono" }, `:${st.port}/v1/realtime`),
    el("dt", {}, "LLM"), el("dd", {}, names.llm),
    el("dt", {}, "STT"), el("dd", {}, names.stt),
    el("dt", {}, "TTS"), el("dd", {}, names.tts),
    el("dt", {}, "Memory"), el("dd", {}, `≈ ${Math.round(st.summary.memory_estimate_gb)} GB when running`),
    health ? el("dt", {}, "Containers") : null, health ? el("dd.small", {}, health) : null),
  el("div.row", { onclick: (e) => e.stopPropagation() },
    selected ? chip("editing below", "info") : el("button", { onclick: () => select(st.id) }, "Edit blocks"),
    running
      ? el("button", { onclick: (e) => stackAction(e.currentTarget, st, "stop") }, "■ Stop")
      : el("button", { onclick: (e) => stackAction(e.currentTarget, st, "start") }, "▶ Start"),
    st.kind === "shared" ? null : el("button.danger", { onclick: (e) => stackAction(e.currentTarget, st, "delete") }, "Delete")));
}

async function loadStacks() {
  const data = await api("/api/stacks");
  stacksList = data.stacks;
  if (!stacksList.some((s) => s.id === stackId)) stackId = "shared";
  fill($("#stacks"), stacksList.map(stackCard));
  const m = data.memory;
  $("#memory").textContent = m.total_gb ? `memory ${m.available_gb} GB free of ${m.total_gb} GB` : "";
}

async function stackAction(button, st, action) {
  const messages = {
    stop: `Stop ${st.name}? ${st.kind === "shared" ? "Robots configured by hand lose their voice." : "Its robot loses its voice until you start it again or press Start conversation."}`,
    start: `Start ${st.name} on port ${st.port}?`,
    delete: `Delete ${st.name}? Its containers are removed; the robot gets a fresh stack with the shared stack's blocks on its next Start conversation.`,
  };
  const title = `${action[0].toUpperCase()}${action.slice(1)} stack`;
  if (!(await confirmDialog(title, el("p", {}, messages[action])))) return;
  const path = `/api/stacks/${encodeURIComponent(st.id)}${action === "delete" ? "" : "/" + action}`;
  await runJob(busy(button, () => api(path, { method: action === "delete" ? "DELETE" : "POST" })));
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
  if (overview.applied[slot] === block.id) out.push(chip("In this stack", "ok", true));
  if (overview.defaults[slot] === block.id) out.push(chip("Default"));
  if (!block.runnable) out.push(chip(`Needs image rebuild (${block.requires_extra})`, "bad"));
  else if (block.verified) out.push(chip("Tested", "ok"));
  else out.push(chip("Not tested yet", "warn"));
  if (block.runnable && block.assets?.length) {
    out.push(block.downloaded ? chip("Downloaded") : chip(`Downloads ${block.size_gb ?? "?"} GB`, "info"));
  }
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
    const blocks = overview.blocks.filter((b) => b.slot === slot);
    const tiles = blocks.map((block) => {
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
  renderChanges();
}

function changedSlots() { return Object.keys(overview.slots).filter((slot) => selection[slot] !== overview.applied[slot]); }
function blockName(id) { return overview.blocks.find((b) => b.id === id)?.name ?? id; }

function renderChanges() {
  if (!overview) return;
  const changed = changedSlots();
  $("#apply").disabled = jobRunning || changed.length === 0;
  $("#reset").disabled = changed.length === 0;
  $("#revert").disabled = jobRunning || !overview.previous;
  $("#test-online").disabled = $("#test-offline").disabled = jobRunning;
  const name = overview.stack.name;
  if (!changed.length) {
    $("#changes").textContent = `No changes to ${name}.`;
    return;
  }
  const needsDownload = changed.some((slot) => {
    const b = overview.blocks.find((x) => x.id === selection[slot]);
    return b && b.assets?.length && !b.downloaded;
  });
  fill($("#changes"), el("strong", {}, `${name}: ${changed.length} change${changed.length > 1 ? "s" : ""} `),
    changed.map((slot) => `${overview.slots[slot].title} → ${blockName(selection[slot])}`).join(" · "),
    needsDownload ? el("div.small", {}, "Some blocks are downloaded first (needs internet).") : null);
}

async function loadOverview() {
  overview = await api(`/api/stacks/${sid()}`);
  selection = { ...overview.applied };
  const st = overview.stack;
  $("#editor-title").textContent = `Building blocks · ${st.name}`;
  $("#editor-sub").textContent = st.kind === "shared"
    ? `Shared stack, port ${st.port}. New robot stacks start with these blocks.`
    : `Stack of robot ${st.robot_name || st.name}, port ${st.port}, Compose project ${st.project}.`;
  renderSlots();
}

// ======================================================================= jobs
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
  renderChanges();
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

function confirmApply() {
  const changed = changedSlots();
  return confirmDialog(`Apply to ${overview.stack.name}?`, [
    el("ul", {}, changed.map((slot) => el("li", {}, `${overview.slots[slot].title}: ${blockName(overview.applied[slot])} → `, el("strong", {}, blockName(selection[slot]))))),
    el("p.small.muted", {}, `Only this stack's llama and pipeline containers restart (port ${overview.stack.port}); other robots keep talking. `,
      "Its robot's conversation drops for about a minute and reconnects by itself. If the new blocks do not start, the previous configuration is restored."),
  ]);
}

$("#apply").addEventListener("click", async () => {
  if (await confirmApply()) runJob(api(`/api/stacks/${sid()}/apply`, { method: "POST", body: { selection } }));
});
$("#reset").addEventListener("click", () => { selection = { ...overview.applied }; renderSlots(); });
$("#revert").addEventListener("click", async () => {
  if (!overview.previous) return;
  selection = { ...overview.previous };
  renderSlots();
  if (await confirmApply()) runJob(api(`/api/stacks/${sid()}/apply`, { method: "POST", body: { selection } }));
});
$("#preview").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const { compose_override, file } = await api(`/api/stacks/${sid()}/preview`, { method: "POST", body: { selection } });
  $("#preview-title").textContent = file;
  $("#preview-text").textContent = compose_override;
  $("#preview-dialog").showModal();
}));
$("#preview-close").addEventListener("click", () => $("#preview-dialog").close());
$("#reload").addEventListener("click", (e) => busy(e.currentTarget, () => Promise.all([loadStacks(), loadOverview()])));
for (const [id, offline] of [["test-online", false], ["test-offline", true]]) {
  $(`#${id}`).addEventListener("click", () => runJob(api(`/api/stacks/${sid()}/test`, { method: "POST", body: { offline } })));
}

Promise.all([loadStacks(), loadOverview()]).catch((err) => toast(err.message, "error"));
setInterval(() => { if (!jobRunning) loadStacks().catch(() => {}); }, 15000);
