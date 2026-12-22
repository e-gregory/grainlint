// The Query view: a Monaco editor whose contents are analysed on every change.
// Grain and join cardinality are drawn inline (text after the line, a stripe in the
// margin, squiggles for the risky ones) and summarised in the column on the right.

const $ = (id) => document.getElementById(id);
const STORE = "grainlint.playground.v1";

/** cardinality -> [inline label, tone] */
const JOIN = {
  many_to_one: ["many-to-one", "ok"],
  one_to_one: ["one-to-one", "ok"],
  semi: ["semi join", "ok"],
  anti: ["anti join", "ok"],
  one_to_many: ["fan-out: one-to-many", "bad"],
  many_to_many: ["fan-out: many-to-many", "bad"],
  cross: ["fan-out: cross join", "bad"],
  unknown: ["unknown granularity", "warn"],
  range: ["range join", "muted"],
  explode: ["one row per element", "muted"],
};
const SAFE = new Set(["many_to_one", "semi", "anti", "explode"]);
const FANOUT = new Set(["one_to_many", "many_to_many", "cross"]);

/** [inline label, tone] of a join. A fan-out reported as information is not drawn as a problem:
 * it matches the declared grain, is absorbed by the GROUP BY, or only attaches a single row. */
function joinLabel(j) {
  const [label, tone] = JOIN[j.cardinality] || [j.cardinality, "muted"];
  if (!FANOUT.has(j.cardinality)) return [label, tone];
  if (j.intent === "matches") return ["intended fan-out (declared grain)", "ok"];
  if (j.intent === "breaks") return ["fan-out: breaks the declared grain", "bad"];
  if (j.absorbed) return ["fan-out, absorbed by GROUP BY", "muted"];
  if (j.severity !== "warning") return ["single row attached", "muted"];
  return [label, tone];
}

function loadMonaco() {
  return new Promise((resolve, reject) => {
    const vs = new URL("../vendor/monaco/vs", import.meta.url).href;
    window.require.config({ paths: { vs } });
    window.require(["vs/editor/editor.main"], () => resolve(window.monaco), reject);
  });
}

