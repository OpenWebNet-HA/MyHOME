import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { after, afterEach, test } from "node:test";
import { fileURLToPath } from "node:url";
import { JSDOM } from "jsdom";
import { createFakeBackend } from "./fake-calibration.mjs";

const REPO_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../..");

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
await import("../../custom_components/myhome/frontend/panel/myhome-panel.js");
const { CalibrationWizard } = await import("../../custom_components/myhome/frontend/panel/panel-calibration-wizard.js");
const { BusMonitorView } = await import("../../custom_components/myhome/frontend/panel/panel-bus-monitor-view.js");
if (!customElements.get("myhome-panel-bus-monitor")) {
  customElements.define("myhome-panel-bus-monitor", class extends BusMonitorView {});
}

const tick = async (turns = 4) => {
  for (let i = 0; i < turns; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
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
        id: "dev-cover-1", entry_ids: ["one"], name: "Tapparella cucina", name_by_user: null, area_id: "kitchen",
        who: "2", address: { raw: "21", a: "2", pl: "1", interface: null }, identifiers: ["00:03:50:00:00:01-2-21"],
        is_gateway: false,
      },
      {
        id: "dev-cover-2", entry_ids: ["one"], name: "Tapparella salotto", name_by_user: null, area_id: "living",
        who: "2", address: { raw: "22", a: "2", pl: "2", interface: null }, identifiers: ["00:03:50:00:00:01-2-22"],
        is_gateway: false,
      },
      {
        id: "dev-cover-3", entry_ids: ["two"], name: "Basculante garage", name_by_user: null, area_id: null,
        who: "2", address: { raw: "23", a: "2", pl: "3", interface: null }, identifiers: ["00:03:50:00:00:02-2-23"],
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
        entity_id: "cover.cucina", entry_id: "one", device_id: "dev-cover-1", domain: "cover",
        who: "2", address: { raw: "21", a: "2", pl: "1", interface: null }, name: null, original_name: "Tapparella cucina",
        area_id: null, unique_id: "00:03:50:00:00:01-2-21", is_gateway: false, restored: false, available: true,
      },
      {
        entity_id: "cover.salotto", entry_id: "one", device_id: "dev-cover-2", domain: "cover",
        who: "2", address: { raw: "22", a: "2", pl: "2", interface: null }, name: null, original_name: "Tapparella salotto",
        area_id: null, unique_id: "00:03:50:00:00:01-2-22", is_gateway: false, restored: false, available: true,
      },
      {
        entity_id: "cover.garage", entry_id: "two", device_id: "dev-cover-3", domain: "cover",
        who: "2", address: { raw: "23", a: "2", pl: "3", interface: null }, name: null, original_name: "Basculante garage",
        area_id: null, unique_id: "00:03:50:00:00:02-2-23", is_gateway: false, restored: false, available: true,
      },
    ],
    areas: [{ id: "living", name: "Soggiorno" }, { id: "kitchen", name: "Cucina" }],
  };
}

function overviewFor(entryId) {
  if (entryId === "two") {
    return {
      entry_id: "two", revision: 1,
      capabilities: { profile_management: true, profile_assignment: true },
      profiles: [],
      covers: [{
        entity_id: "cover.garage", name: "Basculante garage", available: true, overrides: {},
        effective: { opening: { value: 25 }, closing: { value: 25 } },
      }],
    };
  }
  return {
    entry_id: "one", revision: 1,
    capabilities: { profile_management: true, profile_assignment: true },
    profiles: [{ id: "p1", name: "Alluminio", opening_time: 20, closing_time: 22, assigned_to: ["cover.cucina"] }],
    covers: [
      {
        entity_id: "cover.cucina", name: "Tapparella cucina", available: true, overrides: {},
        effective: { opening: { value: 20 }, closing: { value: 22 } },
      },
      {
        entity_id: "cover.salotto", name: "Tapparella salotto", available: true, overrides: {},
        effective: { opening: { value: 18 }, closing: { value: 19 } },
      },
    ],
  };
}

async function mountAt(urlPath, options = {}) {
  if (!options.preserveHistory) window.history.replaceState(null, "", urlPath);
  const data = baseInventory();
  options.prepare?.(data);
  const calls = [];
  const hass = {
    language: options.language ?? "en",
    states: {
      "light.sala": { state: "on", attributes: { friendly_name: "Luce sala" } },
      "cover.cucina": { state: "open", attributes: { friendly_name: "Tapparella cucina" } },
      "cover.salotto": { state: "closed", attributes: { friendly_name: "Tapparella salotto" } },
      "cover.garage": { state: "open", attributes: { friendly_name: "Basculante garage" } },
    },
    connection: {
      subscribeMessage: async () => () => {},
      subscribeEvents: async () => () => {},
    },
    callWS: async (message) => {
      calls.push(message);
      if (message.type === "myhome/panel/inventory") return structuredClone(data);
      if (message.type === "myhome/bus_monitor/history") return { frames: [] };
      if (message.type === "myhome/cover_profiles/overview") return overviewFor(message.entry_id);
      if (message.type === "myhome/cover_calibration/session_status") return { session: null };
      if (message.type === "myhome/cover_calibration/active_session") return { session: null };
      if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
      return {};
    },
  };
  const panel = document.createElement("myhome-panel");
  panel.panel = { url_path: "myhome" };
  panel.hass = hass;
  document.body.append(panel);
  await tick(8);
  return { panel, root: panel.shadowRoot, data, calls, hass };
}

function openCard(root) {
  return root.querySelector(".cal-page[data-entity]");
}

afterEach(async () => {
  document.body.replaceChildren();
  await tick(4);
  window.localStorage.clear();
  window.history.replaceState(null, "", "/myhome");
});
after(() => dom.window.close());

test("Cold load with entry_id + tab=calibration + cover opens that cover's Calibration card even when single-WHO storage saved WHO 1", async () => {
  window.localStorage.setItem(
    "myhome-panel-category-view-v1",
    JSON.stringify({ mode: "single", who: "1" }),
  );
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  assert.equal(panel._entryId, "one");
  assert.equal(panel._view, "entities");
  assert.equal(panel._coverView, "calibration");
  assert.equal(panel._selectedWho, "2");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
});

test("Cold load matches cover deep-link by unique_id as well as entity_id", async () => {
  const { panel, root } = await mountAt(
    "/myhome?entry_id=one&tab=calibration&cover=00%3A03%3A50%3A00%3A00%3A01-2-22",
  );
  assert.equal(panel._entryId, "one");
  assert.equal(panel._coverView, "calibration");
  assert.equal(openCard(root)?.dataset.entity, "cover.salotto");
});

test("Cold load with tab=calibration without cover opens Calibration list without opening a card", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration");
  assert.equal(panel._entryId, "one");
  assert.equal(panel._coverView, "calibration");
  assert.equal(openCard(root), null);
  assert.ok(root.getElementById("cover-calibration-tab"));
});

test("Cold load with only entry_id opens gateway overview (devices), not Calibration", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=two");
  assert.equal(panel._entryId, "two");
  assert.equal(panel._coverView, "devices");
  assert.equal(openCard(root), null);
});

test("Cold load with tab=calibration + cover and omitted entry_id resolves gateway from inventory", async () => {
  const { panel, root } = await mountAt("/myhome?tab=calibration&cover=cover.garage");
  assert.equal(panel._entryId, "two");
  assert.equal(panel._coverView, "calibration");
  assert.equal(openCard(root)?.dataset.entity, "cover.garage");
});

test("Warm location-changed from Bus Monitor with active filters switches to Calibration, clears filters, and opens card", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=one");
  panel._filters = { query: "luce", category: "light", area: "living" };
  const search = root.getElementById("search");
  if (search) search.value = "luce";
  root.querySelector('[data-view="bus"]').click();
  await tick(4);
  assert.equal(panel._view, "bus");

  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(8);

  assert.equal(panel._view, "entities");
  assert.equal(panel._coverView, "calibration");
  assert.deepEqual(panel._filters, { query: "", category: "", area: "" });
  assert.equal(root.getElementById("search")?.value ?? "", "");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
});

test("Warm location-changed switches open card to another cover on the same gateway, across gateways, and back to gateway overview", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

  // 1. Switch to another cover on the same gateway while cover.cucina's card is open
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(panel._entryId, "one");
  assert.equal(openCard(root)?.dataset.entity, "cover.salotto");

  // 2. Switch to a cover on gateway "two" while cover.salotto's card is open
  window.history.pushState(null, "", "/myhome?entry_id=two&tab=calibration&cover=cover.garage");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(8);
  assert.equal(panel._entryId, "two");
  assert.equal(openCard(root)?.dataset.entity, "cover.garage");

  // 3. Navigate to gateway overview (/myhome?entry_id=two without tab) -> closes card and returns to devices
  window.history.pushState(null, "", "/myhome?entry_id=two");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(panel._entryId, "two");
  assert.equal(panel._coverView, "devices");
  assert.equal(openCard(root), null);
});

test("Closing a deep-linked cover card is not undone by refreshes and strips cover param so browser reload stays on Calibration list", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

  root.querySelector(".cal-page-close").click();
  await tick(8);
  assert.equal(openCard(root), null);
  assert.equal(window.location.search, "?entry_id=one&tab=calibration");

  await panel._refresh();
  await tick(6);
  assert.equal(openCard(root), null);

  // Re-visiting the exact same cover deep-link after closing re-opens the card cleanly
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(8);
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
});

test("Cached panel element re-attached after navigating away re-applies cover and gateway deep-links", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

  // Leave panel to a HA device page (HA's router detaches and caches <myhome-panel>)
  window.history.pushState(null, "", "/config/devices/device/dev-cover-1");
  window.dispatchEvent(new Event("location-changed"));
  panel.remove();
  await tick(6);

  // Click Visit on the exact same cover again -> HA re-attaches cached panel
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  document.body.append(panel);
  await tick(8);
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

  // Leave again and click Gateway Visit (/myhome?entry_id=one) -> opens gateway overview (devices), not calibration
  window.history.pushState(null, "", "/config/devices/device/gw-one");
  window.dispatchEvent(new Event("location-changed"));
  panel.remove();
  await tick(6);

  window.history.pushState(null, "", "/myhome?entry_id=one");
  document.body.append(panel);
  await tick(8);
  assert.equal(panel._view, "entities");
  assert.equal(panel._coverView, "devices");
  assert.equal(openCard(root), null);
});

test("Warm location-changed to gateway overview leaves manual Calibration or Bus Monitor, and respects active wizard _beforeLeave guard", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=one");

  // 1. Manually switch to Calibration tab (no tab= in URL), then click Gateway two overview link -> opens devices overview
  root.querySelector('[data-action="cover-view"][data-id="calibration"]').click();
  await tick(6);
  assert.equal(panel._coverView, "calibration");

  window.history.pushState(null, "", "/myhome?entry_id=two");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(panel._entryId, "two");
  assert.equal(panel._view, "entities");
  assert.equal(panel._coverView, "devices");

  // 2. Switch to Bus Monitor on gateway two, then click Gateway two overview link (same URL) -> returns to entities/devices
  root.querySelector('[data-view="bus"]').click();
  await tick(4);
  assert.equal(panel._view, "bus");

  window.history.pushState(null, "", "/myhome?entry_id=two");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(4);
  assert.equal(panel._view, "entities");
  assert.equal(panel._coverView, "devices");

  // 3. Active calibration wizard guard protects against warm location-changed
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(8);
  let resolveGuard;
  let guardCalls = 0;
  panel._beforeLeave = () => {
    guardCalls += 1;
    return new Promise((resolve) => { resolveGuard = resolve; });
  };
  window.history.pushState(null, "", "/myhome?entry_id=two");
  window.dispatchEvent(new CustomEvent("location-changed"));
  assert.equal(guardCalls, 1);
  assert.equal(panel._entryId, "one");
  assert.equal(panel._coverView, "calibration");
  assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.cucina");

  // Decline -> stays on gateway one Calibration
  resolveGuard(false);
  await tick(4);
  assert.equal(panel._entryId, "one");
  assert.equal(panel._coverView, "calibration");

  // Try again and accept -> proceeds to gateway two overview
  window.history.pushState(null, "", "/myhome?entry_id=two");
  window.dispatchEvent(new CustomEvent("location-changed"));
  assert.equal(guardCalls, 2);
  resolveGuard(true);
  await tick(6);
  assert.equal(panel._entryId, "two");
  assert.equal(panel._coverView, "devices");
  panel._beforeLeave = null;
});

