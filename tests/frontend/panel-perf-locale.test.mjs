import assert from "node:assert/strict";
import { after, afterEach, test } from "node:test";
import { JSDOM } from "jsdom";

import { entityAvailability } from "../../custom_components/myhome/frontend/panel/panel-model.js";
import { CoverCalibration } from "../../custom_components/myhome/frontend/panel/panel-cover-calibration.js";
import { translations } from "../../custom_components/myhome/frontend/panel/panel-translations.js";

const dom = new JSDOM("<!doctype html><body></body>", { pretendToBeVisual: true });
const { document } = dom.window;
const instances = [];
const tick = () => new Promise((resolve) => setImmediate(resolve));

afterEach(() => {
  for (const controller of instances.splice(0)) controller.dispose();
  document.body.replaceChildren();
});
after(() => dom.window.close());

test("entityAvailability avoids iterating or allocating state keys when entity state is present", (t) => {
  const objectKeys = t.mock.method(Object, "keys");
  let ownKeysCalls = 0;
  const rawStates = {
    "light.living": { state: "on", attributes: {} },
    "light.down": { state: "unavailable", attributes: { restored: true } },
    "sun.sun": { state: "above_horizon", attributes: {} },
  };
  const trackedStates = new Proxy(rawStates, {
    ownKeys(target) {
      ownKeysCalls += 1;
      return Reflect.ownKeys(target);
    },
  });

  assert.deepEqual(
    entityAvailability({ entity_id: "light.living" }, { states: trackedStates }),
    { restored: false, unavailable: false },
  );
  assert.deepEqual(
    entityAvailability({ entity_id: "light.down" }, { states: trackedStates }),
    { restored: true, unavailable: true },
  );
  assert.deepEqual(
    entityAvailability({ entity_id: "light.disabled", disabled_by: "user" }, { states: trackedStates }),
    { restored: false, unavailable: false },
  );
  assert.equal(ownKeysCalls, 0, "state lookup must never enumerate hass.states keys when state exists");
  assert.equal(objectKeys.mock.callCount(), 0, "entityAvailability must never call Object.keys()");
});

test("entityAvailability handles missing state with O(1) own-property check without Object.keys()", (t) => {
  const objectKeys = t.mock.method(Object, "keys");

  // available === false short-circuits without even enumerating states.
  let ownKeysCalls = 0;
  const guardedStates = new Proxy({ "sun.sun": { state: "above_horizon", attributes: {} } }, {
    ownKeys(target) {
      ownKeysCalls += 1;
      return Reflect.ownKeys(target);
    },
  });
  assert.deepEqual(
    entityAvailability({ entity_id: "light.missing", available: false, restored: true }, { states: guardedStates }),
    { restored: true, unavailable: true },
  );
  assert.equal(ownKeysCalls, 0, "entity.available === false should short-circuit before scanning states");

  // Empty, missing, or prototype-only states objects mean HA states haven't loaded yet -> unavailable: false.
  assert.deepEqual(entityAvailability({ entity_id: "light.missing", available: true }, {}), { restored: false, unavailable: false });
  assert.deepEqual(entityAvailability({ entity_id: "light.missing", available: true }, { states: null }), { restored: false, unavailable: false });
  assert.deepEqual(entityAvailability({ entity_id: "light.missing", available: true }, { states: {} }), { restored: false, unavailable: false });
  const protoOnly = Object.create({ "sun.sun": { state: "above_horizon", attributes: {} } });
  assert.deepEqual(entityAvailability({ entity_id: "light.missing", available: true }, { states: protoOnly }), { restored: false, unavailable: false });

  // Populated states without this entity -> unavailable: true, still without Object.keys().
  assert.deepEqual(
    entityAvailability({ entity_id: "light.missing", available: true }, { states: { "sun.sun": { state: "above_horizon", attributes: {} } } }),
    { restored: false, unavailable: true },
  );
  assert.equal(objectKeys.mock.callCount(), 0, "hasAnyState must not allocate via Object.keys()");
});

test("CoverCalibration normalizes underscore locales when formatting paused calibration expiry time", async (t) => {
  const fixedNow = new Date(2026, 9, 1, 12, 0, 0);
  const sameDayExpiry = new Date(fixedNow.getTime() + 10 * 60 * 1000).toISOString();
  const nextDayExpiry = new Date(fixedNow.getTime() + 26 * 60 * 60 * 1000).toISOString();
  t.mock.timers.enable({ apis: ["Date"], now: fixedNow });

  const openPaused = async (language, idleExpiresAt) => {
    const host = document.createElement("div");
    document.body.append(host);
    const controller = new CoverCalibration();
    instances.push(controller);
    const langKey = String(language || "en").toLowerCase().startsWith("it") ? "it" : "en";
    const translate = (key) => translations[langKey][key] || translations.en[key] || key;
    const session = {
      entry_id: "one",
      entity_id: "cover.bedroom",
      session_id: `paused-${language}-${idleExpiresAt}`,
      mode: "automatic",
      phase: "paused",
      reason: "owner_absent",
      sequence: 7,
      run_index: 2,
      values: { closing_time: 46 },
      recoverable: true,
      attached: true,
      attachment: "owner",
      owner: true,
      read_only: false,
      owner_present: false,
      paused_at: fixedNow.toISOString(),
      idle_expires_at: idleExpiresAt,
      next_step: { step: "opening", run_index: 2, entity_id: "cover.bedroom" },
    };
    const hass = {
      language,
      connection: {
        subscribeMessage: async (callback) => {
          callback(session);
          return () => {};
        },
      },
      callWS: async () => session,
    };
    await controller.open({
      host,
      hass,
      entity: { entry_id: "one", entity_id: "cover.bedroom" },
      revision: 1,
      mode: "automatic",
      resume: session,
      t: translate,
      onSaved: () => {},
      onCancel: () => {},
    });
    await tick();
    return host.querySelector("#cal-paused").textContent;
  };

  for (const [rawLocale, canonical] of [["it_IT", "it-IT"], ["en_US", "en-US"], ["it_IT.UTF-8", "it-IT"], ["invalid_locale_!!!", "en"]]) {
    const expectedToday = new Intl.DateTimeFormat(canonical, { timeStyle: "short" }).format(new Date(sameDayExpiry));
    const todayText = await openPaused(rawLocale, sameDayExpiry);
    assert.ok(todayText.includes(expectedToday), `${rawLocale} (today): expected "${expectedToday}" in "${todayText}"`);
    assert.equal(todayText.includes("—"), false, `${rawLocale} (today) must not fall back to "—"`);

    const expectedNextDay = new Intl.DateTimeFormat(canonical, { dateStyle: "short", timeStyle: "short" }).format(new Date(nextDayExpiry));
    const nextDayText = await openPaused(rawLocale, nextDayExpiry);
    assert.ok(nextDayText.includes(expectedNextDay), `${rawLocale} (next day): expected "${expectedNextDay}" in "${nextDayText}"`);
    assert.equal(nextDayText.includes("—"), false, `${rawLocale} (next day) must not fall back to "—"`);
  }

  // Invalid date still degrades cleanly to "—".
  const invalidDateText = await openPaused("en_US", "not-a-timestamp");
  assert.ok(invalidDateText.includes("—"), `invalid timestamp should fall back to "—", got "${invalidDateText}"`);
});
