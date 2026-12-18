/**
 * The panel's tests trust the fake backend: where it answers otherwise than Home Assistant, a panel bug hides. Each
 * test here holds one answer of `fake-calibration.mjs` to what `cover_calibration.py` does (named in each test).
 */
import assert from "node:assert/strict";
import { test } from "node:test";

import { createFakeBackend, sampleOverview } from "./fake-calibration.mjs";

const ACTION = "myhome/cover_calibration/action";

async function started(backend, message) {
  const views = [];
  await backend.hass.connection.subscribeMessage((view) => views.push(view), { type: "myhome/cover_calibration/start", entry_id: "one",
    revision: 7, client_id: "tab-1", ...message });
  return views;
}
const act = (backend, action, extra = {}) => backend.hass.callWS({ type: ACTION, entry_id: "one", session_id: "session-1",
  attachment: "attachment-1", action, sequence: backend.session.sequence, ...extra });

// `queue_move` sets `moved` for the close to the rest too, so `leave` keeps the session: the owner becomes absent.
test("fake: the owner's detach on the first screen after the close to the rest keeps the session, the owner absent", async () => {
  const backend = createFakeBackend();
  const views = await started(backend, { entity_id: "cover.living_one", slats: true, home: true });
  assert.equal(backend.session.phase, "confirm_closed");
  const view = await act(backend, "detach");
  assert.deepEqual([view.phase, view.owner_present, view.attached], ["confirm_closed", false, false]);
  assert.equal(backend.session.phase, "confirm_closed", "kept, as Home Assistant keeps it (`moved`)");
  // Stopped reading: the next view reaches no one.
  const seen = views.length;
  backend.emit();
  assert.equal(views.length, seen, "the listener let go");
});

// `leave`: still nothing moved (no `home`), the owner's detach ends the session («left», no Stop).
test("fake: the owner's detach before anything moved still ends the session («left»)", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  const view = await act(backend, "detach");
  assert.deepEqual([view.phase, view.reason], ["cancelled", "left"]);
});

// `run` and `continue` go through `queue_move` too: moved at once, before any view of the bus.
for (const action of ["run", "continue"]) {
  test(`fake: \`${action}\` marks the session moved at once, as \`queue_move\``, async () => {
    const backend = createFakeBackend();
    if (action === "run") {
      await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/batch_start", entry_id: "one", revision: 7,
        entity_ids: ["cover.living_one"], client_id: "tab-1" });
    } else {
      await started(backend, { entity_id: "cover.living_one", mode: "automatic" });
      Object.assign(backend.session, { phase: "paused", reason: "owner_absent", next_step: { step: "opening" } });
    }
    await act(backend, action);
    assert.match(backend.session.phase, /^starting_/);
    assert.equal(backend.session._moved, true);
  });
}

// `leave` on a session that moved and is still active: `owner_seen` -inf, the reader dropped.
test("fake: the owner's detach during an active session that moved leaves it running, the owner absent", async () => {
  const backend = createFakeBackend();
  const views = await started(backend, { entity_id: "cover.living_one", slats: true });
  await act(backend, "open");
  backend.started();
  assert.equal(backend.session.phase, "opening");
  const view = await act(backend, "detach");
  assert.deepEqual([view.phase, view.owner_present], ["opening", false]);
  const seen = views.length;
  backend.emit();
  assert.equal(views.length, seen, "the listener let go");
});

// `action("stop")`: a paused cycle keeps its measurements and stays paused.
test("fake: Stop during a pause keeps the pause", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", mode: "automatic" });
  Object.assign(backend.session, { phase: "paused", reason: "owner_absent", next_step: { step: "opening" } });
  const view = await act(backend, "stop");
  assert.deepEqual([view.phase, view.reason], ["paused", "owner_absent"]);
});

// `save_measurement` / `save_geometry`: a shared save names the profile the cover follows (`saved_profile_id`).
test("fake: a shared save names the profile it wrote, as a new one does", async () => {
  const overview = sampleOverview();
  overview.profiles[0].provenance.opening.origin_entity_id = "cover.kitchen_two";
  const backend = createFakeBackend({ overview });
  await started(backend, { entity_id: "cover.kitchen_two", mode: "geometry" });
  assert.deepEqual(backend.session.save_modes, ["new", "shared"]);
  backend.session.phase = "review";
  const preview = await act(backend, "preview_save", { save_mode: "shared" });
  const view = await act(backend, "save", { save_mode: "shared", confirmation: preview.save_preview.confirmation });
  assert.deepEqual([view.phase, view.saved_profile_id], ["saved", "tall"]);
});

