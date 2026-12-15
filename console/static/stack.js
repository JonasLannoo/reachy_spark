import { api, el, $, chip, toast, busy, markNav, followJob, languageName } from "./common.js";

markNav("stack");
let overview = null;
let selection = {};

function badgesFor(block, slot) {
  const out = [];
  if (overview.applied[slot] === block.id) out.push(chip("Running now", "ok", true));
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
  if (block.vram_gb) parts.push(`GPU memory ≈ ${block.vram_gb} GB`);
  if (block.license) parts.push(`Licence: ${block.license}`);
  return parts.map((p) => el("div.small.muted", {}, p));
}

function render() {
  const box = $("#slots");
  box.replaceChildren();
  for (const [slot, meta] of Object.entries(overview.slots)) {
    const blocks = overview.blocks.filter((b) => b.slot === slot);
    const tiles = blocks.map((block) => {
      const tile = el(`div.tile${selection[slot] === block.id ? ".selected" : ""}${block.runnable ? "" : ".disabled"}`, {
        role: "radio", tabindex: block.runnable ? "0" : "-1", "aria-checked": String(selection[slot] === block.id),
        title: block.runnable ? "" : `This block needs the speech-to-speech extra “${block.requires_extra}” in the pipeline image.`,
        onclick: () => { if (block.runnable) { selection[slot] = block.id; render(); } },
        onkeydown: (e) => { if ((e.key === "Enter" || e.key === " ") && block.runnable) { e.preventDefault(); selection[slot] = block.id; render(); } },
      }, el("span.radio"), el("div.title", {}, block.name), el("div.badges", {}, badgesFor(block, slot)),
      el("div.desc", {}, block.description || ""), ...details(block));
      return tile;
    });
    box.append(el("div.panel.slot", {}, el("h2", {}, meta.title), el("p.muted.small", { style: "margin:0" }, meta.description), el("div.tiles", {}, tiles)));
  }
  renderChanges();
}

function changedSlots() {
  return Object.keys(overview.slots).filter((slot) => selection[slot] !== overview.applied[slot]);
}

function blockName(id) { return overview.blocks.find((b) => b.id === id)?.name ?? id; }

function renderChanges() {
  const changed = changedSlots();
  $("#apply").disabled = changed.length === 0;
  $("#reset").disabled = changed.length === 0;
  $("#revert").disabled = !overview.previous;
  if (!changed.length) {
    $("#changes").textContent = "No changes. The stack runs the selection shown as “Running now”.";
    return;
  }
  const needsDownload = changed.some((slot) => {
    const b = overview.blocks.find((x) => x.id === selection[slot]);
    return b && b.assets?.length && !b.downloaded;
  });
  $("#changes").replaceChildren(el("strong", {}, `${changed.length} change${changed.length > 1 ? "s" : ""}: `),
    changed.map((slot) => `${overview.slots[slot].title} → ${blockName(selection[slot])}`).join(" · "),
    needsDownload ? el("div.small", {}, "Some blocks will be downloaded first (needs internet).") : "");
}

async function load() {
  overview = await api("/api/stack");
  selection = { ...overview.applied };
  render();
}

async function loadStatus() {
  const s = await api("/api/stack/status");
  const rows = s.services.map((svc) => el("tr", {},
    el("td", {}, el("strong", {}, svc.service)),
    el("td", {}, svc.state === "running" ? chip(svc.health ? `running · ${svc.health}` : "running", svc.health === "unhealthy" ? "bad" : "ok", true) : chip(svc.state || "–", "bad", true)),
    el("td.small.muted", {}, svc.status || "")));
  $("#services").replaceChildren(el("tr", {}, el("th", {}, "Service"), el("th", {}, "State"), el("th", {}, "")), ...rows);
  if (s.compose_error) $("#services").append(el("tr", {}, el("td", { colspan: "3" }, chip("docker compose error", "bad"), " ", s.compose_error)));
  $("#endpoint-state").replaceChildren(s.endpoint_ok ? chip(`Voice endpoint answering on port ${s.voice_port}`, "ok", true)
    : chip(`Voice endpoint not answering on port ${s.voice_port}`, "bad", true));
  $("#endpoint").textContent = `voice endpoint :${s.voice_port}`;
}

function confirmApply() {
  const changed = changedSlots();
  $("#confirm-text").replaceChildren(
    el("ul", {}, changed.map((slot) => el("li", {}, `${overview.slots[slot].title}: ${blockName(overview.applied[slot])} → `, el("strong", {}, blockName(selection[slot]))))),
    el("p.small.muted", {}, "The llama and pipeline containers restart. A conversation in progress drops for about a minute and the robot app reconnects by itself. If the new blocks do not start, the previous configuration is restored automatically."));
  const dialog = $("#confirm");
  dialog.showModal();
  return new Promise((resolve) => {
    $("#confirm-yes").onclick = () => { dialog.close(); resolve(true); };
    $("#confirm-no").onclick = () => { dialog.close(); resolve(false); };
  });
}

async function runJob(promise) {
  const job = await promise;
  $("#job-panel").style.display = "";
  $("#job-panel").scrollIntoView({ behavior: "smooth" });
  const state = await followJob($("#job"), job);
  toast(state.status === "succeeded" ? `${job.title}: done` : `${job.title}: failed`, state.status === "succeeded" ? "ok" : "error");
  await Promise.all([load(), loadStatus()]);
}

async function apply(sel) {
  for (const id of ["apply", "revert", "test-online", "test-offline"]) $(`#${id}`).disabled = true;
  try { await runJob(api("/api/stack/apply", { method: "POST", body: { selection: sel } })); }
  catch (err) { toast(err.message, "error"); }
  finally { $("#test-online").disabled = $("#test-offline").disabled = false; renderChanges(); }
}

$("#apply").addEventListener("click", async () => { if (await confirmApply()) apply(selection); });
$("#reset").addEventListener("click", () => { selection = { ...overview.applied }; render(); });
$("#revert").addEventListener("click", async () => {
  if (!overview.previous) return;
  selection = { ...overview.previous };
  render();
  if (await confirmApply()) apply(selection);
});
$("#preview").addEventListener("click", (e) => busy(e.currentTarget, async () => {
  const { compose_override } = await api("/api/stack/preview", { method: "POST", body: { selection } });
  $("#preview-text").textContent = compose_override;
  $("#preview-dialog").showModal();
}));
$("#preview-close").addEventListener("click", () => $("#preview-dialog").close());
$("#status-reload").addEventListener("click", (e) => busy(e.currentTarget, loadStatus));
for (const [id, offline] of [["test-online", false], ["test-offline", true]]) {
  const button = $(`#${id}`);
  button.addEventListener("click", async () => {
    button.disabled = true;
    try { await runJob(api("/api/stack/test", { method: "POST", body: { offline } })); }
    catch (err) { toast(err.message, "error"); }
    finally { button.disabled = false; }
  });
}

load().catch((err) => toast(err.message, "error"));
loadStatus().catch((err) => toast(err.message, "error"));
setInterval(() => loadStatus().catch(() => {}), 10000);
