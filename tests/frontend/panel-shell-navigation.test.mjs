import assert from "node:assert/strict";
import { after, afterEach, test } from "node:test";
import { JSDOM } from "jsdom";

import {
  WHO_GATEWAY,
  WHO_UNKNOWN,
  compareWho,
  entityAvailability,
  groupByWho,
  isGatewayItem,
  whoKey,
} from "../../custom_components/myhome/frontend/panel/panel-model.js";
import { decimal, normalizeLocale } from "../../custom_components/myhome/frontend/panel/panel-dom.js";
import { translations } from "../../custom_components/myhome/frontend/panel/panel-translations.js";
import { BusMonitorSection } from "../../custom_components/myhome/frontend/panel/panel-bus-monitor.js";
import * as calText from "../../custom_components/myhome/frontend/panel/panel-calibration-text.js";
import { savedEvidence } from "../../custom_components/myhome/frontend/panel/panel-profile-presentation.js";

const dom = new JSDOM("<!doctype html><html><body></body></html>", {
  url: "http://localhost/", pretendToBeVisual: true, runScripts: "outside-only",
});
for (const key of ["window", "document", "HTMLElement", "customElements", "CustomEvent", "Event", "history"]) {
  globalThis[key] = key === "window" ? dom.window : dom.window[key];
}
dom.window.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
dom.window.HTMLDialogElement.prototype.close = function () { this.open = false; };
await import("../../custom_components/myhome/frontend/panel/myhome-panel.js");
const { BusMonitorView } = await import("../../custom_components/myhome/frontend/panel/panel-bus-monitor-view.js");
if (!customElements.get("myhome-panel-bus-monitor")) {
  customElements.define("myhome-panel-bus-monitor", class extends BusMonitorView {});
}

const tick = () => new Promise((resolve) => setImmediate(resolve));
const change = (element, value) => {
  element.value = value;
  element.dispatchEvent(new Event(element.type === "search" ? "input" : "change", { bubbles: true }));
};

function baseInventory() {
  return {
    version: "2.1.0b1",
    panel_version: "0.43.0",
    gateways: [
      {
        entry_id: "one", title: "Casa", mac: "00:03:50:00:00:01", model: "F454", host: "192.0.2.1",
        state: "loaded", connected: true, monitor_available: true, device_id: "gw-one",
      },
      {
        entry_id: "two", title: "Garage", mac: "00:03:50:00:00:02", model: "F453", host: "192.0.2.2",
        state: "loaded", connected: true, monitor_available: true, device_id: "gw-two",
      },
    ],
    devices: [
      {
        id: "dev-light", entry_ids: ["one"], name: "Luce sala", name_by_user: null, area_id: "living",
        who: "1", address: { raw: "11", a: "1", pl: "1", interface: null }, identifiers: ["00:03:50:00:00:01-1-11"],
        is_gateway: false,
      },
      {
        id: "dev-cover", entry_ids: ["one"], name: "Tapparella cucina", name_by_user: null, area_id: "kitchen",
        who: "2", address: { raw: "21", a: "2", pl: "1", interface: null }, identifiers: ["00:03:50:00:00:01-2-21"],
        is_gateway: false,
      },
      {
        id: "dev-cen", entry_ids: ["one"], name: "CEN ingresso", name_by_user: null, area_id: null,
        who: "25", address: { raw: "31", a: null, pl: null, interface: null }, identifiers: ["00:03:50:00:00:01-25-31"],
        is_gateway: false,
      },
      {
        id: "dev-two", entry_ids: ["two"], name: "Luce garage", name_by_user: null, area_id: null,
        who: "1", address: { raw: "12", a: "1", pl: "2", interface: null }, identifiers: ["00:03:50:00:00:02-1-12"],
        is_gateway: false,
      },
    ],
    entities: [
      {
        entity_id: "light.sala", entry_id: "one", device_id: "dev-light", domain: "light",
        who: "1", address: { raw: "11", a: "1", pl: "1", interface: null }, name: null, original_name: "Luce sala",
        area_id: null, unique_id: "00:03:50:00:00:01-1-11", is_gateway: false, restored: false, available: true,
      },
      {
        entity_id: "button.sala_lock", entry_id: "one", device_id: "dev-light", domain: "button",
        who: "1", address: { raw: "11", a: "1", pl: "1", interface: null }, name: "Blocca sala", original_name: "Blocca sala",
        area_id: null, entity_category: "config", unique_id: "00:03:50:00:00:01-1-11-lock",
        is_gateway: false, restored: false, available: true,
      },
      {
        entity_id: "cover.cucina", entry_id: "one", device_id: "dev-cover", domain: "cover",
        who: "2", address: { raw: "21", a: "2", pl: "1", interface: null }, name: null, original_name: "Tapparella cucina",
        area_id: null, unique_id: "00:03:50:00:00:01-2-21", is_gateway: false, restored: false, available: true,
      },
      {
        entity_id: "light.garage", entry_id: "two", device_id: "dev-two", domain: "light",
        who: "1", address: { raw: "12", a: "1", pl: "2", interface: null }, name: null, original_name: "Luce garage",
        area_id: null, unique_id: "00:03:50:00:00:02-1-12", is_gateway: false, restored: false, available: true,
      },
    ],
    areas: [{ id: "living", name: "Soggiorno" }, { id: "kitchen", name: "Cucina" }],
  };
}

async function mount(options = {}) {
  const data = baseInventory();
  options.prepare?.(data);
  const streams = [];
  const calls = [];
  const hass = {
    language: options.language ?? "en",
    states: {
      "light.sala": { state: "on", attributes: { friendly_name: "Luce sala" } },
      "cover.cucina": { state: "open", attributes: { friendly_name: "Tapparella cucina" } },
      ...(options.states || {}),
    },
    connection: {
      subscribeMessage: async (callback, message) => {
        const stream = { callback, message, stopped: false };
        streams.push(stream);
        return () => { stream.stopped = true; };
      },
      subscribeEvents: async () => () => {},
    },
    callWS: async (message) => {
      calls.push(message);
      if (options.callWS) return options.callWS(message, data);
      if (message.type === "myhome/panel/inventory") return structuredClone(data);
      if (message.type === "myhome/bus_monitor/history") return { frames: [] };
      if (message.type === "myhome/cover_profiles/overview") {
        return {
          entry_id: message.entry_id, revision: 1,
          capabilities: { profile_management: true, profile_assignment: true },
          profiles: [{ id: "p1", name: "Alluminio", opening_time: 20, closing_time: 22, assigned_to: ["cover.cucina"] }],
          covers: [{
            entity_id: "cover.cucina", name: "Tapparella cucina", available: true, overrides: {},
            effective: { opening: { value: 20 }, closing: { value: 22 } },
          }],
        };
      }
      if (message.type === "config/entity_registry/update") {
        Object.assign(data.entities.find((entity) => entity.entity_id === message.entity_id), message);
        return {};
      }
      throw new Error(`Unexpected command: ${message.type}`);
    },
  };
  const panel = document.createElement("myhome-panel");
  if (options.panel) panel.panel = options.panel;
  panel.hass = hass;
  document.body.append(panel);
  await tick();
  return { panel, root: panel.shadowRoot, data, calls, streams, hass };
}

