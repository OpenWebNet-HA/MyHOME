/**
 * The row and «Riprendi» during and after an exit that cancels: a photograph (fetta 61n, 13 Dec 2026). Every cell is one
 * exit that cancels × one answer of Home Assistant to its cancel × whether the panel is drawn again meanwhile (a new
 * panel element, as Home Assistant may give) × whether the user resumes the session from its row, and records what the
 * user and Home Assistant get.
 *
 * Exits: the ✕'s «Esci senza salvare» (`x`); «Esci senza salvare» under «Calibrazione in corso», asked by the Devices
 * tab (`q`); the Devices tab with the motor on (`stop`: the Stop, then the cancel); S-01's «Annulla la misurazione»
 * (`s01`); the same past the wait limit (`s01Late`: the wizard closes, the cancel sent again and queued) and S-01's
 * «Ricomincia» past the wait limit (`restartLate`).
 * Answers: `ok` at once; `late` (answered after the redraw); `refused` (calibration_step); `dropped` (the socket gone:
 * every command fails until the connection is back). The exits past the limit are answered after it (no `ok`).
 * Redraw: `same` (the panel stays the same element) or `redraw` (a new panel element, on the Calibration tab, while the
 * cancel is on its way).
 * Resume: `no`, or `resume`: the row's session button pressed as soon as the list offers it, while the cancel is on its
 * way or once it is answered.
 *
 * What a cell records:
 * - `during`: the answer still to come: where the panel shown is and the cover's row;
 * - `after`: once answered (back on the Calibration tab where the exit took the panel elsewhere): where, the row, the
 *   session's phase in Home Assistant;
 * - `resumed`: when the row's session button was pressed (`during`, `after`, or `-`) and where that led;
 * - `queued`: the cancels waiting for the connection's return;
 * - `back`: once the connection is back (its `ready`): the session's phase, where the panel is and the row;
 * - `sent`: the session's commands from the exit on (no heartbeat, no reads).
 * The row is the badge, the session's button and `busy` when the list says the gateway is held («occupato», «Calibra»
 * off); null where the list is not in view.
 *
 * `TODO`: the cells that were wrong at `dc6957fd` (the photograph) and still are, with the point of fetta 61n that
 * corrects them; `CHANGED`: those it corrected. A: a queued cancel kills the session resumed meanwhile; A-bis: past
 * the wait limit the row offers «Riprendi» while the cancel travels; B: a redrawn panel offers «Riprendi» while the
 * cancel travels; P1: a gateway that could not be read offers a new measurement.
 */
import assert from "node:assert/strict";
import { after, afterEach, describe, test } from "node:test";

import { CalibrationWizard } from "../../custom_components/myhome/frontend/panel/panel-calibration-wizard.js";
import { dom, mount, move, reset, settle, tick } from "./wizard-harness.mjs";
import { coverInventory } from "./fake-calibration.mjs";

afterEach(reset);
after(() => dom.window.close());

const ACTION = "myhome/cover_calibration/action";

function inventory() {
  return coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"]]);
}

/** The panel in view: the element drawn last that is still on the page. */
const shown = (c) => (c.again?.isConnected ? c.again : c.panel);
const tabOf = (panel) => panel.shadowRoot.getElementById("cover-calibration-tab");
const devices = (c) => c.root.querySelector('[data-action="cover-view"][data-id="devices"]');

/** A connection that keeps its `ready` listeners (Home Assistant's, fired when the socket is back). */
function readyable(connection) {
  const listeners = new Set();
  connection.addEventListener = (type, listener) => { if (type === "ready") listeners.add(listener); };
  connection.removeEventListener = (type, listener) => { if (type === "ready") listeners.delete(listener); };
  connection.listeners = listeners;
  return connection;
}

