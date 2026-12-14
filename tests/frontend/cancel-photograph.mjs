/**
 * An exit's cancel not confirmed (yet): a photograph (fetta 61m, 13 Dec 2026). Every cell is one cancelling exit × one
 * answer of Home Assistant × one event from outside meanwhile, and records what the user and Home Assistant get.
 *
 * Exits: «Esci senza salvare» under «Calibrazione in corso» asked by a filter that keeps the tab (`qSame`), by another
 * gateway (`qGw`) or by the Devices tab (`qDevices`); the ✕'s «Esci senza salvare» (`x`); the Devices tab with the motor
 * on (`stop`: the Stop, then the cancel); S-01's «Annulla la misurazione» (`s01`), and S-01's other doors, each of
 * which cancels as that button (rule 6): its ✕ (`s01X`), Escape (`s01Esc`), the browser's Back (`s01Back`), the Devices
 * tab (`s01Devices`), another gateway (`s01Gw`), a filter that keeps the tab (`s01Filter`), another page (`s01Page`).
 * Answers: `ok` at once; `late` (answered after the event); `refused` (calibration_step); `dropped` (the socket gone:
 * every command fails until the connection is back); `newConn` (dropped, and the panel handed a new connection
 * object before the connection is back: Home Assistant's own `ready` fires on that one).
 * Events, while the cancel is on its way: `none`, `conn` (a new connection), `shell` (the shell rebuilt: another
 * language), `hidden` (the panel hidden and shown), `page` (another page of Home Assistant), `gw` (another gateway from
 * the panel's menu).
 *
 * What a cell records:
 * - `during`: once the event is over, the answer still to come: where the panel is and the cover's row;
 * - `after`: once answered: where (the wizard's screen, `list`, `devices`, `filtered`, `away`), the gateway, the address,
 *   the row, the session's phase in Home Assistant;
 * - `queued`: the cancels waiting for the connection's return (`ready` listeners: on the connection the cancel was sent
 *   on, and on the new one);
 * - `back`: once the connection is back (its `ready`): the session's phase and the row;
 * - `sent`: the session's commands from the exit on (no heartbeat, no reads).
 * The row is the badge, the session's button and `busy` when the list says the gateway is held («occupato», «Calibra»
 * off); null where the list is not in view.
 *
 * `CHANGED`: the cells fetta 61m corrected (marked todo when the photograph was taken), with the point that did.
 *
 * The cells run from `calibration-cancel-question.test.mjs` (the question's exits), `calibration-cancel-exit.test.mjs`
 * (the ✕, the Stop, «Annulla la misurazione»), `calibration-cancel-s01.test.mjs` and `calibration-cancel-s01-panel.test.mjs`
 * (S-01's other doors).
 */
import assert from "node:assert/strict";
import { after, afterEach, describe, test } from "node:test";

import { dom, mount, move, reset, settle, tick } from "./wizard-harness.mjs";
import { coverInventory } from "./fake-calibration.mjs";

afterEach(reset);
after(() => dom.window.close());

const ACTION = "myhome/cover_calibration/action";

function inventory() {
  const data = coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"]]);
  data.entities.push({ entity_id: "light.hall", entry_id: "one", domain: "light", who: "1", name: null, original_name: "Hall light",
    device_id: null, area_id: "living", unique_id: "uid-light.hall", address: { raw: "11", a: "1", pl: "1", interface: null } });
  data.gateways.push({ entry_id: "zero", title: "Other", mac: "00:03:50:00:00:02", model: "F454", host: "192.0.2.2", state: "loaded", connected: true, monitor_available: true });
  return data;
}

const devices = (c) => c.root.querySelector('[data-action="cover-view"][data-id="devices"]');
const wiz = (c) => c.tab()?.querySelector(".wiz") ?? null;
const navButton = (c, id) => wiz(c)?.querySelector(`.wiz-nav-dialog:not([hidden]) [data-wiz="${id}"]`);
const asking = (c) => !!wiz(c)?.querySelector(".wiz-nav-dialog:not([hidden])");

