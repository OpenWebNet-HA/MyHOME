/**
 * The ways out of the calibration wizard, state by state: a photograph of the agreed behaviour.
 * Every cell is one state × one door, driven with the browser's own sequence of events for that door,
 * and checks what reaches Home Assistant (in order, how many), what stays in view (the screen or a question), where the
 * panel goes, the history entry and, where it matters, the focus.
 *
 * Doors: the header's ✕; Escape (keydown, then a cancel and a close only when nothing answered the key); the browser's
 * Back; Android's back (a cancel with no key); the frame closed by the browser (close only, or an unpreventable cancel
 * then close); another tab of the panel and a filter (the panel's guard, as a gateway or a link); leaving the panel for
 * another page of Home Assistant (the address first, then the element removed); the panel drawn again by Home Assistant on
 * the same page; the page closed or reloaded; the screens' own buttons.
 */
import assert from "node:assert/strict";
import { after, afterEach, describe, test } from "node:test";

import { dom, holdVerbs, mount, move, reset, settle, tick, waitFor } from "./wizard-harness.mjs";
import { coverInventory } from "./fake-calibration.mjs";

afterEach(reset);
after(() => dom.window.close());

const ACTION = "myhome/cover_calibration/action";

/**
 * Everything the panel sends from now on: the session's verbs (no heartbeat, no `show`) and Home Assistant's services.
 * The owner's `detach` that keeps the session to resume is `detach:keep`.
 */
function record(backend) {
  const sent = [], callWS = backend.hass.callWS, callService = backend.hass.callService;
  backend.hass.callWS = (message) => {
    if (message.type === ACTION && !["heartbeat", "show"].includes(message.action)) sent.push(message.action === "detach" && message.keep ? "detach:keep" : message.action);
    return callWS(message);
  };
  backend.hass.callService = (domain, service, data) => { sent.push(`${domain}.${service}`); return callService(domain, service, data); };
  return sent;
}

/** The connection lost: every command refused until `online()`; the connection's `ready` as `cancelWhenBack` hears it. */
function lose(backend) {
  let up = false;
  const callWS = backend.hass.callWS, listeners = new Map();
  backend.hass.callWS = async (message) => {
    if (!up && message.type !== "myhome/cover_profiles/overview") throw Object.assign(new Error("socket"), { code: 3 });
    return callWS(message);
  };
  Object.assign(backend.hass.connection, { addEventListener: (type, listener) => listeners.set(type, listener),
    removeEventListener: (type, listener) => { if (listeners.get(type) === listener) listeners.delete(type); } });
  return { online: async () => { up = true; listeners.get("ready")?.(); await settle(); }, waiting: () => listeners.has("ready") };
}

/** The connection's `ready` only (the connection up): whether a cancel waits for it. */
function readyEvents(backend) {
  const listeners = new Map();
  Object.assign(backend.hass.connection, { addEventListener: (type, listener) => listeners.set(type, listener),
    removeEventListener: (type, listener) => { if (listeners.get(type) === listener) listeners.delete(type); } });
  return { ready: () => listeners.get("ready")?.(), waiting: () => listeners.has("ready") };
}

const wizard = (c) => c.panel._calibrationTab._wizard;
const frame = (c) => c.wiz().closest("dialog");
const devices = (c) => c.root.querySelector('[data-action="cover-view"][data-id="devices"]');

// ---------- states ----------

/** The basic calibration's «Prima di iniziare» (C-35), the cover reported closed at a known 0. */
async function toBasic(c, { slats = "no" } = {}) {
  c.backend.hass.states["cover.living_one"] = { state: "closed", attributes: { current_position: 0 } };
  await c.startFor("cover.living_one", "base");
  const radio = c.wiz().querySelector(`input[name="slats"][value="${slats}"]`);
  radio.checked = true; radio.dispatchEvent(new Event("change", { bubbles: true })); await tick();
}

/** At rest with a session open (A-06, after the first positioning). */
async function toRest(c) {
  await c.startFor("cover.living_one");
  await c.press("begin"); await move(c.backend); await c.press("endpoint"); c.backend.stopped(); await tick();
  assert.equal(c.code(), "A-06");
}

/** The summary of the measured model (A-21v), the check offered. */
async function toReview(c) {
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
  assert.equal(c.code(), "A-21v");
}

const STATES = {
  /** «Prima di iniziare» (A-03): no session yet. */
  async before(c) { await c.startFor("cover.living_one"); assert.equal(c.code(), "A-03"); },
  /** The basic calibration's start, its first view not back (Home Assistant's answer held until `c.release()`). */
  opening: {
    mount: { slowHome: true },
    async reach(c) {
      await toBasic(c);
      let release;
      const gate = new Promise((resolve) => { release = resolve; }), subscribe = c.backend.hass.connection.subscribeMessage;
      c.backend.hass.connection.subscribeMessage = async (callback, message) => {
        if (message.type !== "myhome/cover_calibration/start") return subscribe(callback, message);
        await gate;
        return subscribe(callback, message);
      };
      c.release = async () => { release(); await waitFor(() => c.backend.session?.phase === "cancelled", "the session cancelled"); await settle(); };
      await c.press("begin");
      assert.equal(c.backend.session, null, "no view yet");
    },
  },
  /** The basic calibration's first close (C-04, `rehoming`): nothing measured. */
  firstClose: {
    mount: { slowHome: true },
    async reach(c) { await toBasic(c); await c.press("begin"); assert.deepEqual([c.backend.session.phase, c.code()], ["rehoming", "C-04"]); },
  },
  /** Home Assistant's close before «Solo i tempi» (C-04, no session yet). */
  async homing(c) {
    c.backend.hass.states["cover.kitchen_two"] = { state: "closed", attributes: { current_position: 0 } };
    await c.startFor("cover.kitchen_two", "base");
    const radio = c.wiz().querySelector('input[name="slats"][value="no"]');
    radio.checked = true; radio.dispatchEvent(new Event("change", { bubbles: true })); await tick();
    Object.assign(wizard(c)._local, { path: "C", scope: "times_only" });
    c.backend.hass.states["cover.kitchen_two"] = { state: "open", attributes: { current_position: 100 } };
    await c.press("begin");
    assert.equal(c.code(), "C-04");
    assert.ok(wizard(c)._local.homing, "Home Assistant's close");
  },
  /** The motor on in a run of this tab's session (A-04, path A's first positioning): its Stop ends the measurement. */
  async run(c) {
    await c.startFor("cover.living_one");
    await c.press("begin"); await tick();
    assert.equal(c.code(), "A-04");
    assert.ok(c.wiz().querySelector('.wiz-actions [data-wiz="stop"]:not(:disabled)'), "the red Stop on offer");
  },
  /** The return before a repeated ascent (C-40), the motor on. */
  async rehome(c) {
    await toBasic(c, { slats: "yes" });
    await c.press("begin");
    await c.press("run:open"); c.backend.started(); c.backend.tick(14.2); await c.press("endpoint");
    await c.press("repeat:opening");
    c.backend.backRunning(); c.backend.tick(5.5); c.backend.emit(); await tick();
    assert.deepEqual([c.backend.session.phase, c.code()], ["rehoming", "C-40"]);
    assert.ok(c.wiz().querySelector('.wiz-actions [data-wiz="stop"]:not(:disabled)'));
  },
  /** The check run of the measured model (A-30): its Stop keeps the measurement. */
  async check(c) {
    await toReview(c);
    await c.press("check-start"); await tick(6);
    c.backend.started(); c.backend.tick(5); c.backend.emit(); await tick();
    assert.equal(c.code(), "A-30");
  },
  rest: toRest,
  review: toReview,
  /** S-01 of this tab's own session (the ✕ with the motor on). */
  async s01(c) {
    await STATES.run(c);
    c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
    assert.deepEqual([c.code(), c.backend.session.phase, c.wiz().querySelector(".wiz-head .wiz-x").dataset.wiz], ["S-01", "interrupted", "close"]);
  },
  /** A run another device took over: this tab only follows it (the motor on). */
  async reader(c) {
    await STATES.run(c);
    c.backend.takenElsewhere(); await tick();
    assert.equal(wizard(c)._gateway.view.read_only, true);
  },
  /** S-06: Home Assistant reported the session's lease over, its last view still in the wizard. */
  async s06(c) {
    await toRest(c);
    wizard(c)._gateway._engine._expired = true; wizard(c)._render();
    assert.deepEqual([c.code(), c.wiz().querySelector(".wiz-head .wiz-x").dataset.wiz], ["S-06", "close"]);
  },
  /** «Calibrazione in corso» waiting (another tab asked to leave a session at rest). */
  async nav(c) {
    await toRest(c);
    devices(c).click(); await settle();
    assert.equal(c.wiz().querySelector(".wiz-nav-dialog").hidden, false);
  },
  /**
   * «Calibrazione in corso» waiting on S-06 (its ✕ is «Chiudi»). Another tab no longer asks there (rule 9: S-06 moves
   * on): the question is opened as the panel's guard would, to keep every ✕ its «Resta» wherever it shows.
   */
  async navS06(c) {
    await STATES.s06(c);
    wizard(c)._askNav(); await settle();
    assert.equal(c.wiz().querySelector(".wiz-nav-dialog").hidden, false);
  },
};

