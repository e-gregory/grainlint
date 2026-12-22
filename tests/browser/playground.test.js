// End-to-end tests of the playground in a real browser (Chromium via Playwright).
// Run through pytest (tests/browser/test_playground.py), or directly:
//   PLAYGROUND_URL=http://127.0.0.1:8765/ node --test tests/browser/playground.test.js
const { test, before, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium, devices } = require("playwright");

const URL_ = process.env.PLAYGROUND_URL || "http://127.0.0.1:8765/";
const EXAMPLES = JSON.parse(fs.readFileSync(path.join(__dirname, "..", "..", "playground", "src", "examples.json"), "utf8"));

let browser;
const problems = [];

before(async () => {
  browser = await chromium.launch();
});
after(async () => {
  await browser.close();
});

async function open(hash = "", contextOptions = { viewport: { width: 1360, height: 860 } }) {
  const context = await browser.newContext(contextOptions);
  const page = await context.newPage();
  page.on("console", (m) => m.type() === "error" && problems.push(`console: ${m.text()}`));
  page.on("pageerror", (e) => problems.push(`pageerror: ${e.message}`));
  page.on("response", (r) => r.status() >= 400 && problems.push(`${r.status()} ${r.url()}`));
  await page.goto(URL_ + hash);
  return page;
}

/** Resolves once the lineage detail panel shows the loaded details of `name`, not its "Loading" placeholder. */
const detailShown = (page, name) =>
  page.waitForFunction((n) => document.querySelector("#detail h1")?.textContent === n && document.querySelector("#detail .grain") !== null, name);

const ready = (page) => page.waitForSelector('#engine-status[data-state="ready"]', { timeout: 120_000 });

/** Resolves once the panel shows the analysis of exactly what is in the editor now. */
async function settled(page) {
  await page.waitForFunction(() => {
    const g = window.grainlint;
    if (!g || !g.query) return false;
    const r = g.query.result();
    return !!r && g.query.pendingText() === null && r.for === g.query.editor.getValue();
  }, null, { timeout: 60_000 });
}
const grain = (page) => page.$eval("#grain", (e) => [...e.querySelectorAll(".key")].map((k) => k.textContent).join(" | "));
const inlineTexts = (page) => page.$$eval(".gl-inline", (els) => els.map((e) => e.textContent.replace(/\u00a0/g, " ").replace(/[◂·]/g, "").trim()).filter(Boolean));
const markers = (page) =>
  page.evaluate(() => monaco.editor.getModelMarkers({ owner: "grainlint", resource: window.grainlint.query.editor.getModel().uri }).map((m) => ({ code: m.code, line: m.startLineNumber, severity: m.severity, message: m.message })));

async function setQuery(page, sql) {
  await page.evaluate((text) => window.grainlint.query.editor.setValue(text), sql);
  await settled(page);
}

test("boots Python in the browser and shows the grain of the opening example inline", async () => {
  const page = await open();
  await ready(page);
  await settled(page);
  assert.match(await page.textContent("#engine-text"), /grainlint \d+\.\d+\.\d+ · sqlglot/);
  assert.equal(await grain(page), "(customer_id)");
  const inline = await inlineTexts(page);
  assert.deepEqual(inline, ["grain: (customer_id)", "double counts", "double counts", "fan-out: one-to-many", "fan-out: many-to-many"]);
  const ms = await markers(page);
  assert.deepEqual(ms.map((m) => [m.code, m.line]), [["GL05", 3], ["GL05", 4], ["GL02", 7], ["GL02", 8]]);
  assert.equal(await page.textContent("#findings-count"), "(4)");
  assert.equal(await page.locator("#joins .item").count(), 2);
  assert.match(await page.textContent("#timing"), /Analysed in [\d.]+ ms/);
  await page.context().close();
});

test("every example shows the grain it promises", async () => {
  const page = await open();
  await ready(page);
  for (const ex of EXAMPLES.examples) {
    await page.selectOption("#example", ex.id);
    await settled(page);
    const want = ex.expect.grain === "unknown" ? "unknown" : ex.expect.grain.replace(/\?/g, "?");
    assert.equal(await grain(page), want, ex.id);
    const cards = await page.evaluate(() => window.grainlint.query.result().joins.map((j) => j.cardinality));
    assert.deepEqual(cards, ex.expect.cardinalities, ex.id);
    assert.equal(await page.textContent("#example-about"), ex.about);
  }
  await page.context().close();
});