// `ws_action`: a session that ended is gone; every verb on it is `calibration_expired` (a late Stop never revives it).
test("fake: a verb on a session that ended is refused as expired, the session left as it is", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  await act(backend, "cancel");
  await assert.rejects(act(backend, "stop"), { code: "calibration_expired" });
  assert.equal(backend.session.phase, "cancelled");
});

// `queue_move` sets `moved` only once the close to the rest is queued, after its Stop and the pause: «È già chiusa,
// avanti» pressed before that (`back_stage` «stopping») leaves nothing moved, and the owner's `detach` ends it («left»).
test("fake: «already closed» while the close to the rest is still at its Stop leaves nothing moved: the owner's detach ends the session", async () => {
  const backend = createFakeBackend({ slowHome: true });
  await started(backend, { entity_id: "cover.living_one", slats: true, home: true });
  assert.deepEqual([backend.session.phase, backend.session.back_stage, backend.session._moved], ["rehoming", "stopping", false]);
  await act(backend, "endpoint");
  assert.deepEqual([backend.session.phase, backend.session._moved], ["confirm_closed", false]);
  const view = await act(backend, "detach");
  assert.deepEqual([view.phase, view.reason], ["cancelled", "left"]);
});

// Once the close is queued (it runs, or it ended by itself) the session has moved, and the owner's detach keeps it.
for (const how of ["running", "ended by itself"]) {
  test(`fake: the close to the rest ${how}: moved, the owner's detach keeps the session`, async () => {
    const backend = createFakeBackend({ slowHome: true });
    await started(backend, { entity_id: "cover.living_one", slats: true, home: true });
    backend.backRunning();
    if (how === "running") await act(backend, "endpoint"); else backend.rehomed();
    assert.deepEqual([backend.session.phase, backend.session._moved], ["confirm_closed", true]);
    const view = await act(backend, "detach");
    assert.deepEqual([view.phase, view.owner_present], ["confirm_closed", false]);
  });
}

// `action`: every verb but cancel, Stop, heartbeat and detach is checked against the sequence, Save and its preview
// included; a stale one is `calibration_step`, the session unchanged.
for (const [action, extra] of [["save", { save_mode: "new", name: "X" }], ["preview_save", { save_mode: "shared" }], ["open", {}]]) {
  test(`fake: \`${action}\` against an older view is refused as \`calibration_step\``, async () => {
    const overview = sampleOverview();
    overview.profiles[0].provenance.opening.origin_entity_id = "cover.living_one";
    const backend = createFakeBackend({ overview });
    await started(backend, { entity_id: "cover.living_one", slats: false });
    if (action !== "open") backend.session.phase = "review";
    const phase = backend.session.phase;
    await assert.rejects(act(backend, action, { ...extra, sequence: backend.session.sequence - 1 }), { code: "calibration_step" });
    assert.equal(backend.session.phase, phase);
  });
}

// `save_profiles`: every new profile of a single session is named by its id in the saved view, without a name too
// (Home Assistant names it after the cover), with or without the store written here (`persist`).
for (const persist of [false, true]) {
  test(`fake: a new save names the profile it wrote by its id, without a name too (persist ${persist})`, async () => {
    const backend = createFakeBackend({ persist });
    await started(backend, { entity_id: "cover.living_one", slats: false });
    backend.session.phase = "review";
    const view = await act(backend, "save", { save_mode: "new" });
    assert.equal(view.saved_profile_id, `profile_${sampleOverview().profiles.length + 1}`);
    if (persist) assert.equal(backend.overview.profiles.find((profile) => profile.id === view.saved_profile_id)?.name, "Living room shutter 1", "named after the cover");
  });
}

// `action("stop")` on a session already interrupted: `interrupt` does nothing there (not active), the Stop is queued.
test("fake: Stop on an interrupted session keeps its reason and says the Stop was sent", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  backend.interrupt("unexpected_movement");
  const view = await act(backend, "stop");
  assert.deepEqual([view.phase, view.reason, view.stop_requested], ["interrupted", "unexpected_movement", true]);
});

