/**
 * Every cancel of the page's register of exits carries the session's `control` its panel knew when it
 * decided to leave (the exits, the starts left before their first view, the cancels queued for the connection's return);
 * Home Assistant refuses one from before a resume or a take (`calibration_owned`), and the panel stops trying. The
 * cancels outside the register (the row's «Annulla la calibrazione», the maintainer's view's Cancel) are sent as always.
 */
import assert from "node:assert/strict";
import { after, afterEach, test } from "node:test";

import { dom, mount, move, reset, settle, tick } from "./wizard-harness.mjs";

const { CoverCalibration } = await import("../../custom_components/myhome/frontend/panel/panel-cover-calibration.js");
const { cancelWhenBack, followConnection } = await import("../../custom_components/myhome/frontend/panel/panel-calibration-gateway.js");

afterEach(async () => {
  for (const element of document.querySelectorAll("myhome-panel")) element.remove();
  await new Promise((resolve) => setTimeout(resolve, 60)); await settle();
  reset();
});
after(() => dom.window.close());

const ACTION = "myhome/cover_calibration/action";
const later = async (ms = 300) => { await new Promise((resolve) => setTimeout(resolve, ms)); await settle(); };
const sentCancels = (backend) => backend.calls.filter((message) => message.type === ACTION && message.action === "cancel");

function readyable(connection) {
  const listeners = new Set();
  connection.addEventListener = (type, listener) => { if (type === "ready") listeners.add(listener); };
  connection.removeEventListener = (type, listener) => { if (type === "ready") listeners.delete(listener); };
  connection.listeners = listeners;
  return connection;
}

async function toRest(c) {
  await c.startFor("cover.living_one");
  await c.press("begin"); await move(c.backend); await c.press("endpoint"); c.backend.stopped(); await tick();
  assert.equal(c.code(), "A-06");
}

/** The same session resumed and guided from elsewhere (another view of the session, its first heartbeat): `control` moves. */
async function resumedElsewhere(backend) {
  const session = backend.view();
  await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/resume", entry_id: session.entry_id, session_id: session.session_id, client_id: "x" });
  await backend.hass.callWS({ type: ACTION, entry_id: session.entry_id, session_id: session.session_id, attachment: "attachment-1", action: "heartbeat" });
  assert.equal(backend.view().control, session.control + 1);
}

test("«Esci senza salvare»: its cancel carries the session's control", async () => {
  const c = await mount();
  await toRest(c);
  const known = c.backend.view().control;
  c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
  await c.press("leave"); await settle();
  assert.deepEqual(sentCancels(c.backend).map((message) => message.control), [known]);
  assert.equal(c.backend.session.phase, "cancelled");
});

test("past the wait limit: the cancel the wizard sends as it closes carries it too", async () => {
  const c = await mount();
  await toRest(c);
  const known = c.backend.view().control, callWS = c.backend.hass.callWS;
  let first = true;
  // The exit's own cancel never answered; the one sent as the wizard closes goes through.
  c.backend.hass.callWS = (message) => (message.type === ACTION && message.action === "cancel" && first ? ((first = false), new Promise(() => {})) : callWS(message));
  c.panel._calibrationTab._wizard._exitLimitMs = 50;
  c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
  await c.press("leave"); await later(200);
  c.backend.hass.callWS = callWS;
  assert.deepEqual(sentCancels(c.backend).map((message) => message.control), [known]);
  assert.equal(c.backend.session.phase, "cancelled");
});

test("a start left before its first view: its cancel carries that view's control", async () => {
  const c = await mount({ slowHome: true });
  c.backend.hass.states["cover.living_one"] = { state: "closed", attributes: { current_position: 0 } };
  await c.startFor("cover.living_one", "base");
  const radio = c.wiz().querySelector('input[name="slats"][value="no"]');
  radio.checked = true; radio.dispatchEvent(new Event("change", { bubbles: true })); await tick();
  const subscribe = c.backend.hass.connection.subscribeMessage;
  let release;
  c.backend.hass.connection.subscribeMessage = async (callback, message) => {
    if (message.type !== "myhome/cover_calibration/start") return subscribe(callback, message);
    const buffered = [];
    let open = false;
    release = () => { open = true; for (const view of buffered.splice(0)) callback(view); };
    return subscribe((view) => (open ? callback(view) : buffered.push(view)), message);
  };
  await c.press("begin"); await tick();
  c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
  release(); await settle(); await later();
  assert.deepEqual(sentCancels(c.backend).map((message) => message.control), [0]);
  assert.equal(c.backend.session.phase, "cancelled");
});

test("a queued cancel carries the control known when queued: resumed elsewhere since, it is refused and dropped", async () => {
  const c = await mount();
  const connection = readyable(c.backend.hass.connection), { backend } = c;
  await toRest(c);
  const known = backend.view().control, callWS = backend.hass.callWS;
  backend.hass.callWS = (message) => (message.type === ACTION && message.action === "cancel"
    ? Promise.reject(Object.assign(new Error("x"), { code: "home_assistant_error" })) : callWS(message));
  c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
  await c.press("leave"); await settle(); await settle();
  backend.hass.callWS = callWS;
  assert.equal(connection.listeners.size, 1, "queued");
  // Resumed from another page (its register knows nothing of this queued cancel).
  await resumedElsewhere(backend);
  for (const listener of [...connection.listeners]) listener();
  await settle(); await later();
  assert.deepEqual(sentCancels(backend).map((message) => message.control), [known]);
  assert.deepEqual([backend.session.phase, connection.listeners.size], ["briefing", 0], "refused: the session lives on, nothing queued");
});

