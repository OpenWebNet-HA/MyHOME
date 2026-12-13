/**
 * What the calibration wizard talks to. Two implementations of one interface:
 *
 * - `LiveCalibrationGateway`: the existing session of Home Assistant (`geometry` and `guided` modes),
 *   driven through the same `CoverCalibration` engine as the profile dialog, so every message,
 *   heartbeat, reconnection, claim and Cancel is the one already tested there.
 * - `PreviewCalibrationGateway`: steps whose backend verbs do not exist yet (fine-tuning, path B,
 *   tape readings only). Local state only: it sends nothing to Home Assistant or the bus, and the
 *   wizard says so on screen.
 *
 * Interface: `view` (the session view or null), `status` ({busy, lost, expired, error, notice,
 * cancelPending, confirmTake}), `elapsed()` (seconds or null), `start(options)`, `resume(session)`,
 * `act(action, extra)`, `stop()`, `claim()`, `reconnect()`, `cancel()`, `save({target, name})`,
 * `supports(target)` and `close()`. `onChange(kind)` is called with "view", "tick" or "error".
 */
const asset = (name) => { const url = new URL(name, import.meta.url); url.search = new URL(import.meta.url).search; return url.href; };
const { CoverCalibration, calibrationClient, checkedCalibrationClient, calibrationExits } = await import(asset("panel-cover-calibration.js"));

