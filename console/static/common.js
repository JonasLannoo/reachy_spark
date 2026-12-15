// Shared helpers for the console pages (no external dependencies).

export async function api(path, { method = "GET", body, signal } = {}) {
  const opts = { method, headers: {}, signal };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(path, opts);
  const text = await resp.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!resp.ok) {
    const detail = data && typeof data === "object" ? (data.detail ?? JSON.stringify(data)) : data;
    const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

// el("div.panel", {onclick}, child, "text", ...)
export function el(spec, attrs = {}, ...children) {
  const [tag, ...classes] = spec.split(".");
  const node = document.createElement(tag || "div");
  if (classes.length) node.className = classes.join(" ");
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
    else if (key === "html") node.innerHTML = value;
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

// replaceChildren that skips null/undefined/false (the DOM would print them as text).
export function fill(node, ...children) {
  node.replaceChildren(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

export function $(selector, root = document) { return root.querySelector(selector); }
export function $all(selector, root = document) { return [...root.querySelectorAll(selector)]; }

export function toast(message, kind = "") {
  let box = document.getElementById("toasts");
  if (!box) { box = el("div", { id: "toasts" }); document.body.append(box); }
  const node = el(`div.toast${kind ? "." + kind : ""}`, {}, message);
  box.append(node);
  setTimeout(() => node.remove(), kind === "error" ? 7000 : 3500);
}

export function chip(text, kind = "", led = false) {
  return el(`span.chip${kind ? "." + kind : ""}`, {}, led ? el("span.led") : null, text);
}

const languageNames = (() => {
  try { return new Intl.DisplayNames(["en"], { type: "language" }); } catch { return null; }
})();
export function languageName(code) {
  if (!code || code === "auto") return "Automatic (follow the speaker)";
  try { return `${languageNames?.of(code) ?? code} (${code})`; } catch { return code; }
}

export function timeAgo(epochSeconds) {
  if (!epochSeconds) return "never";
  const s = Math.max(0, Math.round(Date.now() / 1000 - epochSeconds));
  if (s < 5) return "just now";
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return new Date(epochSeconds * 1000).toLocaleString();
}

// Run a button's async action with a spinner and error toast.
export async function busy(button, action) {
  const original = button.innerHTML;
  button.disabled = true;
  button.innerHTML = "";
  button.append(el("span.spinner"), " ", original.replace(/<[^>]+>/g, ""));
  try {
    return await action();
  } catch (err) {
    toast(err.message || String(err), "error");
    return undefined;
  } finally {
    button.disabled = false;
    button.innerHTML = original;
  }
}

// Poll a background job and render its steps + log into `container`.
export function followJob(container, job, { onDone } = {}) {
  container.innerHTML = "";
  const title = el("h3", {}, job.title);
  const status = el("span");
  const steps = el("ul.steps");
  const log = el("pre.log");
  const details = el("details.log", {}, el("summary", {}, "Show technical log"), log);
  container.append(el("div.row.spread", {}, title, status), steps, details);
  let since = 0;
  const icons = { running: "", done: "✓", failed: "✕", warning: "!" };

  function render(state) {
    fill(status, 
      state.status === "running" ? chip("Running", "info") :
      state.status === "succeeded" ? chip("Done", "ok") : chip("Failed", "bad"));
    fill(steps, ...state.steps.map((s) => el(`li.${s.state}`, {},
      el("span.icon", {}, s.state === "running" ? el("span.spinner") : icons[s.state] ?? ""),
      el("div", {}, s.text, s.detail ? el("div.detail", {}, s.detail) : null))));
    if (state.error) steps.append(el("li.failed", {}, el("span.icon", {}, "✕"), el("div", {}, el("strong", {}, state.error))));
    if (state.log.length) {
      const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
      log.textContent += state.log.join("\n") + "\n";
      if (atBottom) log.scrollTop = log.scrollHeight;
    }
    since = state.log_length;
  }

  render({ ...job, log: job.log || [] });
  return new Promise((resolve) => {
    const tick = async () => {
      try {
        const state = await api(`/api/jobs/${job.id}?since=${since}`);
        render(state);
        if (state.status !== "running") {
          if (state.status === "failed") details.open = true;
          onDone?.(state);
          resolve(state);
          return;
        }
      } catch (err) { /* console restarting? keep polling */ }
      setTimeout(tick, 1000);
    };
    setTimeout(tick, 700);
  });
}

export function markNav(page) {
  for (const a of document.querySelectorAll("header.top nav a")) {
    a.classList.toggle("active", a.dataset.page === page);
  }
}

export const ROBOT_SVG = `<svg class="robot-icon" viewBox="0 0 64 64" aria-hidden="true">
  <path d="M22 14 C 19 9, 15 8, 16 3" stroke="#475569" stroke-width="2.4" fill="none" stroke-linecap="round"/>
  <path d="M42 14 C 45 9, 49 8, 48 3" stroke="#475569" stroke-width="2.4" fill="none" stroke-linecap="round"/>
  <rect x="8" y="13" width="48" height="31" rx="15.5" fill="#fff" stroke="#cbd5e1" stroke-width="2"/>
  <rect x="13" y="18" width="38" height="21" rx="10.5" fill="#1e293b"/>
  <circle cx="24" cy="28.5" r="7" fill="#0b1220" stroke="#e2e8f0" stroke-width="2"/>
  <circle cx="40" cy="28.5" r="7" fill="#0b1220" stroke="#e2e8f0" stroke-width="2"/>
  <circle cx="22" cy="26.5" r="1.6" fill="#fff"/><circle cx="38" cy="26.5" r="1.6" fill="#fff"/>
  <path d="M20 60 L24 46 L40 46 L44 60 Z" fill="#fff" stroke="#cbd5e1" stroke-width="2"/>
</svg>`;