// ---------- doors ----------

/** An Escape on what has the focus in the frame (else the wizard); a close request follows only if nothing answered it. */
function escape(c, init = {}) {
  const active = c.root.activeElement, target = active && c.wiz()?.contains(active) ? active : c.wiz();
  const key = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true, composed: true, ...init });
  target.dispatchEvent(key);
  if (key.defaultPrevented) return;
  const dialog = frame(c), request = new Event("cancel", { cancelable: true });
  dialog.dispatchEvent(request);
  if (request.defaultPrevented) return;
  dialog.close(); dialog.dispatchEvent(new Event("close"));
}

const DOORS = {
  "the ✕": (c) => c.wiz().querySelector(".wiz-head .wiz-x").click(),
  Escape: (c) => escape(c),
  "the browser's Back": async () => { window.history.back(); await new Promise((resolve) => setTimeout(resolve, 20)); },
  /** Android's back: a cancel with no key before it; the browser closes the frame only if it is not prevented. */
  "Android's back": (c) => {
    const dialog = frame(c), request = new Event("cancel", { cancelable: true });
    dialog.dispatchEvent(request);
    if (!request.defaultPrevented) { dialog.close(); dialog.dispatchEvent(new Event("close")); }
  },
  "a close by the browser": (c) => { const dialog = frame(c); dialog.close(); dialog.dispatchEvent(new Event("close")); },
  "an unpreventable cancel, then a close": (c) => {
    const dialog = frame(c);
    dialog.dispatchEvent(new Event("cancel", { cancelable: false }));
    dialog.close(); dialog.dispatchEvent(new Event("close"));
  },
  "another tab": (c) => devices(c).click(),
  "a filter": (c) => { const field = c.root.getElementById("category"); field.value = "cover"; field.dispatchEvent(new Event("change", { bubbles: true })); },
  /** Another page of Home Assistant: its router writes the address, then the panel's element goes. */
  "another page of Home Assistant": (c) => {
    window.history.pushState(null, "", "/lovelace/0");
    window.dispatchEvent(new Event("location-changed"));
    c.panel.remove();
  },
  /** Home Assistant draws the panel again on the same page (a new element, the old one removed). */
  "the panel drawn again": (c) => {
    c.panel.remove();
    const again = document.createElement("myhome-panel");
    again.hass = c.backend.hass;
    document.body.append(again);
  },
  /** Home Assistant hands the panel another connection object (the panel starts again on the same page). */
  "a new connection": (c) => { c.panel.hass = { ...c.backend.hass, connection: { ...c.backend.hass.connection } }; },
};
const X_LIKE = ["the ✕", "Escape", "the browser's Back", "Android's back", "a close by the browser", "an unpreventable cancel, then a close"];

// ---------- what a cell sees ----------

const where = (c) => !c.panel.isConnected ? "away" : c.panel._coverView !== "calibration" ? c.panel._coverView
  : c.tab()?.querySelector(".wiz") ? c.code() : c.panel._calibrationTab._mode.kind;
const question = (c) => {
  const wiz = c.panel.isConnected ? c.tab()?.querySelector(".wiz") : null;
  if (!wiz) return null;
  if (wiz.querySelector(".wiz-nav-dialog:not([hidden])")) return "nav";
  return wiz.querySelector(".wiz-dialog:not(.wiz-nav-dialog):not([hidden])") ? "exit" : null;
};

/**
 * One cell: the state, the door, then what reached Home Assistant, where the panel is and the question in view.
 * `expect.layer`: whether the wizard keeps its history entry (Back stays in it). `after`: more checks.
 */
function cell(state, door, expect, { todo, setup, after: more, name } = {}) {
  const entry = typeof STATES[state] === "function" ? { reach: STATES[state] } : STATES[state];
  test(name || `${state} × ${door}`, todo ? { todo } : {}, async () => {
    const c = await mount(entry.mount || {});
    await entry.reach(c);
    const extra = setup ? await setup(c) : null;
    c.sent = record(c.backend);
    await DOORS[door](c);
    await settle(); await settle();
    if (c.release) await c.release();
    assert.deepEqual(c.sent, expect.sent, "what reached Home Assistant");
    assert.equal(where(c), expect.where, "where the panel is");
    assert.equal(question(c), expect.question ?? null, "the question in view");
    if (expect.layer != null) assert.equal(!!c.panel._calibrationTab._layer, expect.layer, "the wizard's history entry");
    if (expect.phase) assert.equal(c.backend.session?.phase, expect.phase, "the session in Home Assistant");
    await more?.(c, extra);
  });
}

// ---------- the matrix ----------

describe("before the session (A-03): closing costs nothing", () => {
  for (const door of X_LIKE) cell("before", door, { sent: [], where: "list", layer: false });
  // Back on the list, the focus on what opened the wizard.
  test("before × Escape: the focus back on what opened the wizard", async () => {
    const c = await mount();
    const opener = c.tab().querySelector('[data-action="cal-tab-measure"]');
    opener.focus(); opener.click(); await tick();
    escape(c); await settle();
    assert.deepEqual([where(c), c.root.activeElement], ["list", c.tab().querySelector('[data-action="cal-tab-measure"]')]);
  });
  cell("before", "another tab", { sent: [], where: "devices" });
});

// Rule 1: the start before its first view. Leaving asks nothing; the start is cancelled once its view comes.
describe("the start before its first view", () => {
  for (const door of X_LIKE) cell("opening", door, { sent: ["cancel"], where: "list", phase: "cancelled", layer: false });
  cell("opening", "another tab", { sent: ["cancel"], where: "devices", phase: "cancelled" });
  cell("opening", "another page of Home Assistant", { sent: ["cancel"], where: "away", phase: "cancelled" });
  cell("opening", "the panel drawn again", { sent: ["cancel"], where: "away", phase: "cancelled" });
});

// Rule 2: the basic calibration's first close (C-04): Stop and cancel, no question.
describe("the first close (C-04)", () => {
  for (const door of X_LIKE) cell("firstClose", door, { sent: ["stop", "cancel"], where: "list", phase: "cancelled", layer: false });
  cell("firstClose", "another tab", { sent: ["stop", "cancel"], where: "devices", phase: "cancelled" });
  // Rule 2 for another page of Home Assistant too: Stop and cancel, as another tab (agreed behaviour).
  cell("firstClose", "another page of Home Assistant", { sent: ["stop", "cancel"], where: "away", phase: "cancelled" });
  // A redraw never changes the session: it keeps it to resume (agreed behaviour: the promise to resume is kept; its owner
  // absent at once, the session held 10 minutes at most).
  cell("firstClose", "the panel drawn again", { sent: ["detach:keep"], where: "away", phase: "rehoming" });
});

// Rule 2: Home Assistant's close before «Solo i tempi» (no session): its Stop, then out.
describe("the close before «Solo i tempi»", () => {
  for (const door of X_LIKE) cell("homing", door, { sent: ["cover.stop_cover"], where: "list", layer: false });
  cell("homing", "another tab", { sent: ["cover.stop_cover"], where: "devices" });
  // Rule 2 for another page of Home Assistant too: its Stop (agreed behaviour); a redraw sends nothing.
  cell("homing", "another page of Home Assistant", { sent: ["cover.stop_cover"], where: "away" });
  cell("homing", "the panel drawn again", { sent: [], where: "away" });
});

// Rule 3: the motor on in a measurement.
describe("the motor on in a run (A-04)", () => {
  for (const door of X_LIKE) {
    cell("run", door, { sent: ["stop"], where: "S-01", question: null, phase: "interrupted", layer: true });
  }
  cell("run", "another tab", { sent: ["stop", "cancel"], where: "devices", phase: "cancelled" });
  cell("run", "a filter", { sent: ["stop", "cancel"], where: "list", phase: "cancelled" });
  // Rule 3: leaving for another page of Home Assistant is Stop and cancel, as another tab (agreed behaviour).
  cell("run", "another page of Home Assistant", { sent: ["stop", "cancel"], where: "away", phase: "cancelled" });
  // A panel drawn again on the same page, or a new connection, never stops anything nor changes the session: it keeps
  // it to resume (agreed behaviour: the promise to resume is kept).
  cell("run", "the panel drawn again", { sent: ["detach:keep"], where: "away", phase: "starting_close" });
  cell("run", "a new connection", { sent: ["detach:keep"], where: "list", phase: "starting_close" });
});

describe("the motor on before a repeated ascent (C-40)", () => {
  cell("rehome", "the ✕", { sent: ["stop"], where: "S-01", phase: "interrupted" });
  cell("rehome", "Escape", { sent: ["stop"], where: "S-01", phase: "interrupted" });
  cell("rehome", "another tab", { sent: ["stop", "cancel"], where: "devices", phase: "cancelled" });
});