test("Omitted entry_id deep-link switching gateways removes previous Bus Monitor, select-who strips deep-link params, and replace handles open Assign sheet", async () => {
  const { panel, root } = await mountAt("/myhome");
  root.querySelector('[data-view="bus"]').click();
  await tick(4);
  assert.ok(root.querySelector("myhome-panel-bus-monitor"));

  // Omitted entry_id cover on gateway two must tear down gateway one's bus monitor
  window.history.pushState(null, "", "/myhome?tab=calibration&cover=cover.garage");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(8);
  assert.equal(panel._entryId, "two");
  assert.equal(root.querySelector("myhome-panel-bus-monitor"), null);
  assert.equal(openCard(root)?.dataset.entity, "cover.garage");

  // Switching WHO category clears tab & cover params
  root.querySelector('[data-action="select-who"][data-who="all"]').click();
  await tick(4);
  assert.equal(new URL(window.location.href).searchParams.get("tab"), null);
  assert.equal(new URL(window.location.href).searchParams.get("cover"), null);

  // Same-gateway replace while "Assign profile" (_assign) is open replaces it cleanly
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(8);
  const assignBtn = root.querySelector('[data-action="cal-tab-assign"]');
  assert.ok(assignBtn);
  assignBtn.click();
  await tick(4);
  assert.ok(root.querySelector(".cal-assign-page"));

  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(root.querySelector(".cal-assign-page"), null);
  assert.equal(openCard(root)?.dataset.entity, "cover.salotto");
});

test("Switching tabs or gateways clears tab/cover deep-link query params on panel URLs only", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

  // Close card then switch to Devices cover-view -> cleans tab & cover, keeps entry_id
  root.querySelector(".cal-page-close").click();
  await tick(6);
  root.querySelector('[data-action="cover-view"][data-id="devices"]').click();
  await tick(4);
  assert.equal(window.location.search, "?entry_id=one");

  // Re-enter deep link then switch to Bus Monitor -> cleans tab & cover
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  root.querySelector('[data-view="bus"]').click();
  await tick(4);
  assert.equal(window.location.search, "?entry_id=one");

  // Re-enter deep link then select gateway "two" -> updates entry_id and strips tab/cover
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  panel._selectGateway("two");
  await tick(4);
  assert.equal(window.location.search, "?entry_id=two");

  // Non-panel URL is never mutated by _clearDeepLinkParams
  window.history.replaceState(null, "", "/config/devices/device/dev-cover-1?tab=calibration&cover=cover.cucina");
  panel._clearDeepLinkParams();
  assert.equal(window.location.pathname, "/config/devices/device/dev-cover-1");
  assert.equal(window.location.search, "?tab=calibration&cover=cover.cucina");
});

test("Unknown cover, unknown entry_id, unknown tab, and cover without tab=calibration degrade gracefully", async () => {
  // Unknown cover on valid gateway -> Calibration tab opens cleanly without a card
  const first = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.does_not_exist");
  assert.equal(first.panel._coverView, "calibration");
  assert.equal(openCard(first.root), null);
  first.panel.remove();

  // Unknown entry_id -> gatewayNotFound error shown, no crash
  const second = await mountAt("/myhome?entry_id=missing&tab=calibration&cover=cover.cucina");
  assert.ok(second.root.getElementById("error").textContent.length > 0);
  assert.equal(openCard(second.root), null);
  second.panel.remove();

  // Unknown tab and bare cover param without tab=calibration -> stays on devices overview
  const third = await mountAt("/myhome?entry_id=one&tab=unknown&cover=cover.cucina");
  assert.equal(third.panel._coverView, "devices");
  assert.equal(openCard(third.root), null);
  third.panel.remove();

  const fourth = await mountAt("/myhome?entry_id=one&cover=cover.cucina");
  assert.equal(fourth.panel._coverView, "devices");
  assert.equal(openCard(fourth.root), null);
});

test("_guardedLocation protects an active calibration guard across deep-link URLs and restores query params while asking", async () => {
  const { panel } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  let resolveGuard;
  let guardCalls = 0;
  panel._beforeLeave = () => {
    guardCalls += 1;
    return new Promise((resolve) => { resolveGuard = resolve; });
  };

  // Simulate Back/Forward to a different panel query while wizard guard is active
  window.history.pushState(null, "", "/myhome?entry_id=one");
  panel._guardedLocation();
  assert.equal(guardCalls, 1);
  // While waiting for confirmation, URL is restored back to the full deep-link query
  const restored = new URL(window.location.href);
  assert.equal(restored.searchParams.get("entry_id"), "one");
  assert.equal(restored.searchParams.get("tab"), "calibration");
  assert.equal(restored.searchParams.get("cover"), "cover.cucina");

  // User refuses to leave -> stays on calibration
  resolveGuard(false);
  await tick(4);
  assert.equal(panel._coverView, "calibration");
});

async function mountRealWizardAt(urlPath, { preserveHistory = false } = {}) {
  if (!preserveHistory) window.history.replaceState(null, "", urlPath);
  const data = baseInventory();
  const oneOverview = {
    entry_id: "one", revision: 1,
    capabilities: { profile_management: true, profile_assignment: true },
    profiles: [{ id: "p1", name: "Alluminio", opening_time: 20, closing_time: 22, assigned_to: ["cover.cucina"] }],
    covers: [
      {
        entity_id: "cover.cucina", name: "Tapparella cucina", available: true, advanced: false, overrides: {},
        effective: { opening: { value: 20, origin: "default" }, closing: { value: 22, origin: "default" } },
        precision: "none",
      },
      {
        entity_id: "cover.salotto", name: "Tapparella salotto", available: true, advanced: false, overrides: {},
        effective: { opening: { value: 18, origin: "default" }, closing: { value: 19, origin: "default" } },
        precision: "none",
      },
    ],
  };
  const backend = createFakeBackend({ inventory: data, overview: oneOverview });
  const origCallWS = backend.hass.callWS;
  backend.hass.callWS = async (message) => {
    if (message.type === "myhome/cover_profiles/overview" && message.entry_id === "two") {
      return overviewFor("two");
    }
    if (message.type === "myhome/cover_profiles/read" && message.entry_id === "two") {
      return { session: null };
    }
    return origCallWS(message);
  };
  const panel = document.createElement("myhome-panel");
  panel.panel = { url_path: "myhome" };
  panel.hass = backend.hass;
  document.body.append(panel);
  await tick(10);
  panel._calibrationTab.useWizard(new CalibrationWizard({ stageMs: 0, guardMs: 0, previews: true }));
  return { panel, root: panel.shadowRoot, backend };
}

async function openLiveWizardAtRest(panel, root, backend, entityId = "cover.cucina") {
  const tab = root.getElementById("cover-calibration-tab");
  const item = panel._calibrationTab._covers().find((entry) => entry.cover.entity_id === entityId);
  assert.ok(item, `cover ${entityId} loaded in CalibrationTab`);
  panel._calibrationTab._openWizard({ start: "path", item });
  await tick(6);
  const wiz = () => tab.querySelector(".wiz");
  // Start basic calibration session and finish first positioning so session is live at rest (C-11 / A-06)
  const slatsNo = wiz().querySelector('input[name="slats"][value="no"]');
  if (slatsNo) {
    slatsNo.checked = true;
    slatsNo.dispatchEvent(new Event("change", { bubbles: true }));
    await tick(4);
  }
  const begin = wiz().querySelector('.wiz-frame [data-wiz="begin"]');
  assert.ok(begin && !begin.disabled, "begin button enabled");
  begin.click();
  await tick(6);
  if (backend.session?.phase === "rehoming" || backend.session?.phase === "starting_close") {
    backend.started();
    backend.tick(30);
    backend.emit();
    await tick(4);
    const endpoint = wiz().querySelector('.wiz-frame [data-wiz="endpoint"]');
    if (endpoint && !endpoint.disabled) {
      endpoint.click();
      await tick(4);
    }
    backend.stopped();
    await tick(6);
  }
  assert.equal(panel._calibrationTab._mode.kind, "wizard");
  assert.ok(backend.session, "live session started");
}

test("Real calibration wizard (_mode.kind === 'wizard') exits cleanly and opens cross-gateway cover deep-link after confirmation", async () => {
  const { panel, root, backend } = await mountRealWizardAt("/myhome?entry_id=one&tab=calibration");
  await openLiveWizardAtRest(panel, root, backend, "cover.cucina");

  // Cross-gateway cover deep-link while live wizard is open asks before leaving
  window.history.pushState(null, "", "/myhome?entry_id=two&tab=calibration&cover=cover.garage");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);

  const navDialog = root.querySelector(".wiz-nav-dialog");
  assert.ok(navDialog && !navDialog.hidden, "wizard leave confirmation dialog shown");
  assert.equal(panel._entryId, "one");
  assert.equal(panel._calibrationTab._mode.kind, "wizard");
  assert.equal(window.location.search, "?entry_id=one&tab=calibration");

  // Stay keeps wizard open on gateway one
  navDialog.querySelector('[data-wiz="nav-stay"]').click();
  await tick(6);
  assert.equal(panel._entryId, "one");
  assert.equal(panel._calibrationTab._mode.kind, "wizard");
  assert.equal(openCard(root), null);

  // Try again and choose "Leave and resume later" -> sends detach(keep=true), switches to gateway two, opens cover.garage
  window.history.pushState(null, "", "/myhome?entry_id=two&tab=calibration&cover=cover.garage");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  root.querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click();
  await tick(12);

  assert.equal(panel._entryId, "two");
  assert.equal(panel._coverView, "calibration");
  assert.equal(panel._calibrationTab._mode.kind, "list");
  assert.equal(root.querySelector(".wiz"), null);
  assert.equal(openCard(root)?.dataset.entity, "cover.garage");
  assert.ok(
    backend.calls.some((msg) => msg.type === "myhome/cover_calibration/action" && msg.action === "detach" && msg.keep === true),
    "detach(keep=true) sent for resumed session",
  );
});

test("Real calibration wizard (_mode.kind === 'wizard') closes on same-gateway cover and list deep-links", async () => {
  const { panel, root, backend } = await mountRealWizardAt("/myhome?entry_id=one&tab=calibration");
  await openLiveWizardAtRest(panel, root, backend, "cover.cucina");

  // 1. Same-gateway cover deep-link while wizard is open -> confirm "Leave without saving" -> closes wizard & opens cover.salotto
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(root.querySelector(".wiz-nav-dialog")?.hidden, false);

  root.querySelector('.wiz-nav-dialog [data-wiz="nav-discard"]').click();
  await tick(12);

  assert.equal(panel._entryId, "one");
  assert.equal(panel._coverView, "calibration");
  assert.equal(panel._calibrationTab._mode.kind, "list");
  assert.equal(root.querySelector(".wiz"), null);
  assert.equal(openCard(root)?.dataset.entity, "cover.salotto");
  assert.ok(
    backend.calls.some((msg) => msg.type === "myhome/cover_calibration/action" && msg.action === "cancel"),
    "cancel sent on nav-discard",
  );

  // Close cover.salotto card so URL is ?entry_id=one&tab=calibration, then re-open real wizard on same URL
  root.querySelector(".cal-page-close").click();
  await tick(10);
  assert.equal(window.location.search, "?entry_id=one&tab=calibration");
  await openLiveWizardAtRest(panel, root, backend, "cover.cucina");

  // 2. Same-gateway list deep-link (/myhome?entry_id=one&tab=calibration, exact same URL) asks guard & closes wizard back to list
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(root.querySelector(".wiz-nav-dialog")?.hidden, false);

  root.querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click();
  await tick(12);

  assert.equal(panel._entryId, "one");
  assert.equal(panel._coverView, "calibration");
  assert.equal(panel._calibrationTab._mode.kind, "list");
  assert.equal(root.querySelector(".wiz"), null);
  assert.equal(openCard(root), null);

  // 3. Same-gateway cover deep-link with "Leave and resume later" (nav-later) sends detach(keep=true), closes wizard & opens cover.salotto
  await openLiveWizardAtRest(panel, root, backend, "cover.cucina");
  const detachCountBefore = backend.calls.filter(
    (msg) => msg.type === "myhome/cover_calibration/action" && msg.action === "detach" && msg.keep === true,
  ).length;
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(root.querySelector(".wiz-nav-dialog")?.hidden, false);

  root.querySelector('.wiz-nav-dialog [data-wiz="nav-later"]').click();
  await tick(12);

  assert.equal(panel._entryId, "one");
  assert.equal(panel._coverView, "calibration");
  assert.equal(panel._calibrationTab._mode.kind, "list");
  assert.equal(root.querySelector(".wiz"), null);
  assert.equal(openCard(root)?.dataset.entity, "cover.salotto");
  const detachCountAfter = backend.calls.filter(
    (msg) => msg.type === "myhome/cover_calibration/action" && msg.action === "detach" && msg.keep === true,
  ).length;
  assert.equal(detachCountAfter, detachCountBefore + 1, "detach(keep=true) sent on same-gateway nav-later");
});

test("Real pre-session calibration wizard (beforeLeave returns null) closes cleanly on same-gateway and cross-gateway cover deep-links", async () => {
  const { panel, root } = await mountRealWizardAt("/myhome?entry_id=one&tab=calibration");
  const item = panel._calibrationTab._covers().find((entry) => entry.cover.entity_id === "cover.cucina");
  panel._calibrationTab._openWizard({ start: "path", item });
  await tick(6);
  assert.equal(panel._calibrationTab._mode.kind, "wizard");

  // Same-gateway cover deep-link without an active session closes wizard immediately and opens cover.salotto
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(10);
  assert.equal(panel._calibrationTab._mode.kind, "list");
  assert.equal(root.querySelector(".wiz"), null);
  assert.equal(openCard(root)?.dataset.entity, "cover.salotto");

  // Re-open pre-session wizard, then omitted-entry_id cross-gateway deep-link opens cover.garage
  panel._calibrationTab._openWizard({ start: "path", item });
  await tick(6);
  assert.equal(panel._calibrationTab._mode.kind, "wizard");
  window.history.pushState(null, "", "/myhome?tab=calibration&cover=cover.garage");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(12);
  assert.equal(panel._entryId, "two");
  assert.equal(panel._calibrationTab._mode.kind, "list");
  assert.equal(root.querySelector(".wiz"), null);
  assert.equal(openCard(root)?.dataset.entity, "cover.garage");
});

