/* The analyzer: grainlint (Python) running in Pyodide, off the main thread.
 *
 * in   {id, type: "analyze", request}      request is the dict taken by grainlint.service.analyze_request
 * out  {type: "progress", text}            while starting
 *      {type: "ready", version, seconds}
 *      {type: "fatal", error}
 *      {id, result} | {id, error}
 */
/* global loadPyodide */
const base = new URL("../vendor/", self.location.href);
importScripts(new URL("pyodide/pyodide.js", base).href);

let analyze = null;

const started = (async () => {
  const t0 = performance.now();
  self.postMessage({ type: "progress", text: "Starting Python" });
  const pyodide = await loadPyodide({ indexURL: new URL("pyodide/", base).href });
  self.postMessage({ type: "progress", text: "Loading the analyzer" });
  const site = pyodide.runPython("import site; site.getsitepackages()[0]");
  const wheels = await (await fetch(new URL("wheels/wheels.json", base))).json();
  const files = await Promise.all(
    wheels.map(async (name) => {
      const res = await fetch(new URL("wheels/" + name, base));
      if (!res.ok) throw new Error(`could not load ${name} (${res.status})`);
      return res.arrayBuffer();
    }),
  );
  for (const buf of files) pyodide.unpackArchive(buf, "wheel", { extractDir: site });
  const mod = pyodide.pyimport("grainlint.service");
  analyze = mod.analyze_json;
  // the first analysis pays for sqlglot's lazy imports: do it before saying "ready"
  analyze(JSON.stringify({ sql: "select 1 as one" }));
  const version = pyodide.runPython("import grainlint, sqlglot; f'grainlint {grainlint.__version__} · sqlglot {sqlglot.__version__}'");
  self.postMessage({ type: "ready", version, seconds: (performance.now() - t0) / 1000 });
})();

started.catch((e) => self.postMessage({ type: "fatal", error: String((e && e.message) || e) }));

self.onmessage = async (ev) => {
  const { id, type, request } = ev.data;
  if (type !== "analyze") return;
  try {
    await started;
    self.postMessage({ id, result: JSON.parse(analyze(JSON.stringify(request))) });
  } catch (e) {
    self.postMessage({ id, error: String((e && e.message) || e) });
  }
};
