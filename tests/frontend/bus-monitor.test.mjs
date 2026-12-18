import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { after, afterEach, test } from "node:test";
import { JSDOM } from "jsdom";

const dom = new JSDOM("<!doctype html><body></body>", { url: "http://localhost/", pretendToBeVisual: true });
for (const key of ["window", "document", "HTMLElement", "customElements"]) globalThis[key] = key === "window" ? dom.window : dom.window[key];
globalThis.alert = () => {};
const { BusMonitorView } = await import("../../custom_components/myhome/frontend/panel/panel-bus-monitor-view.js");
const { BusMonitorSection } = await import("../../custom_components/myhome/frontend/panel/panel-bus-monitor.js");
customElements.define("test-native-monitor", class extends BusMonitorView {});
const tick = () => new Promise((resolve) => setImmediate(resolve));
const deferred = () => { let resolve, reject; const promise = new Promise((r, j) => { resolve = r; reject = j; }); return { promise, resolve, reject }; };
const frame = (n, extra = {}) => ({ timestamp: 100 + n, direction: "rx", raw: `*1*1*${n}##`, who: "1", what: "1", where: String(n), ...extra });
const views = [];
function mount({ history = { frames: [] }, call, subscribe } = {}) {
  const view = document.createElement("test-native-monitor"); views.push(view);
  const calls = [], streams = [];
  const hass = { config: { version: "2026.9.1" }, connection: { subscribeMessage: async (callback, request) => {
    const stream = { callback, request, stopped: false }; streams.push(stream);
    if (subscribe) return subscribe(stream);
    return () => { stream.stopped = true; };
  } }, callService: async (...args) => { calls.push(args); }, callWS: async (request) => {
    calls.push(request);
    if (call) return call(request);
    if (request.type.endsWith("/history")) return history;
    return { gateway: { model: "F454", mac_prefix: "00:03:50", host: "192.0.2.1", password: "secret", integration_version: "2.0.0b12" } };
  } };
  view.configure({ mac: "00:03:50:00:00:01", title: '<img src=x onerror="bad()">', max_frames: 3 });
  document.body.append(view); view.hass = hass;
  return { view, hass, calls, streams, root: view.shadowRoot };
}
afterEach(() => { for (const view of views.splice(0)) { view.remove(); view.disconnectedCallback(); } document.body.replaceChildren(); });
after(() => dom.window.close());

const filter = (root, id, value) => { const control = root.getElementById(id); control.value = value; control.dispatchEvent(new dom.window.Event(control.tagName === "SELECT" ? "change" : "input")); };

// Issue #275: exercise filtering through the controls, independent of module layout.
function checkAlarmFilters(root, emit) {
  const alarm = frame(1, { who: "5", what: "7", where: "42", raw: "*5*7*42##" });
  const dimension = frame(2, { who: "4", what: null, where: "8", dimension: "15", raw: "*#4*8*15*0243##" });
  emit(alarm); emit(dimension);
  const visible = () => [...root.querySelectorAll(".frame-line .col-raw")].map((el) => el.textContent);
  assert.equal(root.querySelector('.who-alarm').textContent, "Burglar Alarm");
  assert.match(root.querySelector('#filter-who option[value="5"]').textContent, /Burglar Alarm/);
  filter(root, "filter-who", "5"); assert.deepEqual(visible(), [alarm.raw]);
  filter(root, "filter-who", "all");
  for (const separator of [":", "="]) {
    for (const [key, value, expected] of [["where", "42", alarm.raw], ["what", "7", alarm.raw], ["dim", "15", dimension.raw], ["raw", "*5*", alarm.raw]]) {
      filter(root, "filter-where", `${key}${separator}${value}`);
      assert.deepEqual(visible(), [expected], `${key}${separator}${value}`);
    }
  }
  filter(root, "filter-where", "where:missing"); assert.deepEqual(visible(), []);
  filter(root, "filter-where", "");
  emit(frame(3, { who: "999", raw: "*999*1*3##" }));
  emit(frame(4, { who: "999", raw: "*999*1*4##" }));
  assert.equal(root.querySelectorAll('#filter-who option[value="999"]').length, 1);
  filter(root, "filter-who", "999"); assert.deepEqual(visible(), ["*999*1*3##", "*999*1*4##"]);
  filter(root, "filter-who", "all");
  emit(frame(5, { who: null, is_ack: true, raw: "*#*1##" }));
  emit(frame(6, { who: null, is_nack: true, raw: "*#*0##" }));
  filter(root, "filter-dir", "ack"); assert.deepEqual(visible(), ["*#*1##"]);
  filter(root, "filter-dir", "nack"); assert.deepEqual(visible(), ["*#*0##"]);
}