// Rule 4: the check of the model: the Stop keeps the measurement, then the question.
describe("the check run (A-30)", () => {
  for (const door of ["the ✕", "Escape", "the browser's Back", "Android's back", "a close by the browser"]) {
    cell("check", door, { sent: ["stop"], where: "A-30", question: "exit", phase: "review", layer: true });
  }
  cell("check", "another tab", { sent: ["stop"], where: "A-30", question: "nav", phase: "review" });
  // Another page of Home Assistant: the Stop, the measurement kept, the session resumable (no question can be asked
  // there, so nothing is cancelled; agreed behaviour), then kept to resume. A redraw stops nothing, keeps it.
  cell("check", "another page of Home Assistant", { sent: ["stop", "detach:keep"], where: "away", phase: "review" });
  cell("check", "the panel drawn again", { sent: ["detach:keep"], where: "away" });
});

// Rule 5: at rest between two steps, and the summary.
describe("at rest (A-06) and the summary (A-21v)", () => {
  for (const door of X_LIKE) cell("rest", door, { sent: [], where: "A-06", question: "exit", layer: true });
  cell("rest", "another tab", { sent: [], where: "A-06", question: "nav" });
  cell("rest", "a filter", { sent: [], where: "A-06", question: "nav" });
  cell("review", "the ✕", { sent: [], where: "A-21v", question: "exit" });
  cell("review", "another tab", { sent: [], where: "A-21v", question: "nav" });
  // Leaving the panel keeps the session to resume: the `detach` with keep, never one that ends it (agreed behaviour: the
  // promise to resume is kept); a redraw the same.
  cell("rest", "another page of Home Assistant", { sent: ["detach:keep"], where: "away", phase: "briefing" });
  cell("rest", "the panel drawn again", { sent: ["detach:keep"], where: "away", phase: "briefing" });
});

// Rule 6: S-01 of this tab's own session.
describe("S-01 of this tab's own session", () => {
  for (const door of X_LIKE) cell("s01", door, { sent: ["cancel"], where: "list", phase: "cancelled", layer: false });
  cell("s01", "another tab", { sent: ["cancel"], where: "devices", phase: "cancelled" });
  cell("s01", "a filter", { sent: ["cancel"], where: "list", phase: "cancelled" });
  // Leaving for another page of Home Assistant cancels S-01 (as «Annulla la misurazione»).
  cell("s01", "another page of Home Assistant", { sent: ["cancel"], where: "away", phase: "cancelled" });
  // The panel drawn again on its own page: S-01 kept to resume (agreed behaviour; a plain detach would end it).
  cell("s01", "the panel drawn again", { sent: ["detach:keep"], where: "away", phase: "interrupted" });
});

// Rule 7: a session this tab only follows: never a Stop, never a cancel, only «Smetti di seguire».
describe("a session this tab only follows", () => {
  for (const door of X_LIKE) cell("reader", door, { sent: ["detach"], where: "list", phase: "starting_close", layer: false });
  cell("reader", "another tab", { sent: ["detach"], where: "devices", phase: "starting_close" });
  cell("reader", "another page of Home Assistant", { sent: ["detach"], where: "away", phase: "starting_close" });
});

// Rule 8: «Calibrazione in corso» waiting: every way out is its «Resta», nothing stacked over it.
describe("«Calibrazione in corso» waiting", () => {
  for (const door of X_LIKE) cell("nav", door, { sent: [], where: "A-06", question: null, layer: true });
  cell("navS06", "Escape", { sent: [], where: "S-06", question: null });
  for (const door of ["the ✕", "the browser's Back", "Android's back", "a close by the browser"]) {
    // On a «Chiudi» screen too the ✕ is the question's «Resta».
    cell("navS06", door, { sent: [], where: "S-06", question: null });
  }
});

// Rule 9: S-06: every door but its buttons back to the list.
describe("S-06", () => {
  for (const door of X_LIKE) cell("s06", door, { sent: ["detach"], where: "list", layer: false });
  // Rule 9 (agreed behaviour): another tab asks nothing on S-06; the panel moves on, the wizard back to the list.
  cell("s06", "another tab", { sent: ["detach"], where: "devices", question: null },
    { after: async (c) => { c.root.querySelector('[data-action="cover-view"][data-id="calibration"]').click(); await settle(); assert.equal(where(c), "list"); } });
});

// Rule 10: the page closed or reloaded: the run goes on, the browser's warning only, nothing sent.
describe("the page closed or reloaded", () => {
  for (const state of ["run", "rest", "s01"]) {
    test(`${state} × the page closed or reloaded`, async () => {
      const c = await mount();
      await STATES[state](c);
      const sent = record(c.backend), event = new window.Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      await settle();
      assert.equal(event.defaultPrevented, state !== "s01", "the browser's own warning while a session is open");
      assert.deepEqual(sent, [], "no Stop, nothing cancelled");
    });
  }
});

describe("the screens' own buttons", () => {
  test("at rest, «Esci senza salvare?» → «Esci senza salvare»: cancelled, the list", async () => {
    const c = await mount(); await toRest(c);
    c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
    const sent = record(c.backend);
    c.wiz().querySelector('.wiz-dialog:not(.wiz-nav-dialog) [data-wiz="leave"]').click(); await settle();
    assert.deepEqual([sent, where(c), c.backend.session.phase], [["cancel"], "list", "cancelled"]);
  });

  test("at rest, «Esci senza salvare?» → «Continua la calibrazione» (and a press on its backdrop): the screen again, its primary focused after a key", async () => {
    const c = await mount(); await toRest(c);
    const sent = record(c.backend);
    escape(c); await settle();
    const dialog = c.wiz().querySelector(".wiz-dialog:not(.wiz-nav-dialog)");
    assert.equal(c.root.activeElement, dialog.querySelector('[data-wiz="stay"]'), "the question takes the focus on «Continua»");
    dialog.querySelector('[data-wiz="stay"]').click(); await settle(); await settle();
    assert.deepEqual([question(c), where(c)], [null, "A-06"]);
    assert.equal(c.root.activeElement, c.wiz().querySelector(".wiz-actions .wiz-action.primary"), "back on the screen's primary");
    c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
    c.wiz().querySelector(".wiz-dialog:not(.wiz-nav-dialog)").click(); await settle(); await settle();
    assert.deepEqual([question(c), where(c), sent], [null, "A-06", []], "a press outside its card is «Continua»");
  });

  for (const [answer, sent, to] of [["nav-stay", [], "A-06"], ["nav-later", ["detach:keep"], "devices"], ["nav-discard", ["cancel"], "devices"]]) {
    test(`at rest, «Calibrazione in corso» → ${answer}`, async () => {
      const c = await mount(); await STATES.nav(c);
      assert.ok(c.wiz().querySelector(".wiz-nav-dialog .wiz-dialog-card").contains(c.root.activeElement), "the question takes the focus");
      const recorded = record(c.backend);
      c.wiz().querySelector(`.wiz-nav-dialog [data-wiz="${answer}"]`).click(); await settle(); await settle();
      assert.deepEqual([recorded, where(c), question(c)], [sent, to, null]);
      if (answer === "nav-later") assert.deepEqual([c.backend.session.phase, c.backend.view().owner_present], ["briefing", false], "kept to resume, its owner away");
    });
  }

  test("S-01: «Torna all'elenco» keeps it to resume (its detach with keep); its row opens S-01 again", async () => {
    const c = await mount(); await STATES.s01(c);
    const sent = record(c.backend);
    c.wiz().querySelector('.wiz-actions [data-wiz="close"]').click(); await settle();
    assert.deepEqual([sent, where(c), c.backend.session.phase], [["detach:keep"], "list", "interrupted"]);
    c.tab().querySelector('[data-action="cal-tab-session"]').click(); await tick(6);
    assert.equal(c.code(), "S-01");
  });

  test("S-01: «Annulla la misurazione» cancels, then the list", async () => {
    const c = await mount(); await STATES.s01(c);
    const sent = record(c.backend);
    c.wiz().querySelector('.wiz-actions [data-wiz="abort"]').click(); await settle();
    assert.deepEqual([sent, where(c), c.backend.session.phase], [["cancel"], "list", "cancelled"]);
  });

  test("S-01: «Ricomincia» cancels, then «Prima di iniziare»", async () => {
    const c = await mount(); await STATES.s01(c);
    const sent = record(c.backend);
    c.wiz().querySelector('.wiz-actions [data-wiz="start-over"]').click(); await settle();
    assert.deepEqual([sent, where(c), c.backend.session.phase], [["cancel"], "A-03", "cancelled"]);
  });

  test("the red Stop with the motor on: one Stop, S-01, nothing cancelled", async () => {
    const c = await mount(); await STATES.run(c);
    const sent = record(c.backend);
    c.wiz().querySelector('.wiz-actions [data-wiz="stop"]').click(); await settle();
    assert.deepEqual([sent, where(c), question(c)], [["stop"], "S-01", null]);
  });
});

