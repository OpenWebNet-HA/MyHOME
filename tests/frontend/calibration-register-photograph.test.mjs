/**
 * The register of the exits that cancel, and the save Home Assistant writes, at their edges: a photograph.
 * Every cell records what the user and Home Assistant get.
 *
 * - `n1`: a cancel queued for the connection's return (Home Assistant refused it, or the socket dropped), then the same
 *   page resumes that session outside the wizard: the maintainer's view as the Devices tab opens it (`devices`), the
 *   same taking control (`claim`), the Calibration tab's own fallback view (`openSession`). Then the connection's
 *   `ready`. Records the cancels queued after the resume, the session's phase after `ready`, the cancels sent.
 * - `n2`: a start left before its first view (`abandon`): the ✕ (`x`), the ✕ then the panel drawn again (`xRedraw`),
 *   the panel drawn again alone (`redraw`), resumed from the list when it offers it (`resume`) or not (`no`). Records the
 *   row while the abandon waits, where the resume led, the session's phase once the first view is in.
 * - `r2`: an exit's cancel on its way (unanswered), the same page resuming that session meanwhile (the wizard's own
 *   resume, its owner present again at once), then that cancel answered. Records the session's phase.
 * - `r1`: a cancel while Home Assistant writes the save: «Esci senza salvare» under the ✕'s question (`x`), under
 *   «Calibrazione in corso» (`q`), the row's «Annulla la calibrazione» (`row`), the maintainer's view's Cancel (`view`),
 *   the write ending saved (`ok`) or failing (`fails`). Records what is shown before the write ends, then where the
 *   panel is, the session's phase, the cancels queued.
 *
 * `TODO`: the cells still wrong, with the label of the correction they wait for; `CHANGED`: the cells this change
 * corrected (wrong when the photograph was taken), with the label of the correction (one label for the cells one
 * correction fixed).
 */
import assert from "node:assert/strict";
import { after, afterEach, describe, test } from "node:test";

import { CalibrationWizard } from "../../custom_components/myhome/frontend/panel/panel-calibration-wizard.js";
import { dom, mount, move, reset, settle, tick } from "./wizard-harness.mjs";
import { coverInventory } from "./fake-calibration.mjs";

const { CoverCalibration } = await import("../../custom_components/myhome/frontend/panel/panel-cover-calibration.js");
const { LiveCalibrationGateway } = await import("../../custom_components/myhome/frontend/panel/panel-calibration-gateway.js");

afterEach(async () => {
  for (const element of document.querySelectorAll("myhome-panel")) element.remove();
  await new Promise((resolve) => setTimeout(resolve, 60)); await settle();
  reset();
});
after(() => dom.window.close());

const ACTION = "myhome/cover_calibration/action";
const later = async (ms = 300) => { await new Promise((resolve) => setTimeout(resolve, ms)); await settle(); };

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
const ready = async (connection) => { for (const listener of [...connection.listeners]) listener(); await settle(); await later(); };
const cancels = (backend) => backend.calls.filter((message) => message.type === ACTION && message.action === "cancel").length;

async function toRest(c) {
  await c.startFor("cover.living_one");
  await c.press("begin"); await move(c.backend); await c.press("endpoint"); c.backend.stopped(); await tick();
  assert.equal(c.code(), "A-06");
}
const devices = (c) => c.root.querySelector('[data-action="cover-view"][data-id="devices"]');
const tabOf = (panel) => panel.shadowRoot.getElementById("cover-calibration-tab");
function row(panel) {
  const tab = tabOf(panel), line = tab?.querySelector('.cal-row[data-entity="cover.living_one"]');
  if (!line || tab.querySelector(".wiz")) return null;
  const busy = !!tab.querySelector(".cal-tab-busy") || !!tab.querySelector('[data-action="cal-tab-measure"]')?.disabled;
  return [line.querySelector(".cal-badge")?.textContent.trim(), line.querySelector('[data-action="cal-tab-session"]')?.textContent.trim(), busy && "busy"].filter(Boolean).join(" | ");
}
function where(panel) {
  if (!panel?.isConnected) return "away";
  if (panel._coverView !== "calibration") return panel._coverView;
  return tabOf(panel)?.querySelector(".wiz")?.dataset.code ?? panel._calibrationTab._mode.kind;
}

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
  await settle(); await later();
  return again;
}