test("WHO 5, unknown subsystems, field searches and ACK/NACK remain available in the native monitor", async () => {
  const { root, streams } = mount(); await tick();
  checkAlarmFilters(root, streams[0].callback);
});

test("native monitor imports without Lovelace registration and retains bounded stream, filters and pause", async () => {
  assert.equal(window.customCards, undefined); assert.equal(customElements.get("myhome-openwebnet-bus-monitor"), undefined);
  const { view, root, streams } = mount({ history: { frames: [frame(1)] } }); await tick();
  assert.equal(root.querySelector(".title img"), null);
  for (const item of [frame(2, { direction: "tx" }), frame(3, { who: "2", raw: "*2*0*3##" }), frame(4, { is_nack: true, raw: "*#*0##" })]) streams[0].callback(item);
  assert.equal(view._frames.length, 3);
  filter(root, "filter-dir", "tx"); assert.equal(root.querySelectorAll(".frame-line").length, 1);
  filter(root, "filter-dir", "nack"); assert.match(root.getElementById("stream").textContent, /\*#\*0##/);
  filter(root, "filter-dir", "all"); filter(root, "filter-who", "2"); assert.equal(root.querySelectorAll(".frame-line").length, 1);
  filter(root, "filter-who", "all"); filter(root, "filter-where", "raw:*2*"); assert.equal(root.querySelectorAll(".frame-line").length, 1);
  root.getElementById("btn-pause").click(); streams[0].callback(frame(5)); assert.equal(view._frames.at(-1).timestamp, 104);
  root.getElementById("btn-pause").click(); streams[0].callback(frame(6)); assert.equal(view._frames.at(-1).timestamp, 106);
});

test("native actions scope commands, clear and sweep to the selected gateway", async () => {
  const { view, root, calls, streams } = mount(); await tick();
  streams[0].callback(frame(1)); root.getElementById("send-frame").value = "*2*0*11##";
  view._toggleArmed(true); await view._sendCustomFrame(); await view._handleSweepBus(); await view._clearBuffer();
  assert.equal(root.getElementById("send-frame").value, ""); assert.equal(view._frames.length, 0);
  for (const call of calls.filter((call) => call.type)) assert.equal(call.mac, "00:03:50:00:00:01");
  assert.ok(calls.some((call) => call.type === "myhome/bus_monitor/send" && call.frame === "*2*0*11##"));
  assert.ok(calls.some((call) => call.type === "myhome/bus_monitor/clear"));
  assert.deepEqual(calls.find(Array.isArray), ["myhome", "sweep_bus", { gateway: "00:03:50:00:00:01" }]);
  view.remove(); assert.equal(streams[0].stopped, true); assert.equal(view._timers.size, 0);
});

test("trace JSON preserves direction and excludes free-text descriptions and gateway credentials; clipboard stays available", async (context) => {
  const { view, streams } = mount(); await tick(); streams[0].callback(frame(1, { direction: "tx", description: "Light on" }));
  const blobs = [], downloads = [], opened = [];
  context.mock.method(URL, "createObjectURL", (blob) => { blobs.push(blob); return "blob:trace"; });
  context.mock.method(URL, "revokeObjectURL", () => {});
  context.mock.method(dom.window.HTMLAnchorElement.prototype, "click", function () { downloads.push(this.download); });
  context.mock.method(window, "open", (...args) => { opened.push(args); });
  let copied;
  view._copyToClipboard = async (text) => { copied = text; return true; };
  await view._handleExportTrace(); const json = JSON.parse(await blobs[0].text());
  assert.equal(json.frames[0].direction, "tx"); assert.equal("description" in json.frames[0], false);
  assert.equal("host" in json.gateway, false); assert.equal("password" in json.gateway, false);
  assert.match(downloads[0], /^myhome_trace_F454_all_.*\.json$/);
  await view._handleReportIssue(); assert.match(copied, /\*1\*1\*1##/); assert.equal(copied.includes("secret"), false);
  assert.match(opened[0][0], /issues\/new/);
});

test("old history and callbacks cannot enter a replacement connection, and clear invalidates pending history", async () => {
  const oldHistory = deferred(); const { view, hass, streams } = mount({ history: oldHistory.promise }); await tick();
  const oldCallback = streams[0].callback;
  view.hass = { ...hass, connection: { subscribeMessage: async () => () => {} }, callWS: async () => ({ frames: [frame(9)] }) };
  await tick(); oldHistory.resolve({ frames: [frame(2)] }); oldCallback(frame(3)); await tick();
  assert.deepEqual(view._frames.map((f) => f.where), ["9"]); assert.equal(streams[0].stopped, true);
  const pending = deferred(); const other = mount({ history: pending.promise }); await tick();
  await other.view._clearBuffer(); pending.resolve({ frames: [frame(1)] }); await tick(); assert.equal(other.view._frames.length, 0);
});

test("removing the monitor while a frame check is pending cancels the send", async () => {
  const pending = deferred();
  const { view, root, calls } = mount({ call: async ({ type }) =>
    type.endsWith("/check_frame") ? pending.promise : {} });
  await tick();
  view._toggleArmed(true);
  root.getElementById("send-frame").value = "*1*0*11##";
  const sending = view._sendCustomFrame();
  view.remove();
  pending.resolve({ valid: true, blocked: false });
  await sending;
  assert.equal(calls.some(({ type }) => type?.endsWith("/send")), false);
});

test("gateway reconfiguration resets capture and late export cannot download after removal", async (context) => {
  const pending = deferred(); const { view, streams } = mount({ call: (request) => request.type.endsWith("/info") ? pending.promise : { frames: [] } }); await tick();
  streams[0].callback(frame(1)); view.configure({ mac: "00:03:50:00:00:02", title: "Other" }); await tick();
  assert.equal(streams[0].stopped, true); assert.equal(streams[1].request.mac, "00:03:50:00:00:02"); assert.equal(view._frames.length, 0);
  let downloads = 0; context.mock.method(URL, "createObjectURL", () => { downloads++; });
  const exporting = view._handleExportTrace(); view.remove(); pending.resolve({ gateway: { model: "Old" } }); await exporting;
  assert.equal(downloads, 0); assert.equal(view._timers.size, 0);
});

test("native section discards late imports and retries failed imports without a registry watchdog", async () => {
  const host = document.createElement("section"); document.body.append(host);
  const pending = deferred(); const section = new BusMonitorSection(() => pending.promise);
  const args = { container: host, entry: { entry_id: "one", mac: "00:03:50:00:00:01", title: "First", monitor_available: true }, t: (k) => k, empty: (text) => text };
  const rendering = section.render(args); section.clear(); pending.resolve({ BusMonitorView }); await rendering; assert.equal(section.view, null);
  let fail = true; const retry = new BusMonitorSection(async () => { if (fail) throw new Error("network"); return { BusMonitorView }; });
  await retry.render(args); assert.equal(host.textContent, "monitorError"); fail = false; await retry.render(args);
  assert.equal(retry.view.localName, "myhome-panel-bus-monitor"); const view = retry.view; await retry.render(args); assert.equal(retry.view, view);
  retry.clear(); await retry.render({ ...args, entry: { ...args.entry, mac: "" } }); assert.equal(retry.view, null);
});

test("stream failure retries once while mounted and removal cancels its timer", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  let attempts = 0;
  const { view } = mount({ subscribe: async () => { attempts++; throw new Error("offline"); } }); await tick();
  assert.equal(attempts, 1); context.mock.timers.tick(1000); await tick(); assert.equal(attempts, 2);
  view.remove(); context.mock.timers.tick(30000); await tick(); assert.equal(attempts, 2); assert.equal(view._timers.size, 0);
});

test("legacy card adapter uses the same view, forwards version search query, and keeps both names and Lovelace configuration", async () => {
  // Resolve the HA static route to the actual local module for this Node test.
  const core = new URL("../../custom_components/myhome/frontend/panel/panel-bus-monitor-view.js", import.meta.url).href;
  const source = await readFile(new URL("../../custom_components/myhome/frontend/myhome-bus-card.js", import.meta.url), "utf8");
  assert.match(source, /const viewPath = "\/myhome_static\/panel\/panel-bus-monitor-view\.js";/);
  assert.match(source, /if \(cardUrl\.search\) viewUrl\.search = cardUrl\.search;/);
  assert.match(source, /const \{ BusMonitorView, CARD_VERSION \} = await import\(viewUrl\.href\);/);
  // Verify query-string forwarding against a real HTTP/HTTPS origin (HA Companion WebView cache-busting).
  const resolved = new URL("/myhome_static/panel/panel-bus-monitor-view.js", new URL("https://ha.local:8123/myhome_static/myhome-bus-card.js?v=deadbeef"));
  resolved.search = new URL("https://ha.local:8123/myhome_static/myhome-bus-card.js?v=deadbeef").search;
  assert.equal(resolved.href, "https://ha.local:8123/myhome_static/panel/panel-bus-monitor-view.js?v=deadbeef");
  window.customCards = [{ type: "myhome-bus-card" }, { type: "myhome-openwebnet-bus-monitor" }, { type: "unrelated-card" }];
  await import(`data:text/javascript,${encodeURIComponent(source.replace('/myhome_static/panel/panel-bus-monitor-view.js', core))}`);
  for (const tag of ["myhome-openwebnet-bus-monitor", "myhome-bus-card"]) {
    const card = document.createElement(tag); views.push(card); card.setConfig({ title: "Existing dashboard" });
    assert.equal(card._config.title, "Existing dashboard"); assert.equal(card.getCardSize(), 6);
    assert.ok(card.shadowRoot.getElementById("btn-export")); assert.ok(card.constructor.getStubConfig());
    let receive;
    document.body.append(card);
    card.hass = { connection: { subscribeMessage: async (callback) => { receive = callback; return () => {}; } }, callWS: async () => ({ frames: [] }) };
    await tick(); checkAlarmFilters(card.shadowRoot, receive);
  }
  assert.equal(window.customCards.filter((card) => card.type === "myhome-openwebnet-bus-monitor").length, 1);
  assert.equal(window.customCards.filter((card) => card.type === "myhome-bus-card").length, 0);
  assert.equal(window.customCards.filter((card) => card.type === "unrelated-card").length, 1);
});

test("Italian and regional language changes preserve monitor input, filters, capture and pause", async () => {
  const { view, root, hass, streams } = mount(); await tick();
  streams[0].callback(frame(1)); filter(root, "filter-who", "1");
  filter(root, "filter-where", "what:1"); root.getElementById("btn-pause").click();
  view._toggleArmed(true); const input = root.getElementById("send-frame"); input.value = "*1*0*11##"; input.focus(); input.setSelectionRange(2, 4);
  view.hass = { ...hass, language: "it-IT" };
  assert.equal(root.getElementById("btn-export").textContent, "💾 Esporta traccia");
  assert.equal(root.getElementById("btn-pause").textContent, "Riprendi"); assert.equal(root.getElementById("badge").textContent, "IN PAUSA");
  assert.match(root.getElementById("filter-who").selectedOptions[0].textContent, /Illuminazione/);
  assert.equal(root.getElementById("send-frame"), input); assert.equal(input.value, "*1*0*11##"); assert.equal(root.activeElement, input); assert.equal(input.selectionStart, 2);
  assert.equal(view._frames.length, 1); assert.equal(view._filterWhere, "what:1"); assert.equal(streams.length, 1);
  view.hass = { ...hass, language: "de-DE" }; assert.equal(root.getElementById("btn-export").textContent, "💾 Export Trace");
  assert.equal(input.value, "*1*0*11##");
});

test("async feedback and button completion use the current language without inserting error HTML", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const pending = deferred(); const { view, root, hass } = mount(); await tick();
  hass.callService = () => pending.promise;
  view.hass = { ...hass, language: "it" };
  const sweep = view._handleSweepBus(); assert.match(root.getElementById("btn-sweep").textContent, /Scansione in corso/);
  view.hass = { ...hass, language: "en" }; assert.match(root.getElementById("btn-sweep").textContent, /Sweeping/);
  pending.resolve(); await sweep; assert.match(root.getElementById("feedback-banner").textContent, /Bus sweep initiated/);
  view.hass = { ...hass, language: "it" }; assert.match(root.getElementById("feedback-banner").textContent, /Scansione bus avviata/);
  context.mock.timers.tick(3000); assert.equal(root.getElementById("btn-sweep").textContent, "🧹 Scansione bus");
  view.hass.callService = async () => { throw new Error('<img src=x onerror="bad()">'); };
  await view._handleSweepBus(); assert.match(root.getElementById("feedback-banner").textContent, /Scansione bus non riuscita/);
  assert.equal(root.getElementById("feedback-banner").querySelector("img"), null);

  root.getElementById("send-frame").value = "*1*0*11##";
  view.hass.callWS = async ({type}) => { if (type.endsWith("/check_frame")) return {blocked: false}; throw new Error("offline"); }; view._toggleArmed(true); await view._sendCustomFrame(); assert.match(root.getElementById("send-safety-notice").textContent, /offline/);
});

