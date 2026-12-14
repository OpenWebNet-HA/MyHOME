/**
 * Why the Calibration tab closes: a photograph (fetta 61k, 13 Dec 2026). The tab never closes itself: the panel
 * (`myhome-panel.js`) or Home Assistant clears it or draws it again, and the tab tells why from what it sees. Every cell is
 * one cause × one state, driven with the order of events the panel and Home Assistant really follow, and records what
 * the user and Home Assistant get:
 * - `sent`: the commands to Home Assistant with their arguments (no heartbeat: `hb` counts them), Home Assistant's
 *   services, and the session's subscriptions (`sub:` / `unsub:`);
 * - `beat`: whether the wizard's heartbeats still run once the cause is over (null: no session);
 * - `where` (the panel's view: `away` once removed, `devices`, `bus`, `filtered`, the list, a cover's details `page`, or
 *   the wizard's screen), `q` (the question in view: `nav` «Calibrazione in corso», `exit` «Esci senza salvare?»);
 * - the history (`hist`: what was done to it, in order: `push`, `replace`, `back`, `forward`; `layer`: the flow's own
 *   entry is the current one; `url`), the focus;
 * - `row`: the cover's row in the list (its badge and its session's button), where the list shows; `back`: the same
 *   row once back on the Calibration tab, where the panel moved elsewhere and is still on the page;
 * - `phase` and `present`: the session in Home Assistant, its owner present or not.
 * The cells the findings of round 6 changed (fetta 61k) are listed before the matrix runs: a new connection or Home
 * Assistant's own close with «Calibrazione in corso» open decides nothing (kept, the question answered «Resta»).
 */
import assert from "node:assert/strict";
import { after, afterEach, describe, test } from "node:test";

import { dom, holdVerbs, mount, move, reset, settle, tick, waitFor } from "./wizard-harness.mjs";
import { coverInventory } from "./fake-calibration.mjs";

afterEach(reset);
after(() => dom.window.close());

const ACTION = "myhome/cover_calibration/action";
const SKIP = ["id", "type", "action", "session_id", "sequence", "screen", "entry_id", "attachment", "client_id", "revision", "control"];
const args = (message) => Object.entries(message).filter(([key]) => !SKIP.includes(key)).map(([key, value]) => `${key}=${JSON.stringify(value)}`).sort().join(",");

/**
 * The covers on gateway «one», a light (another WHO category, so a category may take the Calibration tab away), and a
 * second gateway «zero». `second`: «zero» listed first, the covers' gateway is not the first one.
 */
function inventory({ second = false } = {}) {
  const data = coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"]]);
  data.entities.push({ entity_id: "light.hall", entry_id: "one", domain: "light", who: "1", name: null, original_name: "Hall light",
    device_id: null, area_id: "living", unique_id: "uid-light.hall", address: { raw: "11", a: "1", pl: "1", interface: null } });
  const other = { entry_id: "zero", title: "Other", mac: "00:03:50:00:00:02", model: "F454", host: "192.0.2.2", state: "loaded", connected: true, monitor_available: true };
  if (second) data.gateways.unshift(other); else data.gateways.push(other);
  return data;
}

/** Everything sent from now on (`backend.hass` is the object every connection and every new panel starts from). */
function record(backend) {
  const sent = [], hass = backend.hass, callWS = hass.callWS, callService = hass.callService, subscribe = hass.connection.subscribeMessage;
  sent.hb = 0;
  hass.callWS = (message) => {
    // The bus monitor (its own tab) is not the subject here: answered empty, never recorded.
    if (message.type.startsWith("myhome/bus_monitor/")) return Promise.resolve({ frames: [] });
    if (message.type === ACTION && message.action === "heartbeat") sent.hb++;
    else if (message.type === ACTION) { const extra = args(message); sent.push(`${message.action === "show" ? `show:${message.screen?.code ?? ""}` : message.action}${extra ? `(${extra})` : ""}`); }
    else if (!/overview|inventory/.test(message.type)) sent.push(message.type.replace("myhome/", ""));
    return callWS(message);
  };
  hass.callService = (domain, service, data) => { sent.push(`${domain}.${service}`); return callService(domain, service, data); };
  hass.connection.subscribeMessage = async (callback, message) => {
    if (message.type.startsWith("myhome/bus_monitor/")) return () => {};
    const kind = message.type.replace("myhome/cover_calibration/", ""), calibration = kind !== message.type, extra = args(message);
    if (calibration) sent.push(`sub:${kind}${extra ? `(${extra})` : ""}`);
    const unsubscribe = await subscribe.call(hass.connection, callback, message);
    return calibration && typeof unsubscribe === "function" ? () => { sent.push(`unsub:${kind}`); return unsubscribe(); } : unsubscribe;
  };
  // The history, as it is moved (its length is capped by the browser: what is done to it says more).
  sent.history = [];
  for (const name of ["pushState", "replaceState", "back", "forward"]) {
    const original = Object.getPrototypeOf(window.history)[name];
    window.history[name] = function (...rest) { sent.history.push(name.replace("State", "")); return original.apply(this, rest); };
  }
  return sent;
}
/** The history's own methods again. */
const unrecord = () => { for (const name of ["pushState", "replaceState", "back", "forward"]) delete window.history[name]; };

const wizard = (panel) => panel._calibrationTab._wizard;
const devices = (c) => c.root.querySelector('[data-action="cover-view"][data-id="devices"]');
const wiz = (c) => c.tab()?.querySelector(".wiz") ?? null;
const navButton = (c, id) => wiz(c)?.querySelector(`.wiz-nav-dialog:not([hidden]) [data-wiz="${id}"]`);
const asking = (c) => !!wiz(c)?.querySelector(".wiz-nav-dialog:not([hidden])");

// ---------- states ----------