test("Same-gateway tab=calibration without cover closes open cover card and assign sheet on both location-changed and popstate", async () => {
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

  // 1. location-changed to tab=calibration without cover closes cover card
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(panel._coverView, "calibration");
  assert.equal(openCard(root), null);
  assert.equal(panel._calibrationTab._page, null);

  // 2. Card manually opened while URL is already ?entry_id=one&tab=calibration closes on same-URL location-changed
  root.querySelector('.cal-row[data-entity="cover.cucina"] [data-action="cal-tab-toggle"]').click();
  await tick(6);
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(openCard(root), null);
  assert.equal(panel._calibrationTab._page, null);

  // 3. Assign sheet open -> location-changed to tab=calibration without cover closes assign sheet
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  root.querySelector('[data-action="cal-tab-assign"]').click();
  await tick(4);
  assert.ok(root.querySelector(".cal-assign-page"));
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(root.querySelector(".cal-assign-page"), null);
  assert.equal(openCard(root), null);
  assert.equal(panel._calibrationTab._assign, null);

  // 4. popstate from cover deep-link to tab=calibration without cover closes cover card
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration");
  window.dispatchEvent(new window.PopStateEvent("popstate", { state: null }));
  await tick(6);
  assert.equal(openCard(root), null);
  assert.equal(panel._calibrationTab._page, null);

  // 5. popstate while assign sheet is open closes assign sheet
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  root.querySelector('[data-action="cal-tab-assign"]').click();
  await tick(4);
  assert.ok(root.querySelector(".cal-assign-page"));
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration");
  window.dispatchEvent(new window.PopStateEvent("popstate", { state: null }));
  await tick(6);
  assert.equal(root.querySelector(".cal-assign-page"), null);
  assert.equal(panel._calibrationTab._assign, null);
  assert.equal(panel._calibrationTab._page, null);

  // 6. Unknown cover while a card is already open closes the stale card cleanly
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.does_not_exist");
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(openCard(root), null);
});

test("_guardedLocation('location') deduplicates concurrent location-changed events while _beforeLeave is pending", async () => {
  const { panel } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  let resolveGuard;
  let guardCalls = 0;
  panel._beforeLeave = () => {
    guardCalls += 1;
    return new Promise((resolve) => { resolveGuard = resolve; });
  };

  // First location-changed opens the prompt and restores current URL
  window.history.pushState(null, "", "/myhome?entry_id=two");
  window.dispatchEvent(new CustomEvent("location-changed"));
  assert.equal(guardCalls, 1);
  assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.cucina");

  // Second location-changed while first prompt is still pending must NOT re-invoke _beforeLeave or hijack target
  window.history.pushState(null, "", "/myhome?entry_id=two&tab=calibration&cover=cover.garage");
  window.dispatchEvent(new CustomEvent("location-changed"));
  assert.equal(guardCalls, 1);
  assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.cucina");

  // Declining first prompt keeps current view and releases the lock so a later location-changed asks again
  resolveGuard(false);
  await tick(4);
  assert.equal(panel._entryId, "one");
  assert.equal(panel._coverView, "calibration");
  assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.cucina");

  // Next location-changed asks again; a concurrent duplicate is still deduplicated; accepting navigates to first target
  window.history.pushState(null, "", "/myhome?entry_id=two");
  window.dispatchEvent(new CustomEvent("location-changed"));
  assert.equal(guardCalls, 2);
  window.history.pushState(null, "", "/myhome?entry_id=two&tab=calibration&cover=cover.garage");
  window.dispatchEvent(new CustomEvent("location-changed"));
  assert.equal(guardCalls, 2);

  resolveGuard(true);
  await tick(6);
  assert.equal(panel._entryId, "two");
  assert.equal(panel._coverView, "devices");
  assert.equal(window.location.search, "?entry_id=two");
  assert.equal(panel._locationAsking, null);
  panel._beforeLeave = null;
});

test("_clearDeepLinkCoverOnClose waits for delayed CalibrationTab._layerPop() history.back() popstate before stripping cover param", async () => {
  window.history.replaceState(null, "", "/config/devices/device/dev-cover-1");
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
  assert.ok(window.history.state?.myhomeCalibration != null, "layer history entry active");

  const origOpenPage = panel._calibrationTab._openPage.bind(panel._calibrationTab);
  const openPageCalls = [];
  panel._calibrationTab._openPage = (...args) => {
    openPageCalls.push(args);
    return origOpenPage(...args);
  };

  const origBack = window.history.back.bind(window.history);
  let backCalls = 0;
  let releaseBack;
  const backGate = new Promise((resolve) => { releaseBack = resolve; });
  window.history.back = () => {
    backCalls += 1;
    backGate.then(() => origBack());
  };
  try {
    root.querySelector(".cal-page-close").click();
    // Advance multiple macrotasks BEFORE history.back() settles (would have lost the race with setTimeout(..., 0))
    await tick(6);
    assert.equal(openCard(root), null);
    assert.equal(backCalls, 1);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.cucina");

    // Now let history.back() settle onto the underlying deep-link entry -> popstate fires, cover param stripped, _openPage never re-fires
    releaseBack();
    await tick(8);
    assert.equal(openCard(root), null);
    assert.deepEqual(openPageCalls, [], "_openPage must not re-fire when delayed history.back() settles");
    assert.equal(window.history.state?.myhomeCalibration, undefined);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");

    // Re-open via warm deep-link and close with Escape under a real 20 ms async history.back() delay
    window.history.back = origBack;
    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(8);
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    openPageCalls.length = 0;

    window.history.back = () => {
      setTimeout(() => origBack(), 20);
    };
    const tabHost = root.getElementById("cover-calibration-tab");
    tabHost.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    await new Promise((resolve) => setTimeout(resolve, 60));
    await tick(6);
    assert.equal(openCard(root), null);
    assert.deepEqual(openPageCalls, [], "_openPage must not re-fire on Escape close with 20 ms delayed history.back()");
    assert.equal(window.history.state?.myhomeCalibration, undefined);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
  } finally {
    window.history.back = origBack;
    panel._calibrationTab._openPage = origOpenPage;
  }
});

test("Same-URL location-changed without pushState on unknown ?cover= pops wizard synthetic layer cleanly", async () => {
  window.history.replaceState(null, "", "/config/devices/device/dev-cover-1");
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.does_not_exist");
  const { panel, root, backend } = await mountRealWizardAt(
    "/myhome?entry_id=one&tab=calibration&cover=cover.does_not_exist",
  );
  const tab = panel._calibrationTab;
  assert.equal(openCard(root), null);
  assert.equal(tab._layer, null);

  // 1. Pre-session wizard opened while URL already holds unknown ?cover=, then same-URL location-changed without pushState
  const item = tab._covers().find((entry) => entry.cover.entity_id === "cover.cucina");
  assert.ok(item);
  tab._openWizard({ start: "path", item });
  await tick(6);
  assert.equal(tab._mode.kind, "wizard");
  assert.ok(tab._layer != null, "wizard pushed synthetic layer");
  assert.equal(window.history.state?.myhomeCalibration, tab._layer);

  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(10);
  assert.equal(tab._mode.kind, "list");
  assert.equal(root.querySelector(".wiz"), null);
  assert.equal(openCard(root), null);
  assert.equal(tab._pendingCover, null);
  assert.equal(tab._layer, null, "orphaned synthetic layer popped when pending cover is unknown");
  assert.equal(window.history.state?.myhomeCalibration, undefined);

  // 2. Live wizard (active session at rest) on unknown ?cover= -> nav-discard closes wizard and pops synthetic layer
  await openLiveWizardAtRest(panel, root, backend, "cover.cucina");
  assert.ok(tab._layer != null);
  assert.equal(window.history.state?.myhomeCalibration, tab._layer);

  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(6);
  assert.equal(root.querySelector(".wiz-nav-dialog")?.hidden, false);

  root.querySelector('.wiz-nav-dialog [data-wiz="nav-discard"]').click();
  await tick(12);
  assert.equal(tab._mode.kind, "list");
  assert.equal(root.querySelector(".wiz"), null);
  assert.equal(openCard(root), null);
  assert.equal(tab._layer, null, "orphaned synthetic layer popped after live wizard nav-discard");
  assert.equal(window.history.state?.myhomeCalibration, undefined);

  // Next Back press leaves /myhome immediately instead of being swallowed by an orphaned layer entry
  window.history.back();
  await tick(6);
  assert.equal(window.location.pathname, "/config/devices/device/dev-cover-1");
});

test("Same-URL location-changed without pushState on valid ?cover= reuses wizard synthetic layer and dismissOverlay cleans orphan layer", async () => {
  window.history.replaceState(null, "", "/config/devices/device/dev-cover-1");
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  const { panel, root } = await mountRealWizardAt(
    "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
  );
  const tab = panel._calibrationTab;
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
  const layerId = tab._layer;
  assert.ok(layerId != null);

  // Open wizard over the deep-linked card (reuses same layer)
  const item = tab._covers().find((entry) => entry.cover.entity_id === "cover.cucina");
  tab._openWizard({ start: "path", item });
  await tick(6);
  assert.equal(tab._mode.kind, "wizard");
  assert.equal(tab._layer, layerId);

  // Same-URL location-changed without pushState transitions wizard -> cover.cucina card reusing the same layer
  window.dispatchEvent(new CustomEvent("location-changed"));
  await tick(10);
  assert.equal(tab._mode.kind, "list");
  assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
  assert.equal(tab._layer, layerId, "valid cover card reuses the preserved synthetic layer");
  assert.equal(window.history.state?.myhomeCalibration, layerId);

  // Closing the card pops the reused layer and strips ?cover=
  root.querySelector(".cal-page-close").click();
  await tick(10);
  assert.equal(openCard(root), null);
  assert.equal(tab._layer, null);
  assert.equal(window.history.state?.myhomeCalibration, undefined);
  assert.equal(window.location.search, "?entry_id=one&tab=calibration");

  // dismissOverlay() also cleans up a dangling _layer with no open overlay
  tab._layerPush();
  assert.ok(tab._layer != null);
  assert.equal(tab.dismissOverlay(), true);
  await tick(6);
  assert.equal(tab._layer, null);
  assert.equal(window.history.state?.myhomeCalibration, undefined);
});