afterEach(() => {
  document.body.replaceChildren();
  window.localStorage.clear();
  window.history.replaceState(null, "", "/");
});
after(() => dom.window.close());

test("Refresh preserves active Bus Monitor trace and only retries when no view is mounted", async () => {
  const { panel, root, data, streams } = await mount();
  root.querySelector('[data-view="bus"]').click();
  await tick();
  const view = root.querySelector("myhome-panel-bus-monitor");
  assert.ok(view);
  assert.equal(streams.length, 1);
  view._onNewFrame({ raw: "*1*1*11##", who: "1", timestamp: 100, direction: "rx" });
  const input = view.shadowRoot.getElementById("send-frame");
  input.value = "*1*0*11##";

  // Refresh with unchanged inventory must not tear down the view or clear frames.
  root.querySelector('[data-action="refresh"]').click();
  await tick();
  assert.equal(root.querySelector("myhome-panel-bus-monitor"), view);
  assert.equal(streams.length, 1);
  assert.equal(streams[0].stopped, false);
  assert.equal(view._frames.length, 1);
  assert.equal(input.value, "*1*0*11##");

  // Refresh with updated gateway title still keeps the same mounted view and trace.
  data.gateways[0].title = "Casa Principale";
  root.querySelector('[data-action="refresh"]').click();
  await tick();
  assert.equal(root.querySelector("myhome-panel-bus-monitor"), view);
  assert.equal(streams.length, 1);
  assert.equal(streams[0].stopped, false);
  assert.equal(view._frames.length, 1);
  assert.match(view.shadowRoot.querySelector(".title").textContent, /Casa Principale/);

  // If the monitor view was not mounted (e.g., failed initial load), Refresh retries mounting.
  panel._removeMonitor();
  assert.equal(root.querySelector("myhome-panel-bus-monitor"), null);
  root.querySelector('[data-action="refresh"]').click();
  await tick();
  assert.ok(root.querySelector("myhome-panel-bus-monitor"));
  assert.equal(streams.length, 2);
});

test("Bus Monitor stays mounted across Entities <-> Bus switches, spies on BusMonitorSection prototype (hasView/setVisible/reconnect), and tears down on gateway change, unload or disconnect", async () => {
  const proto = BusMonitorSection.prototype;
  const origHasView = proto.hasView;
  const origSetVisible = proto.setVisible;
  const origReconnect = proto.reconnect;
  const visibilityCalls = [];
  let hasViewCalls = 0;
  let reconnectCalls = 0;
  proto.hasView = function () {
    hasViewCalls += 1;
    return origHasView ? origHasView.call(this) : Boolean(this.view?.isConnected);
  };
  proto.setVisible = function (container, visible) {
    visibilityCalls.push(visible);
    if (origSetVisible) return origSetVisible.call(this, container, visible);
    container.hidden = !visible;
  };
  proto.reconnect = function () {
    reconnectCalls += 1;
    return origReconnect ? origReconnect.call(this) : false;
  };
  try {
    const { panel, root, data, streams } = await mount();

    root.querySelector('[data-view="bus"]').click();
    await tick();
    const view = root.querySelector("myhome-panel-bus-monitor");
    assert.ok(view);
    assert.equal(visibilityCalls.at(-1), true);
    view._onNewFrame({ raw: "*1*1*11##", who: "1", timestamp: 100, direction: "rx" });

    // Refresh delegates to hasView() + reconnect() and keeps trace alive.
    root.querySelector('[data-action="refresh"]').click();
    await tick();
    assert.equal(hasViewCalls, 1);
    assert.equal(reconnectCalls, 1);
    assert.equal(root.querySelector("myhome-panel-bus-monitor"), view);

    // Switch to Entities: Bus Monitor stays mounted & hidden; frames arriving in background are captured.
    root.querySelector('[data-view="entities"]').click();
    assert.equal(visibilityCalls.at(-1), false);
    assert.equal(root.getElementById("monitor").hidden, true);
    assert.equal(root.querySelector("myhome-panel-bus-monitor"), view);
    assert.equal(streams[0].stopped, false);
    view._onNewFrame({ raw: "*2*1*21##", who: "2", timestamp: 101, direction: "rx" });

    // Switch back to Bus Monitor: exact same view, both frames intact, no second subscription.
    root.querySelector('[data-view="bus"]').click();
    await tick();
    assert.equal(visibilityCalls.at(-1), true);
    assert.equal(root.getElementById("monitor").hidden, false);
    assert.equal(root.querySelector("myhome-panel-bus-monitor"), view);
    assert.equal(streams.length, 1);
    assert.equal(view._frames.length, 2);

    // Switching gateway while on Entities tears down the hidden Bus Monitor cleanly.
    root.querySelector('[data-view="entities"]').click();
    root.querySelector('[data-action="select-gateway"][data-id="two"]').click();
    assert.equal(streams[0].stopped, true);
    assert.equal(root.querySelector("myhome-panel-bus-monitor"), null);

    // Remount on gateway two, hop to Entities, then gateway becomes unavailable -> tears down.
    root.querySelector('[data-view="bus"]').click();
    await tick();
    assert.equal(streams.length, 2);
    root.querySelector('[data-view="entities"]').click();
    assert.equal(streams[1].stopped, false);
    data.gateways[1].monitor_available = false;
    await panel._refresh();
    assert.equal(streams[1].stopped, true);
    assert.equal(root.querySelector("myhome-panel-bus-monitor"), null);

    // Remount on gateway one, hop to Entities, disconnect panel -> tears down.
    root.querySelector('[data-action="select-gateway"][data-id="one"]').click();
    root.querySelector('[data-view="bus"]').click();
    await tick();
    assert.equal(streams.length, 3);
    root.querySelector('[data-view="entities"]').click();
    assert.equal(streams[2].stopped, false);
    panel.remove();
    assert.equal(streams[2].stopped, true);
  } finally {
    if (origHasView === undefined) delete proto.hasView; else proto.hasView = origHasView;
    if (origSetVisible === undefined) delete proto.setVisible; else proto.setVisible = origSetVisible;
    if (origReconnect === undefined) delete proto.reconnect; else proto.reconnect = origReconnect;
  }
});