async function toBasic(c) {
  c.backend.hass.states["cover.living_one"] = { state: "closed", attributes: { current_position: 0 } };
  await c.startFor("cover.living_one", "base");
  const radio = c.wiz().querySelector('input[name="slats"][value="no"]');
  radio.checked = true; radio.dispatchEvent(new Event("change", { bubbles: true })); await tick();
}
async function toRest(c) {
  await c.startFor("cover.living_one");
  await c.press("begin"); await move(c.backend); await c.press("endpoint"); c.backend.stopped(); await tick();
  assert.equal(c.code(), "A-06");
}
async function toC11(c) {
  await toBasic(c); await c.press("begin"); await c.press("already-closed"); await settle();
  assert.deepEqual([c.code(), c.backend.session.phase, c.backend.session._moved], ["C-11", "confirm_closed", false]);
}
async function toRun(c) {
  await c.startFor("cover.living_one"); await c.press("begin"); await tick();
  assert.equal(c.code(), "A-04");
}
async function toS01(c) {
  await toRun(c);
  c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
  assert.deepEqual([c.code(), c.backend.session.phase], ["S-01", "interrupted"]);
}
async function toCheck(c) {
  const { backend, press, type, startFor } = c;
  backend.realisticCheck = true;
  await startFor("cover.living_one");
  await press("begin"); await move(backend); await press("endpoint"); backend.stopped(); await tick();
  await press("ack:lift"); await press("next"); await move(backend, { seconds: 4.4 }); await press("lift"); backend.stopped(); await tick();
  await type("3"); await move(backend); await press("endpoint"); backend.stopped(); await tick();
  await press("next"); await move(backend, { seconds: 22.2 }); await press("endpoint"); backend.stopped(); await tick();
  await type("198"); await press("ack:ascent");
  await press("next"); await move(backend, { seconds: 21.7 }); await press("endpoint"); backend.stopped(); await tick();
  await press("ack:descent"); await press("ack:readings"); await move(backend, { auto: true, stop: true });
  await type("97"); await move(backend, { seconds: 24 }); await press("endpoint"); backend.stopped(); await tick();
  await move(backend, { auto: true, stop: true }); await type("101");
  await press("check-start"); await tick(6);
  backend.started(); backend.tick(5); backend.emit(); await tick();
  assert.equal(c.code(), "A-30");
}

const STATES = {
  /** The list, no wizard. */
  none: async () => {},
  /** A cover's details open over the list. */
  details: async (c) => { c.tab().querySelector('[data-action="cal-tab-toggle"]').click(); await settle(); assert.ok(c.panel._calibrationTab._page); },
  /** The wizard open, no session yet (A-03). */
  before: async (c) => { await c.startFor("cover.living_one"); assert.equal(c.code(), "A-03"); },
  /** At rest, nothing moved yet (C-11 after «È già chiusa»). */
  c11: { mount: { slowHome: true }, reach: toC11 },
  /** At rest after a movement (A-06). */
  rest: toRest,
  /** The motor on in a run (A-04). */
  run: toRun,
  /** The basic calibration's first close (C-04). */
  firstClose: { mount: { slowHome: true }, reach: async (c) => { await toBasic(c); await c.press("begin"); assert.equal(c.code(), "C-04"); } },
  /** The check of the model (A-30), the motor on. */
  check: toCheck,
  /** S-01 of this tab's own session. */
  s01: toS01,
  /** S-01 left with «Torna all'elenco»: the list, the session kept to resume. */
  s01kept: async (c) => {
    await toS01(c);
    c.wiz().querySelector('.wiz-actions [data-wiz="close"]').click(); await settle(); await settle();
    assert.deepEqual([wiz(c), c.backend.session.phase], [null, "interrupted"]);
  },
  /** The same S-01 resumed from its row («Riprendi»). */
  s01back: async (c) => {
    await STATES.s01kept(c);
    c.tab().querySelector('[data-action="cal-tab-session"]').click(); await settle(); await settle();
    assert.equal(c.code(), "S-01");
  },
  /** S-01 interrupted under «Calibrazione in corso» (a Stop from elsewhere while the question waits). */
  s01q: async (c) => { await toRest(c); devices(c).click(); await settle(); c.backend.stopFromElsewhere(); await settle(); assert.ok(asking(c)); },
  /** S-06: Home Assistant ended the session. */
  s06: async (c) => { await toRest(c); wizard(c.panel)._gateway._engine._expired = true; wizard(c.panel)._render(); assert.equal(c.code(), "S-06"); },
  /** A run another device took over: this tab only follows. */
  reader: async (c) => { await toRun(c); c.backend.takenElsewhere(); await tick(); assert.equal(wizard(c.panel)._gateway.view.read_only, true); },
  /** «Calibrazione in corso» waiting, after a movement (A-06). */
  nav: async (c) => { await toRest(c); devices(c).click(); await settle(); assert.ok(asking(c)); },
  /** «Calibrazione in corso» waiting, nothing moved yet (C-11). */
  navC11: { mount: { slowHome: true }, reach: async (c) => { await toC11(c); devices(c).click(); await settle(); assert.ok(asking(c)); } },
  /** An exit already under way: «Esci senza salvare», its cancel not answered yet (answered after the cause). */
  exiting: async (c) => {
    await toRest(c);
    c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
    c.release = holdVerbs(c.backend, ["cancel"]);
    await c.press("leave"); await settle();
  },
};

// ---------- causes ----------

/** Home Assistant's other page: its router writes the address, says so, then removes the panel's element. */
function otherPage(c) {
  window.history.pushState(null, "", "/lovelace/0");
  window.dispatchEvent(new Event("location-changed"));
  c.panel.remove();
}
/** To the Devices tab, «Esci e riprendi dopo» if the question opens. */
async function toDevices(c) {
  devices(c).click(); await settle();
  if (asking(c)) { navButton(c, "nav-later").click(); await settle(); await settle(); }
}
/** The question's answers: asked from another tab first where it is not already open. */
const answer = (id) => async (c) => {
  if (!asking(c)) { devices(c).click(); await settle(); }
  navButton(c, id).click();
};
const entity = (c) => c.panel._data.entities.find((item) => item.entity_id === "cover.living_one");