test("monitor text catalogs have matching keys and fallback, and diagnostics keep the support format", async () => {
  const { busTranslations, busText } = await import("../../custom_components/myhome/frontend/panel/panel-bus-translations.js");
  assert.deepEqual(Object.keys(busTranslations.it).sort(), Object.keys(busTranslations.en).sort());
  assert.equal(busText("it_IT", "clear"), "Svuota"); assert.equal(busText("fr", "clear"), "Clear"); assert.equal(busText("it", "missing"), "missing");
  assert.equal(busText("it", "reconnecting", { seconds: 4 }).includes("4 s"), true);
  const source = await readFile(new URL("../../custom_components/myhome/frontend/panel/panel-bus-monitor-view.js", import.meta.url), "utf8");
  const keys = [...source.matchAll(/(?:_t|_label)\("([^"$]+)"/g)].map((match) => match[1]);
  for (const key of keys) assert.ok(busTranslations.en[key], key);
  const { view, hass, root } = mount(); await tick(); view.hass = { ...hass, language: "it" };
  view._ensureWhoRegistered(999); assert.match([...root.getElementById("filter-who").options].at(-1).textContent, /Sottosistema|Diagnostica/);
  assert.match(view._generateDiagnosticPayload(), /### MyHOME Diagnostic Bundle/);
  const card = document.createElement("myhome-openwebnet-bus-monitor"); views.push(card); card.setConfig({}); card.hass = { language: "it" };
  assert.equal(card.shadowRoot.getElementById("btn-clear").textContent, "Svuota");
});

test("BusMonitorSection uses max_frames=500, preserves active trace across visibility toggles and re-renders, and clears on gateway switch", async () => {
  const host = document.createElement("section");
  document.body.append(host);
  const streams = [];
  const hass = {
    config: { version: "2026.9.1" },
    connection: {
      subscribeMessage: async (callback, request) => {
        const stream = { callback, request, stopped: false };
        streams.push(stream);
        return () => { stream.stopped = true; };
      },
    },
    callWS: async (request) => request.type.endsWith("/history") ? { frames: [] } : { gateway: { model: "F454" } },
  };
  const section = new BusMonitorSection(async () => ({ BusMonitorView }));
  section.hass = hass;
  assert.equal(section.hasView(), false);

  const gw1 = { entry_id: "gw-1", mac: "00:03:50:00:00:01", title: "Main GW", monitor_available: true };
  await section.render({ container: host, entry: gw1, t: (k) => k, empty: (text) => text });
  await tick();
  assert.equal(section.hasView(), true);
  assert.equal(section.view._maxDisplayFrames, 500);
  assert.equal(streams.length, 1);

  // Start an active trace and capture a frame.
  await section.view._handleStartTrace();
  streams[0].callback(frame(1));
  assert.equal(section.view._tracing, true);
  assert.equal(section.view._frames.length, 1);

  // Switching to Entities hides the container without tearing down the view or active trace.
  section.setVisible(host, false);
  assert.equal(host.hidden, true);
  assert.equal(section.hasView(), true);
  assert.equal(streams[0].stopped, false);

  // Frames arriving while hidden stay buffered in the active trace.
  streams[0].callback(frame(2));
  assert.equal(section.view._frames.length, 2);

  // Returning to Bus Monitor unhides, scrolls to latest, and keeps the same view and trace.
  const streamEl = section.view.shadowRoot.getElementById("stream");
  Object.defineProperty(streamEl, "scrollHeight", { value: 420, configurable: true });
  streamEl.scrollTop = 0;
  section.setVisible(host, true);
  assert.equal(host.hidden, false);
  assert.equal(streamEl.scrollTop, 420);

  // Re-rendering for the same gateway (e.g. inventory refresh or title update) keeps the trace intact.
  const mountedView = section.view;
  await section.render({ container: host, entry: { ...gw1, title: "Renamed GW" }, t: (k) => k, empty: (text) => text });
  assert.equal(section.view, mountedView);
  assert.equal(section.view._tracing, true);
  assert.equal(section.view._frames.length, 2);
  assert.match(section.view.shadowRoot.querySelector(".title").textContent, /Renamed GW/);

  // Paused stream does not jump scroll position on scrollToLatest().
  section.view._togglePause();
  streamEl.scrollTop = 50;
  section.view.scrollToLatest();
  assert.equal(streamEl.scrollTop, 50);

  // Switching to a different gateway tears down the old stream cleanly.
  const gw2 = { entry_id: "gw-2", mac: "00:03:50:00:00:02", title: "Second GW", monitor_available: true };
  await section.render({ container: host, entry: gw2, t: (k) => k, empty: (text) => text });
  await tick();
  assert.equal(streams[0].stopped, true);
  assert.notEqual(section.view, mountedView);
  assert.equal(section.view._maxDisplayFrames, 500);
  assert.equal(section.view._frames.length, 0);

  section.clear();
  assert.equal(section.hasView(), false);
  assert.equal(streams[1].stopped, true);
});

test("BusMonitorSection ignores duplicate render while async view import is still in flight", async () => {
  const host = document.createElement("section");
  document.body.append(host);
  const pending = deferred();
  let loads = 0;
  const section = new BusMonitorSection(() => { loads++; return pending.promise; });
  const entry = { entry_id: "gw-1", mac: "00:03:50:00:00:01", title: "Main GW", monitor_available: true };
  const args = { container: host, entry, t: (k) => k, empty: (text) => text };
  const first = section.render(args);
  const second = section.render(args);
  pending.resolve({ BusMonitorView });
  await Promise.all([first, second]);
  assert.equal(loads, 1);
  assert.equal(section.hasView(), true);
  section.clear();
});

test("panel Bus Monitor uses responsive tall stream height while standalone card keeps 280px default and 2.1.0b1 version", async () => {
  const viewSrc = await readFile(new URL("../../custom_components/myhome/frontend/panel/panel-bus-monitor-view.js", import.meta.url), "utf8");
  const cardSrc = await readFile(new URL("../../custom_components/myhome/frontend/myhome-bus-card.js", import.meta.url), "utf8");
  const sectionSrc = await readFile(new URL("../../custom_components/myhome/frontend/panel/panel-bus-monitor.js", import.meta.url), "utf8");
  assert.match(viewSrc, /const CARD_VERSION = "2\.1\.0b1";/);
  assert.match(viewSrc, /height:\s*var\(--myhome-bus-stream-height,\s*280px\);/);
  assert.match(viewSrc, /:host\(myhome-panel-bus-monitor\)\s*\.stream-container\s*\{\s*height:\s*var\(--myhome-bus-stream-height,\s*clamp\(380px,\s*52vh,\s*680px\)\);/);
  assert.match(viewSrc, /@media \(max-width: 600px\)[\s\S]*:host\(myhome-panel-bus-monitor\)\s*\.stream-container/);
  assert.match(cardSrc, /class MyHomeBusCard extends BusMonitorView/);
  assert.doesNotMatch(sectionSrc, /\.innerHTML\s*(?:\+=|=)/, "panel-bus-monitor.js must avoid innerHTML sinks");
});

test("BusMonitorSection and BusMonitorView reconnect() retries disconnected backoff immediately without clearing trace", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const host = document.createElement("section");
  document.body.append(host);
  let attempts = 0;
  let shouldFail = true;
  const streams = [];
  const hass = {
    config: { version: "2026.9.1" },
    connection: {
      subscribeMessage: async (callback, request) => {
        attempts++;
        if (shouldFail) throw new Error("offline");
        const stream = { callback, request, stopped: false };
        streams.push(stream);
        return () => { stream.stopped = true; };
      },
    },
    callWS: async () => ({ frames: [] }),
  };
  const section = new BusMonitorSection(async () => ({ BusMonitorView }));
  section.hass = hass;
  assert.equal(section.reconnect(), false, "no-op before mount");

  await section.render({
    container: host,
    entry: { entry_id: "gw-1", mac: "00:03:50:00:00:01", title: "Main GW", monitor_available: true },
    t: (k) => k,
  });
  await tick();
  assert.equal(attempts, 1);
  assert.equal(section.view._connectionStatus, "disconnected");
  assert.equal(section.view._retryDelay, 2000);
  assert.ok(section.view._retryTimeout !== null);
  // Seed buffered frames to ensure reconnect() is non-destructive.
  section.view._frames = [frame(1)];
  section.view._tracing = true;

  // Backoff timer would wait 2s; reconnect() cancels it, resets delay to 1000, and reconnects immediately.
  shouldFail = false;
  assert.equal(section.reconnect(), true);
  assert.equal(section.view._retryTimeout, null);
  assert.equal(section.view._timers.size, 0);
  await tick();
  assert.equal(attempts, 2);
  assert.equal(section.view._connectionStatus, "connected");
  assert.equal(section.view._retryDelay, 1000);
  assert.equal(section.view._frames.length, 1);
  assert.equal(section.view._tracing, true);

  // Already connected: reconnect() is a no-op.
  assert.equal(section.reconnect(), false);
  assert.equal(attempts, 2);

  // Paused or unauthorized states: reconnect() is a no-op.
  section.view._unsub();
  section.view._unsub = null;
  section.view._connectionStatus = "paused";
  assert.equal(section.reconnect(), false);
  section.view._connectionStatus = "unauthorized";
  assert.equal(section.reconnect(), false);

  // Safe empty state escapes HTML payloads without innerHTML.
  section.clear();
  await section.render({
    container: host,
    entry: { entry_id: "gw-1", mac: "", title: "Main GW", monitor_available: false },
    t: () => '<img src=x onerror="bad()">',
  });
  assert.equal(host.querySelector("img"), null);
  assert.equal(host.querySelector(".empty h2").textContent, '<img src=x onerror="bad()">');
});

test("BusMonitorSection clears _loading when container disconnects mid-load and remounts for the same key", async () => {
  const host = document.createElement("section");
  document.body.append(host);
  const firstLoad = deferred();
  const secondLoad = deferred();
  const thirdLoad = deferred();
  const loads = [firstLoad.promise, secondLoad.promise, thirdLoad.promise];
  let loadCalls = 0;
  const section = new BusMonitorSection(() => {
    const promise = loads[loadCalls++];
    return promise;
  });
  const entry = { entry_id: "gw-1", mac: "00:03:50:00:00:01", title: "Main GW", monitor_available: true };
  const args = { container: host, entry, t: (k) => k };

  // Success path: container disconnects while _loadView() is in flight without clear().
  const disconnectedSuccess = section.render(args);
  assert.equal(section._loading, true);
  host.remove();
  firstLoad.resolve({ BusMonitorView });
  await disconnectedSuccess;
  assert.equal(section._loading, false, "_loading must not stay latched after disconnected resolve");
  assert.equal(section.view, null);

  // Reconnect container and render the exact same key: must not be blocked and must mount cleanly.
  document.body.append(host);
  const remount = section.render(args);
  secondLoad.resolve({ BusMonitorView });
  await remount;
  assert.equal(loadCalls, 2);
  assert.equal(section._loading, false);
  assert.equal(section.hasView(), true);

  // Error path: container disconnects mid-load and _loadView() rejects; subsequent render still works.
  section.clear();
  const failingLoad = deferred();
  loads[2] = failingLoad.promise;
  const disconnectedFailure = section.render(args);
  host.remove();
  failingLoad.reject(new Error("network"));
  await disconnectedFailure;
  assert.equal(section._loading, false);
  assert.equal(section.view, null);

  document.body.append(host);
  loads.push(Promise.resolve({ BusMonitorView }));
  await section.render(args);
  assert.equal(loadCalls, 4);
  assert.equal(section._loading, false);
  assert.equal(section.hasView(), true);
  section.clear();
});

test("BusMonitorSection superseded in-flight load cannot clobber a newer load's _loading flag", async () => {
  const host = document.createElement("section");
  document.body.append(host);
  const entry1 = { entry_id: "gw-1", mac: "00:03:50:00:00:01", title: "First GW", monitor_available: true };
  const entry2 = { entry_id: "gw-2", mac: "00:03:50:00:00:02", title: "Second GW", monitor_available: true };
  const load1 = deferred();
  const load2 = deferred();
  const load3 = deferred();
  const load4 = deferred();
  const queue = [load1.promise, load2.promise, load3.promise, load4.promise];
  let loadCalls = 0;
  const section = new BusMonitorSection(() => queue[loadCalls++]);

  // Start load #1, then clear() and start load #2 before load #1 settles.
  const first = section.render({ container: host, entry: entry1, t: (k) => k });
  assert.equal(section._loading, true);
  section.clear();
  const second = section.render({ container: host, entry: entry2, t: (k) => k });
  assert.equal(section._loading, true);

  // Load #1 resolves late: must NOT clear load #2's _loading flag or mount entry1.
  load1.resolve({ BusMonitorView });
  await first;
  assert.equal(section._loading, true, "stale load must not clear active load's _loading");
  assert.equal(section.view, null);

  // A duplicate render for entry2 while load #2 is still pending must still be ignored.
  await section.render({ container: host, entry: entry2, t: (k) => k });
  assert.equal(loadCalls, 2);

  load2.resolve({ BusMonitorView });
  await second;
  assert.equal(section._loading, false);
  assert.equal(section.hasView(), true);
  assert.match(section.view.shadowRoot.querySelector(".title").textContent, /Second GW/);

  // Same race when the superseded load rejects, plus superseding across a replaced container.
  section.clear();
  const staleHost = document.createElement("section");
  document.body.append(staleHost);
  const third = section.render({ container: staleHost, entry: entry1, t: (k) => k });
  staleHost.remove();
  const freshHost = document.createElement("section");
  document.body.append(freshHost);
  const fourth = section.render({ container: freshHost, entry: entry1, t: (k) => k });
  assert.equal(loadCalls, 4, "a new container must supersede a load on a different container");
  load3.reject(new Error("stale failure"));
  await third;
  assert.equal(section._loading, true, "stale rejection must not clear active load's _loading");
  load4.resolve({ BusMonitorView });
  await fourth;
  assert.equal(section._loading, false);
  assert.equal(freshHost.contains(section.view), true);
  section.clear();
});
