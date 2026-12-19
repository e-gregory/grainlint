// Boot: the analyzer worker, the two views and the tabs between them.
import { initQuery } from "./query.js";
import { initLineage } from "./lineage.js";

const $ = (id) => document.getElementById(id);

// ------------------------------------------------------------------ analyzer
/** Talks to worker.js. `analyze` resolves with the newest result only: stale ones resolve to null. */
class Engine extends EventTarget {
  constructor() {
    super();
    this.state = "loading";
    this.text = "Starting analyzer";
    this.pending = new Map();
    this.seq = 0;
    this.latest = new Map();
    this.worker = new Worker(new URL("./worker.js", import.meta.url));
    this.worker.onmessage = (ev) => this.onMessage(ev.data);
    this.worker.onerror = (ev) => this.setState("error", `Analyzer failed to start: ${ev.message || "worker error"}`);
  }

  setState(state, text) {
    this.state = state;
    this.text = text;
    this.dispatchEvent(new Event("state"));
  }

  onMessage(m) {
    if (m.type === "progress") this.setState("loading", m.text);
    else if (m.type === "ready") this.setState("ready", `${m.version} · ready in ${m.seconds.toFixed(1)} s`);
    else if (m.type === "fatal") this.setState("error", `Analyzer failed to start: ${m.error}`);
    else if (this.pending.has(m.id)) {
      const { resolve, reject, channel } = this.pending.get(m.id);
      this.pending.delete(m.id);
      if (this.latest.get(channel) !== m.id) resolve(null);
      else if (m.error) reject(new Error(m.error));
      else resolve(m.result);
    }
  }

  analyze(request, channel = "main") {
    const id = ++this.seq;
    this.latest.set(channel, id);
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject, channel });
      this.worker.postMessage({ id, type: "analyze", request });
    });
  }
}

const engine = new Engine();
engine.addEventListener("state", () => {
  $("engine-status").dataset.state = engine.state;
  $("engine-text").textContent = engine.text;
});

// ---------------------------------------------------------------------- data
export async function loadJSON(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`${url}: ${res.status}`);
  const bytes = new Uint8Array(await res.arrayBuffer());
  let text;
  if (bytes[0] === 0x1f && bytes[1] === 0x8b) {
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
    text = await new Response(stream).text();
  } else {
    text = new TextDecoder().decode(bytes);
  }
  return JSON.parse(text);
}

// --------------------------------------------------------------------- theme
export function isDark() {
  const t = document.documentElement.dataset.theme;
  if (t === "dark") return true;
  if (t === "light") return false;
  return matchMedia("(prefers-color-scheme: dark)").matches;
}
export function onThemeChange(fn) {
  new MutationObserver(fn).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", fn);
}
export function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}

// ---------------------------------------------------------------------- tabs
const VIEWS = ["query", "lineage"];
let query = null;
let lineage = null;

function show(view) {
  for (const v of VIEWS) {
    $(`view-${v}`).hidden = v !== view;
    $(`tab-${v}`).setAttribute("aria-selected", String(v === view));
  }
  if (view === "lineage") lineage.shown();
  else if (query) query.shown();
}

function route() {
  const h = location.hash.replace("#", "");
  show(VIEWS.includes(h) ? h : "query");
}

/** Lineage view -> editor: load a model's SQL with the grains of its upstream models as the catalog. */
function openInEditor(model) {
  query.openModel(model);
  if (location.hash !== "#query") location.hash = "#query";
  else show("query");
}

async function start(saved) {
  saved = saved || {};
  lineage = initLineage({ loadJSON, openInEditor, saved });
  addEventListener("hashchange", route);
  route();
  query = await initQuery({ engine, loadJSON, isDark, onThemeChange, cssVar, saved });
  route();
  window.claude?.hot?.snapshot?.(() => ({ ...query.snapshot(), ...lineage.snapshot() }));
  window.grainlint = { engine, query, lineage }; // for the browser tests and the console
}

if (window.claude?.hot?.ready) window.claude.hot.ready(start);
else start(window.claude?.hot?.data ?? {});
