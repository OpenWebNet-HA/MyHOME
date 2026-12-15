import assert from "node:assert/strict";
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
await import("../../custom_components/myhome/frontend/panel/myhome-panel.js");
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
  window.history.replaceState(null, "", urlPath);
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
