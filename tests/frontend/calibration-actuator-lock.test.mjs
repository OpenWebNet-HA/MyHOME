import assert from "node:assert/strict";
import { after, afterEach, test } from "node:test";

import { buildScreen } from "../../custom_components/myhome/frontend/panel/panel-calibration-screens.js";
import { translations } from "../../custom_components/myhome/frontend/panel/panel-translations.js";
import { dom, mount, move, reset, tick } from "./wizard-harness.mjs";

afterEach(reset);
after(() => dom.window.close());

/**
 * A cover locked via WHO 14: Home Assistant refuses its measurement at the start (`actuator_locked`), and a lock that
 * arrives during a step ends the session with that reason. The texts are the ones chosen for it (28 Nov 2026).
 */
const IT = {
  refusal: "Questa tapparella è bloccata e non si muove finché non viene sbloccata. Sbloccala con il pulsante «Sblocca» del suo dispositivo in Home Assistant, poi avvia la misurazione.",
  title: "La tapparella è stata bloccata",
  body: "Durante questo passo è arrivato un comando di blocco (da un'automazione, da un pulsante «Blocca» o da un altro dispositivo) e la tapparella si è fermata. **La misurazione non vale e non è stata scritta.**\n\nSbloccala, poi premi «Ricomincia»: la misurazione ripartirà dall'inizio.",
  status: "Motore: bloccato",
};
const plain = (text) => text.replace(/\*\*/g, "").replace(/\n+/g, "");
const notices = (wiz) => [...wiz().querySelectorAll(".wiz-notices .wiz-notice[data-tone=error]")].map((notice) => notice.textContent.trim());

/** Home Assistant refuses the next `count` starts as for a locked cover; returns how many it refused. */
function refuseStarts(backend, count = 1) {
  const connection = backend.hass.connection, subscribe = connection.subscribeMessage;
  const refused = { count: 0 };
  connection.subscribeMessage = async (callback, message) => {
    if (message.type === "myhome/cover_calibration/start" && refused.count < count) { refused.count += 1; throw { code: "actuator_locked" }; }
    return subscribe(callback, message);
  };
  return refused;
}

test("the chosen texts, in Italian and English", () => {
  const { it, en } = translations;
  assert.equal(it.profileError_actuator_locked, IT.refusal);
  assert.equal(it.wiz_T727, IT.title);
  assert.equal(it.wiz_T728, IT.body);
  assert.equal(it.wiz_T729, IT.status);
  assert.equal(it.wiz_T261, "Ricomincia");
  assert.equal(en.profileError_actuator_locked, "This cover is locked and won't move until it is unlocked. Unlock it with the \"Unlock\" button of its device in Home Assistant, then start the measurement.");
  assert.equal(en.wiz_T727, "The cover was locked");
  assert.equal(en.wiz_T728, "During this step a lock command arrived (from an automation, a \"Lock\" button or another device) and the cover stopped. **The measurement is invalid and was not recorded.**\n\nUnlock it, then press \"Start over\": the measurement will start again from the beginning.");
  // The button the bodies name is the screen's own: «Ricomincia» / "Start over".
  assert.ok(it.wiz_T728.includes(`«${it.wiz_T261}»`) && en.wiz_T728.includes(`"${en.wiz_T261}"`));
  assert.equal(en.wiz_T729, "Motor: locked");
  // The maintainer's dialog (a session started from Devices) names the reason with the chosen title.
  assert.equal(it.calReason_actuator_locked, `${IT.title}.`);
  assert.equal(en.calReason_actuator_locked, `${en.wiz_T727}.`);
});

for (const [entry, home, open] of [
  ["Calibra", true, async (context) => context.startFor("cover.living_one", "base")],
  ["Solo i tempi", undefined, async (context) => {
    // A times-only measurement starts at once from a cover Home Assistant reports closed at a known 0.
    context.backend.hass.states["cover.kitchen_two"] = { state: "closed", attributes: { current_position: 0 } };
    await context.startFor("cover.kitchen_two", "base");
    Object.assign(context.panel._calibrationTab._wizard._local, { path: "C", scope: "times_only" });
  }],
]) {
  test(`${entry}: a locked cover is refused at the start with its line above the buttons; unlocked, the same press starts`, async () => {
    const context = await mount({ language: "it" });
    const { backend, wiz, code, press } = context;
    await open(context);
    const before = code(), buttons = () => [...wiz().querySelectorAll(".wiz-actions [data-wiz]")].map((button) => button.dataset.wiz);
    const shown = buttons();
    const refused = refuseStarts(backend);
    await press("begin"); await tick();
    assert.equal(refused.count, 1);
    assert.equal(backend.session, null, "nothing started, nothing moved");
    assert.equal(code(), before, "back where the start was asked");
    assert.deepEqual(buttons(), shown, "its own buttons, nothing new");
    assert.deepEqual(notices(wiz), [IT.refusal]);
    await press("begin"); await tick();
    assert.ok(backend.session, "unlocked: started");
    const start = backend.subscriptions.filter((message) => message.type === "myhome/cover_calibration/start").at(-1);
    assert.equal(start.home, home, entry === "Calibra" ? "the basic calibration" : "the times only: no closing of its own");
    assert.deepEqual(notices(wiz), [], "the refusal is gone");
  });
}

