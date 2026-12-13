/**
 * Fetta 61n, the points the photograph (`resume-photograph.mjs`) does not show:
 * - P1: a gateway that could not be read offers no new measurement, its error says why; once the connection is back
 *   (Home Assistant's `connected`), the list reads it again;
 * - P2: a cancel queued for the connection's return never keeps a panel removed from the page alive.
 */
import assert from "node:assert/strict";
import { setFlagsFromString } from "node:v8";
import { runInNewContext } from "node:vm";
import { after, afterEach, test } from "node:test";

import { dom, mount, reset, settle } from "./wizard-harness.mjs";
import { coverInventory } from "./fake-calibration.mjs";

afterEach(async () => {
  for (const element of document.querySelectorAll("myhome-panel")) element.remove();
  await new Promise((resolve) => setTimeout(resolve, 60)); await settle();
  reset();
});
after(() => dom.window.close());

const later = async (ms = 300) => { await new Promise((resolve) => setTimeout(resolve, ms)); await settle(); };
const lost = () => Promise.reject(Object.assign(new Error("Connection lost"), { code: 3 }));

function inventory() {
  return coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"]]);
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