test("non-cover searches do not append an empty WHO 2 section in devices view, while profiles and calibration stay accessible", async () => {
  const { root } = await mount();
  const whoGroups = () => [...root.querySelectorAll(".who-group")].map((section) => section.dataset.who);
  assert.deepEqual(whoGroups(), ["1", "2", "25"]);

  // Searching for a WHO 1 light must not append an empty WHO 2 · Automation section.
  change(root.getElementById("search"), "Luce sala");
  assert.deepEqual(whoGroups(), ["1"]);
  assert.equal(root.querySelector('.who-group[data-who="2"]'), null);

  // Filtering by light domain also must not append an empty WHO 2 section.
  change(root.getElementById("search"), "");
  change(root.getElementById("category"), "light");
  assert.deepEqual(whoGroups(), ["1"]);
  change(root.getElementById("category"), "");

  // Searching for a missing term shows a single empty notice, no empty WHO 2 section.
  change(root.getElementById("search"), "definitely-not-found");
  assert.deepEqual(whoGroups(), []);
  assert.equal(root.querySelectorAll(".empty").length, 1);
  change(root.getElementById("search"), "");

  // In profiles view, searching for a profile name matching no cover device keeps WHO 2 visible.
  root.querySelector('[data-action="cover-view"][data-id="profiles"]').click();
  await tick();
  change(root.getElementById("search"), "Alluminio");
  assert.deepEqual(whoGroups(), ["2"]);
  assert.ok(root.getElementById("cover-profile-list"));

  // In calibration view, WHO 2 also stays accessible even when device search matches nothing.
  root.querySelector('[data-action="cover-view"][data-id="calibration"]').click();
  await tick();
  assert.deepEqual(whoGroups(), ["2"]);
  assert.ok(root.getElementById("cover-calibration-tab"));
});

test("active search auto-expands matching devices and secondary sections, respects in-search collapse, and restores state when cleared", async () => {
  const { panel, root } = await mount();
  const lightGroup = () => root.querySelector('.device-group[data-device="dev-light"]');
  const cenGroup = () => root.querySelector('.device-group[data-device="dev-cen"]');

  // Start with dev-light collapsed and dev-cen manually expanded.
  assert.equal(lightGroup().querySelector(".entity-list").hidden, true);
  assert.equal(lightGroup().querySelector(".secondary-grid").hidden, true);
  cenGroup().querySelector('[data-action="toggle-device"]').click();
  assert.equal(cenGroup().querySelector(".entity-list").hidden, false);

  // Active search auto-expands matching device AND matching secondary entities.
  change(root.getElementById("search"), "Blocca sala");
  assert.equal(lightGroup().querySelector('[data-action="toggle-device"]').getAttribute("aria-expanded"), "true");
  assert.equal(lightGroup().querySelector(".entity-list").hidden, false);
  assert.equal(lightGroup().querySelector('[data-action="toggle-secondary"]').getAttribute("aria-expanded"), "true");
  assert.equal(lightGroup().querySelector(".secondary-grid").hidden, false);

  // Collapsing during search holds across refresh without mutating pre-search state.
  lightGroup().querySelector('[data-action="toggle-device"]').click();
  assert.equal(lightGroup().querySelector(".entity-list").hidden, true);
  await panel._refresh();
  assert.equal(lightGroup().querySelector(".entity-list").hidden, true);

  // Typing a new query auto-expands the match again.
  change(root.getElementById("search"), "Luce sala");
  assert.equal(lightGroup().querySelector(".entity-list").hidden, false);

  // Clearing search cleanly restores pre-search collapse/expand state.
  change(root.getElementById("search"), "");
  assert.equal(lightGroup().querySelector(".entity-list").hidden, true);
  assert.equal(lightGroup().querySelector(".secondary-grid").hidden, true);
  assert.equal(cenGroup().querySelector(".entity-list").hidden, false);
});

test("All pill leave-guard triggers only when changing category scope", async () => {
  const { panel, root } = await mount();
  let prompts = 0;
  panel.setBeforeLeave(() => { prompts += 1; return null; });

  // Already in All mode: clicking All does not ask.
  root.querySelector('#who-buttons [data-who="all"]').click();
  assert.equal(prompts, 0);

  // Clicking WHO 1 asks once.
  root.querySelector('#who-buttons [data-who="1"]').click();
  assert.equal(prompts, 1);

  // Clicking already-selected WHO 1 does not ask again.
  root.querySelector('#who-buttons [data-who="1"]').click();
  assert.equal(prompts, 1);

  // Clicking All from single mode asks once.
  root.querySelector('#who-buttons [data-who="all"]').click();
  assert.equal(prompts, 2);
});

test("floating #toast displays save confirmations and auto-dismisses to empty", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const { panel, root } = await mount();
  root.querySelector('[data-action="edit-entity"][data-id="light.sala"]').click();
  const form = root.querySelector("dialog form");
  form.elements.name.value = "Luce salotto";
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  await tick();
  const toast = root.getElementById("toast");
  assert.equal(toast.textContent, "Saved");
  context.mock.timers.tick(3999);
  assert.equal(toast.textContent, "Saved");
  context.mock.timers.tick(1);
  assert.equal(toast.textContent, "");
  assert.equal(toast.childNodes.length, 0);
  panel.remove();
});