// The keyboard inside the wizard: an Escape answered by an inner sheet is never also the ✕.
describe("an Escape answered inside the wizard", () => {
  test("the motor on, «Passi» open: Escape closes the sheet only, no Stop", async () => {
    const c = await mount(); await STATES.run(c);
    c.wiz().querySelector('[data-wiz="steps"]').click(); await tick();
    const sheet = c.wiz().querySelector(".wiz-sheet");
    assert.equal(sheet.hidden, false);
    const sent = record(c.backend);
    escape(c); await settle();
    assert.deepEqual([sent, where(c)], [[], "A-04"]);
    assert.ok(sheet.hidden || sheet.classList.contains("is-leaving"), "the sheet closed");
  });

  test("at rest, «Esci senza salvare?» open: Escape is «Continua», no second exit", async () => {
    const c = await mount(); await toRest(c);
    c.wiz().querySelector(".wiz-head .wiz-x").click(); await settle();
    const sent = record(c.backend);
    escape(c); await settle(); await settle();
    assert.deepEqual([sent, where(c), question(c)], [[], "A-06", null]);
  });
});

// Rule: one Stop and one exit at a time.
describe("one Stop and one exit at a time", () => {
  test("two Escapes with the motor on before the Stop's answer: one Stop, then S-01", async () => {
    const c = await mount(); await STATES.run(c);
    const release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
    escape(c); await tick(); escape(c); await tick();
    release(); await settle();
    assert.deepEqual([sent, where(c)], [["stop"], "S-01"]);
  });

  test("the ✕ with the motor on, then another tab before the Stop's answer: that Stop, then the cancel; the panel moves on", async () => {
    const c = await mount(); await STATES.run(c);
    const release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
    DOORS["the ✕"](c); await tick();
    devices(c).click(); await tick();
    release(); await settle();
    assert.deepEqual([sent, where(c), c.backend.session.phase], [["stop", "cancel"], "devices", "cancelled"]);
  });

  test("another tab with the motor on, the cancel on its way: the screen stays, no question, a second door changes nothing", async () => {
    const c = await mount(); await STATES.run(c);
    const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
    devices(c).click();
    await waitFor(() => c.backend.session.phase === "interrupted", "the Stop answered");
    await settle();
    assert.deepEqual([c.code(), question(c)], ["A-04", null], "S-01 never drawn while the cancel is on its way");
    DOORS["the ✕"](c); escape(c); await settle();
    assert.deepEqual([sent, question(c)], [["stop", "cancel"], null]);
    release();
    await waitFor(() => c.backend.session.phase === "cancelled", "the cancel");
    await settle();
    assert.equal(where(c), "devices");
  });

  // The red Stop is the user's: never dropped, even while a way out is under way (agreed behaviour).
  test("another tab with the motor on, its Stop on its way: the red Stop pressed meanwhile is sent", async () => {
    const c = await mount(); await STATES.run(c);
    const release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
    try {
      devices(c).click(); await settle();
      const stop = c.wiz().querySelector('.wiz-actions [data-wiz="stop"]');
      assert.ok(stop && !stop.disabled, "the red Stop in view, on");
      stop.click(); await settle();
      assert.deepEqual(sent, ["stop", "stop"], "the user's own Stop sent");
    } finally { release(); await settle(); }
    await waitFor(() => c.backend.session.phase === "cancelled", "the cancel");
    assert.equal(where(c), "devices");
  });
});

// Double tap: after a change of screen the header's ✕ and Escape wait as the bar does; an Escape held down repeats.
describe("one gesture, one exit", () => {
  test("a double tap on the ✕ with the motor on: the Stop only, S-01 kept", async () => {
    const c = await mount(); await STATES.run(c);
    wizard(c)._guardMs = 700;
    const sent = record(c.backend);
    DOORS["the ✕"](c); await tick();
    assert.equal(c.code(), "S-01");
    DOORS["the ✕"](c); await settle();
    assert.deepEqual([sent, c.backend.session.phase, where(c)], [["stop"], "interrupted", "S-01"]);
  });

  for (const [how, init] of [["held down (a repeat)", { repeat: true }], ["pressed twice quickly", {}]]) {
    test(`Escape ${how} with the motor on: the Stop only, S-01 kept`, async () => {
      const c = await mount(); await STATES.run(c);
      wizard(c)._guardMs = 700;
      const sent = record(c.backend);
      escape(c); await tick();
      assert.equal(c.code(), "S-01");
      escape(c, init); await settle();
      assert.deepEqual([sent, c.backend.session.phase, where(c)], [["stop"], "interrupted", "S-01"]);
    });
  }

  // An Escape held down keeps repeating after the hold: the repeats are never an exit (only a new press is).
  test("Escape held down past the hold with the motor on: the Stop only, S-01 kept", async () => {
    const c = await mount(); await STATES.run(c);
    wizard(c)._guardMs = 30;
    const sent = record(c.backend);
    escape(c); await tick();
    assert.equal(c.code(), "S-01");
    await new Promise((resolve) => setTimeout(resolve, 50));
    escape(c, { repeat: true }); await settle();
    assert.deepEqual([sent, c.backend.session.phase, where(c)], [["stop"], "interrupted", "S-01"]);
  });

  test("the ✕ on S-01 once the window has passed: cancelled, as always", async () => {
    const c = await mount(); await STATES.run(c);
    wizard(c)._guardMs = 30;
    DOORS["the ✕"](c); await tick();
    assert.equal(c.code(), "S-01");
    await new Promise((resolve) => setTimeout(resolve, 50));
    const sent = record(c.backend);
    DOORS["the ✕"](c); await settle();
    assert.deepEqual([sent, where(c)], [["cancel"], "list"]);
  });

  for (const door of ["the ✕", "Escape"]) {
    test(`${door} right after the run started (the bar just changed): the Stop, never held`, async () => {
      const c = await mount();
      await c.startFor("cover.living_one");
      wizard(c)._guardMs = 700;
      const begin = c.wiz().querySelector('.wiz-actions [data-wiz="begin"]');
      begin.dispatchEvent(new window.MouseEvent("pointerdown", { bubbles: true, composed: true })); begin.click(); await tick();
      assert.equal(c.code(), "A-04");
      assert.ok(wizard(c)._guarded(), "within the hold");
      const sent = record(c.backend);
      await DOORS[door](c); await settle();
      assert.deepEqual([sent, where(c)], [["stop"], "S-01"]);
    });
  }
});

