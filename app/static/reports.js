"use strict";
// Reports page: pick a timeframe, preview the PDF on the page or download it.
// Times in the PDF use this browser's time zone. Only downloads are logged by the server, and
// "Since last report" runs from the last download of that same report (shared by everyone).

const $ = (s) => document.querySelector(s);
const TIMEFRAMES = [["last", "Since last report"], ["1", "Last hour"], ["6", "Last 6 hours"], ["12", "Last 12 hours"],
  ["24", "Last 24 hours"], ["48", "Last 2 days"], ["72", "Last 3 days"], ["168", "Last 7 days"], ["720", "Last 30 days"]];

let tz = "";
try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch {}
let saved = "24";
try { saved = localStorage.getItem("siq.reportHours") || "24"; } catch {}
let last = {};      // report kind -> last download time (s)
let previewCard = null;

function ago(ts) {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 90) return "just now";
  if (s < 5400) return Math.round(s / 60) + " min ago";
  if (s < 172800) return Math.round(s / 3600) + " h ago";
  return Math.round(s / 86400) + " days ago";
}
const when = (ts) => new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

function reportUrl(card, inline) {
  const params = new URLSearchParams();
  if (tz) params.set("tz", tz);
  const sel = card.querySelector("select.hours");
  if (sel) {
    if (sel.value === "last") params.set("since", "last");
    else params.set("hours", sel.value);
  }
  if (inline) params.set("inline", "1");
  params.set("_", Date.now());  // unique URL per request, so no cache (browser or Cloudflare) can replay an old report
  return `/api/${card.dataset.kind}.pdf?${params}`;
}

// card footnote + the "Since last report" option label, from the server's download log
function renderLast() {
  document.querySelectorAll(".report-card").forEach((card) => {
    const ts = last[card.dataset.kind];
    card.querySelector(".last-report").textContent = ts ? `Last downloaded ${when(ts)} (${ago(ts)})` : "Not downloaded yet";
    const opt = card.querySelector('select.hours option[value="last"]');
    if (opt) opt.textContent = ts ? `Since last report (${ago(ts)})` : "Since last report (none yet: last 24 hours)";
  });
}
async function loadLast() {
  try {
    const r = await fetch("/api/reports/last", { cache: "no-store" });
    if (r.ok) { last = await r.json(); renderLast(); }
  } catch {}
}

function preview(card) {
  previewCard = card;
  $("#preview-title").textContent = card.dataset.title + " preview";
  $("#preview-frame").src = reportUrl(card, true);
  $("#preview").hidden = false;
  $("#preview").scrollIntoView({ behavior: "smooth", block: "start" });
}
function download(card) {
  // the server names the file (e.g. SHLPanelChanges_20261124_1434.pdf) via Content-Disposition
  location.href = reportUrl(card, false);
  setTimeout(loadLast, 1500);  // pick up this download as the new "last report"
}

document.querySelectorAll("select.hours").forEach((sel) => {
  for (const [v, label] of TIMEFRAMES) sel.append(new Option(label, v, false, v === saved));
  sel.addEventListener("change", () => {
    try { localStorage.setItem("siq.reportHours", sel.value); } catch {}
    const card = sel.closest(".report-card");
    if (previewCard === card && !$("#preview").hidden) preview(card);  // keep an open preview in step
  });
});
document.querySelectorAll(".report-card [data-action]").forEach((btn) => btn.addEventListener("click", () => {
  const card = btn.closest(".report-card");
  (btn.dataset.action === "preview" ? preview : download)(card);
}));
$("#preview-download").addEventListener("click", () => previewCard && download(previewCard));
$("#preview-close").addEventListener("click", () => { $("#preview").hidden = true; $("#preview-frame").removeAttribute("src"); previewCard = null; });

loadLast();
setInterval(renderLast, 60000);  // keep the "x h ago" wording current
