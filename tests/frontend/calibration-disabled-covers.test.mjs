/**
 * The covers disabled in Home Assistant that still use a profile, at the bottom of the Calibration list: a section of
 * their own that no filter, search or count touches, one row each with «Scollega» alone, its question under the row,
 * the write and what follows it.
 */
import assert from "node:assert/strict";
import { after, afterEach, describe, test } from "node:test";

import { translations } from "../../custom_components/myhome/frontend/panel/panel-translations.js";
import { block, cascadeCss, winner } from "./css-cascade.mjs";
import { coverInventory, sampleOverview } from "./fake-calibration.mjs";
import { dom, mount, reset, tick } from "./wizard-harness.mjs";

afterEach(() => reset());
after(() => dom.window.close());

const it = translations.it;
const fill = (template, values) => template.replace(/\{(\w+)\}/g, (_, key) => values[key]);

/**
 * The sample gateway, plus two disabled covers that use a profile (one of them the source of its own profile) and one
 * disabled cover without a profile. Home Assistant gives a disabled cover no resolved times (`effective` null).
 */
function withDisabled({ busy = false } = {}) {
  const overview = sampleOverview();
  overview.profiles.push({ id: "short", name: "short_single", opening_time: 14, closing_time: 13.5, reference_travel_cm: 120, assigned_to: ["cover.bath_five"],
    provenance: { opening: { source: "guided", recorded_at: "2026-09-20T10:00:00+00:00", origin_entity_id: "cover.bath_five", origin_name: "cover.bath_five", inherited: false },
      closing: { source: "guided", recorded_at: "2026-09-20T10:00:00+00:00", origin_entity_id: null, origin_name: null, inherited: false } } });
  overview.profiles[0].assigned_to.push("cover.study_four");
  const disabled = (entity_id, name, profile_id) => ({ entity_id, name, profile_id, disabled_by: "user", available: false, advanced: false, overrides: {},
    assignment_reason: "cover_unavailable", configured: null, effective: null, precision: "none" });
  overview.covers.push(disabled("cover.study_four", "Study shutter 4", "tall"), disabled("cover.bath_five", "Bath shutter 5", "short"),
    disabled("cover.attic_six", "Attic shutter 6", null));
  if (busy) overview.covers[0].assignment_reason = "calibration_busy";
  return overview;
}

const inventory = () => coverInventory([["cover.living_one", "Living room shutter 1", "living"], ["cover.kitchen_two", "Kitchen shutter 2", "kitchen"],
  ["cover.living_three", "Living room shutter 3", "living"], ["cover.study_four", "Study shutter 4", "living"], ["cover.bath_five", "Bath shutter 5", "kitchen"],
  ["cover.attic_six", "Attic shutter 6", "living"]]);

async function open(options = {}) {
  const context = await mount({ language: "it", inventory: inventory(), overview: withDisabled(options), ...options.mount });
  const section = () => context.tab().querySelector(".cal-disabled");
  const rows = () => [...(section()?.querySelectorAll(".cal-row") || [])];
  const row = (id) => rows().find((item) => item.dataset.entity === id);
  const unlink = (id) => row(id).querySelector('[data-action="cal-tab-disabled-unlink"]');
  const confirm = () => section()?.querySelector(".cal-unlink-confirm");
  return { ...context, section, rows, row, unlink, confirm };
}