// The wait limit: an exit waiting for a Stop or a cancel Home Assistant never answers ends as with the connection lost.
describe("an exit Home Assistant never answers", () => {
  const hung = (verb, reach, door, to) => test(`${reach} × ${door}, its ${verb} never answered: past the limit out, the cancel queued`, async () => {
    const c = await mount(STATES[reach]?.mount || {});
    await (STATES[reach].reach || STATES[reach])(c);
    wizard(c)._exitLimitMs = 300;
    const connection = readyEvents(c.backend), release = holdVerbs(c.backend, [verb]);
    try {
      if (door === "«Esci senza salvare»") { DOORS["the ✕"](c); await settle(); c.wiz().querySelector('.wiz-dialog:not(.wiz-nav-dialog) [data-wiz="leave"]').click(); }
      else if (door === "«Calibrazione in corso» → «Esci senza salvare»") { devices(c).click(); await settle(); c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-discard"]').click(); }
      else await DOORS[door](c);
      await settle();
      assert.ok(c.wiz(), "still waiting within the limit");
      await waitFor(() => where(c) === to, "out past the limit");
      await settle();
      assert.equal(where(c), to);
      assert.ok(connection.waiting(), "the cancel waits for the connection");
    } finally { release(); await settle(); }
  });
  hung("stop", "run", "another tab", "devices");
  hung("stop", "firstClose", "the ✕", "list");
  hung("cancel", "s01", "the ✕", "list");
  hung("cancel", "rest", "«Esci senza salvare»", "list");
  hung("cancel", "rest", "«Calibrazione in corso» → «Esci senza salvare»", "devices");

  // «Annulla la misurazione» on S-01 waits as long, no longer (agreed behaviour).
  test("s01 × «Annulla la misurazione», its cancel never answered: past the limit out, the cancel queued", async () => {
    const c = await mount(); await STATES.s01(c);
    wizard(c)._exitLimitMs = 300;
    const connection = readyEvents(c.backend), release = holdVerbs(c.backend, ["cancel"]);
    try {
      c.wiz().querySelector('.wiz-actions [data-wiz="abort"]').click(); await settle();
      assert.equal(where(c), "S-01", "still waiting within the limit");
      await waitFor(() => where(c) === "list", "out past the limit");
      assert.ok(connection.waiting(), "the cancel waits for the connection");
    } finally { release(); await settle(); }
  });

  // One exit at a time: a cancel on its way is never undone by the ✕ or Escape (agreed behaviour).
  test("rest × «Esci senza salvare», its cancel on its way: the ✕ and Escape do nothing, another tab waits for it", async () => {
    const c = await mount(); await toRest(c);
    DOORS["the ✕"](c); await settle();
    const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
    try {
      c.wiz().querySelector('.wiz-dialog:not(.wiz-nav-dialog) [data-wiz="leave"]').click(); await settle();
      DOORS["the ✕"](c); escape(c); await settle();
      assert.deepEqual([sent, question(c), where(c)], [["cancel"], null, "A-06"]);
      devices(c).click(); await settle();
      assert.deepEqual([sent, question(c), where(c)], [["cancel"], null, "A-06"], "no «Calibrazione in corso» over it");
    } finally { release(); await settle(); }
    await waitFor(() => where(c) === "devices", "the tab asked, once cancelled");
    assert.equal(c.backend.session.phase, "cancelled");
  });

  test("«Calibrazione in corso» → «Esci senza salvare», its cancel on its way: the ✕ and Escape do nothing, then the tab asked", async () => {
    const c = await mount(); await toRest(c);
    const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
    try {
      devices(c).click(); await settle();
      c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-discard"]').click(); await settle();
      DOORS["the ✕"](c); escape(c); await settle();
      assert.deepEqual([sent, question(c), where(c)], [["cancel"], "nav", "A-06"]);
    } finally { release(); await settle(); }
    await waitFor(() => where(c) === "devices", "the tab asked, once cancelled");
    assert.equal(c.backend.session.phase, "cancelled");
  });
});

// Rule 3 with the connection lost: the Stop tried, then the question; «Esci senza salvare» closes, the cancel goes once back.
describe("the connection lost", () => {
  for (const door of ["the ✕", "Escape", "the browser's Back"]) {
    test(`the motor on × ${door}: the Stop tried, then «Esci senza salvare?»; leaving closes, cancelled once back`, async () => {
      const c = await mount(); await STATES.run(c);
      const connection = lose(c.backend), sent = record(c.backend);
      wizard(c)._gateway.ping(); await settle();
      assert.equal(wizard(c)._gateway.status.lost, true);
      await DOORS[door](c); await settle();
      assert.deepEqual([sent.filter((verb) => verb === "stop").length, question(c)], [1, "exit"]);
      c.wiz().querySelector('.wiz-dialog:not(.wiz-nav-dialog) [data-wiz="leave"]').click(); await settle();
      assert.equal(where(c), "list");
      assert.notEqual(c.backend.session.phase, "cancelled");
      await connection.online();
      assert.equal(c.backend.session.phase, "cancelled");
    });
  }

  test("the motor on × another tab: the Stop and the cancel tried, the panel moves on, cancelled once back", async () => {
    const c = await mount(); await STATES.run(c);
    const connection = lose(c.backend), sent = record(c.backend);
    wizard(c)._gateway.ping(); await settle();
    devices(c).click(); await settle(); await settle();
    assert.deepEqual([sent.filter((verb) => ["stop", "cancel"].includes(verb)), where(c)], [["stop", "cancel"], "devices"]);
    await connection.online();
    assert.equal(c.backend.session.phase, "cancelled");
  });

  test("S-01 × the ✕: the wizard closes, cancelled once back", async () => {
    const c = await mount(); await STATES.s01(c);
    const connection = lose(c.backend);
    DOORS["the ✕"](c); await settle();
    assert.equal(where(c), "list");
    assert.equal(c.backend.session.phase, "interrupted");
    await connection.online();
    assert.equal(c.backend.session.phase, "cancelled");
  });
});

// The panel's own moves, an exit already under way, a cancel that waits.
describe("another page, another gateway and the exits under way", () => {
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  /** Two gateways: `first` the one Home Assistant falls back to when the address names none. */
  const gatewaysWith = (first) => {
    const inventory = coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"]]);
    const other = { entry_id: "zero", title: "Other", mac: "00:03:50:00:00:02", model: "F454", host: "192.0.2.2", state: "loaded", connected: true, monitor_available: true };
    if (first) inventory.gateways.unshift(other); else inventory.gateways.push(other);
    return inventory;
  };

  // Home Assistant writes the new address first; the panel, told so, draws itself on its first gateway.
  test("run × another page of Home Assistant, the address naming a gateway that is not the first: Stop and cancel", async () => {
    window.history.replaceState(null, "", "/myhome?entry_id=one");
    const c = await mount({ inventory: gatewaysWith(true) });
    await STATES.run(c);
    const sent = record(c.backend);
    DOORS["another page of Home Assistant"](c); await settle(); await settle();
    assert.deepEqual([sent, c.backend.session.phase], [["stop", "cancel"], "cancelled"]);
  });

  // The Stop already on its way is waited for, never sent again; the exit under way decides.
  for (const [first, how] of [["the red Stop", (c) => c.wiz().querySelector('.wiz-actions [data-wiz="stop"]').click()],
    ["the ✕", (c) => DOORS["the ✕"](c)], ["another tab", (c) => DOORS["another tab"](c)]]) {
    test(`run × ${first} (its Stop on its way), then another page of Home Assistant: one Stop, then the cancel`, async () => {
      const c = await mount(); await STATES.run(c);
      const release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
      how(c); await tick();
      DOORS["another page of Home Assistant"](c); await tick();
      release(); await settle(); await settle();
      assert.deepEqual([sent, c.backend.session.phase], [["stop", "cancel"], "cancelled"]);
    });
  }

  test("rest × «Esci senza salvare» (its cancel on its way), then another page of Home Assistant: one cancel, cancelled", async () => {
    const c = await mount(); await toRest(c);
    DOORS["the ✕"](c); await settle();
    const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
    c.wiz().querySelector('.wiz-dialog:not(.wiz-nav-dialog) [data-wiz="leave"]').click(); await tick();
    DOORS["another page of Home Assistant"](c); await tick();
    release(); await settle(); await settle();
    assert.deepEqual([sent, c.backend.session.phase], [["cancel"], "cancelled"]);
  });

  // The cancel waits for the connection from another page too (rule 3, as another tab).
  test("run, the connection lost × another page of Home Assistant: the Stop and the cancel tried, cancelled once back", async () => {
    const c = await mount(); await STATES.run(c);
    const connection = lose(c.backend), sent = record(c.backend);
    wizard(c)._gateway.ping(); await settle();
    DOORS["another page of Home Assistant"](c); await settle(); await settle();
    assert.deepEqual([sent.filter((verb) => ["stop", "cancel"].includes(verb)), connection.waiting()], [["stop", "cancel"], true]);
    await connection.online();
    assert.equal(c.backend.session.phase, "cancelled");
  });

  // The wizard's history entry never undoes the panel's own move to another gateway.
  test("run × another gateway: cancelled, the panel stays on the gateway chosen", async () => {
    const c = await mount({ inventory: gatewaysWith(false) });
    c.root.querySelector('[data-action="select-gateway"][data-id="one"]')?.click(); await settle();
    await STATES.run(c);
    c.root.querySelector('[data-action="select-gateway"][data-id="zero"]').click();
    await settle(); await wait(50); await settle();
    assert.deepEqual([c.backend.session.phase, c.panel._entryId, new URL(window.location.href).searchParams.get("entry_id")], ["cancelled", "zero", "zero"]);
    assert.equal(window.history.state?.myhomeCalibration, undefined, "no entry of the wizard left");
  });

  test("rest × another gateway → «Esci e riprendi dopo»: the panel stays on the gateway chosen, the session kept", async () => {
    const c = await mount({ inventory: gatewaysWith(false) });
    c.root.querySelector('[data-action="select-gateway"][data-id="one"]')?.click(); await settle();
    await toRest(c);
    c.root.querySelector('[data-action="select-gateway"][data-id="zero"]').click(); await settle();
    c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click();
    await settle(); await wait(50); await settle();
    assert.deepEqual([c.panel._entryId, new URL(window.location.href).searchParams.get("entry_id"), c.backend.session.phase], ["zero", "zero", "briefing"]);
  });

  // Past the limit the wizard closes even when the panel keeps the Calibration tab (a filter).
  test("rest × a filter → «Esci senza salvare», its cancel never answered: past the limit the wizard closed, the filter applied", async () => {
    const c = await mount(); await toRest(c);
    wizard(c)._exitLimitMs = 300;
    const release = holdVerbs(c.backend, ["cancel"]);
    try {
      DOORS["a filter"](c); await settle();
      c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-discard"]').click(); await settle();
      assert.ok(c.wiz(), "still waiting within the limit");
      await waitFor(() => !c.wiz(), "closed past the limit");
      assert.deepEqual([c.panel._filters.category, where(c)], ["cover", "list"]);
    } finally { release(); await settle(); }
  });

  // S-01's own exits are exits under way: a tab asked meanwhile waits for the cancel, never a second one.
  for (const button of ["abort", "start-over"]) {
    test(`s01 × «${button === "abort" ? "Annulla la misurazione" : "Ricomincia"}» (its cancel on its way), then another tab: one cancel, the tab once cancelled`, async () => {
      const c = await mount(); await STATES.s01(c);
      const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
      try {
        c.wiz().querySelector(`.wiz-actions [data-wiz="${button}"]`).click(); await settle();
        DOORS["another tab"](c); await settle();
        DOORS["the ✕"](c); await settle();
        assert.deepEqual([sent, question(c), where(c)], [["cancel"], null, "S-01"], "waiting for the cancel");
      } finally { release(); await settle(); }
      await waitFor(() => where(c) === "devices", "the tab asked, once cancelled");
      assert.deepEqual([sent, c.backend.session.phase], [["cancel"], "cancelled"]);
    });
  }

  // «Esci e riprendi dopo» from a filter that keeps the tab: the wizard closes, the session kept to resume.
  test("rest × a filter → «Esci e riprendi dopo»: the filter applied, the wizard closed, the session kept", async () => {
    const c = await mount(); await toRest(c);
    DOORS["a filter"](c); await settle();
    c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click(); await settle(); await settle();
    assert.deepEqual([c.panel._filters.category, where(c), c.backend.session.phase, c.backend.view().owner_present], ["cover", "list", "briefing", false]);
  });

  // A slow connection, still alive (no `ready` to come): past the limit the cancel is sent all the same.
  test("run × another tab, its Stop answered only past the limit: out, then cancelled with the connection still up", async () => {
    const c = await mount(); await STATES.run(c);
    wizard(c)._exitLimitMs = 300;
    const release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
    try {
      DOORS["another tab"](c); await settle();
      await waitFor(() => where(c) === "devices", "out past the limit");
    } finally { release(); await settle(); await settle(); }
    assert.deepEqual([sent, c.backend.session.phase], [["stop", "cancel"], "cancelled"]);
  });
});

// The behaviour from before this change kept where the consolidation of the exits had changed it.
describe("as before the consolidation", () => {
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  // The ✕ and Escape keep their own double-tap window: S-01's buttons are free at once.
  for (const door of ["the ✕", "Escape"]) {
    test(`run × ${door}: S-01's buttons free at once, a tap on «Torna all'elenco» 150 ms later taken`, async () => {
      const c = await mount(); await STATES.run(c);
      await wait(800);
      wizard(c)._guardMs = 700;
      const sent = record(c.backend);
      if (door === "Escape") c.wiz().dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true, composed: true }));
      else DOORS[door](c);
      await settle();
      assert.equal(c.code(), "S-01");
      assert.deepEqual([...c.wiz().querySelectorAll(".wiz-actions button[data-wiz]")].filter((button) => button.disabled).map((button) => button.dataset.wiz), [], "none drawn off");
      await wait(150);
      document.dispatchEvent(new window.Event("pointerdown", { bubbles: true }));
      c.wiz().querySelector('.wiz-actions [data-wiz="close"]').click(); await settle();
      assert.deepEqual([sent, where(c)], [["stop", "detach:keep"], "list"]);
    });
  }

  // While «Esci senza salvare»'s cancel travels the screen is drawn and published as before (the Stop's
  // answer, the summary, the question closed); still one exit, the tab asked honoured once cancelled. (From
  // «Calibrazione in corso» the question stays open over the screen until the cancel is answered, as before.)
  test("check × the ✕ → «Esci senza salvare», its cancel on its way: the summary drawn and published, the focus on its title", async () => {
    const c = await mount(); await STATES.check(c);
    const release = holdVerbs(c.backend, ["cancel"]), sent = [], callWS = c.backend.hass.callWS;
    c.backend.hass.callWS = (message) => { if (message.type === ACTION && message.action !== "heartbeat") sent.push(message.action === "show" ? `show:${message.screen?.code}` : message.action); return callWS(message); };
    try {
      DOORS["the ✕"](c); await settle();
      c.wiz().querySelector('.wiz-dialog:not(.wiz-nav-dialog) [data-wiz="leave"]').click(); await settle(); await settle();
      const focus = c.root.activeElement;
      assert.deepEqual([c.code(), sent, focus?.matches?.("h4.wiz-title"), !!focus?.closest?.("[hidden]")], ["A-21v", ["stop", "show:A-21v", "cancel"], true, false]);
      DOORS["the ✕"](c); escape(c); await settle();
      devices(c).click(); await settle();
      assert.deepEqual([sent, question(c), c.code()], [["stop", "show:A-21v", "cancel"], null, "A-21v"], "one exit");
    } finally { release(); await settle(); await settle(); }
    await waitFor(() => where(c) === "devices", "the tab asked, once cancelled");
    assert.equal(c.backend.session.phase, "cancelled");
  });
});