test("a declared grain turns the fan-out that produces it into information, and one it breaks into a louder warning", async () => {
  const page = await open();
  await ready(page);
  await page.selectOption("#example", "declared-grain");
  await settled(page);
  assert.equal(await page.inputValue("#declared-grain"), "order_id, line_no");
  assert.equal(await grain(page), "(line_no, order_id)");
  assert.deepEqual(await inlineTexts(page), ["grain: (line_no, order_id)", "intended fan-out (declared grain)"]);
  let ms = await markers(page);
  assert.deepEqual(ms.map((m) => [m.code, m.severity]), [["GL02", 2]]); // monaco.MarkerSeverity.Info
  assert.match(ms[0].message, /intended: the result is one row per \(order_id, line_no\)/);
  assert.equal(await page.locator("#findings .item.bad").count(), 0);
  // the same join against a grain it cannot produce
  await page.fill("#declared-grain", "order_id");
  await page.waitForFunction(() => /breaks the declared grain/.test(JSON.stringify(window.grainlint.query.result().joins)));
  await settled(page);
  ms = await markers(page);
  assert.deepEqual(ms.map((m) => [m.code, m.severity]), [["GL02", 4]]); // monaco.MarkerSeverity.Warning
  assert.deepEqual((await inlineTexts(page)).slice(1), ["fan-out: breaks the declared grain"]);
  // no declared grain: the plain fan-out warning; the other examples clear the field
  await page.fill("#declared-grain", "");
  await page.waitForFunction(() => !/declared grain/.test(JSON.stringify(window.grainlint.query.result().joins)));
  await settled(page);
  assert.deepEqual((await inlineTexts(page)).slice(1), ["fan-out: one-to-many"]);
  await page.selectOption("#example", "declared-grain");
  await settled(page);
  await page.selectOption("#example", "double-count");
  await settled(page);
  assert.equal(await page.inputValue("#declared-grain"), "");
  await page.context().close();
});

test("the grain follows the query while it is typed", async () => {
  const page = await open();
  await ready(page);
  await settled(page);
  await page.click("#editor-sql .view-lines");
  await page.keyboard.press("ControlOrMeta+A");
  await page.keyboard.press("Delete");
  await page.keyboard.type("select order_id, line_no, qty from order_items", { delay: 5 });
  await settled(page);
  assert.equal(await grain(page), "(line_no, order_id)");
  // half-typed: an error, shown as such, and the page keeps working
  await page.keyboard.type(" where", { delay: 5 });
  await settled(page);
  assert.equal(await page.textContent("#grain .key"), "not analysed");
  assert.match(await page.textContent("#grain-why"), /incomplete WHERE clause/);
  assert.equal((await markers(page))[0].severity, 8); // monaco.MarkerSeverity.Error
  await page.keyboard.type(" qty > 1 group by order_id, line_no, qty", { delay: 5 });
  await settled(page);
  assert.equal(await grain(page), "(line_no, order_id)");
  // dropping a key column from the select list loses that key
  await setQuery(page, "select order_id, sum(qty) as qty from order_items group by order_id");
  assert.equal(await grain(page), "(order_id)");
  assert.equal(await page.inputValue("#example"), "");
  await page.context().close();
});

test("editing the table definitions changes the verdict", async () => {
  const page = await open();
  await ready(page);
  await page.selectOption("#example", "unknown");
  await settled(page);
  assert.equal(await grain(page), "unknown");
  assert.deepEqual((await markers(page)).map((m) => m.code), ["GL03"]);
  assert.match(await page.textContent("#tables"), /web_sessions\s*not declared/);
  await page.click("#pane-schema");
  assert.equal(await page.isVisible("#editor-schema"), true);
  await page.evaluate(() => {
    const ed = window.grainlint.query.schemaEditor;
    ed.setValue(ed.getValue() + "\ncreate table web_sessions (customer_id int primary key, landing_page text, utm_source text);\n");
  });
  await page.waitForFunction(() => document.querySelector("#schema-count").textContent === "(7)");
  await settled(page);
  assert.equal(await grain(page), "(order_id)");
  assert.deepEqual(await markers(page), []);
  // a syntax error in the schema is reported on the schema, and the query is still analysed
  await page.evaluate(() => window.grainlint.query.schemaEditor.setValue("create table orders (order_id int primary key"));
  await page.waitForFunction(() => document.querySelector("#schema-count").textContent === "(error)");
  await page.context().close();
});