// `ws_action`: the owner's own detach drops its attachment (`subscribers`); every later verb finds none.
test("fake: a verb after this client's own detach (the session kept) is refused as expired", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  await act(backend, "open"); backend.started();
  await act(backend, "detach");
  assert.equal(backend.session.phase, "opening", "kept");
  for (const action of ["cancel", "stop", "heartbeat"]) await assert.rejects(act(backend, action), { code: "calibration_expired" });
});

// The geometry session's `interrupt` during a check (`CHECK_RETURNS`): only the check ends, back to review.
for (const reason of ["unexpected_stop", "unexpected_movement"]) {
  test(`fake: \`${reason}\` during a check ends only the check: review, \`check_interrupted\``, async () => {
    const backend = createFakeBackend();
    backend.realisticCheck = true;
    await started(backend, { entity_id: "cover.living_one", mode: "geometry" });
    Object.assign(backend.session, { phase: "review", values: { opening_time: 20, closing_time: 19 } });
    await act(backend, "check", { direction: "closing", target_cm: 100 });
    await act(backend, "next"); backend.started();
    backend.interrupt(reason);
    assert.deepEqual([backend.session.phase, backend.session.check_interrupted, backend.session.check], ["review", reason, null]);
  });
}

// `keep` (`detach` with `keep: true`): the owner leaves the session to resume it later. Never ended, moved or not; the
// owner absent at once; `watch_absence` expires it 600 s later, unless resumed (agreed behaviour).
for (const moved of [false, true]) {
  test(`fake: the owner's detach with keep never ends the session (moved: ${moved}), its owner absent, expired 600 s later and not before`, async () => {
    const backend = createFakeBackend();
    const views = await started(backend, { entity_id: "cover.living_one", slats: true });
    if (moved) { await act(backend, "open"); backend.started(); backend.tick(20); await act(backend, "endpoint"); }
    const phase = backend.session.phase;
    const view = await act(backend, "detach", { keep: true });
    assert.deepEqual([view.phase, view.owner_present, view.attached, backend.session.phase], [phase, false, false, phase]);
    await assert.rejects(act(backend, "heartbeat"), { code: "calibration_expired" }, "stopped reading");
    backend.tick(599);
    assert.equal(backend.session.phase, phase, "still held, resumable");
    const seen = views.length;
    backend.tick(1);
    assert.deepEqual([backend.session.phase, backend.session.reason, views.length], ["cancelled", "expired", seen]);
  });
}

test("fake: a session kept, resumed within 600 s by its owner, is present again on its first heartbeat and does not expire", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  await act(backend, "detach", { keep: true });
  backend.tick(500);
  const resumed = [];
  await backend.hass.connection.subscribeMessage((view) => resumed.push(view), { type: "myhome/cover_calibration/resume", entry_id: "one",
    session_id: "session-1", client_id: "tab-1" });
  assert.equal(resumed.at(-1).owner_present, false, "a plain resume does not make it present");
  assert.equal((await act(backend, "heartbeat")).owner_present, true);
  backend.tick(200);
  assert.equal(backend.session.phase, "confirm_closed");
});

// `drop`: a subscription ended without `detach` (a closed tab, a lost socket) takes its attachment away; the owner's
// presence lapses `PRESENCE_SECONDS` after its last heartbeat, then the session expires 600 s after that lapse (never at
// once: 10 minutes from the moment it is left in suspension).
test("fake: an unsubscribe without detach drops the attachment; the owner present 45 s more, then absent; expired 600 s after", async () => {
  const backend = createFakeBackend();
  const unsubscribe = await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/start", entry_id: "one",
    entity_id: "cover.living_one", revision: 7, client_id: "tab-1", slats: false });
  unsubscribe();
  await assert.rejects(act(backend, "heartbeat"), { code: "calibration_expired" });
  const read = async () => (await backend.hass.callWS({ type: "myhome/cover_profiles/read", entry_id: "one", entity_id: "cover.living_one", client_id: "tab-1" })).calibration;
  backend.tick(44);
  assert.equal((await read()).owner_present, true);
  backend.tick(2);
  assert.equal((await read()).owner_present, false);
  backend.tick(598);
  assert.equal((await read())?.phase, "confirm_closed", "599 s after the lapse: still there");
  backend.tick(1);
  assert.equal(await read(), null, "expired: the gateway free");
});