test("_guardedLocation never appends entry_id onto non-panel Home Assistant URLs on Back navigation", async () => {
  const popped = () => new Promise((resolve) => window.addEventListener("popstate", () => setTimeout(resolve, 0), { once: true }));
  for (const targetUrl of ["/lovelace/0", "/config/integrations/integration/myhome", "/", "/myhome-other"]) {
    window.history.replaceState(null, "", targetUrl);
    window.history.pushState(null, "", "/myhome?entry_id=one");
    const { panel } = await mount();
    assert.equal(panel._entryId, "one");
    let guardCalled = 0;
    panel.setBeforeLeave(() => { guardCalled += 1; return new Promise(() => {}); });
    const wait = popped();
    window.history.back();
    await wait;
    assert.equal(new URL(window.location.href).pathname, targetUrl);
    assert.equal(new URL(window.location.href).searchParams.get("entry_id"), null);
    assert.equal(guardCalled, 0, `guard must not rewrite non-panel URL ${targetUrl}`);
    panel.remove();
  }

  // Custom panel url_path is respected too.
  window.history.replaceState(null, "", "/myhome");
  window.history.pushState(null, "", "/myhome_custom?entry_id=one");
  const { panel } = await mount({ panel: { url_path: "myhome_custom", config: {} } });
  let guardCalled = 0;
  panel.setBeforeLeave(() => { guardCalled += 1; return new Promise(() => {}); });
  const wait = popped();
  window.history.back();
  await wait;
  assert.equal(new URL(window.location.href).pathname, "/myhome");
  assert.equal(new URL(window.location.href).searchParams.get("entry_id"), null);
  assert.equal(guardCalled, 0);
  panel.remove();
});

test("_selectGateway writes entry_id only on panel URLs and never rewrites non-panel Home Assistant URLs", async () => {
  // Panel URL: selecting a gateway updates ?entry_id= in place.
  window.history.replaceState(null, "", "/myhome?entry_id=one");
  const { panel, root } = await mount();
  root.querySelector('[data-action="select-gateway"][data-id="two"]').click();
  assert.equal(panel._entryId, "two");
  assert.equal(new URL(window.location.href).pathname, "/myhome");
  assert.equal(new URL(window.location.href).searchParams.get("entry_id"), "two");
  panel.remove();

  // Deferred gateway pick landing after navigation away to a non-panel URL must leave that URL clean.
  for (const targetUrl of ["/lovelace/0", "/config/integrations/integration/myhome", "/", "/myhome-other"]) {
    window.history.replaceState(null, "", "/myhome?entry_id=one");
    const mounted = await mount();
    let resolveLeave;
    mounted.panel.setBeforeLeave(() => new Promise((resolve) => { resolveLeave = resolve; }));
    mounted.root.querySelector('[data-action="select-gateway"][data-id="two"]').click();
    window.history.pushState(null, "", targetUrl);
    window.dispatchEvent(new Event("location-changed"));
    mounted.panel.remove();
    resolveLeave(true);
    await tick();
    assert.equal(mounted.panel._entryId, "two");
    assert.equal(new URL(window.location.href).pathname, targetUrl);
    assert.equal(new URL(window.location.href).searchParams.get("entry_id"), null, `must not rewrite ${targetUrl}`);
  }

  // Custom panel url_path is respected by _selectGateway() too.
  window.history.replaceState(null, "", "/myhome_custom?entry_id=one");
  const custom = await mount({ panel: { url_path: "myhome_custom", config: {} } });
  let resolveCustomLeave;
  custom.panel.setBeforeLeave(() => new Promise((resolve) => { resolveCustomLeave = resolve; }));
  custom.root.querySelector('[data-action="select-gateway"][data-id="two"]').click();
  window.history.pushState(null, "", "/myhome");
  window.dispatchEvent(new Event("location-changed"));
  custom.panel.remove();
  resolveCustomLeave(true);
  await tick();
  assert.equal(custom.panel._entryId, "two");
  assert.equal(new URL(window.location.href).pathname, "/myhome");
  assert.equal(new URL(window.location.href).searchParams.get("entry_id"), null);
});

test("locale normalization resolves underscore and mixed-case locales cleanly", async () => {
  const { panel, root, hass } = await mount({ language: "it_IT" });
  assert.equal(root.querySelector('#who-buttons [data-who="all"] .who-label').textContent, "Tutte");
  assert.match(root.getElementById("panel-version").textContent, /^Pannello /);
  assert.equal(decimal(14.5, 1, "it_IT"), "14,5");

  panel.hass = { ...hass, language: "IT-it" };
  assert.equal(root.querySelector('#who-buttons [data-who="all"] .who-label').textContent, "Tutte");

  panel.hass = { ...hass, language: "en_US" };
  assert.equal(root.querySelector('#who-buttons [data-who="all"] .who-label').textContent, "All");
  assert.match(root.getElementById("panel-version").textContent, /^Panel /);

  panel.hass = { ...hass, language: "fr_FR" };
  assert.equal(root.querySelector('#who-buttons [data-who="all"] .who-label').textContent, "All");
  assert.deepEqual(Object.keys(translations.it).sort(), Object.keys(translations.en).sort());
});