test("options: safe join labels and strict mode", async () => {
  const page = await open();
  await ready(page);
  await page.selectOption("#example", "many-to-one");
  await settled(page);
  assert.equal((await inlineTexts(page)).filter((t) => t === "many-to-one").length, 3);
  await page.uncheck("#show-safe");
  await page.waitForFunction(() => ![...document.querySelectorAll(".gl-inline")].some((e) => e.textContent.includes("many-to-one")));
  await setQuery(page, "select md5(cast(order_id as text)) as k, amount from orders");
  assert.equal(await grain(page), "(k)");
  assert.match(await page.textContent("#grain-why"), /assuming .* keeps values distinct/);
  await page.check("#strict");
  await page.waitForFunction(() => document.querySelector("#grain .key").textContent === "unknown");
  await page.context().close();
});

test("lineage: the demo project is drawn whole, with grain on nodes and fan-out edges marked", async () => {
  const page = await open("#lineage");
  await page.waitForSelector("#graph .node");
  await page.selectOption("#project", "shop");
  await page.waitForFunction(() => document.querySelectorAll("#graph .node").length === 24);
  assert.match(await page.textContent("#graph-note"), /whole project: 24 nodes/);
  const cls = (edge) => page.getAttribute(`#graph [data-edge="${edge}"]`, "class");
  assert.match(await cls("stg_payments>order_revenue_buggy"), /c-fan/);
  assert.match(await cls("stg_order_items>order_revenue_buggy"), /c-fan/);
  assert.match(await cls("stg_payments>order_revenue"), /c-safe/);
  assert.match(await cls("raw_orders>stg_orders"), /c-from/);
  assert.equal(await page.getAttribute('#graph [data-edge="stg_order_items>order_revenue_buggy"]', "data-class"), "many_to_many");
  assert.equal(await page.textContent('#graph [data-name="stg_order_items"] text.grain'), "(order_item_id) | (line_no, order_id)");
  assert.equal(await page.locator('#graph [data-name="order_revenue_buggy"] .flag').count(), 1);
  assert.equal(await page.locator('#graph [data-name="order_revenue"] .flag').count(), 0);
  // the node in focus is described on the right, once its details have loaded
  await detailShown(page, "order_revenue_buggy");
  const detail = await page.innerText("#detail");
  assert.match(detail, /order_revenue_buggy/);
  assert.match(detail, /DOUBLE COUNTING/i);
  assert.match(detail, /already proven/);
  // another node: a declared grain the SQL does not support
  await page.click('#graph [data-name="customer_payments"]');
  await detailShown(page, "customer_payments");
  const other = await page.innerText("#detail");
  assert.match(other, /meta\.grain \(customer_id\)/);
  assert.match(other, /not proven/);
  assert.match(other, /one-to-many fan-out/);
  // every model has its grain on it
  const grains = await page.$$eval("#graph .node text.grain", (els) => els.map((e) => e.textContent));
  assert.equal(grains.length, 24);
  assert.ok(grains.every((g) => g.length > 0));
  await page.context().close();
});

test("lineage: search and filters on a real project (GitLab), then open a model in the editor", async () => {
  const page = await open("#lineage");
  await page.waitForSelector("#graph .node");
  assert.equal(await page.inputValue("#project"), "gitlab");
  assert.match(await page.textContent("#project-source"), /GitLab analytics: 3,529 models/);
  assert.match(await page.textContent("#picker-head"), /\d+ models: double counting/);
  await page.selectOption("#model-filter", "all");
  await page.fill("#model-search", "dim_date");
  await page.waitForFunction(() => document.querySelector("#model-list button .nm").textContent === "dim_date");
  await page.click("#model-list button");
  await page.waitForFunction(() => document.querySelector("#detail h1").textContent === "dim_date");
  assert.match(await page.textContent("#graph-note"), /nodes around dim_date/);
  assert.equal(await page.locator("#graph .node.focus").count(), 1);
  const n = await page.locator("#graph .node").count();
  assert.ok(n > 5 && n <= 80, `${n} nodes drawn`);
  // deeper downstream changes the neighbourhood
  await page.fill("#model-search", "mart_ping_instance");
  await page.waitForFunction(() => document.querySelector("#model-list button .nm").textContent === "mart_ping_instance");
  await page.click("#model-list button");
  await page.waitForFunction(() => document.querySelector("#detail h1").textContent === "mart_ping_instance");
  assert.ok((await page.locator("#graph .edge-path.c-fan").count()) > 0);
  await ready(page);
  await page.click("#open-in-editor");
  await page.waitForSelector("#view-query:not([hidden])");
  await settled(page);
  assert.equal(await page.inputValue("#dialect"), "snowflake");
  assert.match(await page.textContent("#context-note"), /upstream grains loaded from GitLab analytics/);
  const codes = (await markers(page)).map((m) => m.code);
  assert.ok(codes.includes("GL05") && codes.includes("GL02"), codes.join(","));
  assert.ok((await page.locator("#joins .item").count()) >= 10);
  // and back
  await page.click("#context-note button");
  await settled(page);
  assert.equal(await page.isHidden("#context-note"), true);
  assert.equal(await page.inputValue("#dialect"), "snowflake");
  await page.context().close();
});