const RESUME = "myhome/cover_calibration/resume", ACTION = "myhome/cover_calibration/action";
/** How long «Conferma presa di controllo» waits before it goes back to «Prendi il controllo». */
export const CONFIRM_TAKE_MS = 10000;
/** How long a `detach` with `keep` is waited for before the subscription ends all the same (`close`). */
const KEEP_ANSWER_MS = 10000;
/** The verbs that start a movement (Stop is shown from the moment one is sent). */
const STARTS = ["next", "lift", "run", "open", "close", "repeat", "check", "restart"];
/** The step a reader is looking at: what the owner shows (its screen) and Home Assistant's step and phase. */
const armKey = (state) => JSON.stringify([state?.step ?? null, state?.phase ?? null, state?.screen?.code ?? null]);
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Cancel the gateway's session from the list (the row's ⋮ menu), whoever guides it: this tab takes control
 * (a claim against the sequence it read) and cancels; Home Assistant then frees the cover once nothing moves. Rejects
 * with Home Assistant's error, or `calibration_owned` when the claim did not take (the session moved on meanwhile).
 * `still`: asked once control is taken, the cancel is sent only if it still holds. `known`: the session's `control` the
 * caller knew when it decided to cancel (a queued cancel: when it was queued); Home Assistant refuses the cancel if the
 * session was resumed or taken since. Without it (the row's own «Annulla la calibrazione»), sent as always.
 */
export async function cancelSession(hass, session, still = () => true, known = null) {
  const client_id = calibrationClient() || await checkedCalibrationClient();
  let view = null;
  const unsubscribe = await hass.connection.subscribeMessage((state) => { view = state; },
    { type: RESUME, entry_id: session.entry_id, session_id: session.session_id, client_id, claim: true, sequence: session.sequence });
  try {
    for (let i = 0; i < 40 && !(view?.owner && !view.read_only); i++) await pause(50);
    if (!view?.owner || view.read_only) throw { code: "calibration_owned" };
    // A queued cancel the user overtook meanwhile (`forgetCancel`): nothing sent.
    if (!still()) return null;
    return await hass.callWS({ type: ACTION, entry_id: session.entry_id, session_id: session.session_id,
      ...(view.attachment ? { attachment: view.attachment } : {}), action: "cancel", ...(Number.isInteger(known) ? { control: known } : {}) });
  } finally {
    Promise.resolve(unsubscribe?.()).catch(() => {});
  }
}

/**
 * The exits that cancel, by session (`session_id`): one register for the page, which every Calibration tab reads (a
 * tab drawn again included), so that what an exit still owes belongs to its session, never to the tab or the wizard
 * that started it. A session's entry holds its gateway (`entryId`) and:
 * - `holds`: the exits whose cancel is still on its way (`holdExit`), and the starts being left before their first
 *   view (`holdAbandon`): while any, the list holds the gateway (no «Riprendi», no «Calibra»: `exitHeld`), and reads it
 *   again once they are over (`exitOver`);
 * - `queued`: its cancel waiting for the connection's return (`cancelWhenBack`), one per connection.
 * A start whose session is not known yet has an entry of its own (by gateway), moved to its session's once known.
 * An entry goes once it holds nothing.
 */
const exits = new Map(), overs = new Set();
const exitOf = (session) => {
  const id = session.session_id;
  if (!exits.has(id)) exits.set(id, { id, entryId: session.entry_id, holds: new Set(), queued: new Map() });
  return exits.get(id);
};
let unknown = 0;
const tidy = (entry) => { if (!entry.holds.size && !entry.queued.size && exits.get(entry.id) === entry) exits.delete(entry.id); };
const listens = (hass) => typeof hass?.connection?.addEventListener === "function";

/**
 * How long an exit holds its gateway at most: what it waits for always ends (an exit gives up on Home Assistant's
 * answer after its own limit, 10 s for its Stop and 10 s for its cancel), but a command never answered must not hold the
 * list for ever.
 */
const HOLD_LIMIT_MS = 30000;

/**
 * An exit's cancel (or the closing that sends it) on its way for this session (`done`, its end): the gateway is held
 * until it is over, in every Calibration tab of the page (a tab drawn again included).
 */
export function holdExit(session, done) {
  if (!session?.session_id || !session.entry_id) return;
  const hold = held(exitOf(session));
  Promise.resolve(done).catch(() => {}).then(hold.done);
}

/** One hold of a gateway in an entry of the register: let go by `done` (once), or past HOLD_LIMIT_MS. */
function held(entry) {
  const hold = { entry };
  entry.holds.add(hold);
  const timer = setTimeout(() => hold.done(), HOLD_LIMIT_MS);
  timer?.unref?.();
  hold.done = () => {
    clearTimeout(timer);
    if (!hold.entry.holds.delete(hold)) return;
    tidy(hold.entry);
    for (const over of overs) if (!exitHeld(over.entryId)) { overs.delete(over); over.resolve(); }
  };
  return hold;
}

/**
 * A start left before its first view (`abandon`, in the engine): its gateway held as an exit's (`holdExit`), by gateway
 * until its session is known (`known`), then by session; let go by `done` (its cancel settled, or nothing to cancel),
 * or past HOLD_LIMIT_MS. Every view of the engine on this page goes through it (`calibrationExits.abandoning`).
 */
export function holdAbandon(entryId) {
  if (!entryId) return null;
  const hold = held(exitOf({ session_id: `start:${entryId}:${++unknown}`, entry_id: entryId }));
  return {
    known(session) {
      if (!session?.session_id || hold.entry.id === session.session_id || !hold.entry.holds.has(hold)) return;
      const from = hold.entry;
      from.holds.delete(hold);
      tidy(from);
      hold.entry = exitOf(session);
      hold.entry.holds.add(hold);
    },
    done() { hold.done(); },
  };
}

/** Whether an exit that cancels still holds this gateway. */
export function exitHeld(entryId) {
  for (const entry of exits.values()) if (entry.entryId === entryId && entry.holds.size) return true;
  return false;
}

/** A promise of the end of every exit that cancels on this gateway; at once when none does. */
export function exitOver(entryId) {
  if (!exitHeld(entryId)) return Promise.resolve();
  return new Promise((resolve) => { overs.add({ entryId, resolve }); });
}

/**
 * The user's latest choice wins: this tab resumes or takes the session again, so the cancel it still had queued for
 * the connection's return is dropped before that (none is sent for it any more, one already being read included).
 */
export function forgetCancel(sessionId) {
  const entry = sessionId ? exits.get(sessionId) : null;
  for (const queued of [...(entry?.queued.values() ?? [])]) {
    queued.dropped = true;
    queued.drop();
  }
}

// Every view of the engine on this page (the Devices tab's included) resumes and abandons through the register.
calibrationExits.resuming = forgetCancel;
calibrationExits.abandoning = holdAbandon;

/**
 * The register as a new page starts it, empty: the queued cancels dropped, the holds and their waiters let go (the
 * tests' page, which the panel's modules outlive). The panel never calls it.
 */
export function clearExits() {
  for (const entry of [...exits.values()]) for (const queued of [...entry.queued.values()]) { queued.dropped = true; queued.drop(); }
  exits.clear();
  for (const over of [...overs]) over.resolve();
  overs.clear();
}

/**
 * «Esci senza salvare» refused by Home Assistant (every command refused, the cancel too). The wizard
 * closes all the same and the cancel waits here, as `calCancelFailed` says: each time the connection returns (`ready`)
 * the session is read again and, still open and still this device's (`client_owner`), cancelled (`cancelSession`);
 * dropped once it went through, the session is over, or another device took it meanwhile (its session now: never
 * claimed back from here, and nothing said, the wizard being closed). Meanwhile Home Assistant hands the cover back by
 * itself (the session's inactivity lease). Kept in the session's entry of `exits`, once per connection.
 */
export function cancelWhenBack(hass, session, follow = null) {
  const id = session?.session_id;
  // The connection it waits on: the one given, or the panel's own when that is another one (`follow`, read now and at
  // `followConnection`).
  const current = follow?.();
  if (listens(current) && current.connection !== hass?.connection) hass = current;
  if (!id || !session.entry_id || !session.entity_id || !listens(hass)) return false;
  const entry = exitOf(session);
  if (entry.queued.has(hass.connection)) return false;
  const queued = { hass, follow, send, drop, dropped: false };
  let sending = false;
  function drop() {
    queued.hass.connection.removeEventListener?.("ready", send);
    if (entry.queued.get(queued.hass.connection) === queued) entry.queued.delete(queued.hass.connection);
    tidy(entry);
  }
  async function send() {
    if (sending || queued.dropped) return;
    sending = true;
    const { hass } = queued;
    try {
      const client_id = calibrationClient() || await checkedCalibrationClient();
      const live = (await hass.callWS({ type: "myhome/cover_profiles/read", entry_id: session.entry_id, entity_id: session.entity_id, client_id }))?.calibration;
      // A session being saved ends saved: nothing to cancel (Home Assistant refuses it).
      const open = live?.session_id === id && !["saving", "saved", "cancelled", "expired"].includes(live.phase) && (live.phase !== "interrupted" || live.recoverable);
      // Only a session this device still owns: the claim in `cancelSession` would otherwise take it from its new owner.
      // Never once the user has resumed it meanwhile (`forgetCancel`).
      // With the session's `control` as it was when queued: resumed or taken since (from any page), Home Assistant
      // refuses it (`calibration_owned`) and it is dropped.
      if (open && live.client_owner === true && !queued.dropped) await cancelSession(hass, live, () => !queued.dropped, session.control);
      drop();
    } catch (error) {
      // Refused for good (the session gone, or now guided by another device): nothing left to cancel from here.
      if (["calibration_expired", "calibration_owned"].includes(error?.code)) drop();
    } finally {
      sending = false;
    }
  }
  hass.connection.addEventListener("ready", send);
  entry.queued.set(hass.connection, queued);
  return true;
}

/**
 * Home Assistant's frontend keeps one connection for the page (it reconnects it, the same object), but should the panel
 * be given another one, the cancels still queued wait on that one from now on (`follow`), never on a connection gone.
 */
export function followConnection() {
  for (const entry of exits.values()) for (const queued of [...entry.queued.values()]) {
    const hass = queued.follow?.(), from = queued.hass.connection;
    if (!listens(hass) || hass.connection === from) continue;
    from.removeEventListener?.("ready", queued.send);
    entry.queued.delete(from);
    if (entry.queued.has(hass.connection)) { tidy(entry); continue; }
    queued.hass = hass;
    hass.connection.addEventListener("ready", queued.send);
    entry.queued.set(hass.connection, queued);
  }
}

/** The existing engine, with its DOM replaced by notifications to the wizard. */
class WizardSession extends CoverCalibration {
  constructor(listener) {
    super();
    this._listener = listener; this.error = null; this.notice = null;
    // A failed heartbeat is the connection, not a command: it is told apart by the extra object its call carries.
    this._beats = new WeakSet(); this.connection = null;
  }
  _render() { this._listener("view"); }
  _renderElapsed() { this._listener("tick"); }
  // The reading that was refused travels with the error, to name it beside the accepted range.
  _error(error, extra = {}) {
    if (this._beats.has(extra)) {
      // A heartbeat refused as `calibration_expired` may only mean that its token died with the socket (Safari
      // suspends the page, Home Assistant reconnects on a new one). It is not an end until Home Assistant says so.
      if (this._expired) { this._expired = false; this.onBeatExpired?.(); }
      this.connection = "interrupted"; this._listener("view"); return;
    }
    this.error = { ...(error || {}), code: error?.code, reading: extra.reading_cm ?? null, sequence: this._sentSequence ?? null }; this._listener("error");
  }
  _accept(state) {
    const claiming = this._claiming;
    // The refusal «the measurement state changed» for a command the session has moved past: the new view says it all.
    if (this.error?.code === "calibration_step" && this.error.sequence != null && state?.sequence !== this.error.sequence) this.error = null;
    // The last view stays readable after the engine closes on «saved».
    this.lastView = state;
    // When the view in use arrived, in this browser's clock: the seconds it gives count from then (`viewAt`). Set
    // before the view is drawn (`_accept` draws it), and back as it was if the view is refused (an older sequence).
    const viewAt = this.viewAt;
    this.viewAt = Date.now();
    super._accept(state);
    if (this._state !== state) this.viewAt = viewAt;
    this.onAccept?.(state);
    // Attached again (Home Assistant reconnected, or the page came back): the interruption is over.
    if (state.attached && !this._lost) this.connection = null;
    // A claim against a sequence that moved on only reads: the wizard says so.
    if (claiming && state.read_only) { this.notice = "calClaimStale"; this._listener("view"); }
  }
  _perform(action, extra) {
    // The sequence a command was sent against, to recognise a refusal the session has since moved past.
    // A preview of the profile's update asked again keeps a refusal in view until one is back (`previewShared`).
    if (action !== "heartbeat") { if (action !== "preview_save") this.error = null; this.notice = null; this._sentSequence = this._state?.sequence ?? null; return super._perform(action, extra); }
    const beat = {};
    this._beats.add(beat);
    return super._perform(action, beat);
  }
}

/**
 * A session the wizard starts says so (`origin: "wizard"` in its view), so a second tab opens it in the wizard's
 * reader view, guided «solo tempi» included; sessions started from Devices keep the maintainer's dialog. Only the
 * start message is marked: the maintainer's engine builds it, so the wizard hands it a Home Assistant that adds the field.
 * Marked in place, never copied: Home Assistant replays that same object after a reconnection, and the engine names
 * its session in it (`session_id`) so that the replay reads that session instead of starting another one.
 */
const START = "myhome/cover_calibration/start";
export function wizardHass(hass, extra = {}) {
  const bound = (target, key) => { const value = Reflect.get(target, key); return typeof value === "function" ? value.bind(target) : value; };
  const connection = new Proxy(hass.connection, { get: (target, key) => key === "subscribeMessage"
    ? (callback, message, ...rest) => target.subscribeMessage(callback, message?.type === START ? Object.assign(message, extra, { origin: "wizard" }) : message, ...rest)
    : bound(target, key) });
  return new Proxy(hass, { get: (target, key) => key === "connection" ? connection : bound(target, key) });
}

export const SAVE_TARGETS = ["profile_new", "profile_update", "cover_only"];
// Path B only: the cover follows a profile with its own travel, nothing measured is written.
const PREVIEW_TARGETS = [...SAVE_TARGETS, "follow_profile"];

export class LiveCalibrationGateway {
  constructor({ onChange }) {
    this.preview = false;
    this._onChange = onChange;
    this._engine = new WizardSession((kind) => this._onChange?.(kind));
    this._engine.onBeatExpired = () => this._verify();
    // An armed «Conferma presa di controllo» goes back when the owner shows another step.
    this._engine.onAccept = (state) => {
      if (this._armed && armKey(state) !== this._armed.key) this._disarm();
      // Back to a session it kept (`resume`): its owner present at once, as its next heartbeat would make it.
      // Only on its first view: a reader that takes control later gets the engine's own heartbeat.
      if (this._greet && state) {
        this._greet = false;
        if (state.owner && !state.read_only && state.recoverable) Promise.resolve().then(() => this._engine._perform("heartbeat"));
      }
      // A change of owner (this tab taking control, or losing it): what this tab published before is no longer the
      // session's screen, so the next `show` is sent even if it is the same.
      const owns = !!state?.owner && !state.read_only;
      if (owns !== this._owned) { this._owned = owns; this._shown = null; }
    };
  }

  /** «Conferma presa di controllo» armed: back to «Prendi il controllo» after CONFIRM_TAKE_MS, counting down. */
  _arm() {
    const engine = this._engine;
    this._disarm(false);
    engine._confirmTake = true;
    this._armed = { key: armKey(engine._state), until: Date.now() + CONFIRM_TAKE_MS };
    this._armTimer = setInterval(() => {
      if (!this._armed) return;
      if (Date.now() >= this._armed.until || engine._lost) this._disarm(); else this._onChange?.("view");
    }, 1000);
  }

  _disarm(notify = true) {
    clearInterval(this._armTimer); this._armTimer = null;
    const was = !!this._armed;
    this._armed = null;
    if (was && this._engine._confirmTake) { this._engine._confirmTake = false; if (notify) this._onChange?.("view"); }
  }

  /**
   * Is the session still there? A `resume` without claim reads it and sends nothing to the bus. Refused as expired: the
   * session really ended and the wizard says so; read: the same session is resumed under a new subscription; any other
   * failure (no connection yet): it stays "interrupted" until the next heartbeat or the page's return.
   */
  async _verify() {
    // The wizard gone (`quiet`): the session read stays as its exit found it, never read again.
    const engine = this._engine, state = engine._state;
    if (!state || this._verifying || !this._base || this._quiet) return;
    this._verifying = true;
    let alive = null;
    try {
      const unsubscribe = await this._base.hass.connection.subscribeMessage(() => {}, { type: "myhome/cover_calibration/resume",
        entry_id: state.entry_id, session_id: state.session_id, client_id: calibrationClient() });
      Promise.resolve(unsubscribe()).catch(() => {});
      alive = true;
    } catch (error) {
      alive = error?.code === "calibration_expired" ? false : null;
    } finally {
      this._verifying = false;
    }
    if (engine._state !== state || this._quiet) return;
    if (alive === false) { engine._expired = true; this._onChange?.("view"); }
    else if (alive) this.reconnect();
  }

  /** Ask Home Assistant at once (the page came back): a dead subscription shows up now, not at the next heartbeat. */
  ping() { if (this._engine._state && !this._engine._busy) this._engine._perform("heartbeat"); }

  get view() { return this._engine._state || null; }
  /** The last view received, kept after the session ended (the engine closes on «saved»). */
  get lastView() { return this._engine.lastView || null; }
  /** When the view in use arrived (`Date.now()`), for the seconds it gives (`expires_in_seconds`, `held_if_left_seconds`). */
  get viewAt() { return this._engine.viewAt ?? null; }
  get status() {
    const engine = this._engine;
    return { busy: !!engine._busy, lost: !!engine._lost, expired: !!engine._expired, error: engine.error, notice: engine.notice, connection: engine.connection,
      confirmLeft: this._armed && engine._confirmTake ? Math.max(1, Math.ceil((this._armed.until - Date.now()) / 1000)) : null,
      cancelPending: !!engine._cancelPending, confirmTake: !!engine._confirmTake, locked: !!engine._state && engine._locked(),
      starting: !!this._starting && !!engine._busy };
  }

  elapsed() {
    const elapsed = this._engine._elapsed;
    return elapsed ? elapsed.value + (performance.now() - elapsed.since) / 1000 : null;
  }

  /**
   * `mode` is "geometry" (fine-tuning with the tape, path A) or "guided" (the basic calibration). The guided start
   * says `mode: "guided"` and `slats` (true: the ascent takes the tap at the lift-off).
   */
  start({ host, hass, t, entity, revision, mode, slats, keepTimes = false, home = false, onSaved, onCancel, onAbandoned }) {
    // The fine-tuning with the tape on the times already saved (`keep_times`). The basic calibration's session closes
    // the cover itself first (`home`).
    this._base = { host, hass: this._watched(wizardHass(hass, mode === "guided" ? { mode: "guided", slats: !!slats, ...(home ? { home: true } : {}) } : keepTimes ? { keep_times: true } : {})), t, entity, revision, onSaved, onCancel, onAbandoned };
    this._greet = false;
    this._cancelAnswer = null;
    return this._engine.open({ ...this._base, mode, ...(mode === "geometry" ? { slats } : {}) });
  }

  /**
   * Reads the session: never a claim, never a command to the bus. Its owner (this tab, back to a session it kept) is
   * present again at once: a heartbeat as soon as its first view as owner arrives, not 15 s later.
   */
  resume({ host, hass, t, entity, revision, session, onSaved, onCancel }) {
    // Resumed from here: a cancel still queued for this session is dropped first (the engine's `open`).
    this._base = { host, hass: this._watched(hass), t, entity, revision, onSaved, onCancel };
    this._greet = true;
    this._cancelAnswer = null;
    return this._engine.open({ ...this._base, resume: session });
  }

  /**
   * The Home Assistant the engine talks through, telling the gateway whether each cancel it sends was confirmed
   * (`cancelConfirmed`): an exit's cancel still answers after the wizard has gone (another page of Home Assistant).
   */
  _watched(hass) {
    return new Proxy(hass, { get: (target, key) => {
      if (key !== "callWS") { const value = Reflect.get(target, key); return typeof value === "function" ? value.bind(target) : value; }
      return (message, ...rest) => {
        const sent = target.callWS(message, ...rest);
        if (message?.type === ACTION && message.action === "cancel") {
          this._cancelSettled = null;
          this._cancelRefusal = null;
          this._cancelAnswer = Promise.resolve(sent).then(() => (this._cancelSettled = true),
            (error) => { this._cancelRefusal = error?.code ?? null; return (this._cancelSettled = false); });
        }
        return sent;
      };
    } });
  }

  /** Whether Home Assistant confirmed the last cancel sent for this session (false when none was, refused or lost). */
  cancelConfirmed() { return this._cancelAnswer ?? Promise.resolve(false); }

  /** The same, known now: true once confirmed, false once refused or lost, null while none was answered. */
  cancelAnswered() { return this._cancelAnswer ? this._cancelSettled ?? null : null; }

  /**
   * The last cancel refused because the session was already being saved (Home Assistant's `calibration_step` while
   * its phase is «saving»): it ends saved, there is nothing left to cancel (never queued for the connection's return).
   */
  cancelSaving() { return this._cancelRefusal === "calibration_step" && ["saving", "saved"].includes(this._engine?.lastView?.phase); }

  reconnect() { return this._engine.open({ ...this._base, claim: false, resume: this._engine._state }); }

  /** While the owner is present the first call only asks for confirmation, as in the profile dialog. */
  claim() {
    const engine = this._engine;
    if (engine._state?.owner_present === true && !engine._confirmTake) {
      this._arm();
      this._onChange?.("view");
      return Promise.resolve();
    }
    this._disarm(false);
    // Taken again from here: a cancel still queued for this session is dropped first (the engine's `open`).
    return engine.open({ ...this._base, claim: true, resume: engine._state });
  }

  act(action, extra = {}) {
    // A start just sent shows Stop at once, before the session's answer (cleared with the answer or the refusal).
    const starting = STARTS.includes(action);
    if (starting) this._starting = true;
    const sent = this._engine._perform(action, extra);
    if (starting) this._onChange?.("view");
    return Promise.resolve(sent).finally(() => { if (starting && this._starting) { this._starting = false; this._onChange?.("view"); } });
  }

  /**
   * Publish this tab's screen to the session's readers (Home Assistant's `show`): outside the engine's queue of
   * verbs (no busy state, nothing held back), only while this tab owns the session, and never twice the same.
   */
  show(screen) {
    const engine = this._engine, state = engine._state, text = JSON.stringify(screen);
    if (!state || state.read_only || !state.owner || !state.recoverable || text === this._shown) return Promise.resolve();
    this._shown = text;
    return engine._context.hass.callWS({ type: "myhome/cover_calibration/action", entry_id: state.entry_id, session_id: state.session_id,
      ...(state.attachment ? { attachment: state.attachment } : {}), action: "show", screen }).catch(() => { this._shown = null; });
  }
  /** Forget a refusal once the session has moved to another phase: its values belonged to that phase. */
  clearError() { this._engine.error = null; }
  stop() { return this._engine._perform("stop"); }
  /** An exit's cancel, carrying the session's `control` as this tab knows it now (Home Assistant: `stale`). */
  cancel() { return this._engine._cancel(this._engine._generation, this._engine._state?.control ?? null); }

  /**
   * The cancel of a wizard already gone (the panel left for another page of Home Assistant): sent as the engine sends
   * it, straight to Home Assistant (the engine answers only a view still on the page). A promise of whether Home
   * Assistant confirmed it (or nothing was left to cancel); false when refused or lost.
   */
  cancelAway() {
    const state = this._engine._state;
    if (!state || state.read_only || ["saved", "cancelled"].includes(state.phase)) return Promise.resolve(true);
    return Promise.resolve(this._base.hass.callWS({ type: ACTION, entry_id: state.entry_id, session_id: state.session_id,
      ...(state.attachment ? { attachment: state.attachment } : {}), action: "cancel",
      ...(Number.isInteger(state.control) ? { control: state.control } : {}) })).then(() => true, () => false);
  }

  /**
   * Cancel the session for good, also from a tab that only reads it (a Stop sent from another tab or device
   * leaves the session interrupted, owned by a tab that may be gone): control is taken first, without the question of
   * Take control, then Cancel is sent. A claim that does not take leaves the error `calibration_owned`.
   */
  async abort() {
    const engine = this._engine, state = engine._state;
    if (state?.read_only && state.recoverable) {
      engine._confirmTake = false;
      await engine.open({ ...this._base, claim: true, resume: state });
      for (let i = 0; i < 40 && engine._state?.read_only; i++) await pause(50);
      if (!engine._state || engine._state.read_only) {
        engine.error = { code: "calibration_owned" };
        this._onChange?.("error");
        return;
      }
    }
    return this.cancel();
  }

  supports(target) {
    const modes = this.view?.save_modes || [];
    // «Aggiorna il profilo» is Home Assistant's `shared`, for the timing session and the tape alike.
    return target === "profile_new" ? modes.includes("new") : target === "cover_only" ? modes.includes("cover")
      : target === "profile_update" ? modes.includes("shared") : false;
  }

  /**
   * What updating the profile followed would do (`preview_save` with `save_mode: "shared"`): the profile
   * before and after and every cover that follows it, with the confirmation Save then carries. Null when refused (or
   * not sent): never the preview of an earlier answer. A refusal said before stays until a preview is back.
   */
  async previewShared() {
    this.savePreview = null;
    const engine = this._engine, before = engine.lastView;
    await engine._perform("preview_save", { save_mode: "shared" });
    const after = engine.lastView;
    this.savePreview = after !== before ? after?.save_preview ?? null : null;
    if (this.savePreview) engine.error = null;
    return this.savePreview;
  }

  /** The unified Save of the screens, mapped on the `save_mode`s: new, cover, shared (with its preview's confirmation). */
  save({ target, name }) {
    if (!this.supports(target)) return Promise.resolve();
    if (target === "profile_update") return this._engine._perform("save", { save_mode: "shared", confirmation: this.savePreview?.confirmation });
    return this._engine._perform("save", target === "profile_new" ? { save_mode: "new", name } : { save_mode: "cover" });
  }

  /**
   * The wizard has gone and no longer reads (another page of Home Assistant): its heartbeats stop at once, and the
   * session read is never read again (`_verify`). The connection stays only for the answers still awaited (its Stop,
   * its cancel), until `close`.
   */
  quiet() {
    this._quiet = true;
    this._greet = false;
    clearInterval(this._engine._heartbeat);
    this._engine._heartbeat = null;
  }

  /**
   * `leave: false`: only stops reading (no `detach`). `keep`: this tab's own session left to resume it later: the
   * `detach` with `keep`, which Home Assistant never takes as an end (moved or not): the owner absent at once, the
   * session held at most `ABSENT_LEASE_SECONDS` (600 s) unless resumed; a session this tab only reads, or one over,
   * stops being read with nothing sent. `cancel`: the session ended instead (an owner's; a reader only stops reading).
   * With `keep` the subscription ends only once Home Assistant has answered that `detach` (or `limit` ms have passed):
   * ended first, it would take this tab's attachment away and the `detach` would no longer find it.
   */
  close({ leave = true, cancel = false, keep = false, limit = KEEP_ANSWER_MS } = {}) {
    this._disarm(false);
    this._greet = false;
    const engine = this._engine, state = engine._state, hass = engine._context?.hass;
    const keeping = keep && !cancel && state?.recoverable && state.owner && !state.read_only && !["saved", "cancelled"].includes(state.phase);
    // A cancel carries the session's `control` as this tab knows it (`cancel`).
    if (!keeping) return engine.dispose({ leave: keep ? false : leave, cancel, control: cancel ? state?.control ?? null : null });
    const kept = Promise.resolve(hass?.callWS({ type: ACTION, entry_id: state.entry_id, session_id: state.session_id,
      ...(state.attachment ? { attachment: state.attachment } : {}), action: "detach", keep: true })).catch(() => {});
    // The engine lets everything else go now; its subscription waits for that answer.
    const unsubscribe = engine._unsubscribe;
    engine._unsubscribe = null;
    const done = engine.dispose({ leave: false });
    let timer;
    const limited = new Promise((resolve) => { timer = setTimeout(resolve, limit); });
    return Promise.race([kept, limited]).finally(() => clearTimeout(timer))
      .then(() => unsubscribe?.()).catch(() => {}).then(() => done).then(() => {});
  }
}

/** Half-up to the whole centimetre: 4.5 cm is 5 cm (the threshold of the check is on the integer). */
export const roundHalfUp = (value) => Math.floor(Math.abs(value) + 0.5);
export const CHECK_THRESHOLD_CM = 4;

/**
 * A rough height model for the preview only: the slat phase lifts nothing, then the edge moves
 * in proportion to time. The real fit belongs to the backend; these numbers only fill the
 * screens so they can be tried.
 */
export function previewHeight(values, direction, fraction) {
  const travel = values.travel_cm || 0;
  if (direction === "up") {
    const total = values.opening_time || 1, slat = values.slat_time_s || 0;
    return travel * Math.min(1, Math.max(0, (fraction * total - slat) / Math.max(total - slat, 0.1)));
  }
  return travel * Math.min(1, Math.max(0, 1 - fraction));
}

const READINGS = [
  { step: "quarter_open", direction: "up", fraction: 0.25, back: "down" },
  { step: "three_quarter_open", direction: "up", fraction: 0.75, back: "down" },
  { step: "quarter_close", direction: "down", fraction: 0.25, back: "up" },
  { step: "three_quarter_close", direction: "down", fraction: 0.75, back: "up" },
];
const CHECK = { step: "check", direction: "down", fraction: 0.4, back: "up" };

/**
 * Simulated sessions with the shape the backend will publish: `phase`, `step`,
 * `stages`, `expected_cm`, `readings`, `check`, `values`. Plans: "refine" (fine-tuning after a
 * calibration, path A and C), "rolls" (path C, tape readings only) and "profile" (path B).
 */
export class PreviewCalibrationGateway {
  constructor({ onChange, plan, values, stageMs = 1500 }) {
    this.preview = true;
    this._onChange = onChange;
    this._plan = plan;
    this._stageMs = stageMs;
    this._timers = new Set();
    this._view = null;
    this._seed = { ...values };
    this._error = null;
  }

  get view() { return this._view; }
  get status() { return { busy: false, lost: false, expired: false, error: this._error, notice: null, cancelPending: false, confirmTake: false, locked: false }; }
  elapsed() { return null; }
  supports(target) { return PREVIEW_TARGETS.includes(target); }
  reconnect() { return Promise.resolve(); }
  claim() { return Promise.resolve(); }
  clearError() { this._error = null; }

  start() {
    const base = { preview: true, path: this._plan, owner: true, read_only: false, recoverable: false, sequence: 0,
      values: { ...this._seed }, travel_cm: this._seed.travel_cm ?? null, readings: {}, check: null, reason: null };
    this._readings = this._plan === "profile" ? [] : READINGS;
    this._view = base;
    // Path B with the cover's travel already saved: no travel measurement, only the check at half travel.
    if (this._plan === "profile" && this._seed.skip_travel && this._seed.travel_cm > 0) this._position({ step: "check", stages: this._stages(CHECK) }, "check");
    else if (this._plan === "profile") this._position({ step: "open_full", stages: [{ key: "open_full", seconds: this._seed.opening_time }] }, "travel");
    else this._next(0);
    return Promise.resolve();
  }

  resume() { return this.start(); }

  _emit(patch) {
    this._view = { ...this._view, ...patch, sequence: this._view.sequence + 1 };
    this._onChange?.("view");
  }

  _clear() { for (const timer of this._timers) clearTimeout(timer); this._timers.clear(); }

  _later(callback) {
    const timer = setTimeout(() => { this._timers.delete(timer); callback(); }, this._stageMs);
    this._timers.add(timer);
  }

  /** A positioning in one or two stages, then the reading of `step`. */
  _position({ step, stages }, reading) {
    this._clear();
    this._pendingReading = reading;
    this._emit({ phase: "positioning", step, stages, stage_index: 0, expected_cm: null, check_result: null });
    const advance = (index) => {
      if (index < stages.length - 1) { this._emit({ stage_index: index + 1 }); this._later(() => advance(index + 1)); return; }
      this._emit({ phase: "reading", step: reading, stages: [], stage_index: null, expected_cm: this._expected(reading) });
    };
    this._later(() => advance(0));
  }

  _reading(step) { return [...READINGS, CHECK].find((item) => item.step === step); }

  _expected(step) {
    const values = this._view.values, travel = this._view.travel_cm;
    if (step === "travel") return null;
    if (this._plan === "profile" && step === "check") return travel / 2;
    const reading = this._reading(step);
    return reading ? previewHeight({ ...values, travel_cm: travel }, reading.direction, reading.fraction) : null;
  }

  _stages(reading) {
    const values = this._view.values;
    if (this._plan === "profile") return [{ key: "bottom", seconds: values.closing_time }, { key: "half_travel", seconds: values.opening_time / 2 }];
    const back = reading.back === "down" ? { key: "back_down", seconds: values.closing_time } : { key: "back_up", seconds: values.opening_time };
    const time = reading.direction === "up" ? values.opening_time : values.closing_time;
    return [back, { key: reading.step, seconds: time * reading.fraction }];
  }

  _next(index) {
    const reading = index < this._readings.length ? this._readings[index] : CHECK;
    this._index = index;
    this._position({ step: reading.step, stages: this._stages(reading) }, reading.step);
  }

  _checkResult(measured) {
    const expected = this._view.expected_cm;
    const gap = roundHalfUp(measured - expected);
    const seconds = this._plan === "profile" ? null : this._view.values.closing_time * CHECK.fraction;
    return { target_cm: expected, predicted_cm: expected, measured_cm: measured, gap_cm: gap, threshold_cm: CHECK_THRESHOLD_CM,
      check_seconds: seconds, passed: gap <= CHECK_THRESHOLD_CM };
  }

  act(action, extra = {}) {
    const view = this._view;
    this._error = null;
    if (!view) return Promise.resolve();
    // Nothing moves in a preview, so its positioning can be passed at once («Continua»).
    if (action === "skip" && view.phase === "positioning") {
      this._clear();
      this._emit({ phase: "reading", step: this._pendingReading, stages: [], stage_index: null, expected_cm: this._expected(this._pendingReading) });
      return Promise.resolve();
    }
    if (action === "reading" && view.phase === "reading") {
      const value = Number(extra.reading_cm);
      const limit = view.step === "travel" ? 500 : (view.travel_cm || 500) + 50;
      if (!Number.isFinite(value) || value < (view.step === "travel" ? 20 : 0) || value > limit) {
        this._error = { code: "invalid_reading" };
        this._onChange?.("error");
        return Promise.resolve();
      }
      if (view.step === "travel") {
        this._emit({ travel_cm: value, readings: { ...view.readings, travel: value } });
        this._position({ step: "check", stages: this._stages(CHECK) }, "check");
      } else if (view.step === "check") {
        this._emit({ phase: "check_result", readings: { ...view.readings, check: value }, check: this._checkResult(value) });
      } else {
        this._emit({ readings: { ...view.readings, [view.step]: value } });
        this._next(this._index + 1);
      }
    } else if (action === "repeat" && view.phase === "reading") {
      if (view.step === "travel") this._position({ step: "open_full", stages: [{ key: "open_full", seconds: view.values.opening_time }] }, "travel");
      else if (view.step === "check") this._position({ step: "check", stages: this._stages(CHECK) }, "check");
      else this._next(this._index);
    } else if (action === "repeat_check" && view.phase === "check_result") {
      this._position({ step: "check", stages: this._stages(CHECK) }, "check");
    } else if (action === "redo_readings" && view.phase === "check_result" && this._plan !== "profile") {
      this._emit({ readings: {}, check: null });
      this._next(0);
    } else if (["accept", "continue_anyway"].includes(action) && view.phase === "check_result") {
      this._emit({ phase: "review" });
    } else if (action === "stop") {
      this._clear();
      if (view.phase === "positioning") this._emit({ phase: "interrupted", reason: "stopped" });
    } else if (action === "cancel") {
      this._clear();
      this._emit({ phase: "cancelled", reason: "cancelled" });
    }
    return Promise.resolve();
  }

  stop() { return this.act("stop"); }
  cancel() { return this.act("cancel"); }
  abort() { return this.cancel(); }
  show() { return Promise.resolve(); }

  save({ target, name }) {
    if (this._view?.phase !== "review" || !this.supports(target)) return Promise.resolve();
    this._emit({ phase: "saved", saved: { target, name: name ?? null } });
    return Promise.resolve();
  }

  close() { this._clear(); this._view = null; return Promise.resolve(); }
}