test("gateway hub utility entities render in a dedicated Gateway & hub section without Address: Not available or nested Additional entities, with live restored/unavailable badges", async () => {
  const { panel, root, hass } = await mount({
    language: "en",
    prepare: (data) => {
      data.devices.push({
        id: "gw-one", entry_ids: ["one"], name: "F454 Gateway", name_by_user: null,
        area_id: null, who: null, address: null, identifiers: ["00:03:50:00:00:01"], is_gateway: true,
      });
      data.entities.push(
        {
          entity_id: "button.f454_calibrate_all", entry_id: "one", device_id: "gw-one", domain: "button",
          who: null, address: null, name: "Calibrate all covers", original_name: "Calibrate all covers",
          entity_category: "config", unique_id: "00:03:50:00:00:01-calibrate-all",
          is_gateway: true, restored: false, available: true,
        },
        {
          entity_id: "button.f454_restored", entry_id: "one", device_id: "gw-one", domain: "button",
          who: null, address: null, name: "Legacy sweep", original_name: "Legacy sweep",
          entity_category: "diagnostic", unique_id: "00:03:50:00:00:01-legacy-sweep",
          is_gateway: true, restored: true, available: false,
        },
        {
          entity_id: "button.f454_offline", entry_id: "one", device_id: "gw-one", domain: "button",
          who: null, address: null, name: "Sync clock", original_name: "Sync clock",
          unique_id: "00:03:50:00:00:01-sync-clock",
          is_gateway: true, restored: false, available: false,
        },
        {
          entity_id: "sensor.f454_uptime", entry_id: "one", device_id: "gw-one", domain: "sensor",
          who: null, address: null, name: "Gateway uptime", original_name: "Gateway uptime",
          entity_category: "diagnostic", unique_id: "00:03:50:00:00:01-uptime",
          is_gateway: true, restored: true, available: false,
        },
        {
          entity_id: "button.f454_disabled", entry_id: "one", device_id: "gw-one", domain: "button",
          who: null, address: null, name: "Disabled button", original_name: "Disabled button",
          disabled_by: "user", unique_id: "00:03:50:00:00:01-disabled",
          is_gateway: true, restored: false, available: false,
        },
        {
          entity_id: "sensor.misc_unknown", entry_id: "one", device_id: null, domain: "sensor",
          who: null, address: null, name: "Unknown sensor", original_name: "Unknown sensor",
          unique_id: "misc-unknown", is_gateway: false, restored: false, available: true,
        },
      );
    },
    states: {
      "button.f454_calibrate_all": { state: "2026-09-15T12:00:00Z", attributes: {} },
      "button.f454_restored": { state: "unavailable", attributes: { restored: true } },
      "button.f454_offline": { state: "unavailable", attributes: {} },
      "sensor.f454_uptime": { state: "unavailable", attributes: { restored: true } },
    },
  });

  // Order: numeric WHOs -> Gateway & hub -> No WHO category.
  const sections = [...root.querySelectorAll(".who-group")].map((section) => section.dataset.who);
  assert.deepEqual(sections, ["1", "2", "25", WHO_GATEWAY, WHO_UNKNOWN]);

  const hubSection = root.querySelector(`.who-group.gateway-hub-group[data-who="${WHO_GATEWAY}"]`);
  assert.ok(hubSection);
  assert.equal(hubSection.querySelector("h2").textContent, "Gateway & hub");
  const hubDevice = hubSection.querySelector('.device-group.is-gateway-hub[data-device="gw-one"]');
  assert.ok(hubDevice);

  // Hub utility entities are first-class rows (never hidden under nested Additional entities) and have no Address: Not available bar.
  assert.equal(hubDevice.querySelector(".secondary-entities"), null);
  assert.equal(hubDevice.querySelectorAll(".entity-row").length, 5);
  assert.equal(hubDevice.querySelector(".address"), null);
  assert.doesNotMatch(hubDevice.textContent, /Address: Not available/);
  // Button timestamps are never rendered.
  assert.doesNotMatch(hubDevice.textContent, /2026-09-15/);
  assert.equal(hubDevice.querySelectorAll('.is-button [data-state]').length, 0);

  // Genuine unknown entity still lives in No WHO category and shows Address: Not available.
  const unknownSection = root.querySelector(`.who-group[data-who="${WHO_UNKNOWN}"]`);
  assert.match(unknownSection.textContent, /Address: Not available/);

  // Check restored / unavailable / disabled badges and row state classes.
  const healthyRow = hubDevice.querySelector('.entity-row[data-entity="button.f454_calibrate_all"]');
  assert.equal(healthyRow.classList.contains("is-restored"), false);
  assert.equal(healthyRow.classList.contains("is-unavailable"), false);
  assert.equal(healthyRow.querySelector(".badge.restored"), null);
  assert.equal(healthyRow.querySelector(".badge.unavailable"), null);

  const restoredBtn = hubDevice.querySelector('.entity-row[data-entity="button.f454_restored"]');
  assert.equal(restoredBtn.classList.contains("is-restored"), true);
  assert.equal(restoredBtn.classList.contains("is-unavailable"), true);
  assert.equal(restoredBtn.querySelector(".badge.restored").textContent, "Restored");
  assert.equal(restoredBtn.querySelector(".badge.unavailable").textContent, "Unavailable");

  const offlineBtn = hubDevice.querySelector('.entity-row[data-entity="button.f454_offline"]');
  assert.equal(offlineBtn.classList.contains("is-restored"), false);
  assert.equal(offlineBtn.classList.contains("is-unavailable"), true);
  assert.equal(offlineBtn.querySelector(".badge.restored"), null);
  assert.equal(offlineBtn.querySelector(".badge.unavailable").textContent, "Unavailable");

  const restoredSensor = hubDevice.querySelector('.entity-row[data-entity="sensor.f454_uptime"]');
  assert.equal(restoredSensor.classList.contains("is-restored"), true);
  assert.equal(restoredSensor.classList.contains("is-unavailable"), true);
  assert.equal(restoredSensor.querySelector(".badge.restored").textContent, "Restored");
  assert.equal(restoredSensor.querySelector(".badge.unavailable"), null, "non-button already renders Unavailable in its state pill");
  assert.equal(restoredSensor.querySelector('[data-state="sensor.f454_uptime"]').dataset.tone, "unavailable");

  const disabledBtn = hubDevice.querySelector('.entity-row[data-entity="button.f454_disabled"]');
  assert.equal(disabledBtn.classList.contains("is-restored"), false);
  assert.equal(disabledBtn.classList.contains("is-unavailable"), false);
  assert.equal(disabledBtn.querySelector(".badge.restored"), null);
  assert.equal(disabledBtn.querySelector(".badge.unavailable"), null);

  // Live hass.states update clears restored/unavailable badges immediately without inventory reload.
  panel.hass = {
    ...hass,
    states: {
      ...hass.states,
      "button.f454_restored": { state: "unknown", attributes: {} },
      "button.f454_offline": { state: "unknown", attributes: {} },
      "sensor.f454_uptime": { state: "42", attributes: { unit_of_measurement: "h" } },
    },
  };
  assert.equal(restoredBtn.classList.contains("is-restored"), false);
  assert.equal(restoredBtn.classList.contains("is-unavailable"), false);
  assert.equal(restoredBtn.querySelector(".badge.restored"), null);
  assert.equal(restoredBtn.querySelector(".badge.unavailable"), null);
  assert.equal(offlineBtn.querySelector(".badge.unavailable"), null);
  assert.equal(restoredSensor.querySelector(".badge.restored"), null);
  assert.equal(restoredSensor.querySelector('[data-state="sensor.f454_uptime"]').textContent, "42 h");

  // Filtering via the Gateway & hub pill scopes to WHO_GATEWAY and translates in Italian.
  root.querySelector(`#who-buttons [data-who="${WHO_GATEWAY}"]`).click();
  assert.deepEqual([...root.querySelectorAll(".who-group")].map((s) => s.dataset.who), [WHO_GATEWAY]);
  panel.hass = { ...panel.hass, language: "it_IT" };
  assert.equal(root.querySelector(`.who-group[data-who="${WHO_GATEWAY}"] h2`).textContent, "Gateway e hub");
});

