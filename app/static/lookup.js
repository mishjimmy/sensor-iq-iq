"use strict";
// Circuit lookup: type a circuit, see one circuit's live status on its own, cleanly.
// Read-only: only uses this service's /api/stream (same live snapshot as the dashboard).

const $ = (s) => document.querySelector(s);
let state = null;
let selected = null;  // circuit id ("1218") or "ip|slot" for panels with no Grist number

function el(tag, attrs = {}, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") n.className = v; else if (k === "text") n.textContent = v; else n.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c != null) n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return n;
}
const fmtA = (a) => (a >= 100 ? a.toFixed(0) : a.toFixed(1)) + " A";
const fmtW = (w) => (w >= 1000 ? (w / 1000).toFixed(2) + " kW" : Math.round(w) + " W");
const when = (ts) => new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return Math.round(s) + "s ago";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 172800) return Math.round(s / 3600) + " h ago";
  return Math.round(s / 86400) + " days ago";
}
const CIRCUIT_W = 2400, CONTINUOUS_W = 1800;
const STATUS = { on: "On", off: "Off", tripped: "Tripped", offline: "Offline", empty: "Empty" };

// every circuit in the snapshot, with its panel and Grist info
function entries() {
  if (!state) return [];
  const out = [];
  for (const p of state.panels) {
    if (!p.panel.enabled) continue;
    for (const c of p.circuits) {
      out.push({ c, p, i: (c.circuit && state.circuit_info[c.circuit]) || null,
        key: c.circuit || `${p.panel.ip}|${c.slot}` });
    }
  }
  return out;
}
const label = (e) => e.c.circuit || `${e.p.panel.name} slot ${e.c.slot}`;

// same rules as the dashboard filter: digits = circuit number prefix, otherwise text search
function search(q) {
  q = q.trim().toLowerCase();
  if (!q) return [];
  const all = entries().filter((e) => e.c.status !== "empty" && !e.c.pole_of);
  if (/^\d+$/.test(q)) return all.filter((e) => e.c.circuit ? e.c.circuit.startsWith(q) : String(e.c.slot) === q);
  return all.filter((e) => [e.c.circuit, e.p.panel.name, e.p.panel.room, e.i && e.i.rooms.join(" "),
    e.i && (e.i.anchors || []).join(" "), e.i && e.i.load_types].filter(Boolean).join(" ").toLowerCase().includes(q));
}

function setUrl() {
  const u = new URL(location.href);
  u.search = "";
  if (selected && !selected.includes("|")) u.searchParams.set("c", selected);
  else if (selected) { const [ip, slot] = selected.split("|"); u.searchParams.set("ip", ip); u.searchParams.set("slot", slot); }
  else if ($("#lq").value.trim()) u.searchParams.set("q", $("#lq").value.trim());
  history.replaceState(null, "", u);
}

function choose(key) {
  selected = key;
  const e = entries().find((x) => x.key === key);
  if (e && e.c.circuit) $("#lq").value = e.c.circuit;
  setUrl();
  render();
}

function onInput() {
  const q = $("#lq").value.trim();
  const hits = search(q);
  // an exact circuit number, or a single match, picks the circuit straight away
  const exact = hits.find((e) => e.c.circuit && e.c.circuit.toLowerCase() === q.toLowerCase());
  selected = exact ? exact.key : hits.length === 1 ? hits[0].key : null;
  setUrl();
  render();
}

function renderResults() {
  const q = $("#lq").value.trim();
  const box = $("#results");
  if (selected) return box.replaceChildren();
  if (!q) return box.replaceChildren(el("p", { class: "muted lookup-hint", text: "Type a circuit number to see its live status. Tip: clicking a circuit on the dashboard opens it here." }));
  if (!state) return box.replaceChildren(el("p", { class: "muted lookup-hint", text: "Loading…" }));
  const hits = search(q);
  if (!hits.length) return box.replaceChildren(el("p", { class: "lookup-hint", text: `No circuit matches "${q}".` }));
  const shown = hits.slice(0, 60);
  box.replaceChildren(
    el("p", { class: "muted lookup-hint", text: `${hits.length} matches${hits.length > shown.length ? `, showing ${shown.length}` : ""}. Keep typing or pick one:` }),
    el("div", { class: "lookup-results" }, shown.map((e) => {
      const b = el("button", { type: "button", class: "lookup-hit" },
        el("span", { class: "id", text: label(e) }),
        el("span", { class: "chip " + e.c.status, text: STATUS[e.c.status] || e.c.status }),
        el("span", { class: "muted", text: e.i && e.i.rooms.length ? e.i.rooms.join(", ") : e.p.panel.name }));
      b.addEventListener("click", () => choose(e.key));
      return b;
    })));
}

function row(name, ...value) { return [el("dt", { text: name }), el("dd", {}, ...value)]; }