/** A connection that keeps its `ready` listeners (Home Assistant's, fired when the socket is back). */
function readyable(connection) {
  const listeners = new Set();
  connection.addEventListener = (type, listener) => { if (type === "ready") listeners.add(listener); };
  connection.removeEventListener = (type, listener) => { if (type === "ready") listeners.delete(listener); };
  connection.listeners = listeners;
  return connection;
}

/**
 * The cancel held until `answer()`: answered (`ok`), refused, or lost with the socket (every command fails until `up()`).
 * Installed on the object every connection and every new panel starts from, before anything copies it.
 */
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
      else if (mode === "dropped" || mode === "newConn") { down = true; answer.no(Object.assign(new Error("Connection lost"), { code: 3 })); }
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
const question = (ask) => async (c) => {
  await toRest(c);
  ask(c); await settle();
  assert.ok(asking(c), "«Calibrazione in corso» open");
  return () => navButton(c, "nav-discard").click();
};
const EXITS = {
  qSame: question((c) => { const field = c.root.getElementById("category"); field.value = "cover"; field.dispatchEvent(new Event("change", { bubbles: true })); }),
  qGw: question((c) => c.root.querySelector('[data-action="select-gateway"][data-id="zero"]').click()),
  qDevices: question((c) => devices(c).click()),
  x: async (c) => { await toRest(c); c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle(); return () => c.wiz().querySelector('.wiz-dialog:not([hidden]) [data-wiz="leave"]').click(); },
  stop: async (c) => { await toRun(c); return () => devices(c).click(); },
  s01: async (c) => { await toS01(c); return () => c.wiz().querySelector('.wiz-actions [data-wiz="abort"]').click(); },
  // S-01's other doors (rule 6: each cancels as «Annulla la misurazione», then the list or where the panel was asked).
  s01X: async (c) => { await toS01(c); return () => c.wiz().querySelector(".wiz-head .wiz-x").click(); },
  s01Esc: async (c) => { await toS01(c); return () => escape(c); },
  s01Back: async (c) => { await toS01(c); return async () => { window.history.back(); await new Promise((resolve) => setTimeout(resolve, 20)); }; },
  s01Devices: async (c) => { await toS01(c); return () => devices(c).click(); },
  s01Gw: async (c) => { await toS01(c); return () => c.root.querySelector('[data-action="select-gateway"][data-id="zero"]').click(); },
  s01Filter: async (c) => { await toS01(c); return () => { const field = c.root.getElementById("category"); field.value = "cover"; field.dispatchEvent(new Event("change", { bubbles: true })); }; },
  s01Page: async (c) => { await toS01(c); return () => { window.history.pushState(null, "", "/lovelace/0"); window.dispatchEvent(new Event("location-changed")); c.panel.remove(); }; },
};

/** An Escape on what has the focus in the frame (else the wizard); a close request follows only if nothing answered it. */
function escape(c) {
  const active = c.root.activeElement, target = active && c.wiz()?.contains(active) ? active : c.wiz();
  const key = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true, composed: true });
  target.dispatchEvent(key);
  if (key.defaultPrevented) return;
  const dialog = c.wiz().closest("dialog"), request = new Event("cancel", { cancelable: true });
  dialog.dispatchEvent(request);
  if (request.defaultPrevented) return;
  dialog.close(); dialog.dispatchEvent(new Event("close"));
}

// ---------- the events ----------

const EVENTS = {
  none: () => {},
  conn: (c) => { c.panel.hass = { ...c.backend.hass, connection: { ...c.backend.hass.connection } }; },
  shell: (c) => { c.panel.hass = { ...c.panel.hass, language: "it" }; },
  hidden: async (c) => { c.panel.remove(); await settle(); await settle(); document.body.append(c.panel); },
  page: (c) => { window.history.pushState(null, "", "/lovelace/0"); window.dispatchEvent(new Event("location-changed")); c.panel.remove(); },
  gw: (c) => c.root.querySelector('[data-action="select-gateway"][data-id="zero"]')?.click(),
};

// ---------- what a cell sees ----------