test("Warm deep-link during animated _closePage() fade cancels close timer for same cover, different cover, and assign sheet", async () => {
  const prevGlobalMM = globalThis.matchMedia;
  const prevWindowMM = window.matchMedia;
  const animatedMM = (query) => ({
    matches: query === "(min-width: 0px)",
    media: query,
    addEventListener() {},
    removeEventListener() {},
  });
  globalThis.matchMedia = animatedMM;
  window.matchMedia = animatedMM;
  try {
    const { root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

    // 1. Closing cover.cucina then re-targeting cover.cucina during the 160 ms fade cancels close and keeps card open
    root.querySelector(".cal-page-close").click();
    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.equal(root.querySelector("dialog.cal-page-dialog")?.classList.contains("is-leaving"), true);
    window.dispatchEvent(new CustomEvent("location-changed"));
    await new Promise((resolve) => setTimeout(resolve, 260));
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    assert.equal(root.querySelector("dialog.cal-page-dialog")?.classList.contains("is-leaving"), false);

    // 2. Closing cover.cucina then deep-linking to cover.salotto during the fade keeps cover.salotto open
    root.querySelector(".cal-page-close").click();
    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.equal(root.querySelector("dialog.cal-page-dialog")?.classList.contains("is-leaving"), true);
    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await new Promise((resolve) => setTimeout(resolve, 400));
    assert.equal(openCard(root)?.dataset.entity, "cover.salotto");
    assert.equal(root.querySelector("dialog.cal-page-dialog")?.classList.contains("is-leaving"), false);

    // 3. Closing an assign sheet then deep-linking to cover.cucina during the fade keeps cover.cucina open
    root.querySelector('[data-action="cal-tab-assign"]').click();
    await tick(4);
    assert.ok(root.querySelector(".cal-assign-page"));
    root.querySelector('[data-action="cal-tab-assign-close"]').click();
    await new Promise((resolve) => setTimeout(resolve, 40));
    assert.equal(root.querySelector("dialog.cal-page-dialog")?.classList.contains("is-leaving"), true);
    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await new Promise((resolve) => setTimeout(resolve, 400));
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

    // 4. Normal close without an interrupting deep-link still completes after the fade
    root.querySelector(".cal-page-close").click();
    await new Promise((resolve) => setTimeout(resolve, 260));
    assert.equal(openCard(root), null);
  } finally {
    globalThis.matchMedia = prevGlobalMM;
    window.matchMedia = prevWindowMM;
  }
});

test("Refused nav-discard cancel on same-URL and replaceState deep-links reuses or unmarks pending layer pop without stacking duplicates", async () => {
  window.history.replaceState(null, "", "/config/devices/device/dev-cover-1");
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  const { panel, root, backend } = await mountRealWizardAt(
    "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
  );
  const tab = panel._calibrationTab;
  await openLiveWizardAtRest(panel, root, backend, "cover.cucina");
  const layer0 = tab._layer;
  assert.ok(layer0 != null);
  assert.equal(window.history.state?.myhomeCalibration, layer0);

  // Force cancel action to fail so _navDiscard() invokes _navAnswer(true); _finish() synchronously
  const origCallWS = backend.hass.callWS;
  backend.hass.callWS = async (message) => {
    if (message.type === "myhome/cover_calibration/action" && message.action === "cancel") {
      throw Object.assign(new Error("connection lost"), { code: "connection_lost" });
    }
    return origCallWS(message);
  };
  try {
    // 1. Same-URL location-changed without pushState reuses layer0 instead of stacking a second layer
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(6);
    assert.equal(root.querySelector(".wiz-nav-dialog")?.hidden, false);
    root.querySelector('.wiz-nav-dialog [data-wiz="nav-discard"]').click();
    await tick(12);
    assert.equal(tab._mode.kind, "list");
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    assert.equal(tab._layer, layer0, "pending layer pop adopted instead of stacking duplicate layer");
    assert.equal(window.history.state?.myhomeCalibration, layer0);

    // Closing card pops layer0 cleanly back to pre-layer state (not an orphaned myhomeCalibration entry)
    root.querySelector(".cal-page-close").click();
    await tick(12);
    assert.equal(openCard(root), null);
    assert.equal(tab._layer, null);
    assert.equal(window.history.state?.myhomeCalibration, undefined);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");

    // Next Back leaves /myhome immediately
    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/config/devices/device/dev-cover-1");

    // 2. replaceState changing URL while preserving history.state unmarks stale layer before pushing new layer
    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(10);
    await openLiveWizardAtRest(panel, root, backend, "cover.cucina");
    const layer1 = tab._layer;
    window.history.replaceState(window.history.state, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(6);
    assert.equal(root.querySelector(".wiz-nav-dialog")?.hidden, false);
    root.querySelector('.wiz-nav-dialog [data-wiz="nav-discard"]').click();
    await tick(12);
    assert.equal(openCard(root)?.dataset.entity, "cover.salotto");
    assert.notEqual(tab._layer, layer1);
    assert.equal(window.history.state?.myhomeCalibration, tab._layer);
    root.querySelector(".cal-page-close").click();
    await tick(12);
    assert.equal(openCard(root), null);
    assert.equal(window.history.state?.myhomeCalibration, undefined);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
  } finally {
    backend.hass.callWS = origCallWS;
  }
});

test("Mid-run live wizard (stop-drop) with animations enabled and removed-gateway requestCover / _openPendingWizard settle cleanly", async () => {
  const prevGlobalMM = globalThis.matchMedia;
  const prevWindowMM = window.matchMedia;
  const animatedMM = (query) => ({
    matches: query === "(min-width: 0px)",
    media: query,
    addEventListener() {},
    removeEventListener() {},
  });
  globalThis.matchMedia = animatedMM;
  window.matchMedia = animatedMM;
  try {
    const { panel, root, backend } = await mountRealWizardAt("/myhome?entry_id=one&tab=calibration");
    const tab = panel._calibrationTab;
    await openLiveWizardAtRest(panel, root, backend, "cover.cucina");
    const tabHost = root.getElementById("cover-calibration-tab");
    tabHost.querySelector(".wiz-actions .wiz-action.primary:not(:disabled)")?.click();
    await tick(6);
    backend.started();
    await tick(4);
    assert.equal(backend.session?.phase, "opening");

    // Warm same-gateway cover deep-link stops and cancels mid-run wizard, then keeps cover.salotto open past fade window
    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await new Promise((resolve) => setTimeout(resolve, 350));
    assert.equal(tab._mode.kind, "list");
    assert.equal(root.querySelector(".wiz"), null);
    assert.equal(openCard(root)?.dataset.entity, "cover.salotto");

    // Removed gateway settles requestCover(..., { replace: true }) and _openPendingWizard() without leaving stuck pending state
    const row = tab._rows.get("one");
    row.data = null;
    row.removed = true;
    assert.equal(tab.requestCover("one", "cover.cucina", { replace: true }), false);
    assert.equal(tab._pendingCover, null);
    tab.dismissOverlay();
    tab._pendingWizard = { entryId: "one", entityId: "cover.cucina" };
    assert.equal(tab._openPendingWizard(), false);
    assert.equal(tab._pendingWizard, null);
  } finally {
    globalThis.matchMedia = prevGlobalMM;
    window.matchMedia = prevWindowMM;
  }
});

/**
 * Mirrors Home Assistant frontend's marked + js-xss (`friendlyAttrValue` / `safeAttrValue("a", "href", ...)` /
 * `escapeAttrValue`) + Shadow DOM `innerHTML` + `isNavigationClick` + `dialog-data-entry-flow` /
 * `make-dialog-manager` / `url-sync-mixin` / `navigate()` flow when clicking a Markdown link inside a Repairs
 * fix-flow dialog (`step-flow-menu` -> `ha-markdown` -> `<a href="/myhome?...">`).
 */
const HA_HTML_ENTITIES = {
  quot: '"',
  amp: "&",
  lt: "<",
  gt: ">",
};

function haFriendlyAttrValue(value) {
  return String(value)
    .replace(/&(quot|amp|lt|gt);|&#x([a-fA-F0-9]+);?|&#([0-9]+);?/g, (_, named, hex, dec) => {
      if (named) return HA_HTML_ENTITIES[named];
      if (hex) return String.fromCharCode(parseInt(hex, 16));
      return String.fromCharCode(parseInt(dec, 10));
    })
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .replace(/[\x00-\x20\x7f]/g, "")
    .trim();
}

function haMarkdownSafeHref(rawHref) {
  const friendly = haFriendlyAttrValue(rawHref);
  if (friendly === "#") return "#";
  if (
    friendly.startsWith("http://") ||
    friendly.startsWith("https://") ||
    friendly.startsWith("mailto:") ||
    friendly.startsWith("tel:") ||
    friendly.startsWith("data:image/") ||
    friendly.startsWith("ftp://") ||
    friendly.startsWith("./") ||
    friendly.startsWith("../") ||
    friendly.startsWith("#") ||
    friendly.startsWith("/")
  ) {
    return friendly.replace(/"/g, "&quot;");
  }
  return "";
}

function haMarkedAnchorHtml(label, rawHref) {
  // Mirrors marked's HTML attribute escaping (`&` -> `&amp;`) passed into js-xss filterXSS
  const encodedHref = String(rawHref)
    .replace(/&/g, "&amp;")
    .replace(/"/g, "&quot;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
  const safeHref = haMarkdownSafeHref(encodedHref);
  const encodedLabel = String(label)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
  return `<a href="${safeHref}">${encodedLabel}</a>`;
}

function haIsNavigationClick(ev) {
  if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey) return undefined;
  const anchor = ev.composedPath().find((node) => node?.tagName === "A");
  if (!anchor || anchor.target || anchor.hasAttribute("download") || anchor.getAttribute("rel") === "external") {
    return undefined;
  }
  let url;
  try {
    url = new URL(anchor.href);
  } catch {
    return undefined;
  }
  if (url.origin !== window.location.origin) return undefined;
  ev.preventDefault();
  return url.pathname + url.search + url.hash;
}

function renderRepairsInitMarkdown(template, placeholders) {
  const localized = template.replace(/\{([a-z_]+)\}/g, (match, key) =>
    Object.prototype.hasOwnProperty.call(placeholders, key) ? String(placeholders[key]) : match,
  );
  assert.equal(/\{[a-z_]+\}/.test(localized), false, `Unresolved placeholder in: ${localized}`);
  const match = localized.match(/\[([^\]]+)\]\(([^)]+)\)/);
  assert.ok(match, `Expected Markdown link in: ${localized}`);
  const anchorHtml = haMarkedAnchorHtml(match[1], match[2]);
  return { localized, label: match[1], rawHref: match[2], safeHref: haMarkdownSafeHref(match[2]), anchorHtml };
}

