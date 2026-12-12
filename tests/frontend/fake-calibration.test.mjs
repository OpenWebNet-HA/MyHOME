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