function cell(name, run, expect, todo = null, changed = null) {
  const label = todo ?? changed;
  test(`${name}${label ? ` (${label})` : ""}`, { todo: todo && !process.env.PHOTO ? `${todo}` : false }, async () => {
    const seen = await run();
    if (process.env.PHOTO) { console.log(`PHOTO ${JSON.stringify([name, seen])}`); return; }
    assert.deepEqual(seen, expect);
  });
}

// ---------- n1: a queued cancel, then a resume outside the wizard ----------

async function n1(route, cause) {
  const c = await mount({ inventory: inventory() });
  const connection = readyable(c.backend.hass.connection), { backend } = c;
  await toRest(c);
  c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
  const callWS = backend.hass.callWS;
  // Refused with the connection alive, or every command lost with the socket: the wizard closes, the cancel is queued.
  backend.hass.callWS = (message) => (cause === "dropped" || (message.type === ACTION && message.action === "cancel")
    ? Promise.reject(Object.assign(new Error("x"), { code: cause === "dropped" ? 3 : "home_assistant_error" })) : callWS(message));
  await c.press("leave"); await settle(); await settle();
  backend.hass.callWS = callWS;
  assert.equal(c.wiz(), null);
  const session = backend.view();
  let engine = null;
  if (route === "openSession") {
    // The list read again (after a drop its last read failed): the row offers the session.
    const tab = c.panel._calibrationTab;
    tab.refresh(); await settle(); await later();
    tab._wizard.handles = () => false;
    tab._openSession(session.entry_id);
    engine = tab._calibration;
  } else {
    const host = document.createElement("div"); document.body.append(host);
    engine = new CoverCalibration();
    engine.open({ host, hass: backend.hass, t: (key) => key, entity: { entry_id: session.entry_id, entity_id: session.entity_id },
      resume: session, ...(route === "claim" ? { claim: true } : {}), onCancel: () => {}, onSaved: () => {} });
  }
  await settle();
  const queued = connection.listeners.size;
  await ready(connection);
  const seen = { queued: `${queued}`, phase: backend.session.phase, cancels: cancels(backend) };
  engine.close();
  return seen;
}

// ---------- n2: a start left before its first view ----------

/** The start's first view held back (the session already in Home Assistant). */
function lateFirstView(c) {
  const subscribe = c.backend.hass.connection.subscribeMessage;
  let release;
  c.backend.hass.connection.subscribeMessage = async (callback, message) => {
    if (message.type !== "myhome/cover_calibration/start") return subscribe(callback, message);
    const buffered = [];
    let open = false;
    release = () => { open = true; for (const view of buffered.splice(0)) callback(view); };
    return subscribe((view) => (open ? callback(view) : buffered.push(view)), message);
  };
  return () => release?.();
}

async function n2(door, resuming) {
  const c = await mount({ inventory: inventory(), slowHome: true });
  c.backend.hass.states["cover.living_one"] = { state: "closed", attributes: { current_position: 0 } };
  await c.startFor("cover.living_one", "base");
  const radio = c.wiz().querySelector('input[name="slats"][value="no"]');
  radio.checked = true; radio.dispatchEvent(new Event("change", { bubbles: true })); await tick();
  const release = lateFirstView(c);
  await c.press("begin"); await tick();
  assert.ok(c.backend.session, "the session is in Home Assistant");
  if (door !== "redraw") { c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle(); await later(); }
  const panel = door === "x" ? c.panel : await redraw(c);
  const seen = { during: `${where(panel)} · ${row(panel)}`, resumed: "-" };
  const button = where(panel) === "list" ? tabOf(panel).querySelector('.cal-row[data-entity="cover.living_one"] [data-action="cal-tab-session"]') : null;
  if (resuming === "resume" && button) { button.click(); await settle(); seen.resumed = where(panel); }
  release(); await settle(); await later();
  seen.after = `${c.backend.session.phase} · ${where(panel)}`;
  return seen;
}