const CAUSES = {
  "nav-stay": answer("nav-stay"),
  "nav-later": answer("nav-later"),
  "nav-discard": answer("nav-discard"),
  /** Another tab of the panel (Devices). */
  tab: (c) => devices(c).click(),
  /** Another gateway from the panel's menu. */
  gateway: (c) => c.root.querySelector('[data-action="select-gateway"][data-id="zero"]').click(),
  /** Another gateway by the browser's Back/Forward (an entry with another `entry_id`). */
  "gateway-back": async () => {
    window.history.pushState(null, "", "/myhome?entry_id=zero");
    window.dispatchEvent(new window.PopStateEvent("popstate", { state: null }));
    await new Promise((resolve) => setTimeout(resolve, 20));
  },
  /** A category that takes the Calibration tab away (the lights only). */
  "filter-out": (c) => c.root.querySelector('[data-action="select-who"][data-who="1"]').click(),
  /** A filter that keeps the Calibration tab in view (the covers' type). */
  "filter-in": (c) => { const field = c.root.getElementById("category"); field.value = "cover"; field.dispatchEvent(new Event("change", { bubbles: true })); },
  /** The bus monitor. */
  bus: (c) => c.root.querySelector('[data-view="bus"]').click(),
  /** Another page of Home Assistant, the address without a gateway. */
  page: otherPage,
  /** The same, with the gateway (the first one) in the address. */
  "page-entry": otherPage,
  /** The same, with a gateway that is not the first one in the address. */
  "page-second": otherPage,
  /** Home Assistant draws the panel again on the same page (a new element). */
  redraw: (c) => {
    c.panel.remove();
    const again = document.createElement("myhome-panel");
    again.hass = c.backend.hass;
    document.body.append(again);
    c.again = again;
  },
  /** The shell rebuilt (another language). */
  shell: (c) => { c.panel.hass = { ...c.panel.hass, language: "it" }; },
  /** Home Assistant hands the panel another connection. */
  conn: (c) => { c.panel.hass = { ...c.backend.hass, connection: { ...c.backend.hass.connection } }; },
  /** Home Assistant hides the panel (its element removed after 5 minutes hidden) and shows it again (the same element). */
  hidden: async (c) => { c.panel.remove(); await settle(); await settle(); document.body.append(c.panel); },
  /** The Devices tab's «Nuova misura guidata» (`requestWizard`), from Devices. */
  "request-wizard": async (c) => { await toDevices(c); c.panel._openCalibrationWizard(entity(c)); },
  /** The Devices tab opens a cover's card here (`requestCover`), from Devices. */
  "request-cover": async (c) => { await toDevices(c); c.panel._openCalibrationCover(entity(c)); },
  /** The panel's Settings link; once the address moved, Home Assistant removes the panel. */
  settings: async (c) => {
    c.root.querySelector("a.button.ghost").click(); await settle();
    if (window.location.pathname !== "/myhome") c.panel.remove();
  },
  /** The Settings link asked «Calibrazione in corso»; the user goes to another page of Home Assistant meanwhile. */
  "settings-page": async (c) => {
    c.root.querySelector("a.button.ghost").click(); await settle();
    assert.ok(asking(c), "«Calibrazione in corso» open");
    otherPage(c);
  },
};

// ---------- what a cell sees ----------

const describeElement = (element) => !element ? null : [element.tagName.toLowerCase(), element.dataset?.wiz && `wiz=${element.dataset.wiz}`,
  element.dataset?.action && `act=${element.dataset.action}`, element.id && `#${element.id}`].filter(Boolean).join("");

function where(panel) {
  if (!panel?.isConnected) return "away";
  if (panel._view === "bus") return "bus";
  if (panel._coverView !== "calibration") return panel._coverView;
  const tab = panel.shadowRoot.getElementById("cover-calibration-tab");
  if (!tab) return "filtered";
  const wiz = tab.querySelector(".wiz");
  if (wiz) return wiz.dataset.code;
  return panel._calibrationTab._page ? "page" : panel._calibrationTab._mode.kind;
}
function row(panel) {
  const tab = ["list", "page"].includes(where(panel)) ? panel.shadowRoot.getElementById("cover-calibration-tab") : null;
  const line = tab?.querySelector('.cal-row[data-entity="cover.living_one"]');
  if (!line) return null;
  return [line.querySelector(".cal-badge")?.textContent.trim(), line.querySelector('[data-action="cal-tab-session"]')?.textContent.trim()].filter(Boolean).join(" | ");
}

function look(c, sent, { panel, beating }) {
  const root = panel?.isConnected ? panel.shadowRoot : null, wiz = root?.getElementById("cover-calibration-tab")?.querySelector(".wiz");
  let present = null;
  try { present = c.backend.session ? c.backend.view().owner_present : null; } catch { present = "?"; }
  return {
    sent: [...sent], hb: sent.hb, beat: beating(),
    where: where(panel),
    q: !wiz ? null : wiz.querySelector(".wiz-nav-dialog:not([hidden])") ? "nav" : wiz.querySelector(".wiz-dialog:not(.wiz-nav-dialog):not([hidden])") ? "exit" : null,
    hist: sent.history.join(","), layer: !!window.history.state?.myhomeCalibration, url: window.location.pathname + window.location.search,
    focus: describeElement(root?.activeElement),
    row: row(panel),
    phase: c.backend.session?.phase ?? null, present,
  };
}

/** Back on the Calibration tab, where the panel moved elsewhere on the page and still offers it: the cover's row. */
async function back(panel) {
  if (!panel?.isConnected || panel._view !== "entities" || panel._coverView === "calibration") return null;
  const button = panel.shadowRoot.querySelector('[data-action="cover-view"][data-id="calibration"]');
  if (!button) return null;
  button.click(); await settle(); await settle();
  return row(panel);
}

/** One cell. `expect`: what it sees (see the file's head). */
function cell(cause, state, expect) {
  const entry = typeof STATES[state] === "function" ? { reach: STATES[state] } : STATES[state];
  test(`${cause} × ${state}`, async () => {
    // The covers' gateway not the first one: in the address from the start (the panel opens on it).
    if (cause === "page-second") window.history.replaceState(null, "", "/myhome?entry_id=one");
    const c = await mount({ ...(entry.mount || {}), inventory: inventory({ second: cause === "page-second" }) });
    // Recorded from the start (a subscription's end is seen only if its start was), reported from the cause on.
    const sent = record(c.backend);
    let seen;
    try {
      if (cause === "page-entry") { c.root.querySelector('[data-action="select-gateway"][data-id="one"]').click(); await settle(); }
      await entry.reach(c);
      await settle();
      const gateway = wizard(c.panel)?._gateway;
      const beating = () => (gateway?.view || gateway?.lastView ? !!gateway._engine?._heartbeat : null);
      sent.length = 0; sent.hb = 0; sent.history.length = 0;
      await CAUSES[cause](c);
      await settle(); await settle();
      if (c.release) { c.release(); await settle(); await settle(); }
      const panel = c.again?.isConnected ? c.again : c.panel;
      seen = look(c, sent, { panel, beating });
      seen.back = await back(panel);
    } finally {
      // The panels go, and whatever they still had on their way (a history entry going a tick later, a question
      // answered by the removal) is over before the next cell starts from a clean address.
      for (const element of document.querySelectorAll("myhome-panel")) element.remove();
      await new Promise((resolve) => setTimeout(resolve, 60)); await settle();
      unrecord();
    }
    if (!expect) assert.fail(`${cause} × ${state}: ${JSON.stringify(seen)}`);
    assert.deepEqual(seen, expect);
  });
}