test("a lock during a step: «La tapparella è stata bloccata», «Motore: bloccato», «Ricomincia»; still locked, the line of the start", async () => {
  const { backend, wiz, code, press, title, startFor } = await mount({ language: "it" });
  await startFor("cover.living_one", "base");
  const before = code();
  await press("begin"); await move(backend);
  backend.interrupt("actuator_locked"); await tick();
  assert.equal(code(), "S-01");
  assert.equal(title(), IT.title);
  assert.equal(wiz().querySelector(".wiz-body").textContent, plain(IT.body));
  assert.deepEqual([...wiz().querySelectorAll(".wiz-body strong")].map((bold) => bold.textContent), ["La misurazione non vale e non è stata scritta."], "bold as the other bodies");
  assert.deepEqual([...wiz().querySelectorAll(".wiz-status p")].map((line) => line.textContent), [IT.status]);
  const primary = wiz().querySelector('.wiz-actions [data-wiz="start-over"]');
  assert.equal(primary.textContent.trim(), "Ricomincia");
  assert.equal(wiz().querySelector('[data-wiz="exit"]'), null, "an ended session has nothing to discard");
  // Started again while the cover is still locked: the session is cancelled, the start refused with its line.
  await press("start-over");
  assert.equal(code(), before);
  const refused = refuseStarts(backend);
  await press("begin"); await tick();
  assert.equal(refused.count, 1);
  assert.deepEqual(notices(wiz), [IT.refusal]);
});

test("in English the same screen speaks English", async () => {
  const { backend, wiz, code, press, title, startFor } = await mount({ language: "en" });
  await startFor("cover.living_one", "base");
  await press("begin"); await move(backend);
  backend.interrupt("actuator_locked"); await tick();
  assert.equal(code(), "S-01");
  assert.equal(title(), "The cover was locked");
  assert.equal(wiz().querySelector(".wiz-body").textContent, plain(translations.en.wiz_T728));
  assert.deepEqual([...wiz().querySelectorAll(".wiz-body strong")].map((bold) => bold.textContent), ["The measurement is invalid and was not recorded."]);
  assert.deepEqual([...wiz().querySelectorAll(".wiz-status p")].map((line) => line.textContent), ["Motor: locked"]);
  assert.equal(wiz().querySelector('.wiz-actions [data-wiz="start-over"]').textContent.trim(), "Start over");
});

test("«Ricomincia» after a lock does exactly what it does after any interruption", async () => {
  const run = async (reason) => {
    reset();
    const { backend, wiz, code, press, startFor, panel } = await mount({ language: "it" });
    await startFor("cover.living_one", "base");
    await press("begin"); await move(backend);
    backend.interrupt(reason); await tick();
    const bar = [...wiz().querySelectorAll(".wiz-actions [data-wiz]")].map((button) => [button.dataset.wiz, button.textContent.trim()]);
    const since = backend.calls.length;
    await press("start-over");
    return { bar, sent: backend.calls.slice(since).map((message) => [message.type, message.action]), code: code(),
      stage: panel._calibrationTab._wizard._local.stage, session: backend.session?.phase };
  };
  const locked = await run("actuator_locked"), moved = await run("unexpected_movement");
  assert.deepEqual(locked.bar, moved.bar, "the same buttons, the same labels: no new choice");
  assert.deepEqual(locked.sent, moved.sent, "the same messages to Home Assistant");
  assert.ok(locked.sent.some(([type, action]) => type === "myhome/cover_calibration/action" && action === "cancel"), "the ended session is cancelled");
  assert.deepEqual([locked.code, locked.stage, locked.session], [moved.code, moved.stage, moved.session]);
});

test("Solo i tempi: a cover Home Assistant reports locked is refused before its close; nothing goes to the bus", async () => {
  const context = await mount({ language: "it" });
  const { backend, wiz, code, press, panel } = context;
  await context.startFor("cover.kitchen_two", "base");
  Object.assign(panel._calibrationTab._wizard._local, { path: "C", scope: "times_only" });
  // Open, so that the panel would close it first; locked, as the cover's `actuator_locked` attribute says.
  backend.hass.states["cover.kitchen_two"] = { state: "open", attributes: { current_position: 100, actuator_locked: true } };
  const before = code(), calls = backend.calls.length;
  await press("begin"); await tick();
  assert.equal(code(), before, "«Prima di iniziare» again, not the close (C-04)");
  assert.deepEqual(notices(wiz), [IT.refusal]);
  assert.deepEqual(backend.hass.services, [], "no close, no Stop");
  assert.deepEqual(backend.calls.slice(calls).filter((message) => message.type?.startsWith("myhome/cover_calibration")), [], "no session asked");
  assert.equal(backend.session, null);
  // Unlocked: the same press closes it first, as before.
  backend.hass.states["cover.kitchen_two"] = { state: "open", attributes: { current_position: 100, actuator_locked: false } };
  await press("begin"); await tick();
  assert.equal(code(), "C-04");
  assert.deepEqual(backend.hass.services.at(-1), { domain: "cover", service: "close_cover", data: { entity_id: "cover.kitchen_two" } });
  assert.deepEqual(notices(wiz), []);
  panel._calibrationTab._wizard._act("stop"); await tick();
});

