/* The analyzer: grainlint (Python) running in Pyodide, off the main thread.
 *
 * in   {id, type: "analyze", request}      request is the dict taken by grainlint.service.analyze_request
 * out  {type: "progress", text}            while starting
 *      {type: "ready", version, seconds}
 *      {type: "fatal", error}
 *      {id, result} | {id, error}
 *
 * Everything is fetched from the page's own origin as plain web file types. Python's
 * standard library and the two packages arrive as JSON ({path: source}); Pyodide wants
 * the standard library as a zip, so one is assembled here and handed over as a blob.
 */
/* global loadPyodide */
const vendor = new URL("../vendor/", self.location.href);
const pyodideURL = new URL("pyodide/", vendor).href;

let analyze = null;

async function getJSON(path) {
  const res = await fetch(new URL(path, vendor));
  if (!res.ok) throw new Error(`could not load ${path} (${res.status})`);
  return res.json();
}

const CRC = new Uint32Array(256).map((_, n) => {
  let c = n;
  for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
  return c >>> 0;
});
function crc32(bytes) {
  let c = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) c = CRC[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

/** A zip archive (entries stored, not compressed) of {path: text}. */
function zipOf(files) {
  const enc = new TextEncoder();
  const parts = [];
  const central = [];
  let offset = 0;
  for (const [name, text] of Object.entries(files)) {
    const nameBytes = enc.encode(name);
    const data = enc.encode(text);
    const crc = crc32(data);
    const local = new DataView(new ArrayBuffer(30));
    local.setUint32(0, 0x04034b50, true);
    local.setUint16(4, 20, true); // version needed
    local.setUint16(6, 0x0800, true); // names are UTF-8
    local.setUint16(8, 0, true); // stored
    local.setUint16(12, 0x21, true); // 1980-01-01
    local.setUint32(14, crc, true);
    local.setUint32(18, data.length, true);
    local.setUint32(22, data.length, true);
    local.setUint16(26, nameBytes.length, true);
    const head = new DataView(new ArrayBuffer(46));
    head.setUint32(0, 0x02014b50, true);
    head.setUint16(4, 20, true);
    head.setUint16(6, 20, true);
    head.setUint16(8, 0x0800, true);
    head.setUint16(14, 0x21, true);
    head.setUint32(16, crc, true);
    head.setUint32(20, data.length, true);
    head.setUint32(24, data.length, true);
    head.setUint16(28, nameBytes.length, true);
    head.setUint32(42, offset, true);
    parts.push(local, nameBytes, data);
    central.push(head, nameBytes);
    offset += 30 + nameBytes.length + data.length;
  }
  const size = central.reduce((n, p) => n + p.byteLength, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true);
  end.setUint16(8, central.length / 2, true);
  end.setUint16(10, central.length / 2, true);
  end.setUint32(12, size, true);
  end.setUint32(16, offset, true);
  return new Blob([...parts, ...central, end], { type: "application/zip" });
}

async function start() {
  const t0 = performance.now();
  self.postMessage({ type: "progress", text: "Starting Python" });
  try {
    importScripts(pyodideURL + "pyodide.js");
  } catch (e) {
    throw new Error(`could not load Pyodide from ${pyodideURL} (${e.message || e})`);
  }
  const [stdlib, names] = await Promise.all([getJSON("pyodide/python_stdlib.json"), getJSON("python/index.json")]);
  const stdLibURL = URL.createObjectURL(zipOf(stdlib.files));
  const pyodide = await loadPyodide({ indexURL: pyodideURL, stdLibURL });
  URL.revokeObjectURL(stdLibURL);
  self.postMessage({ type: "progress", text: "Loading the analyzer" });
  const site = pyodide.runPython("import site; site.getsitepackages()[0]");
  const bundles = await Promise.all(names.map((name) => getJSON("python/" + name)));
  for (const bundle of bundles) {
    for (const [path, source] of Object.entries(bundle.files)) {
      const full = `${site}/${path}`;
      pyodide.FS.mkdirTree(full.slice(0, full.lastIndexOf("/")));
      pyodide.FS.writeFile(full, source);
    }
  }
  pyodide.runPython("import importlib; importlib.invalidate_caches()");
  analyze = pyodide.pyimport("grainlint.service").analyze_json;
  // the first analysis pays for sqlglot's lazy imports: do it before saying "ready"
  analyze(JSON.stringify({ sql: "select 1 as one" }));
  const version = pyodide.runPython("import grainlint, sqlglot; f'grainlint {grainlint.__version__} · sqlglot {sqlglot.__version__}'");
  self.postMessage({ type: "ready", version, seconds: (performance.now() - t0) / 1000 });
}

const started = start();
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