test("older backend payloads without is_gateway/restored/available fall back gracefully via gateway.device_id and hass.states", async () => {
  const gateways = [{ entry_id: "one", device_id: "gw-one" }];
  const legacyEntity = { entity_id: "button.legacy_hub", entry_id: "one", device_id: "gw-one", domain: "button", who: null, address: null };
  const legacyDevice = { id: "gw-one", entry_ids: ["one"], who: null, address: null };
  assert.equal(isGatewayItem(legacyEntity, gateways), true);
  assert.equal(isGatewayItem(legacyDevice, gateways), true);
  assert.equal(whoKey(legacyEntity, gateways), WHO_GATEWAY);
  assert.deepEqual(
    groupByWho([{ who: null, entity_id: "sensor.x" }, legacyEntity, { who: "2" }, { who: "1" }], gateways).map(([k]) => k),
    ["1", "2", WHO_GATEWAY, WHO_UNKNOWN],
  );
  assert.equal(compareWho("1", WHO_GATEWAY) < 0, true);
  assert.equal(compareWho(WHO_GATEWAY, WHO_UNKNOWN) < 0, true);
  assert.deepEqual(
    entityAvailability(legacyEntity, { states: { "button.legacy_hub": { state: "unavailable", attributes: { restored: true } } } }),
    { restored: true, unavailable: true },
  );

  // Full DOM mount with legacy payload (no is_gateway/restored/available keys).
  const { root } = await mount({
    language: "it",
    prepare: (data) => {
      for (const dev of data.devices) delete dev.is_gateway;
      for (const ent of data.entities) { delete ent.is_gateway; delete ent.restored; delete ent.available; }
      data.devices.push({ id: "gw-one", entry_ids: ["one"], name: "F454", who: null, address: null });
      data.entities.push({
        entity_id: "button.legacy_hub", entry_id: "one", device_id: "gw-one", domain: "button",
        who: null, address: null, name: "Calibra tutto", unique_id: "legacy-hub",
      });
    },
    states: {
      "button.legacy_hub": { state: "unavailable", attributes: { restored: true } },
    },
  });
  const hubSection = root.querySelector(`.who-group.gateway-hub-group[data-who="${WHO_GATEWAY}"]`);
  assert.ok(hubSection);
  assert.equal(hubSection.querySelector(".address"), null);
  assert.equal(hubSection.querySelector(".secondary-entities"), null);
  assert.equal(hubSection.querySelector(".badge.restored").textContent, "Ripristinata");
  assert.equal(hubSection.querySelector(".badge.unavailable").textContent, "Non disponibile");
});

test("WHO 2 Calibration subview and all Intl formatters handle underscore, mixed-case, and invalid locales without throwing", async () => {
  assert.equal(normalizeLocale("it_IT"), "it-IT");
  assert.equal(normalizeLocale("IT-it"), "it-IT");
  assert.equal(normalizeLocale("en_US.UTF-8"), "en-US");
  assert.equal(normalizeLocale("C"), "en");
  assert.equal(normalizeLocale(""), "en");
  assert.equal(normalizeLocale(null), "en");

  // Calibration text and presentation formatters format Italian commas/dates under it_IT.
  assert.equal(calText.fixed(14.5, "it_IT", 1), "14,5");
  assert.equal(calText.number(14.5, "it_IT", 1), "14,5");
  assert.equal(calText.decimals(14.5, "it_IT", 1, 2), "14,5");
  assert.equal(calText.names(["Cucina", "Sala"], "it_IT"), "Cucina e Sala");
  assert.notEqual(calText.dateText("2026-09-15T10:00:00Z", "it_IT"), "2026-09-15");
  assert.notEqual(calText.dateTimeText("2026-09-15T10:00:00Z", "it_IT"), "2026-09-15 10:00");
  assert.match(calText.timeText("2026-09-15T10:00:00Z", "it_IT"), /^\d{2}:\d{2}$/);
  assert.ok(calText.shortDate("2026-09-15T10:00:00Z", "it_IT").length > 0);
  const evidenceHtml = savedEvidence({
    provenance: { opening: { source: "guided", recorded_at: "2026-09-15T10:00:00Z" } },
  }, (key) => translations.it[key] || key, "it_IT");
  assert.doesNotMatch(evidenceHtml, /2026-09-15T10:00:00\.000Z/);

  // Clicking WHO 2 Calibration under it_IT and IT-it must render the list without RangeError.
  for (const locale of ["it_IT", "IT-it", "en_US.UTF-8", "C"]) {
    const { panel, root } = await mount({ language: locale });
    root.querySelector('[data-action="cover-view"][data-id="calibration"]').click();
    await tick();
    await tick();
    const tab = root.getElementById("cover-calibration-tab");
    assert.ok(tab, `calibration tab mounted for ${locale}`);
    assert.ok(tab.textContent.includes("Tapparella cucina"), `calibration list rendered for ${locale}`);
    panel.remove();
  }
});

test("floating #toast uses popover=manual with feature-detected showPopover/hidePopover for Top-Layer promotion", async (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const { panel, root } = await mount();
  const toast = root.getElementById("toast");
  assert.equal(toast.getAttribute("popover"), "manual");
  const events = [];
  toast.showPopover = () => { events.push("show"); };
  toast.hidePopover = () => { events.push("hide"); };

  root.querySelector('[data-action="edit-entity"][data-id="light.sala"]').click();
  const form = root.querySelector("dialog form");
  form.elements.name.value = "Luce soggiorno";
  form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  await tick();
  assert.equal(toast.textContent, "Saved");
  assert.deepEqual(events, ["hide", "show"]);

  context.mock.timers.tick(4000);
  assert.equal(toast.textContent, "");
  assert.deepEqual(events, ["hide", "show", "hide"]);
  panel.remove();
});

