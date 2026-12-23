// The dbt lineage view: the neighbourhood of one model, drawn left to right with dagre.
// Every node carries its grain; every edge is coloured by the worst join the downstream
// model applies to that upstream (fan-out red, unknown amber, safe green).
/* global dagre */
import { keyChips, basisText } from "./query.js";

const $ = (id) => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";
const MAX_NODES = 80;
const LIST_LIMIT = 150;

const EDGE = {
  many_to_many: ["fan", "N:M", "many-to-many fan-out"],
  cross: ["fan", "×", "cross join"],
  one_to_many: ["fan", "1:N", "one-to-many fan-out"],
  unknown: ["unk", "?", "unknown granularity"],
  range: ["other", "", "range join"],
  explode: ["other", "", "explode"],
  one_to_one: ["safe", "", "one-to-one"],
  many_to_one: ["safe", "", "many-to-one"],
  semi: ["safe", "", "semi join"],
  anti: ["safe", "", "anti join"],
  from: ["from", "", "read without a join"],
};
const FILTERS = {
  all: () => true,
  double: (n) => n.double,
  fanout: (n) => n.fanout,
  unknown: (n) => n.unknown,
  misdeclared: (n) => n.misdeclared,
  redundant: (n) => n.tests && n.tests.proven,
  nograin: (n) => n.origin === "unknown" && n.type !== "source" && n.type !== "seed",
};
const COUNT = { double: (n) => n.double, fanout: (n) => n.fanout, unknown: (n) => n.unknown, misdeclared: (n) => n.misdeclared, redundant: (n) => n.tests.proven };

function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}
function s(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "text") node.textContent = v;
    else if (v != null) node.setAttribute(k, v);
  }
  for (const c of children) if (c != null) node.append(c);
  return node;
}
const fmt = (n) => Number(n).toLocaleString("en-US");