// ---------- r2: an exit's cancel answered after a resume from the same page ----------

async function r2() {
  const c = await mount({ inventory: inventory() });
  const { backend } = c;
  await toRest(c);
  c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
  const callWS = backend.hass.callWS, held = [];
  let holding = true;
  // Every cancel unanswered until `answer` (Home Assistant silent past every limit), then handled in the order sent.
  backend.hass.callWS = (message) => (message.type === ACTION && message.action === "cancel" && holding
    ? new Promise((resolve) => { held.push(() => resolve(callWS(message).catch((error) => { throw error; }))); }) : callWS(message));
  const answer = () => { holding = false; for (const go of held.splice(0)) go(); };
  // The exit gives up on the answer at once (as past its limit): the wizard closes, its cancels still on their way.
  c.panel._calibrationTab._wizard._exitLimitMs = 50;
  await c.press("leave"); await later(200);
  assert.ok(held.length, "the exit's cancel on its way");
  // The same page resumes the session meanwhile (the wizard's own resume: its owner present again at once).
  const session = backend.view(), host = document.createElement("div"); document.body.append(host);
  const gateway = new LiveCalibrationGateway({ onChange: () => {} });
  gateway.resume({ host, hass: backend.hass, t: (key) => key, entity: { entry_id: session.entry_id, entity_id: session.entity_id }, session,
    onSaved: () => {}, onCancel: () => {} });
  await settle();
  answer(); await settle(); await later();
  backend.hass.callWS = callWS;
  const seen = { phase: backend.session.phase };
  gateway.close({ leave: false });
  return seen;
}

// ---------- r1: a cancel while Home Assistant writes the save ----------

/** Home Assistant writes the save (`saving`, published). */
function saving(backend) {
  Object.assign(backend.session, { phase: "saving", values: { opening_time: 20, closing_time: 21 } });
  backend.emit();
}
/** The write ends: saved; or failed, back to the summary unless a close was asked meanwhile (it applies then). */
function written(backend, ok) {
  if (ok) { backend.session.phase = "saved"; backend.emit(); return; }
  backend.session.phase = "review";
  if (!backend.closeAsked?.()) backend.emit();
}
const notice = (root) => [...root.querySelectorAll('.notice.error:not([hidden]), #cal-reason:not([hidden]), .cal-abort-error:not([hidden]), .wiz-notice:not([hidden])')]
  .map((element) => element.textContent.trim()).filter(Boolean).join(" / ") || "-";