// The owner back (present again) after a while away: 10 minutes again from its next absence.
test("fake: a kept session resumed after 9 minutes, then left again, holds 10 more minutes from then", async () => {
  const backend = createFakeBackend();
  const unsubscribe = await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/start", entry_id: "one",
    entity_id: "cover.living_one", revision: 7, client_id: "tab-1", slats: false });
  await act(backend, "detach", { keep: true });
  unsubscribe();
  backend.tick(540);
  const again = await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/resume", entry_id: "one",
    session_id: backend.session.session_id, client_id: "tab-1" });
  assert.equal((await act(backend, "heartbeat")).owner_present, true);
  again();
  backend.tick(45 + 599);
  assert.equal(backend.session.phase, "confirm_closed", "9 minutes away, back, then away again less than 45 s + 10 minutes");
  backend.tick(1);
  assert.deepEqual([backend.session.phase, backend.session.reason], ["cancelled", "expired"]);
});

// `touch` and `watch_absence` (agreed behaviour): a moved session ends 600 s after its last step, its owner present or
// not; the owner's presence lapses 45 s after its last heartbeat, not when its socket goes.
test("fake: a moved session whose owner beats 300 s, then its socket drops, expires 600 s after its last step", async () => {
  const backend = createFakeBackend();
  const unsubscribe = await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/start", entry_id: "one",
    entity_id: "cover.living_one", revision: 7, client_id: "tab-1", slats: false });
  await act(backend, "open"); backend.started(); backend.tick(22); await act(backend, "endpoint");
  const phase = backend.session.phase;
  for (let t = 0; t < 300; t += 15) { backend.tick(15); await act(backend, "heartbeat"); }
  unsubscribe();
  backend.tick(299);
  assert.equal(backend.session.phase, phase, "599 s after its last step: still held");
  backend.tick(1);
  assert.deepEqual([backend.session.phase, backend.session.reason], ["cancelled", "expired"]);
});

test("fake: an unmoved session whose last heartbeat came 14 s before its socket dropped expires 645 s after that heartbeat", async () => {
  const backend = createFakeBackend();
  const unsubscribe = await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/start", entry_id: "one",
    entity_id: "cover.living_one", revision: 7, client_id: "tab-1", slats: false });
  backend.tick(15); await act(backend, "heartbeat");
  backend.tick(14); unsubscribe();
  backend.tick(645 - 14 - 1);
  assert.equal(backend.session.phase, "confirm_closed", "644 s after its last heartbeat: still held");
  backend.tick(1);
  assert.deepEqual([backend.session.phase, backend.session.reason], ["cancelled", "expired"]);
});

test("fake: with its owner there, the lease is half an hour without a step before a movement and 10 minutes after one", async () => {
  for (const moved of [false, true]) {
    const backend = createFakeBackend();
    await started(backend, { entity_id: "cover.living_one", slats: false });
    if (moved) { await act(backend, "open"); backend.started(); backend.tick(22); await act(backend, "endpoint"); }
    const lease = moved ? 600 : 1800, phase = backend.session.phase;
    for (let t = 15; t < lease; t += 15) { backend.tick(15); await act(backend, "heartbeat"); }
    backend.tick(14);
    assert.equal(backend.session.phase, phase, `moved: ${moved}, a second before its lease: still held (heartbeats renew nothing)`);
    backend.tick(1);
    assert.deepEqual([backend.session.phase, backend.session.reason], ["cancelled", "expired"], `moved: ${moved}`);
  }
});

test("fake: a session kept 25 minutes into its half hour expires with it, not 10 minutes after leaving", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  backend.tick(1500);
  await act(backend, "detach", { keep: true });
  backend.tick(299);
  assert.equal(backend.session.phase, "confirm_closed");
  backend.tick(1);
  assert.deepEqual([backend.session.phase, backend.session.reason], ["cancelled", "expired"]);
});

test("fake: the owner's detach with keep tells the lists at once, before its answer (`notify_list`)", async () => {
  const backend = createFakeBackend();
  const events = [];
  await backend.hass.connection.subscribeMessage((event) => events.push(event.kind), { type: "myhome/cover_profiles/subscribe", entry_id: "one" });
  await started(backend, { entity_id: "cover.living_one", slats: false });
  events.length = 0;
  const request = act(backend, "detach", { keep: true });
  assert.deepEqual(events, ["session"], "told before the answer arrives");
  await request;
  assert.deepEqual(events, ["session"]);
});