for (const early of [false, true]) {
  test(`Solo i tempi: a lock during its close${early ? " after «È già chiusa, avanti»" : ""} goes back to «Prima di iniziare» with the start's line; the unlock starts nothing, Start does`, async () => {
    const context = await mount({ language: "it" });
    const { backend, wiz, code, press, panel } = context;
    await context.startFor("cover.kitchen_two", "base");
    const wizard = panel._calibrationTab._wizard;
    Object.assign(wizard._local, { path: "C", scope: "times_only" });
    const cover = (state, position, locked) => {
      backend.hass.states["cover.kitchen_two"] = { state, attributes: { current_position: position, actuator_locked: locked } };
      wizard.updateHass(backend.hass);
    };
    const starts = () => backend.subscriptions.filter((message) => message.type === "myhome/cover_calibration/start").length;
    backend.hass.states["cover.kitchen_two"] = { state: "open", attributes: { current_position: 100, actuator_locked: false } };
    const before = code();
    await press("begin"); await tick();
    assert.equal(code(), "C-04", "the close first");
    assert.deepEqual(backend.hass.services.at(-1), { domain: "cover", service: "close_cover", data: { entity_id: "cover.kitchen_two" } });
    cover("closing", 60, false); await tick();
    if (early) {
      await press("already-closed"); await tick();
      assert.equal(backend.hass.services.at(-1).service, "stop_cover", "its own Stop");
      assert.equal(code(), "C-04");
    }
    const sent = backend.hass.services.length;
    // The lock arrives while the close is under way: back at once, nothing sent, nothing started.
    cover("closing", 55, true); await tick();
    assert.equal(code(), before, "«Prima di iniziare» again");
    assert.deepEqual(notices(wiz), [IT.refusal]);
    assert.equal(wizard._local.homing, null);
    assert.equal(wizard._homeTimer, null, "no close timer left");
    assert.equal(backend.hass.services.length, sent, "no Stop, no command of its own");
    assert.equal(starts(), 0, "no session asked");
    assert.equal(backend.session, null);
    // Unlocked and still: nothing starts, nothing moves until Start is pressed again.
    cover("closed", 0, false); await tick();
    wizard._homeTick(); await tick();
    assert.equal(code(), before);
    assert.equal(backend.hass.services.length, sent);
    assert.equal(starts(), 0, "the unlock starts nothing");
    // Start again: as usual (closed at a known 0, the session starts on «check that it is fully closed»).
    await press("begin"); await tick();
    assert.equal(starts(), 1);
    assert.equal(code(), "C-11");
    assert.equal(backend.hass.services.length, sent, "no close needed");
    assert.deepEqual(notices(wiz), []);
  });
}

test("other interruptions keep their screen: no motor line, «Ricomincia»", async () => {
  const { backend, wiz, press, title, startFor } = await mount({ language: "it" });
  await startFor("cover.living_one", "base");
  await press("begin"); await move(backend);
  backend.interrupt("unexpected_movement"); await tick();
  assert.equal(title(), translations.it.wiz_T240);
  assert.equal(wiz().querySelector(".wiz-status"), null);
  assert.equal(wiz().querySelector('.wiz-actions [data-wiz="start-over"]').textContent.trim(), translations.it.wiz_T261);
});

test("a lock published as a step's problem still ends the session: «Ricomincia», never «Ripeti questo passo»", () => {
  const t = (key) => translations.it[key] || key;
  const view = { mode: "geometry", phase: "opening", step: "opening", values: {}, samples: {}, readings: {}, slats: true, owner: true, sequence: 5 };
  const screen = buildScreen({ t, language: "it", stage: "session", path: "A", view: { ...view, problem: { reason: "actuator_locked" } }, cover: { name: "Kitchen 2" } });
  assert.equal(screen.code, "S-01");
  assert.equal(screen.title, IT.title);
  assert.equal(screen.body, IT.body);
  assert.deepEqual(screen.status, [IT.status]);
  assert.deepEqual(screen.actions.map((action) => [action.id, action.label]), [["start-over", "Ricomincia"], ["close", translations.it.wiz_T390]]);
  assert.equal(screen.discard, false);
});