test("WHO 2 category filter hides empty profiles/calibration section for non-cover types, and has_cover_profiles keeps zero-cover gateways reachable", async () => {
  // 1. In All mode while WHO 2 is on profiles or calibration, filtering by category=light must hide WHO 2.
  const { panel, root } = await mount();
  const whoGroups = () => [...root.querySelectorAll(".who-group")].map((section) => section.dataset.who);
  for (const coverView of ["profiles", "calibration"]) {
    root.querySelector(`[data-action="cover-view"][data-id="${coverView}"]`).click();
    await tick();
    change(root.getElementById("category"), "light");
    assert.deepEqual(whoGroups(), ["1"], `WHO 2 hidden under light filter in ${coverView} view`);
    change(root.getElementById("category"), "cover");
    assert.deepEqual(whoGroups(), ["2"], `WHO 2 shown under cover filter in ${coverView} view`);
    change(root.getElementById("category"), "");
  }
  panel.remove();

  // 2. Cold load on a zero-cover gateway with has_cover_profiles=true surfaces WHO 2 for profile cleanup.
  const zeroCover = await mount({
    prepare: (data) => {
      data.gateways[0].has_cover_profiles = true;
      data.devices = data.devices.filter((d) => d.who !== "2");
      data.entities = data.entities.filter((e) => e.who !== "2");
    },
  });
  const zGroups = () => [...zeroCover.root.querySelectorAll(".who-group")].map((section) => section.dataset.who);
  assert.equal(zGroups().includes("2"), true);
  assert.ok(zeroCover.root.querySelector('#who-buttons [data-who="2"]'));
  assert.ok(zeroCover.root.querySelector('[data-action="cover-view"][data-id="profiles"]'));
  // Non-cover searches on that zero-cover gateway still must not append an empty WHO 2 section.
  change(zeroCover.root.getElementById("search"), "Luce sala");
  assert.deepEqual(zGroups(), ["1"]);
  zeroCover.panel.remove();
});

test("isGatewayItem scopes shared devices via gateway_entry_ids and entityAvailability flags unloaded entities missing from populated hass.states", () => {
  const gwOne = { entry_id: "one", device_id: "shared-gw" };
  const gwTwo = { entry_id: "two", device_id: "gw-two" };
  const sharedDevice = { id: "shared-gw", entry_ids: ["one", "two"], is_gateway: true, gateway_entry_ids: ["one"], who: null };
  assert.equal(isGatewayItem(sharedDevice, [gwOne]), true);
  assert.equal(isGatewayItem(sharedDevice, [gwTwo]), false);
  // Fallback without gateway_entry_ids still scopes using gateways[].device_id.
  const legacyShared = { id: "shared-gw", entry_ids: ["one", "two"], is_gateway: true, who: null };
  assert.equal(isGatewayItem(legacyShared, [gwOne]), true);
  assert.equal(isGatewayItem(legacyShared, [gwTwo]), false);

  // Live state removal between inventory polls (populated hass.states, missing entity) marks unavailable.
  const staleAvailable = { entity_id: "button.hub_sync", domain: "button", disabled_by: null, restored: false, available: true };
  assert.deepEqual(entityAvailability(staleAvailable, { states: { "sun.sun": { state: "above_horizon", attributes: {} } } }), {
    restored: false, unavailable: true,
  });
  // Empty hass.states map preserves inventory availability.
  assert.deepEqual(entityAvailability(staleAvailable, { states: {} }), {
    restored: false, unavailable: false,
  });
  // Deprecated and removed unlink translation keys are absent from EN and IT.
  for (const key of [
    "selectedCategory",
    "showSelectedCategory",
    "showAllCategories",
    "catalogueTitle_unlink",
    "catalogueUnlinkDisabled",
    "catalogueUnlinkHelp",
    "catalogueUnlinkConfirm",
    "profileUnlink",
  ]) {
    assert.equal(key in translations.en, false);
    assert.equal(key in translations.it, false);
  }
});