function buildHaRepairsDialogHarness({ href, label, onDeleteFlow, mountPanel, historyMode = "from" }) {
  // Mirrors Home Assistant's history stack when opening `dialog-data-entry-flow` from `/config/repairs`
  if (historyMode === "null") {
    window.history.replaceState(null, "", "/lovelace/0");
    window.history.pushState(null, "", "/config/repairs");
  } else {
    window.history.replaceState({ root: true }, "", "/lovelace/0");
    window.history.pushState({ from: "/lovelace/0" }, "", "/config/repairs");
  }
  window.history.replaceState({ ...(window.history.state || {}), opensDialog: true }, "", "/config/repairs");
  window.history.pushState({ dialog: "dialog-data-entry-flow" }, "", "/config/repairs");

  const dialog = document.createElement("div");
  dialog.id = "dialog-data-entry-flow";
  const dialogShadow = dialog.attachShadow({ mode: "open" });
  const stepMenu = document.createElement("div");
  const stepShadow = stepMenu.attachShadow({ mode: "open" });
  const md = document.createElement("div");
  const mdShadow = md.attachShadow({ mode: "open" });
  // Assign sanitized marked HTML through innerHTML just like ha-markdown-element
  mdShadow.innerHTML = `<p>${haMarkedAnchorHtml(label, href)}</p>`;
  const anchor = mdShadow.querySelector("a");
  assert.ok(anchor, "ha-markdown rendered <a> element");
  // Mirrors ha-markdown-element TreeWalker: only external hosts get target="_blank"
  if (anchor.host !== document.location.host) {
    anchor.target = "_blank";
    anchor.rel = "noreferrer noopener";
  }
  stepShadow.append(md);
  dialogShadow.append(stepMenu);
  document.body.append(dialog);

  let dialogOpen = true;
  let dialogClosed = false;
  let dialogReopenedOnPop = false;
  let mountedPanel = null;

  const closeDialog = () => {
    if (dialogClosed) return;
    if (dialogOpen) {
      dialogOpen = false;
      return;
    }
    dialogClosed = true;
    onDeleteFlow();
    dialog.remove();
    if (window.history.state?.dialog === "dialog-data-entry-flow") {
      window.history.back();
    }
  };

  const ensureDialogsClosed = async () => {
    while (window.history.state?.dialog) {
      closeDialog();
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
  };

  // Mirrors HA url-sync-mixin popstate behavior: stale { dialog } after close would reopen/cleanup,
  // whereas returning to { opensDialog: true } on /config/repairs must NEVER reopen a closed dialog.
  const onPopState = (ev) => {
    if (dialogClosed && ev.state?.dialog === "dialog-data-entry-flow") {
      dialogReopenedOnPop = true;
    }
  };
  window.addEventListener("popstate", onPopState);

  let navPromise = Promise.resolve();
  const onClick = (ev) => {
    const targetPath = haIsNavigationClick(ev);
    if (!targetPath) return;
    navPromise = (async () => {
      await ensureDialogsClosed();
      const fromPath = window.location.pathname + window.location.search + window.location.hash;
      window.history.pushState(historyMode === "null" ? null : { from: fromPath }, "", targetPath);
      window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
      if (targetPath.startsWith("/myhome")) {
        mountedPanel = await mountPanel();
      }
    })();
  };
  window.addEventListener("click", onClick);

  return {
    anchor,
    isDialogClosed: () => dialogClosed,
    didReopenDialogOnPop: () => dialogReopenedOnPop,
    getPanel: () => mountedPanel,
    waitForNavigation: () => navPromise,
    cleanup: () => {
      window.removeEventListener("click", onClick);
      window.removeEventListener("popstate", onPopState);
      dialog.remove();
    },
  };
}

test("Cutoff Repairs dialog Markdown deep-link click-through (runtime & legacy, all locales) closes dialog, pops history entry, opens cover Calibration view, and returns cleanly to /config/repairs", async () => {
  // Verify js-xss rejects homeassistant://, javascript:, and data:text/html in Markdown while permitting root-relative /myhome?... (including HTML &amp; encoding)
  assert.equal(haMarkdownSafeHref("homeassistant://myhome?entry_id=one&amp;tab=calibration&amp;cover=cover.cucina"), "");
  assert.equal(haMarkdownSafeHref("javascript:alert(1)"), "");
  assert.equal(haMarkdownSafeHref("data:text/html,<script>alert(1)</script>"), "");
  assert.equal(
    haMarkdownSafeHref("/myhome?entry_id=one&amp;tab=calibration&amp;cover=cover.cucina"),
    "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
  );
  assert.equal(
    haMarkedAnchorHtml("open", "homeassistant://myhome?entry_id=one&tab=calibration&cover=cover.cucina"),
    '<a href="">open</a>',
  );
  // Single-pass HTML entity decoding must not double-unescape `&amp;lt;` / `&#38;lt;` while still blocking numeric-entity JS schemes
  assert.equal(haFriendlyAttrValue("/myhome?a=1&amp;lt;2&amp;#38;b=3&quot;"), '/myhome?a=1&lt;2&#38;b=3"');
  assert.equal(haFriendlyAttrValue("&#38;lt;&#x26;gt;"), "&lt;&gt;");
  assert.equal(haMarkdownSafeHref("&#x6a;avascript:alert(1)"), "");
  assert.equal(haMarkdownSafeHref("&#106;avascript:alert(1)"), "");

  const localePaths = [
    "custom_components/myhome/strings.json",
    "custom_components/myhome/translations/en.json",
    "custom_components/myhome/translations/fr.json",
    "custom_components/myhome/translations/it.json",
    "custom_components/myhome/translations/nl.json",
  ];
  const panelUrl = "/myhome?entry_id=one&tab=calibration&cover=cover.cucina";
  const renderedByIssue = {};
  for (const relPath of localePaths) {
    const data = JSON.parse(readFileSync(resolve(REPO_ROOT, relPath), "utf8"));
    for (const [issueKey, placeholders] of [
      ["cover_calibration_cutoff", { name: "Tapparella cucina", seconds: "60.9", limit: "60", panel_url: panelUrl }],
      ["cover_legacy_calibration_cutoff", { name: "Tapparella cucina", down: "60.9", up: "61.0", panel_url: panelUrl }],
    ]) {
      const template = data.issues[issueKey].fix_flow.step.init.description;
      const parsed = renderRepairsInitMarkdown(template, placeholders);
      assert.equal(parsed.rawHref, panelUrl, `${relPath} (${issueKey}) href`);
      assert.equal(parsed.safeHref, panelUrl, `${relPath} (${issueKey}) passes HA Markdown XSS filter`);
      if (relPath.endsWith("strings.json")) renderedByIssue[issueKey] = parsed;
    }
  }

  for (const [issueKey, historyMode] of [
    ["cover_calibration_cutoff", "from"],
    ["cover_legacy_calibration_cutoff", "null"],
  ]) {
    // Saved single-WHO mode on WHO 1 must not hide the WHO 2 Calibration view when arriving from Repairs
    window.localStorage.setItem(
      "myhome-panel-category-view-v1",
      JSON.stringify({ mode: "single", who: "1" }),
    );
    let deleteFlowCalls = 0;
    const harness = buildHaRepairsDialogHarness({
      href: renderedByIssue[issueKey].rawHref,
      label: renderedByIssue[issueKey].label,
      historyMode,
      onDeleteFlow: () => { deleteFlowCalls += 1; },
      mountPanel: async () => {
        const mounted = await mountAt(window.location.pathname + window.location.search, { preserveHistory: true });
        return mounted;
      },
    });
    try {
      assert.equal(harness.anchor.getAttribute("href"), panelUrl, `${issueKey} &amp; decoded cleanly in DOM`);
      assert.equal(harness.anchor.target, "", `${issueKey} link must open in-app without target="_blank"`);

      const clickEvent = new window.MouseEvent("click", {
        bubbles: true,
        composed: true,
        cancelable: true,
        button: 0,
      });
      harness.anchor.dispatchEvent(clickEvent);
      assert.equal(clickEvent.defaultPrevented, true, `${issueKey} click intercepted by HA navigation`);
      await harness.waitForNavigation();
      await tick(8);

      assert.equal(harness.isDialogClosed(), true, `${issueKey} Repairs dialog closed before navigation`);
      assert.equal(deleteFlowCalls, 1, `${issueKey} ephemeral backend repair flow deleted once`);

      const { panel, root } = harness.getPanel();
      assert.equal(panel._entryId, "one");
      assert.equal(panel._view, "entities");
      assert.equal(panel._coverView, "calibration");
      assert.equal(panel._selectedWho, "2");
      assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
      assert.equal(window.history.state?.from, historyMode === "from" ? "/config/repairs" : undefined);
      assert.ok(window.history.state?.myhomeCalibration != null);

      // Closing the cover card leaves Calibration list and strips &cover= while preserving history.state.from
      root.querySelector(".cal-page-close").click();
      await tick(10);
      assert.equal(openCard(root), null);
      assert.equal(window.location.pathname, "/myhome");
      assert.equal(window.location.search, "?entry_id=one&tab=calibration");
      assert.equal(window.history.state?.myhomeCalibration, undefined);
      assert.equal(window.history.state?.from, historyMode === "from" ? "/config/repairs" : undefined);

      // Single Browser Back returns straight to /config/repairs (never reopening the closed Repairs dialog)
      window.history.back();
      await tick(6);
      assert.equal(window.location.pathname, "/config/repairs");
      assert.equal(window.history.state?.dialog, undefined);
      assert.equal(harness.didReopenDialogOnPop(), false);
      panel.remove();
    } finally {
      harness.cleanup();
      document.body.replaceChildren();
      await tick(4);
    }
  }
});

test("Warm re-attach of cached <myhome-panel> from Repairs deep-link and hass.connection reconnect render once into live DOM and preserve #error", async () => {
  // 1. User first visits /myhome, switches to Bus Monitor and types a search query, then leaves to /config/repairs
  const data = baseInventory();
  let holdRefresh = null;
  let resolveRefresh = null;
  const makeHass = (connection) => ({
    language: "en",
    states: {
      "cover.cucina": { state: "open", attributes: { friendly_name: "Tapparella cucina" } },
      "cover.salotto": { state: "closed", attributes: { friendly_name: "Tapparella salotto" } },
    },
    connection,
    callWS: async (message) => {
      if (message.type === "myhome/panel/inventory") {
        if (holdRefresh) await holdRefresh;
        return structuredClone(data);
      }
      if (message.type === "myhome/cover_profiles/overview") {
        return {
          entry_id: message.entry_id,
          revision: 1,
          capabilities: { profile_management: true, profile_assignment: true },
          profiles: [],
          covers: [{
            entity_id: "cover.cucina",
            name: "Tapparella cucina",
            available: true,
            advanced: false,
            overrides: {},
            effective: {
              opening: { value: 24, origin: "native", provenance: { source: "automatic" } },
              closing: { value: 23, origin: "native", provenance: { source: "automatic" } },
            },
          }],
        };
      }
      if (message.type === "myhome/cover_calibration/session_status") return { session: null };
      if (message.type === "myhome/cover_calibration/active_session") return { session: null };
      if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
      return {};
    },
  });
  const conn1 = { subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} };
  window.history.replaceState(null, "", "/myhome?entry_id=one");
  const panel = document.createElement("myhome-panel");
  panel.panel = { url_path: "myhome" };
  panel.hass = makeHass(conn1);
  document.body.append(panel);
  await tick(8);
  const root = panel.shadowRoot;
  root.querySelector('[data-view="bus"]').click();
  panel._filters.query = "lamp";
  await tick(4);
  assert.equal(panel._view, "bus");

  // Navigate away to /config/repairs and detach cached panel
  window.history.pushState({ from: "/myhome?entry_id=one" }, "", "/config/repairs");
  panel.remove();
  assert.equal(panel._leftPanel, true);

  // Track CalibrationTab.show calls and scrollIntoView targets during warm re-attach
  const origShow = panel._calibrationTab.show.bind(panel._calibrationTab);
  const showHosts = [];
  panel._calibrationTab.show = (ctx) => {
    showHosts.push(ctx.host);
    return origShow(ctx);
  };
  const origScroll = window.HTMLElement.prototype.scrollIntoView;
  const scrollTargets = [];
  window.HTMLElement.prototype.scrollIntoView = function scrollSpy(...args) {
    scrollTargets.push(this);
    return origScroll?.apply(this, args);
  };
  const harness = buildHaRepairsDialogHarness({
    href: "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
    label: "open the MyHOME panel",
    onDeleteFlow: () => {},
    mountPanel: async () => {
      // Simulate HA passing updated route before re-attaching cached element
      panel.route = { path: "/myhome" };
      document.body.append(panel);
      await tick(8);
      return { panel, root: panel.shadowRoot };
    },
  });
  try {
    harness.anchor.dispatchEvent(new window.MouseEvent("click", { bubbles: true, composed: true, cancelable: true, button: 0 }));
    await harness.waitForNavigation();
    await tick(8);

    const liveHost = root.getElementById("cover-calibration-tab");
    assert.ok(liveHost, "live Calibration tab host mounted");
    assert.equal(showHosts.length, 1, "warm re-attach must mount CalibrationTab.show once (not on stale pre-shell host)");
    assert.equal(showHosts[0], liveHost, "CalibrationTab.show mounted into live shadow DOM host");
    assert.equal(scrollTargets.length, 1, "scrollIntoView called once during warm re-attach");
    assert.equal(scrollTargets[0], liveHost, "scrollIntoView called on live host, not a destroyed pre-shell host");
    assert.equal(scrollTargets[0].isConnected, true);
    assert.equal(root.querySelector('[data-view="entities"]')?.getAttribute("aria-pressed"), "true");
    assert.equal(root.querySelector('[data-view="bus"]')?.getAttribute("aria-pressed"), "false");
    assert.equal(root.getElementById("search")?.value, "");
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

    // 2. Reconnect hass.connection while deep-link is active -> single live mount and live scrollIntoView
    showHosts.length = 0;
    scrollTargets.length = 0;
    const conn2 = { subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} };
    panel.hass = makeHass(conn2);
    await tick(8);
    const liveAfterReconnect = root.getElementById("cover-calibration-tab");
    assert.equal(showHosts.length, 1, "connection reconnect mounts CalibrationTab.show once");
    assert.equal(showHosts[0], liveAfterReconnect);
    assert.equal(scrollTargets.length, 1);
    assert.equal(scrollTargets[0], liveAfterReconnect);
    assert.equal(scrollTargets[0].isConnected, true);
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

    // Closing cover card strips &cover= and single Back returns cleanly to /config/repairs
    root.querySelector(".cal-page-close").click();
    await tick(10);
    assert.equal(openCard(root), null);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/config/repairs");
    assert.equal(harness.didReopenDialogOnPop(), false);

    // 3. Warm re-attach to unknown entry_id must show #error immediately BEFORE async _refresh() completes
    panel.remove();
    holdRefresh = new Promise((resolve) => { resolveRefresh = resolve; });
    window.history.pushState({ from: "/config/repairs" }, "", "/myhome?entry_id=unknown_gw&tab=calibration&cover=cover.cucina");
    document.body.append(panel);
    const errEl = root.getElementById("error");
    assert.equal(errEl.hidden, false, "unknown gateway #error must survive _start() shell build immediately");
    assert.ok(errEl.textContent.length > 0, "unknown gateway #error text populated immediately");
    resolveRefresh();
    holdRefresh = null;
    await tick(6);
    assert.equal(root.getElementById("error").hidden, false);
  } finally {
    if (resolveRefresh) resolveRefresh();
    window.HTMLElement.prototype.scrollIntoView = origScroll;
    panel._calibrationTab.show = origShow;
    harness.cleanup();
    panel.remove();
    document.body.replaceChildren();
    await tick(4);
  }
});