function where(panel) {
  if (!panel?.isConnected) return "away";
  if (panel._view === "bus") return "bus";
  if (panel._coverView !== "calibration") return panel._coverView;
  const tab = panel.shadowRoot.getElementById("cover-calibration-tab");
  if (!tab) return "filtered";
  const wizard = tab.querySelector(".wiz");
  if (wizard) return wizard.dataset.code;
  return panel._calibrationTab._page ? "page" : panel._calibrationTab._mode.kind;
}
function row(panel) {
  const tab = ["list", "page"].includes(where(panel)) ? panel.shadowRoot.getElementById("cover-calibration-tab") : null;
  const line = tab?.querySelector('.cal-row[data-entity="cover.living_one"]');
  if (!line) return null;
  const busy = !!tab.querySelector(".cal-tab-busy") || !!tab.querySelector('[data-action="cal-tab-measure"]')?.disabled;
  return [line.querySelector(".cal-badge")?.textContent.trim(), line.querySelector('[data-action="cal-tab-session"]')?.textContent.trim(), busy && "busy"].filter(Boolean).join(" | ");
}
const phase = (c) => c.backend.session?.phase ?? null;
/** Past the list's read after a session's news (`SESSION_READ_MS`, 250 ms). */
const later = async () => { await new Promise((resolve) => setTimeout(resolve, 300)); await settle(); };

function cell(exit, mode, event, expect, changed = null) {
  test(`${exit} × ${mode} × ${event}${changed ? ` (61m ${changed})` : ""}`, async () => {
    const c = await mount({ inventory: inventory() });
    const old = readyable(c.backend.hass.connection);
    let fresh = null, seen;
    try {
      const press = await EXITS[exit](c);
      const held = gate(c.backend, mode);
      await press(); await settle();
      await EVENTS[event](c); await settle(); await settle();
      seen = { during: `${where(c.panel)} · ${row(c.panel)}` };
      held.answer(); await settle(); await settle();
      await later();
      if (mode === "newConn") { fresh = readyable({ ...c.backend.hass.connection }); c.panel.hass = { ...c.backend.hass, connection: fresh }; await settle(); await settle(); }
      seen.after = `${where(c.panel)} · ${c.panel._entryId} · ${window.location.pathname}${window.location.search} · ${row(c.panel)} · ${phase(c)}`;
      seen.queued = `${old.listeners.size}${fresh ? `+${fresh.listeners.size}` : ""}`;
      held.up();
      for (const listener of [...(fresh ?? old).listeners]) listener();
      await settle(); await settle(); await later();
      seen.back = `${phase(c)} · ${row(c.panel)}`;
      seen.sent = held.sent.join(",");
    } finally {
      for (const element of document.querySelectorAll("myhome-panel")) element.remove();
      await new Promise((resolve) => setTimeout(resolve, 60)); await settle();
    }
    if (process.env.PHOTO) { console.log(`PHOTO ${JSON.stringify([`${exit} × ${mode} × ${event}`, seen])}`); return; }
    assert.deepEqual(seen, expect);
  });
}

const MODES = ["ok", "late", "refused", "dropped", "newConn"];

/**
 * What each cell sees (fetta 61m). Fetta 61n B: `s01Page × late, refused, dropped, newConn × hidden` (the panel shown
 * again while the cancel of its closing travels) hold the gateway (no «Riprendi»), then read it again. Fetta 61n P1:
 * `x, s01, qSame, s01Filter, s01X, s01Esc, s01Back × dropped × none` (the list read with the connection lost): no new
 * measurement until the gateway is read again.
 */