async function r1(route, ok) {
  if (route === "row") {
    const session = { entry_id: "one", entity_id: "cover.living_one", session_id: "session-1", sequence: 9, revision: 7, mode: "guided", origin: "wizard",
      phase: "review", reason: null, values: { opening_time: 20, closing_time: 21 }, stop_requested: false, save_modes: ["new"], _started: null };
    const c = await mount({ inventory: inventory(), session, owner: false });
    const connection = readyable(c.backend.hass.connection), { backend, panel } = c;
    saving(backend); await settle(); await later();
    const line = () => c.tab().querySelector('.cal-row[data-entity="cover.living_one"]');
    line().querySelector('[data-action="cal-tab-menu"]').click(); await tick();
    line().querySelector('[data-action="cal-tab-abort"]').click(); await tick();
    const dialog = panel.shadowRoot.querySelector("dialog.cal-dialog");
    dialog.querySelector("[data-abort-confirm]").click(); await later(400);
    const seen = { during: `${dialog.open && dialog.isConnected ? "open" : "closed"} · ${notice(dialog)}` };
    written(backend, ok); await settle(); await later(400);
    const open = panel.shadowRoot.querySelector("dialog.cal-dialog[open]");
    seen.after = `${open ? `open · ${notice(open)}` : "closed"} · ${backend.session.phase} · ${connection.listeners.size}`;
    return seen;
  }
  const c = await mount({ inventory: inventory() });
  const connection = readyable(c.backend.hass.connection), { backend } = c;
  await toRest(c);
  if (route === "view") {
    // The maintainer's view of this page's own session (the Calibration tab's fallback, or the Devices tab's).
    const session = backend.view(), host = document.createElement("div"); document.body.append(host);
    c.panel._calibrationTab._wizard.close({ ended: true });
    const engine = new CoverCalibration();
    let done = "-";
    engine.open({ host, hass: backend.hass, t: (key) => key, entity: { entry_id: session.entry_id, entity_id: session.entity_id }, resume: session,
      onCancel: () => { done = "cancelled"; }, onSaved: () => { done = "saved"; } });
    await settle();
    saving(backend); await settle();
    host.querySelector("#cal-cancel").click(); await settle(); await later(50);
    const seen = { during: `${done} · ${notice(host)}` };
    written(backend, ok); await settle(); await later();
    seen.after = `${done} · ${notice(host)} · ${backend.session.phase} · ${connection.listeners.size}`;
    engine.close();
    return seen;
  }
  saving(backend); await settle();
  if (route === "x") { c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle(); c.wiz().querySelector('.wiz-dialog:not([hidden]) [data-wiz="leave"]').click(); }
  else { devices(c).click(); await settle(); c.wiz().querySelector('.wiz-nav-dialog:not([hidden]) [data-wiz="nav-discard"]').click(); }
  await settle(); await later(50);
  const wizard = tabOf(c.panel)?.querySelector(".wiz");
  const seen = { during: `${where(c.panel)} · ${wizard ? notice(wizard) : "-"}` };
  written(backend, ok); await settle(); await later();
  if (c.panel._coverView !== "calibration") { c.panel.shadowRoot.querySelector('[data-action="cover-view"][data-id="calibration"]').click(); await settle(); await later(); }
  seen.after = `${where(c.panel)} · ${row(c.panel)} · ${backend.session.phase} · ${connection.listeners.size}`;
  return seen;
}

/** What each cell sees today. */
const EXPECT = {
  "n1 × claim × dropped": { queued: "0", phase: "briefing", cancels: 0 },
  "n1 × claim × refused": { queued: "0", phase: "briefing", cancels: 0 },
  "n1 × devices × dropped": { queued: "0", phase: "briefing", cancels: 0 },
  "n1 × devices × refused": { queued: "0", phase: "briefing", cancels: 0 },
  "n1 × openSession × dropped": { queued: "0", phase: "briefing", cancels: 0 },
  "n1 × openSession × refused": { queued: "0", phase: "briefing", cancels: 0 },
  "n2 × redraw × no": { during: "list · To calibrate | busy", resumed: "-", after: "cancelled · list" },
  "n2 × redraw × resume": { during: "list · To calibrate | busy", resumed: "-", after: "cancelled · list" },
  "n2 × x × no": { during: "list · To calibrate | busy", resumed: "-", after: "cancelled · list" },
  "n2 × x × resume": { during: "list · To calibrate | busy", resumed: "-", after: "cancelled · list" },
  "n2 × xRedraw × no": { during: "list · To calibrate | busy", resumed: "-", after: "cancelled · list" },
  "n2 × xRedraw × resume": { during: "list · To calibrate | busy", resumed: "-", after: "cancelled · list" },
  "r1 × q × fails": { during: "A-21 · -", after: "list · To calibrate · cancelled · 0" },
  "r1 × q × ok": { during: "A-21 · -", after: "list · To calibrate · saved · 0" },
  "r1 × row × fails": { during: "open · -", after: "closed · cancelled · 0" },
  "r1 × row × ok": { during: "open · -", after: "closed · saved · 0" },
  "r1 × view × fails": { during: "- · -", after: "cancelled · calReason_cancelled · cancelled · 0" },
  "r1 × view × ok": { during: "- · -", after: "saved · - · saved · 0" },
  "r1 × x × fails": { during: "A-21 · -", after: "list · To calibrate · cancelled · 0" },
  "r1 × x × ok": { during: "A-21 · -", after: "list · To calibrate · saved · 0" },
  "r2 × late × resume": { phase: "briefing" },
};