export function initLineage({ loadJSON, openInEditor, saved }) {
  const dataURL = (path) => new URL(`../data/${path}`, import.meta.url).href;
  const st = {
    index: null, name: null, project: null, graph: null, up: [], down: [], shards: new Map(), catalog: null,
    focus: null, selected: null, view: { x: 0, y: 0, k: 1 }, layout: null, started: false, token: 0,
  };
  const svg = $("graph");
  const root = $("graph-root");

  const file = (name) => dataURL(`${st.name}/${name}${st.project.compressed ? ".json.gz" : ".json"}`);

  async function start() {
    if (st.started) return;
    st.started = true;
    try {
      st.index = await loadJSON(dataURL("index.json"));
    } catch (e) {
      $("graph-note").textContent = `Could not load the lineage data: ${e.message}`;
      return;
    }
    const names = Object.keys(st.index.projects);
    $("project").replaceChildren(...names.map((n) => h("option", { value: n, text: st.index.projects[n].title })));
    const wanted = saved && names.includes(saved.project) ? saved.project : names.includes("gitlab") ? "gitlab" : names[0];
    $("project").value = wanted;
    await loadProject(wanted, saved && saved.project === wanted ? saved.focus : null);
  }

  async function loadProject(name, focusName) {
    st.name = name;
    st.project = st.index.projects[name];
    st.shards = new Map();
    st.catalog = null;
    $("graph-note").textContent = `Loading ${st.project.title}`;
    root.replaceChildren();
    const g = (st.graph = await loadJSON(file("graph")));
    st.up = g.nodes.map(() => []);
    st.down = g.nodes.map(() => []);
    g.edges.forEach((e, i) => {
      st.down[e[0]].push(i);
      st.up[e[1]].push(i);
    });
    g.byName = new Map(g.nodes.map((n, i) => [n.name, i]));
    const sum = g.summary;
    const src = st.project.source ? ` Source: ${st.project.source}${st.project.license ? ` (${st.project.license} licence)` : ""}.` : "";
    $("project-source").textContent =
      `${st.project.title}: ${fmt(sum.models)} models, grain known for ${fmt(sum.grain_known)} (${fmt(sum.grain_inferred)} proven from SQL alone). ` +
      `${fmt(sum.unique_tests_proven)} of ${fmt(sum.unique_tests)} unique tests are already proven by static analysis.${src}`;
    $("model-search").value = "";
    $("model-filter").value = name === "gitlab" ? "double" : "all";
    $("depth-up").value = "2";
    $("depth-down").value = "1";
    let focus = g.byName.get(focusName) ?? g.byName.get(st.project.focus);
    if (focus == null) focus = g.nodes.findIndex((n) => n.double) >= 0 ? g.nodes.findIndex((n) => n.double) : g.nodes.findIndex((n) => n.type === "model");
    renderList();
    setFocus(Math.max(focus, 0));
  }

  // -------------------------------------------------------------- picker
  function renderList() {
    const g = st.graph;
    const q = $("model-search").value.trim().toLowerCase();
    const kind = $("model-filter").value;
    const keep = FILTERS[kind] || FILTERS.all;
    let hits = [];
    g.nodes.forEach((n, i) => {
      if (!keep(n)) return;
      if (q && !n.name.toLowerCase().includes(q)) return;
      hits.push(i);
    });
    const count = COUNT[kind];
    hits.sort((a, b) => {
      const na = g.nodes[a], nb = g.nodes[b];
      if (q) {
        const pa = na.name.toLowerCase().startsWith(q) ? 0 : 1, pb = nb.name.toLowerCase().startsWith(q) ? 0 : 1;
        if (pa !== pb) return pa - pb;
      }
      if (count && count(nb) !== count(na)) return count(nb) - count(na);
      return na.name < nb.name ? -1 : na.name > nb.name ? 1 : 0;
    });
    const label = $("model-filter").selectedOptions[0].textContent.toLowerCase();
    $("picker-head").textContent = kind === "all" ? `${fmt(hits.length)} of ${fmt(g.nodes.length)} nodes` : `${fmt(hits.length)} models: ${label}`;
    const list = $("model-list");
    list.replaceChildren(...hits.slice(0, LIST_LIMIT).map((i) => {
      const n = g.nodes[i];
      const badge = count ? h("span", { class: `badge ${kind === "unknown" ? "warn" : kind === "redundant" ? "ok" : ""}`, text: `${count(n)}` }) : n.double ? h("span", { class: "badge", text: "double count" }) : n.fanout ? h("span", { class: "badge", text: "fan-out" }) : null;
      return h("li", { role: "presentation" },
        h("button", { type: "button", role: "option", "data-i": i, "aria-selected": String(i === st.focus), onclick: () => setFocus(i) },
          h("span", { class: "nm", text: n.name, title: n.name }), badge));
    }));
    if (hits.length > LIST_LIMIT) list.append(h("li", { class: "more", text: `${fmt(hits.length - LIST_LIMIT)} more. Type to narrow the list.` }));
    if (!hits.length) list.append(h("li", { class: "more", text: "Nothing matches." }));
  }

  // ------------------------------------------------------- neighbourhood
  function neighbourhood(focus, upDepth, downDepth) {
    const g = st.graph;
    if (g.nodes.length <= MAX_NODES) return { nodes: g.nodes.map((_, i) => i), edges: g.edges, dropped: 0, whole: true };
    const picked = new Map([[focus, 0]]);
    let dropped = 0;
    const walk = (adj, end, depth, sign) => {
      let frontier = [focus];
      for (let d = 1; d <= depth && frontier.length; d++) {
        const next = [];
        for (const v of frontier) {
          for (const ei of adj[v]) {
            const u = g.edges[ei][end];
            if (picked.has(u)) continue;
            if (picked.size >= MAX_NODES) {
              dropped++;
              continue;
            }
            picked.set(u, sign * d);
            next.push(u);
          }
        }
        frontier = next;
      }
    };
    walk(st.up, 0, upDepth, -1);
    walk(st.down, 1, downDepth, 1);
    const edges = g.edges.filter((e) => picked.has(e[0]) && picked.has(e[1]));
    return { nodes: [...picked.keys()], edges, dropped };
  }

  /** A point on the drawn curve, halfway along its middle segment. Dagre's own points are control points, off the curve. */
  function curveMiddle(p) {
    const half = (a, b) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 });
    if (p.length === 2) return half(p[0], p[1]);
    const i = Math.min(Math.floor(p.length / 2), p.length - 2);
    const from = i === 1 ? p[0] : half(p[i - 1], p[i]);
    const to = i === p.length - 2 ? p[i + 1] : half(p[i], p[i + 1]);
    return half(half(from, p[i]), half(p[i], to));
  }

  function clip(text, max) {
    return text.length > max ? text.slice(0, Math.max(1, max - 1)) + "…" : text;
  }

  function layout(sub) {
    const g = st.graph;
    const dg = new dagre.graphlib.Graph({ multigraph: false });
    dg.setGraph({ rankdir: "LR", nodesep: 14, ranksep: 78, marginx: 24, marginy: 24 });
    dg.setDefaultEdgeLabel(() => ({}));
    for (const i of sub.nodes) {
      const n = g.nodes[i];
      const grain = n.type === "source" && n.origin === "unknown" ? "source, no key known" : n.grain;
      const w = Math.round(Math.min(320, Math.max(150, 30 + Math.max(n.name.length * 7.7 + (n.double ? 20 : 0), Math.min(grain.length, 38) * 6.8))));
      dg.setNode(String(i), { width: w, height: 48, grain });
    }
    for (const e of sub.edges) dg.setEdge(String(e[0]), String(e[1]), { e });
    dagre.layout(dg);
    return dg;
  }

  // -------------------------------------------------------------- render
  function draw() {
    const g = st.graph;
    const sub = neighbourhood(st.focus, +$("depth-up").value, +$("depth-down").value);
    const dg = (st.layout = layout(sub));
    root.replaceChildren();
    const defs = s("defs");
    for (const c of ["from", "fan", "unk", "safe"]) {
      defs.append(s("marker", { id: `arrow-${c}`, viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 9, markerHeight: 9, markerUnits: "userSpaceOnUse", orient: "auto-start-reverse" },
        s("path", { d: "M0,0 L10,5 L0,10 z", class: `arrow-${c}` })));
    }
    root.append(defs);
    const edgeLayer = s("g", { class: "edges" });
    const labelLayer = s("g", { class: "edge-labels" });
    const order = { from: 0, safe: 1, other: 2, unk: 3, fan: 4 };
    const edges = dg.edges().map((ref) => dg.edge(ref)).sort((a, b) => order[EDGE[a.e[2]][0]] - order[EDGE[b.e[2]][0]]);
    for (const ed of edges) {
      const [cls, label, words] = EDGE[ed.e[2]] || EDGE.from;
      const p = ed.points;
      let d = `M${p[0].x},${p[0].y}`;
      for (let i = 1; i < p.length - 1; i++) {
        const mx = (p[i].x + p[i + 1].x) / 2, my = (p[i].y + p[i + 1].y) / 2;
        d += ` Q${p[i].x},${p[i].y} ${i === p.length - 2 ? p[i + 1].x : mx},${i === p.length - 2 ? p[i + 1].y : my}`;
      }
      if (p.length === 2) d += ` L${p[1].x},${p[1].y}`;
      const lines = ed.e[3].map((j) => `line ${j[0]}: ${(EDGE[j[1]] || ["", "", j[1]])[2]}`).join("; ");
      const title = `${g.nodes[ed.e[0]].name} → ${g.nodes[ed.e[1]].name}: ${words}${lines ? ` (${lines})` : ""}`;
      const arrow = cls === "other" ? "from" : cls;
      edgeLayer.append(s("path", { d, class: `edge-path c-${cls}`, "marker-end": `url(#arrow-${arrow})`, "data-edge": `${g.nodes[ed.e[0]].name}>${g.nodes[ed.e[1]].name}`, "data-class": ed.e[2] },
        s("title", { text: title })));
      if (label) {
        const mid = curveMiddle(p);
        labelLayer.append(s("text", { x: mid.x, y: mid.y + 3, "text-anchor": "middle", class: `edge-label c-${cls}`, text: label }));
      }
    }
    root.append(edgeLayer, labelLayer);
    const nodeLayer = s("g", { class: "nodes" });
    for (const id of dg.nodes()) {
      const i = +id;
      const n = g.nodes[i];
      const box = dg.node(id);
      const cls = ["node", `o-${n.origin}`, `t-${n.type}`, i === st.focus ? "focus" : "", i === st.selected ? "selected" : ""].join(" ");
      const maxChars = Math.floor((box.width - 22) / 6.7);
      const node = s("g", { class: cls, transform: `translate(${box.x - box.width / 2},${box.y - box.height / 2})`, "data-i": i, "data-name": n.name, tabindex: 0, role: "button", "aria-label": `${n.name}, grain ${n.grain}` },
        s("title", { text: `${n.name}\ngrain: ${n.grain}${n.double ? `\n${n.double} aggregate(s) double count` : ""}` }),
        s("rect", { class: "box", width: box.width, height: box.height, rx: 5 }),
        s("rect", { class: "stripe", width: 4, height: box.height, rx: 2 }),
        s("text", { x: 13, y: 20, text: clip(n.name, Math.floor((box.width - 22 - (n.double ? 18 : 0)) / 7.2)) }),
        s("text", { x: 13, y: 37, class: "grain", text: clip(box.grain, maxChars) }));
      if (n.double) node.append(s("g", { class: "flag", transform: `translate(${box.width - 13},13)` }, s("circle", { r: 7.5 }), s("text", { "text-anchor": "middle", y: 3.6, text: "!" })));
      node.addEventListener("click", () => !drag.moved && select(i));
      node.addEventListener("dblclick", () => setFocus(i));
      node.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          select(i);
        }
      });
      nodeLayer.append(node);
    }
    root.append(nodeLayer);
    const f = g.nodes[st.focus];
    const total = st.up[st.focus].length + st.down[st.focus].length;
    $("graph-note").textContent = sub.whole
      ? `The whole project: ${fmt(sub.nodes.length)} nodes`
      : `${fmt(sub.nodes.length)} of ${fmt(g.nodes.length)} nodes around ${f.name}` +
        (sub.dropped ? `. ${fmt(sub.dropped)} more neighbours not drawn.` : total ? "" : ". It has no neighbours.");
    for (const id of ["depth-up", "depth-down"]) $(id).disabled = !!sub.whole;
    st.fitted = 0;
    fit(true);
  }

  // ------------------------------------------------------------ pan/zoom
  function apply() {
    root.setAttribute("transform", `translate(${st.view.x},${st.view.y}) scale(${st.view.k})`);
  }
  function fit(initial = false) {
    const dg = st.layout;
    if (!dg) return;
    const { width: gw, height: gh } = dg.graph();
    const r = svg.getBoundingClientRect();
    if (!r.width || !r.height) return;
    const pad = 16, top = 30, bottom = 64;
    const kFit = Math.min((r.width - 2 * pad) / gw, (r.height - top - bottom) / gh);
    let k = Math.min(1.1, kFit);
    let cx = gw / 2, cy = gh / 2;
    if (initial && kFit < 0.62) {
      // too big to read when fitted: start readable, centred on the model in focus
      k = 0.85;
      const box = dg.node(String(st.focus));
      cx = box.x;
      cy = box.y;
    }
    st.view = { k, x: r.width / 2 - cx * k, y: top + (r.height - top - bottom) / 2 - cy * k };
    st.fitted = r.width;
    apply();
  }
  function zoomAt(px, py, factor) {
    const k = Math.min(2.5, Math.max(0.12, st.view.k * factor));
    const f = k / st.view.k;
    st.view = { k, x: px - (px - st.view.x) * f, y: py - (py - st.view.y) * f };
    apply();
  }
  const drag = { pointers: new Map(), moved: false, dist: 0 };
  svg.addEventListener("pointerdown", (ev) => {
    drag.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    if (drag.pointers.size === 1) drag.moved = false;
    drag.dist = 0;
  });
  addEventListener("pointermove", (ev) => {
    const p = drag.pointers.get(ev.pointerId);
    if (!p) return;
    const dx = ev.clientX - p.x, dy = ev.clientY - p.y;
    if (drag.pointers.size === 1) {
      if (!drag.moved && Math.hypot(dx, dy) < 4) return;
      drag.moved = true;
      svg.classList.add("dragging");
      st.view.x += dx;
      st.view.y += dy;
      apply();
    }
    p.x = ev.clientX;
    p.y = ev.clientY;
    if (drag.pointers.size === 2) {
      const [a, b] = [...drag.pointers.values()];
      const dist = Math.hypot(a.x - b.x, a.y - b.y);
      const r = svg.getBoundingClientRect();
      if (drag.dist) zoomAt((a.x + b.x) / 2 - r.left, (a.y + b.y) / 2 - r.top, dist / drag.dist);
      drag.dist = dist;
      drag.moved = true;
    }
  });
  const release = (ev) => {
    drag.pointers.delete(ev.pointerId);
    drag.dist = 0;
    if (!drag.pointers.size) {
      svg.classList.remove("dragging");
      setTimeout(() => (drag.moved = false), 0);
    }
  };
  addEventListener("pointerup", release);
  addEventListener("pointercancel", release);
  svg.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const r = svg.getBoundingClientRect();
    zoomAt(ev.clientX - r.left, ev.clientY - r.top, Math.exp(-ev.deltaY * 0.0015));
  }, { passive: false });
  const centre = () => {
    const r = svg.getBoundingClientRect();
    return [r.width / 2, r.height / 2];
  };
  $("zoom-in").addEventListener("click", () => zoomAt(...centre(), 1.25));
  $("zoom-out").addEventListener("click", () => zoomAt(...centre(), 0.8));
  $("zoom-fit").addEventListener("click", () => fit(false));

  // -------------------------------------------------------------- detail
  function setFocus(i) {
    st.focus = i;
    st.selected = i;
    for (const b of $("model-list").querySelectorAll("button")) b.setAttribute("aria-selected", String(+b.dataset.i === i));
    draw();
    showDetail(i);
  }
  function select(i) {
    st.selected = i;
    for (const n of root.querySelectorAll(".node")) n.classList.toggle("selected", +n.dataset.i === i);
    showDetail(i);
  }

  async function detailOf(i) {
    const shard = st.graph.nodes[i].s;
    if (!st.shards.has(shard)) st.shards.set(shard, loadJSON(file(`detail-${shard}`)).then((rows) => new Map(rows.map((r) => [r.i, r]))));
    return (await st.shards.get(shard)).get(i);
  }

  const VERDICT = {
    proven: ["ok", "already proven"],
    implied: ["ok", "implied by another test"],
    declared: ["info", "restates unique_key"],
    unproven: ["info", "needed"],
    conditional: ["info", "conditional"],
  };
  const DECLARED = {
    proven: ["ok", "proven"],
    narrower: ["warn", "wider than needed"],
    coarser: ["bad", "not unique per the SQL"],
    unproven: ["info", "not proven"],
    unknown: ["info", "cannot tell"],
  };
  const ORIGIN = { inferred: "Proven from the SQL and upstream keys.", tested: "Taken from a dbt test on this model.", declared: "Declared in config only. Nothing proves it.", unknown: "No unique key is known." };
  const row = (tone, head, message) => h("li", {}, h("div", { class: `item static ${tone}` }, h("span", { class: "ln" }), h("span", { class: "head" }, ...head), message ? h("span", { class: "msg", text: message }) : null));
  const block = (title, rows) => h("section", { class: "block" }, h("h2", { text: title }), h("ul", { class: "list" }, ...rows));

  async function showDetail(i) {
    const token = ++st.token;
    const n = st.graph.nodes[i];
    const panel = $("detail");
    panel.replaceChildren(h("h1", { text: n.name }), h("div", { class: "meta", text: "Loading" }));
    let d;
    try {
      d = await detailOf(i);
    } catch (e) {
      if (token === st.token) panel.replaceChildren(h("h1", { text: n.name }), h("div", { class: "meta", text: `Could not load the details: ${e.message}` }));
      return;
    }
    if (token !== st.token) return;
    const parts = [h("h1", { text: n.name }), h("div", { class: "meta", text: [n.type, n.mat, n.path].filter(Boolean).join(" · ") })];
    const actions = h("div", { class: "actions" });
    if (d.sql) actions.append(h("button", { class: "btn primary", type: "button", id: "open-in-editor", text: "Open SQL in the editor", onclick: () => open(i, d) }));
    if (i !== st.focus) actions.append(h("button", { class: "btn", type: "button", text: "Centre the graph here", onclick: () => setFocus(i) }));
    if (actions.children.length) parts.push(actions);

    const grain = h("div", { class: "grain" });
    grain.append(keyChips(d.keys));
    const why = [...new Set(d.keys.map((k) => basisText(k.basis)).filter(Boolean))].join(" · ");
    parts.push(h("section", {}, h("div", { class: "eyebrow", text: "Grain" }), grain,
      h("div", { class: "why", text: d.status === "ok" || d.keys.length ? ORIGIN[d.origin] + (why && d.origin === "inferred" ? ` Proof: ${why}.` : "") : d.error ? `Not analysed: ${d.error}` : ORIGIN[d.origin] })));
    if (d.per_run_only) parts.push(h("div", { class: "why", text: "The SELECT has a key per run, but the stored table does not keep it." }));

    if (d.issues.length) parts.push(block("Double counting", d.issues.map((x) => row("bad", [h("span", { class: "chip bad", text: `line ${x.line}` })], x.message))));
    if (d.declared.length) {
      parts.push(block("Declared grain", d.declared.map((x) => {
        const [tone, label] = DECLARED[x.verdict] || ["info", x.verdict];
        return row(tone === "info" ? "" : tone, [h("code", { text: `${x.source} (${x.columns.join(", ")})` }), h("span", { class: `chip ${tone}`, text: label })], x.detail);
      })));
    }
    const tests = d.tests.filter((t) => t.kind === "unique");
    if (tests.length) {
      parts.push(block("Unique tests", tests.map((t) => {
        const [tone, label] = VERDICT[t.verdict] || ["info", t.verdict];
        const basis = t.verdict === "proven" ? basisText(t.basis) : "";
        const extra = t.narrower ? `A narrower key is already unique: (${t.narrower.join(", ")}).` : "";
        return row(tone === "info" ? "" : tone, [h("code", { text: `unique (${t.columns.join(", ")})` }), h("span", { class: `chip ${tone}`, text: label })],
          [t.verdict === "proven" ? `The test can be skipped${basis ? `: ${basis}` : ""}.` : "", t.note, extra].filter(Boolean).join(" "));
      })));
    }
    if (d.joins.length) {
      parts.push(block(`Joins (${d.joins.length})`, d.joins.map((j) => {
        const [cls, , words] = EDGE[j.cardinality] || ["from", "", j.cardinality];
        // a fan-out reported as information (it produces the declared grain, or the GROUP BY absorbs it) is not drawn as a problem
        const quiet = cls === "fan" && j.severity === "info";
        const tone = quiet ? (j.intent === "matches" ? "ok" : "") : cls === "fan" ? "bad" : cls === "unk" ? "warn" : cls === "safe" ? "ok" : "";
        const label = j.intent === "matches" ? `intended ${words}` : words;
        return row(tone, [h("span", { class: "ln", text: `L${j.line ?? "?"}` }), h("span", { class: `chip ${tone || "info"}`, text: label })], j.message);
      })));
    }
    if (d.notes.length) parts.push(block("Notes", d.notes.map((x) => row("", [], x))));
    if (d.status !== "ok" && d.error && d.keys.length) parts.push(h("div", { class: "why", text: `Not analysed: ${d.error}` }));
    panel.replaceChildren(...parts);
  }

  async function open(i, d) {
    const btn = $("open-in-editor");
    if (btn) btn.textContent = "Loading upstream grains";
    try {
      if (!st.catalog) st.catalog = loadJSON(file("catalog"));
      const cat = await st.catalog;
      const catalog = {};
      for (const ei of st.up[i]) {
        const u = st.graph.edges[ei][0];
        if (cat[u] && cat[u][0]) catalog[cat[u][0]] = cat[u][1];
      }
      openInEditor({ name: d.name, sql: d.sql, catalog, dialect: st.project.adapter, project: st.project.title });
    } catch (e) {
      if (btn) btn.textContent = `Could not load: ${e.message}`;
      return;
    }
    if (btn) btn.textContent = "Open SQL in the editor";
  }

  // -------------------------------------------------------------- wiring
  $("project").addEventListener("change", (ev) => loadProject(ev.target.value));
  $("model-search").addEventListener("input", renderList);
  $("model-filter").addEventListener("change", renderList);
  $("depth-up").addEventListener("change", () => st.graph && draw());
  $("depth-down").addEventListener("change", () => st.graph && draw());
  let resizeTimer = 0;
  new ResizeObserver(() => {
    clearTimeout(resizeTimer);
    // refit when the graph area really changes size (not when a phone's address bar slides away)
    resizeTimer = setTimeout(() => {
      const w = svg.getBoundingClientRect().width;
      if (st.layout && w && (!st.fitted || Math.abs(w - st.fitted) > 40)) fit(true);
    }, 120);
  }).observe(svg);

  return {
    shown: () => (st.started ? !st.fitted && fit(true) : start()),
    snapshot: () => ({ project: st.name, focus: st.graph && st.focus != null ? st.graph.nodes[st.focus].name : null }),
    state: st,
  };
}
