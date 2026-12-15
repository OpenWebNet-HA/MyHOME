/**
 * Regression tests for panel resource teardown and compatibility card registration.
 */
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { after, afterEach, test } from "node:test";
import { JSDOM } from "jsdom";

const dom = new JSDOM("<!doctype html><html><body></body></html>", {
  url: "http://localhost/myhome",
  pretendToBeVisual: true,
  runScripts: "outside-only",
});
for (const key of ["window", "document", "HTMLElement", "customElements", "CustomEvent", "Event", "history"]) {
  globalThis[key] = key === "window" ? dom.window : dom.window[key];
}
dom.window.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
dom.window.HTMLDialogElement.prototype.close = function () { this.open = false; };

const { CalibrationTab } = await import("../../custom_components/myhome/frontend/panel/panel-calibration-tab.js");
const { CARD_VERSION } = await import("../../custom_components/myhome/frontend/panel/panel-bus-monitor-view.js");

const tick = async (turns = 4) => {
  for (let i = 0; i < turns; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
};

afterEach(async () => {
  document.body.replaceChildren();
  await tick(4);
  window.localStorage.clear();
  window.history.replaceState(null, "", "/myhome");
});
after(() => dom.window.close());

test("CalibrationTab unbinds followKeyboard visualViewport listeners on host swap and clear()", async () => {
  const listeners = { resize: new Set(), scroll: new Set() };
  let removed = 0;
  const fakeViewport = {
    height: 600,
    offsetTop: 0,
    addEventListener(type, fn) { listeners[type]?.add(fn); },
    removeEventListener(type, fn) {
      if (listeners[type]?.delete(fn)) removed += 1;
    },
  };
  const prevDescriptor = Object.getOwnPropertyDescriptor(window, "visualViewport");
  Object.defineProperty(window, "visualViewport", { configurable: true, writable: true, value: fakeViewport });
  try {
    const tab = new CalibrationTab();
    const hass = {
      language: "en",
      connected: true,
      states: {},
      connection: { subscribeMessage: async () => () => {} },
      callWS: async () => ({
        entry_id: "one",
        revision: 1,
        capabilities: { profile_management: true, profile_assignment: true },
        profiles: [],
        covers: [],
      }),
    };
    const makeContext = (host) => ({
      host,
      hass,
      gateways: [{ entry_id: "one", title: "Casa", connected: true }],
      entities: [],
      areas: [],
      filters: { query: "", area: "" },
      t: (key) => key,
      setBeforeLeave() {},
    });

    const hostA = document.createElement("section");
    const hostB = document.createElement("section");
    document.body.append(hostA, hostB);

    tab.show(makeContext(hostA));
    // _watchWindow registers 1 resize listener; followKeyboard registers 1 resize + 1 scroll listener.
    assert.equal(listeners.resize.size, 2);
    assert.equal(listeners.scroll.size, 1);

    // Re-showing with the same host does not duplicate listeners.
    tab.show(makeContext(hostA));
    assert.equal(listeners.resize.size, 2);
    assert.equal(listeners.scroll.size, 1);
    assert.equal(removed, 0);

    // Rebuilding the shell with a new host (without clear()) tears down the old host's listeners first.
    tab.show(makeContext(hostB));
    assert.equal(listeners.resize.size, 2);
    assert.equal(listeners.scroll.size, 1);
    assert.equal(removed, 2);

    // Clearing the tab removes all active visualViewport listeners (both _watchWindow and followKeyboard).
    tab.clear();
    assert.equal(listeners.resize.size, 0);
    assert.equal(listeners.scroll.size, 0);
    assert.equal(removed, 5);

    // Re-showing after clear() rebinds cleanly and clears cleanly again.
    tab.show(makeContext(hostB));
    assert.equal(listeners.resize.size, 2);
    assert.equal(listeners.scroll.size, 1);
    tab.clear();
    assert.equal(listeners.resize.size, 0);
    assert.equal(listeners.scroll.size, 0);
  } finally {
    if (prevDescriptor) Object.defineProperty(window, "visualViewport", prevDescriptor);
    else delete window.visualViewport;
  }
});

test("CoverCalibration only tracks open views for late identity yield and cleans up on close()", async () => {
  class MockChannel {
    static open = new Set();
    static delay = new Map();
    constructor(name) {
      this.name = name;
      this.onmessage = null;
      MockChannel.open.add(this);
    }
    postMessage(data) {
      const wait = MockChannel.delay.get(this) || 0;
      for (const peer of [...MockChannel.open]) {
        if (peer === this || peer.name !== this.name) continue;
        setTimeout(() => peer.onmessage?.({ data: structuredClone(data) }), wait);
      }
    }
    close() { MockChannel.open.delete(this); }
  }

  const makeStorage = (initial) => {
    const values = new Map(initial ? [["myhome-calibration-client", initial]] : []);
    return {
      values,
      getItem: (k) => (values.has(k) ? values.get(k) : null),
      setItem: (k, v) => { values.set(k, String(v)); },
    };
  };
  const withStorage = async (storage, fn) => {
    const prev = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, writable: true, value: storage });
    try { return await fn(); } finally {
      if (prev) Object.defineProperty(globalThis, "sessionStorage", prev);
      else delete globalThis.sessionStorage;
    }
  };
  const loadTabModule = (tag) => import(
    new URL(`../../custom_components/myhome/frontend/panel/panel-cover-calibration.js?hygiene=${tag}`, import.meta.url).href
  );

  const prevBC = Object.getOwnPropertyDescriptor(globalThis, "BroadcastChannel");
  Object.defineProperty(globalThis, "BroadcastChannel", { configurable: true, writable: true, value: MockChannel });
  const created = [];
  try {
    const original = await loadTabModule(`orig-${Date.now()}`);
    const origStorage = makeStorage();
    const before = new Set(MockChannel.open);
    const sharedId = await withStorage(origStorage, () => original.calibrationClient());
    const origChannel = [...MockChannel.open].find((ch) => !before.has(ch));
    MockChannel.delay.set(origChannel, original.CLIENT_CHECK_MS + 100);

    const copy = await loadTabModule(`copy-${Date.now()}`);
    const copyStorage = makeStorage(sharedId);

    await withStorage(copyStorage, async () => {
      const makeHass = () => {
        let emit;
        return {
          emit: (s) => emit(s),
          hass: {
            language: "en",
            connection: {
              subscribeMessage: async (cb) => {
                emit = cb;
                cb({
                  entry_id: "one",
                  entity_id: "cover.cucina",
                  session_id: "s-1",
                  sequence: 1,
                  revision: 1,
                  mode: "guided",
                  run_index: 0,
                  phase: "confirm_closed",
                  reason: null,
                  values: {},
                  elapsed: null,
                  stop_requested: false,
                  recoverable: true,
                  attached: true,
                  attachment: "owner",
                  owner: true,
                  read_only: false,
                });
                return () => {};
              },
            },
            callWS: async () => ({}),
          },
        };
      };
      const openView = async (controller) => {
        const host = document.createElement("div");
        document.body.append(host);
        const { hass } = makeHass();
        await controller.open({
          host,
          hass,
          entity: { entry_id: "one", entity_id: "cover.cucina" },
          revision: 1,
          mode: "guided",
          t: (k) => k,
          onSaved() {},
          onCancel() {},
        });
      };

      const counts = { unopened: 0, closed: 0, active: 0, reopened: 0 };
      const spy = (controller, key) => {
        const orig = controller._reidentify.bind(controller);
        controller._reidentify = () => {
          counts[key] += 1;
          return orig();
        };
      };

      const unopened = new copy.CoverCalibration();
      spy(unopened, "unopened");

      const closed = new copy.CoverCalibration();
      created.push(closed);
      await openView(closed);
      closed.close();
      spy(closed, "closed");

      const active = new copy.CoverCalibration();
      created.push(active);
      await openView(active);
      spy(active, "active");

      const reopened = new copy.CoverCalibration();
      created.push(reopened);
      await openView(reopened);
      reopened.close();
      await openView(reopened);
      spy(reopened, "reopened");

      // Wait for the delayed original tab answer to trigger yieldLate().
      await new Promise((resolve) => setTimeout(resolve, 250));

      assert.equal(counts.unopened, 0, "constructed-but-unopened view must not be tracked in module registry");
      assert.equal(counts.closed, 0, "closed view must be removed from registry without requiring dispose()");
      assert.equal(counts.active, 1, "active open view reidentifies once");
      assert.equal(counts.reopened, 1, "reopened view re-registers and reidentifies once");
    });
  } finally {
    for (const c of created) c.close();
    for (const ch of [...MockChannel.open]) ch.close();
    MockChannel.delay.clear();
    if (prevBC) Object.defineProperty(globalThis, "BroadcastChannel", prevBC);
    else delete globalThis.BroadcastChannel;
  }
});