test("lineage: zoom and pan move the graph", async () => {
  const page = await open("#lineage");
  await page.waitForSelector("#graph .node");
  const transform = () => page.getAttribute("#graph-root", "transform");
  const t0 = await transform();
  await page.click("#zoom-in");
  const t1 = await transform();
  assert.notEqual(t1, t0);
  const box = await page.locator("#graph").boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  await page.mouse.move(box.x + box.width / 2 + 80, box.y + box.height / 2 + 40, { steps: 4 });
  await page.mouse.up();
  const t2 = await transform();
  assert.notEqual(t2, t1);
  await page.click("#zoom-fit");
  assert.notEqual(await transform(), t2);
  await page.context().close();
});

test("works on a phone-sized screen without sideways scrolling, in dark mode", async () => {
  const page = await open("", { ...devices["iPhone 13"], colorScheme: "dark" });
  await ready(page);
  await settled(page);
  assert.equal(await grain(page), "(customer_id)");
  const overflow = () => page.evaluate(() => document.scrollingElement.scrollWidth - window.innerWidth);
  assert.ok((await overflow()) <= 1, "query view scrolls sideways");
  const bg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  assert.notEqual(bg, "rgb(242, 244, 245)"); // the dark palette is applied
  await page.click("#tab-lineage");
  await page.waitForSelector("#graph .node");
  assert.ok((await overflow()) <= 1, "lineage view scrolls sideways");
  assert.ok(await page.locator("#graph .node.focus").isVisible());
  await page.context().close();
});

test("a reload restores the query that was being edited", async () => {
  const context = await browser.newContext({ viewport: { width: 1200, height: 800 } });
  const page = await context.newPage();
  await page.goto(URL_);
  await ready(page);
  await setQuery(page, "select product_id, sku from products");
  assert.equal(await grain(page), "(product_id) | (sku)");
  await page.reload();
  await ready(page);
  await settled(page);
  assert.equal(await page.evaluate(() => window.grainlint.query.editor.getValue()), "select product_id, sku from products");
  assert.equal(await grain(page), "(product_id) | (sku)");
  await context.close();
});

test("everything is loaded from the page's own origin, as plain web file types", async () => {
  const context = await browser.newContext({ viewport: { width: 1200, height: 800 } });
  const page = await context.newPage();
  const requests = [];
  page.on("request", (r) => requests.push(r.url()));
  await page.goto(URL_);
  await ready(page);
  await settled(page);
  const origin = new URL(URL_).origin;
  const outside = requests.filter((u) => !u.startsWith(origin) && !u.startsWith("blob:") && !u.startsWith("data:") && !/^https:\/\/fonts\.(googleapis|gstatic)\.com\//.test(u));
  assert.deepEqual(outside, []);
  const served = /\.(html|css|js|json|wasm|ttf|gz)$/;
  const odd = requests.filter((u) => u.startsWith(origin) && new URL(u).pathname !== "/" && !served.test(new URL(u).pathname));
  assert.deepEqual(odd, []);
  assert.ok(requests.some((u) => u.endsWith("vendor/pyodide/python_stdlib.json")));
  await context.close();
});

test("a failed analyzer start is reported, and the lineage view still works", async () => {
  const context = await browser.newContext({ viewport: { width: 1200, height: 800 } });
  await context.route("**/vendor/pyodide/**", (route) => route.abort());
  const page = await context.newPage();
  await page.goto(URL_);
  await page.waitForSelector('#engine-status[data-state="error"]', { timeout: 60_000 });
  assert.match(await page.textContent("#engine-text"), /Analyzer failed to start: could not load Pyodide/);
  await page.click("#tab-lineage");
  await page.waitForSelector("#graph .node");
  await context.close();
});

test("no console errors or failed requests in any of the above", () => {
  assert.deepEqual(problems, []);
});
