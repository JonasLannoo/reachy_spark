import { api, el, $, chip, toast, timeAgo, busy, markNav, ROBOT_SVG, languageName } from "./common.js";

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
  list.replaceChildren();
  $("#last-refresh").textContent = `Last refresh: ${timeAgo(data.last_refresh)}`;
  $("#mdns-warning").replaceChildren(data.mdns_error ? el("div.panel", {}, chip("mDNS problem", "warn"), " ", data.mdns_error) : "");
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
  const s = info.stack;
  $("#spark-info").replaceChildren(
    el("div", {}, el("strong", {}, "Voice endpoint"), ...urls),
    el("hr"),
    el("dl.kv", {},
      el("dt", {}, "Language model"), el("dd", {}, s.names.llm),
      el("dt", {}, "Speech-to-text"), el("dd", {}, s.names.stt),
      el("dt", {}, "Text-to-speech"), el("dd", {}, s.names.tts),
      el("dt", {}, "Turn-taking"), el("dd", {}, s.names.turn),
      el("dt", {}, "Voices"), el("dd", {}, s.voices.length ? s.voices.join(", ") : "one voice per language"),
      el("dt", {}, "Languages"), el("dd", {}, s.languages.map(languageName).join(", ") || "–"),
    ),
    el("p", {}, el("a", { href: "stack.html" }, "Change the building blocks →")),
  );
}

load().then(refresh);
loadInfo().catch((err) => toast(err.message, "error"));
