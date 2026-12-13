/**
 * Fetta 61n, the points the photograph (`resume-photograph.mjs`) does not show:
 * - P1: a gateway that could not be read offers no new measurement, its error says why; once the connection is back
 *   (Home Assistant's `connected`), the list reads it again;
 * - P2: a cancel queued for the connection's return never keeps a panel removed from the page alive;
 * - B1: «Esci senza salvare» while Home Assistant writes the save: the cancel waits for the write's end, the session
 *   ends saved; the wizard then closes as asked, nothing is queued, the list reads the gateway again.
 */
import assert from "node:assert/strict";
import { setFlagsFromString } from "node:v8";
import { runInNewContext } from "node:vm";
import { after, afterEach, test } from "node:test";

import { dom, mount, move, reset, settle, tick } from "./wizard-harness.mjs";
import { coverInventory } from "./fake-calibration.mjs";

afterEach(async () => {
  for (const element of document.querySelectorAll("myhome-panel")) element.remove();
  await new Promise((resolve) => setTimeout(resolve, 60)); await settle();
  reset();
});
after(() => dom.window.close());

const ACTION = "myhome/cover_calibration/action";
const later = async (ms = 300) => { await new Promise((resolve) => setTimeout(resolve, ms)); await settle(); };
const lost = () => Promise.reject(Object.assign(new Error("Connection lost"), { code: 3 }));

function inventory() {
  return coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"]]);
}

/** A connection that keeps its `ready` listeners (Home Assistant's, fired when the socket is back). */
function readyable(connection) {
  const listeners = new Set();
  connection.addEventListener = (type, listener) => { if (type === "ready") listeners.add(listener); };
  connection.removeEventListener = (type, listener) => { if (type === "ready") listeners.delete(listener); };
  connection.listeners = listeners;
  return connection;
}

/** What the list offers: «Calibra una tapparella», the row's own start, the busy notice, the error notice. */
function offers(c) {
  const tab = c.tab(), line = tab.querySelector('.cal-row[data-entity="cover.living_one"]');
  const start = line?.querySelector('[data-action="cal-tab-calibrate"], [data-action="cal-tab-measure-cover"]');
  return { measure: !tab.querySelector('[data-action="cal-tab-measure"]')?.disabled, row: start ? !start.disabled : null,
    busy: !!tab.querySelector(".cal-tab-busy"), error: !!tab.querySelector(".notice.error") };
}

test("a gateway that could not be read: no new measurement meanwhile, its error says why; read again once the connection is back (61n P1)", async () => {
  const c = await mount({ inventory: inventory() });
  const callWS = c.backend.hass.callWS;
  assert.deepEqual(offers(c), { measure: true, row: true, busy: false, error: false });
  // The connection lost: Home Assistant's frontend says so (`connected`), every read fails.
  c.backend.hass.callWS = lost;
  c.panel.hass = { ...c.backend.hass, connected: false };
  c.panel._calibrationTab.refresh(); await settle(); await settle();
  assert.deepEqual(offers(c), { measure: false, row: false, busy: false, error: true },
    "what it showed may be old: no start, the error notice says why (no busy notice of its own)");
  // Back: read again without waiting for the panel's next refresh.
  c.backend.hass.callWS = callWS;
  c.panel.hass = { ...c.backend.hass, connected: true };
  await settle(); await later();
  assert.deepEqual(offers(c), { measure: true, row: true, busy: false, error: false });
});

test("a connection back with nothing left unread reads nothing more (61n P1)", async () => {
  const c = await mount({ inventory: inventory() });
  const reads = () => c.backend.calls.filter((message) => message.type === "myhome/cover_profiles/read" || /overview/.test(message.type)).length;
  c.panel.hass = { ...c.backend.hass, connected: false };
  await settle();
  const before = reads();
  c.panel.hass = { ...c.backend.hass, connected: true };
  await settle(); await later();
  assert.equal(reads(), before);
});

/** The garbage collector, reached from inside the test (node runs without `--expose-gc`). */
function collector() {
  setFlagsFromString("--expose-gc");
  return runInNewContext("gc");
}

test("the panel's connection, as a queued cancel follows it, keeps no panel removed from the page alive (61n P2)", async () => {
  const { panelHass } = await import("../../custom_components/myhome/frontend/panel/panel-calibration-tab.js");
  const gc = collector();
  const hass = { connection: {} };
  let panel = { hass }, ref = new WeakRef(panel);
  const follow = panelHass(panel);
  assert.equal(follow(), hass, "the panel's connection while the panel is there");
  panel = null;
  // A target read (`deref`) stays alive until the job ends: the collector runs in jobs of its own.
  const pause = () => new Promise((resolve) => setTimeout(resolve, 20));
  for (let round = 0; round < 5; round++) { await pause(); gc(); await pause(); }
  assert.equal(ref.deref(), undefined, "the panel gone, nothing held by the cancel's `follow`");
  assert.equal(follow(), null, "then no connection to follow: the cancel stays on its own");
  assert.equal(panelHass(null)(), null);
});

test("«Esci senza salvare» while Home Assistant writes the save: it waits for the write, then the wizard closes as asked, nothing queued, the list reads the cover saved (61n B1, 61o)", async () => {
  const c = await mount({ inventory: inventory() });
  const connection = readyable(c.backend.hass.connection);
  const { backend } = c;
  await c.startFor("cover.living_one");
  await c.press("begin"); await move(backend); await c.press("endpoint"); backend.stopped(); await tick();
  // The save Home Assistant writes meanwhile («saving»), its answer held until `release`.
  const callWS = backend.hass.callWS, sent = [];
  let release = null;
  backend.hass.callWS = (message) => {
    if (message.type === ACTION && !["heartbeat", "show"].includes(message.action)) sent.push(message.action);
    if (message.type !== ACTION || message.action !== "save") return callWS(message);
    backend.session.phase = "saving"; backend.session.sequence += 1; backend.emit();
    // Once written, the session ends «saved», as Home Assistant's save does.
    return new Promise((resolve) => { release = () => { Object.assign(backend.session, { phase: "saved", sequence: backend.session.sequence + 1 }); backend.sessionEvent(); resolve(backend.view()); }; });
  };
  try {
    // A save started from another view of the session (the owner's Save, as Home Assistant publishes it).
    const save = backend.hass.callWS({ type: ACTION, entry_id: backend.session.entry_id, session_id: backend.session.session_id, attachment: "attachment-1", action: "save", save_mode: "new", name: "Mine", sequence: backend.session.sequence });
    save.catch(() => {});
    await settle();
    assert.equal(backend.session.phase, "saving");
    c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
    await c.press("leave"); await settle(); await settle();
    assert.deepEqual([!!c.wiz(), connection.listeners.size], [true, 0], "the exit waits for the write's end, no cancel queued");
    release(); await save; await settle(); await later();
    assert.equal(backend.session.phase, "saved");
    assert.deepEqual([c.wiz(), connection.listeners.size], [null, 0], "the wizard closed, no cancel queued");
    for (const listener of [...connection.listeners]) listener();
    await settle(); await later();
    assert.deepEqual([backend.session.phase, sent.filter((action) => action === "cancel").length], ["saved", 1], "one cancel, answered saved; the session saved");
  } finally {
    backend.hass.callWS = callWS;
  }
});