// ---------- the matrix ----------
const ALL = Object.keys(STATES);
const APPLY = {
  "nav-stay": ["c11", "rest", "check", "s01q", "nav", "navC11"],
  "nav-later": ["c11", "rest", "check", "s01q", "nav", "navC11"],
  "nav-discard": ["c11", "rest", "check", "s01q", "nav", "navC11"],
  tab: ALL, gateway: ALL, "gateway-back": ["none", "details", "c11", "rest", "run", "s01", "nav"],
  "filter-out": ALL, "filter-in": ["none", "details", "c11", "rest", "run", "s01", "nav", "exiting"],
  bus: ["none", "rest", "run", "s01", "nav", "reader"],
  page: ALL, "page-entry": ["none", "details", "c11", "rest", "run", "s01", "nav"], "page-second": ["none", "c11", "rest", "run", "s01", "nav"],
  redraw: ALL, shell: ALL, conn: ALL, hidden: ALL,
  "request-wizard": ["none", "s01kept", "c11", "rest", "s06"], "request-cover": ["none", "s01kept", "rest"],
  settings: ["none", "c11", "rest", "run", "s01", "nav"], "settings-page": ["c11", "rest"],
};
/**
 * What each cell sees today (`ceaacdf4` → 61j, `3834ce59`). Fetta 61n (an exit's cancel on its way holds the gateway
 * in every list of the page, which reads it again once the cancel is over): one read fewer in the cells that stop and
 * cancel or cancel at S-01 or under «Esci senza salvare» (`tab`, `gateway`, `gateway-back`, `filter-out`, `filter-in`,
 * `bus`, `settings` × `run`, `firstClose`, `s01`, `s01back`, `exiting`): the read while the cancel travelled is gone,
 * the one after it stays (`back` unchanged).
 */