/** Every cancel held until `answer()`: answered, refused, or lost with the socket (every command fails until `up()`). */
function gate(backend, mode) {
  const callWS = backend.hass.callWS, sent = [];
  let answer, down = false;
  const held = new Promise((resolve, reject) => { answer = { ok: resolve, no: reject }; });
  held.catch(() => {});
  let open = mode === "ok";
  backend.hass.callWS = (message) => {
    if (message.type === ACTION && !["heartbeat", "show"].includes(message.action)) sent.push(message.action);
    if (down) return Promise.reject(Object.assign(new Error("Connection lost"), { code: 3 }));
    if (!open && message.type === ACTION && message.action === "cancel") return held.then(() => callWS(message));
    return callWS(message);
  };
  return {
    sent,
    answer() {
      open = true;
      if (mode === "late") answer.ok();
      else if (mode === "refused") answer.no(Object.assign(new Error("Refused"), { code: "calibration_step" }));
      else if (mode === "dropped") { down = true; answer.no(Object.assign(new Error("Connection lost"), { code: 3 })); }
    },
    up() { down = false; },
  };
}

// ---------- the exits ----------

async function toRest(c) {
  await c.startFor("cover.living_one");
  await c.press("begin"); await move(c.backend); await c.press("endpoint"); c.backend.stopped(); await tick();
  assert.equal(c.code(), "A-06");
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
/** Past the wait limit: the wizard gives up on the answer this soon. */
const LIMIT_MS = 300;
const EXITS = {
  x: async (c) => { await toRest(c); c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle(); return () => c.wiz().querySelector('.wiz-dialog:not([hidden]) [data-wiz="leave"]').click(); },
  q: async (c) => { await toRest(c); devices(c).click(); await settle(); return () => c.wiz().querySelector('.wiz-nav-dialog:not([hidden]) [data-wiz="nav-discard"]').click(); },
  stop: async (c) => { await toRun(c); return () => devices(c).click(); },
  s01: async (c) => { await toS01(c); return () => c.wiz().querySelector('.wiz-actions [data-wiz="abort"]').click(); },
  s01Late: async (c) => { await toS01(c); c.panel._calibrationTab._wizard._exitLimitMs = LIMIT_MS; return () => c.wiz().querySelector('.wiz-actions [data-wiz="abort"]').click(); },
  restartLate: async (c) => { await toS01(c); c.panel._calibrationTab._wizard._exitLimitMs = LIMIT_MS; return () => c.wiz().querySelector('.wiz-actions [data-wiz="start-over"]').click(); },
};
const LATE = ["s01Late", "restartLate"];

/** A new panel element in place of the old one, on the Calibration tab (Home Assistant drawing its panel again). */
async function redraw(c) {
  c.panel.remove();
  const again = document.createElement("myhome-panel");
  again.hass = c.backend.hass;
  document.body.append(again);
  await tick();
  again.shadowRoot.querySelector('[data-action="cover-view"][data-id="calibration"]').click();
  await tick(8);
  again._calibrationTab.useWizard(new CalibrationWizard({ stageMs: 0, guardMs: 0, previews: true }));
  c.again = again;
  await settle();
}

// ---------- what a cell sees ----------

function where(panel) {
  if (!panel?.isConnected) return "away";
  if (panel._coverView !== "calibration") return panel._coverView;
  const tab = tabOf(panel);
  if (!tab) return "filtered";
  const wizard = tab.querySelector(".wiz");
  if (wizard) return wizard.dataset.code;
  return panel._calibrationTab._page ? "page" : panel._calibrationTab._mode.kind;
}
function row(panel) {
  const tab = ["list", "page"].includes(where(panel)) ? tabOf(panel) : null;
  const line = tab?.querySelector('.cal-row[data-entity="cover.living_one"]');
  if (!line) return null;
  const busy = !!tab.querySelector(".cal-tab-busy") || !!tab.querySelector('[data-action="cal-tab-measure"]')?.disabled;
  return [line.querySelector(".cal-badge")?.textContent.trim(), line.querySelector('[data-action="cal-tab-session"]')?.textContent.trim(), busy && "busy"].filter(Boolean).join(" | ");
}
const sessionButton = (panel) => (["list", "page"].includes(where(panel)) ? tabOf(panel)?.querySelector('.cal-row[data-entity="cover.living_one"] [data-action="cal-tab-session"]') : null);
const phase = (c) => c.backend.session?.phase ?? null;
/** Past the list's read after a session's news (`SESSION_READ_MS`, 250 ms). */
const later = async (ms = 300) => { await new Promise((resolve) => setTimeout(resolve, ms)); await settle(); };

async function resume(c, when, seen) {
  const button = sessionButton(shown(c));
  if (!button || seen.resumed !== "-") return;
  button.click(); await settle(); await settle();
  seen.resumed = `${when} → ${where(shown(c))}`;
}

function cell(exit, mode, drawn, resuming, expect, todo = null, changed = null) {
  const name = `${exit} × ${mode} × ${drawn} × ${resuming}`, label = todo ?? changed;
  test(`${name}${label ? ` (61n ${label})` : ""}`, { todo: todo && !process.env.PHOTO ? `61n ${todo}` : false }, async () => {
    const c = await mount({ inventory: inventory() });
    const connection = readyable(c.backend.hass.connection);
    let seen;
    try {
      const press = await EXITS[exit](c);
      const held = gate(c.backend, mode);
      await press(); await settle();
      // Past the limit the wizard gives up on the answer (and closes).
      if (LATE.includes(exit)) await later(LIMIT_MS + 100);
      if (drawn === "redraw") await redraw(c);
      seen = { during: `${where(shown(c))} · ${row(shown(c))}`, resumed: "-" };
      if (resuming === "resume") await resume(c, "during", seen);
      held.answer(); await settle(); await settle();
      await later();
      // The exits that took the panel to another tab: back to the Calibration tab, to see the row.
      if (shown(c)._coverView !== "calibration") { shown(c).shadowRoot.querySelector('[data-action="cover-view"][data-id="calibration"]').click(); await settle(); await later(); }
      seen.after = `${where(shown(c))} · ${row(shown(c))} · ${phase(c)}`;
      if (resuming === "resume") await resume(c, "after", seen);
      seen.queued = `${connection.listeners.size}`;
      held.up();
      for (const listener of [...connection.listeners]) listener();
      await settle(); await settle(); await later();
      seen.back = `${phase(c)} · ${where(shown(c))} · ${row(shown(c))}`;
      seen.sent = held.sent.join(",");
    } finally {
      for (const element of document.querySelectorAll("myhome-panel")) element.remove();
      await new Promise((resolve) => setTimeout(resolve, 60)); await settle();
    }
    if (process.env.PHOTO) { console.log(`PHOTO ${JSON.stringify([name, seen])}`); return; }
    assert.deepEqual(seen, expect);
  });
}

const MODES = ["ok", "late", "refused", "dropped"];

/** What each cell sees today. */
const EXPECT = {
  "x × ok × same × no": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "x × ok × same × resume": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "x × ok × redraw × no": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "x × ok × redraw × resume": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "x × late × same × no": { during: "A-06 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "x × late × same × resume": { during: "A-06 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "x × late × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "x × late × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → A-06", after: "A-06 · null · cancelled", queued: "0", back: "cancelled · A-06 · null", sent: "cancel" },
  "x × refused × same × no": { during: "A-06 · null", resumed: "-", after: "list · In progress · waiting | Resume | busy · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach,cancel" },
  "x × refused × same × resume": { during: "A-06 · null", resumed: "after → A-06", after: "list · In progress · waiting | Resume | busy · briefing", queued: "1", back: "cancelled · A-06 · null", sent: "cancel,detach,cancel" },
  "x × refused × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "x × refused × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → A-06", after: "A-06 · null · briefing", queued: "1", back: "cancelled · A-06 · null", sent: "cancel,cancel" },
  "x × dropped × same × no": { during: "A-06 · null", resumed: "-", after: "list · To calibrate · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach,cancel" },
  "x × dropped × same × resume": { during: "A-06 · null", resumed: "-", after: "list · To calibrate · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach,cancel" },
  "x × dropped × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "x × dropped × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → A-06", after: "A-06 · null · briefing", queued: "1", back: "cancelled · A-06 · null", sent: "cancel,cancel" },
  "q × ok × same × no": { during: "devices · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "q × ok × same × resume": { during: "devices · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "q × ok × redraw × no": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "q × ok × redraw × resume": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "q × late × same × no": { during: "A-06 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "q × late × same × resume": { during: "A-06 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "q × late × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "q × late × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → A-06", after: "A-06 · null · cancelled", queued: "0", back: "cancelled · A-06 · null", sent: "cancel" },
  "q × refused × same × no": { during: "A-06 · null", resumed: "-", after: "list · In progress · waiting | Resume | busy · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach,cancel" },
  "q × refused × same × resume": { during: "A-06 · null", resumed: "after → A-06", after: "list · In progress · waiting | Resume | busy · briefing", queued: "1", back: "cancelled · A-06 · null", sent: "cancel,detach,cancel" },
  "q × refused × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "q × refused × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → A-06", after: "A-06 · null · briefing", queued: "1", back: "cancelled · A-06 · null", sent: "cancel,cancel" },
  "q × dropped × same × no": { during: "A-06 · null", resumed: "-", after: "list · null · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach,cancel" },
  "q × dropped × same × resume": { during: "A-06 · null", resumed: "-", after: "list · null · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach,cancel" },
  "q × dropped × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · briefing", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "q × dropped × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → A-06", after: "A-06 · null · briefing", queued: "1", back: "cancelled · A-06 · null", sent: "cancel,cancel" },
  "stop × ok × same × no": { during: "devices · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "stop,cancel" },
  "stop × ok × same × resume": { during: "devices · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "stop,cancel" },
  "stop × ok × redraw × no": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "stop,cancel" },
  "stop × ok × redraw × resume": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "stop,cancel" },
  "stop × late × same × no": { during: "A-04 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "stop,cancel" },
  "stop × late × same × resume": { during: "A-04 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "stop,cancel" },
  "stop × late × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "stop,cancel" },
  "stop × late × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · cancelled", queued: "0", back: "cancelled · S-01 · null", sent: "stop,cancel" },
  "stop × refused × same × no": { during: "A-04 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "1", back: "cancelled · list · To calibrate", sent: "stop,cancel,detach" },
  "stop × refused × same × resume": { during: "A-04 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "1", back: "cancelled · list · To calibrate", sent: "stop,cancel,detach" },
  "stop × refused × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "stop,cancel,cancel" },
  "stop × refused × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "stop,cancel,cancel" },
  "stop × dropped × same × no": { during: "A-04 · null", resumed: "-", after: "list · null · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "stop,cancel,detach,cancel" },
  "stop × dropped × same × resume": { during: "A-04 · null", resumed: "-", after: "list · null · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "stop,cancel,detach,cancel" },
  "stop × dropped × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "stop,cancel,cancel" },
  "stop × dropped × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "stop,cancel,cancel" },
  "s01 × ok × same × no": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "s01 × ok × same × resume": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "s01 × ok × redraw × no": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "s01 × ok × redraw × resume": { during: "list · To calibrate", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "s01 × late × same × no": { during: "S-01 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "s01 × late × same × resume": { during: "S-01 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "s01 × late × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · To calibrate · cancelled", queued: "0", back: "cancelled · list · To calibrate", sent: "cancel" },
  "s01 × late × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · cancelled", queued: "0", back: "cancelled · S-01 · null", sent: "cancel" },
  "s01 × refused × same × no": { during: "S-01 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach" },
  "s01 × refused × same × resume": { during: "S-01 · null", resumed: "-", after: "list · To calibrate · cancelled", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach" },
  "s01 × refused × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "s01 × refused × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel" },
  "s01 × dropped × same × no": { during: "S-01 · null", resumed: "-", after: "list · To calibrate · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach,cancel" },
  "s01 × dropped × same × resume": { during: "S-01 · null", resumed: "-", after: "list · To calibrate · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,detach,cancel" },
  "s01 × dropped × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "s01 × dropped × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel" },
  "s01Late × late × same × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · To calibrate · cancelled", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "s01Late × late × same × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · cancelled", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel" },
  "s01Late × late × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · To calibrate · cancelled", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "s01Late × late × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · cancelled", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel" },
  "s01Late × refused × same × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel,cancel" },
  "s01Late × refused × same × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel,cancel" },
  "s01Late × refused × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel,cancel" },
  "s01Late × refused × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel,cancel" },
  "s01Late × dropped × same × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel,cancel" },
  "s01Late × dropped × same × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel,cancel" },
  "s01Late × dropped × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel,cancel" },
  "s01Late × dropped × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel,cancel" },
  "restartLate × late × same × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · To calibrate · cancelled", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "restartLate × late × same × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · cancelled", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel" },
  "restartLate × late × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · To calibrate · cancelled", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel" },
  "restartLate × late × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · cancelled", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel" },
  "restartLate × refused × same × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel,cancel" },
  "restartLate × refused × same × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel,cancel" },
  "restartLate × refused × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel,cancel" },
  "restartLate × refused × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel,cancel" },
  "restartLate × dropped × same × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel,cancel" },
  "restartLate × dropped × same × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel,cancel" },
  "restartLate × dropped × redraw × no": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "-", after: "list · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · list · To calibrate", sent: "cancel,cancel,cancel" },
  "restartLate × dropped × redraw × resume": { during: "list · In progress · a tab is guiding it | Resume | busy", resumed: "during → S-01", after: "S-01 · null · interrupted", queued: "1", back: "cancelled · S-01 · null", sent: "cancel,cancel,cancel" },
};