test("myhome-bus-card.js registers myhome-bus-card on scoped window.customElements and logs CARD_VERSION", async () => {
  const coreUrl = new URL("../../custom_components/myhome/frontend/panel/panel-bus-monitor-view.js", import.meta.url).href;
  const source = await readFile(new URL("../../custom_components/myhome/frontend/myhome-bus-card.js", import.meta.url), "utf8");

  const globalDefines = [];
  const scopedRegistry = new Map();
  const scopedDefines = [];
  const fakeGlobalCE = {
    get: () => undefined,
    define(name) { globalDefines.push(name); },
  };
  const fakeScopedCE = {
    get: (name) => scopedRegistry.get(name),
    define(name, cls) {
      scopedDefines.push(name);
      scopedRegistry.set(name, cls);
    },
  };

  const prevGlobalCE = Object.getOwnPropertyDescriptor(globalThis, "customElements");
  const prevWinCE = Object.getOwnPropertyDescriptor(window, "customElements");
  const prevInfo = console.info;
  const prevSetInterval = window.setInterval;
  const prevSetTimeout = window.setTimeout;
  const infos = [];
  const timers = [];

  Object.defineProperty(globalThis, "customElements", { configurable: true, writable: true, value: fakeGlobalCE });
  Object.defineProperty(window, "customElements", { configurable: true, writable: true, value: fakeScopedCE });
  console.info = (...args) => { infos.push(args.join(" ")); };
  window.setInterval = (fn, ms) => { const id = prevSetInterval(fn, ms); timers.push(() => window.clearInterval(id)); return id; };
  window.setTimeout = (fn, ms) => { const id = prevSetTimeout(fn, ms); timers.push(() => window.clearTimeout(id)); return id; };
  try {
    await import(`data:text/javascript,${encodeURIComponent(
      source.replace("/myhome_static/panel/panel-bus-monitor-view.js", coreUrl),
    )}`);
    assert.deepEqual(globalDefines, [], "must never call bare global customElements.define()");
    assert.deepEqual(scopedDefines, ["myhome-openwebnet-bus-monitor", "myhome-bus-card"]);
    assert.ok(scopedRegistry.has("myhome-bus-card"));
    assert.ok(
      infos.some((line) => line.includes(`compatibility ${CARD_VERSION}`)),
      `expected compatibility ${CARD_VERSION} in console.info, got: ${JSON.stringify(infos)}`,
    );
    assert.equal(infos.some((line) => line.includes("0.34.0")), false);
  } finally {
    for (const stop of timers) stop();
    window.setInterval = prevSetInterval;
    window.setTimeout = prevSetTimeout;
    console.info = prevInfo;
    if (prevWinCE) Object.defineProperty(window, "customElements", prevWinCE);
    if (prevGlobalCE) Object.defineProperty(globalThis, "customElements", prevGlobalCE);
  }
});