const EXPECT = {
  "bus × nav": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "bus × none": { sent: [], hb: 0, beat: null, where: "bus", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: null },
  "bus × reader": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "bus", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "starting_close", present: true, back: null },
  "bus × rest": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "bus × run": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "bus", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "bus × s01": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "bus", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "conn × before": { sent: ["cover_profiles/read", "cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: null, present: null, back: null },
  "conn × c11": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "confirm_closed", present: false, back: null },
  "conn × check": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "opening", present: false, back: null },
  "conn × details": { sent: ["cover_profiles/read", "cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: null, present: null, back: null },
  "conn × exiting": { sent: ["cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: "cancelled", present: true, back: null },
  "conn × firstClose": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "rehoming", present: false, back: null },
  "conn × nav": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "conn × navC11": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "confirm_closed", present: false, back: null },
  "conn × none": { sent: ["cover_profiles/read", "cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: null, present: null, back: null },
  "conn × reader": { sent: ["detach", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · a tab is guiding it | Follow", phase: "starting_close", present: true, back: null },
  "conn × rest": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "conn × run": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "starting_close", present: false, back: null },
  "conn × s01": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "conn × s01back": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:resume", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "conn × s01kept": { sent: ["cover_profiles/read", "cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "conn × s01q": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "conn × s06": { sent: ["detach", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "filter-in × c11": { sent: [], hb: 0, beat: true, where: "C-11", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "confirm_closed", present: true, back: null },
  "filter-in × details": { sent: [], hb: 0, beat: null, where: "page", q: null, hist: "", layer: true, url: "/myhome", focus: "div", row: "To calibrate", phase: null, present: null, back: null },
  "filter-in × exiting": { sent: ["cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: "cancelled", present: true, back: null },
  "filter-in × nav": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "filter-in × none": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: null, present: null, back: null },
  "filter-in × rest": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "filter-in × run": { sent: ["stop", "cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: "cancelled", present: true, back: null },
  "filter-in × s01": { sent: ["cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: "cancelled", present: true, back: null },
  "filter-out × before": { sent: [], hb: 0, beat: null, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: null },
  "filter-out × c11": { sent: [], hb: 0, beat: true, where: "C-11", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "confirm_closed", present: true, back: null },
  "filter-out × check": { sent: ["stop"], hb: 0, beat: true, where: "A-30", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "review", present: true, back: null },
  "filter-out × details": { sent: [], hb: 0, beat: null, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: null },
  "filter-out × exiting": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "filter-out × firstClose": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "filter-out × nav": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "filter-out × navC11": { sent: [], hb: 0, beat: true, where: "C-11", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "confirm_closed", present: true, back: null },
  "filter-out × none": { sent: [], hb: 0, beat: null, where: "filtered", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: null },
  "filter-out × reader": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "starting_close", present: true, back: null },
  "filter-out × rest": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "filter-out × run": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "filter-out × s01": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "filter-out × s01back": { sent: ["cancel", "unsub:resume"], hb: 0, beat: false, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "filter-out × s01kept": { sent: [], hb: 0, beat: null, where: "filtered", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: null, phase: "interrupted", present: false, back: null },
  "filter-out × s01q": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "filter-out × s06": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "filtered", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "briefing", present: false, back: null },
  "gateway × before": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: null, present: null, back: null },
  "gateway × c11": { sent: [], hb: 0, beat: true, where: "C-11", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "confirm_closed", present: true, back: null },
  "gateway × check": { sent: ["stop"], hb: 0, beat: true, where: "A-30", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "review", present: true, back: null },
  "gateway × details": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: null, present: null, back: null },
  "gateway × exiting": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "gateway × firstClose": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "gateway × nav": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "gateway × navC11": { sent: [], hb: 0, beat: true, where: "C-11", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "confirm_closed", present: true, back: null },
  "gateway × none": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: null, present: null, back: null },
  "gateway × reader": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "starting_close", present: true, back: null },
  "gateway × rest": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "gateway × run": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "gateway × s01": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "gateway × s01back": { sent: ["cancel", "unsub:resume"], hb: 0, beat: false, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "gateway × s01kept": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "interrupted", present: false, back: null },
  "gateway × s01q": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "gateway × s06": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "replace,replace", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "briefing", present: false, back: null },
  "gateway-back × c11": { sent: [], hb: 0, beat: true, where: "C-11", q: null, hist: "push,push,push", layer: true, url: "/myhome", focus: "buttonwiz=run:open", row: null, phase: "confirm_closed", present: true, back: null },
  "gateway-back × details": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "push", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: null, present: null, back: null },
  "gateway-back × nav": { sent: [], hb: 0, beat: true, where: "A-06", q: null, hist: "push,push,push", layer: true, url: "/myhome", focus: "buttonwiz=ack:lift", row: null, phase: "briefing", present: true, back: null },
  "gateway-back × none": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "push", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: null, present: null, back: null },
  "gateway-back × rest": { sent: [], hb: 0, beat: true, where: "A-06", q: null, hist: "push,push,push", layer: true, url: "/myhome", focus: "buttonwiz=ack:lift", row: null, phase: "briefing", present: true, back: null },
  "gateway-back × run": { sent: ["stop", "cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "push,push,back", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "gateway-back × s01": { sent: ["cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "push,push,back", layer: false, url: "/myhome?entry_id=zero", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "hidden × before": { sent: ["cover_profiles/read", "cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: null, present: null, back: null },
  "hidden × c11": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "confirm_closed", present: false, back: null },
  "hidden × check": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "opening", present: false, back: null },
  "hidden × details": { sent: ["cover_profiles/read", "cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: null, present: null, back: null },
  "hidden × exiting": { sent: ["cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: "cancelled", present: true, back: null },
  "hidden × firstClose": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "rehoming", present: false, back: null },
  "hidden × nav": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "hidden × navC11": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "confirm_closed", present: false, back: null },
  "hidden × none": { sent: ["cover_profiles/read", "cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: "To calibrate", phase: null, present: null, back: null },
  "hidden × reader": { sent: ["detach", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · a tab is guiding it | Follow", phase: "starting_close", present: true, back: null },
  "hidden × rest": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "hidden × run": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "starting_close", present: false, back: null },
  "hidden × s01": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "hidden × s01back": { sent: ["detach(keep=true)", "unsub:resume", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "hidden × s01kept": { sent: ["cover_profiles/read", "cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "hidden × s01q": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "hidden × s06": { sent: ["detach", "unsub:start", "cover_profiles/read", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "nav-discard × c11": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "nav-discard × check": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "nav-discard × nav": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "nav-discard × navC11": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "nav-discard × rest": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "nav-discard × s01q": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "nav-later × c11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "confirm_closed", present: false, back: "In progress · waiting | Resume" },
  "nav-later × check": { sent: ["stop", "detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "review", present: false, back: "In progress · waiting | Resume" },
  "nav-later × nav": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "briefing", present: false, back: "In progress · waiting | Resume" },
  "nav-later × navC11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "confirm_closed", present: false, back: "In progress · waiting | Resume" },
  "nav-later × rest": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "briefing", present: false, back: "In progress · waiting | Resume" },
  "nav-later × s01q": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "interrupted", present: false, back: "In progress · waiting | Resume" },
  "nav-stay × c11": { sent: [], hb: 0, beat: true, where: "C-11", q: null, hist: "", layer: true, url: "/myhome", focus: "buttonwiz=run:open", row: null, phase: "confirm_closed", present: true, back: null },
  "nav-stay × check": { sent: ["stop", "show:A-21v"], hb: 0, beat: true, where: "A-21v", q: null, hist: "", layer: true, url: "/myhome", focus: "h4", row: null, phase: "review", present: true, back: null },
  "nav-stay × nav": { sent: [], hb: 0, beat: true, where: "A-06", q: null, hist: "", layer: true, url: "/myhome", focus: "buttonwiz=ack:lift", row: null, phase: "briefing", present: true, back: null },
  "nav-stay × navC11": { sent: [], hb: 0, beat: true, where: "C-11", q: null, hist: "", layer: true, url: "/myhome", focus: "buttonwiz=run:open", row: null, phase: "confirm_closed", present: true, back: null },
  "nav-stay × rest": { sent: [], hb: 0, beat: true, where: "A-06", q: null, hist: "", layer: true, url: "/myhome", focus: "buttonwiz=ack:lift", row: null, phase: "briefing", present: true, back: null },
  "nav-stay × s01q": { sent: ["show:S-01"], hb: 0, beat: true, where: "S-01", q: null, hist: "", layer: true, url: "/myhome", focus: "h4", row: null, phase: "interrupted", present: true, back: null },
  "page × before": { sent: [], hb: 0, beat: null, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: null, present: null, back: null },
  "page × c11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "confirm_closed", present: false, back: null },
  "page × check": { sent: ["stop", "detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "review", present: false, back: null },
  "page × details": { sent: [], hb: 0, beat: null, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: null, present: null, back: null },
  "page × exiting": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page × firstClose": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page × nav": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "briefing", present: false, back: null },
  "page × navC11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "confirm_closed", present: false, back: null },
  "page × none": { sent: [], hb: 0, beat: null, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: null, present: null, back: null },
  "page × reader": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "starting_close", present: true, back: null },
  "page × rest": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "briefing", present: false, back: null },
  "page × run": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page × s01": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page × s01back": { sent: ["cancel", "unsub:resume"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page × s01kept": { sent: [], hb: 0, beat: null, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "interrupted", present: false, back: null },
  "page × s01q": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page × s06": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "briefing", present: false, back: null },
  "page-entry × c11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "confirm_closed", present: false, back: null },
  "page-entry × details": { sent: [], hb: 0, beat: null, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: null, present: null, back: null },
  "page-entry × nav": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "briefing", present: false, back: null },
  "page-entry × none": { sent: [], hb: 0, beat: null, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: null, present: null, back: null },
  "page-entry × rest": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "briefing", present: false, back: null },
  "page-entry × run": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page-entry × s01": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page-second × c11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "confirm_closed", present: false, back: null },
  "page-second × nav": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "briefing", present: false, back: null },
  "page-second × none": { sent: [], hb: 0, beat: null, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: null, present: null, back: null },
  "page-second × rest": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "briefing", present: false, back: null },
  "page-second × run": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "page-second × s01": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "redraw × before": { sent: [], hb: 0, beat: null, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: "To calibrate" },
  "redraw × c11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "confirm_closed", present: false, back: "In progress · waiting | Resume" },
  "redraw × check": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "opening", present: false, back: "In progress · waiting | Resume" },
  "redraw × details": { sent: [], hb: 0, beat: null, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: "To calibrate" },
  "redraw × exiting": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "redraw × firstClose": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "rehoming", present: false, back: "In progress · waiting | Resume" },
  "redraw × nav": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "briefing", present: false, back: "In progress · waiting | Resume" },
  "redraw × navC11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "confirm_closed", present: false, back: "In progress · waiting | Resume" },
  "redraw × none": { sent: [], hb: 0, beat: null, where: "devices", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: "To calibrate" },
  "redraw × reader": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "starting_close", present: true, back: "In progress · a tab is guiding it | Follow" },
  "redraw × rest": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "briefing", present: false, back: "In progress · waiting | Resume" },
  "redraw × run": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "starting_close", present: false, back: "In progress · waiting | Resume" },
  "redraw × s01": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "interrupted", present: false, back: "In progress · waiting | Resume" },
  "redraw × s01back": { sent: ["detach(keep=true)", "unsub:resume"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "interrupted", present: false, back: "In progress · waiting | Resume" },
  "redraw × s01kept": { sent: [], hb: 0, beat: null, where: "devices", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: null, phase: "interrupted", present: false, back: "In progress · waiting | Resume" },
  "redraw × s01q": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "interrupted", present: false, back: "In progress · waiting | Resume" },
  "redraw × s06": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "briefing", present: false, back: "In progress · waiting | Resume" },
  "request-cover × none": { sent: ["cover_profiles/read"], hb: 0, beat: null, where: "page", q: null, hist: "push", layer: true, url: "/myhome", focus: "div", row: "To calibrate", phase: null, present: null, back: null },
  "request-cover × rest": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "page", q: null, hist: "back,push", layer: true, url: "/myhome", focus: "div", row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "request-cover × s01kept": { sent: ["cover_profiles/read"], hb: 0, beat: null, where: "page", q: null, hist: "push", layer: true, url: "/myhome", focus: "div", row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "request-wizard × c11": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "confirm_closed", present: false, back: null },
  "request-wizard × none": { sent: ["cover_profiles/read"], hb: 0, beat: null, where: "C-35", q: null, hist: "push", layer: true, url: "/myhome", focus: "h4", row: null, phase: null, present: null, back: null },
  "request-wizard × rest": { sent: ["detach(keep=true)", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "request-wizard × s01kept": { sent: ["cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "interrupted", present: false, back: null },
  "request-wizard × s06": { sent: ["detach", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In progress · waiting | Resume", phase: "briefing", present: false, back: null },
  "settings × c11": { sent: [], hb: 0, beat: true, where: "C-11", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "confirm_closed", present: true, back: null },
  "settings × nav": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "settings × none": { sent: [], hb: 0, beat: null, where: "away", q: null, hist: "push", layer: false, url: "/config/integrations/integration/myhome", focus: null, row: null, phase: null, present: null, back: null },
  "settings × rest": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "settings × run": { sent: ["stop", "cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/config/integrations/integration/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "settings × s01": { sent: ["cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/config/integrations/integration/myhome", focus: null, row: null, phase: "cancelled", present: true, back: null },
  "settings-page × c11": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "confirm_closed", present: false, back: null },
  "settings-page × rest": { sent: ["detach(keep=true)", "unsub:start"], hb: 0, beat: false, where: "away", q: null, hist: "push", layer: false, url: "/lovelace/0", focus: null, row: null, phase: "briefing", present: false, back: null },
  "shell × before": { sent: ["cover_profiles/read"], hb: 0, beat: null, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "Da calibrare", phase: null, present: null, back: null },
  "shell × c11": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "confirm_closed", present: false, back: null },
  "shell × check": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "opening", present: false, back: null },
  "shell × details": { sent: [], hb: 0, beat: null, where: "page", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "Da calibrare", phase: null, present: null, back: null },
  "shell × exiting": { sent: ["cancel", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "Da calibrare", phase: "cancelled", present: true, back: null },
  "shell × firstClose": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "rehoming", present: false, back: null },
  "shell × nav": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "briefing", present: false, back: null },
  "shell × navC11": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "confirm_closed", present: false, back: null },
  "shell × none": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: "Da calibrare", phase: null, present: null, back: null },
  "shell × reader": { sent: ["detach", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · guidata da una scheda | Segui", phase: "starting_close", present: true, back: null },
  "shell × rest": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "briefing", present: false, back: null },
  "shell × run": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "starting_close", present: false, back: null },
  "shell × s01": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "interrupted", present: false, back: null },
  "shell × s01back": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:resume"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "interrupted", present: false, back: null },
  "shell × s01kept": { sent: [], hb: 0, beat: null, where: "list", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "interrupted", present: false, back: null },
  "shell × s01q": { sent: ["detach(keep=true)", "cover_profiles/read", "unsub:start"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "interrupted", present: false, back: null },
  "shell × s06": { sent: ["detach", "unsub:start", "cover_profiles/read"], hb: 0, beat: false, where: "list", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: "In corso · in attesa | Riprendi", phase: "briefing", present: false, back: null },
  "tab × before": { sent: [], hb: 0, beat: null, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: "To calibrate" },
  "tab × c11": { sent: [], hb: 0, beat: true, where: "C-11", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "confirm_closed", present: true, back: null },
  "tab × check": { sent: ["stop"], hb: 0, beat: true, where: "A-30", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "review", present: true, back: null },
  "tab × details": { sent: [], hb: 0, beat: null, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: "To calibrate" },
  "tab × exiting": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "tab × firstClose": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "tab × nav": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "tab × navC11": { sent: [], hb: 0, beat: true, where: "C-11", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "confirm_closed", present: true, back: null },
  "tab × none": { sent: [], hb: 0, beat: null, where: "devices", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: null, phase: null, present: null, back: "To calibrate" },
  "tab × reader": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "starting_close", present: true, back: "In progress · a tab is guiding it | Follow" },
  "tab × rest": { sent: [], hb: 0, beat: true, where: "A-06", q: "nav", hist: "", layer: true, url: "/myhome", focus: "div", row: null, phase: "briefing", present: true, back: null },
  "tab × run": { sent: ["stop", "cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "tab × s01": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "tab × s01back": { sent: ["cancel", "unsub:resume"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "tab × s01kept": { sent: [], hb: 0, beat: null, where: "devices", q: null, hist: "", layer: false, url: "/myhome", focus: null, row: null, phase: "interrupted", present: false, back: "In progress · waiting | Resume" },
  "tab × s01q": { sent: ["cancel", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "cancelled", present: true, back: "To calibrate" },
  "tab × s06": { sent: ["detach", "unsub:start"], hb: 0, beat: false, where: "devices", q: null, hist: "back", layer: false, url: "/myhome", focus: null, row: null, phase: "briefing", present: false, back: "In progress · waiting | Resume" },
};
// After an exit that cancels and leaves the Calibration tab (another tab, gateway, filter, the bus monitor), the
// gateway's read is one (an overview and a cover's read), not two: the second, for the discard, went once the tab was
// cleared (the regressions reviewer, round 6): `tab`, `gateway`, `filter-out` × `run`, `firstClose`, `s01`, `s01back`,
// `exiting`, and `bus` × `run`, `s01`. Where the tab stays (`filter-in`) it still reads again.
//
// The cells round 6 changed (fetta 61k), and what they said before. With «Calibrazione in corso» open:
// - a new connection let the session go (a plain `detach`) and the panel went to Devices (probe-r6-nav-newconn):
//   `conn × nav`, `conn × navC11`, `conn × s01q`; now kept (`detach` with `keep`), the panel on the Calibration tab;
// - a close by Home Assistant answered the question «yes», so the panel went where it had asked to go
//   (probe-r6-nav-hijack): `shell × nav|navC11|s01q`, `hidden × nav|navC11|s01q` went to Devices, `settings-page ×
//   c11|rest` on to the settings (`push,push`); now the question is answered «Resta» and the panel stays.
//
// The cells round 7 changed (fetta 61l). The shell rebuilt (another language) with the wizard open: the rows are read
// again once it is closed (probe-r7-shell-row), so a session kept to resume says «In corso · in attesa | Riprendi» at once
// (a reader's «guidata da una scheda | Segui»), not «Da calibrare» until the panel's next read: `shell × c11|rest|run|
// firstClose|check|s01|s01q|s06|reader|nav|navC11` (a `cover_profiles/read` more, the row); `shell × before|s01back|
// exiting` (the read only: the row already right).
//
// The cells round 8 changed (fetta 61m). An exit that cancels still under way when a new connection, the shell rebuilt
// or the panel hidden and shown closes the wizard: the list holds the gateway until that exit is over and only then
// reads its session (never «Riprendi» for a session being cancelled): `conn × exiting` and `hidden × exiting` were
// `read, read, cancel, read, unsub:start`, `shell × exiting` was `read, cancel, read, unsub:start`; now each is
// `cancel, unsub:start, read`, the row the same.
for (const [cause, states] of Object.entries(APPLY)) {
  describe(`cause: ${cause}`, () => { for (const state of states) cell(cause, state, EXPECT[`${cause} × ${state}`]); });
}

// Round 6, outside the matrix (fetta 61k): what the closing let happen, and the minutes «Calibrazione in corso» says.
describe("round 6", () => {
  const minutes = (c) => wiz(c).querySelector("#wiz-nav-body").textContent.match(/for (\d+) minutes?/)?.[1];
  /** Home Assistant's view as a heartbeat reads it. */
  const beat = async (c) => { await wizard(c.panel)._gateway._engine._perform("heartbeat"); await tick(); };

  // LOW probe-r6-verify-race. A heartbeat refused as expired (`_verify`) resolving while another page's exit waits for
  // its Stop: its reconnect emptied the session read and the exit's cancel was never sent (it sent only the Stop).
  test("another page × run, a verify's reconnect meanwhile: the Stop and the cancel are sent all the same", async () => {
    const c = await mount({ inventory: inventory() }); await toRun(c);
    const gateway = wizard(c.panel)._gateway, release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
    const subscribe = c.backend.hass.connection.subscribeMessage;
    let quiet = false;
    c.backend.hass.connection.subscribeMessage = async (callback, message) => {
      if (quiet && message.type === "myhome/cover_calibration/resume") return () => {};
      return subscribe(callback, message);
    };
    try {
      otherPage(c); await settle();
      quiet = true;
      await gateway._verify(); await tick();
      release(); await settle(); await settle();
      assert.deepEqual(sent.filter((verb) => !verb.startsWith("sub:") && !verb.startsWith("unsub:")), ["stop", "cancel"]);
    } finally { unrecord(); }
  });

  // LOW probe-r6-skew. Home Assistant's clock 3 minutes behind the browser's: a moved session, its last step just now, is
  // held 10 minutes if left now. Its date read on this clock said 7.
  test("«Calibrazione in corso» with the browser's clock 3 minutes ahead of Home Assistant's: «10 minutes»", async () => {
    const c = await mount({ inventory: inventory() }); await toRest(c);
    Object.assign(c.backend.session, { idle_expires_at: new Date(Date.now() - 3 * 60 * 1000 + 600 * 1000).toISOString() });
    c.backend.emit(); await tick();
    devices(c).click(); await settle();
    assert.equal(minutes(c), "10");
  });

  // NIT probe-r6-stale. The question's minutes were read once: still open 5 minutes later, it said what it said (6).
  test("«Calibrazione in corso» still open 5 minutes later: the minutes left now", async () => {
    const c = await mount({ inventory: inventory() }); await toRest(c);
    c.backend.tick(240); await beat(c);
    devices(c).click(); await settle();
    assert.equal(minutes(c), "6");
    const now = Date.now;
    Date.now = () => now() + 5 * 60 * 1000;
    try {
      await waitFor(() => minutes(c) === "1", "its minutes counted down");
    } finally { Date.now = now; }
  });

  // NIT (the regressions reviewer, round 6). Just back on a session it left 3 minutes ago, before its first heartbeat's
  // answer: the view still says its owner absent, ending 7 minutes from now. Left again now, it would be held 10: the
  // question says what Home Assistant gives (`held_if_left_seconds`), not what that view's end would make of it.
  test("«Calibrazione in corso» on a view from while its owner was away: «10 minutes», what leaving now gives", async () => {
    const c = await mount({ inventory: inventory() }); await toRest(c);
    c.backend.session._moved = false; c.backend.emit(); await tick();
    c.backend.setPresence(false); c.backend.tick(180);
    const view = c.backend.view();
    assert.deepEqual([view.owner_present, view.recovery_seconds, view.expires_in_seconds], [false, 600, 420]);
    wizard(c.panel)._gateway._engine._accept(view); await tick();
    devices(c).click(); await settle();
    assert.equal(minutes(c), "10");
  });

  // NIT 7. The kept session's subscription, ended once Home Assistant answered its `detach`: an end that throws at once
  // stops nothing (the close still finishes).
  test("rest × «Esci e riprendi dopo», its subscription's end throwing at once: the close still finishes", async () => {
    const c = await mount({ inventory: inventory() }); await toRest(c);
    const gateway = wizard(c.panel)._gateway, engine = gateway._engine, done = engine.dispose.bind(engine);
    let disposed = 0;
    engine.dispose = (options) => { disposed += 1; return done(options); };
    engine._unsubscribe = () => { throw new Error("gone"); };
    await gateway.close({ keep: true, limit: 50 });
    assert.equal(disposed, 1);
    assert.equal(c.backend.view().owner_present, false, "its detach with keep answered");
  });
});

// Round 7, outside the matrix (fetta 61l): the reviewers of the whole PR after round 6.
describe("round 7", () => {
  /** A-06, then Devices: «Calibrazione in corso» answered «Esci senza salvare», its cancel held by Home Assistant. */
  async function discarding(c, ask = () => devices(c).click()) {
    await toRest(c);
    ask(); await settle();
    assert.ok(asking(c), "«Calibrazione in corso» open");
    const release = holdVerbs(c.backend, ["cancel"]);
    navButton(c, "nav-discard").click(); await settle();
    return release;
  }

  // MEDIUM probe-r7-navdiscard, probe-r7-exit-then-restart. The user's exit already chosen under the question decides,
  // whatever closes the tab meanwhile: the panel goes where the user asked (Devices), as the exit with the motor on does.
  for (const name of ["conn", "shell", "hidden"]) {
    test(`«Esci senza salvare» from «Calibrazione in corso», its cancel on its way × ${name}: the panel goes to Devices`, async () => {
      const c = await mount({ inventory: inventory() });
      const release = await discarding(c);
      await CAUSES[name](c); await settle(); await settle();
      release(); await settle(); await settle();
      assert.deepEqual([where(c.panel), c.backend.session.phase], ["devices", "cancelled"]);
    });
  }

  // The same exit, and the user goes to another page of Home Assistant meanwhile: the panel never navigates again to
  // where it had asked to go (the Settings), the other page stays (round 6's probe-r6-nav-hijack, with the exit chosen).
  test("«Esci senza salvare» toward the Settings, its cancel on its way × another page: that page stays", async () => {
    const c = await mount({ inventory: inventory() });
    const release = await discarding(c, () => c.root.querySelector("a.button.ghost").click());
    otherPage(c); await settle(); await settle();
    release(); await settle(); await settle();
    assert.deepEqual([window.location.pathname, c.backend.session.phase], ["/lovelace/0", "cancelled"]);
  });

  // NIT. S-01 under «Calibrazione in corso», then the panel asked again (Devices) and a new connection at once: the tab is
  // left before the new connection's read goes out (no `cover_profiles/read` for a tab already gone).
  test("s01q × Devices and a new connection at once: Devices, the session cancelled, no read for the tab left", async () => {
    const c = await mount({ inventory: inventory() });
    await toRest(c); devices(c).click(); await settle(); c.backend.stopFromElsewhere(); await settle();
    assert.ok(asking(c));
    const sent = record(c.backend);
    try {
      devices(c).click(); CAUSES.conn(c); await settle(); await settle();
      assert.deepEqual([where(c.panel), c.backend.session.phase, sent.filter((verb) => verb === "cover_profiles/read")], ["devices", "cancelled", []]);
    } finally { unrecord(); }
  });

  /** The views pushed by the session's subscription (Home Assistant's own, not a heartbeat's answer). */
  const pushing = (c) => {
    const subscribe = c.backend.hass.connection.subscribeMessage, pushed = {};
    c.backend.hass.connection.subscribeMessage = async (callback, message) => {
      if (message.type.startsWith("myhome/cover_calibration/")) pushed.view = callback;
      return subscribe.call(c.backend.hass.connection, callback, message);
    };
    return pushed;
  };

  // NIT probe-r7-t541-viewat. A pushed view is drawn as it is accepted: its seconds count from its own arrival, never
  // from the view before it (the 2-minute warning ending early, «Calibrazione in corso» saying a minute less).
  test("a pushed view near the lease's end: the 2-minute warning ends when the session does", async () => {
    const c = await mount({ language: "it" }), pushed = pushing(c);
    await toRest(c);
    const engine = wizard(c.panel)._gateway._engine;
    c.backend.tick(500);
    engine.viewAt = Date.now() - 14000;
    pushed.view(c.backend.view()); await tick();
    const notice = c.wiz().querySelector(".wiz-notice[data-expires]");
    assert.ok(notice, "the warning is shown");
    assert.ok(Math.abs(Number(notice.dataset.expires) - Date.now() - 100000) < 1500, "100 s left");
  });

  test("«Calibrazione in corso» opened right after a pushed view says the minutes of that view", async () => {
    const c = await mount({ language: "it" }), pushed = pushing(c);
    await toRest(c);
    const engine = wizard(c.panel)._gateway._engine;
    // Moved: 10 minutes from the last step; 299 s passed: held if left 301 s, «6 minuti».
    c.backend.tick(299);
    devices(c).click(); await settle();
    engine.viewAt = Date.now() - 14000;
    pushed.view(c.backend.view());
    assert.match(c.wiz().querySelector(".wiz-nav-dialog:not([hidden]) #wiz-nav-body").textContent, /6 minuti/);
  });

  // A view refused (a sequence older than the one shown) leaves the arrival of the view in use as it was.
  test("a view refused as older leaves the time its seconds count from as it was", async () => {
    const c = await mount({ language: "it" });
    await toRest(c);
    const engine = wizard(c.panel)._gateway._engine;
    engine.viewAt = 1234;
    engine._accept({ ...c.backend.view(), sequence: engine._state.sequence - 1 });
    assert.equal(engine.viewAt, 1234);
  });

  // NIT (accessibility) probe-r7-t541-live. Every heartbeat's view moves the warning's end by a few milliseconds: its end
  // and its time change in place, the live region is not written again (a screen reader would read it all anew).
  test("a heartbeat moving the 2-minute warning's end by 40 ms leaves its live region as it is", async () => {
    const c = await mount({ language: "it" });
    await toRest(c);
    const engine = wizard(c.panel)._gateway._engine;
    c.backend.tick(500);
    await engine._perform("heartbeat"); await tick();
    const region = c.wiz().querySelector(".wiz-result-notices"), first = region.querySelector(".wiz-notice[data-expires]");
    assert.ok(first, "the warning is shown");
    const end = Number(first.dataset.expires), now = Date.now;
    c.backend.tick(15);
    Date.now = () => now() + 15000 + 40;
    try { await engine._perform("heartbeat"); await tick(); } finally { Date.now = now; }
    const second = region.querySelector(".wiz-notice[data-expires]");
    assert.equal(second, first, "the same warning, not written again");
    const moved = Number(second.dataset.expires) - end;
    assert.ok(moved >= 40 && moved < 1000, `its end moved in place (${moved} ms)`);
  });

  // LOW probe-r7-shell-row (see the cells above): the row says at once what the panel's next read would.
  test("the language changed at rest: the list's row offers «Riprendi» at once", async () => {
    const c = await mount({ inventory: inventory() });
    await toRest(c);
    CAUSES.shell(c); await settle(); await settle();
    const atOnce = row(c.panel);
    c.panel._calibrationTab.refresh(); await settle();
    assert.deepEqual([atOnce, row(c.panel)], ["In corso · in attesa | Riprendi", "In corso · in attesa | Riprendi"]);
  });
});