// `preview_mutation`: a shared save's confirmation is bound to the revision it was previewed on. In production this is not
// reached: every other write on the gateway is refused while a calibration runs (`calibration_busy`). Kept for the fake's
// fidelity to `cover_profile_mutations.py`.
test("fake: a shared save after another write on the gateway asks for its preview again", async () => {
  const overview = sampleOverview();
  overview.profiles[0].provenance.opening.origin_entity_id = "cover.kitchen_two";
  const backend = createFakeBackend({ overview });
  await started(backend, { entity_id: "cover.kitchen_two", slats: false });
  Object.assign(backend.session, { phase: "review", values: { opening_time: 20, closing_time: 19 } });
  const preview = (await act(backend, "preview_save", { save_mode: "shared" })).save_preview;
  backend.publishOverview();
  await assert.rejects(act(backend, "save", { save_mode: "shared", confirmation: preview.confirmation }), { code: "preview_required" });
  const again = (await act(backend, "preview_save", { save_mode: "shared" })).save_preview;
  assert.equal((await act(backend, "save", { save_mode: "shared", confirmation: again.confirmation })).phase, "saved");
});

// `press_across_stop`, `press_after_arrival`, `press_in_rehoming`: an `endpoint` sent against the view just before a stop
// (or the close back's earlier view) is not refused.
test("fake: an endpoint against the view before the stop the operator confirms still confirms the run", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  await act(backend, "open"); backend.started(); backend.tick(61);
  const before = backend.session.sequence;
  backend.busStop();
  assert.equal(backend.session.motor_stopped, true, "at a relay timer: the operator confirms");
  const view = await act(backend, "endpoint", { sequence: before });
  assert.deepEqual([view.phase, view.values.opening_time], ["confirm_open", 61]);
  await assert.rejects(act(backend, "close", { sequence: view.sequence - 1 }), { code: "calibration_step" }, "only that press");
});

test("fake: an endpoint against the view before the actuator's own stop ended the run is answered with the view", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  await act(backend, "open"); backend.started(); backend.tick(22);
  const before = backend.session.sequence;
  backend.busStop();
  assert.equal(backend.session.phase, "confirm_open");
  const sequence = backend.session.sequence;
  const view = await act(backend, "endpoint", { sequence: before });
  assert.deepEqual([view.phase, view.sequence, view.values.opening_time], ["confirm_open", sequence, 22], "nothing changed");
  await assert.rejects(act(backend, "endpoint", { sequence: before - 1 }), { code: "calibration_step" });
});

test("fake: an endpoint against an earlier view of the close back still ends it", async () => {
  const backend = createFakeBackend({ slowHome: true });
  await started(backend, { entity_id: "cover.living_one", slats: true, home: true });
  const first = backend.session.sequence;
  backend.backRunning();
  assert.equal(backend.session.phase, "rehoming");
  const view = await act(backend, "endpoint", { sequence: first });
  assert.equal(view.phase, "confirm_closed");
});

// The times of the view as `view` gives them (`recovery_seconds`, `idle_expires_at`, and in seconds
// from now `expires_in_seconds` and `held_if_left_seconds`), from the fake's own deadlines.
test("fake: the view gives its times from its deadlines, in seconds from now too", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  const times = () => { const view = backend.view(); return [view.recovery_seconds, view.expires_in_seconds, view.held_if_left_seconds]; };
  assert.deepEqual(times(), [1800, 1800, 600], "just opened: its half hour; left now, 10 minutes");
  const end = Date.parse(backend.view().idle_expires_at) - Date.now();
  assert.ok(Math.abs(end - 1800 * 1000) < 1000, "its date the same end");
  backend.tick(25 * 60); await act(backend, "heartbeat");
  assert.deepEqual(times(), [1800, 300, 300], "25 minutes later: 5 left, left now or not");
  await act(backend, "detach", { keep: true });
  assert.deepEqual(times(), [1800, 300, 300], "left: its half hour still ends it first");
  backend.tick(300);
  assert.deepEqual([backend.session.phase, backend.view().idle_expires_at, backend.view().expires_in_seconds], ["cancelled", null, null]);
});