// The promise to resume kept (agreed behaviour): every way out that keeps the session to resume sends the `detach` with
// keep, never a plain one (which Home Assistant takes from the owner of a session that has not moved yet as leaving it:
// closed): the owner away at once, the session held 10 minutes at most. Back on the tab, the row offers «Riprendi
// sessione» and resuming finds the owner present again at once.
describe("the session kept to resume: the detach with keep, the row resumes it", () => {
  const twoGateways = () => {
    const inventory = coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"]]);
    inventory.gateways.push({ entry_id: "zero", title: "Other", mac: "00:03:50:00:00:02", model: "F454", host: "192.0.2.2", state: "loaded", connected: true, monitor_available: true });
    return inventory;
  };
  const later = (c) => c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click();
  const select = (root, id) => root.querySelector(`[data-action="select-gateway"][data-id="${id}"]`).click();
  /** Each door, then the way back to the Calibration tab of the panel in view (a new one after another page). */
  const WAYS = {
    "«Esci e riprendi dopo» from another tab": {
      async leave(c) { DOORS["another tab"](c); await settle(); later(c); },
      async back(c) { return c.panel; },
    },
    "«Esci e riprendi dopo» from another gateway": {
      async leave(c) { select(c.root, "zero"); await settle(); later(c); },
      async back(c) { select(c.root, "one"); await settle(); return c.panel; },
    },
    "«Esci e riprendi dopo» from a filter": {
      async leave(c) { DOORS["a filter"](c); await settle(); later(c); },
      async back(c) { return c.panel; },
    },
    "another page of Home Assistant": {
      async leave(c) { DOORS["another page of Home Assistant"](c); },
      async back(c) {
        window.history.pushState(null, "", "/myhome?entry_id=one");
        const panel = document.createElement("myhome-panel");
        panel.hass = c.backend.hass; document.body.append(panel); await settle();
        return panel;
      },
    },
    "the panel drawn again": {
      async leave(c) { DOORS["the panel drawn again"](c); },
      async back() { return document.querySelector("myhome-panel"); },
    },
    "a new connection": {
      async leave(c) { DOORS["a new connection"](c); },
      async back(c) { return c.panel; },
    },
  };
  const C11 = {
    mount: { slowHome: true, inventory: twoGateways() },
    async reach(c) {
      await STATES.firstClose.reach(c);
      await c.press("already-closed"); await settle();
      assert.deepEqual([c.code(), c.backend.session.phase, c.backend.session._moved], ["C-11", "confirm_closed", false], "nothing moved yet");
    },
  };
  const REST = { mount: { inventory: twoGateways() }, async reach(c) { await toRest(c); assert.equal(c.backend.session._moved, true); } };
  for (const [name, state, code, phase] of [["c11", C11, "C-11", "confirm_closed"], ["rest", REST, "A-06", "briefing"]]) {
    for (const [door, way] of Object.entries(WAYS)) {
      test(`${name} × ${door}: the detach with keep, the session kept; back, «Riprendi sessione» resumes it, its owner present`, async () => {
        const c = await mount(state.mount);
        select(c.root, "one"); await settle();
        await state.reach(c);
        const sent = record(c.backend);
        await way.leave(c); await settle(); await settle();
        assert.deepEqual([sent, c.backend.session.phase, c.backend.view().owner_present], [["detach:keep"], phase, false], "kept, its owner away");
        const panel = await way.back(c);
        const root = panel.shadowRoot;
        root.querySelector('[data-action="cover-view"][data-id="calibration"]').click(); await settle();
        const tab = root.getElementById("cover-calibration-tab"), row = tab.querySelector('[data-action="cal-tab-session"]');
        assert.equal(row?.textContent.trim(), "Resume", "the row resumes it (not «Segui»)");
        row.click(); await settle(); await settle();
        const wizard = panel._calibrationTab._wizard;
        assert.deepEqual([tab.querySelector(".wiz")?.dataset.code, c.backend.session.phase, wizard._gateway?.view?.read_only, c.backend.view().owner_present],
          [code, phase, false, true], "resumed by its owner");
      });
    }
  }
});