const EXPECT = {
  "x × ok × none": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "x × ok × conn": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "x × ok × shell": { during: "list · Da calibrare", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "x × ok × hidden": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "x × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "x × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "x × late × none": { during: "A-06 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "x × late × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "x × late × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "x × late × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "x × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "x × late × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "x × refused × none": { during: "A-06 · null", after: "list · one · /myhome · In progress · waiting | Resume | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "x × refused × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "x × refused × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · In corso · guidata da una scheda | Riprendi | busy · briefing", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "x × refused × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "x × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "x × refused × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "x × dropped × none": { during: "A-06 · null", after: "list · one · /myhome · To calibrate | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "x × dropped × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "x × dropped × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare | busy · briefing", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "x × dropped × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "x × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "x × dropped × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "x × newConn × none": { during: "A-06 · null", after: "list · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "x × newConn × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "x × newConn × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "x × newConn × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "x × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1+0", back: "briefing · null", sent: "cancel" },
  "x × newConn × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "stop × ok × none": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × ok × conn": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × ok × shell": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × ok × hidden": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × ok × gw": { during: "devices · null", after: "devices · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × late × none": { during: "A-04 · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × late × conn": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × late × shell": { during: "list · Da calibrare | busy", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × late × hidden": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × late × gw": { during: "A-04 · null", after: "devices · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "stop,cancel" },
  "stop × refused × none": { during: "A-04 · null", after: "devices · one · /myhome · null · cancelled", queued: "1", back: "cancelled · null", sent: "stop,cancel,detach" },
  "stop × refused × conn": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × refused × shell": { during: "list · Da calibrare | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × refused × hidden": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × refused × gw": { during: "A-04 · null", after: "devices · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "stop,cancel,detach" },
  "stop × dropped × none": { during: "A-04 · null", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,detach,cancel" },
  "stop × dropped × conn": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × dropped × shell": { during: "list · Da calibrare | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × dropped × hidden": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × dropped × gw": { during: "A-04 · null", after: "devices · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "stop,cancel,detach,cancel" },
  "stop × newConn × none": { during: "A-04 · null", after: "devices · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "stop,cancel,detach,cancel" },
  "stop × newConn × conn": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × newConn × shell": { during: "list · Da calibrare | busy", after: "devices · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × newConn × hidden": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "stop,cancel,cancel" },
  "stop × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "stop,cancel" },
  "stop × newConn × gw": { during: "A-04 · null", after: "devices · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "stop,cancel,detach,cancel" },
  "s01 × ok × none": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01 × ok × conn": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01 × ok × shell": { during: "list · Da calibrare", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01 × ok × hidden": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01 × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01 × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01 × late × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01 × late × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01 × late × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01 × late × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01 × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01 × late × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01 × refused × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach" },
  "s01 × refused × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01 × refused × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · In corso · guidata da una scheda | Riprendi | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01 × refused × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01 × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01 × refused × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01 × dropped × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01 × dropped × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01 × dropped × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01 × dropped × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01 × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01 × dropped × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01 × newConn × none": { during: "S-01 · null", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01 × newConn × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01 × newConn × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01 × newConn × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01 × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01 × newConn × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qSame × ok × none": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "qSame × ok × conn": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "qSame × ok × shell": { during: "list · Da calibrare", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "qSame × ok × hidden": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "qSame × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qSame × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qSame × late × none": { during: "A-06 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "qSame × late × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "qSame × late × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "qSame × late × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "qSame × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qSame × late × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qSame × refused × none": { during: "A-06 · null", after: "list · one · /myhome · In progress · waiting | Resume | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "qSame × refused × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "qSame × refused × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · In corso · guidata da una scheda | Riprendi | busy · briefing", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "qSame × refused × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "qSame × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qSame × refused × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qSame × dropped × none": { during: "A-06 · null", after: "list · one · /myhome · To calibrate | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "qSame × dropped × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "qSame × dropped × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare | busy · briefing", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "qSame × dropped × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · briefing", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "qSame × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qSame × dropped × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qSame × newConn × none": { during: "A-06 · null", after: "list · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "qSame × newConn × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "qSame × newConn × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "qSame × newConn × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "qSame × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1+0", back: "briefing · null", sent: "cancel" },
  "qSame × newConn × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qGw × ok × none": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × ok × conn": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × ok × shell": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × ok × hidden": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × late × none": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × late × conn": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × late × shell": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × late × hidden": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × late × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qGw × refused × none": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qGw × refused × conn": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × refused × shell": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × refused × hidden": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × refused × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qGw × dropped × none": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qGw × dropped × conn": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × dropped × shell": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × dropped × hidden": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × dropped × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qGw × newConn × none": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qGw × newConn × conn": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × newConn × shell": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × newConn × hidden": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "qGw × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1+0", back: "briefing · null", sent: "cancel" },
  "qGw × newConn × gw": { during: "A-06 · null", after: "list · zero · /myhome?entry_id=zero · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qDevices × ok × none": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × ok × conn": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × ok × shell": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × ok × hidden": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × ok × gw": { during: "devices · null", after: "devices · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × late × none": { during: "A-06 · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × late × conn": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × late × shell": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × late × hidden": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × late × gw": { during: "A-06 · null", after: "devices · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "qDevices × refused × none": { during: "A-06 · null", after: "devices · one · /myhome · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qDevices × refused × conn": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × refused × shell": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × refused × hidden": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × refused × gw": { during: "A-06 · null", after: "devices · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qDevices × dropped × none": { during: "A-06 · null", after: "devices · one · /myhome · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qDevices × dropped × conn": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × dropped × shell": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × dropped × hidden": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × dropped × gw": { during: "A-06 · null", after: "devices · zero · /myhome?entry_id=zero · null · briefing", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qDevices × newConn × none": { during: "A-06 · null", after: "devices · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "qDevices × newConn × conn": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × newConn × shell": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × newConn × hidden": { during: "devices · null", after: "devices · one · /myhome · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "qDevices × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · briefing", queued: "1+0", back: "briefing · null", sent: "cancel" },
  "qDevices × newConn × gw": { during: "A-06 · null", after: "devices · zero · /myhome?entry_id=zero · null · briefing", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01X × ok × none": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01X × ok × conn": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01X × ok × shell": { during: "list · Da calibrare", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01X × ok × hidden": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01X × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01X × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01X × late × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01X × late × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01X × late × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01X × late × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01X × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01X × late × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01X × refused × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach" },
  "s01X × refused × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01X × refused × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · In corso · guidata da una scheda | Riprendi | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01X × refused × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01X × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01X × refused × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01X × dropped × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01X × dropped × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01X × dropped × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01X × dropped × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01X × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01X × dropped × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01X × newConn × none": { during: "S-01 · null", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01X × newConn × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01X × newConn × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01X × newConn × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01X × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01X × newConn × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Esc × ok × none": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Esc × ok × conn": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Esc × ok × shell": { during: "list · Da calibrare", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01Esc × ok × hidden": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Esc × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Esc × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Esc × late × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Esc × late × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Esc × late × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01Esc × late × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Esc × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Esc × late × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Esc × refused × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach" },
  "s01Esc × refused × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Esc × refused × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · In corso · guidata da una scheda | Riprendi | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01Esc × refused × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Esc × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Esc × refused × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01Esc × dropped × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01Esc × dropped × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Esc × dropped × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01Esc × dropped × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Esc × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Esc × dropped × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Esc × newConn × none": { during: "S-01 · null", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01Esc × newConn × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Esc × newConn × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Esc × newConn × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Esc × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Esc × newConn × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Back × ok × none": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Back × ok × conn": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Back × ok × shell": { during: "list · Da calibrare", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01Back × ok × hidden": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Back × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Back × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Back × late × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Back × late × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Back × late × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01Back × late × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Back × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Back × late × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Back × refused × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach" },
  "s01Back × refused × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Back × refused × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · In corso · guidata da una scheda | Riprendi | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01Back × refused × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Back × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Back × refused × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01Back × dropped × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01Back × dropped × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Back × dropped × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01Back × dropped × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Back × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Back × dropped × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Back × newConn × none": { during: "S-01 · null", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01Back × newConn × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Back × newConn × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Back × newConn × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Back × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Back × newConn × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Page × ok × none": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × ok × conn": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × ok × shell": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × ok × hidden": { during: "list · To calibrate", after: "list · one · /lovelace/0 · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Page × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × ok × gw": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × late × none": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × late × conn": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × late × shell": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × late × hidden": { during: "list · To calibrate | busy", after: "list · one · /lovelace/0 · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Page × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × late × gw": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Page × refused × none": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × refused × conn": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × refused × shell": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × refused × hidden": { during: "list · To calibrate | busy", after: "list · one · /lovelace/0 · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Page × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × refused × gw": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × dropped × none": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × dropped × conn": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × dropped × shell": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × dropped × hidden": { during: "list · To calibrate | busy", after: "list · one · /lovelace/0 · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Page × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × dropped × gw": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Page × newConn × none": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Page × newConn × conn": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Page × newConn × shell": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Page × newConn × hidden": { during: "list · To calibrate | busy", after: "list · one · /lovelace/0 · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Page × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Page × newConn × gw": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Devices × ok × none": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × ok × conn": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × ok × shell": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × ok × hidden": { during: "devices · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × ok × gw": { during: "devices · null", after: "devices · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × late × none": { during: "S-01 · null", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × late × conn": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × late × shell": { during: "list · Da calibrare | busy", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × late × hidden": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × late × gw": { during: "S-01 · null", after: "devices · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Devices × refused × none": { during: "S-01 · null", after: "devices · one · /myhome · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01Devices × refused × conn": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × refused × shell": { during: "list · Da calibrare | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × refused × hidden": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × refused × gw": { during: "S-01 · null", after: "devices · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01Devices × dropped × none": { during: "S-01 · null", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Devices × dropped × conn": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × dropped × shell": { during: "list · Da calibrare | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × dropped × hidden": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × dropped × gw": { during: "S-01 · null", after: "devices · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Devices × newConn × none": { during: "S-01 · null", after: "devices · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Devices × newConn × conn": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × newConn × shell": { during: "list · Da calibrare | busy", after: "devices · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × newConn × hidden": { during: "list · To calibrate | busy", after: "devices · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Devices × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Devices × newConn × gw": { during: "S-01 · null", after: "devices · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Gw × ok × none": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × ok × conn": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × ok × shell": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × ok × hidden": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × late × none": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × late × conn": { during: "list · To calibrate | busy", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × late × shell": { during: "list · Da calibrare | busy", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × late × hidden": { during: "list · To calibrate | busy", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × late × page": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × late × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Gw × refused × none": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01Gw × refused × conn": { during: "list · To calibrate | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × refused × shell": { during: "list · Da calibrare | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × refused × hidden": { during: "list · To calibrate | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × refused × page": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × refused × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01Gw × dropped × none": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Gw × dropped × conn": { during: "list · To calibrate | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × dropped × shell": { during: "list · Da calibrare | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × dropped × hidden": { during: "list · To calibrate | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × dropped × page": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × dropped × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Gw × newConn × none": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Gw × newConn × conn": { during: "list · To calibrate | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × newConn × shell": { during: "list · Da calibrare | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × newConn × hidden": { during: "list · To calibrate | busy", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Gw × newConn × page": { during: "away · null", after: "away · zero · /lovelace/0?entry_id=zero · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Gw × newConn × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Filter × ok × none": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Filter × ok × conn": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Filter × ok × shell": { during: "list · Da calibrare", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01Filter × ok × hidden": { during: "list · To calibrate", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Filter × ok × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Filter × ok × gw": { during: "list · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Filter × late × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Filter × late × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Filter × late × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare · cancelled", queued: "0", back: "cancelled · Da calibrare", sent: "cancel" },
  "s01Filter × late × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate · cancelled", queued: "0", back: "cancelled · To calibrate", sent: "cancel" },
  "s01Filter × late × page": { during: "away · null", after: "away · one · /lovelace/0 · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Filter × late × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "0", back: "cancelled · null", sent: "cancel" },
  "s01Filter × refused × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate · cancelled", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach" },
  "s01Filter × refused × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Filter × refused × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · In corso · guidata da una scheda | Riprendi | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01Filter × refused × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · In progress · a tab is guiding it | Resume | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Filter × refused × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Filter × refused × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · cancelled", queued: "1", back: "cancelled · null", sent: "cancel,detach" },
  "s01Filter × dropped × none": { during: "S-01 · null", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01Filter × dropped × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Filter × dropped × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · Da calibrare | busy · interrupted", queued: "1", back: "cancelled · Da calibrare", sent: "cancel,cancel" },
  "s01Filter × dropped × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · To calibrate | busy · interrupted", queued: "1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Filter × dropped × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,cancel" },
  "s01Filter × dropped × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "1", back: "cancelled · null", sent: "cancel,detach,cancel" },
  "s01Filter × newConn × none": { during: "S-01 · null", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,detach,cancel" },
  "s01Filter × newConn × conn": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Filter × newConn × shell": { during: "list · Da calibrare | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Filter × newConn × hidden": { during: "list · To calibrate | busy", after: "list · one · /myhome · null · interrupted", queued: "0+1", back: "cancelled · To calibrate", sent: "cancel,cancel" },
  "s01Filter × newConn × page": { during: "away · null", after: "away · one · /lovelace/0 · null · interrupted", queued: "1+0", back: "interrupted · null", sent: "cancel" },
  "s01Filter × newConn × gw": { during: "S-01 · null", after: "list · zero · /myhome?entry_id=zero · null · interrupted", queued: "0+1", back: "cancelled · null", sent: "cancel,detach,cancel" },
};
/**
 * The cells fetta 61m corrected (todo in the photograph, `a5d43a16`), with the point that did: P1 «Esci senza salvare»
 * under the question closes on a refused cancel too; P2 the row free only once Home Assistant confirmed the cancel; P4
 * no «Riprendi» while an exit cancels, the row read again once it is over; P5 the gateway asked kept; P6 the queued
 * cancel follows the panel's new connection; S-01 (the follow-up, marked todo in `e2a3afa5`): «Annulla la misurazione»,
 * its cancel refused or lost, closes as S-01's other doors do, the cancel waiting for the connection (rule 6).
 */
const CHANGED = {
  "s01 × refused × none": "S-01", "s01 × refused × gw": "S-01", "s01 × dropped × none": "S-01",
  "s01 × dropped × gw": "S-01", "s01 × newConn × none": "S-01", "s01 × newConn × gw": "S-01",
  "qSame × late × conn": "P4",
  "qSame × late × shell": "P4",
  "qSame × late × hidden": "P4",
  "qSame × refused × none": "P1",
  "qSame × refused × conn": "P4",
  "qSame × refused × shell": "P4",
  "qSame × refused × hidden": "P4",
  "qSame × refused × gw": "P1",
  "qSame × dropped × none": "P1",
  "qSame × dropped × conn": "P2, P4",
  "qSame × dropped × shell": "P2, P4",
  "qSame × dropped × hidden": "P2, P4",
  "qSame × dropped × gw": "P1",
  "qSame × newConn × none": "P6",
  "qSame × newConn × conn": "P4, P6",
  "qSame × newConn × shell": "P4, P6",
  "qSame × newConn × hidden": "P4, P6",
  "qSame × newConn × gw": "P5, P6",
  "qGw × late × conn": "P4, P5",
  "qGw × late × hidden": "P4, P5",
  "qGw × refused × none": "P1",
  "qGw × refused × conn": "P4, P5",
  "qGw × refused × hidden": "P4, P5",
  "qGw × refused × gw": "P1",
  "qGw × dropped × none": "P1",
  "qGw × dropped × conn": "P4, P5",
  "qGw × dropped × hidden": "P4, P5",
  "qGw × dropped × gw": "P1",
  "qGw × newConn × none": "P5, P6",
  "qGw × newConn × conn": "P4, P5, P6",
  "qGw × newConn × shell": "P6",
  "qGw × newConn × hidden": "P4, P5, P6",
  "qGw × newConn × gw": "P5, P6",
  "qDevices × refused × none": "P1",
  "qDevices × refused × gw": "P1",
  "qDevices × dropped × none": "P1",
  "qDevices × dropped × gw": "P1",
  "qDevices × newConn × none": "P6",
  "qDevices × newConn × conn": "P6",
  "qDevices × newConn × shell": "P6",
  "qDevices × newConn × hidden": "P6",
  "qDevices × newConn × gw": "P5, P6",
  "x × late × conn": "P4",
  "x × late × shell": "P4",
  "x × late × hidden": "P4",
  "x × refused × conn": "P4",
  "x × refused × shell": "P4",
  "x × refused × hidden": "P4",
  "x × dropped × conn": "P2, P4",
  "x × dropped × shell": "P2, P4",
  "x × dropped × hidden": "P2, P4",
  "x × newConn × none": "P6",
  "x × newConn × conn": "P4, P6",
  "x × newConn × shell": "P4, P6",
  "x × newConn × hidden": "P4, P6",
  "x × newConn × gw": "P6",
  "stop × late × conn": "P4",
  "stop × late × shell": "P4",
  "stop × late × hidden": "P4",
  "stop × refused × conn": "P4",
  "stop × refused × shell": "P4",
  "stop × refused × hidden": "P4",
  "stop × dropped × conn": "P4",
  "stop × dropped × shell": "P4",
  "stop × dropped × hidden": "P4",
  "stop × newConn × none": "P6",
  "stop × newConn × conn": "P4, P6",
  "stop × newConn × shell": "P4, P6",
  "stop × newConn × hidden": "P4, P6",
  "stop × newConn × gw": "P6",
  "s01 × late × conn": "P4",
  "s01 × late × shell": "P4",
  "s01 × late × hidden": "P4",
  "s01 × refused × conn": "P4",
  "s01 × refused × shell": "P4",
  "s01 × refused × hidden": "P4",
  "s01 × dropped × conn": "P2, P4",
  "s01 × dropped × shell": "P2, P4",
  "s01 × dropped × hidden": "P2, P4",
  "s01 × newConn × conn": "P4, P6",
  "s01 × newConn × shell": "P4, P6",
  "s01 × newConn × hidden": "P4, P6",
};

/**
 * P6 at the queueing: the panel handed a new connection (one that tells its return) while the exit's cancel travels,
 * the cancel lost afterwards. The wizard, closed meanwhile, still holds the old connection: the cancel waits on the
 * panel's new one all the same, and goes when that one is back.
 */
export function queuedOnTheNewConnection() {
  test("an exit's cancel lost after the panel was given a new connection waits on that one (61m P6)", async () => {
    const c = await mount({ inventory: inventory() });
    const old = readyable(c.backend.hass.connection);
    try {
      const press = await EXITS.qSame(c);
      const held = gate(c.backend, "dropped");
      await press(); await settle();
      const fresh = readyable({ ...c.backend.hass.connection });
      c.panel.hass = { ...c.backend.hass, connection: fresh }; await settle(); await settle();
      held.answer(); await settle(); await settle(); await later();
      assert.deepEqual([old.listeners.size, fresh.listeners.size], [0, 1], "queued on the panel's new connection");
      held.up();
      for (const listener of [...fresh.listeners]) listener();
      await settle(); await settle(); await later();
      assert.deepEqual([phase(c), row(c.panel), held.sent.join(",")], ["cancelled", "To calibrate", "cancel,cancel"]);
    } finally {
      for (const element of document.querySelectorAll("myhome-panel")) element.remove();
      await new Promise((resolve) => setTimeout(resolve, 60)); await settle();
    }
  });
}

/** The photograph's cells for these exits (two test files, so the two halves run side by side). */
export function photograph(exits) {
  describe("an exit's cancel not confirmed: photograph", () => {
    for (const exit of exits) for (const mode of MODES) for (const event of Object.keys(EVENTS)) {
      const name = `${exit} × ${mode} × ${event}`;
      cell(exit, mode, event, EXPECT[name], CHANGED[name] ?? null);
    }
  });
}