describe("the section of disabled covers", () => {
  test("last in the list, with its number and caption; the disabled cover without a profile is not there; order by name", async () => {
    const { tab, section, rows } = await open();
    const list = tab().querySelector(".cal-list");
    assert.equal(list.lastElementChild, section(), "the last thing of the list");
    assert.equal(section().querySelector(".cal-disabled-title > span:first-child").textContent, it.calTabDisabledTitle);
    assert.equal(section().querySelector(".cal-disabled-title .count").textContent, "2");
    assert.equal(section().querySelector(".cal-disabled-caption").textContent, it.calTabDisabledCaption);
    assert.deepEqual(rows().map((item) => item.dataset.entity), ["cover.bath_five", "cover.study_four"]);
    assert.equal(tab().querySelector('[data-entity="cover.attic_six"]'), null, "no profile: nothing to do with it");
    // The rows above are the same three.
    assert.equal(list.querySelectorAll(":scope > .cal-list-rows > .cal-row").length, 3);
  });

  test("counts, chips and filters are those of the list without the disabled covers", async () => {
    const chips = (tab) => [...tab().querySelectorAll(".cal-tab-filters .cal-chip")].map((chip) => chip.textContent.replace(/\s+/g, " ").trim());
    const summary = (tab) => tab().querySelector(".cal-tab-summary")?.textContent;
    const options = (tab) => [...tab().querySelectorAll("select[data-filter] option")].map((option) => option.textContent);
    const plain = await mount({ language: "it", inventory: inventory() });
    const expected = [chips(plain.tab), summary(plain.tab), options(plain.tab)];
    reset();
    const { tab } = await open();
    assert.deepEqual([chips(tab), summary(tab), options(tab)], expected);
  });

  test("shown whole whatever the chips, the order, the search or the area; under an empty list too", async () => {
    const { tab, panel, rows, section } = await open();
    const calibration = panel._calibrationTab;
    for (const filter of ["to_measure", "calibrated", "profile"]) {
      tab().querySelector(`[data-action="cal-tab-filter"][data-id="${filter}"]`).click(); await tick();
      assert.equal(rows().length, 2, filter);
    }
    calibration._setSort("profile", "desc"); await tick();
    assert.deepEqual(rows().map((item) => item.dataset.entity), ["cover.bath_five", "cover.study_four"], "the order of the list does not apply");
    tab().querySelector('[data-action="cal-tab-filter"][data-id="all"]').click(); await tick();
    calibration._context.filters.query = "nothing matches this";
    calibration._render(); await tick();
    assert.ok(tab().querySelector(".cal-tab-no-match"), "the list above is empty");
    assert.equal(rows().length, 2, "the search does not apply");
    assert.equal(tab().querySelector(".cal-tab-no-match").nextElementSibling.querySelector(".cal-disabled"), section(), "under the empty list's card");
    calibration._context.filters.query = "";
    calibration._context.filters.area = "kitchen";
    calibration._render(); await tick();
    assert.equal(rows().length, 2, "the area does not apply");
  });

  test("a row never opens: no ⋮, no Calibra, no toggle; «Disabilitata», its profile and «Scollega» alone, the source too", async () => {
    const { tab, row, unlink } = await open();
    for (const id of ["cover.study_four", "cover.bath_five"]) {
      const element = row(id);
      assert.equal(element.querySelector('[data-action="cal-tab-menu"], [data-action="cal-tab-toggle"], .cal-menu'), null, id);
      assert.deepEqual([...element.querySelectorAll("button")].map((button) => button.dataset.action), ["cal-tab-disabled-unlink"], id);
      assert.equal(element.querySelector(".cal-row-toggle").tagName, "DIV", "not a button");
      const badge = element.querySelector(".cal-row-status > .cal-badge");
      assert.deepEqual([badge.dataset.status, badge.textContent, !!badge.querySelector("ha-icon")], ["disabled", it.calTabDisabledStatus, false]);
      assert.equal(unlink(id).className, "cal-row-action");
      assert.equal(unlink(id).querySelector("ha-icon").getAttribute("icon"), "mdi:link-variant-off");
      assert.equal(unlink(id).textContent, it.calTabUnlink);
      assert.match(element.querySelector(".cal-row-name > .muted").textContent, /Indirizzo/, "the line under the name, as the other rows");
    }
    assert.equal(row("cover.study_four").querySelector(".cal-profile-chip").getAttribute("title"), "tall_two_leaf");
    assert.equal(row("cover.study_four").querySelector(".cal-profile-chip ha-icon").getAttribute("icon"), "mdi:link-variant", "a follower: the chain");
    assert.equal(row("cover.bath_five").querySelector(".cal-profile-chip ha-icon").getAttribute("icon"), "mdi:crown-outline", "the source: the crown");
    row("cover.study_four").querySelector(".cal-row-name strong").click(); await tick();
    assert.equal(tab().querySelector("dialog.cal-flow .cal-page"), null, "a tap on the row opens nothing");
  });

  test("the question under the row: its text, the focus on Annulla, Annulla and Escape close it, one at a time", async () => {
    const { root, row, unlink, confirm, section } = await open();
    unlink("cover.bath_five").click(); await tick();
    assert.equal(confirm().parentElement, row("cover.bath_five"));
    assert.equal(confirm().querySelector(".cal-travel-confirm").textContent,
      fill(it.calTabUnlinkConfirm, { cover: "Bath shutter 5", profile: "short_single" }));
    const buttons = [...confirm().querySelectorAll(".cal-travel-buttons > button")];
    assert.deepEqual(buttons.map((button) => [button.textContent, button.className]), [[it.wiz_T025, "cal-outlined"], [it.wiz_T406, "primary"]]);
    assert.equal(buttons[1].querySelector("ha-icon").getAttribute("icon"), "mdi:link-variant-off");
    assert.equal(root.activeElement, buttons[0], "the focus on Annulla");
    assert.equal(unlink("cover.bath_five").getAttribute("aria-expanded"), "true");
    buttons[0].click(); await tick();
    assert.equal(confirm(), null);
    assert.equal(root.activeElement, unlink("cover.bath_five"), "back on its Scollega");
    unlink("cover.bath_five").click(); await tick();
    unlink("cover.study_four").click(); await tick();
    assert.equal(section().querySelectorAll(".cal-unlink-confirm").length, 1, "one question at a time");
    assert.equal(confirm().parentElement, row("cover.study_four"));
    root.activeElement.dispatchEvent(new dom.window.KeyboardEvent("keydown", { key: "Escape", bubbles: true, composed: true })); await tick();
    assert.equal(confirm(), null, "Escape closes it");
    assert.equal(root.activeElement, unlink("cover.study_four"));
  });

  test("the write, its notice, the row leaving, and the section leaving with the last one", async () => {
    const { backend, tab, rows, unlink, confirm, section } = await open();
    let release;
    const callWS = backend.hass.callWS;
    backend.hass.callWS = async (message) => {
      if (message.type === "myhome/cover_profiles/write") await new Promise((resolve) => { release = resolve; });
      return callWS(message);
    };
    unlink("cover.bath_five").click(); await tick();
    confirm().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick();
    assert.deepEqual([...confirm().querySelectorAll("button")].map((button) => button.disabled), [true, true], "off while it writes");
    assert.equal(unlink("cover.bath_five").disabled, true);
    release(); await tick(10);
    const write = backend.calls.filter((message) => message.type === "myhome/cover_profiles/write");
    assert.deepEqual(write, [{ type: "myhome/cover_profiles/write", entry_id: "one", entity_id: "cover.bath_five", revision: 7, action: "assign", profile_id: null }]);
    assert.equal(tab().querySelector(".cal-tab-done").textContent, fill(it.wiz_T407, { cover: "Bath shutter 5" }));
    assert.deepEqual(rows().map((item) => item.dataset.entity), ["cover.study_four"]);
    assert.equal(section().querySelector(".count").textContent, "1");
    unlink("cover.study_four").click(); await tick();
    confirm().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick();
    release(); await tick(10);
    assert.equal(section(), null, "the last row out: the section goes too");
    assert.equal(tab().querySelector(".cal-list").lastElementChild.classList.contains("cal-list-rows"), true);
  });

  test("with no active cover the notice shows over the empty card too, the section gone", async () => {
    const overview = withDisabled();
    overview.covers = overview.covers.filter((cover) => cover.entity_id === "cover.study_four");
    const { tab, unlink, confirm, section } = await open({ mount: { overview } });
    assert.ok(tab().querySelector(".cal-tab-empty"), "no active cover");
    assert.equal(tab().querySelector(".cal-tab-done"), null);
    unlink("cover.study_four").click(); await tick();
    confirm().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick(10);
    const done = tab().querySelector(".cal-tab-done");
    assert.equal(done?.textContent, fill(it.wiz_T407, { cover: "Study shutter 4" }));
    assert.equal(done.getAttribute("role"), "status");
    assert.ok(tab().querySelector(".cal-tab-empty"));
    assert.equal(section(), null);
  });

  test("Escape with a ⋮ menu open over the question closes the menu first, then the question", async () => {
    const { root, tab, unlink, confirm } = await open();
    const menu = () => tab().querySelector(".cal-menu:not([hidden])");
    const escape = async () => {
      root.activeElement.dispatchEvent(new dom.window.KeyboardEvent("keydown", { key: "Escape", bubbles: true, composed: true })); await tick();
    };
    unlink("cover.study_four").click(); await tick();
    const more = tab().querySelector('[data-action="cal-tab-menu"]'), id = more.dataset.id;
    more.click(); await tick();
    assert.ok(menu(), "the menu is open");
    assert.ok(confirm(), "opening it leaves the question");
    await escape();
    assert.equal(menu(), null, "the menu closes first");
    assert.ok(confirm(), "the question is still there");
    assert.deepEqual([root.activeElement.dataset.action, root.activeElement.dataset.id], ["cal-tab-menu", id], "the focus back on its ⋮");
    await escape();
    assert.equal(confirm(), null, "a second Escape closes the question");
    assert.equal(root.activeElement, unlink("cover.study_four"));
  });

  test("a refusal under the row: another change saved meanwhile reads the data again, «Scollega» on again; the gateway reserved", async () => {
    const { backend, row, unlink, confirm } = await open();
    const callWS = backend.hass.callWS;
    let code = "revision_conflict";
    backend.hass.callWS = async (message) => {
      if (message.type === "myhome/cover_profiles/write") throw Object.assign(new Error(code), { code });
      return callWS(message);
    };
    const reads = () => backend.calls.filter((message) => message.type === "myhome/cover_profiles/overview").length;
    const before = reads();
    unlink("cover.study_four").click(); await tick();
    confirm().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick(10);
    assert.equal(row("cover.study_four").querySelector(".cal-unlink-error").textContent, it.calTabUnlinkConflict, "its own text, not the assignment's");
    assert.equal(row("cover.study_four").querySelector(".cal-travel-confirm"), null, "the question is closed");
    assert.ok(reads() > before, "the data read again");
    assert.equal(unlink("cover.study_four").disabled, false, "Scollega to press again");
    code = "calibration_busy";
    unlink("cover.study_four").click(); await tick();
    assert.equal(row("cover.study_four").querySelector(".cal-unlink-error"), null, "a new question clears the refusal");
    confirm().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick(10);
    assert.equal(row("cover.study_four").querySelector(".cal-unlink-error").textContent, it.profileError_calibration_busy);
  });

  test("with a calibration open on the gateway «Scollega» is off", async () => {
    const { rows, unlink } = await open({ busy: true });
    assert.equal(rows().length, 2);
    assert.equal(unlink("cover.study_four").disabled, true);
    assert.equal(unlink("cover.bath_five").disabled, true);
  });

  test("with the gateway disabled or not loaded «Scollega» is off: Home Assistant would refuse it", async () => {
    for (const [gateway, off] of [[{ state: "not_loaded" }, true], [{ state: "setup_retry" }, true], [{ disabled_by: "user" }, true],
      [{ state: "loaded", disabled_by: null }, false]]) {
      const world = inventory();
      Object.assign(world.gateways[0], gateway);
      const { unlink } = await open({ mount: { inventory: world } });
      assert.deepEqual([unlink("cover.study_four").disabled, unlink("cover.bath_five").disabled], [off, off], JSON.stringify(gateway));
      reset();
    }
  });

  test("numbers in the names count as numbers, as in the list above: 2 before 10", async () => {
    const overview = withDisabled(), world = inventory();
    for (const [id, name] of [["cover.study_four", "Shutter 10"], ["cover.bath_five", "shutter 2"]]) {
      world.entities.find((entity) => entity.entity_id === id).original_name = name;
      overview.covers.find((cover) => cover.entity_id === id).name = name;
    }
    const { rows } = await open({ mount: { overview, inventory: world } });
    assert.deepEqual(rows().map((item) => item.querySelector(".cal-row-name strong").textContent), ["shutter 2", "Shutter 10"]);
  });

  test("the row leaves with its notice, before the data are read again; the next one is unlinked at once", async () => {
    const { backend, tab, rows, unlink, confirm, section } = await open();
    const callWS = backend.hass.callWS, waiting = [];
    let held = false;
    backend.hass.callWS = async (message) => {
      if (message.type === "myhome/cover_profiles/write") held = true;
      else if (held && message.type === "myhome/cover_profiles/overview") await new Promise((resolve) => waiting.push(resolve));
      return callWS(message);
    };
    for (const [id, name, left] of [["cover.bath_five", "Bath shutter 5", ["cover.study_four"]], ["cover.study_four", "Study shutter 4", []]]) {
      unlink(id).click(); await tick();
      confirm().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick(10);
      assert.ok(waiting.length, "the data are still being read");
      assert.equal(tab().querySelector(".cal-tab-done").textContent, fill(it.wiz_T407, { cover: name }));
      assert.deepEqual(rows().map((item) => item.dataset.entity), left);
    }
    assert.deepEqual(backend.calls.filter((message) => message.type === "myhome/cover_profiles/write").map((message) => message.revision), [7, 8],
      "the second one on the revision the first one gave");
    held = false;
    waiting.forEach((resolve) => resolve()); await tick(10);
    assert.equal(section(), null, "the same once read");
  });

  test("the answer of the write never takes back data newer than it, read meanwhile", async () => {
    const { panel, backend, unlink, confirm } = await open();
    const callWS = backend.hass.callWS;
    let answer, held = false;
    backend.hass.callWS = async (message) => {
      if (held && message.type === "myhome/cover_profiles/overview") await new Promise(() => {});
      const result = await callWS(message);
      if (message.type === "myhome/cover_profiles/write") await new Promise((resolve) => { answer = resolve; });
      return result;
    };
    const revision = () => panel._calibrationTab._rows.get("one").data.revision;
    unlink("cover.bath_five").click(); await tick();
    confirm().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick(10);
    // Another change saved, and read, before the answer arrives.
    backend.publishOverview(); await tick(10);
    assert.equal(revision(), 9);
    held = true;
    answer(); await tick(10);
    assert.equal(revision(), 9);
    unlink("cover.study_four").click(); await tick();
    confirm().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick(10);
    assert.equal(backend.calls.filter((message) => message.type === "myhome/cover_profiles/write").at(-1).revision, 9);
  });

  test("only the question's own confirmation writes", async () => {
    const { panel, backend, unlink } = await open();
    await panel._calibrationTab._unlinkAction("cal-tab-disabled-other", unlink("cover.study_four").dataset.id); await tick();
    assert.equal(backend.calls.some((message) => message.type === "myhome/cover_profiles/write"), false);
  });

  test("on one axis: the title and its number, the chips, «Scollega»'s icon and label, the question's buttons", async () => {
    const { section, row, unlink, confirm } = await open();
    const title = section().querySelector(".cal-disabled-title");
    assert.deepEqual([winner(title, "display"), winner(title, "align-items")], ["flex", "center"]);
    assert.deepEqual([winner(title.querySelector(".count"), "display"), winner(title.querySelector(".count"), "align-items")], ["inline-flex", "center"]);
    for (const chip of row("cover.study_four").querySelectorAll(".cal-badge, .cal-profile-chip")) {
      assert.deepEqual([winner(chip, "display"), winner(chip, "align-items"), winner(chip, "line-height")], ["inline-flex", "center", "16px"], chip.className);
    }
    // The badge «Disabilitata» is the neutral chip, as «Da calibrare».
    const badge = row("cover.study_four").querySelector(".cal-badge");
    assert.deepEqual([winner(badge, "background"), winner(badge, "border-color"), winner(badge, "color")], ["var(--panel-surface)", "var(--panel-border)", "var(--panel-text-2)"]);
    assert.deepEqual([winner(unlink("cover.study_four"), "display"), winner(unlink("cover.study_four"), "align-items")], ["inline-flex", "center"]);
    unlink("cover.study_four").click(); await tick();
    for (const button of confirm().querySelectorAll("button")) assert.deepEqual([winner(button, "display"), winner(button, "align-items")], ["inline-flex", "center"]);
    // The title starts where the rows' icons do: 12 px in.
    assert.match(cascadeCss, /\.cal-disabled-head \{ display: grid; gap: var\(--cal-sp-4\); padding: var\(--cal-sp-16\) var\(--cal-sp-12\) var\(--cal-sp-12\);/);
    // Greyed, never a pointer.
    assert.equal(winner(row("cover.study_four").querySelector(".cal-row-name strong"), "color"), "var(--panel-text-2)");
    assert.equal(winner(row("cover.study_four").querySelector(".cal-row-main"), "cursor"), "default");
  });

  test("the pointer over the row leaves «Scollega»'s border as it is; only the one on the button changes it", async () => {
    const { row, unlink } = await open();
    // With a real pointer: the rules of a touch screen, which take the hover away, are left out.
    const css = cascadeCss.replace(block("@media (hover: none) {"), "").replace(/:hover\b/g, "[data-sim-hover]");
    const border = (button) => winner(button, "border-color", css) || winner(button, "border", css).split(" solid ")[1];
    const button = unlink("cover.study_four"), main = row("cover.study_four").querySelector(".cal-row-main");
    const rest = border(button);
    main.setAttribute("data-sim-hover", "");
    assert.equal(border(button), rest);
    button.setAttribute("data-sim-hover", "");
    assert.equal(border(button), "var(--panel-accent)", "its own hover, as every button");
  });

  test("a disabled cover without a name of its own is named by its device, in the row, the question and the notice", async () => {
    // Home Assistant names such an entity by its device (no registry name, no original name) and a disabled entity has no
    // state to give a friendly name: the overview's name is then its entity id.
    const named = inventory();
    for (const [id, device] of [["cover.study_four", "dev-four"], ["cover.bath_five", "dev-five"]]) {
      Object.assign(named.entities.find((entity) => entity.entity_id === id), { name: null, original_name: null, device_id: device });
    }
    const device = (id, name, name_by_user) => ({ id, entry_ids: ["one"], name, name_by_user, area_id: null, manufacturer: "BTicino", model: "Standard",
      disabled_by: null, who: "2", address: null, is_gateway: false, gateway_entry_ids: [], identifiers: [] });
    named.devices.push(device("dev-four", "Study shutter 4 · window", null), device("dev-five", "Bath shutter 5", "Bath shutter 5 · door"));
    const overview = withDisabled();
    for (const cover of overview.covers.filter((item) => item.disabled_by)) cover.name = cover.entity_id;
    const context = await mount({ language: "it", inventory: named, overview });
    const section = () => context.tab().querySelector(".cal-disabled");
    const row = (id) => section().querySelector(`.cal-row[data-entity="${id}"]`);
    assert.deepEqual([...section().querySelectorAll(".cal-row-name strong")].map((name) => name.textContent),
      ["Bath shutter 5 · door", "Study shutter 4 · window"], "the device's name, the one given by the user first");
    row("cover.study_four").querySelector('[data-action="cal-tab-disabled-unlink"]').click(); await tick();
    assert.equal(section().querySelector(".cal-travel-confirm").textContent,
      fill(it.calTabUnlinkConfirm, { cover: "Study shutter 4 · window", profile: "tall_two_leaf" }));
    section().querySelector('[data-action="cal-tab-disabled-confirm"]').click(); await tick(10);
    assert.equal(context.tab().querySelector(".cal-tab-done").textContent, fill(it.wiz_T407, { cover: "Study shutter 4 · window" }));
  });

  test("the question opened on the last row comes into view, the focus on Annulla without scrolling", async () => {
    const proto = dom.window.HTMLElement.prototype, into = proto.scrollIntoView, focus = proto.focus;
    const scrolled = [], focused = [];
    proto.scrollIntoView = function (option) { scrolled.push([this.className, option]); };
    proto.focus = function (option) { focused.push([this.dataset.action, option]); return focus.call(this, option); };
    try {
      const { root, unlink, confirm } = await open();
      unlink("cover.study_four").click(); await tick();
      assert.deepEqual(scrolled, [["cal-inline-below cal-unlink-confirm", { block: "nearest" }]], "brought into view, to the nearest edge");
      assert.deepEqual(focused.at(-1), ["cal-tab-disabled-cancel", { preventScroll: true }]);
      assert.equal(root.activeElement, confirm().querySelector('[data-action="cal-tab-disabled-cancel"]'));
    } finally { proto.scrollIntoView = into; proto.focus = focus; }
  });
});