test("a queued cancel with nothing resumed since still ends the session", async () => {
  const c = await mount();
  const connection = readyable(c.backend.hass.connection), { backend } = c;
  await toRest(c);
  const known = backend.view().control, callWS = backend.hass.callWS;
  backend.hass.callWS = (message) => (message.type === ACTION && message.action === "cancel"
    ? Promise.reject(Object.assign(new Error("x"), { code: "home_assistant_error" })) : callWS(message));
  c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
  await c.press("leave"); await settle(); await settle();
  backend.hass.callWS = callWS;
  for (const listener of [...connection.listeners]) listener();
  await settle(); await later();
  assert.deepEqual(sentCancels(backend).map((message) => message.control), [known]);
  assert.deepEqual([backend.session.phase, connection.listeners.size], ["cancelled", 0]);
});

test("outside the register: the row's «Annulla la calibrazione» and the maintainer's Cancel are sent as always", async () => {
  const session = { entry_id: "one", entity_id: "cover.living_one", session_id: "session-1", sequence: 9, revision: 7, mode: "guided", origin: "wizard",
    phase: "opening", reason: null, values: {}, stop_requested: false, save_modes: ["new"], _started: 0 };
  const c = await mount({ session, owner: false });
  const line = () => c.tab().querySelector('.cal-row[data-entity="cover.living_one"]');
  line().querySelector('[data-action="cal-tab-menu"]').click(); await tick();
  line().querySelector('[data-action="cal-tab-abort"]').click(); await tick();
  c.panel.shadowRoot.querySelector("dialog.cal-dialog [data-abort-confirm]").click(); await later(200);
  assert.deepEqual(sentCancels(c.backend).map((message) => "control" in message), [false]);
  assert.equal(c.backend.session.phase, "cancelled");

  const d = await mount();
  await toRest(d);
  const view = d.backend.view(), host = document.createElement("div"); document.body.append(host);
  d.panel._calibrationTab._wizard.close({ ended: true });
  const engine = new CoverCalibration();
  engine.open({ host, hass: d.backend.hass, t: (key) => key, entity: { entry_id: view.entry_id, entity_id: view.entity_id }, resume: view,
    onCancel: () => {}, onSaved: () => {} });
  await settle();
  host.querySelector("#cal-cancel").click(); await settle();
  assert.deepEqual(sentCancels(d.backend).map((message) => "control" in message), [false]);
  assert.equal(d.backend.session.phase, "cancelled");
});

/**
 * A connection of its own for the queued cancels: its `ready` fired by the test; the session read open and this device's;
 * its cancels logged by name. `read`: what the read waits for first.
 */
function connectionOf(name, sent, { read = null, connected = false } = {}) {
  const listeners = new Set();
  return {
    connected,
    ready: () => { for (const listener of [...listeners]) listener(); },
    connection: {
      addEventListener: (type, listener) => { if (type === "ready") listeners.add(listener); },
      removeEventListener: (type, listener) => { if (type === "ready") listeners.delete(listener); },
      subscribeMessage: async (callback) => { callback({ owner: true, read_only: false, attachment: `${name}-attachment` }); return () => {}; },
    },
    callWS: async (message) => {
      if (message.type === "myhome/cover_profiles/read") {
        await read;
        return { calibration: { session_id: "queued-session", phase: "briefing", recoverable: true, client_owner: true, sequence: 3 } };
      }
      if (message.type === ACTION && message.action === "cancel") sent.push(`${name}:cancel`);
      return {};
    },
  };
}
const queuedSession = { entry_id: "one", entity_id: "cover.living_one", session_id: "queued-session", control: 2 };

test("a cancel queued on a connection the panel has left, its twin already waiting on the new one: one being sent then sends nothing", async () => {
  const sent = [];
  let open;
  const a = connectionOf("a", sent, { read: new Promise((resolve) => { open = resolve; }) }), b = connectionOf("b", sent);
  let current = a;
  assert.equal(cancelWhenBack(a, queuedSession, () => current), true);
  current = b;
  assert.equal(cancelWhenBack(b, queuedSession, () => current), true);
  a.ready(); await settle();
  followConnection();
  open(); await settle();
  assert.deepEqual(sent, [], "the one left behind sends nothing");
  b.ready(); await settle();
  assert.deepEqual(sent, ["b:cancel"], "the one on the panel's connection, once");
});

test("a cancel queued for the connection's return follows the panel to a connection already up: it goes at once", async () => {
  const sent = [];
  const a = connectionOf("a", sent), down = connectionOf("down", sent), up = connectionOf("up", sent, { connected: true });
  let current = a;
  assert.equal(cancelWhenBack(a, queuedSession, () => current), true);
  current = down;
  followConnection(); await settle();
  assert.deepEqual(sent, [], "a connection not up yet: it waits for its return");
  current = up;
  followConnection(); await settle();
  assert.deepEqual(sent, ["up:cancel"], "a connection already up: no return to wait for");
  up.ready(); down.ready(); a.ready(); await settle();
  assert.deepEqual(sent, ["up:cancel"], "sent once");
});