test("Cutoff Repairs dialog click-through targets specific multi-unit OpenZigBee cover and handles temporarily unavailable cover", async () => {
  const zbInventory = {
    version: "2.1.0b1",
    panel_version: "0.43.0",
    gateways: [
      { entry_id: "zb", title: "ZigBee 3578", model: "3578", serial_port: "/dev/ttyUSB0", state: "loaded", connected: true, monitor_available: true, has_cover_profiles: true },
    ],
    areas: [],
    devices: [
      { id: "dev-zigbee-1", entry_ids: ["zb"], name: "Dual ZigBee Shutter", area_id: null, model: "067726" },
    ],
    entities: [
      { entity_id: "cover.zigbee_u1", unique_id: "00:03:50:00:00:01:02:bb-2-700080201#9", entry_id: "zb", device_id: "dev-zigbee-1", domain: "cover", who: "2", where: "700080201#9", name: "ZigBee Unit 1", available: true },
      { entity_id: "cover.zigbee_u2", unique_id: "00:03:50:00:00:01:02:bb-2-700080202#9", entry_id: "zb", device_id: "dev-zigbee-1", domain: "cover", who: "2", where: "700080202#9", name: "ZigBee Unit 2", available: true },
      { entity_id: "cover.zigbee_offline", unique_id: "00:03:50:00:00:01:02:bb-2-700080203#9", entry_id: "zb", device_id: "dev-zigbee-1", domain: "cover", who: "2", where: "700080203#9", name: "ZigBee Offline", available: false },
    ],
  };
  const mountZbPanel = async () => {
    const hass = {
      language: "en",
      states: {
        "cover.zigbee_u1": { state: "open", attributes: { friendly_name: "ZigBee Unit 1" } },
        "cover.zigbee_u2": { state: "closed", attributes: { friendly_name: "ZigBee Unit 2" } },
        "cover.zigbee_offline": { state: "unavailable", attributes: { friendly_name: "ZigBee Offline" } },
      },
      connection: {
        subscribeMessage: async () => () => {},
        subscribeEvents: async () => () => {},
      },
      callWS: async (message) => {
        if (message.type === "myhome/panel/inventory") return structuredClone(zbInventory);
        if (message.type === "myhome/cover_profiles/overview" && message.entry_id === "zb") {
          return {
            entry_id: "zb",
            revision: 1,
            capabilities: { profile_management: true, profile_assignment: true },
            profiles: [],
            covers: [
              {
                entity_id: "cover.zigbee_u1",
                name: "ZigBee Unit 1",
                available: true,
                advanced: false,
                overrides: {},
                effective: {
                  opening: { value: 24.0, origin: "native", provenance: { source: "automatic" } },
                  closing: { value: 22.0, origin: "native", provenance: { source: "automatic" } },
                },
              },
              {
                entity_id: "cover.zigbee_u2",
                name: "ZigBee Unit 2",
                available: true,
                advanced: false,
                overrides: {},
                effective: {
                  opening: { value: 60.9, origin: "native", provenance: { source: "automatic" } },
                  closing: { value: 61.0, origin: "native", provenance: { source: "automatic" } },
                },
              },
              {
                entity_id: "cover.zigbee_offline",
                name: "ZigBee Offline",
                available: false,
                advanced: false,
                overrides: {},
                effective: {
                  opening: { value: 60.8, origin: "native", provenance: { source: "automatic" } },
                  closing: { value: 60.7, origin: "native", provenance: { source: "automatic" } },
                },
              },
            ],
          };
        }
        if (message.type === "myhome/cover_calibration/session_status") return { session: null };
        if (message.type === "myhome/cover_calibration/active_session") return { session: null };
        if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
        return {};
      },
    };
    const panel = document.createElement("myhome-panel");
    panel.panel = { url_path: "myhome" };
    panel.hass = hass;
    document.body.append(panel);
    await tick(8);
    return { panel, root: panel.shadowRoot };
  };

  for (const [targetEntity, historyMode] of [
    ["cover.zigbee_u2", "null"],
    ["cover.zigbee_offline", "from"],
  ]) {
    const harness = buildHaRepairsDialogHarness({
      href: `/myhome?entry_id=zb&tab=calibration&cover=${targetEntity}`,
      label: "open the MyHOME panel",
      historyMode,
      onDeleteFlow: () => {},
      mountPanel: mountZbPanel,
    });
    try {
      harness.anchor.dispatchEvent(new window.MouseEvent("click", { bubbles: true, composed: true, cancelable: true, button: 0 }));
      await harness.waitForNavigation();
      await tick(8);
      const { panel, root } = harness.getPanel();
      assert.equal(panel._entryId, "zb");
      assert.equal(panel._coverView, "calibration");
      assert.equal(openCard(root)?.dataset.entity, targetEntity, `Repairs click-through opens ${targetEntity}`);

      root.querySelector(".cal-page-close").click();
      await tick(10);
      assert.equal(openCard(root), null);
      assert.equal(window.location.search, "?entry_id=zb&tab=calibration");
      window.history.back();
      await tick(6);
      assert.equal(window.location.pathname, "/config/repairs");
      assert.equal(harness.didReopenDialogOnPop(), false);
      panel.remove();
    } finally {
      harness.cleanup();
      document.body.replaceChildren();
      await tick(4);
    }
  }
});

test("Cutoff Repairs dialog click-through handles direct Browser Back with animations enabled, multi-gateway legacy cutoff target, and wizard exit back to list", async () => {
  const prevGlobalMM = globalThis.matchMedia;
  const prevWindowMM = window.matchMedia;
  const animatedMM = (query) => ({
    matches: query === "(min-width: 0px)",
    media: query,
    addEventListener() {},
    removeEventListener() {},
  });
  globalThis.matchMedia = animatedMM;
  window.matchMedia = animatedMM;
  try {
    // 1. Direct Browser Back while deep-linked cover card is open (with fade animation) -> closes card, strips &cover=, 2nd Back returns to /config/repairs
    let mountedPanel = null;
    const h1 = buildHaRepairsDialogHarness({
      href: "/myhome?entry_id=two&tab=calibration&cover=cover.garage",
      label: "open the MyHOME panel",
      onDeleteFlow: () => {},
      mountPanel: async () => {
        const data = baseInventory();
        const hass = {
          language: "en",
          states: {
            "cover.garage": { state: "open", attributes: { friendly_name: "Basculante garage" } },
          },
          connection: {
            subscribeMessage: async () => () => {},
            subscribeEvents: async () => () => {},
          },
          callWS: async (message) => {
            if (message.type === "myhome/panel/inventory") return structuredClone(data);
            if (message.type === "myhome/cover_profiles/overview" && message.entry_id === "two") {
              return {
                entry_id: "two",
                revision: 1,
                capabilities: { profile_management: true, profile_assignment: true },
                profiles: [],
                covers: [{
                  entity_id: "cover.garage",
                  name: "Basculante garage",
                  available: true,
                  advanced: false,
                  overrides: {},
                  effective: {
                    opening: { value: 61.0, origin: "native", provenance: { source: "automatic" } },
                    closing: { value: 60.9, origin: "native", provenance: { source: "automatic" } },
                  },
                }],
              };
            }
            if (message.type === "myhome/cover_calibration/session_status") return { session: null };
            if (message.type === "myhome/cover_calibration/active_session") return { session: null };
            if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
            return {};
          },
        };
        const panel = document.createElement("myhome-panel");
        panel.panel = { url_path: "myhome" };
        panel.hass = hass;
        document.body.append(panel);
        await tick(8);
        mountedPanel = { panel, root: panel.shadowRoot };
        return mountedPanel;
      },
    });
    try {
      h1.anchor.dispatchEvent(new window.MouseEvent("click", { bubbles: true, composed: true, cancelable: true, button: 0 }));
      await h1.waitForNavigation();
      await tick(8);
      assert.equal(mountedPanel.panel._entryId, "two");
      assert.equal(openCard(mountedPanel.root)?.dataset.entity, "cover.garage");

      // 1st Back pops myhomeCalibration layer and closes cover card after 160 ms fade, stripping &cover=
      window.history.back();
      await new Promise((resolve) => setTimeout(resolve, 260));
      await tick(6);
      assert.equal(openCard(mountedPanel.root), null);
      assert.equal(window.location.pathname, "/myhome");
      assert.equal(window.location.search, "?entry_id=two&tab=calibration");
      assert.equal(window.history.state?.myhomeCalibration, undefined);
      assert.equal(window.history.state?.from, "/config/repairs");

      // 2nd Back leaves /myhome straight back to /config/repairs
      window.history.back();
      await tick(6);
      assert.equal(window.location.pathname, "/config/repairs");
      mountedPanel.panel.remove();
    } finally {
      h1.cleanup();
      document.body.replaceChildren();
      await tick(4);
    }

    // 2. Launching the real Calibration Wizard from a Repairs deep-linked cover card and closing back to list strips &cover= and preserves Back -> /config/repairs
    let mountedWiz = null;
    const h2 = buildHaRepairsDialogHarness({
      href: "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
      label: "open the MyHOME panel",
      onDeleteFlow: () => {},
      mountPanel: async () => {
        mountedWiz = await mountRealWizardAt(window.location.pathname + window.location.search, { preserveHistory: true });
        return mountedWiz;
      },
    });
    try {
      h2.anchor.dispatchEvent(new window.MouseEvent("click", { bubbles: true, composed: true, cancelable: true, button: 0 }));
      await h2.waitForNavigation();
      await tick(8);
      assert.equal(openCard(mountedWiz.root)?.dataset.entity, "cover.cucina");

      // Open wizard from the deep-linked cover card, then close the wizard back to the Calibration list
      const item = mountedWiz.panel._calibrationTab._covers().find((e) => e.cover.entity_id === "cover.cucina");
      assert.ok(item);
      mountedWiz.panel._calibrationTab._openWizard({ start: "path", item });
      await tick(6);
      assert.equal(mountedWiz.panel._calibrationTab._mode.kind, "wizard");

      mountedWiz.panel._calibrationTab._backToList();
      await new Promise((resolve) => setTimeout(resolve, 260));
      await tick(8);
      assert.equal(mountedWiz.panel._calibrationTab._mode.kind, "list");
      assert.equal(openCard(mountedWiz.root), null);
      assert.equal(window.location.pathname, "/myhome");
      assert.equal(window.location.search, "?entry_id=one&tab=calibration");
      assert.equal(window.history.state?.myhomeCalibration, undefined);
      assert.equal(window.history.state?.from, "/config/repairs");

      window.history.back();
      await tick(6);
      assert.equal(window.location.pathname, "/config/repairs");
      mountedWiz.panel.remove();
    } finally {
      h2.cleanup();
    }
  } finally {
    globalThis.matchMedia = prevGlobalMM;
    window.matchMedia = prevWindowMM;
  }
});