/** The cells still wrong (todo), with the point of fetta 61n that corrects them. */
const TODO = {
  "x × late × redraw × no": "B",
  "x × late × redraw × resume": "B",
  "x × refused × same × resume": "A",
  "x × refused × redraw × no": "B",
  "x × refused × redraw × resume": "B, A",
  "x × dropped × same × no": "P1",
  "x × dropped × same × resume": "P1",
  "x × dropped × redraw × no": "B",
  "x × dropped × redraw × resume": "B",
  "q × late × redraw × no": "B",
  "q × late × redraw × resume": "B",
  "q × refused × same × resume": "A",
  "q × refused × redraw × no": "B",
  "q × refused × redraw × resume": "B, A",
  "q × dropped × redraw × no": "B",
  "q × dropped × redraw × resume": "B",
  "stop × late × redraw × no": "B",
  "stop × late × redraw × resume": "B",
  "stop × refused × redraw × no": "B",
  "stop × refused × redraw × resume": "B, A",
  "stop × dropped × redraw × no": "B",
  "stop × dropped × redraw × resume": "B",
  "s01 × late × redraw × no": "B",
  "s01 × late × redraw × resume": "B",
  "s01 × refused × redraw × no": "B",
  "s01 × refused × redraw × resume": "B, A",
  "s01 × dropped × same × no": "P1",
  "s01 × dropped × same × resume": "P1",
  "s01 × dropped × redraw × no": "B",
  "s01 × dropped × redraw × resume": "B",
  "s01Late × late × same × no": "A-bis",
  "s01Late × late × same × resume": "A-bis",
  "s01Late × late × redraw × no": "B",
  "s01Late × late × redraw × resume": "B",
  "s01Late × refused × same × no": "A-bis",
  "s01Late × refused × same × resume": "A-bis, A",
  "s01Late × refused × redraw × no": "B",
  "s01Late × refused × redraw × resume": "B, A",
  "s01Late × dropped × same × no": "A-bis",
  "s01Late × dropped × same × resume": "A-bis",
  "s01Late × dropped × redraw × no": "B",
  "s01Late × dropped × redraw × resume": "B",
  "restartLate × late × same × no": "A-bis",
  "restartLate × late × same × resume": "A-bis",
  "restartLate × late × redraw × no": "B",
  "restartLate × late × redraw × resume": "B",
  "restartLate × refused × same × no": "A-bis",
  "restartLate × refused × same × resume": "A-bis, A",
  "restartLate × refused × redraw × no": "B",
  "restartLate × refused × redraw × resume": "B, A",
  "restartLate × dropped × same × no": "A-bis",
  "restartLate × dropped × same × resume": "A-bis",
  "restartLate × dropped × redraw × no": "B",
  "restartLate × dropped × redraw × resume": "B",
};

/** The cells fetta 61n corrected (todo in the photograph), with the point that did. */
const CHANGED = {
};

/** The photograph's cells for these exits (two test files, so the halves run side by side). */
export function photograph(exits) {
  describe("the row and «Riprendi» around an exit that cancels: photograph", () => {
    for (const exit of exits) for (const mode of MODES) for (const drawn of ["same", "redraw"]) for (const resuming of ["no", "resume"]) {
      if (LATE.includes(exit) && mode === "ok") continue;
      const name = `${exit} × ${mode} × ${drawn} × ${resuming}`;
      cell(exit, mode, drawn, resuming, EXPECT[name], TODO[name] ?? null, CHANGED[name] ?? null);
    }
  });
}
