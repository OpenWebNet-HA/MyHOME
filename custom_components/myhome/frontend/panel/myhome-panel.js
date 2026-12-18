/** MyHOME sidepanel. Configuration stays in Home Assistant's native registries. */
const MODULE_VERSION = new URL(import.meta.url).searchParams.get("v");
const assetUrl = (name) => {
  const url = new URL(name, import.meta.url);
  url.search = new URL(import.meta.url).search;
  return url.href;
};
/**
 * Safari 26 can hand a module that is still in its top-level `await` to a second module importing it at the same
 * moment, and that one then reads its exports too early ("Cannot access 'CoverCalibration' before initialization": a
 * blank panel). So the modules load layer by layer: each layer imports only modules of the layers before it, which have
 * all finished by then, and the modules of one layer never import each other. The bus monitor's view and its texts are
 * not here: `panel-bus-monitor.js` still loads them only when the Bus section opens. A test keeps the layers true to
 * the imports and checks that every module of the panel is either in one layer or loaded on demand
 * (`panel-module-layers.test.mjs`).
 */
export const MODULE_LAYERS = [
  ["panel-dom.js", "panel-model.js", "panel-translations.js", "panel-calibration-visual.js",
   "panel-calibration-layout.js", "panel-calibration-morph.js", "panel-calibration-illustrations-svg.js"],
  ["panel-cover-calibration.js", "panel-calibration-text.js", "panel-cover-geometry.js", "panel-profile-presentation.js",
   "panel-calibration-illustration.js"],
  ["panel-calibration-gateway.js", "panel-calibration-screens.js", "panel-profile-assign.js", "panel-cover-profiles.js",
   "panel-cover-profile-list.js", "panel-bus-monitor.js"],
  ["panel-calibration-wizard.js", "panel-profile-catalogue-editor.js"],
  ["panel-calibration-tab.js"],
];
const loaded = {};
for (const layer of MODULE_LAYERS) {
  const modules = await Promise.all(layer.map((name) => import(assetUrl(name))));
  layer.forEach((name, index) => { loaded[name] = modules[index]; });
}
const [{ translations }, model, { escapeHtml, normalizeLocale, replacePreservingFocus }, { BusMonitorSection }, { CoverProfileEditor }, { CoverProfileList }, { ProfileCatalogueEditor }, { CalibrationTab }] = [
  "panel-translations.js", "panel-model.js", "panel-dom.js", "panel-bus-monitor.js", "panel-cover-profiles.js",
  "panel-cover-profile-list.js", "panel-profile-catalogue-editor.js", "panel-calibration-tab.js",
].map((name) => loaded[name]);
const SETTINGS_URL = "/config/integrations/integration/myhome";
const CATEGORY_VIEW_STORAGE_KEY = "myhome-panel-category-view-v1";
const deviceUrl = (id) => `/config/devices/device/${encodeURIComponent(id)}`;

class MyHomePanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.shadowRoot.addEventListener("click", (event) => this._onClick(event));
    this._entryId = "";
    this._view = "entities";
    this._filters = { query: "", category: "", area: "" };
    this._expandedDevices = new Set();
    this._expandedSecondary = new Set();
    this._expandedGateways = new Set();
    this._searchCollapsedDevices = new Set();
    this._searchCollapsedSecondary = new Set();
    this._toastTimer = null;
    this._categoryMode = "all";
    this._selectedWho = "";
    try {
      const saved = JSON.parse(window.localStorage.getItem(CATEGORY_VIEW_STORAGE_KEY));
      if (["all", "single"].includes(saved?.mode)) this._categoryMode = saved.mode;
      if (typeof saved?.who === "string" && (/^\d+$/.test(saved.who) || [model.WHO_UNKNOWN, model.WHO_GATEWAY].includes(saved.who))) this._selectedWho = saved.who;
    } catch { /* Navigation remains available when browser storage is blocked. */ }
    this._session = 0;
    this._unsubs = [];
    this._busMonitor = new BusMonitorSection();
    this._profileEditor = new CoverProfileEditor();
    this._profileList = new CoverProfileList();
    this._catalogueEditor = new ProfileCatalogueEditor();
    this._calibrationTab = new CalibrationTab();
    this._coverView = "devices";
    // A tab may object to being left (an open calibration): see setBeforeLeave().
    this._beforeLeave = null;
    this._visibilityChanged = () => this._updatePolling();
    this._locationChanged = () => this._guardedLocation("location");
    // Review nit: the browser's Back/Forward goes through the tab's guard too (a live calibration asks first).
    this._popped = () => this._guardedLocation("popstate");
    this._leftPanel = false;
  }

  set hass(value) {
    const previous = this._hass;
    this._hass = value;
    if (!this.isConnected || !value) return;
    if (!previous || previous.connection !== value.connection) {
      this._stop({ deferLayerPop: Boolean(previous) });
      this._start();
    } else if (previous.language !== value.language) {
      this._buildShell(true);
      this._renderInventory();
    } else {
      this._updateStates();
    }
    this._updateMenu();
    this._busMonitor.hass = value;
  }

  get hass() { return this._hass; }
  set route(value) { this._route = value; if (this._started) this._syncGatewayFromUrl(); }
  set panel(value) { this._panel = value; this._renderVersions(); }
  set narrow(value) { this._narrow = value; this._updateMenu(); }

  connectedCallback() {
    // HA can assign properties while this module is still awaiting its imports.
    // Replay those own properties through the setters after the element upgrades,
    // otherwise they shadow the setters and the first mount never starts.
    // Restore panel/menu configuration before hass can initiate rendering.
    for (const property of ["panel", "narrow", "route", "hass"]) {
      if (!Object.prototype.hasOwnProperty.call(this, property)) continue;
      const value = this[property];
      delete this[property];
      this[property] = value;
    }
    if (this._hass) this._start();
  }
  disconnectedCallback() { this._stop(); }

  _t(key) {
    const language = String(this._hass?.language || "en").toLowerCase().split(/[-_]/)[0];
    return translations[language]?.[key] || translations.en[key] || key;
  }

  _start() {
    if (this._started) return;
    this._started = true;
    this._busMonitor.hass = this._hass;
    this._buildShell();
    window.addEventListener("popstate", this._popped);
    window.addEventListener("location-changed", this._locationChanged);
    const rendered = this._syncGatewayFromUrl();
    if (!rendered) this._renderInventory();
    document.addEventListener("visibilitychange", this._visibilityChanged);
    this._updatePolling();
    const session = this._session;
    for (const type of ["entity_registry_updated", "device_registry_updated", "area_registry_updated"]) {
      this._hass.connection.subscribeEvents(() => {
        if (session !== this._session || !this.isConnected || document.hidden) return;
        clearTimeout(this._refreshTimer);
        this._refreshTimer = setTimeout(() => this._refresh(), 150);
      }, type).then((unsub) => {
        if (!this.isConnected || session !== this._session) unsub();
        else this._unsubs.push(unsub);
      }).catch(() => { /* Polling remains available if event subscription fails. */ });
    }
  }

  _updatePolling() {
    clearInterval(this._timer);
    clearTimeout(this._refreshTimer);
    this._timer = null;
    if (!this._started || document.hidden) return;
    // Reconcile runtime status and any registry events missed while hidden.
    this._refresh();
    this._timer = setInterval(() => this._refresh(), 15000);
  }

  _stop({ deferLayerPop = false } = {}) {
    this._profileEditor.close(); this._catalogueEditor.close();
    this._profileList.clear(); this._calibrationTab.clear({ deferLayerPop });
    this._started = false;
    this._cancelPendingCoverClear();
    this._locationAsking = null;
    this._popAsking = null;
    document.removeEventListener("visibilitychange", this._visibilityChanged);
    window.removeEventListener("popstate", this._popped);
    window.removeEventListener("location-changed", this._locationChanged);
    this._session++;
    clearInterval(this._timer);
    clearTimeout(this._refreshTimer);
    this._timer = null;
    this._hideToast();
    this._loading = false;
    this._refreshAgain = false;
    for (const unsub of this._unsubs.splice(0)) unsub();
    this._removeMonitor();
    this.shadowRoot.querySelector("dialog")?.close();
    const leftPanel = !this._isPanelUrl();
    if (leftPanel) {
      this._leftPanel = true;
      this._entryQuery = undefined;
      this._urlQuery = null;
      this._lastUrlParts = null;
      this._pendingDeepLink = null;
    } else if (this._lastUrlParts?.tab === "calibration") {
      this._urlQuery = null;
      this._pendingDeepLink = null;
    }
  }

  async _refresh() {
    if (!this.isConnected || !this._hass || document.hidden) return;
    if (this._loading) { this._refreshAgain = true; return; }
    const session = this._session;
    this._loading = true;
    this._setBusy(true);
    try {
      const data = await this._hass.callWS({ type: "myhome/panel/inventory" });
      if (session !== this._session || !this.isConnected) return;
      const changed = JSON.stringify(this._data) !== JSON.stringify(data);
      this._data = data;
      this._showError("");
      if (!this._selectedInitially && data.gateways.length) {
        this._entryId = data.gateways[0].entry_id;
        this._selectedInitially = true;
      }
      const deepLink = this._resolvePendingDeepLink();
      if (this._entryId && !data.gateways.some((entry) => entry.entry_id === this._entryId)) {
        this._showError(this._t("gatewayNotFound"));
      }
      if (changed || deepLink) this._renderInventory();
      if (deepLink) {
        this._applyCalibrationDeepLink(deepLink);
        this.shadowRoot.getElementById("cover-calibration-tab")?.scrollIntoView?.({ block: "start" });
      }
      this._profileList.refresh();
      this._calibrationTab.refresh();
    } catch (error) {
      if (session === this._session) this._showError(this._t("loadError"));
    } finally {
      if (session === this._session) {
        this._loading = false;
        this._setBusy(false);
        if (this._refreshAgain) { this._refreshAgain = false; this._refresh(); }
      }
    }
  }

  _isPanelUrl(url = new URL(window.location.href)) {
    const prefix = `/${String(this._panel?.url_path || "myhome").replace(/^\/+|\/+$/g, "")}`;
    return url.pathname === prefix || url.pathname.startsWith(`${prefix}/`);
  }

  _readUrlQuery(url = new URL(window.location.href)) {
    const entryId = url.searchParams.get("entry_id") || null;
    const rawTab = (url.searchParams.get("tab") || "").trim().toLowerCase();
    const tab = rawTab === "calibration" ? "calibration" : null;
    const cover = tab === "calibration" ? (url.searchParams.get("cover") || "").trim() || null : null;
    return { entryId, tab, cover, key: JSON.stringify([entryId, tab, cover]) };
  }

  _writeUrlQuery(url, parts) {
    for (const [param, value] of [["entry_id", parts?.entryId], ["tab", parts?.tab], ["cover", parts?.cover]]) {
      if (value) url.searchParams.set(param, value);
      else url.searchParams.delete(param);
    }
  }

  _cancelPendingCoverClear() {
    this._clearCoverCancel?.();
    this._clearCoverCancel = null;
  }

  _clearDeepLinkParams({ keepTab = false } = {}) {
    this._cancelPendingCoverClear();
    this._pendingDeepLink = null;
    const url = new URL(window.location.href);
    if (!this._isPanelUrl(url)) return;
    const clearTab = !keepTab && url.searchParams.has("tab");
    const clearCover = url.searchParams.has("cover");
    if (!clearTab && !clearCover) return;
    if (clearTab) url.searchParams.delete("tab");
    if (clearCover) url.searchParams.delete("cover");
    window.history.replaceState(window.history.state, "", url);
    const parts = this._readUrlQuery(url);
    this._entryQuery = parts.entryId;
    this._urlQuery = parts.key;
    this._lastUrlParts = parts;
  }

  _clearDeepLinkCoverOnClose(expectedCover) {
    this._cancelPendingCoverClear();
    const session = this._session;
    const tryClear = () => {
      if (session !== this._session || !this.isConnected || this._coverView !== "calibration"
        || this._calibrationTab._page || this._calibrationTab._assign || this._calibrationTab._mode.kind === "wizard") {
        return;
      }
      const url = new URL(window.location.href);
      if (!this._isPanelUrl(url)) return;
      const currentCover = (url.searchParams.get("cover") || "").trim() || null;
      if (currentCover !== expectedCover) return;
      this._clearDeepLinkParams({ keepTab: true });
    };
    const pendingLayer = window.history.state?.myhomeCalibration;
    if (pendingLayer == null) {
      tryClear();
      return;
    }
    // Wait for CalibrationTab._layerPop()'s async history.back() popstate to leave the layer entry before rewriting URL.
    let done = false;
    let timer = null;
    const finish = () => {
      if (done) return;
      done = true;
      window.removeEventListener("popstate", onPop);
      clearTimeout(timer);
      if (this._clearCoverCancel === cancel) this._clearCoverCancel = null;
      tryClear();
    };
    const onPop = () => {
      if (window.history.state?.myhomeCalibration === pendingLayer) return;
      finish();
    };
    const cancel = () => {
      if (done) return;
      done = true;
      window.removeEventListener("popstate", onPop);
      clearTimeout(timer);
    };
    this._clearCoverCancel = cancel;
    window.addEventListener("popstate", onPop);
    timer = setTimeout(finish, 500);
  }

  _resolvePendingDeepLink() {
    const deepLink = this._pendingDeepLink;
    if (!deepLink || !this._data) return null;
    this._pendingDeepLink = null;
    if (deepLink.tab !== "calibration") return null;
    let targetEntryId = deepLink.entryId || "";
    if (!targetEntryId && deepLink.cover) {
      const matched = this._data.entities.find(
        (item) => item.domain === "cover" && (item.entity_id === deepLink.cover || item.unique_id === deepLink.cover),
      );
      targetEntryId = matched?.entry_id || "";
    }
    if (!targetEntryId) targetEntryId = this._entryId || this._data.gateways[0]?.entry_id || "";
    if (!targetEntryId || !this._data.gateways.some((entry) => entry.entry_id === targetEntryId)) return null;
    if (targetEntryId !== this._entryId) this._removeMonitor();
    this._entryId = targetEntryId;
    this._selectedInitially = true;
    this._view = "entities";
    this._coverView = "calibration";
    if (this._categoryMode === "single") this._selectedWho = "2";
    let coverEntityId = null;
    if (deepLink.cover) {
      const matched = this._data.entities.find(
        (item) => item.entry_id === targetEntryId
          && (item.entity_id === deepLink.cover || item.unique_id === deepLink.cover),
      );
      coverEntityId = matched?.entity_id || deepLink.cover;
    }
    return { entryId: targetEntryId, cover: coverEntityId, rawCover: deepLink.cover || null };
  }

  _applyCalibrationDeepLink(deepLink, { fromPopstate = false } = {}) {
    if (!deepLink) return;
    if (deepLink.cover) {
      this._calibrationTab.leaveWizardForNavigation({ keepLayer: true });
      const rawCover = deepLink.rawCover;
      const openCover = () => {
        const accepted = this._calibrationTab.requestCover(deepLink.entryId, deepLink.cover, {
          replace: true,
          returnTo: () => this._clearDeepLinkCoverOnClose(rawCover),
        });
        if (!accepted) this._calibrationTab.dismissOverlay();
      };
      if (fromPopstate) this._calibrationTab.withDeferredLayerPush(openCover);
      else openCover();
      return;
    }
    this._calibrationTab.dismissOverlay();
  }

  /**
   * Back/Forward or in-app navigation to another gateway or deep-link target: the tab's guard first. While it asks,
   * the address goes back to the view shown; leaving then proceeds to the target asked for. A second Back or
   * location-changed while the question is open returns to the view shown without asking twice. Non-panel Home
   * Assistant URLs are never rewritten.
   */
  _guardedLocation(source = "popstate") {
    const url = new URL(window.location.href);
    if (!this._isPanelUrl(url)) {
      this._leftPanel = true;
      return;
    }
    if (source === "location") {
      if (this._locationAsking || this._popAsking) {
        const back = new URL(url.href);
        this._writeUrlQuery(back, this._lastUrlParts);
        if (back.href !== url.href) history.replaceState(history.state, "", back.href);
        return;
      }
      const next = this._readUrlQuery(url);
      const wouldChange = next.key !== this._urlQuery
        || (next.tab === null && (this._view !== "entities" || this._coverView !== "devices"))
        || (next.tab === "calibration" && (
          this._view !== "entities"
          || this._coverView !== "calibration"
          || Boolean(next.cover)
          || this._calibrationTab.hasOpenOverlay()
        ));
      const pending = wouldChange && this._beforeLeave ? this._beforeLeave() : null;
      if (!pending) { this._syncGatewayFromUrl({ explicit: true }); return; }
      const targetHref = url.href;
      const back = new URL(url.href);
      this._writeUrlQuery(back, this._lastUrlParts);
      history.replaceState(history.state, "", back.href);
      const asking = Promise.resolve(pending).then((leave) => {
        if (this._locationAsking === asking) this._locationAsking = null;
        if (!leave || !this.isConnected || !this._isPanelUrl()) return;
        history.replaceState(history.state, "", targetHref);
        this._syncGatewayFromUrl({ explicit: true });
      }, () => {
        if (this._locationAsking === asking) this._locationAsking = null;
      });
      this._locationAsking = asking;
      return;
    }
    const skip = this._popSkip;
    this._popSkip = null;
    if (skip === "stay") return;
    if (skip === "sync") { this._syncGatewayFromUrl({ fromPopstate: true }); return; }
    if (this._popAsking || this._locationAsking) { this._popSkip = "stay"; history.forward(); return; }
    const next = this._readUrlQuery(url);
    const pending = next.key !== this._urlQuery && this._beforeLeave ? this._beforeLeave() : null;
    if (!pending) { this._syncGatewayFromUrl({ fromPopstate: true }); return; }
    const back = new URL(url.href);
    this._writeUrlQuery(back, this._lastUrlParts);
    history.pushState(null, "", back.href);
    const asking = Promise.resolve(pending).then((leave) => {
      if (this._popAsking === asking) this._popAsking = null;
      if (!leave || !this.isConnected || !this._isPanelUrl()) return;
      this._popSkip = "sync";
      history.back();
    }, () => {
      if (this._popAsking === asking) this._popAsking = null;
    });
    this._popAsking = asking;
  }

  _syncGatewayFromUrl({ explicit = false, fromPopstate = false } = {}) {
    if (!this.isConnected) return false;
    const url = new URL(window.location.href);
    if (!this._isPanelUrl(url)) {
      this._leftPanel = true;
      return false;
    }
    if (fromPopstate && this._calibrationTab.isPoppingLayer(url)) return false;
    if (
      fromPopstate &&
      !this._data &&
      this._pendingDeepLink?.cover &&
      this._pendingDeepLink.layer != null &&
      this._pendingDeepLink.layerAt === url.href &&
      window.history.state?.myhomeCalibration !== this._pendingDeepLink.layer
    ) {
      this._clearDeepLinkParams({ keepTab: true });
      if (this._lastUrlParts?.tab === "calibration") {
        this._pendingDeepLink = {
          entryId: this._lastUrlParts.entryId,
          tab: "calibration",
          cover: null,
          layer: null,
          layerAt: null,
        };
      }
      return false;
    }
    const parts = this._readUrlQuery(url);
    const returningFromOtherPage = this._leftPanel;
    const sameQuery = this._urlQuery === parts.key;
    if (sameQuery && !returningFromOtherPage) {
      if (!explicit) return false;
      if (parts.tab === null && this._view === "entities" && this._coverView === "devices") return false;
      if (parts.tab === "calibration" && !parts.cover && this._view === "entities" && this._coverView === "calibration"
        && !this._calibrationTab.hasOpenOverlay()) return false;
    }
    this._cancelPendingCoverClear();
    this._leftPanel = false;
    const prevTab = this._lastUrlParts?.tab || null;
    const gatewayChanged = this._entryQuery !== parts.entryId;
    this._entryQuery = parts.entryId;
    this._urlQuery = parts.key;
    this._lastUrlParts = parts;
    this._profileEditor.close(); this._catalogueEditor.close();
    if (gatewayChanged) {
      this._entryId = parts.entryId || this._data?.gateways[0]?.entry_id || "";
      this._selectedInitially = Boolean(this._entryId);
      this._removeMonitor();
    }
    this._view = "entities";
    if (parts.tab === "calibration") {
      this._coverView = "calibration";
      if (this._categoryMode === "single") this._selectedWho = "2";
      this._filters = { query: "", category: "", area: "" };
      const search = this.shadowRoot.getElementById("search");
      if (search) search.value = "";
      const historyLayer = window.history.state?.myhomeCalibration;
      const layer = parts.cover && Number.isInteger(historyLayer) && historyLayer > 0 ? historyLayer : null;
      this._pendingDeepLink = {
        entryId: parts.entryId,
        tab: "calibration",
        cover: parts.cover,
        layer,
        layerAt: layer ? url.href : null,
      };
    } else {
      this._pendingDeepLink = null;
      if (prevTab === "calibration" || explicit || returningFromOtherPage) this._coverView = "devices";
    }
    if (this._data) {
      const deepLink = this._resolvePendingDeepLink();
      this._showError(this._entryId && !this._data.gateways.some((item) => item.entry_id === this._entryId)
        ? this._t("gatewayNotFound") : "");
      this._renderInventory();
      if (deepLink) {
        this._applyCalibrationDeepLink(deepLink, { fromPopstate });
        this.shadowRoot.getElementById("cover-calibration-tab")?.scrollIntoView?.({ block: "start" });
      }
      return true;
    }
    for (const button of this.shadowRoot.querySelectorAll("[data-view]")) {
      button.setAttribute("aria-pressed", String(button.dataset.view === this._view));
    }
    return false;
  }

  _setBusy(busy) {
    const button = this.shadowRoot.querySelector('[data-action="refresh"]');
    if (button) button.disabled = busy;
  }

  _showError(message) {
    const element = this.shadowRoot.getElementById("error");
    if (element) { element.textContent = message; element.hidden = !message; }
  }

  _updateMenu() {
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) { menu.hass = this._hass; menu.narrow = this._narrow; }
  }

  _renderVersions() {
    // Show the bundle actually loaded by this tab, even after a backend update.
    const version = MODULE_VERSION || this._panel?.config?.panel_version || this._data?.panel_version;
    const label = this.shadowRoot.getElementById("panel-version");
    if (label) label.textContent = `${this._t("panelVersion")}${version ? ` v${version}` : ""}`;
    const integration = this.shadowRoot.getElementById("version");
    if (integration) integration.textContent = this._data?.version ? `${this._t("integrationVersion")} v${this._data.version}` : "";
  }

  _buildShell(preserveMonitor = false) {
    this._profileEditor.close(); this._catalogueEditor.close();
    const monitor = preserveMonitor ? this._busMonitor.view : null;
    const focused = monitor?.shadowRoot?.activeElement;
    if (!monitor) this._removeMonitor();
    const t = (key) => escapeHtml(this._t(key));
    this.shadowRoot.innerHTML = `
      <link rel="stylesheet" href="${escapeHtml(assetUrl("myhome-panel.css"))}">
      <link rel="stylesheet" href="${escapeHtml(assetUrl("panel-calibration.css"))}">
      <header class="topbar"><ha-menu-button></ha-menu-button>
        <div class="brand-group"><div class="brand-mark" aria-hidden="true"><ha-icon icon="mdi:home-lightning-bolt"></ha-icon></div>
          <div class="brand-text"><div class="brand">My<span>HOME</span></div>
            <div class="versions"><span id="panel-version"></span><span id="version"></span></div></div></div>
        <div class="topbar-actions"><button data-action="refresh" class="ghost" title="${t("refresh")}" aria-label="${t("refresh")}"><ha-icon icon="mdi:refresh" aria-hidden="true"></ha-icon></button>
        <a class="button ghost" href="${SETTINGS_URL}" aria-label="${t("settings")}"><ha-icon icon="mdi:cog-outline" aria-hidden="true"></ha-icon><span>${t("settingsShort")}</span></a></div>
      </header>
      <main>
        <h1 class="visually-hidden">${t("subtitle")}</h1>
        <div id="error" class="notice error" role="alert" hidden></div>
        <section id="gateways" class="gateway-grid" aria-label="${t("gateway")}"></section>
        <nav class="tabs" aria-label="MyHOME">
          ${[["entities", "mdi:view-list-outline"], ["bus", "mdi:swap-horizontal"]].map(([view, icon]) => `<button data-view="${view}" aria-pressed="${view === this._view}"><ha-icon icon="${icon}" aria-hidden="true"></ha-icon>${t(view)} <span class="count" id="count-${view}" ${view === "bus" ? "hidden" : ""}></span></button>`).join("")}
          <p class="muted" id="totals"></p>
        </nav>
        <section id="who-navigation" class="who-navigation" hidden>
          <p id="category-view-label" class="visually-hidden" aria-live="polite"></p>
          <nav id="who-buttons" class="who-buttons" aria-label="${t("whoCategory")}"></nav>
        </section>
        <div class="filters" id="filters">
          <label>${t("searchShort")}<input id="search" type="search" aria-label="${t("search")}" placeholder="${t("searchPlaceholder")}" value="${escapeHtml(this._filters.query)}"></label>
          <label>${t("category")}<select id="category"></select></label>
          <label>${t("area")}<select id="area"></select></label>
        </div>
        <section id="items" class="who-groups"></section>
        <p class="muted" id="discovery-help">${t("discoveryHelp")}</p>
        <section id="monitor" hidden></section>
        <p id="toast" class="muted" role="status" popover="manual"></p>
      </main><div id="dialog-host"></div>`;
    if (monitor) {
      this.shadowRoot.getElementById("monitor").append(monitor);
      focused?.focus();
    }
    for (const [id, key] of [["search", "query"], ["category", "category"], ["area", "area"]]) {
      this.shadowRoot.getElementById(id).addEventListener(id === "search" ? "input" : "change", async (event) => {
        // The type and area filters may hide the tab: it is asked first, and the filter goes back if it objects.
        const field = event.target, pending = key !== "query" && this._beforeLeave ? this._beforeLeave() : null;
        if (pending && !(await pending)) { field.value = this._filters[key]; return; }
        this._filters[key] = field.value;
        if (key === "query") {
          this._searchCollapsedDevices.clear();
          this._searchCollapsedSecondary.clear();
        }
        this._renderContent();
      });
    }
    this._updateMenu();
    this._renderVersions();
  }

  _selectGateway(entryId) {
    if (entryId === this._entryId || !this._data?.gateways.some((item) => item.entry_id === entryId)) return;
    this._cancelPendingCoverClear();
    this._profileEditor.close(); this._catalogueEditor.close();
    this._removeMonitor();
    this._pendingDeepLink = null;
    this._entryId = entryId;
    this._selectedInitially = true;
    const url = new URL(window.location.href);
    if (this._isPanelUrl(url)) {
      url.searchParams.set("entry_id", entryId);
      url.searchParams.delete("tab");
      url.searchParams.delete("cover");
      window.history.replaceState(window.history.state, "", url);
    }
    const parts = { entryId, tab: null, cover: null, key: JSON.stringify([entryId, null, null]) };
    this._entryQuery = entryId;
    this._urlQuery = parts.key;
    this._lastUrlParts = parts;
    this._showError("");
    this._renderInventory();
  }

  _scope() { return model.scopedInventory(this._data, this._entryId); }

  _renderInventory() {
    const root = this.shadowRoot;
    if (!root.getElementById("items")) return;
    if (!this._data) {
      root.getElementById("items").innerHTML = this._empty(this._t("loading"));
      return;
    }
    const data = this._data;
    const scope = this._scope();
    const t = (key) => escapeHtml(this._t(key));
    this._renderVersions();
    root.getElementById("totals").textContent = `${scope.devices.length} ${this._t("devices").toLocaleLowerCase()} · ${scope.entities.length} ${this._t("entities").toLocaleLowerCase()}`;
    const gatewayCards = data.gateways.map((item) => {
      const status = item.disabled_by ? "disabled" : item.state === "loaded" ? (item.connected ? "connected" : "disconnected") : item.state;
      const devices = data.devices.filter((device) => device.entry_ids.includes(item.entry_id)).length;
      const entities = data.entities.filter((entity) => entity.entry_id === item.entry_id).length;
      const detailsId = escapeHtml(`gateway-details-${encodeURIComponent(item.entry_id)}`);
      const expanded = this._expandedGateways.has(item.entry_id);
      return `<div class="gateway-overview"><button type="button" class="gateway-card" data-action="select-gateway" data-id="${escapeHtml(item.entry_id)}" aria-pressed="${item.entry_id === this._entryId}" aria-controls="items monitor"><span class="gateway-name"><ha-icon icon="${item.serial_port ? "mdi:serial-port" : "mdi:router-network"}" aria-hidden="true"></ha-icon><span>${escapeHtml(item.title)}</span><ha-icon class="gateway-selected" icon="mdi:check-circle-outline" aria-hidden="true"></ha-icon></span>
        <span class="gateway-summary"><span>${escapeHtml(item.model)}</span><span class="badge ${status === "connected" ? "online" : "offline"}">${t(status)}</span></span></button>
        <button type="button" class="gateway-details-toggle icon-button" data-action="gateway-details" data-id="${escapeHtml(item.entry_id)}" aria-expanded="${expanded}" aria-controls="${detailsId}" aria-label="${t("details")}: ${escapeHtml(item.title)}" title="${t("details")}"><ha-icon icon="mdi:information-outline" aria-hidden="true"></ha-icon></button>
        <div class="gateway-technical" id="${detailsId}" ${expanded ? "" : "hidden"}><span class="muted gateway-address">${escapeHtml(item.host ? `${item.host}${item.port ? `:${item.port}` : ""}` : item.serial_port || "")}</span>
        <span class="gateway-meta"><span>${devices} ${t("devices")}</span><span>${entities} ${t("entities")}</span>${item.firmware ? `<span>${t("firmware")} ${escapeHtml(item.firmware)}</span>` : ""}</span></div></div>`;
    }).join("");
    replacePreservingFocus(root.getElementById("gateways"), gatewayCards);
    root.getElementById("count-entities").textContent = scope.entities.length;
    const categories = [...new Set(scope.entities.map((item) => item.domain))].sort();
    if (this._filters.category && !categories.includes(this._filters.category)) this._filters.category = "";
    root.getElementById("category").innerHTML = `<option value="">${t("allCategories")}</option>` + categories.map((category) => `<option value="${escapeHtml(category)}">${t(category)}</option>`).join("");
    root.getElementById("category").value = this._filters.category;
    if (this._filters.area && this._filters.area !== "__none__" && !data.areas.some((area) => area.id === this._filters.area)) this._filters.area = "";
    root.getElementById("area").innerHTML = `<option value="">${t("allAreas")}</option><option value="__none__">${t("noArea")}</option>` + this._areaOptions();
    root.getElementById("area").value = this._filters.area;
    this._renderContent();
  }

  _areaOptions() {
    return [...this._data.areas].sort((a, b) => a.name.localeCompare(b.name)).map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.name)}</option>`).join("");
  }

  _empty(title, description = "") {
    return `<div class="empty"><h2>${escapeHtml(title)}</h2><p class="muted">${escapeHtml(description)}</p></div>`;
  }

  _whoLabel(who) {
    if (who === model.WHO_GATEWAY) return this._t("whoGateway");
    if (who === model.WHO_UNKNOWN) return this._t("whoUnknown");
    const key = `who_${who}`;
    const label = this._t(key);
    return label === key ? `WHO ${who}` : `WHO ${who} · ${label}`;
  }

  _inventoryCount(items) {
    const entities = items.filter((item) => item.entity_id).length;
    const devices = items.length - entities;
    return [entities ? `${entities} ${this._t("entities")}` : "", devices ? `${devices} ${this._t("devices")}` : ""].filter(Boolean).join(" · ");
  }

  _setCategoryView(mode, who = this._selectedWho) {
    this._categoryMode = mode;
    this._selectedWho = who;
    try {
      window.localStorage.setItem(CATEGORY_VIEW_STORAGE_KEY, JSON.stringify({ mode, who }));
    } catch { /* This preference is optional; it never changes HA configuration. */ }
    this._renderContent();
  }

  _renderCategoryNavigation(groups) {
    const root = this.shadowRoot;
    if (!groups.some(([who]) => who === this._selectedWho)) this._selectedWho = groups[0]?.[0] || "";
    root.getElementById("who-navigation").hidden = !groups.length;
    const all = this._categoryMode === "all";
    root.getElementById("category-view-label").textContent = all ? this._t("allWhoCategories") : this._whoLabel(this._selectedWho);
    const nav = root.getElementById("who-buttons");
    const allMembers = groups.flatMap(([, members]) => members);
    const allCount = this._inventoryCount(allMembers);
    const allButton = `<button type="button" class="who-pill-all" data-action="select-who" data-who="all" aria-pressed="${all}" aria-controls="items" title="${escapeHtml(allCount ? `${this._t("allWhoCategories")} · ${allCount}` : this._t("allWhoCategories"))}"><ha-icon icon="mdi:layers-outline" aria-hidden="true"></ha-icon><span class="who-label">${escapeHtml(this._t("whoAll"))}</span><span class="count" aria-label="${escapeHtml(allCount)}">${allMembers.length}</span></button>`;
    const buttons = allButton + groups.map(([who, members]) => {
      const shortKey = { "1": "light", "2": "cover", "4": "climate" }[who];
      const known = this._t(`who_${who}`) !== `who_${who}`;
      const isSpecial = who === model.WHO_UNKNOWN || who === model.WHO_GATEWAY;
      const label = shortKey ? this._t(shortKey)
        : who === model.WHO_GATEWAY ? this._t("whoGateway")
          : who === model.WHO_UNKNOWN ? this._t("whoUnknown")
            : known ? this._t(`who_${who}`) : `WHO ${who}`;
      const icon = who === model.WHO_GATEWAY ? "mdi:router-network"
        : { "0": "mdi:movie-open-outline", "1": "mdi:lightbulb-outline", "2": "mdi:window-shutter", "3": "mdi:power-plug-outline", "4": "mdi:thermometer", "5": "mdi:shield-home-outline", "13": "mdi:router-network", "16": "mdi:speaker", "18": "mdi:lightning-bolt", "25": "mdi:gesture-tap-button" }[who] || "mdi:shape-outline";
      return `<button type="button" data-action="select-who" data-who="${escapeHtml(who)}" aria-pressed="${!all && who === this._selectedWho}" aria-controls="items" title="${escapeHtml(this._inventoryCount(members))}"><ha-icon icon="${icon}" aria-hidden="true"></ha-icon><span class="who-label">${escapeHtml(label)}${!isSpecial && (known || shortKey) ? `<span class="who-code"> · WHO ${escapeHtml(who)}</span>` : ""}</span><span class="count" aria-label="${escapeHtml(this._inventoryCount(members))}">${members.length}</span></button>`;
    }).join("");
    // Keep keyboard focus and horizontal position when registry updates rebuild buttons.
    if (nav.innerHTML !== buttons) {
      const focusedWho = nav.contains(root.activeElement) ? root.activeElement.dataset.who : null;
      const scrollLeft = nav.scrollLeft;
      nav.innerHTML = buttons;
      if (focusedWho) [...nav.children].find((button) => button.dataset.who === focusedWho)?.focus({ preventScroll: true });
      nav.scrollLeft = scrollLeft;
    }
  }

  _hasActiveSearch() { return Boolean(this._filters.query.trim()); }

  _renderContent() {
    if (!this._data) return;
    const root = this.shadowRoot;
    const isBus = this._view === "bus";
    root.getElementById("who-navigation").hidden = isBus || !this._data.gateways.length;
    for (const button of root.querySelectorAll("[data-view]")) button.setAttribute("aria-pressed", String(button.dataset.view === this._view));
    root.getElementById("filters").hidden = isBus || !this._data.gateways.length;
    root.getElementById("discovery-help").hidden = isBus || !this._data.gateways.length;
    root.getElementById("items").hidden = isBus;
    const monitor = root.getElementById("monitor");
    if (this._busMonitor.setVisible) this._busMonitor.setVisible(monitor, isBus);
    else monitor.hidden = !isBus;
    if (isBus) { this._profileEditor.close(); this._catalogueEditor.close(); this._profileList.clear(); this._calibrationTab.clear(); this._renderMonitor(); return; }
    const selectedGateway = this._data.gateways.find((item) => item.entry_id === this._entryId);
    if (!this._data.gateways.length || !selectedGateway?.monitor_available) this._removeMonitor();
    if (!this._data.gateways.length) {
      this._profileList.clear(); this._calibrationTab.clear();
      root.getElementById("items").innerHTML = this._empty(this._t("noGateways"), this._t("noGatewaysHelp"));
      return;
    }
    const scope = this._scope();
    const emptyDevices = scope.devices.map((device) => ({ ...device, entry_ids: device.entry_ids.filter((entryId) =>
      scope.gateways.some((gateway) => gateway.entry_id === entryId)
      && !scope.entities.some((entity) => entity.device_id === device.id && entity.entry_id === entryId)),
    })).filter((device) => device.entry_ids.length);
    const groups = model.groupByWho([...scope.entities, ...emptyDevices], scope.gateways);
    const hasStoredProfiles = scope.gateways.some((gateway) => Boolean(gateway.has_cover_profiles));
    // Keep WHO 2 reachable when profiles/calibration is active or stored cover profiles exist on a zero-cover gateway.
    if ((this._coverView !== "devices" || hasStoredProfiles) && !groups.some(([who]) => who === "2")) {
      groups.push(["2", []]);
      groups.sort(([a], [b]) => model.compareWho(a, b));
    }
    this._renderCategoryNavigation(groups);
    const filters = { ...this._filters, who: this._categoryMode === "single" ? this._selectedWho : "" };
    const items = [
      ...model.filterItems(this._data, scope, "entities", filters, this._hass),
      ...model.filterItems(this._data, { ...scope, devices: emptyDevices, entities: [] }, "devices", filters, this._hass),
    ];
    items.sort((a, b) => this._itemName(a).localeCompare(this._itemName(b)));
    const visibleGroups = model.groupByWho(items, scope.gateways);
    // Keep WHO 2 navigation available for profiles/calibration (or cold-start zero-cover stored profiles) when cover-compatible.
    const hasCovers = groups.some(([who]) => who === "2");
    const keepWho2 = (this._coverView !== "devices" || (hasStoredProfiles && !this._hasActiveSearch() && !filters.area))
      && hasCovers
      && (!filters.who || filters.who === "2")
      && (!filters.category || filters.category === "cover");
    if (keepWho2 && !visibleGroups.some(([who]) => who === "2")) {
      visibleGroups.push(["2", []]);
      visibleGroups.sort(([a], [b]) => model.compareWho(a, b));
    }
    const previousProfileHost = root.getElementById("cover-profile-list");
    const profileFocus = previousProfileHost?.contains(root.activeElement) ? root.activeElement : null;
    // The calibration view keeps its element, and with it an open wizard, across inventory renders.
    const previousCalibrationHost = root.getElementById("cover-calibration-tab");
    const calibrationFocus = previousCalibrationHost?.contains(root.activeElement) ? root.activeElement : null;
    // L-8b: while the kept element is out of the page for a moment the page is shorter, and anything that measures it
    // then clamps the scroll to the top: where the page and its scrolling boxes stood is put back after the swap.
    const scrolled = previousCalibrationHost ? scrollPositions(previousCalibrationHost) : null;
    replacePreservingFocus(root.getElementById("items"), visibleGroups.map(([who, members]) => `
      <section class="who-group${who === model.WHO_GATEWAY ? " gateway-hub-group" : ""}" data-who="${escapeHtml(who)}" aria-labelledby="who-title-${escapeHtml(who)}">
        <div class="who-heading"><h2 id="who-title-${escapeHtml(who)}">${escapeHtml(this._whoLabel(who))}</h2>
          <span class="count">${escapeHtml(this._inventoryCount(members))}</span>
          ${who === "2" ? `<nav class="cover-view-tabs" aria-label="${escapeHtml(this._t("profileViewLabel"))}">
            ${["devices", "profiles", "calibration"].map((view) => `<button type="button" data-action="cover-view" data-id="${view}" aria-pressed="${this._coverView === view}">${escapeHtml(this._t({ devices: "devices", profiles: "profileListTitle", calibration: "calTabTab" }[view]))}</button>`).join("")}</nav>` : ""}</div>
        ${who === "2" && this._coverView === "profiles" ? '<div id="cover-profile-list"></div>' : who === "2" && this._coverView === "calibration" ? '<div id="cover-calibration-tab" class="cal-tab"></div>' : `<div class="device-groups">${[
          ...model.groupEntitiesByDevice(members.filter((item) => item.entity_id), scope.devices),
          ...members.filter((item) => !item.entity_id).flatMap((device) => device.entry_ids
            .filter((entryId) => scope.gateways.some((gateway) => gateway.entry_id === entryId))
            .map((entryId) => ({ device, entryId, entities: [] }))),
        ]
            .sort((a, b) => a.device ? (b.device ? this._itemName(a.device).localeCompare(this._itemName(b.device)) : -1) : b.device ? 1 : 0)
            .map((group) => this._entityGroup(group, scope, who)).join("") || this._empty(this._t("noResults"), this._t("noResultsHelp"))}</div>`}
      </section>`).join("") || this._empty(this._t("noResults"), this._t("noResultsHelp")));
    let profileHost = root.getElementById("cover-profile-list");
    if (profileHost && previousProfileHost) {
      profileHost.replaceWith(previousProfileHost);
      profileHost = previousProfileHost;
      profileFocus?.focus({ preventScroll: true });
    }
    if (profileHost) this._profileList.show({ host: profileHost, hass: this._hass, gateways: scope.gateways,
      inventory: this._data, filters: this._filters, t: (key) => this._t(key),
      addressDetails: (entity) => this._addressDetails(entity) });
    else this._profileList.clear();
    let calibrationHost = root.getElementById("cover-calibration-tab");
    if (calibrationHost && previousCalibrationHost) {
      calibrationHost.replaceWith(previousCalibrationHost);
      calibrationHost = previousCalibrationHost;
      calibrationFocus?.focus({ preventScroll: true });
      scrolled?.();
    }
    if (calibrationHost) this._calibrationTab.show({ host: calibrationHost, hass: this._hass, gateways: scope.gateways,
      inventory: this._data, filters: this._filters, t: (key) => this._t(key),
      addressDetails: (entity) => this._addressDetails(entity), onOpenCover: (entityId) => this._openCoverProfile(entityId),
      dialogHost: root.getElementById("dialog-host"), setBeforeLeave: (guard) => this.setBeforeLeave(guard) });
    else this._calibrationTab.clear();
    this._updateStates();
  }

  _itemName(item) {
    return item.entity_id ? model.entityName(item, this._hass) : item.name_by_user || item.name || item.id;
  }

  _entityGroup({ device, entryId, entities }, scope, who) {
    const isGatewayGroup = who === model.WHO_GATEWAY || model.isGatewayItem(device, scope.gateways);
    const firstAddress = entities[0]?.address || (!entities.length && device?.address);
    const sharedAddress = device && firstAddress && entities.every((entity) =>
      ["raw", "a", "pl", "interface"].every((key) => entity.address?.[key] === firstAddress[key])) ? firstAddress : null;
    const area = device && this._data.areas.find((area) => area.id === device.area_id)?.name;
    const gateway = scope.gateways.length > 1 && scope.gateways.find((gateway) => gateway.entry_id === entryId)?.title;
    const key = JSON.stringify([entryId, device?.id || null]);
    const listId = escapeHtml(`device-entities-${encodeURIComponent(JSON.stringify([key, who]))}`);
    const searching = this._hasActiveSearch();
    const expanded = searching ? !this._searchCollapsedDevices.has(key) : this._expandedDevices.has(key);
    const secondaryKey = JSON.stringify([key, who]);
    const secondaryId = `${listId}-secondary`;
    const secondaryExpanded = searching ? !this._searchCollapsedSecondary.has(secondaryKey) : this._expandedSecondary.has(secondaryKey);
    const isSecondary = (entity) => entity.domain === "button" || ["config", "diagnostic"].includes(entity.entity_category);
    const primary = isGatewayGroup ? entities : entities.filter((entity) => !isSecondary(entity));
    const secondary = isGatewayGroup ? [] : entities.filter(isSecondary);
    const headerStates = primary.filter((entity) => entity.domain !== "button");
    return `<section class="device-group${isGatewayGroup ? " is-gateway-hub" : ""}" data-device="${escapeHtml(device?.id || "")}" data-entry="${escapeHtml(entryId)}">
      <header class="device-group-header"><button class="device-group-title" data-action="toggle-device" data-group="${escapeHtml(key)}" aria-expanded="${expanded}" aria-controls="${listId}"><ha-icon class="device-chevron" icon="mdi:chevron-down" aria-hidden="true"></ha-icon><span class="device-label">
        <span class="device-name">${escapeHtml(device ? this._itemName(device) : this._t("unassignedEntities"))}</span>
        ${area || gateway ? `<span class="muted">${escapeHtml([area, gateway].filter(Boolean).join(" · "))}</span>` : ""}
      </span><span class="count">${entities.length} ${escapeHtml(this._t("entities"))}</span></button>
      ${device ? `<div class="device-actions"><button class="icon-button" data-action="edit-device" data-id="${escapeHtml(device.id)}" title="${escapeHtml(this._t("edit"))}" aria-label="${escapeHtml(this._t("edit"))}: ${escapeHtml(this._itemName(device))}"><ha-icon icon="mdi:pencil-outline" aria-hidden="true"></ha-icon></button><a class="button icon-button" href="${escapeHtml(deviceUrl(device.id))}" title="${escapeHtml(this._t("openDevice"))}" aria-label="${escapeHtml(this._t("openDevice"))}: ${escapeHtml(this._itemName(device))}"><ha-icon icon="mdi:open-in-new" aria-hidden="true"></ha-icon></a></div>` : ""}
      ${device && headerStates.length ? `<div class="device-states">${headerStates.map((entity) => `<span class="device-state" title="${escapeHtml(this._itemName(entity))}">
          ${headerStates.length > 1 ? `<span class="device-state-name">${escapeHtml(this._itemName(entity))}:</span>` : ""}
          <span data-state="${escapeHtml(entity.entity_id)}" aria-label="${escapeHtml(this._t("state"))}: ${escapeHtml(this._itemName(entity))}"></span>
        </span>`).join("")}</div>` : ""}
      ${sharedAddress ? this._addressDetails({ address: sharedAddress }) : !entities.length && device && !isGatewayGroup ? this._addressDetails(device) : ""}</header>
      <div class="entity-list" id="${listId}" ${expanded ? "" : "hidden"}>${primary.map((entity) => this._entityRow(entity, device, sharedAddress, false, isGatewayGroup, scope.gateways)).join("")}
        ${secondary.length ? `<section class="secondary-entities" aria-label="${escapeHtml(this._t("secondaryEntities"))}"><button class="secondary-toggle" data-action="toggle-secondary" data-group="${escapeHtml(secondaryKey)}" aria-expanded="${secondaryExpanded}" aria-controls="${secondaryId}"><ha-icon icon="mdi:chevron-right" aria-hidden="true"></ha-icon><span>${escapeHtml(this._t("secondaryEntities"))} · ${secondary.length}</span></button><div class="secondary-grid" id="${secondaryId}" ${secondaryExpanded ? "" : "hidden"}>${secondary.map((entity) => this._entityRow(entity, device, sharedAddress, true, isGatewayGroup, scope.gateways)).join("")}</div></section>` : ""}
        ${!entities.length ? `<p class="muted no-entities">${escapeHtml(this._t("noEntities"))}</p>` : ""}</div>
    </section>`;
  }

  _entityRow(item, device, sharedAddress, secondary = false, isGatewayGroup = false, gateways = null) {
    const t = (key) => escapeHtml(this._t(key));
    const id = escapeHtml(item.entity_id);
    const areaId = model.effectiveArea(item, this._data.devices);
    const area = this._data.areas.find((area) => area.id === areaId)?.name || this._t("noArea");
    const name = escapeHtml(this._itemName(item));
    const isButton = item.domain === "button";
    const isGatewayEntity = isGatewayGroup || model.isGatewayItem(item, gateways ?? this._scope().gateways);
    const { restored, unavailable } = model.entityAvailability(item, this._hass);
    const showUnavailableBadge = unavailable && isButton;
    const icon = escapeHtml(item.icon || this._hass?.states?.[item.entity_id]?.attributes?.icon || {
      light: "mdi:lightbulb-outline", cover: "mdi:window-shutter", climate: "mdi:thermometer",
      sensor: "mdi:gauge", binary_sensor: "mdi:checkbox-marked-circle-outline", switch: "mdi:toggle-switch-outline",
      button: "mdi:gesture-tap-button", number: "mdi:numeric", select: "mdi:format-list-bulleted",
    }[item.domain] || "mdi:circle-outline");
    return `<article class="item-card entity-row${secondary ? " entity-secondary" : ""}${isButton ? " is-button" : ""}${restored ? " is-restored" : ""}${unavailable ? " is-unavailable" : ""}" data-entity="${id}"><div class="entity-info">
      <h4>${secondary ? `<button class="secondary-name" data-action="details" data-id="${id}" title="${name} · ${id}" aria-label="${t("details")}: ${name}">${name}</button>` : `<ha-icon icon="${icon}" aria-hidden="true"></ha-icon><span>${name}</span>`}</h4>
      <div class="chips">
        ${!device || areaId !== (device.area_id || "") ? `<span class="chip">${escapeHtml(area)}</span>` : ""}
        ${item.disabled_by ? `<span class="badge">${t("disabled")}</span>` : ""}
        ${item.hidden_by ? `<span class="chip">${t("hidden")}</span>` : ""}
        ${restored ? `<span class="badge restored">${t("restored")}</span>` : ""}
        ${showUnavailableBadge ? `<span class="badge unavailable">${t("unavailable")}</span>` : ""}</div>
      ${sharedAddress || (isGatewayEntity && !item.address) ? "" : this._addressDetails(item)}</div>
      ${isButton ? "" : `<p class="state" data-state="${id}" aria-label="${t("state")}"></p>`}
      ${item.domain === "climate" ? `<dl class="climate-temperatures" data-climate="${id}" hidden><div data-temperature="current" hidden><dt>${t("climateCurrentTemperature")}</dt><dd></dd></div><div data-temperature="target" hidden><dt>${t("climateSetpoint")}</dt><dd></dd></div></dl>` : ""}
      <div class="actions"><button data-action="edit-entity" data-id="${id}" aria-label="${t("edit")}: ${name}" title="${t("edit")}: ${name}">${secondary ? '<ha-icon icon="mdi:pencil-outline" aria-hidden="true"></ha-icon>' : t("edit")}</button>
        ${secondary ? "" : `<button data-action="details" data-id="${id}">${t("details")}<ha-icon icon="mdi:information-outline" aria-hidden="true"></ha-icon></button>`}</div>
      ${item.domain === "cover" && item.who === "2" ? `<div class="entity-profile"><div class="profile-description"><span class="profile-label">${t("coverProfiles")}</span><span class="profile-value" data-cover-profile="${id}"></span></div><button data-action="cover-profile" data-id="${id}"><ha-icon icon="mdi:timer-outline" aria-hidden="true"></ha-icon>${t("coverProfiles")}</button></div>` : ""}</article>`;
  }

  _climateTemperatures(entity, state) {
    if (entity?.domain !== "climate" || entity.disabled_by || !state || ["unavailable", "unknown"].includes(state.state)) return {};
    const attrs = state.attributes || {};
    const unit = attrs.unit_of_measurement || this._hass.config?.unit_system?.temperature || "";
    let numbers;
    try { numbers = new Intl.NumberFormat(normalizeLocale(this._hass.locale?.language || this._hass.language), { maximumFractionDigits: 20, useGrouping: false }); }
    catch { numbers = new Intl.NumberFormat("en", { maximumFractionDigits: 20, useGrouping: false }); }
    const temperature = (value) => `${numbers.format(value)}${unit ? ` ${unit}` : ""}`;
    return {
      current: Number.isFinite(attrs.current_temperature) ? temperature(attrs.current_temperature) : "",
      target: Number.isFinite(attrs.temperature) ? temperature(attrs.temperature)
        : Number.isFinite(attrs.target_temp_low) && Number.isFinite(attrs.target_temp_high)
          ? `${temperature(attrs.target_temp_low)} – ${temperature(attrs.target_temp_high)}` : "",
    };
  }

  _addressDetails(item) {
    const address = item.address;
    if (!address) return `<p class="address muted">${escapeHtml(this._t("address"))}: ${escapeHtml(this._t("addressUnknown"))}</p>`;
    const fields = [[this._t("address"), address.raw]];
    if (address.a != null && address.pl != null) fields.push(["A", address.a], ["PL", address.pl]);
    if (address.interface != null) fields.push([this._t("busInterface"), address.interface]);
    return `<dl class="address">${fields.map(([label, value]) => `<div><dt>${escapeHtml(label)}:</dt><dd>${escapeHtml(value)}</dd></div>`).join("")}</dl>`;
  }

  _updateStates() {
    if (!this._data) return;
    this._profileEditor.updateState(this._hass);
    this._profileList.updateHass(this._hass);
    this._calibrationTab.updateHass(this._hass);
    for (const element of this.shadowRoot.querySelectorAll("[data-state]")) {
      const entity = this._data.entities.find((item) => item.entity_id === element.dataset.state);
      const state = this._hass?.states?.[element.dataset.state];
      let text = entity?.disabled_by ? this._t("disabled") : !state ? this._t("unavailable")
        : this._hass.formatEntityState ? this._hass.formatEntityState(state)
          : `${this._t(state.state)}${state.attributes?.unit_of_measurement ? ` ${state.attributes.unit_of_measurement}` : ""}`;
      const climate = entity?.domain === "climate";
      const tone = this._stateTone(entity, state);
      element.dataset.tone = tone;
      const summary = element.closest(".device-state");
      if (summary) summary.dataset.tone = tone;
      element.classList.toggle("climate-state", climate);
      if (climate && element.closest(".device-states")) {
        const temperatures = this._climateTemperatures(entity, state);
        if (temperatures.current) text += ` · ${this._t("climateCurrentTemperature")}: ${temperatures.current}`;
        if (temperatures.target) text += ` · ${this._t("climateSetpoint")}: ${temperatures.target}`;
      }
      if (element.textContent !== text) element.textContent = text;
    }
    for (const element of this.shadowRoot.querySelectorAll("[data-climate]")) {
      const entity = this._data.entities.find((item) => item.entity_id === element.dataset.climate);
      const temperatures = this._climateTemperatures(entity, this._hass?.states?.[element.dataset.climate]);
      element.hidden = !temperatures.current && !temperatures.target;
      for (const field of element.querySelectorAll("[data-temperature]")) {
        const value = temperatures[field.dataset.temperature] || "";
        field.hidden = !value;
        if (field.querySelector("dd").textContent !== value) field.querySelector("dd").textContent = value;
      }
    }
    for (const element of this.shadowRoot.querySelectorAll("[data-cover-profile]")) {
      const attrs = this._hass?.states?.[element.dataset.coverProfile]?.attributes;
      element.textContent = attrs?.cover_profile_pending ? this._t("profilePending")
        : attrs?.cover_profile || (attrs?.travel_time != null ? this._t("profileDefault") : "");
    }
    for (const row of this.shadowRoot.querySelectorAll(".entity-row[data-entity]")) {
      const entity = this._data.entities.find((item) => item.entity_id === row.dataset.entity);
      if (!entity) continue;
      const { restored, unavailable } = model.entityAvailability(entity, this._hass);
      row.classList.toggle("is-restored", restored);
      row.classList.toggle("is-unavailable", unavailable);
      const chips = row.querySelector(".chips");
      if (!chips) continue;
      this._syncStatusBadge(chips, "restored", restored, this._t("restored"));
      this._syncStatusBadge(chips, "unavailable", unavailable && entity.domain === "button", this._t("unavailable"));
    }
  }

  _syncStatusBadge(chips, kind, present, label) {
    const existing = chips.querySelector(`.badge.${kind}`);
    if (present) {
      if (existing) {
        if (existing.textContent !== label) existing.textContent = label;
      } else {
        const badge = document.createElement("span");
        badge.className = `badge ${kind}`;
        badge.textContent = label;
        chips.append(badge);
      }
    } else if (existing) {
      existing.remove();
    }
  }

  _hideToast() {
    clearTimeout(this._toastTimer);
    this._toastTimer = null;
    const toast = this.shadowRoot.getElementById("toast");
    if (!toast) return;
    try { toast.hidePopover?.(); } catch { /* Popover may already be closed or unsupported. */ }
    toast.replaceChildren();
  }

  _scheduleToastDismiss() {
    const toast = this.shadowRoot.getElementById("toast");
    if (toast?.textContent) {
      // Promote above Top-Layer modal dialogs (e.g., CoverProfileEditor stays open on save).
      try { toast.hidePopover?.(); } catch { /* Not open yet. */ }
      try { toast.showPopover?.(); } catch { /* Popover API unsupported in older browsers or JSDOM. */ }
    }
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => this._hideToast(), 4000);
  }

  _stateTone(entity, state) {
    if (entity?.disabled_by) return "disabled";
    if (!state || state.state === "unavailable") return "unavailable";
    if (state.state === "unknown") return "unknown";
    if (entity?.domain === "alarm_control_panel" && state.state === "triggered") return "alert";
    const active = {
      light: ["on"], switch: ["on"], binary_sensor: ["on"],
      cover: ["open", "opening", "closing"], media_player: ["playing"],
      climate: ["heat", "cool", "heat_cool", "auto", "dry", "fan_only"],
      alarm_control_panel: ["armed_home", "armed_away", "armed_night", "armed_vacation", "armed_custom_bypass", "arming", "pending"],
    };
    if (entity?.domain === "climate" && ["idle", "off"].includes(state.attributes?.hvac_action)) return "neutral";
    return active[entity?.domain]?.includes(state.state) ? "active" : "neutral";
  }

  _openCoverProfile(id) {
    const entity = this._data.entities.find((item) => item.entity_id === id);
    if (!entity) return;
    this._catalogueEditor.close();
    this.shadowRoot.querySelector("dialog")?.close();
    this._profileEditor.open({
      host: this.shadowRoot.getElementById("dialog-host"), hass: this._hass, entity,
      t: (key) => this._t(key),
      onSaved: (message) => { this.shadowRoot.getElementById("toast").textContent = message; this._scheduleToastDismiss(); this._refresh(); },
      onWizard: (target) => this._openCalibrationWizard(target),
    });
  }

  /** "New guided measurement" in the profile dialog: the Calibration tab, with the wizard on that cover. */
  _openCalibrationWizard(entity) {
    if (!this._data) return;
    this._view = "entities";
    this._coverView = "calibration";
    if (this._categoryMode === "single") this._selectedWho = "2";
    this._calibrationTab.requestWizard(entity.entry_id, entity.entity_id);
    this._renderContent();
    this.shadowRoot.getElementById("cover-calibration-tab")?.scrollIntoView?.({ block: "start" });
  }

  /**
   * The twin of `_openCalibrationWizard` for one cover (docs/panel-calibration-open-cover.md): the Calibration tab, with
   * that cover's view open (`CalibrationTab.requestCover`). No control calls it yet; wiring one is the owning tab's choice.
   */
  _openCalibrationCover(entity, options = {}) {
    if (!this._data) return false;
    this._view = "entities";
    this._coverView = "calibration";
    if (this._categoryMode === "single") this._selectedWho = "2";
    const asked = this._calibrationTab.requestCover(entity.entry_id, entity.entity_id, options);
    this._renderContent();
    this.shadowRoot.getElementById("cover-calibration-tab")?.scrollIntoView?.({ block: "start" });
    return asked;
  }

  /**
   * A tab registers `guard` while leaving it would interrupt something (null to remove it). Before the panel moves
   * away from the tab (Entities/Bus monitor, gateway, WHO category, cover view, a link, the type and area filters) it
   * calls `guard()`: a falsy result lets the navigation happen at once; a promise delays it and cancels it if it
   * resolves to false.
   */
  setBeforeLeave(guard) { this._beforeLeave = typeof guard === "function" ? guard : null; }

  /** Whether a click moves the panel away from what it shows. */
  _leaves(target, event) {
    const action = target.dataset.action;
    if (target.matches("a")) return !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey;
    if (target.dataset.view) return target.dataset.view !== this._view;
    if (action === "select-gateway") return target.dataset.id !== this._entryId;
    if (action === "cover-view") return target.dataset.id !== this._coverView;
    if (action === "select-who") {
      const who = target.dataset.who;
      return who === "all" ? this._categoryMode !== "all" : (this._categoryMode !== "single" || this._selectedWho !== who);
    }
    return false;
  }

  _onClick(event) {
    const target = event.target.closest("button, a");
    if (!target) return;
    const pending = this._beforeLeave && this._leaves(target, event) ? this._beforeLeave() : null;
    if (pending) {
      event.preventDefault();
      Promise.resolve(pending).then((leave) => { if (leave) this._navigate(target, event); });
      return;
    }
    this._navigate(target, event);
  }

  _navigate(target, event) {
    if (target.matches("a") && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      event.preventDefault();
      history.pushState(null, "", target.getAttribute("href"));
      window.dispatchEvent(new Event("location-changed"));
    } else if (target.dataset.action === "select-gateway") {
      this._selectGateway(target.dataset.id);
    } else if (target.dataset.action === "gateway-details") {
      const expanded = target.getAttribute("aria-expanded") !== "true";
      if (expanded) this._expandedGateways.add(target.dataset.id);
      else this._expandedGateways.delete(target.dataset.id);
      target.setAttribute("aria-expanded", String(expanded));
      this.shadowRoot.getElementById(target.getAttribute("aria-controls")).hidden = !expanded;
    } else if (target.dataset.view) {
      this._view = target.dataset.view;
      this._clearDeepLinkParams();
      this._renderContent();
    } else if (target.dataset.action === "manage-profile") {
      this._profileEditor.close();
      this._catalogueEditor.open({ host: this.shadowRoot.getElementById("dialog-host"), hass: this._hass,
        entryId: target.dataset.entry, profileId: target.dataset.id, action: target.dataset.operation,
        entities: this._data.entities, addressDetails: (entity) => this._addressDetails(entity),
        t: (key) => this._t(key), onSaved: () => { this._profileList.refresh();
          this.shadowRoot.getElementById("toast").textContent = this._t("saved"); this._scheduleToastDismiss(); } });
    } else if (target.dataset.action === "cover-view") {
      this._coverView = target.dataset.id;
      this._clearDeepLinkParams();
      this._renderContent();
    } else if (target.dataset.action === "toggle-shared-profile") {
      this._profileList.toggle(target.dataset.group);
    } else if (target.dataset.action === "export-profiles") {
      this._profileList.exportProfiles(target.dataset.entry);
    } else if (target.dataset.action === "refresh-profiles") {
      this._profileList.refresh();
    } else if (target.dataset.action === "toggle-device") {
      const expanded = target.getAttribute("aria-expanded") !== "true";
      const key = target.dataset.group;
      if (this._hasActiveSearch()) {
        if (expanded) this._searchCollapsedDevices.delete(key);
        else this._searchCollapsedDevices.add(key);
      } else {
        if (expanded) this._expandedDevices.add(key);
        else this._expandedDevices.delete(key);
      }
      for (const button of this.shadowRoot.querySelectorAll('[data-action="toggle-device"]')) {
        if (button.dataset.group !== key) continue;
        button.setAttribute("aria-expanded", String(expanded));
        button.closest(".device-group").querySelector(".entity-list").hidden = !expanded;
      }
    } else if (target.dataset.action === "toggle-secondary") {
      const expanded = target.getAttribute("aria-expanded") !== "true";
      const key = target.dataset.group;
      if (this._hasActiveSearch()) {
        if (expanded) this._searchCollapsedSecondary.delete(key);
        else this._searchCollapsedSecondary.add(key);
      } else {
        if (expanded) this._expandedSecondary.add(key);
        else this._expandedSecondary.delete(key);
      }
      target.setAttribute("aria-expanded", String(expanded));
      this.shadowRoot.getElementById(target.getAttribute("aria-controls")).hidden = !expanded;
    } else if (target.dataset.action === "select-who") {
      this._clearDeepLinkParams();
      if (target.dataset.who === "all") this._setCategoryView("all", "");
      else this._setCategoryView("single", target.dataset.who);
    } else if (target.dataset.action === "refresh") {
      this._refresh();
      const hasMonitorView = this._busMonitor.hasView
        ? this._busMonitor.hasView()
        : Boolean(this._busMonitor.view?.isConnected);
      if (this._view === "bus") {
        if (hasMonitorView) this._busMonitor.reconnect?.();
        else { this._removeMonitor(); this._renderMonitor(); }
      }
    } else if (target.dataset.action === "cover-profile") {
      this._openCoverProfile(target.dataset.id);
    } else if (target.dataset.action?.startsWith("edit-")) {
      this._openEditor(target.dataset.action.slice(5), target.dataset.id);
    } else if (["details", "entity-settings"].includes(target.dataset.action)) {
      this.shadowRoot.querySelector("dialog")?.close();
      this.dispatchEvent(new CustomEvent("hass-more-info", {
        detail: {
          entityId: target.dataset.id,
          ...(target.dataset.action === "entity-settings" ? { view: "settings", tab: "settings" } : {}),
        }, bubbles: true, composed: true,
      }));
    }
  }

  _openEditor(kind, id) {
    this._profileEditor.close(); this._catalogueEditor.close();
    const item = kind === "device" ? this._data.devices.find((entry) => entry.id === id)
      : this._data.entities.find((entry) => entry.entity_id === id);
    if (!item) return;
    const t = (key) => escapeHtml(this._t(key));
    const host = this.shadowRoot.getElementById("dialog-host");
    host.innerHTML = `<dialog aria-labelledby="editor-title"><form>
      <h2 id="editor-title">${t(kind === "device" ? "editDevice" : "editEntity")}</h2>
      <p class="muted">${escapeHtml(this._itemName(item))}</p>
      <label>${t("name")}<input name="name" autocomplete="off" value="${escapeHtml(kind === "device" ? item.name_by_user : item.name)}" placeholder="${escapeHtml(kind === "device" ? item.name : item.original_name)}"></label>
      <p class="muted">${t("nameHelp")}</p>
      <label>${t("area")}<select name="area"><option value="">${t(kind === "device" ? "noArea" : "inheritedArea")}</option>${this._areaOptions()}</select></label>
      ${kind === "entity" ? `<button type="button" data-action="entity-settings" data-id="${escapeHtml(id)}">${t("nativeSettings")}</button>` : ""}
      <p class="error" role="alert" id="save-error" hidden></p>
      <div class="actions"><button type="button" id="cancel">${t("cancel")}</button><button type="submit" class="primary">${t("save")}</button></div>
    </form></dialog>`;
    const dialog = host.querySelector("dialog");
    const form = host.querySelector("form");
    form.elements.area.value = item.area_id || "";
    host.querySelector("#cancel").onclick = () => dialog.close();
    dialog.oncancel = (event) => { if (form.dataset.saving) event.preventDefault(); };
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (form.dataset.saving) return;
      const changes = model.registryChanges(kind, item, form.elements.name.value, form.elements.area.value);
      if (!Object.keys(changes).length) { dialog.close(); return; }
      form.dataset.saving = "true";
      for (const field of form.querySelectorAll("input, select, button")) field.disabled = true;
      const save = form.querySelector('[type="submit"]');
      save.textContent = this._t("saving");
      try {
        await this._hass.callWS({
          type: `config/${kind}_registry/update`,
          [kind === "device" ? "device_id" : "entity_id"]: id,
          ...changes,
        });
        dialog.close();
        this.shadowRoot.getElementById("toast").textContent = this._t("saved");
        this._scheduleToastDismiss();
        await this._refresh();
      } catch (error) {
        const message = host.querySelector("#save-error");
        message.textContent = `${this._t("saveError")} ${error.message || error.code || ""}`;
        message.hidden = false;
      } finally {
        delete form.dataset.saving;
        for (const field of form.querySelectorAll("input, select, button")) field.disabled = false;
        save.textContent = this._t("save");
      }
    };
    dialog.showModal();
  }

  _removeMonitor() { this._busMonitor.clear(); }

  _renderMonitor() {
    if (!this._data) return;
    return this._busMonitor.render({
      container: this.shadowRoot.getElementById("monitor"),
      entry: this._data.gateways.find((item) => item.entry_id === this._entryId),
      t: (key) => this._t(key),
      empty: (title) => this._empty(title),
    });
  }
}

if (!customElements.get("myhome-panel")) customElements.define("myhome-panel", MyHomePanel);

/** L-8b: the scroll of every box holding `node` (and of the window), and the function that puts them back. */
function scrollPositions(node) {
  const view = node.ownerDocument?.defaultView, list = [];
  for (let current = node.parentNode || node.host; current; current = current.parentNode || current.host) {
    if (current.nodeType === 11) { current = current.host; if (!current) break; }
    if (current.nodeType === 1 && current.scrollTop) list.push([current, current.scrollTop]);
  }
  const y = view?.scrollY || 0;
  return () => {
    for (const [box, top] of list) if (box.isConnected && Math.abs(box.scrollTop - top) > 1) box.scrollTop = top;
    if (view && Math.abs((view.scrollY || 0) - y) > 1) view.scrollTo?.(view.scrollX || 0, y);
  };
}