// `setPresence(false)`: the owner gone now (`left_at`): 10 minutes from then, not from its last step.
test("fake: an owner gone (setPresence(false)) 5 minutes after the last step holds the session 10 minutes from then", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  backend.tick(300); backend.setPresence(false);
  assert.deepEqual([backend.view().owner_present, backend.view().recovery_seconds, backend.view().expires_in_seconds], [false, 600, 600]);
  backend.tick(599);
  assert.notEqual(backend.session.phase, "cancelled");
  backend.tick(1);
  assert.equal(backend.session.phase, "cancelled");
});

// `ws_resume` with `claim`: a claim that changes the owner is a transition (`emit`: the sequence moves, `touch`: the lease
// from then), its new owner present (`attach`); a claim by the owner itself changes nothing, present included.
test("fake: a claim that changes the owner moves the sequence and renews the lease; the owner's own claim neither", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  const resume = (claim) => backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/resume", entry_id: "one",
    session_id: "session-1", client_id: "tab-1", claim, sequence: backend.session.sequence });
  backend.tick(60); backend.setPresence(false);
  let sequence = backend.session.sequence;
  await resume(true);
  assert.deepEqual([backend.session.sequence, backend.view().owner_present], [sequence, false], "its own claim: nothing moves, still absent");
  backend.takenElsewhere();
  assert.deepEqual([backend.session.sequence, backend.view().owner, backend.view().owner_present], [sequence + 1, false, true], "taken: a transition");
  backend.tick(1700);
  sequence = backend.session.sequence;
  await resume(true);
  assert.deepEqual([backend.session.sequence, backend.view().owner, backend.view().owner_present], [sequence + 1, true, true], "taken back: a transition");
  backend.tick(1700); await act(backend, "heartbeat");
  assert.notEqual(backend.session.phase, "cancelled", "its half hour from the claim, not from the start");
  assert.equal(backend.view().expires_in_seconds, 100);
});

// `drop` and `watch_absence`: the open wizard beats every 15 s, so a tab closed without a `detach` after a while
// lapses 45 s after its last heartbeat, just before it closed (the fake takes the panel's own as sent), then 10 minutes.
test("fake: a tab closed after 10 minutes at rest, its heartbeats taken as sent, is held 45 s + 10 minutes from closing", async () => {
  const backend = createFakeBackend();
  const unsubscribe = await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/start", entry_id: "one",
    entity_id: "cover.living_one", revision: 7, client_id: "tab-1", slats: false });
  backend.tick(600); unsubscribe();
  backend.tick(44);
  assert.equal(backend.view().owner_present, true, "44 s after closing: still present");
  backend.tick(1);
  assert.deepEqual([backend.view().owner_present, backend.view().expires_in_seconds], [false, 600]);
  backend.tick(599);
  assert.equal(backend.session.phase, "confirm_closed", "45 s + 599 s after closing: still held");
  backend.tick(1);
  assert.deepEqual([backend.session.phase, backend.session.reason], ["cancelled", "expired"]);
});

// `expire` → `close` and `release` (`notify_list`): the lists learn of an expiry at once.
test("fake: a session that expires tells the lists (a session event)", async () => {
  const backend = createFakeBackend(), events = [];
  await backend.hass.connection.subscribeMessage((event) => events.push(event), { type: "myhome/cover_profiles/subscribe", entry_id: "one" });
  await started(backend, { entity_id: "cover.living_one", slats: false });
  await act(backend, "detach", { keep: true });
  events.length = 0;
  backend.tick(600);
  assert.deepEqual([backend.session.reason, events.map((event) => event.kind)], ["expired", ["session"]]);
});

// `attach`: ownership moves only on a claim made against the current sequence (a replayed one never takes it).
test("fake: a claim against a sequence that moved on only reads; against the current one it takes the session", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  const old = backend.session.sequence;
  backend.takenElsewhere();
  const resume = (sequence) => backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/resume", entry_id: "one",
    session_id: "session-1", client_id: "tab-1", claim: true, sequence });
  await resume(old);
  assert.deepEqual([backend.view().owner, backend.session.sequence], [false, old + 1], "an old sequence: still a reader");
  await resume(backend.session.sequence);
  assert.deepEqual([backend.view().owner, backend.session.sequence], [true, old + 2], "the current one: taken back");
});

// `ws_resume`: a session that ended (expired, cancelled, «left», saved) is no longer the store's: `calibration_expired`.
const resumeOf = (backend, extra = {}) => backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/resume",
  entry_id: "one", session_id: "session-1", client_id: "tab-1", ...extra });