function renderCard() {
  const card = $("#circuit");
  const e = selected && entries().find((x) => x.key === selected);
  if (!e) { card.hidden = true; return; }
  const { c, p, i } = e, pn = p.panel;
  const live = c.status === "on" || c.status === "off";
  const pct = Math.min(100, Math.round((c.power_w / CIRCUIT_W) * 100));
  const loadCls = c.power_w > CIRCUIT_W ? "over" : c.power_w > CONTINUOUS_W ? "warn" : "";

  const details = [];
  if (i && i.rooms.length) details.push(...row("Rooms", i.rooms.join(", ")));
  if (i && i.anchors && i.anchors.length) {
    details.push(...row("Anchor", i.anchors.map((a) => (state.anchor_names[a] ? `${a} (${state.anchor_names[a]})` : a)).join(", ")));
  }
  if (i && i.load_types) details.push(...row("Loads", i.load_types));
  if (i && i.fixture_count) details.push(...row("Fixtures", String(i.fixture_count)));
  if (i && i.est_w != null) {
    details.push(...row("Estimate", `${Math.round(i.est_w)} W`,
      c.status === "on" && i.est_w > 0 ? el("span", { class: "muted", text: ` · drawing ${Math.round((c.power_w / i.est_w) * 100)}% of it` }) : null));
  }
  if (c.changed_at) {
    details.push(...row("Last change", c.change_known ? `${when(c.changed_at)} (${ago(c.changed_at)})`
      : `before ${when(c.changed_at)} (unchanged since monitoring began)`));
  }
  details.push(...row("Panel", `${pn.name} · slot ${c.slot}`, el("span", { class: "muted", text: ` · ${pn.ip}` })));
  if (!p.online) details.push(...row("Panel status", `Unreachable, last seen ${p.last_ok ? when(p.last_ok) : "never"}`));
  if (c.pole_of) details.push(...row("Breaker", `Second pole of slot ${c.pole_of}`));
  else if (c.breaker_type && c.breaker_type !== "None") details.push(...row("Breaker", c.breaker_type));
  if (c.errors && c.errors.length) details.push(...row("Errors", c.errors.join(" · ")));

  card.replaceChildren(...[
    el("div", { class: "lookup-head" },
      el("div", { class: "lookup-id", text: label(e) }),
      el("div", { class: "lookup-status " + c.status, text: STATUS[c.status] || c.status })),
    live ? el("div", { class: "lookup-metrics" },
      el("div", {}, el("div", { class: "label", text: "Current" }), el("div", { class: "value", text: fmtA(c.current_a) })),
      el("div", {}, el("div", { class: "label", text: "Power" }), el("div", { class: "value", text: fmtW(c.power_w) })),
      el("div", {}, el("div", { class: "label", text: "Voltage" }), el("div", { class: "value", text: c.voltage ? `${Math.round(c.voltage)} V` : "—" })),
      el("div", { class: "load" }, el("div", { class: "label", text: `Load of ${CIRCUIT_W} W` }),
        el("div", { class: "meter " + loadCls }, el("span", { style: `width:${pct}%` })),
        el("div", { class: "muted small", text: `${Math.round((c.power_w / CIRCUIT_W) * 100)}%` }))) : null,
    el("dl", { class: "lookup-details" }, details),
    el("div", { class: "lookup-foot muted" }, `Live · updated ${ago(state.updated_at)}`)].filter(Boolean));
  card.className = "lookup-card " + c.status;
  card.hidden = false;
}

function render() { $("#lclear").hidden = !$("#lq").value; renderResults(); renderCard(); }

function connect() {
  const es = new EventSource("/api/stream");
  es.onmessage = (m) => {
    state = JSON.parse(m.data);
    $("#conn").replaceChildren(el("span", { class: "dot ok" }), "live");
    if (pendingParams) { applyParams(); pendingParams = false; }
    render();
  };
  es.onerror = () => $("#conn").replaceChildren(el("span", { class: "dot bad" }), "reconnecting…");
}

// /lookup?c=1218, /lookup?ip=10.64.41.205&slot=3, or /lookup?q=MYS-01
let pendingParams = true;
function applyParams() {
  const ps = new URLSearchParams(location.search);
  if (ps.get("c")) { $("#lq").value = ps.get("c"); onInput(); }
  else if (ps.get("ip") && ps.get("slot")) choose(`${ps.get("ip")}|${ps.get("slot")}`);
  else if (ps.get("q")) { $("#lq").value = ps.get("q"); onInput(); }
}

function clearSearch() { $("#lq").value = ""; onInput(); $("#lq").focus(); }

$("#lq").addEventListener("input", onInput);
$("#lq").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    const hits = search($("#lq").value);
    if (hits.length && !selected) choose(hits[0].key);
    $("#lq").select();  // ready to type the next circuit straight over this one
  }
  if (ev.key === "Escape") clearSearch();
});
$("#lclear").addEventListener("click", clearSearch);
$("#lq").addEventListener("focus", () => $("#lq").select());
setInterval(() => state && renderCard(), 5000);  // keep "updated x ago" honest between pushes
render();
connect();