test("In-flight _layerPop timeout adopts existing layer without stacking duplicates, and slow WS reconnect preserves Back to /config/repairs", async () => {
  // 1. In-flight history.back() that does not fire popstate within 500 ms adopts existing layer in place on same URL
  const { panel, root } = await mountAt("/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  const tab = panel._calibrationTab;
  const origBack = window.history.back.bind(window.history);
  try {
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    const initialLayer = tab._layer;
    assert.ok(initialLayer != null);
    assert.equal(window.history.state?.myhomeCalibration, initialLayer);
    const lenBefore = window.history.length;

    // Suppress history.back() so popstate never fires before the 500 ms fallback timer
    window.history.back = () => {};
    tab._layerPop();
    assert.equal(tab._layer, null);
    tab._layerPush();
    await new Promise((resolve) => setTimeout(resolve, 560));

    assert.equal(window.history.length, lenBefore, "timeout must adopt existing layer rather than push a duplicate");
    assert.equal(tab._layer, initialLayer);
    assert.equal(window.history.state?.myhomeCalibration, initialLayer);

    // If the URL changed before timeout fired, strip stale myhomeCalibration via replaceState before pushing cleanly
    tab._layerPop();
    window.history.replaceState(window.history.state, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
    tab._layerPush();
    await new Promise((resolve) => setTimeout(resolve, 560));

    assert.equal(window.history.length, lenBefore + 1);
    assert.notEqual(tab._layer, initialLayer);
    assert.equal(window.history.state?.myhomeCalibration, tab._layer);
    window.history.back = origBack;
    window.history.back();
    await tick(6);
    assert.equal(window.history.state?.myhomeCalibration, undefined, "previous entry was unmarked via replaceState");
  } finally {
    window.history.back = origBack;
    panel.remove();
    document.body.replaceChildren();
    await tick(4);
  }

  // 2. Slow WebSocket overview (> setTimeout(pop, 0)) during hass.connection reconnect still keeps a single Back to /config/repairs
  const data = baseInventory();
  const makeSlowHass = (connection, overviewDelayMs = 0) => ({
    language: "en",
    states: {
      "cover.cucina": { state: "open", attributes: { friendly_name: "Tapparella cucina" } },
    },
    connection,
    callWS: async (message) => {
      if (message.type === "myhome/panel/inventory") return structuredClone(data);
      if (message.type === "myhome/cover_profiles/overview") {
        if (overviewDelayMs) await new Promise((resolve) => setTimeout(resolve, overviewDelayMs));
        return {
          entry_id: message.entry_id,
          revision: 1,
          capabilities: { profile_management: true, profile_assignment: true },
          profiles: [],
          covers: [{
            entity_id: "cover.cucina",
            name: "Tapparella cucina",
            available: true,
            advanced: false,
            overrides: {},
            effective: {
              opening: { value: 24, origin: "native", provenance: { source: "automatic" } },
              closing: { value: 23, origin: "native", provenance: { source: "automatic" } },
            },
          }],
        };
      }
      if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
      return { session: null };
    },
  });
  window.history.replaceState(null, "", "/config/repairs");
  window.history.pushState({ from: "/config/repairs" }, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  const reconnectPanel = document.createElement("myhome-panel");
  reconnectPanel.panel = { url_path: "myhome" };
  reconnectPanel.hass = makeSlowHass({ subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} }, 0);
  document.body.append(reconnectPanel);
  try {
    await tick(8);
    assert.equal(openCard(reconnectPanel.shadowRoot)?.dataset.entity, "cover.cucina");

    // Reconnect with realistic 30 ms WS overview delay (after deferred pop's 0 ms timer fires)
    reconnectPanel.hass = makeSlowHass({ subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} }, 30);
    await new Promise((resolve) => setTimeout(resolve, 80));
    await tick(6);
    assert.equal(openCard(reconnectPanel.shadowRoot)?.dataset.entity, "cover.cucina");

    reconnectPanel.shadowRoot.querySelector(".cal-page-close").click();
    await tick(10);
    assert.equal(openCard(reconnectPanel.shadowRoot), null);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
    assert.equal(window.history.state?.myhomeCalibration, undefined);

    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/config/repairs");
  } finally {
    reconnectPanel.remove();
    document.body.replaceChildren();
    await tick(4);
  }
});

test("In-flight history.back() popstate defers _deferredLayerPush out of active popstate dispatch across detach/re-attach, close+reconnect, and synchronous cancel", async () => {
  const data = baseInventory();
  const makeHass = (connection) => ({
    language: "en",
    states: {
      "cover.cucina": { state: "open", attributes: { friendly_name: "Tapparella cucina" } },
    },
    connection,
    callWS: async (message) => {
      if (message.type === "myhome/panel/inventory") return structuredClone(data);
      if (message.type === "myhome/cover_profiles/overview") {
        return {
          entry_id: message.entry_id,
          revision: 1,
          capabilities: { profile_management: true, profile_assignment: true },
          profiles: [],
          covers: [{
            entity_id: "cover.cucina",
            name: "Tapparella cucina",
            available: true,
            advanced: false,
            overrides: {},
            effective: {
              opening: { value: 24, origin: "native", provenance: { source: "automatic" } },
              closing: { value: 23, origin: "native", provenance: { source: "automatic" } },
            },
          }],
        };
      }
      if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
      return { session: null };
    },
  });
  const makeConn = () => ({ subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} });

  // 1. Detach + immediate re-attach while history.back() from disconnectedCallback is still in flight
  window.history.replaceState(null, "", "/config/repairs");
  window.history.pushState({ from: "/config/repairs" }, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  const panel = document.createElement("myhome-panel");
  panel.panel = { url_path: "myhome" };
  panel.hass = makeHass(makeConn());
  document.body.append(panel);
  try {
    await tick(8);
    const root = panel.shadowRoot;
    const tab = panel._calibrationTab;
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    assert.ok(tab._layer != null && window.history.state?.myhomeCalibration === tab._layer);

    // Detach triggers _layerPop() -> async history.back(); immediate re-attach re-registers CalibrationTab._popped after onPop
    panel.remove();
    assert.ok(tab._inflightLayerPop != null, "detach started in-flight history.back()");
    document.body.append(panel);
    await tick(10);

    assert.equal(openCard(root)?.dataset.entity, "cover.cucina", "reopened cover card must not be killed by settled popstate");
    assert.ok(tab._layer != null, "reopened cover card must hold an active layer id");
    assert.equal(window.history.state?.myhomeCalibration, tab._layer, "history state must match active layer without orphan");
    assert.equal(window.history.state?.from, "/config/repairs");
    assert.equal(tab._inflightLayerPop, null);
    assert.equal(tab._deferredLayerPush, null);

    // Direct Browser Back from the reopened card closes it and strips &cover=, and a 2nd Back returns to /config/repairs
    window.history.back();
    await tick(10);
    assert.equal(openCard(root), null);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
    assert.equal(window.history.state?.myhomeCalibration, undefined);
    assert.equal(window.history.state?.from, "/config/repairs");
    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/config/repairs");

    // 2. Closing the cover card immediately followed by hass.connection reconnect before popstate settles
    window.history.pushState({ from: "/config/repairs" }, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(8);
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    assert.ok(tab._layer != null && window.history.state?.myhomeCalibration === tab._layer);

    root.querySelector(".cal-page-close").click();
    assert.ok(tab._inflightLayerPop != null, "close started in-flight history.back()");
    // Reconnect synchronously before history.back()'s popstate settles
    panel.hass = makeHass(makeConn());
    await tick(10);

    assert.equal(openCard(root)?.dataset.entity, "cover.cucina", "reconnected cover card must stay open without orphaning layer");
    assert.ok(tab._layer != null);
    assert.equal(window.history.state?.myhomeCalibration, tab._layer);
    assert.equal(window.history.state?.from, "/config/repairs");

    // Closing cleanly strips &cover=, then a single Back returns straight to /config/repairs (never reopening the closed card)
    root.querySelector(".cal-page-close").click();
    await tick(10);
    assert.equal(openCard(root), null);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
    assert.equal(window.history.state?.myhomeCalibration, undefined);
    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/config/repairs");
    assert.equal(openCard(root), null);

    // 3. Synchronous cancellation during popstate aborts the microtask-deferred push cleanly via identity guard
    window.history.pushState({ from: "/config/repairs" }, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(8);
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    assert.ok(tab._layer != null);

    const origPushState = window.history.pushState.bind(window.history);
    let pushCalls = 0;
    let layerDuringPop = "unset";
    let pushCallsDuringPop = -1;
    window.history.pushState = (...args) => {
      pushCalls += 1;
      return origPushState(...args);
    };
    const cancelDuringPop = () => {
      window.removeEventListener("popstate", cancelDuringPop);
      layerDuringPop = tab._layer;
      pushCallsDuringPop = pushCalls;
      tab.clear();
    };
    try {
      tab._layerPop();
      assert.ok(tab._inflightLayerPop != null);
      tab._layerPush();
      assert.ok(tab._deferredLayerPush != null);
      window.addEventListener("popstate", cancelDuringPop);
      await tick(8);
    } finally {
      window.removeEventListener("popstate", cancelDuringPop);
      window.history.pushState = origPushState;
    }

    assert.equal(layerDuringPop, null, "deferred push must not run synchronously during popstate dispatch");
    assert.equal(pushCallsDuringPop, 0, "history.pushState must not fire synchronously during popstate dispatch");
    assert.equal(pushCalls, 0, "cancelled microtask-deferred push must never call history.pushState");
    assert.equal(tab._layer, null);
    assert.equal(tab._deferredLayerPush, null);
    assert.equal(tab._inflightLayerPop, null);
    assert.equal(window.history.state?.myhomeCalibration, undefined, "cancelled deferred push must not leave an orphaned history layer");
  } finally {
    panel.remove();
    document.body.replaceChildren();
    await tick(4);
  }
});

test("Navigating from an open cover deep-link to another HA page and pressing Back twice closes the card and leaves /myhome without a Back trap", async () => {
  const prevGlobalMM = globalThis.matchMedia;
  const prevWindowMM = window.matchMedia;
  const animatedMM = (query) => ({
    matches: query === "(min-width: 0px)",
    media: query,
    addEventListener() {},
    removeEventListener() {},
  });
  globalThis.matchMedia = animatedMM;
  window.matchMedia = animatedMM;
  const origPushState = window.history.pushState.bind(window.history);
  try {
    // 1. Detached/re-attached <myhome-panel> (HA partial-panel-resolver navigating /lovelace/0 -> deep-link -> /config/repairs -> Back × 3)
    window.history.replaceState({ root: true }, "", "/lovelace/0");
    window.history.pushState(
      { from: "/lovelace/0" },
      "",
      "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
    );
    const { panel, root } = await mountAt(
      "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
      { preserveHistory: true },
    );
    const tab = panel._calibrationTab;
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    const initialLayer = tab._layer;
    assert.ok(Number.isInteger(initialLayer) && initialLayer > 0);
    assert.equal(window.history.state?.myhomeCalibration, initialLayer);

    // Step 2: Navigate to /config/repairs while card is open (HA pushes /config/repairs, fires location-changed, detaches panel)
    window.history.pushState({ from: "/myhome?entry_id=one&tab=calibration&cover=cover.cucina" }, "", "/config/repairs");
    window.dispatchEvent(new CustomEvent("location-changed"));
    panel.remove();
    await tick(6);
    assert.equal(window.location.pathname, "/config/repairs");

    // Step 3: Press Back to return to /myhome -> HA re-attaches cached panel on popstate; existing layer is adopted with 0 pushState calls
    let pushesOnReturn = 0;
    window.history.pushState = (...args) => {
      pushesOnReturn += 1;
      return origPushState(...args);
    };
    const reattachOnPop = () => {
      if (window.location.pathname.startsWith("/myhome") && !panel.isConnected) {
        document.body.append(panel);
      }
      if (!window.location.pathname.startsWith("/myhome") && panel.isConnected) {
        panel.remove();
      }
    };
    window.addEventListener("popstate", reattachOnPop);
    try {
      window.history.back();
      await tick(10);
      assert.equal(window.location.pathname, "/myhome");
      assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.cucina");
      assert.equal(openCard(root)?.dataset.entity, "cover.cucina", "Step 3: cover card reopens on Back from Repairs");
      assert.equal(pushesOnReturn, 0, "Step 3: adopting existing myhomeCalibration entry must not push a duplicate layer");
      assert.equal(tab._layer, initialLayer);
      assert.equal(window.history.state?.myhomeCalibration, initialLayer);

      // Forward history to /config/repairs remains intact because Step 3 did not call pushState
      window.history.forward();
      await tick(6);
      assert.equal(window.location.pathname, "/config/repairs");
      window.history.back();
      await tick(10);
      assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
      assert.equal(pushesOnReturn, 0);

      // Step 4: Press Back -> closes cover card (after fade) and strips &cover= on the base /myhome entry
      window.history.back();
      await new Promise((resolve) => setTimeout(resolve, 260));
      await tick(8);
      assert.equal(openCard(root), null, "Step 4: Back closes cover card");
      assert.equal(window.location.pathname, "/myhome");
      assert.equal(window.location.search, "?entry_id=one&tab=calibration");
      assert.equal(window.history.state?.myhomeCalibration, undefined);
      assert.equal(window.history.state?.from, "/lovelace/0");

      // Step 5: Press Back -> immediately returns to /lovelace/0 (no Back trap, no myhomeCalibration counter loop)
      window.history.back();
      await tick(8);
      assert.equal(window.location.pathname, "/lovelace/0", "Step 5: single Back returns to page before deep-link");
      assert.equal(window.history.state?.myhomeCalibration, undefined);
    } finally {
      window.removeEventListener("popstate", reattachOnPop);
      window.history.pushState = origPushState;
    }

    // 2. Same 5-step flow when <myhome-panel> stays connected in DOM across /config/repairs, closing via ✕ after Back
    window.history.replaceState({ root: true }, "", "/lovelace/0");
    window.history.pushState(
      { from: "/lovelace/0" },
      "",
      "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
    );
    document.body.append(panel);
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(10);
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

    window.history.pushState({ from: "/myhome?entry_id=one&tab=calibration&cover=cover.cucina" }, "", "/config/repairs");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(4);
    assert.equal(panel._leftPanel, true);

    window.history.back();
    await tick(8);
    assert.equal(window.location.pathname, "/myhome");
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

    root.querySelector(".cal-page-close").click();
    await new Promise((resolve) => setTimeout(resolve, 260));
    await tick(8);
    assert.equal(openCard(root), null);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
    assert.equal(window.history.state?.myhomeCalibration, undefined);

    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/lovelace/0");
    panel.remove();
  } finally {
    window.history.pushState = origPushState;
    globalThis.matchMedia = prevGlobalMM;
    window.matchMedia = prevWindowMM;
  }
});

test("URL-sync popstate onto an entry retaining &cover= defers _layerPush out of popstate dispatch, handles multi-cover Back/go(-2), and cancels slow-WS pending cover on rapid double-Back", async () => {
  const origPushState = window.history.pushState.bind(window.history);

  // 1. Same-popstate URL-sync path: Back from Calibration list onto an earlier history entry that still has &cover= and state: null
  window.history.replaceState(null, "", "/lovelace/0");
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  const { panel, root } = await mountAt(
    "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
    { preserveHistory: true },
  );
  const tab = panel._calibrationTab;
  try {
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

    // Switching to Bus Monitor then back to Calibration unmarks the top entry in place while leaving Entry 1 with &cover=cover.cucina (state: null)
    root.querySelector('[data-view="bus"]').click();
    await tick(4);
    root.querySelector('[data-view="entities"]').click();
    await tick(4);
    root.querySelector('[data-action="cover-view"][data-id="calibration"]').click();
    await tick(6);
    assert.equal(openCard(root), null);
    assert.equal(tab._layer, null);
    assert.equal(window.location.search, "?entry_id=one");

    // Track synchronous pushState during popstate when pressing Back onto Entry 1 (?entry_id=one&tab=calibration&cover=cover.cucina, state: null)
    let syncPushDuringPop = 0;
    let inPop = false;
    const onPopStart = () => { inPop = true; };
    const onPopEnd = () => { inPop = false; };
    window.addEventListener("popstate", onPopStart, true);
    window.addEventListener("popstate", onPopEnd);
    window.history.pushState = (...args) => {
      if (inPop) syncPushDuringPop += 1;
      return origPushState(...args);
    };
    try {
      window.history.back();
      await tick(8);
    } finally {
      window.removeEventListener("popstate", onPopStart, true);
      window.removeEventListener("popstate", onPopEnd);
      window.history.pushState = origPushState;
    }

    assert.equal(syncPushDuringPop, 0, "URL-sync popstate must defer _layerPush out of synchronous popstate dispatch");
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina", "CalibrationTab._popped must not close the card opened by URL-sync popstate");
    assert.ok(Number.isInteger(tab._layer) && window.history.state?.myhomeCalibration === tab._layer);

    // Next Back closes cover.cucina and strips &cover= on Entry 1; final Back exits /myhome to /lovelace/0
    window.history.back();
    await tick(8);
    assert.equal(openCard(root), null);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
    assert.equal(window.history.state?.myhomeCalibration, undefined);

    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/lovelace/0");

    // 2. Sequential cover deep-links (cover.cucina -> cover.salotto) and history.go(-2) unwind cleanly via Back
    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(8);
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");

    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(8);
    assert.equal(openCard(root)?.dataset.entity, "cover.salotto");
    assert.equal(window.history.state?.myhomeCalibration, tab._layer);

    // Jump 2 steps back (past cover.salotto's synthetic layer and base entry) directly onto cover.cucina's layer entry
    window.history.go(-2);
    await tick(8);
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    assert.equal(window.history.state?.myhomeCalibration, tab._layer);

    window.history.back();
    await tick(8);
    assert.equal(openCard(root), null);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");

    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/lovelace/0");

    // 3. Simulated reload persisted myhomeCalibration (> current layerCount) adopts cleanly without colliding IDs, while URL mismatch unmarks stale layer
    const bumpedId = tab._layer ? tab._layer + 500 : 500;
    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    window.history.pushState({ myhomeCalibration: bumpedId }, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(8);
    assert.equal(openCard(root)?.dataset.entity, "cover.cucina");
    assert.equal(tab._layer, bumpedId, "persisted reload layer id adopted in place and advances layerCount");

    // Mutating URL while preserving bumpedId in history.state causes next _layerPush to unmark bumpedId rather than adopt across mismatched URLs
    tab._page = null;
    tab._layer = null;
    window.history.replaceState({ myhomeCalibration: bumpedId }, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
    window.dispatchEvent(new CustomEvent("location-changed"));
    await tick(8);
    assert.equal(openCard(root)?.dataset.entity, "cover.salotto");
    assert.ok(tab._layer > bumpedId, "next layer id strictly exceeds adopted persisted reload id");
    window.history.back();
    await tick(8);
    assert.equal(openCard(root), null);
    assert.equal(window.history.state?.myhomeCalibration, undefined, "mismatched stale layer was unmarked before pushing new layer");
  } finally {
    window.history.pushState = origPushState;
    panel.remove();
    document.body.replaceChildren();
    await tick(4);
  }

  // 4. Rapid double-Back from /config/repairs while slow WS overview is still in flight cancels pending cover and strips &cover=
  const data = baseInventory();
  let overviewDelayMs = 0;
  const slowHass = {
    language: "en",
    states: {
      "cover.cucina": { state: "open", attributes: { friendly_name: "Tapparella cucina" } },
    },
    connection: { subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} },
    callWS: async (message) => {
      if (message.type === "myhome/panel/inventory") return structuredClone(data);
      if (message.type === "myhome/cover_profiles/overview") {
        if (overviewDelayMs) await new Promise((resolve) => setTimeout(resolve, overviewDelayMs));
        return overviewFor(message.entry_id);
      }
      if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
      return { session: null };
    },
  };
  window.history.replaceState(null, "", "/lovelace/0");
  window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  const slowPanel = document.createElement("myhome-panel");
  slowPanel.panel = { url_path: "myhome" };
  slowPanel.hass = slowHass;
  document.body.append(slowPanel);
  try {
    await tick(8);
    assert.equal(openCard(slowPanel.shadowRoot)?.dataset.entity, "cover.cucina");

    window.history.pushState(null, "", "/config/repairs");
    window.dispatchEvent(new CustomEvent("location-changed"));
    slowPanel.remove();
    await tick(4);

    // Enable 50 ms WS overview delay, press Back #1 (/config/repairs -> layer entry), re-attach panel, then press Back #2 before overview resolves
    overviewDelayMs = 50;
    window.history.back();
    await tick(2);
    document.body.append(slowPanel);
    await tick(2);
    assert.ok(slowPanel._calibrationTab._pendingCover?.layer != null, "pending cover tracks adopted history layer while WS overview loads");

    window.history.back();
    await new Promise((resolve) => setTimeout(resolve, 90));
    await tick(8);

    assert.equal(openCard(slowPanel.shadowRoot), null, "rapid second Back cancels pending cover before slow WS overview resolves");
    assert.equal(window.location.pathname, "/myhome");
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
    assert.equal(window.history.state?.myhomeCalibration, undefined);

    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/lovelace/0");
  } finally {
    slowPanel.remove();
    document.body.replaceChildren();
    await tick(4);
  }
});

test("Persisted reload/evicted myhomeCalibration layer does not swallow unrelated popstate navigations while overview WS is in flight", async () => {
  const data = baseInventory();
  const makeDelayedOverviewHass = () => {
    const waiters = [];
    const hass = {
      language: "en",
      states: {
        "cover.cucina": { state: "open", attributes: { friendly_name: "Tapparella cucina" } },
        "cover.salotto": { state: "open", attributes: { friendly_name: "Tapparella salotto" } },
        "cover.garage": { state: "closed", attributes: { friendly_name: "Tapparella garage" } },
      },
      connection: { subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} },
      callWS: async (message) => {
        if (message.type === "myhome/panel/inventory") return structuredClone(data);
        if (message.type === "myhome/cover_profiles/overview") {
          await new Promise((resolve) => waiters.push(resolve));
          return overviewFor(message.entry_id);
        }
        if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
        return { session: null };
      },
    };
    const flushOverviews = () => {
      for (const resolve of waiters.splice(0)) resolve();
    };
    return { hass, flushOverviews };
  };

  // 1. Reload on cover.cucina (persisted layer id unknown to layerUrls), Back to another gateway (?entry_id=two) while overview is in flight
  {
    const { hass, flushOverviews } = makeDelayedOverviewHass();
    window.history.replaceState(null, "", "/myhome?entry_id=two");
    window.history.pushState(
      { myhomeCalibration: 777 },
      "",
      "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
    );
    const panel = document.createElement("myhome-panel");
    panel.panel = { url_path: "myhome" };
    panel.hass = hass;
    document.body.append(panel);
    try {
      await tick(6);
      assert.equal(panel._calibrationTab._pendingCover?.layer, 777);
      assert.ok(panel._calibrationTab._pendingCover?.layerAt?.endsWith("/myhome?entry_id=one&tab=calibration&cover=cover.cucina"));

      window.history.back();
      await tick(6);
      flushOverviews();
      await tick(8);

      assert.equal(window.location.search, "?entry_id=two");
      assert.equal(panel._entryId, "two", "Back to another gateway must not be swallowed by persisted pending layer");
      assert.equal(panel._coverView, "devices");
      assert.equal(openCard(panel.shadowRoot), null);
    } finally {
      flushOverviews();
      panel.remove();
      document.body.replaceChildren();
      await tick(4);
    }
  }

  // 2. Reload on cover.cucina (persisted layer id 778), Forward to cover.salotto while overview is in flight
  {
    const { hass, flushOverviews } = makeDelayedOverviewHass();
    window.history.replaceState(
      { myhomeCalibration: 778 },
      "",
      "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
    );
    window.history.pushState(null, "", "/myhome?entry_id=one&tab=calibration&cover=cover.salotto");
    window.history.back();
    await tick(4);

    const panel = document.createElement("myhome-panel");
    panel.panel = { url_path: "myhome" };
    panel.hass = hass;
    document.body.append(panel);
    try {
      await tick(6);
      assert.equal(panel._calibrationTab._pendingCover?.layer, 778);

      window.history.forward();
      await tick(6);
      flushOverviews();
      await tick(8);

      assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.salotto");
      assert.equal(openCard(panel.shadowRoot)?.dataset.entity, "cover.salotto", "Forward to another cover must open cover.salotto");
    } finally {
      flushOverviews();
      panel.remove();
      document.body.replaceChildren();
      await tick(4);
    }
  }

  // 3. Reload on cover.cucina (persisted layer id 779), Back to calibration list (no &cover=) while overview is in flight, then Forward back to cover.cucina
  {
    const { hass, flushOverviews } = makeDelayedOverviewHass();
    window.history.replaceState(null, "", "/myhome?entry_id=one&tab=calibration");
    window.history.pushState(
      { myhomeCalibration: 779 },
      "",
      "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
    );
    const panel = document.createElement("myhome-panel");
    panel.panel = { url_path: "myhome" };
    panel.hass = hass;
    document.body.append(panel);
    try {
      await tick(6);
      assert.equal(panel._calibrationTab._pendingCover?.layer, 779);

      window.history.back();
      await tick(6);
      flushOverviews();
      await tick(8);

      assert.equal(window.location.search, "?entry_id=one&tab=calibration");
      assert.equal(panel._urlQuery, JSON.stringify(["one", "calibration", null]));
      assert.equal(openCard(panel.shadowRoot), null);

      window.history.forward();
      await tick(6);
      flushOverviews();
      await tick(8);

      assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.cucina");
      assert.equal(openCard(panel.shadowRoot)?.dataset.entity, "cover.cucina", "Subsequent Forward must reopen cover.cucina");
    } finally {
      flushOverviews();
      panel.remove();
      document.body.replaceChildren();
      await tick(4);
    }
  }
});

test("Cold <myhome-panel> mount handles rapid double-Back while myhome/panel/inventory WS is in flight without reopening cover or truncating Forward history", async () => {
  const data = baseInventory();
  const origPushState = window.history.pushState.bind(window.history);
  let resolveInventory;
  const coldHass = {
    language: "en",
    states: {
      "cover.cucina": { state: "open", attributes: { friendly_name: "Tapparella cucina" } },
    },
    connection: { subscribeMessage: async () => () => {}, subscribeEvents: async () => () => {} },
    callWS: async (message) => {
      if (message.type === "myhome/panel/inventory") {
        if (resolveInventory === undefined) {
          await new Promise((resolve) => { resolveInventory = resolve; });
        }
        return structuredClone(data);
      }
      if (message.type === "myhome/cover_profiles/overview") return overviewFor(message.entry_id);
      if (message.type === "myhome/cover_calibration/batch_status") return { active: false };
      return { session: null };
    },
  };

  // Build history stack: /lovelace/0 -> Entry 1 (&cover=cover.cucina) -> Entry 2 ({ myhomeCalibration: 780 }) -> Entry 3 (/config/repairs)
  window.history.replaceState({ root: true }, "", "/lovelace/0");
  window.history.pushState({ from: "/lovelace/0" }, "", "/myhome?entry_id=one&tab=calibration&cover=cover.cucina");
  window.history.pushState(
    { from: "/lovelace/0", myhomeCalibration: 780 },
    "",
    "/myhome?entry_id=one&tab=calibration&cover=cover.cucina",
  );
  window.history.pushState({ from: "/myhome" }, "", "/config/repairs");

  // Back #1: /config/repairs -> Entry 2 ({ myhomeCalibration: 780 }), then cold-mount a brand new <myhome-panel>
  window.history.back();
  await tick(4);
  assert.equal(window.history.state?.myhomeCalibration, 780);

  const panel = document.createElement("myhome-panel");
  panel.panel = { url_path: "myhome" };
  panel.hass = coldHass;
  let pushCalls = 0;
  window.history.pushState = (...args) => {
    pushCalls += 1;
    return origPushState(...args);
  };
  document.body.append(panel);
  try {
    await tick(2);
    assert.equal(panel._data ?? null, null, "inventory WS is still in flight");
    assert.equal(panel._pendingDeepLink?.layer, 780);

    // Rapid Back #2 (Entry 2 -> Entry 1) while myhome/panel/inventory is still in flight
    window.history.back();
    await tick(4);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration", "&cover= is stripped on Entry 1");
    assert.equal(window.history.state?.myhomeCalibration, undefined);
    assert.equal(window.history.state?.from, "/lovelace/0");

    // Resolve inventory WS -> panel renders Calibration list without reopening cover.cucina or pushing a synthetic layer
    resolveInventory?.();
    resolveInventory = null;
    await tick(10);

    assert.equal(panel._coverView, "calibration");
    assert.equal(openCard(panel.shadowRoot), null, "resolved inventory must not reopen cancelled cover on Entry 1");
    assert.equal(pushCalls, 0, "no synthetic history.pushState should run after rapid cold-mount Back");
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");

    // Forward history to Entry 2 (cover.cucina) and Entry 3 (/config/repairs) remains intact
    window.history.forward();
    await tick(8);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration&cover=cover.cucina");
    assert.equal(openCard(panel.shadowRoot)?.dataset.entity, "cover.cucina");
    assert.equal(pushCalls, 0, "Forward back onto Entry 2 adopts layer 780 without pushState");

    window.history.forward();
    await tick(6);
    assert.equal(window.location.pathname, "/config/repairs", "Forward history to /config/repairs preserved");

    // Back back through Entry 2 -> Entry 1 -> /lovelace/0 cleanly
    window.history.back();
    await tick(8);
    assert.equal(openCard(panel.shadowRoot)?.dataset.entity, "cover.cucina");
    window.history.back();
    await tick(8);
    assert.equal(openCard(panel.shadowRoot), null);
    assert.equal(window.location.search, "?entry_id=one&tab=calibration");
    window.history.back();
    await tick(6);
    assert.equal(window.location.pathname, "/lovelace/0");
  } finally {
    resolveInventory?.();
    window.history.pushState = origPushState;
    panel.remove();
    document.body.replaceChildren();
    await tick(4);
  }
});