for (const [name, end] of [
  ["expired", async (backend) => { await act(backend, "detach", { keep: true }); backend.tick(600); }],
  ["cancelled", (backend) => act(backend, "cancel")],
  ["left", (backend) => act(backend, "detach")],
  ["saved", async (backend) => { await act(backend, "open"); backend.started(); backend.tick(22); await act(backend, "endpoint");
    await act(backend, "close"); backend.started(); backend.tick(21); await act(backend, "endpoint"); await act(backend, "save", { save_mode: "new", name: "x" }); }],
]) {
  test(`fake: a resume of a session ${name} is refused as expired, as Home Assistant's \`ws_resume\``, async () => {
    const backend = createFakeBackend();
    await started(backend, { entity_id: "cover.living_one", slats: false });
    await end(backend);
    assert.equal(backend.session.phase, name === "saved" ? "saved" : "cancelled");
    await assert.rejects(resumeOf(backend), { code: "calibration_expired" });
    await assert.rejects(resumeOf(backend, { claim: true, sequence: backend.session.sequence }), { code: "calibration_expired" });
  });
}

// `replay`: a start that names its session (`session_id`, pinned once the connection drops) reads that session while it
// is open and never starts another one; an ended session, or another one, is `calibration_expired`.
test("fake: a start that names its session reads it while open, and is refused as expired once it ended or for another one", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  await act(backend, "open"); backend.started(); backend.tick(22); await act(backend, "endpoint");
  const sequence = backend.session.sequence, phase = backend.session.phase;
  const views = await started(backend, { entity_id: "cover.living_one", slats: false, session_id: "session-1" });
  assert.deepEqual([views.at(-1).phase, backend.session.sequence, backend.session.values.opening_time], [phase, sequence, 22], "the same session, read");
  await assert.rejects(started(backend, { entity_id: "cover.living_one", slats: false, session_id: "session-2" }), { code: "calibration_expired" });
  await act(backend, "cancel");
  await assert.rejects(started(backend, { entity_id: "cover.living_one", slats: false, session_id: "session-1" }), { code: "calibration_expired" });
  assert.equal(backend.session.phase, "cancelled", "never another session");
});

// `emit`, `close` and `release` (`notify_list`): the lists hear of every transition: the start, a step (a verb, the bus),
// a claim, the owner's cancel and «left», and a plain `detach` that keeps a moved session (its owner away at once).
test("fake: the lists hear of every transition, as Home Assistant's `notify_list`", async () => {
  const backend = createFakeBackend();
  const events = [];
  await backend.hass.connection.subscribeMessage((event) => events.push(event.kind), { type: "myhome/cover_profiles/subscribe", entry_id: "one" });
  const told = async (what, run) => { events.length = 0; await run(); assert.deepEqual(events, ["session"], what); };
  await told("start", () => started(backend, { entity_id: "cover.living_one", slats: false }));
  await told("a verb", () => act(backend, "open"));
  await told("the bus", () => backend.started());
  backend.tick(22);
  await told("an endpoint", () => act(backend, "endpoint"));
  events.length = 0;
  await act(backend, "heartbeat");
  assert.deepEqual(events, [], "a heartbeat is no transition");
  backend.takenElsewhere();
  await told("a claim", () => resumeOf(backend, { claim: true, sequence: backend.session.sequence }));
  await told("a plain detach keeping a moved session", () => act(backend, "detach"));
  for (const [name, end] of [["cancel", (b) => act(b, "cancel")], ["left", (b) => act(b, "detach")]]) {
    const other = createFakeBackend(), heard = [];
    await other.hass.connection.subscribeMessage((event) => heard.push(event.kind), { type: "myhome/cover_profiles/subscribe", entry_id: "one" });
    await started(other, { entity_id: "cover.living_one", slats: false });
    heard.length = 0;
    await end(other);
    assert.deepEqual([other.session.phase, heard], ["cancelled", ["session"]], name);
  }
});