test("CoverProfileList, ProfileCatalogueEditor, and CoverProfileEditor display read-only Disabled labels without rendering Unlink actions", async () => {
  const writeCalls = [];
  const manageCalls = [];
  const { panel, root } = await mount({
    language: "en",
    prepare: (data) => {
      data.entities.push({
        entity_id: "cover.disabled_shutter", entry_id: "one", device_id: "dev-cover", domain: "cover",
        who: "2", address: { raw: "22", a: "2", pl: "2", interface: null },
        name: "Disabled shutter", original_name: "Disabled shutter",
        disabled_by: "user", unique_id: "00:03:50:00:00:01-2-22", is_gateway: false, restored: false, available: false,
      });
    },
    callWS: async (message, data) => {
      if (message.type === "myhome/panel/inventory") return structuredClone(data);
      if (message.type === "myhome/cover_profiles/read") {
        const isDisabled = message.entity_id === "cover.disabled_shutter";
        return {
          entry_id: "one", entity_id: message.entity_id, revision: 3,
          assigned_profile_id: "p1",
          profiles: [{
            id: "p1", name: "Tall", opening_time: 20, closing_time: 22,
            uses: 2,
            assigned_to: [
              { entity_id: "cover.cucina", name: "Tapparella cucina", disabled: false },
              { entity_id: "cover.disabled_shutter", name: "Disabled shutter", disabled: true },
            ],
          }],
          writable: !isDisabled, reason: isDisabled ? "cover_unavailable" : null,
          default_travel_time: 30, effective_travel_time: 20, pending: false,
        };
      }
      if (message.type === "myhome/cover_profiles/write") {
        writeCalls.push(message);
        if (message.action === "preview") {
          return {
            confirmation: "tok-1",
            before: { name: "Tall", opening_time: 20, closing_time: 22 },
            after: { name: "Tall", opening_time: 21, closing_time: 22 },
            followers: [
              {
                entity_id: "cover.cucina", name: "Tapparella cucina", available: true, disabled: false,
                changes: { opening: { before: 20, after: 21 }, closing: { before: 22, after: 22 } },
              },
              {
                entity_id: "cover.disabled_shutter", name: "Disabled shutter", available: false, disabled: true,
                changes: { opening: { before: 20, after: 21 }, closing: { before: 22, after: 22 } },
              },
            ],
          };
        }
        throw new Error(`Unexpected write action: ${message.action}`);
      }
      if (message.type === "myhome/cover_profiles/overview") {
        // Deliberately omits disabled_assigned_to; disabled status is derived from cover.disabled_by / entity.disabled_by.
        return {
          entry_id: "one", revision: 5,
          capabilities: { profile_management: true, profile_assignment: true },
          profiles: [{
            id: "p1", name: "Tall", opening_time: 20, closing_time: 22,
            assigned_to: ["cover.cucina", "cover.disabled_shutter"],
          }],
          covers: [
            {
              entity_id: "cover.cucina", name: "Tapparella cucina",
              available: true, disabled_by: null, profile_id: "p1",
              assignment_reason: null, overrides: {},
              effective: { opening: { value: 20 }, closing: { value: 22 } },
            },
            {
              entity_id: "cover.disabled_shutter", name: "Disabled shutter",
              available: false, disabled_by: "user", profile_id: "p1",
              assignment_reason: "cover_unavailable", overrides: {},
              effective: { opening: { value: 20 }, closing: { value: 22 } },
            },
          ],
        };
      }
      if (message.type === "myhome/cover_profiles/manage") {
        manageCalls.push(message);
        if (message.action === "preview") {
          return {
            confirmation: "tok-cat",
            before: { name: "Tall", opening_time: 20, closing_time: 22 },
            after: { name: "Tall", opening_time: 21, closing_time: 22 },
            followers: [
              {
                entity_id: "cover.disabled_shutter", name: "Disabled shutter", available: false, disabled: true,
                changes: { opening: { before: 20, after: 21 }, closing: { before: 22, after: 22 } },
              },
            ],
          };
        }
        throw new Error(`Unexpected manage action: ${message.action}`);
      }
      throw new Error(`Unexpected command: ${message.type}`);
    },
  });

  // 1. CoverProfileList surfaces read-only Disabled badges (without disabled_assigned_to) and renders NO Unlink actions.
  root.querySelector('[data-action="cover-view"][data-id="profiles"]').click();
  await tick();
  const card = root.querySelector('.shared-profile-card[data-profile="p1"]');
  assert.ok(card);
  assert.doesNotMatch(card.textContent, /Not used/);
  assert.match(card.textContent, /2 covers/);
  assert.match(card.textContent, /1 disabled/);
  assert.equal(card.querySelector('[data-operation="delete"]').disabled, true);
  assert.equal(card.querySelector('[data-operation="unlink"]'), null, "overflow menu must not expose Unlink");
  card.querySelector('[data-profile-part="associations"]').click();
  const followerRows = [...root.querySelectorAll('.shared-profile-card[data-profile="p1"] .shared-profile-follower')];
  const disabledRow = followerRows.find((row) => row.textContent.includes("Disabled shutter"));
  assert.ok(disabledRow);
  assert.equal(disabledRow.querySelector('[data-operation="unlink"]'), null, "follower row must not expose Unlink");
  assert.equal(disabledRow.querySelector(".badge")?.textContent, "Disabled");

  // 2. ProfileCatalogueEditor shows read-only Disabled status in assign candidates & edit preview, with no unlink controls.
  root.querySelector('.shared-profile-card[data-profile="p1"] [data-operation="assign"]').click();
  await tick();
  const assignModal = root.querySelector("dialog");
  assert.ok(assignModal);
  assert.equal(assignModal.querySelector('input[name="unlink"]'), null);
  const disabledCandidate = [...assignModal.querySelectorAll(".catalogue-candidate")]
    .find((row) => row.textContent.includes("Disabled shutter"));
  assert.ok(disabledCandidate);
  assert.match(disabledCandidate.textContent, /Disabled/);
  assert.equal(disabledCandidate.querySelector('input[name="assignment"]').disabled, true);
  assignModal.querySelector("#catalogue-close").click();

  root.querySelector('.shared-profile-card[data-profile="p1"] [data-operation="edit"]').click();
  await tick();
  const editModal = root.querySelector("dialog");
  assert.ok(editModal);
  editModal.querySelector('input[name="opening_time"]').value = "21";
  editModal.querySelector("#catalogue-form").dispatchEvent(new Event("submit", { cancelable: true }));
  await tick();
  assert.match(editModal.querySelector("#catalogue-impact").textContent, /Disabled shutter\s*·\s*Disabled/);
  editModal.querySelector("#catalogue-close").click();

  // 3. CoverProfileEditor renders NO #profile-unlink on disabled covers, while preserving read-only Disabled labels.
  root.querySelector('[data-action="cover-view"][data-id="devices"]').click();
  root.querySelector('.device-group[data-device="dev-cover"] [data-action="toggle-device"]').click();
  root.querySelector('[data-action="cover-profile"][data-id="cover.disabled_shutter"]').click();
  await tick();
  assert.equal(root.querySelector("#profile-unlink"), null, "CoverProfileEditor must not render #profile-unlink");
  assert.equal(root.querySelector('[data-profile-action="unlink"]'), null);
  assert.equal(root.querySelector('select[name="profile"]').disabled, true);
  assert.equal(root.querySelector('[data-profile-action="assign"]').disabled, true);
  assert.match(root.querySelector("#profile-usage").textContent, /Disabled shutter \(Disabled\)/);
  root.querySelector("#profile-close").click();

  // Writable cover shared-preview impact modal renders read-only Disabled badge on disabled followers.
  root.querySelector('[data-action="cover-profile"][data-id="cover.cucina"]').click();
  await tick();
  assert.equal(root.querySelector("#profile-unlink"), null);
  root.querySelector("#profile-edit-open").click();
  root.querySelector('input[name="opening_time"]').value = "21";
  root.querySelector('[data-profile-action="shared"]').click();
  await tick();
  const impactBox = root.querySelector("#profile-impact");
  assert.equal(impactBox.hidden, false);
  const disabledBadge = [...impactBox.querySelectorAll("li")]
    .find((item) => item.textContent.includes("Disabled shutter"))
    ?.querySelector(".badge");
  assert.equal(disabledBadge?.textContent, "Disabled");
  root.querySelector("#profile-close").click();

  assert.equal(writeCalls.some((call) => call.action === "assign"), false);
  assert.equal(manageCalls.some((call) => call.action === "unlink"), false);
  panel.remove();
});
