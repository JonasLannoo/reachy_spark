import { api, el, fill, $, chip, toast, timeAgo, busy, markNav, ROBOT_SVG, languageName } from "./common.js";

markNav("robots");
const list = $("#robots");

function robotCard(robot) {
  const online = robot.online === true;
  const status = robot.online === null || robot.online === undefined
    ? chip("Not checked yet")
    : online ? chip("Online", "ok", true) : chip("Not reachable", "bad", true);
  const app = robot.app?.name
    ? `${robot.app.name.replaceAll("_", " ")} (${robot.app.state})`
    : online ? "no app running" : "–";
  const open = () => { location.href = `robot.html?id=${encodeURIComponent(robot.id)}`; };
  const card = el("div.panel.robot-card", { onclick: open, tabindex: "0", onkeydown: (e) => e.key === "Enter" && open() },
    el("div.head", { html: ROBOT_SVG },),
    el("dl", {},
      el("dt", {}, "Address"), el("dd", { class: "mono" }, `${robot.host}:${robot.port}`),
      el("dt", {}, "Model"), el("dd", {}, robot.model || (robot.wireless ? "Reachy Mini Wireless" : "–")),
      el("dt", {}, "Software"), el("dd", {}, robot.version || "–"),
      el("dt", {}, "Daemon"), el("dd", {}, robot.daemon_state || "–"),
      el("dt", {}, "App"), el("dd", {}, app),
      el("dt", {}, "Found by"), el("dd", {}, robot.source === "manual" ? "address you added" : "network announcement (mDNS)"),
    ),
    robot.error ? el("div.small.muted", {}, robot.error) : null,
    el("div.row.spread", {},
      robot.source === "manual"
        ? el("button.ghost", { onclick: async (e) => { e.stopPropagation(); await api(`/api/robots/${encodeURIComponent(robot.id)}`, { method: "DELETE" }); load(); } }, "Remove")
        : el("span"),
      el("button.primary", { onclick: (e) => { e.stopPropagation(); open(); } }, "Open →")),
  );
  const head = card.querySelector(".head");
  head.append(el("div", {}, el("div.name", {}, robot.name || robot.host), status,
    robot.simulation ? chip("simulation", "warn") : null));
  return card;
}

function render(data) {
  fill(list, );
  $("#last-refresh").textContent = `Last refresh: ${timeAgo(data.last_refresh)}`;
  fill($("#mdns-warning"), data.mdns_error ? el("div.panel", {}, chip("mDNS problem", "warn"), " ", data.mdns_error) : "");
  if (!data.robots.length) {
    list.append(el("div.panel.empty", {},
      el("div", { html: ROBOT_SVG }),
      el("h2", {}, "No robots found yet"),
      el("p", {}, "Switch the robot on, make sure it is on the same network as the Spark, then press Refresh. ",
        "If it still does not appear, add it by address below.")));
    return;
  }
  for (const robot of data.robots) list.append(robotCard(robot));
}

async function load() {
  render(await api("/api/robots"));
}

async function refresh() {
  await busy($("#refresh"), async () => render(await api("/api/robots/refresh", { method: "POST" })));
}

$("#refresh").addEventListener("click", refresh);
$("#add-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  await busy(button, async () => {
    const robot = await api("/api/robots", { method: "POST", body: { host: $("#add-host").value.trim(), port: Number($("#add-port").value) } });
    toast(robot.online ? `Added ${robot.name}` : `Added ${robot.host}, but it does not answer yet`, robot.online ? "ok" : "");
    $("#add-host").value = "";
    await load();
  });
});

async function loadInfo() {
  const info = await api("/api/info");
  const urls = info.spark_addresses.map((a) => el("div", {}, el("code", {}, `ws://${a.address}:${info.voice_port}/v1/realtime`), el("span.muted", {}, `  ${a.interface}`)));
  $("#endpoint").textContent = info.spark_addresses[0] ? `voice endpoint ${info.spark_addresses[0].address}:${info.voice_port}` : "";
  const { stacks, memory } = await api("/api/stacks");
  fill($("#spark-info"),
    el("div", {}, el("strong", {}, "Shared voice endpoint (manual setups)"), ...urls),
    el("hr"),
    el("strong", {}, "Voice stacks"),
    el("p.muted.small", { style: "margin:4px 0 8px" }, "Every robot gets its own stack on its first Start conversation."),
    el("dl.kv", {}, stacks.flatMap((st) => [
      el("dt", {}, `${st.name} · :${st.port}`),
      el("dd", {}, st.status.running ? chip("running", "ok", true) : chip("stopped", "", true), " ",
        [st.summary.names.llm, st.summary.names.tts].join(" · ")),
    ])),
    el("p.small.muted", {}, `Memory: ${memory.available_gb} GB free of ${memory.total_gb} GB`),
    el("p", {}, el("a", { href: "stack.html" }, "Manage stacks and building blocks →")),
  );
}

load().then(refresh);
loadInfo().catch((err) => toast(err.message, "error"));