// The panel's heartbeat interval starts at its subscription (`open`'s `setInterval`): a verb renews the owner's presence
// but moves no beat. Subscribed at 0, a verb at 10, the tab closed at 24: its last beat at 15, lapsed at 60, ended at 660.
test("fake: the lapse counts from the panel's own beat cadence, anchored to its subscription, not to a verb", async () => {
  const backend = createFakeBackend();
  const unsubscribe = await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/start", entry_id: "one",
    entity_id: "cover.living_one", revision: 7, client_id: "tab-1", slats: false });
  backend.tick(10); await act(backend, "repeat").catch(() => {});
  backend.tick(14); unsubscribe();
  backend.tick(60 - 24 - 1);
  assert.equal(backend.view().owner_present, true, "59: still present (the beat at 15)");
  backend.tick(1);
  assert.equal(backend.view().owner_present, false);
  backend.tick(599);
  assert.equal(backend.session.phase, "confirm_closed", "659: still held");
  backend.tick(1);
  assert.deepEqual([backend.session.phase, backend.session.reason], ["cancelled", "expired"]);
});

test("fake: a verb after the last beat still counts for the owner's presence", async () => {
  const backend = createFakeBackend();
  const unsubscribe = await backend.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/start", entry_id: "one",
    entity_id: "cover.living_one", revision: 7, client_id: "tab-1", slats: false });
  backend.tick(20); await act(backend, "repeat").catch(() => {});
  backend.tick(5); unsubscribe();
  backend.tick(64 - 25);
  assert.equal(backend.view().owner_present, true, "64: present (the verb at 20)");
  backend.tick(1);
  assert.equal(backend.view().owner_present, false, "65: lapsed");
});

// `seconds_left`: always a float to the tenth.
test("fake: the view's seconds are rounded to the tenth, as Home Assistant's", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  backend.tick(0.123456);
  const view = backend.view();
  assert.deepEqual([view.expires_in_seconds, view.held_if_left_seconds], [1799.9, 600]);
  backend.tick(1500.05);
  assert.deepEqual([backend.view().expires_in_seconds, backend.view().held_if_left_seconds], [299.8, 299.8]);
});

// A closed session is never absent (`absent`): its `recovery_seconds` is its lease, as Home Assistant's view.
test("fake: the view of a session that ended gives its lease as `recovery_seconds`, never the 10 minutes of an absence", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  await act(backend, "detach", { keep: true });
  assert.equal(backend.view().recovery_seconds, 600, "held without its owner");
  backend.tick(600);
  assert.deepEqual([backend.view().phase, backend.view().recovery_seconds], ["cancelled", 1800]);
});

// The lift-off refused (`lift_not_shorter`): Home Assistant's `emit` before the refusal touches the lease.
test("fake: a lift-off refused as not shorter is a transition: the lease runs from it", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  await act(backend, "open"); backend.started(); backend.tick(10); await act(backend, "endpoint");
  await act(backend, "close"); backend.started(); backend.tick(10); await act(backend, "endpoint");
  await act(backend, "open"); backend.started();
  backend.tick(30);
  await assert.rejects(act(backend, "lift"), { code: "lift_not_shorter" });
  assert.equal(backend.view().expires_in_seconds, 600, "10 minutes from the refusal");
});

// `expire` → `close`: `interrupt` emits, then `close` emits: the sequence moves by two (one for an interrupted session).
test("fake: an expiry moves the sequence by two, one for a session already interrupted", async () => {
  for (const [interrupted, by] of [[false, 2], [true, 1]]) {
    const backend = createFakeBackend();
    await started(backend, { entity_id: "cover.living_one", slats: false });
    if (interrupted) { await act(backend, "open"); backend.started(); await act(backend, "stop"); }
    await act(backend, "detach", { keep: true });
    const sequence = backend.session.sequence;
    backend.tick(1800);
    assert.deepEqual([backend.session.reason, backend.session.sequence - sequence], ["expired", by], `interrupted: ${interrupted}`);
  }
});

// `read_profile`: the view without a subscriber's overlay: `attached` is whether its owner is present.
test("fake: a read says `attached` as Home Assistant's (its owner present), not always true", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: false });
  const read = async () => (await backend.hass.callWS({ type: "myhome/cover_profiles/read", entry_id: "one", entity_id: "cover.living_one", client_id: "tab-1" })).calibration;
  assert.equal((await read()).attached, true);
  await act(backend, "detach", { keep: true });
  assert.equal((await read()).attached, false);
});

// `attach(claim=True)`: a claim that changes the owner is a new epoch of control (`control += 1`).
test("fake: a session taken by another device moves its control, as Home Assistant's claim does", async () => {
  const backend = createFakeBackend();
  await started(backend, { entity_id: "cover.living_one", slats: true });
  const before = backend.view().control;
  backend.takenElsewhere();
  assert.equal(backend.view().control, before + 1);
});