// A session kept is held 10 minutes at most, and the last waits and doors.
describe("the session kept 10 minutes at most, the last waits and doors", () => {
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const twoGateways = () => {
    const inventory = coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"]]);
    inventory.gateways.push({ entry_id: "zero", title: "Other", mac: "00:03:50:00:00:02", model: "F454", host: "192.0.2.2", state: "loaded", connected: true, monitor_available: true });
    return inventory;
  };

  // A3: kept to resume, the owner is away at once: the row says so at once, not a minute later.
  test("rest × another tab → «Esci e riprendi dopo»: back on Calibration, the row says «waiting» at once", async () => {
    const c = await mount(); await toRest(c);
    DOORS["another tab"](c); await settle();
    c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click(); await settle(); await settle();
    c.root.querySelector('[data-action="cover-view"][data-id="calibration"]').click(); await settle();
    assert.equal(c.tab().querySelector('.cal-row[data-entity="cover.living_one"] .cal-badge')?.textContent, "In progress · waiting");
  });

  // «Calibrazione in corso» says how long the session stays open once left: 10 minutes, moved or not (the half hour
  // Home Assistant gives a session that has not moved holds only while its owner is there).
  test("«Calibrazione in corso» on a session that has not moved: «10 minutes», whatever its lease with the owner there", async () => {
    const c = await mount(); await toRest(c);
    c.backend.session._moved = false; c.backend.emit(); await tick();
    assert.equal(c.backend.view().recovery_seconds, 1800, "its half hour, its owner there");
    DOORS["another tab"](c); await settle();
    assert.match(c.wiz().querySelector("#wiz-nav-body").textContent, /will stay open for 10 minutes/);
  });

  // «Ricomincia» waits as long as «Annulla la misurazione», no longer.
  for (const [asked, to] of [[null, "list"], ["another tab", "devices"]]) {
    test(`s01 × «Ricomincia», its cancel never answered${asked ? `, ${asked} asked meanwhile` : ""}: past the limit the wizard closes, the cancel queued`, async () => {
      const c = await mount(); await STATES.s01(c);
      wizard(c)._exitLimitMs = 300;
      const connection = readyEvents(c.backend), release = holdVerbs(c.backend, ["cancel"]);
      try {
        c.wiz().querySelector('.wiz-actions [data-wiz="start-over"]').click(); await settle();
        if (asked) { DOORS[asked](c); await settle(); }
        assert.equal(where(c), "S-01", "still waiting within the limit");
        await waitFor(() => where(c) === to, "out past the limit");
        assert.ok(connection.waiting(), "the cancel waits for the connection");
      } finally { release(); await settle(); }
    });
  }

  // Another tab asked while «Ricomincia» cancels waits for that cancel and goes once it is answered: the wizard then
  // closes, and «Ricomincia» starts nothing in the moment before (the wizard's own wait is answered first).
  test("s01 × «Ricomincia» (its cancel on its way), then another tab: once answered nothing starts again, the panel moves on", async () => {
    const c = await mount(); await STATES.s01(c);
    const wiz = wizard(c), drawn = [], render = wiz._render.bind(wiz);
    const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
    c.wiz().querySelector('.wiz-actions [data-wiz="start-over"]').click(); await settle();
    DOORS["another tab"](c); await settle();
    assert.equal(where(c), "S-01", "the tab waits for the cancel");
    wiz._render = (...args) => { drawn.push(wiz._local.stage); return render(...args); };
    release(); await settle(); await settle();
    assert.deepEqual([sent, where(c)], [["cancel"], "devices"]);
    assert.equal(drawn.includes("before"), false, "«Prima di iniziare» never drawn on the way out");
  });

  // A filter that keeps the tab asks it too, but the wizard stays: «Ricomincia» goes on to «Prima di iniziare».
  test("s01 × «Ricomincia» (its cancel on its way), then a filter that keeps the tab: once answered it starts again", async () => {
    const c = await mount(); await STATES.s01(c);
    const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
    c.wiz().querySelector('.wiz-actions [data-wiz="start-over"]').click(); await settle();
    DOORS["a filter"](c); await settle();
    assert.equal(where(c), "S-01", "the filter waits for the cancel");
    release(); await settle(); await settle();
    assert.deepEqual([sent, where(c)], [["cancel"], "A-03"]);
  });

  // What is still open decides whether the wizard keeps its history entry, not what the exit answers.
  test("s01 × «Ricomincia» (its cancel on its way), then the browser's Back: the wizard open on «Prima di iniziare» keeps its history entry", async () => {
    const c = await mount(); await STATES.s01(c);
    const tab = c.panel._calibrationTab;
    const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
    c.wiz().querySelector('.wiz-actions [data-wiz="start-over"]').click(); await settle();
    await DOORS["the browser's Back"](c); await settle();
    release(); await settle(); await settle();
    assert.deepEqual([sent, where(c)], [["cancel"], "A-03"]);
    assert.ok(tab._layer, "an entry for the next Back");
    assert.equal(window.history.state?.myhomeCalibration, tab._layer);
  });

  // An Escape held down never answers the question the first one opened (nor «Calibrazione in corso»).
  for (const [name, reach, first] of [["rest (A-06)", toRest, "exit"], ["check (A-30)", STATES.check, "exit"]]) {
    test(`${name} × Escape held down: the question the first Escape opened stays`, async () => {
      const c = await mount(); await reach(c);
      wizard(c)._guardMs = 700;
      escape(c); await settle();
      assert.equal(question(c), first);
      const sent = record(c.backend);
      escape(c, { repeat: true }); await settle();
      assert.deepEqual([question(c), sent], [first, []]);
    });
  }
  test("«Calibrazione in corso» × Escape held down: the question stays", async () => {
    const c = await mount(); await STATES.nav(c);
    const sent = record(c.backend);
    escape(c, { repeat: true }); await settle();
    assert.deepEqual([question(c), where(c), sent], ["nav", "A-06", []]);
  });

  // The ✕ with the motor on, Home Assistant silent: past the limit as with the connection lost.
  test("run × the ✕, its Stop never answered: past the limit the Stop once more, then «Esci senza salvare?»", async () => {
    const c = await mount(); await STATES.run(c);
    wizard(c)._exitLimitMs = 300;
    const release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
    try {
      DOORS["the ✕"](c); await settle();
      assert.deepEqual([sent, question(c), where(c)], [["stop"], null, "A-04"], "within the limit: the Stop, waited for");
      await waitFor(() => question(c) === "exit", "the question past the limit");
      await wait(400);
      assert.deepEqual([sent, question(c)], [["stop", "stop"], "exit"], "one Stop more, once");
    } finally { release(); await settle(); }
  });

  // The exit's own cancel confirmed from another page: nothing waits for the connection.
  test("rest × «Esci senza salvare» (its cancel on its way), then another page of Home Assistant: confirmed, nothing queued", async () => {
    const c = await mount(); await toRest(c);
    const connection = readyEvents(c.backend);
    DOORS["the ✕"](c); await settle();
    const release = holdVerbs(c.backend, ["cancel"]);
    c.wiz().querySelector('.wiz-dialog:not(.wiz-nav-dialog) [data-wiz="leave"]').click(); await tick();
    DOORS["another page of Home Assistant"](c); await tick();
    release(); await settle(); await settle();
    assert.deepEqual([c.backend.session.phase, connection.waiting()], ["cancelled", false]);
  });

  // A redraw or a new connection while an exit that cancels is under way: that exit decides.
  for (const door of ["the panel drawn again", "a new connection"]) {
    test(`run × another tab (its Stop on its way), then ${door}: that Stop, then the cancel`, async () => {
      const c = await mount(); await STATES.run(c);
      const release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
      DOORS["another tab"](c); await tick();
      await DOORS[door](c); await tick();
      release(); await settle(); await settle();
      assert.deepEqual([sent, c.backend.session.phase], [["stop", "cancel"], "cancelled"]);
    });
    test(`rest × «Esci senza salvare» (its cancel on its way), then ${door}: that cancel only, never kept`, async () => {
      const c = await mount(); await toRest(c);
      DOORS["the ✕"](c); await settle();
      const release = holdVerbs(c.backend, ["cancel"]), sent = record(c.backend);
      c.wiz().querySelector('.wiz-dialog:not(.wiz-nav-dialog) [data-wiz="leave"]').click(); await tick();
      await DOORS[door](c); await tick();
      release(); await settle(); await settle();
      assert.deepEqual([sent, c.backend.session.phase], [["cancel"], "cancelled"]);
    });
  }

  // S-01 under «Calibrazione in corso» (a Stop from elsewhere): the panel moving on cancels it, as the table says.
  for (const door of ["another tab", "another gateway"]) {
    test(`rest × ${door}, «Calibrazione in corso» open, the session interrupted under it, then ${door} again: cancelled, the panel moves on`, async () => {
      const c = await mount({ inventory: twoGateways() });
      c.root.querySelector('[data-action="select-gateway"][data-id="one"]').click(); await settle();
      await toRest(c);
      const go = () => door === "another tab" ? DOORS["another tab"](c) : c.root.querySelector('[data-action="select-gateway"][data-id="zero"]').click();
      go(); await settle();
      assert.equal(question(c), "nav");
      c.backend.stopFromElsewhere(); await settle();
      const sent = record(c.backend);
      go(); await settle(); await wait(50); await settle();
      assert.deepEqual([sent, c.backend.session.phase, !!c.tab()?.querySelector(".wiz")], [["cancel"], "cancelled", false]);
      if (door === "another gateway") assert.equal(c.panel._entryId, "zero");
      else assert.equal(c.panel._coverView, "devices");
    });
  }

  // Outside the wizard too, the panel's own move to another gateway is never undone by an entry of the tab
  // (a cover's details): changed on purpose (before this change, history.back() took the panel back to the first gateway).
  test("a cover's details open, then another gateway chosen in the panel: the gateway chosen stays, the details closed", async () => {
    const c = await mount({ inventory: twoGateways() });
    c.root.querySelector('[data-action="select-gateway"][data-id="one"]').click(); await settle();
    c.tab().querySelector('[data-action="cal-tab-toggle"]').click(); await settle();
    assert.ok(c.panel._calibrationTab._page, "the details open");
    c.root.querySelector('[data-action="select-gateway"][data-id="zero"]').click();
    await settle(); await wait(50); await settle();
    assert.deepEqual([c.panel._entryId, new URL(window.location.href).searchParams.get("entry_id"), !!c.panel._calibrationTab._page], ["zero", "zero", false]);
    assert.equal(window.history.state?.myhomeCalibration, undefined, "no entry of the tab left");
  });
});