function el(tag, attrs = {}, ...children) {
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

/** `(a, b)` chips for a list of keys; lax keys (SQL UNIQUE: NULLs may repeat) are dashed and end in `?`. */
export function keyChips(keys) {
  const frag = document.createDocumentFragment();
  if (!keys.length) {
    frag.append(el("span", { class: "key unknown", text: "unknown" }));
    return frag;
  }
  keys.forEach((k, i) => {
    if (i) frag.append(el("span", { class: "or", text: "or" }));
    const cols = k.columns.length ? `(${k.columns.join(", ")})` : "(single row)";
    const text = k.columns.includes("*") ? "(all columns)" : cols + (k.strict ? "" : "?");
    frag.append(el("span", { class: "key" + (k.strict ? "" : " lax"), text, title: k.strict ? "" : "unique among non-NULL values only" }));
  });
  return frag;
}

export function basisText(basis) {
  const proofs = basis.filter((b) => !b.startsWith("assume:")).map((b) => {
    if (b.startsWith("declared:")) return `key of ${b.slice(9)}`;
    if (b.startsWith("test:")) return `dbt test on ${b.slice(5)}`;
    if (b.startsWith("config:")) return `declared ${b.slice(7)}`;
    return b;
  });
  const assumed = basis.filter((b) => b.startsWith("assume:")).map((b) => b.slice(7));
  let out = proofs.join(", ");
  if (assumed.length) out += `${out ? "; " : ""}assuming ${assumed.join("/")} keeps values distinct`;
  return out;
}

export async function initQuery({ engine, loadJSON, isDark, onThemeChange, cssVar, saved }) {
  const [monaco, data] = await Promise.all([loadMonaco(), loadJSON(new URL("./examples.json", import.meta.url).href)]);
  const narrow = () => matchMedia("(max-width: 900px)").matches;

  // ------------------------------------------------------------- themes
  function defineThemes() {
    for (const [name, base] of [["grain-light", "vs"], ["grain-dark", "vs-dark"]]) {
      monaco.editor.defineTheme(name, {
        base,
        inherit: true,
        rules: [],
        colors: {
          "editor.background": cssVar("--panel"),
          "editor.foreground": cssVar("--ink"),
          "editorLineNumber.foreground": cssVar("--muted"),
          "editor.lineHighlightBackground": cssVar("--bg"),
          "editorGutter.background": cssVar("--panel"),
        },
      });
    }
  }
  const themeName = () => (isDark() ? "grain-dark" : "grain-light");
  defineThemes();
  onThemeChange(() => {
    defineThemes();
    monaco.editor.setTheme(themeName());
  });

  const options = {
    language: "sql",
    theme: themeName(),
    automaticLayout: true,
    minimap: { enabled: false },
    fontFamily: cssVar("--font-mono"),
    fontSize: 13.5,
    lineHeight: 21,
    lineNumbersMinChars: 3,
    scrollBeyondLastLine: false,
    renderLineHighlight: "line",
    padding: { top: 10, bottom: 10 },
    folding: false,
    glyphMargin: false,
    stickyScroll: { enabled: false },
    wordWrap: narrow() ? "on" : "off",
    fixedOverflowWidgets: true,
    tabSize: 4,
    unicodeHighlight: { ambiguousCharacters: false },
    overviewRulerLanes: 2,
  };
  const sqlEditor = monaco.editor.create($("editor-sql"), { ...options, value: "", ariaLabel: "SQL query" });
  const schemaEditor = monaco.editor.create($("editor-schema"), { ...options, value: "", ariaLabel: "Table definitions" });
  document.fonts?.ready?.then(() => monaco.editor.remeasureFonts());
  const inline = sqlEditor.createDecorationsCollection();

  // -------------------------------------------------------------- state
  const state = { context: null, result: null, example: null, timer: 0, loading: false, pending: null };

  function fill() {
    for (const e of data.examples) $("example").append(el("option", { value: e.id, text: e.title }));
    $("example").append(el("option", { value: "", text: "Your own query", hidden: "" }));
  }

  function setExample(id) {
    const e = data.examples.find((x) => x.id === id) || data.examples[0];
    state.example = e.id;
    clearContext(false);
    state.loading = true;
    sqlEditor.setValue(e.sql);
    state.loading = false;
    $("example").value = e.id;
    $("example-about").textContent = e.about;
    $("declared-grain").value = e.grain || "";
    schedule(0);
  }

  function clearContext(run = true) {
    if (!state.context) return;
    state.context = null;
    $("context-note").hidden = true;
    state.loading = true;
    schemaEditor.setValue(data.schema);
    state.loading = false;
    if (run) schedule(0);
  }

  /** Called from the lineage view: analyse a dbt model's SQL against the grains of its upstream models. */
  function openModel(model) {
    state.context = model;
    state.example = null;
    state.loading = true;
    sqlEditor.setValue(model.sql);
    const lines = [`-- Upstream relations of ${model.name} (${model.project}), with the grain grainlint found for each.`,
      "-- They are passed to the analyzer as its catalog. Tables declared below are added to them.", ""];
    for (const [name, spec] of Object.entries(model.catalog)) lines.push(`--   ${name}: ${specGrain(spec)}`);
    schemaEditor.setValue(lines.join("\n") + "\n");
    state.loading = false;
    $("dialect").value = [...$("dialect").options].some((o) => o.value === model.dialect) ? model.dialect : "";
    $("example").value = "";
    $("example-about").textContent = `${model.name}, compiled from ${model.project}. Edit it to see how the grain reacts.`;
    const note = $("context-note");
    note.replaceChildren(
      document.createTextNode(`${Object.keys(model.catalog).length} upstream grains loaded from ${model.project}`),
      el("button", { class: "btn", type: "button", text: "Back to examples", onclick: () => setExample(data.examples[0].id) }),
    );
    note.hidden = false;
    showPane("sql");
    sqlEditor.revealLine(1);
    schedule(0);
  }

  function specGrain(spec) {
    const parts = [...(spec.keys || []).map((k) => `(${k.join(", ")})`), ...(spec.unique || []).map((k) => `(${k.join(", ")})?`)];
    return parts.length ? parts.join(" | ") : "unknown";
  }

  // ----------------------------------------------------------- analysis
  function schedule(delay = 160) {
    clearTimeout(state.timer);
    state.pending = sqlEditor.getValue();
    state.timer = setTimeout(run, delay);
  }

  async function run() {
    const request = {
      sql: sqlEditor.getValue(),
      schema: schemaEditor.getValue(),
      catalog: state.context ? state.context.catalog : null,
      dialect: $("dialect").value || null,
      strict: $("strict").checked,
      grain: $("declared-grain").value.trim() || null,
      verbose: true,
      name: state.context ? state.context.name : "query",
    };
    persist();
    let result;
    try {
      result = await engine.analyze(request);
    } catch (e) {
      result = { ok: false, error: `analyzer error: ${e.message}`, diagnostics: [], selects: [], joins: [], schema_tables: [] };
    }
    if (!result) return; // a newer request is on its way
    result.for = request.sql;
    state.result = result;
    state.pending = null;
    render(result);
  }

  function position(model, d) {
    const line = Math.min(Math.max(d.line || 1, 1), model.getLineCount());
    const col = Math.min(Math.max(d.col || 1, 1), model.getLineMaxColumn(line));
    let end;
    if (d.end != null && d.start != null && d.end >= d.start) {
      end = model.getPositionAt(d.end + 1);
    } else {
      const word = model.getWordAtPosition({ lineNumber: line, column: col });
      end = { lineNumber: line, column: word ? word.endColumn : Math.min(col + 1, model.getLineMaxColumn(line)) };
    }
    if (end.lineNumber === line && end.column <= col) end = { lineNumber: line, column: model.getLineMaxColumn(line) };
    return new monaco.Range(line, col, end.lineNumber, end.column);
  }

  function render(r) {
    const model = sqlEditor.getModel();
    const markers = [];
    const decos = [];
    const perLine = new Map(); // line -> [{text, tone}]
    const add = (line, text, tone) => {
      if (!perLine.has(line)) perLine.set(line, []);
      perLine.get(line).push({ text, tone });
    };
    const showSafe = $("show-safe").checked;
    const joinsByStart = new Map((r.joins || []).map((j) => [`${j.line}:${j.col}`, j]));

    for (const d of r.diagnostics || []) {
      const range = position(model, d);
      if (d.kind === "error") {
        markers.push({ ...rangeObj(range), severity: monaco.MarkerSeverity.Error, message: d.message.replace(/^not analysed: /, ""), source: "grainlint" });
        continue;
      }
      if (d.code === "GL01") {
        const unknown = d.message.includes("unknown");
        add(range.startLineNumber, d.message.split("  [")[0].replace(" (no unique key can be proven)", ""), unknown ? "warn" : "grain");
        const s = (r.selects || []).find((x) => x.line === d.line && x.col === d.col);
        const why = s && s.why.length ? s.why.map((w) => `- \`${w}\``).join("\n") : "No unique key can be proven for this SELECT.";
        decos.push({ range, options: { inlineClassName: "gl-anchor", hoverMessage: { value: `**${d.message.split("  [")[0]}**\n\n${why}` } } });
        continue;
      }
      const j = d.kind === "join" ? joinsByStart.get(`${d.line}:${d.col}`) : null;
      if (j) {
        const [label, tone] = joinLabel(j);
        if (!SAFE.has(j.cardinality) || showSafe) add(range.startLineNumber, label, tone);
        if (d.code === "GL00") decos.push({ range, options: { hoverMessage: { value: d.message } } });
      } else if (d.code === "GL05") {
        add(range.startLineNumber, "double counts", "bad");
      }
      if (d.code !== "GL00") {
        const sev = d.severity === "warning" ? monaco.MarkerSeverity.Warning : d.code === "GL07" ? monaco.MarkerSeverity.Hint : monaco.MarkerSeverity.Info;
        markers.push({ ...rangeObj(range), severity: sev, message: d.message, code: d.code, source: "grainlint" });
      }
    }
    const rank = { bad: 0, warn: 1, grain: 2, ok: 3, muted: 4 };
    for (const [line, items] of perLine) {
      const col = model.getLineMaxColumn(line);
      const worst = [...items].sort((a, b) => rank[a.tone] - rank[b.tone])[0].tone;
      decos.push({
        range: new monaco.Range(line, 1, line, 1),
        options: { isWholeLine: true, linesDecorationsClassName: `gl-line-${worst === "muted" ? "ok" : worst}` },
      });
      items.forEach((it, i) => {
        decos.push({
          range: new monaco.Range(line, col, line, col),
          options: {
            showIfCollapsed: true,
            after: {
              content: `${i ? "  ·  " : "    ◂ "}${it.text}`,
              inlineClassName: `gl-inline gl-inline-${it.tone}`,
              cursorStops: monaco.editor.InjectedTextCursorStops.None,
            },
          },
        });
      });
    }
    monaco.editor.setModelMarkers(model, "grainlint", markers);
    inline.set(decos);
    renderSchema(r);
    renderPanel(r);
  }

  const rangeObj = (r) => ({ startLineNumber: r.startLineNumber, startColumn: r.startColumn, endLineNumber: r.endLineNumber, endColumn: r.endColumn });

  function renderSchema(r) {
    const model = schemaEditor.getModel();
    const markers = [];
    if (r.schema_error) {
      const m = /line (\d+), col:? (\d+)/i.exec(r.schema_error);
      const line = m ? Math.min(+m[1], model.getLineCount()) : 1;
      markers.push({ startLineNumber: line, startColumn: 1, endLineNumber: line, endColumn: model.getLineMaxColumn(line), severity: monaco.MarkerSeverity.Error,
        message: r.schema_error, source: "grainlint" });
    }
    monaco.editor.setModelMarkers(model, "grainlint", markers);
    const n = (r.schema_tables || []).length + (state.context ? Object.keys(state.context.catalog).length : 0);
    $("schema-count").textContent = r.schema_error ? "(error)" : `(${n})`;
  }

  function goto(line, col) {
    showPane("sql");
    sqlEditor.revealLineInCenterIfOutsideViewport(line);
    sqlEditor.setPosition({ lineNumber: line, column: col || 1 });
    if (!narrow()) sqlEditor.focus();
    else $("editor-sql").scrollIntoView({ block: "nearest" });
  }

  function item(tone, line, col, head, message) {
    return el("li", {},
      el("button", { class: `item ${tone}`, type: "button", onclick: () => goto(line || 1, col) },
        el("span", { class: "ln", text: line ? `L${line}` : "" }),
        el("span", { class: "head" }, ...head),
        el("span", { class: "msg", text: message })));
  }

  function renderPanel(r) {
    const grain = $("grain");
    const why = $("grain-why");
    grain.replaceChildren();
    if (r.empty) {
      grain.append(el("span", { class: "skeleton", text: "Type a query to see its grain" }));
      why.textContent = "";
    } else if (r.error) {
      grain.append(el("span", { class: "key error", text: "not analysed" }));
      why.textContent = r.error;
    } else {
      grain.append(keyChips(r.keys || []));
      if (!(r.keys || []).length) why.textContent = "No unique key can be proven for the result. Rows may repeat.";
      else why.textContent = (r.keys || []).map((k) => basisText(k.basis)).filter(Boolean).filter((x, i, a) => a.indexOf(x) === i).join(" · ");
      if (why.textContent && (r.keys || []).length) why.textContent = `Proof: ${why.textContent}`;
    }

    const findings = (r.diagnostics || []).filter((d) => ["GL02", "GL03", "GL05", "GL06", "GL07"].includes(d.code) && d.kind !== "error");
    $("block-findings").hidden = !findings.length;
    $("findings-count").textContent = findings.length ? `(${findings.length})` : "";
    $("findings").replaceChildren(...findings.map((d) => {
      const tone = d.code === "GL05" || (d.code === "GL02" && d.severity === "warning") ? "bad" : d.code === "GL03" ? "warn" : "static";
      const chipTone = tone === "static" ? "info" : tone;
      return item(tone, d.line, d.col, [el("span", { class: `chip ${chipTone}`, text: d.code })], d.message);
    }));

    const joins = r.joins || [];
    $("block-joins").hidden = !joins.length;
    $("joins-count").textContent = joins.length ? `(${joins.length})` : "";
    $("joins").replaceChildren(...joins.map((j) => {
      const [label, tone] = joinLabel(j);
      const t = tone === "muted" ? "info" : tone;
      const on = j.on.length ? j.on.map((p) => p.join(" = ")).join(" and ") : "no equality condition";
      return item(tone === "muted" ? "" : tone, j.line, j.col, [el("code", { text: j.right_name || j.right }), el("span", { class: `chip ${t}`, text: label })], on);
    }));

    const steps = (r.selects || []).filter((s) => s.kind === "cte");
    $("block-steps").hidden = !steps.length;
    $("steps").replaceChildren(...steps.map((s) =>
      item(s.keys.length ? "grainy" : "warn", s.line, s.col, [el("code", { text: s.name })], s.grain + (s.why.length ? "" : ""))));

    const tables = r.tables || [];
    $("block-tables").hidden = !tables.length;
    const unknown = new Set(r.unknown_tables || []);
    $("tables").replaceChildren(...tables.map((t) =>
      el("li", {}, el("div", { class: `item static ${unknown.has(t) ? "warn" : ""}` },
        el("span", { class: "ln" }),
        el("span", { class: "head" }, el("code", { text: t }), unknown.has(t) ? el("span", { class: "chip warn", text: "not declared" }) : null),
        unknown.has(t) ? el("span", { class: "msg", text: "No keys known. Declare it under Tables and keys." }) : null))));

    $("timing").textContent = r.ms != null ? `Analysed in ${r.ms} ms, in your browser.` : "";
  }

  // ------------------------------------------------------------- panes
  function showPane(which) {
    for (const p of ["sql", "schema"]) {
      $(`pane-${p}`).setAttribute("aria-selected", String(p === which));
      $(`editor-${p}`).hidden = p !== which;
    }
    (which === "sql" ? sqlEditor : schemaEditor).layout();
  }
  $("pane-sql").addEventListener("click", () => showPane("sql"));
  $("pane-schema").addEventListener("click", () => showPane("schema"));

  // -------------------------------------------------------- persistence
  function snapshot() {
    return {
      sql: sqlEditor.getValue(),
      schema: state.context ? null : schemaEditor.getValue(),
      example: state.example,
      dialect: $("dialect").value,
      strict: $("strict").checked,
      grain: $("declared-grain").value,
      context: null,
    };
  }
  function persist() {
    if (state.context) return;
    try {
      localStorage.setItem(STORE, JSON.stringify(snapshot()));
    } catch {
      /* storage may be unavailable */
    }
  }
  function restore() {
    let s = saved && saved.sql != null ? saved : null;
    if (!s) {
      try {
        s = JSON.parse(localStorage.getItem(STORE) || "null");
      } catch {
        s = null;
      }
    }
    state.loading = true;
    schemaEditor.setValue((s && s.schema) || data.schema);
    state.loading = false;
    const example = s && data.examples.find((e) => e.id === s.example);
    if (!s || s.sql == null || (example && example.sql === s.sql)) {
      setExample(example ? example.id : data.examples[1].id);
      return;
    }
    state.loading = true;
    sqlEditor.setValue(s.sql);
    state.loading = false;
    $("dialect").value = s.dialect || "";
    $("strict").checked = !!s.strict;
    $("declared-grain").value = s.grain || "";
    $("example").value = "";
    $("example-about").textContent = "Your own query. Pick an example to start over.";
    schedule(0);
  }

  // ----------------------------------------------------------- wiring
  fill();
  sqlEditor.onDidChangeModelContent(() => {
    if (state.loading) return;
    if (state.example) {
      const e = data.examples.find((x) => x.id === state.example);
      if (e && e.sql !== sqlEditor.getValue()) {
        state.example = null;
        $("example").value = "";
      }
    }
    schedule();
  });
  schemaEditor.onDidChangeModelContent(() => !state.loading && schedule());
  $("example").addEventListener("change", (ev) => ev.target.value && setExample(ev.target.value));
  for (const id of ["dialect", "strict", "show-safe"]) $(id).addEventListener("change", () => schedule(0));
  $("declared-grain").addEventListener("input", () => schedule());
  matchMedia("(max-width: 900px)").addEventListener("change", () => {
    for (const e of [sqlEditor, schemaEditor]) e.updateOptions({ wordWrap: narrow() ? "on" : "off" });
  });
  restore();

  return {
    openModel,
    snapshot,
    shown: () => (($("editor-sql").hidden ? schemaEditor : sqlEditor).layout()),
    // for tests
    editor: sqlEditor,
    schemaEditor,
    result: () => state.result,
    pendingText: () => state.pending,
  };
}