/** The cells still wrong (todo), with the label of the correction they wait for. */
const TODO = {
};

/** The cells this change corrected (todo in the photograph), with the label of the correction. */
const CHANGED = {
  "n1 × claim × dropped": "N1",
  "n1 × claim × refused": "N1",
  "n1 × devices × dropped": "N1",
  "n1 × devices × refused": "N1",
  "n1 × openSession × dropped": "N1",
  "n1 × openSession × refused": "N1",
  "n2 × redraw × no": "N2",
  "n2 × redraw × resume": "N2",
  "n2 × xRedraw × no": "N2",
  "n2 × xRedraw × resume": "N2",
  "r1 × q × fails": "S1",
  "r1 × q × ok": "2",
  "r1 × row × fails": "R1",
  "r1 × row × ok": "R1",
  "r1 × view × fails": "R1",
  "r1 × view × ok": "R1",
  "r1 × x × fails": "S1",
  "r1 × x × ok": "2",
  "r2 × late × resume": "R2",
};

describe("the register's edges and the save being written: photograph", () => {
  for (const route of ["devices", "claim", "openSession"]) for (const cause of ["refused", "dropped"]) {
    const name = `n1 × ${route} × ${cause}`;
    cell(name, () => n1(route, cause), EXPECT[name], TODO[name] ?? null, CHANGED[name] ?? null);
  }
  for (const door of ["x", "xRedraw", "redraw"]) for (const resuming of ["no", "resume"]) {
    const name = `n2 × ${door} × ${resuming}`;
    cell(name, () => n2(door, resuming), EXPECT[name], TODO[name] ?? null, CHANGED[name] ?? null);
  }
  cell("r2 × late × resume", () => r2(), EXPECT["r2 × late × resume"], TODO["r2 × late × resume"] ?? null, CHANGED["r2 × late × resume"] ?? null);
  for (const route of ["x", "q", "row", "view"]) for (const ok of [true, false]) {
    const name = `r1 × ${route} × ${ok ? "ok" : "fails"}`;
    cell(name, () => r1(route, ok), EXPECT[name], TODO[name] ?? null, CHANGED[name] ?? null);
  }
});

for (const ok of [true, false]) {
  test(`a cancel queued for the connection's return that finds the save being written waits for it: ${ok ? "written, the session ends saved" : "failed, it is cancelled"}`, async () => {
    const c = await mount();
    const connection = readyable(c.backend.hass.connection), { backend } = c;
    await toRest(c);
    const callWS = backend.hass.callWS;
    backend.hass.callWS = (message) => (message.type === ACTION && message.action === "cancel"
      ? Promise.reject(Object.assign(new Error("x"), { code: "home_assistant_error" })) : callWS(message));
    c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
    c.wiz().querySelector('.wiz-dialog:not([hidden]) [data-wiz="leave"]').click(); await settle(); await settle();
    backend.hass.callWS = callWS;
    assert.equal(connection.listeners.size, 1, "queued");
    // The save another view of the session started meanwhile, still being written when the connection returns.
    saving(backend);
    for (const listener of [...connection.listeners]) listener();
    await later(100);
    assert.equal(backend.closeAsked(), true, "the queued cancel waits for the write");
    written(backend, ok); await later();
    assert.deepEqual([backend.session.phase, connection.listeners.size], [ok ? "saved" : "cancelled", 0]);
  });
}