// What a way out still sends once the wizard has gone, and S-01 as the ✕'s end.
describe("nothing after leaving, the kept session's detach first, S-01 late", () => {
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  /** The engine's own end of its subscription, counted (it runs once the session is let go). */
  const unsubscribed = (c) => {
    const engine = wizard(c)._gateway._engine, unsubscribe = engine._unsubscribe, count = { ended: 0 };
    engine._unsubscribe = () => { count.ended += 1; return unsubscribe(); };
    return count;
  };

  // Another page of Home Assistant, its Stop and cancel slow: the wizard has gone, so have its heartbeats.
  test("run × another page of Home Assistant, Stop and cancel slow: no heartbeat timer once the wizard has gone", async () => {
    const c = await mount(); await STATES.run(c);
    const gateway = wizard(c)._gateway, release = holdVerbs(c.backend, ["stop", "cancel"]);
    try {
      assert.ok(gateway._engine._heartbeat, "its heartbeats run while the wizard reads");
      DOORS["another page of Home Assistant"](c); await settle();
      assert.equal(gateway._engine._heartbeat, null, "none once it has gone, the Stop and the cancel still awaited");
    } finally { release(); await settle(); await settle(); }
    assert.equal(c.backend.session.phase, "cancelled");
  });

  // The wait limit of the ✕'s Stop goes with the wizard.
  test("run × the ✕ (its Stop on its way), then another page: the Stop's wait limit is let go with the wizard", async () => {
    const c = await mount(); await STATES.run(c);
    const w = wizard(c), release = holdVerbs(c.backend, ["stop"]), cleared = new Set(), clear = globalThis.clearTimeout;
    globalThis.clearTimeout = (handle) => { cleared.add(handle); return clear(handle); };
    try {
      DOORS["the ✕"](c); await settle();
      const timer = w._stopLimitTimer;
      assert.ok(timer, "the Stop's wait limit armed");
      DOORS["another page of Home Assistant"](c); await settle();
      assert.ok(cleared.has(timer), "let go when the wizard closed");
    } finally { globalThis.clearTimeout = clear; release(); await settle(); await settle(); }
  });

  // The kept session's `detach` reaches Home Assistant before the subscription ends (an unsubscribe first
  // would take its attachment away and the `keep` would be refused); a `detach` never answered blocks nothing.
  test("rest × another tab → «Esci e riprendi dopo», its detach slow: the subscription ends only after its answer, the session kept", async () => {
    const c = await mount(); await toRest(c);
    DOORS["another tab"](c); await settle();
    const count = unsubscribed(c), release = holdVerbs(c.backend, ["detach"]), sent = record(c.backend);
    c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click(); await settle(); await settle();
    assert.deepEqual([sent, count.ended, where(c)], [["detach:keep"], 0, "devices"], "still subscribed while the detach travels");
    release(); await settle(); await settle();
    assert.equal(count.ended, 1);
    assert.deepEqual([c.backend.session.phase, c.backend.view().owner_present], ["briefing", false], "kept, its owner away");
  });
  test("rest × another tab → «Esci e riprendi dopo», its detach never answered: the subscription ends past the limit", async () => {
    const c = await mount(); await toRest(c);
    wizard(c)._exitLimitMs = 200;
    DOORS["another tab"](c); await settle();
    const count = unsubscribed(c), release = holdVerbs(c.backend, ["detach"]);
    try {
      c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click(); await settle();
      assert.equal(count.ended, 0);
      await waitFor(() => count.ended === 1, "ended past the limit");
    } finally { release(); await settle(); }
  });

  // The ✕ with the motor on, its Stop answered only past the limit: S-01 was its way out, the question gives way.
  test("run × the ✕, its Stop answered past the limit: «Esci senza salvare?» closes and S-01 shows, its title focused, its readers told", async () => {
    const c = await mount(); await STATES.run(c);
    wizard(c)._exitLimitMs = 200;
    const release = holdVerbs(c.backend, ["stop"]), sent = record(c.backend);
    DOORS["the ✕"](c); await settle();
    await waitFor(() => question(c) === "exit", "the question past the limit");
    release(); await settle(); await settle();
    assert.deepEqual([sent, c.backend.session.phase, question(c), c.code()], [["stop", "stop"], "interrupted", null, "S-01"]);
    assert.equal(c.root.activeElement, c.wiz().querySelector(".wiz-title"), "the focus on S-01's title");
    assert.equal(c.backend.session.screen?.code, "S-01", "its readers shown S-01");
  });
  test("rest × the ✕ («Esci senza salvare?»), then a Stop from elsewhere: the question stays over S-01, as before", async () => {
    const c = await mount(); await toRest(c);
    DOORS["the ✕"](c); await settle();
    c.backend.stopFromElsewhere(); await settle();
    assert.deepEqual([question(c), c.backend.session.phase], ["exit", "interrupted"]);
  });

  // S-01 under «Calibrazione in corso», then «Esci e riprendi dopo»: the user's explicit choice keeps it.
  test("rest × another tab, the session interrupted under «Calibrazione in corso», then «Esci e riprendi dopo»: kept (detach with keep)", async () => {
    const c = await mount(); await toRest(c);
    DOORS["another tab"](c); await settle();
    assert.equal(question(c), "nav");
    c.backend.stopFromElsewhere(); await settle();
    const sent = record(c.backend);
    c.wiz().querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click(); await settle(); await settle();
    assert.deepEqual([sent, c.backend.session.phase, c.backend.view().owner_present, where(c)], [["detach:keep"], "interrupted", false, "devices"]);
  });
});

// «Calibrazione in corso» says the time the session really has if its owner leaves now: 10 minutes,
// never past the lease it already has (half an hour without steps; 10 minutes from the last step once it has moved), as
// Home Assistant gives it in the view (`held_if_left_seconds`), rounded up to the minute. The times are the
// fake's own (its lease and its clock), its view read by a heartbeat.
describe("«Calibrazione in corso» says the minutes the session really has if left now", () => {
  /** `seconds` later on Home Assistant's clock, without a step, its owner there (`moved`: or not). */
  const later = async (c, seconds, { moved = true } = {}) => {
    if (!moved) { c.backend.session._moved = false; c.backend.emit(); await tick(); }
    c.backend.tick(seconds);
    await wizard(c)._gateway._engine._perform("heartbeat"); await tick();
  };
  const asked = async (c) => {
    DOORS["another tab"](c); await settle();
    return c.wiz().querySelector("#wiz-nav-body").textContent.match(/will stay open for (\d+) minutes?/)?.[1];
  };

  test("its owner still for 25 minutes, not moved: «5 minutes», what is left of its half hour", async () => {
    const c = await mount(); await toRest(c);
    await later(c, 25 * 60, { moved: false });
    assert.equal(await asked(c), "5");
  });

  test("its owner still for 25 minutes and 40 seconds: «5 minutes», rounded up", async () => {
    const c = await mount(); await toRest(c);
    await later(c, 25 * 60 + 40, { moved: false });
    assert.equal(await asked(c), "5");
  });

  test("just opened, not moved: «10 minutes», the half hour farther away", async () => {
    const c = await mount(); await toRest(c);
    await later(c, 0, { moved: false });
    assert.equal(await asked(c), "10");
  });

  test("moved 4 minutes ago: «6 minutes», 10 from its last step", async () => {
    const c = await mount(); await toRest(c);
    await later(c, 4 * 60);
    assert.equal(await asked(c), "6");
  });

  // One minute (agreed behaviour): the same sentence in the singular; two minutes, the plural.
  for (const [language, one, two] of [
    ["en", "stay open for 1 minute and you will be able to", "stay open for 2 minutes and you will be able to"],
    ["it", "resterà aperta per 1 minuto e potrai", "resterà aperta per 2 minuti e potrai"],
  ]) {
    for (const [left, said] of [[59, one], [120, two]]) {
      test(`${language}: ${left} s left → «${said.match(/\d+ \S+/)[0]}»`, async () => {
        const c = await mount({ language }); await toRest(c);
        await later(c, 600 - left);
        DOORS["another tab"](c); await settle();
        assert.ok(c.wiz().querySelector("#wiz-nav-body").textContent.includes(said), c.wiz().querySelector("#wiz-nav-body").textContent);
      });
    }
  }
});
