/** Bus monitor view shared by the panel and the temporary Lovelace adapter.
 * No card registration or registry watchdog runs when this module is imported.
 */

const textsUrl = new URL("panel-bus-translations.js", import.meta.url);
textsUrl.search = new URL(import.meta.url).search;
const { busText, busLanguage } = await import(textsUrl.href);
// Fallback only: the live value comes from the backend (bus_monitor/info -> integration_version).
export const CARD_VERSION = "2.1.3";

const WHO_CATALOG = {
  "0": { name: "Scenarios (Basic)", short: "Scenario", class: "who-cen" },
  "1": { name: "Lighting / Switches", short: "Light/Switch", class: "who-light" },
  "2": { name: "Automation / Shutters", short: "Automation", class: "who-cover" },
  "3": { name: "Load Control", short: "Load Ctrl", class: "who-energy" },
  "4": { name: "Heating / Thermoregulation", short: "Heating", class: "who-thermo" },
  "5": { name: "Burglar Alarm", short: "Burglar Alarm", class: "who-alarm" },
  "6": { name: "Door Entry / Access Control", short: "Door Entry", class: "who-access" },
  "7": { name: "Video Door Entry / Multimedia", short: "Video Entry", class: "who-video" },
  "9": { name: "Auxiliary", short: "Auxiliary", class: "who-default" },
  "13": { name: "Gateway Management", short: "Gateway", class: "who-diag" },
  "14": { name: "Actuator Diagnostics & Lock", short: "Actuator Lock", class: "who-diag" },
  "15": { name: "CEN Pushbuttons", short: "CEN", class: "who-cen" },
  "16": { name: "Sound System", short: "Sound", class: "who-sound" },
  "17": { name: "Scenario Management / MH200N", short: "MH200N", class: "who-cen" },
  "18": { name: "Energy Management", short: "Energy", class: "who-energy" },
  "22": { name: "Sound Diffusion Extended", short: "Sound Ext", class: "who-sound" },
  "24": { name: "Lighting Management / DALI", short: "DALI Light", class: "who-light" },
  "25": { name: "CEN+ / Security", short: "CEN+/Sec", class: "who-cen" },
  "1001": { name: "Lighting Diagnostics", short: "Diag Light", class: "who-diag" },
  "1004": { name: "Heating Diagnostics", short: "Diag Heat", class: "who-diag" },
  "1013": { name: "Gateway Diagnostics", short: "Diag Gateway", class: "who-diag" },
};

const EXPORT_FRAME_TOKEN_RE = /\*(?:(?!##).)*?##/gs;
const EXPORT_ASCII_BUS_FRAME_RE =
  /^\*(?:(?:(?!##)[0-9*#])+|(?:#2|8)(?:\*(?:[0-9]|#(?!#))*(?:-(?=[0-9])(?:[0-9]|#(?!#))+)?){2,})##$/;
const EXPORT_AUTH_NEGOTIATION_RE = /^\*0*98\*(?:(?!##|\s\*).)*##$/s;
const EXPORT_OPEN_AUTH_RE = /^\*#(?:(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{4,}|[0-9]{5,})##$/;
const EXPORT_HMAC_PROOF_RE = /^\*#[0-9a-fA-F]{16,}(?:\*[0-9a-fA-F]{16,})+##$/;
const EXPORT_WHO5_CODE_PARAM_RE = /^\*(#?0*5\*[^*#]+)#[^*#]+((?:#[^*]*)?(?:\*.*)?##)$/;
const EXPORT_WHO13_NET_RE = /^\*#0*13\*([^*]*)\*(#?)0*(10|11|12|13|50|51|52)((?:\*[^*#]+)+)\**##$/;
const EXPORT_WHO13_HOSTNAME_RE = /^\*#0*13\*([^*]*)\*(#?)0*27\*(?=[^*#])(?:(?!##).)+##$/;
const EXPORT_WHO10XX_MAC_RE = /^\*#0*(10[0-9]{2})\*([^*]*)\*(#?)0*12((?:\*[^*#]+)+)\**##$/;
const EXPORT_WHO10XX_DEVID_PARAM_RE = /^\*(#?0*10[0-9]{2}(?:\*[^*]*)?)#[0-9]{4,}((?:\*.*)?##)$/;
const EXPORT_WHO10XX_DEVID_DIM_RE = /^\*#0*(10[0-9]{2})\*([^*]*)\*(#?)0*13((?:\*[^*#]+)+)\**##$/;
const EXPORT_RDS_TEXT_RE = /^\*#(0*16\*[^*]*\*#?0*8|0*22\*[^*]*\*#?0*10)\*(?=[^*#])(?:(?!##).)+##$/;
const EXPORT_TRUNCATED_SENSITIVE_RE =
  /(?:\*0*98\*(?:(?!##|\s\*).)*|\*#(?:(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{6,}|[0-9]{6,})(?:\*[0-9a-fA-F]*)*|\*#?0*5\*[^*#]+#[^*#]+.*|\*#0*(?:13|10[0-9]{2})\*[^*]*\*#?0*(?:10|11|12|13|27|50|51|52)\*.*|\*#?0*10[0-9]{2}\*[^*#]*#[0-9]{4,}\*.*|\*#0*(?:16\*[^*]*\*#?0*8|22\*[^*]*\*#?0*10)\*.*)/gs;

const DEFAULT_MAX_FRAMES = 500;
const KNOWN_GATEWAY_MODELS = new Set([
  "3488", "3578", "F450", "F452", "F452V", "F453", "F453AV", "F454", "F455",
  "F459", "F460", "F461", "H4684", "H4890", "L4686SDK", "MH200", "MH200N",
  "MH201", "MH202", "MYHOMESERVER1",
]);

export class BusMonitorView extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._frames = [];
    this._maxDisplayFrames = DEFAULT_MAX_FRAMES;
    this._isPaused = false;
    this._filterWho = "all";
    this._filterWhere = "";
    this._filterDir = "all";
    // Capture mode chosen by the user: "trace" (default, passive recording started
    // with Start Trace or simply the live buffer) or "sweep" (buffer populated by
    // Sweep Bus). Export / Copy follow it; Clear and Start Trace reset it.
    this._captureMode = "trace";
    this._lastSweepAt = null;
    this._traceStartedAt = null;
    // True between Start Trace and Stop Trace (or Pause / Clear / Sweep Bus).
    this._tracing = false;
    // Raw-frame transmission must be armed explicitly (see _toggleArmed).
    this._sendArmed = false;
    this._helpOpen = false;
    this._unsub = null;
    this._watchedConnection = null;
    this._onConnectionReady = null;
    this._stats = { captured: 0, total_rx: 0, total_tx: 0 };
    this._gatewayInfo = {};
    this._connectionStatus = "connecting"; // "connecting" | "connected" | "disconnected" | "paused" | "unauthorized"
    this._retryTimeout = null;
    this._retryDelay = 1000;
    this._maxRetryDelay = 30000;
    this._isSubscribing = false;
    this._subscriptionGeneration = 0;
    this._bufferRevision = 0;
    this._timers = new Set();

    this._checkTimeout = null;
    this._checkSeq = 0;
    this._configSeq = 0;
    this._streamSeq = 0;
    this._disconnected = false;
    this._lastCheck = null;
    this._isSending = false;
    this._hasSendError = false;
  }

  configure(config) {
    const prevMac =
      this._config && this._config.mac != null
        ? String(this._config.mac).trim()
        : "";
    const hasPrevConfig = this._config != null;
    this._config = Object.assign(
      {
        title: "MyHOME OpenWebNet Bus Monitor",
        max_frames: DEFAULT_MAX_FRAMES,
        mac: null,
      },
      config
    );
    if (this._config.title == null) {
      this._config.title = "MyHOME OpenWebNet Bus Monitor";
    }
    const nextMac =
      this._config.mac != null ? String(this._config.mac).trim() : "";
    const macChanged = hasPrevConfig && prevMac !== nextMac;
    const parsedMax = Number(this._config.max_frames);
    this._maxDisplayFrames =
      Number.isFinite(parsedMax) && parsedMax > 0
        ? Math.floor(parsedMax)
        : DEFAULT_MAX_FRAMES;
    if (this._checkTimeout) {
      clearTimeout(this._checkTimeout);
      this._checkTimeout = null;
    }
    this._configSeq++;
    this._sendArmed = false;
    this._isSending = false;
    this._checkSeq++;
    this._lastCheck = null;
    this._hasSendError = false;
    if (macChanged) {
      this._subscriptionGeneration++;
      this._captureMode = "trace";
      this._traceStartedAt = this._lastSweepAt = null;
      this._tracing = false;
      this._streamSeq++;
      const hadRetry = this._retryTimeout != null;
      if (this._retryTimeout) {
        clearTimeout(this._retryTimeout);
        this._retryTimeout = null;
      }
      this._retryDelay = 1000;
      this._frames = [];
      this._stats = { captured: 0, total_rx: 0, total_tx: 0 };
      this._gatewayInfo = null;
      const hadSub = this._unsub != null;
      if (this._unsub) {
        try { this._unsub(); } catch (e) {}
        this._unsub = null;
      }
      if (
        !this._isSubscribing &&
        !this._disconnected &&
        (hadSub || hadRetry || this.isConnected) &&
        this._hass &&
        this._hass.connection &&
        typeof this._hass.connection.subscribeMessage === "function"
      ) {
        this._subscribeStream();
      }
    }
    this._render();

  }

  get hass() {
    return this._hass;
  }

  set hass(hass) {
    const oldHass = this._hass;
    this._hass = hass;
    const language = busLanguage(hass?.language);
    if (language !== this._language) { this._language = language; this._localize(); }

    // Connect stream once hass is available
    if (!oldHass && hass) {
      this._subscribeStream();
    } else if (oldHass && hass && oldHass.connection !== hass.connection) {
      this._subscriptionGeneration++;
      this._configSeq++;
      this._isSending = false;
      this._toggleArmed(false);
      this._streamSeq++;
      if (this._unsub) {
        try { this._unsub(); } catch (e) {}
        this._unsub = null;
      }
      if (!this._isSubscribing) {
        this._subscribeStream();
      }
    }
  }

  setHeading(title) {
    if (this._config.title === title) return;
    this._config.title = title;
    this._localize();
  }

  scrollToLatest() {
    if (this._isPaused) return;
    const container = this.shadowRoot?.getElementById("stream");
    if (container) container.scrollTop = container.scrollHeight;
  }

  reconnect() {
    if (this._disconnected || !this._hass) return false;
    if (this._unsub || this._isSubscribing || this._connectionStatus !== "disconnected") return false;
    if (this._retryTimeout) {
      clearTimeout(this._retryTimeout);
      this._timers.delete(this._retryTimeout);
      this._retryTimeout = null;
    }
    this._retryDelay = 1000;
    this._subscribeStream();
    return true;
  }

  _t(key, values) { return busText(this._language, key, values); }

  _label(key) { return `<span data-bus-text="${key}">${this._escapeHtml(this._t(key))}</span>`; }

  _buttonText(button, key) {
    if (!button) return;
    button.dataset.busText = key;
    button.textContent = this._t(key);
  }

  _localize() {
    const root = this.shadowRoot;
    if (!root?.getElementById("stream")) return;
    for (const el of root.querySelectorAll("[data-bus-text]")) el.textContent = this._t(el.dataset.busText);
    for (const el of root.querySelectorAll("[data-bus-title]")) el.title = this._t(el.dataset.busTitle);
    for (const el of root.querySelectorAll("[data-bus-placeholder]")) {
      el.placeholder = this._t(el.dataset.busPlaceholder);
      el.setAttribute("aria-label", el.placeholder);
    }
    for (const option of root.getElementById("filter-who").options) {
      const who = option.value;
      option.textContent = who === "all" ? this._t("allWho")
        : `${this._t(WHO_CATALOG[who] ? `whoName_${who}` : "subsystem")} (WHO=${who})`;
    }
    root.getElementById("filter-who").setAttribute("aria-label", this._t("allWho"));
    root.getElementById("filter-dir").setAttribute("aria-label", this._t("allDirections"));
    const title = root.querySelector?.(".title");
    if (title) title.textContent = `📡 ${this._config.title === "MyHOME OpenWebNet Bus Monitor" ? this._t("defaultTitle") : this._config.title}`;
    this._buttonText(root.getElementById("btn-pause"), this._isPaused ? "resume" : "pause");
    this._updateBadge();
    this._updateFrameList();
    this._updateStats();
  }

  connectedCallback() {
    this._disconnected = false;
    if (
      this._hass &&
      !this._unsub &&
      !this._isSubscribing &&
      this._connectionStatus !== "unauthorized"
    ) {
      this._subscribeStream();
    }
  }

  disconnectedCallback() {
    this._subscriptionGeneration++;
    this._configSeq++;
    this._isSending = false;
    this._toggleArmed(false);
    this._unwatchReconnect();
    for (const timer of this._timers) clearTimeout(timer);
    this._timers.clear();
    this._disconnected = true;
    this._streamSeq++;
    if (this._retryTimeout) {
      clearTimeout(this._retryTimeout);
      this._retryTimeout = null;
    }
    if (this._checkTimeout) {
      clearTimeout(this._checkTimeout);
      this._checkTimeout = null;
    }
    if (this._bannerTimeout) {
      clearTimeout(this._bannerTimeout);
      this._bannerTimeout = null;
    }
    if (this._unsub) {
      try { Promise.resolve(this._unsub()).catch(() => {}); } catch (e) {}
      this._unsub = null;
    }
    this._isSubscribing = false;
    // A retained view can be reattached when the shell language changes. Pending
    // operation callbacks were invalidated, so do not retain their busy buttons.
    for (const [id, key] of [["btn-sweep", "sweep"], ["btn-export", "export"], ["btn-report", "report"]]) {
      const button = this.shadowRoot.getElementById(id);
      this._buttonText(button, key);
      if (button) button.disabled = false;
    }
    const banner = this.shadowRoot.getElementById("feedback-banner");
    if (banner) banner.style.display = "none";
  }

  _later(callback, delay) {
    const timer = setTimeout(() => {
      this._timers.delete(timer);
      callback();
    }, delay);
    this._timers.add(timer);
    return timer;
  }

  _watchReconnect(connection) {
    if (this._watchedConnection === connection) return;
    this._unwatchReconnect();
    if (!connection || typeof connection.addEventListener !== "function") return;
    this._onConnectionReady = () => {
      if (!this._isPaused && this.isConnected !== false) this._loadHistory();
    };
    connection.addEventListener("ready", this._onConnectionReady);
    this._watchedConnection = connection;
  }

  _unwatchReconnect() {
    if (this._watchedConnection && this._onConnectionReady) {
      try { this._watchedConnection.removeEventListener("ready", this._onConnectionReady); } catch (e) {}
    }
    this._watchedConnection = null;
    this._onConnectionReady = null;
  }

  _wsPayload(type, extra = {}) {
    const payload = Object.assign({ type }, extra);
    if (this._config && this._config.mac != null && String(this._config.mac).trim() !== "") {
      payload.mac = String(this._config.mac).trim();
    }
    return payload;
  }

  async _loadHistory() {
    if (!this._hass) return;
    const generation = this._subscriptionGeneration;
    const bufferRevision = this._bufferRevision;
    const configSeq = this._configSeq;
    try {
      const res = await this._hass.callWS(
        this._wsPayload("myhome/bus_monitor/history", { limit: this._maxDisplayFrames })
      );
      if (generation !== this._subscriptionGeneration || bufferRevision !== this._bufferRevision) return;
      if (configSeq !== this._configSeq) return;
      if (res && res.frames) {
        const existingKeys = new Set(
          this._frames.map((f) => `${f.timestamp}_${f.raw}_${f.direction}`)
        );
        const newHistory = res.frames.filter(
          (f) => !existingKeys.has(`${f.timestamp}_${f.raw}_${f.direction}`)
        );
        for (const f of newHistory) {
          if (f.who != null) this._ensureWhoRegistered(f.who);
        }
        this._frames = newHistory.concat(this._frames).sort(
          (a, b) => (a.timestamp || 0) - (b.timestamp || 0)
        );
        if (this._frames.length > this._maxDisplayFrames) {
          this._frames = this._frames.slice(-this._maxDisplayFrames);
        }
        if (res.stats) this._stats = res.stats;
        if (res.gateway) this._gatewayInfo = res.gateway;
        this._updateFrameList();
        this._updateStats();
      }
    } catch (err) {
      console.warn("MyHOME Bus Monitor: Failed to load initial history", err);
    }
  }

  async _subscribeStream() {
    if (this.isConnected === false || !this._hass || this._unsub || this._isSubscribing) return;
    const streamSeq = this._streamSeq;
    this._isSubscribing = true;
    this._updateConnectionStatus("connecting");

    try {
      const unsub = await this._hass.connection.subscribeMessage(
        (frame) => {
          if (streamSeq !== this._streamSeq) return;
          this._onNewFrame(frame);
        },
        this._wsPayload("myhome/bus_monitor/stream")
      );
      if (streamSeq !== this._streamSeq) {
        if (typeof unsub === "function") {
          try { unsub(); } catch (e) {}
        }
        this._isSubscribing = false;
        if (
          !this._disconnected &&
          this._hass &&
          this._hass.connection &&
          typeof this._hass.connection.subscribeMessage === "function" &&
          !this._unsub
        ) {
          this._subscribeStream();
        }
        return;
      }
      this._unsub = unsub;
      this._isSubscribing = false;
      this._retryDelay = 1000;
      this._updateConnectionStatus("connected");
      this._watchReconnect(this._hass.connection);
      this._loadHistory();
    } catch (err) {
      if (this.isConnected === false) return;
      this._isSubscribing = false;
      if (streamSeq !== this._streamSeq) {
        if (
          !this._disconnected &&
          this._hass &&
          this._hass.connection &&
          typeof this._hass.connection.subscribeMessage === "function" &&
          !this._unsub
        ) {
          this._subscribeStream();
        }
        return;
      }
      if (err && err.code === "unauthorized") {
        if (this._retryTimeout) {
          clearTimeout(this._retryTimeout);
          this._retryTimeout = null;
        }
        this._updateConnectionStatus("unauthorized");
        return;
      }
      console.warn(`MyHOME Bus Monitor: Failed to subscribe to stream, retrying in ${this._retryDelay / 1000}s`, err);
      this._updateConnectionStatus("disconnected");
      this._scheduleRetry();
    }
  }

  _scheduleRetry() {
    if (this._retryTimeout) {
      clearTimeout(this._retryTimeout);
      this._retryTimeout = null;
    }
    const delay = this._retryDelay;
    this._retryTimeout = this._later(() => {
      this._retryTimeout = null;
      if (this._hass && !this._unsub && !this._isSubscribing) {
        this._subscribeStream();
      }
    }, delay);

    this._retryDelay = Math.min(this._retryDelay * 2, this._maxRetryDelay);
  }

  _updateConnectionStatus(status) {
    if (status === "unauthorized") {
      this._connectionStatus = "unauthorized";
    } else if (this._isPaused) {
      this._connectionStatus = "paused";
    } else {
      this._connectionStatus = status;
    }
    this._updateBadge();
    this._updatePlaceholder();
  }

  _updateBadge() {
    const badge = this.shadowRoot && this.shadowRoot.getElementById("badge");
    if (!badge) return;

    if (this._connectionStatus === "unauthorized") {
      badge.textContent = "ADMIN ONLY";
      badge.className = "badge badge-unauthorized";
    } else if (this._isPaused) {
      badge.textContent = this._t("paused");
      badge.className = "badge badge-paused";
    } else if (this._tracing && this._connectionStatus === "connected") {
      badge.textContent = "● REC";
      badge.className = "badge badge-recording";
    } else if (this._connectionStatus === "connected") {
      badge.textContent = this._t("live");
      badge.className = "badge badge-live";
    } else if (this._connectionStatus === "connecting") {
      badge.textContent = this._t("connecting");
      badge.className = "badge badge-connecting";
    } else if (this._connectionStatus === "disconnected") {
      badge.textContent = this._t("disconnected");
      badge.className = "badge badge-disconnected";
    }
  }

  _updatePlaceholder(isFiltered = false) {
    const container = this.shadowRoot && this.shadowRoot.getElementById("stream");
    if (!container) return;
    if (isFiltered) {
      container.innerHTML = `<div class="placeholder-msg">${this._escapeHtml(this._t("noMatch"))}</div>`;
      return;
    }
    if (this._frames.length === 0) {
      let msg = this._t("waiting");
      if (this._connectionStatus === "connecting") {
        msg = this._t("connectingHelp");
      } else if (this._connectionStatus === "disconnected") {
        msg = this._t("reconnecting", { seconds: Math.round(this._retryDelay / 1000) });
      } else if (this._connectionStatus === "unauthorized") {
        msg = "Administrator privileges are required to view the MyHOME Bus Monitor.";
      }
      container.innerHTML = `<div class="placeholder-msg">${this._escapeHtml(msg)}</div>`;
    }
  }

  _getWhoCatalogEntry(whoStr) {
    return Object.prototype.hasOwnProperty.call(WHO_CATALOG, whoStr)
      ? WHO_CATALOG[whoStr]
      : null;
  }

  _ensureWhoRegistered(who) {
    if (who == null || String(who).trim() === "") return;
    const whoStr = String(who).trim();
    const select = this.shadowRoot && this.shadowRoot.getElementById("filter-who");
    if (!select) return;

    for (let i = 0; i < select.options.length; i++) {
      if (select.options[i].value === whoStr) return;
    }

    const catalogEntry = this._getWhoCatalogEntry(whoStr);
    const label = catalogEntry
      ? `${this._t(`whoName_${whoStr}`)} (WHO=${whoStr})`
      : `${this._t("subsystem")} (WHO=${whoStr})`;

    const opt = document.createElement("option");
    opt.value = whoStr;
    opt.textContent = label;

    const whoNum = parseInt(whoStr, 10);
    let inserted = false;
    for (let i = 1; i < select.options.length; i++) {
      const curNum = parseInt(select.options[i].value, 10);
      if (!isNaN(whoNum) && !isNaN(curNum) && whoNum < curNum) {
        select.insertBefore(opt, select.options[i]);
        inserted = true;
        break;
      }
    }
    if (!inserted) {
      select.appendChild(opt);
    }
  }

  _onNewFrame(frame) {
    if (this._connectionStatus !== "connected" && !this._isPaused) {
      this._updateConnectionStatus("connected");
    }
    if (this._isPaused) return;

    // Suppress immediate duplicate frames within 1.0s window on TCP (e.g. concurrent session echoes).
    // Serial gateways set backend dedup_window=0.0 so back-to-back ACKs/NACKs/BUSY pairs are preserved.
    const isSerial = Boolean(this._gatewayInfo && this._gatewayInfo.connection_type === "serial");
    const last = this._frames[this._frames.length - 1];
    if (
      !isSerial &&
      last &&
      last.direction === frame.direction &&
      last.raw === frame.raw &&
      Math.abs((frame.timestamp || 0) - (last.timestamp || 0)) < 1.0
    ) {
      return;
    }

    if (frame.who != null) {
      this._ensureWhoRegistered(frame.who);
    }

    if (frame.direction === "rx") this._stats.total_rx++;
    else this._stats.total_tx++;
    this._stats.captured++;

    this._frames.push(frame);
    if (this._frames.length > this._maxDisplayFrames) {
      this._frames.shift();
    }

    this._appendFrameElement(frame);
    this._updateStats();
  }

  _matchesFilter(frame) {
    if (this._filterDir !== "all") {
      const dir = (frame.direction || "").toLowerCase();
      if (this._filterDir === "rx" && dir !== "rx") return false;
      if (this._filterDir === "tx" && dir !== "tx") return false;
      if (this._filterDir === "ack" && !frame.is_ack) return false;
      if (this._filterDir === "nack" && !frame.is_nack) return false;
    }
    if (this._filterWho !== "all" && String(frame.who) !== String(this._filterWho)) {
      return false;
    }
    if (this._filterWhere) {
      const q = this._filterWhere.trim().toLowerCase();
      if (q) {
        if (q.startsWith("where:") || q.startsWith("where=")) {
          const val = q.substring(6).trim();
          if (!String(frame.where || "").toLowerCase().includes(val)) return false;
        } else if (q.startsWith("what:") || q.startsWith("what=")) {
          const val = q.substring(5).trim();
          if (!String(frame.what || "").toLowerCase().includes(val)) return false;
        } else if (q.startsWith("dim:") || q.startsWith("dim=")) {
          const val = q.substring(4).trim();
          if (!String(frame.dimension || "").toLowerCase().includes(val)) return false;
        } else if (q.startsWith("raw:") || q.startsWith("raw=")) {
          const val = q.substring(4).trim();
          if (!String(frame.raw || "").toLowerCase().includes(val)) return false;
        } else {
          const inWhere = String(frame.where || "").toLowerCase().includes(q);
          const inRaw = String(frame.raw || "").toLowerCase().includes(q);
          const inWhat = String(frame.what || "").toLowerCase().includes(q);
          const inDim = String(frame.dimension || "").toLowerCase().includes(q);
          if (!inWhere && !inRaw && !inWhat && !inDim) return false;
        }
      }
    }
    return true;
  }

  _formatWho(who) {
    if (who == null || String(who).trim() === "") return this._t("system");
    const strWho = String(who).trim();
    const entry = this._getWhoCatalogEntry(strWho);
    if (entry && entry.short) return this._t(`whoShort_${strWho}`);
    if (entry && entry.name) return this._t(`whoName_${strWho}`);
    return `WHO=${strWho}`;
  }

  _formatFrameTime(frame) {
    // Frames are stamped in UTC by the backend; render them in the browser's
    // local time zone (HH:MM:SS.mmm) so they line up with the HA logbook.
    let date = null;
    if (typeof frame.timestamp === "number" && frame.timestamp > 0) {
      date = new Date(frame.timestamp * 1000);
    } else if (frame.iso_time) {
      date = new Date(frame.iso_time);
    }
    if (!date || Number.isNaN(date.getTime())) return "";
    const pad = (n, w = 2) => String(n).padStart(w, "0");
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}.${pad(date.getMilliseconds(), 3)}`;
  }

  _getWhoClass(who) {
    if (who == null) return "who-default";
    const entry = this._getWhoCatalogEntry(String(who).trim());
    if (entry && entry.class) return entry.class;
    return "who-default";
  }

  _getWhoBadgeStyle(who) {
    if (who == null || String(who).trim() === "") return "";
    const str = String(who).trim();
    const entry = this._getWhoCatalogEntry(str);
    if (entry && entry.class !== "who-default") {
      return "";
    }
    const num = parseInt(str, 10);
    const hue = Number.isFinite(num) ? (((num * 137.5) % 360) + 360) % 360 : 200;
    return `style="background: hsl(${hue}, 45%, 18%); color: hsl(${hue}, 85%, 75%);"`;
  }

  _render() {
    const sortedWhoKeys = Object.keys(WHO_CATALOG).sort((a, b) => {
      const na = parseInt(a, 10);
      const nb = parseInt(b, 10);
      if (!isNaN(na) && !isNaN(nb)) return na - nb;
      return a.localeCompare(b);
    });

    const optionsList = [
      `<option value="all"${this._filterWho === "all" ? " selected" : ""}>All Subsystems</option>`
    ];
    for (const key of sortedWhoKeys) {
      const item = WHO_CATALOG[key];
      const sel = String(this._filterWho) === key ? " selected" : "";
      const escapedKey = this._escapeHtml(key);
      const escapedName = this._escapeHtml(item.name);
      optionsList.push(`<option value="${escapedKey}"${sel}>${escapedName} (WHO=${escapedKey})</option>`);
    }

    const seenWhos = new Set(sortedWhoKeys);
    for (const f of this._frames) {
      if (f.who != null) {
        const wStr = String(f.who).trim();
        if (wStr && !seenWhos.has(wStr)) {
          seenWhos.add(wStr);
          const sel = String(this._filterWho) === wStr ? " selected" : "";
          const escapedWho = this._escapeHtml(wStr);
          optionsList.push(`<option value="${escapedWho}"${sel}>Subsystem (WHO=${escapedWho})</option>`);
        }
      }
    }
    const whoOptionsHtml = optionsList.join("\n            ");
    const titleText =
      this._config && this._config.title != null
        ? String(this._config.title)
        : "MyHOME OpenWebNet Bus Monitor";

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          font-family: var(--ha-card-font-family, inherit);
          --bus-surface: var(--ha-card-background, var(--card-background-color, #fff));
          --bus-surface-secondary: var(--secondary-background-color, #eef2f5);
          --bus-text: var(--primary-text-color, #212121);
          --bus-text-secondary: var(--secondary-text-color, #727272);
          --bus-divider: var(--divider-color, #e0e0e0);
          --bus-success: var(--success-color, #43a047);
          --bus-warning: var(--warning-color, #ffa600);
          --bus-error: var(--error-color, #db4437);
          --bus-success-ink: color-mix(in srgb, var(--bus-success) 58%, var(--bus-text));
          --bus-warning-ink: color-mix(in srgb, var(--bus-warning) 42%, var(--bus-text));
          --bus-error-ink: color-mix(in srgb, var(--bus-error) 62%, var(--bus-text));
        }
        ha-card {
          padding: 16px;
          background: var(--bus-surface);
          color: var(--bus-text);
          border-radius: var(--ha-card-border-radius, 12px);
          box-shadow: var(--ha-card-box-shadow, none);
          border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--bus-divider));
        }
        .header {
          display: flex;
          flex-direction: column;
          gap: 10px;
          margin-bottom: 12px;
        }
        .title-row {
          display: flex;
          align-items: center;
          gap: 10px;
          min-height: 28px;
        }
        .title {
          flex: 1 1 auto;
          min-width: 0;
          font-size: 1.15rem;
          font-weight: 600;
          color: var(--bus-text);
          white-space: nowrap;
          overflow: hidden;
          text-overflow: ellipsis;
        }
        .badge {
          flex-shrink: 0;
          white-space: nowrap;
          font-size: 0.72rem;
          letter-spacing: 0.02em;
          padding: 3px 9px;
          border-radius: 12px;
          font-weight: 600;
          line-height: 1.2;
        }
        .toolbar {
          display: flex;
          flex-wrap: wrap;
          align-items: center;
          gap: 8px 14px;
        }
        .toolbar .group {
          display: inline-flex;
          gap: 6px;
        }
        .toolbar .group.stream { margin-left: auto; }
        .toolbar button {
          height: 32px;
          padding: 0 12px;
          font-size: 0.8rem;
          font-weight: 600;
          display: inline-flex;
          align-items: center;
          gap: 5px;
          white-space: nowrap;
        }
        .badge-live {
          background: color-mix(in srgb, var(--bus-success) 15%, var(--bus-surface));
          color: var(--bus-success-ink);
        }
        .badge-connecting {
          background: color-mix(in srgb, var(--bus-warning) 15%, var(--bus-surface));
          color: var(--bus-warning-ink);
        }
        .badge-disconnected {
          background: color-mix(in srgb, var(--bus-error) 15%, var(--bus-surface));
          color: var(--bus-error-ink);
        }
        .badge-unauthorized {
          background: color-mix(in srgb, var(--bus-error) 15%, var(--bus-surface));
          color: var(--bus-error-ink);
        }
        .badge-paused {
          background: color-mix(in srgb, var(--bus-error) 15%, var(--bus-surface));
          color: var(--bus-error-ink);
        }
        .badge-recording {
          background: color-mix(in srgb, var(--bus-error) 20%, var(--bus-surface));
          color: var(--bus-error-ink);
          animation: rec-blink 1.2s ease-in-out infinite;
        }
        @keyframes rec-blink { 50% { opacity: 0.45; } }
        .placeholder-msg {
          color: #a0a0a0;
          font-style: italic;
          padding: 24px 16px;
          text-align: center;
        }
        .stats-bar {
          display: flex;
          flex-wrap: wrap;
          gap: 8px 16px;
          font-size: 0.8rem;
          color: var(--bus-text-secondary);
          margin-bottom: 12px;
          padding-bottom: 8px;
          border-bottom: 1px solid var(--bus-divider);
        }
        .stat-val {
          font-weight: 600;
          color: var(--bus-text);
        }
        .controls {
          display: flex;
          flex-wrap: wrap;
          gap: 8px;
          margin-bottom: 12px;
        }
        select, input[type="text"] {
          background: var(--bus-surface);
          color: var(--bus-text);
          border: 1px solid var(--bus-divider);
          border-radius: 6px;
          padding: 6px 10px;
          font-size: 0.85rem;
        }
        button {
          background: color-mix(in srgb, var(--primary-color, #0277bd) 70%, #000);
          color: #fff;
          border: none;
          border-radius: 6px;
          padding: 6px 12px;
          font-size: 0.85rem;
          cursor: pointer;
          font-weight: 500;
          transition: background-color 0.2s;
        }
        button:hover { background: color-mix(in srgb, var(--primary-color, #0277bd) 60%, #000); }
        button.btn-secondary {
          background: var(--bus-surface-secondary);
          color: var(--bus-text);
          border: 1px solid var(--bus-divider);
        }
        button.btn-secondary:hover {
          background: color-mix(in srgb, var(--bus-text) 8%, var(--bus-surface-secondary));
        }
        .stream-container {
          background: #1e1e1e;
          color: #d4d4d4;
          font-family: monospace, monospace;
          font-size: 0.82rem;
          height: var(--myhome-bus-stream-height, 280px);
          overflow-y: auto;
          border-radius: 8px;
          padding: 8px 12px;
          box-shadow: inset 0 2px 4px rgba(0,0,0,0.3);
        }
        :host(myhome-panel-bus-monitor) .stream-container {
          height: var(--myhome-bus-stream-height, clamp(380px, 52vh, 680px));
        }
        @media (max-width: 600px) {
          :host(myhome-panel-bus-monitor) .stream-container {
            height: var(--myhome-bus-stream-height, clamp(280px, 46vh, 460px));
          }
        }
        @media (max-height: 500px) {
          :host(myhome-panel-bus-monitor) .stream-container {
            height: var(--myhome-bus-stream-height, clamp(220px, 48vh, 360px));
          }
        }
        .frame-line {
          display: flex;
          gap: 8px;
          padding: 2px 0;
          border-bottom: 1px solid rgba(255, 255, 255, 0.05);
          align-items: center;
        }
        .col-time { color: #a0a0a0; flex-shrink: 0; }
        .col-dir {
          font-weight: 600;
          padding: 1px 4px;
          border-radius: 4px;
          font-size: 0.72rem;
          flex-shrink: 0;
        }
        .dir-rx { background: #1b5e20; color: #a5d6a7; }
        .dir-tx { background: #b54500; color: #fff3e0; }
        .col-who {
          font-size: 0.75rem;
          padding: 1px 6px;
          border-radius: 4px;
          flex-shrink: 0;
        }
        .who-light { background: #4a3b00; color: #ffe082; }
        .who-cover { background: #0d47a1; color: #90caf9; }
        .who-thermo { background: #8e0000; color: #ffcdd2; }
        .who-alarm { background: #880e4f; color: #f8bbd0; }
        .who-cen { background: #4a148c; color: #ce93d8; }
        .who-sound { background: #004d40; color: #80cbc4; }
        .who-energy { background: #006064; color: #80deea; }
        .who-access { background: #8c2300; color: #ffe0b2; }
        .who-video { background: #1a237e; color: #c5cae9; }
        .who-diag { background: #263238; color: #cfd8dc; }
        .who-default { background: #37474f; color: #cfd8dc; }
        .col-raw { color: #fff; word-break: break-all; }
        .raw-ack { color: #69f0ae; font-weight: 600; }
        .raw-nack { color: #ff8a80; font-weight: 600; }
        .sender-bar {
          display: flex;
          gap: 8px;
          margin-top: 12px;
        }
        .sender-bar input { flex-grow: 1; min-width: 0; }
        .btn-trace {
          background: #c62828;
          color: #fff;
        }
        .btn-trace:hover { background: #a81f1f; }
        .btn-help {
          flex-shrink: 0;
          background: #0277bd;
          color: #fff;
          border: none;
          border-radius: 50%;
          width: 26px;
          height: 26px;
          padding: 0;
          font-family: Georgia, "Times New Roman", serif;
          font-style: italic;
          font-weight: 700;
          font-size: 0.9rem;
          line-height: 26px;
          text-align: center;
          box-shadow: 0 0 0 2px color-mix(in srgb, #0277bd 25%, transparent);
        }
        .btn-help:hover { background: #01579b; }
        .btn-help.open { background: #ffb300; color: #212121; box-shadow: 0 0 0 2px rgba(255, 179, 0, 0.35); }
        .btn-help.open:hover { background: #ffa000; color: #212121; }
        .help-panel {
          display: none;
          margin: 0 0 12px 0;
          padding: 10px 14px;
          border-radius: 6px;
          border: 1px solid var(--bus-divider);
          background: var(--bus-surface-secondary);
          color: var(--bus-text);
          font-size: 0.82rem;
          line-height: 1.5;
        }
        .help-panel h4 { margin: 8px 0 4px 0; font-size: 0.85rem; }
        .help-panel p, .help-panel ul { margin: 4px 0; }
        .help-panel ul { padding-left: 18px; }
        .help-panel code { font-size: 0.78rem; }
        .arm-bar {
          display: flex;
          align-items: center;
          gap: 8px;
          margin-top: 14px;
          padding: 8px 12px;
          border-radius: 6px;
          border: 1px solid color-mix(in srgb, var(--bus-warning) 55%, var(--bus-divider));
          background: color-mix(in srgb, var(--bus-warning) 12%, var(--bus-surface));
          color: var(--bus-text);
          font-size: 0.8rem;
          line-height: 1.4;
        }
        .arm-bar.armed {
          border-color: color-mix(in srgb, var(--bus-error) 65%, var(--bus-divider));
          background: color-mix(in srgb, var(--bus-error) 14%, var(--bus-surface));
        }
        .arm-bar label { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; font-weight: 600; white-space: nowrap; }
        .arm-bar .arm-text { flex-grow: 1; }
        .sender-bar button:disabled, .sender-bar input:disabled { opacity: 0.45; cursor: not-allowed; }
        .sender-bar input.frame-blocked {
          border-color: var(--bus-error);
          box-shadow: 0 0 0 1px color-mix(in srgb, var(--bus-error) 40%, transparent);
          background: color-mix(in srgb, var(--bus-error) 10%, var(--bus-surface));
        }
        .send-safety-notice {
          display: none;
          margin-top: 8px;
          padding: 8px 12px;
          border-radius: 6px;
          font-size: 0.8rem;
          line-height: 1.45;
          word-break: break-word;
        }
        .send-safety-notice code {
          font-size: 0.78rem;
        }
        .safety-notice-blocked {
          background: color-mix(in srgb, var(--bus-error) 14%, var(--bus-surface));
          color: var(--bus-error-ink);
          border: 1px solid color-mix(in srgb, var(--bus-error) 45%, var(--bus-surface));
        }
        .safety-notice-warning {
          background: color-mix(in srgb, var(--bus-warning) 14%, var(--bus-surface));
          color: var(--bus-warning-ink);
          border: 1px solid color-mix(in srgb, var(--bus-warning) 45%, var(--bus-surface));
        }
        .btn-sweep {
          background: #1976d2;
          color: #fff;
        }
        .btn-sweep:hover {
          background: #1565c0;
        }
        .btn-export {
          background: #2e7d32;
          color: #fff;
        }
        .btn-export:hover {
          background: #1b5e20;
        }
        .btn-report {
          background: #b35300;
          color: #fff;
        }
        .btn-report:hover {
          background: #964400;
        }
        .feedback-banner {
          display: none;
          justify-content: space-between;
          align-items: center;
          padding: 8px 12px;
          margin-bottom: 12px;
          border-radius: 6px;
          font-size: 0.82rem;
          line-height: 1.4;
          gap: 8px;
        }
        .banner-success {
          background: color-mix(in srgb, var(--bus-success) 15%, var(--bus-surface));
          color: var(--bus-success-ink);
          border: 1px solid color-mix(in srgb, var(--bus-success) 40%, var(--bus-surface));
        }
        .banner-warning {
          background: color-mix(in srgb, var(--bus-warning) 15%, var(--bus-surface));
          color: var(--bus-warning-ink);
          border: 1px solid color-mix(in srgb, var(--bus-warning) 40%, var(--bus-surface));
        }
        .banner-link {
          color: inherit;
          font-weight: 600;
          text-decoration: underline;
          white-space: nowrap;
        }
      </style>

      <ha-card>
        <div class="header">
          <div class="title-row">
            <span class="title" title="${this._escapeHtml(titleText)}">📡 ${this._escapeHtml(titleText)}</span>
            <span id="badge" class="badge badge-connecting">CONNECTING...</span>
            <button id="btn-help" class="btn-help" title="How this card works: Start Trace vs Sweep Bus, exports, transmit bar" aria-label="How this card works">i</button>
          </div>
          <div class="toolbar actions" role="toolbar" aria-label="Bus monitor actions">
            <div class="group capture" aria-label="Capture">
              <button data-bus-text="startTrace" id="btn-trace" class="btn-trace" title="Start a new passive trace: clears the buffer and records everything the bus says. Harmless - nothing is sent.">
                🔴 Start Trace
              </button>
              <button data-bus-text="sweep" id="btn-sweep" class="btn-sweep" title="Start a new bus sweep: clears the buffer and asks every subsystem for its status. Harmless - only status requests are sent.">
                🧹 Sweep Bus
              </button>
            </div>
            <div class="group output" aria-label="Output">
              <button data-bus-text="export" id="btn-export" class="btn-export" title="Download the frames currently shown (active filters applied) as a JSON file named after the capture kind">
                💾 Export Trace
              </button>
              <button data-bus-text="report" id="btn-report" class="btn-report" title="Copy the shown frames as a diagnostic markdown bundle to the clipboard and open the GitHub issue form">
                📋 Copy Trace
              </button>
            </div>
            <div class="group stream" aria-label="Stream">
              <button data-bus-text="pause" id="btn-pause" class="btn-secondary">Pause</button>
              <button data-bus-text="clear" id="btn-clear" class="btn-secondary">Clear</button>
            </div>
          </div>
        </div>

        <div id="help-panel" class="help-panel">
          <p><strong>Two ways to capture, both harmless:</strong></p>
          <h4>🔴 Start Trace / ⏹ Stop Trace</h4>
          <p>Clears the buffer and records what the bus says while you reproduce a problem (press a wall switch, run an automation, move a cover). Nothing is sent to the bus. <em>Stop Trace</em> freezes the buffer; then <em>Export Trace</em> or <em>Copy Trace</em>. <em>Resume</em> returns to the live view.</p>
          <h4>🧹 Sweep Bus</h4>
          <p>Clears the buffer and sends one status request per subsystem (<code>*#1*0##</code>-style queries). Every device answers with its current state, so the buffer becomes a device inventory. Only read-only status requests are sent. Then <em>Export Sweep</em> / <em>Copy Sweep</em>.</p>
          <h4>💾 Export / 📋 Copy</h4>
          <p>Both use the frames <strong>currently shown</strong> (WHO / WHERE / direction filters applied). The file is named <code>myhome_&lt;trace|sweep&gt;_&lt;gateway&gt;_&lt;filter&gt;_&lt;time&gt;.json</code> and starts with a <code>capture</code> block describing what it is. Clear the filters to export the whole buffer.</p>
          <h4>⚠️ Transmit frame</h4>
          <p>The bar at the bottom writes a raw OpenWebNet frame to the bus - this <strong>can</strong> switch loads, move shutters, arm or disarm the alarm. It stays disabled until you tick <em>I understand the risk</em>. Frames proven by the Firmware Oracle to crash the active gateway model are automatically blocked before transmission, and frames that may stall replies show a caution notice. Trace and Sweep never use it.</p>
          <p style="opacity:0.8">Time stamps are shown in your browser's local time; exports keep UTC.</p>
        </div>

        <div id="feedback-banner" class="feedback-banner"></div>

        <div class="stats-bar">
          <div>${this._label("buffered")}: <span id="stat-buffer" class="stat-val">0</span>/<span id="stat-max">${this._escapeHtml(this._maxDisplayFrames)}</span></div>
          <div>RX: <span id="stat-rx" class="stat-val">0</span></div>
          <div>TX: <span id="stat-tx" class="stat-val">0</span></div>
          <div>${this._label("queue")}: <span id="stat-queue" class="stat-val">0</span></div>
          <div id="stat-gateway-wrap" title="Active target gateway">Gateway: <span id="stat-gateway" class="stat-val">Unknown</span></div>
          <div style="margin-left: auto; font-size: 0.75rem; opacity: 0.85;">MyHOME <span id="stat-version" class="stat-val">v${this._escapeHtml(CARD_VERSION)}</span></div>
        </div>

        <div class="controls">
          <select id="filter-who">
            ${whoOptionsHtml}
          </select>

          <input type="text" id="filter-where" data-bus-placeholder="filterText" placeholder="${this._escapeHtml(this._t("filterText"))}" value="${this._escapeHtml(this._filterWhere)}" style="width: 170px;" />

          <select id="filter-dir">
            <option data-bus-text="allDirections" value="all"${this._filterDir === "all" ? " selected" : ""}>All Directions</option>
            <option data-bus-text="rx" value="rx"${this._filterDir === "rx" ? " selected" : ""}>RX (Bus Traffic)</option>
            <option data-bus-text="tx" value="tx"${this._filterDir === "tx" ? " selected" : ""}>TX (Commands)</option>
            <option value="ack"${this._filterDir === "ack" ? " selected" : ""}>ACK (*#*1##)</option>
            <option value="nack"${this._filterDir === "nack" ? " selected" : ""}>NACK (*#*0##)</option>
          </select>
        </div>

        <div id="stream" class="stream-container"></div>

        <div id="arm-bar" class="arm-bar">
          <span class="arm-text"><strong>⚠️ Direct bus command.</strong> The frame below is written to the SCS bus as-is and can switch loads, move shutters or arm/disarm the alarm. <em>Start Trace</em> and <em>Sweep Bus</em> above are read-only and safe.</span>
          <label><input type="checkbox" id="arm-send" /> I understand the risk</label>
        </div>
        <div class="sender-bar">
          <input type="text" id="send-frame" data-bus-placeholder="sendPlaceholder" placeholder="${this._escapeHtml(this._t("sendPlaceholder"))}" disabled />
          <button data-bus-text="send" id="btn-send" disabled>Send</button>
        </div>
        <div id="send-safety-notice" class="send-safety-notice" role="status" aria-live="polite"></div>
      </ha-card>
    `;

    this._bindEvents();
    this._updateBadge();
    this._updateFrameList();
    this._updateStats();
    this._localize();
  }

  _bindEvents() {
    const root = this.shadowRoot;
    if (!root) return;
    root.getElementById("btn-trace")?.addEventListener("click", () => this._handleStartTrace());
    root.getElementById("btn-sweep")?.addEventListener("click", () => this._handleSweepBus());
    root.getElementById("btn-help")?.addEventListener("click", () => this._toggleHelp());
    root.getElementById("arm-send")?.addEventListener("change", (e) => this._toggleArmed(!!e.target.checked));
    root.getElementById("btn-export")?.addEventListener("click", () => this._handleExportTrace());
    root.getElementById("btn-report")?.addEventListener("click", () => this._handleReportIssue());
    root.getElementById("btn-pause")?.addEventListener("click", () => this._togglePause());
    root.getElementById("btn-clear")?.addEventListener("click", () => this._clearBuffer());
    root.getElementById("filter-who")?.addEventListener("change", (e) => {
      this._filterWho = e.target.value;
      this._updateFrameList();
    });
    root.getElementById("filter-where")?.addEventListener("input", (e) => {
      this._filterWhere = e.target.value;
      this._updateFrameList();
    });
    root.getElementById("filter-dir")?.addEventListener("change", (e) => {
      this._filterDir = e.target.value;
      this._updateFrameList();
    });
    root.getElementById("btn-send")?.addEventListener("click", () => this._sendCustomFrame());
    root.getElementById("send-frame")?.addEventListener("input", () => this._scheduleFrameCheck());
    root.getElementById("send-frame")?.addEventListener("keydown", (e) => {
      if (e.key === "Enter") this._sendCustomFrame();
    });
  }

  _setCaptureMode(mode) {
    this._captureMode = mode === "sweep" ? "sweep" : "trace";
    this._refreshExportLabel();
  }

  _setTracing(on) {
    this._tracing = !!on;
    const btn = this.shadowRoot && this.shadowRoot.getElementById("btn-trace");
    this._buttonText(btn, this._tracing ? "stopTrace" : "startTrace");
    this._updateBadge();
  }

  async _handleStartTrace() {
    const generation = this._subscriptionGeneration;
    if (this._tracing) {
      // Stop: freeze the buffer so the export is exactly what was reproduced.
      this._setTracing(false);
      if (!this._isPaused) this._togglePause();
      this._showBanner(
        "banner-success",
        `<span><strong>⏹ Trace stopped.</strong> ${this._frames.length} frame(s) captured and frozen. Click <em>Export Trace</em> or <em>Copy Trace</em>; <em>Resume</em> goes back to the live view.</span>`,
        8000
      );
      return;
    }
    await this._clearBuffer();
    if (generation !== this._subscriptionGeneration) return;
    this._traceStartedAt = Date.now() / 1000;
    this._lastSweepAt = null;
    this._setCaptureMode("trace");
    if (this._isPaused) this._togglePause();
    this._setTracing(true);
    this._showBanner(
      "banner-success",
      `<span><strong>🔴 Trace running.</strong> Reproduce the problem now (wall switch, automation, cover...), then click <em>Stop Trace</em> and export. Nothing is sent to the bus.</span>`,
      8000
    );
  }

  _toggleHelp() {
    this._helpOpen = !this._helpOpen;
    const panel = this.shadowRoot.getElementById("help-panel");
    if (panel) panel.style.display = this._helpOpen ? "block" : "none";
    const btn = this.shadowRoot.getElementById("btn-help");
    if (btn) btn.classList.toggle("open", this._helpOpen);
  }

  _toggleArmed(armed) {
    this._sendArmed = !!armed;
    const root = this.shadowRoot;
    const input = root && root.getElementById("send-frame");
    const btn = root && root.getElementById("btn-send");
    const bar = root && root.getElementById("arm-bar");

    if (this._checkTimeout) {
      clearTimeout(this._checkTimeout);
      this._checkTimeout = null;
    }
    this._checkSeq++;
    this._lastCheck = null;

    if (input) input.disabled = !this._sendArmed;
    if (bar) bar.classList.toggle("armed", this._sendArmed);

    if (!this._sendArmed) {
      this._clearSafetyNotice();
      if (btn) btn.disabled = true;
      return;
    }

    this._clearSafetyNotice();
    this._syncSendButtonState();
    if (input) input.focus();

    // Refresh gateway info asynchronously so late WHO 13/1013 identification updates the badge.
    this._refreshGatewayInfo();

    // If input already contains a frame when arming, run backend preflight immediately.
    const prefilled = input ? String(input.value || "").trim() : "";
    if (prefilled) {
      this._runFrameCheck(prefilled);
    }
  }

  _formatModelName(name) {
    const s = String(name || "").trim();
    if (s.toUpperCase() === "MYHOMESERVER1") return "MyHomeServer1";
    return s;
  }

  async _refreshGatewayInfo() {
    if (!this._hass) return;
    const configSeq = this._configSeq;
    try {
      const infoRes = await this._hass.callWS(
        this._wsPayload("myhome/bus_monitor/info")
      );
      if (configSeq !== this._configSeq) return;
      if (infoRes && typeof infoRes === "object") {
        let changed = false;
        if (infoRes.gateway) {
          this._gatewayInfo = infoRes.gateway;
          changed = true;
        }
        if (infoRes.stats) {
          this._stats = Object.assign({}, this._stats, infoRes.stats);
          changed = true;
        }
        if (changed) this._updateStats();
      }
    } catch (err) {
      if (configSeq === this._configSeq) {
        console.debug("MyHOME Bus Monitor: Failed to refresh gateway info", err);
      }
    }
  }

  _syncSendButtonState() {
    const root = this.shadowRoot;
    if (!root) return;
    const input = root.getElementById("send-frame");
    const btn = root.getElementById("btn-send");
    const raw = input ? String(input.value || "").trim() : "";
    const isBlocked = !!(
      raw &&
      this._lastCheck &&
      this._lastCheck.frame === raw &&
      this._lastCheck.result &&
      this._lastCheck.result.blocked === true
    );
    if (btn) {
      btn.disabled = !this._sendArmed || this._isSending || isBlocked;
    }
    if (input) {
      input.classList.toggle("frame-blocked", this._sendArmed && (isBlocked || this._hasSendError));
    }
  }

  _clearSafetyNotice() {
    this._hasSendError = false;
    const root = this.shadowRoot;
    if (!root) return;
    const notice = root.getElementById("send-safety-notice");
    if (notice) {
      notice.style.display = "none";
      notice.className = "send-safety-notice";
      notice.innerHTML = "";
    }
    const input = root.getElementById("send-frame");
    if (input) input.classList.remove("frame-blocked");
  }

  _showSendError(errMsg) {
    this._hasSendError = true;
    const root = this.shadowRoot;
    if (!root) return;
    const notice = root.getElementById("send-safety-notice");
    if (notice) {
      notice.className = "send-safety-notice safety-notice-blocked";
      notice.innerHTML = `<strong>⛔ Frame rejected:</strong> ${this._escapeHtml(errMsg)}`;
      notice.style.display = "block";
    }
    const input = root.getElementById("send-frame");
    if (input && this._sendArmed) {
      input.classList.add("frame-blocked");
    }
  }

  _applySafetyVerdict(frame, res) {
    const root = this.shadowRoot;
    if (!root) return;
    const notice = root.getElementById("send-safety-notice");
    this._hasSendError = false;

    if (res && res.blocked === true) {
      const target = res.target_model ? this._formatModelName(res.target_model) : "";
      const delegated = res.delegated_from ? this._formatModelName(res.delegated_from) : "";
      const isInvalid = res.severity === "invalid";
      let heading = "Blocked";
      if (!isInvalid && target) {
        heading = delegated
          ? `Blocked for ${target} (routed via ${delegated})`
          : `Blocked for ${target}`;
      }
      const reason = res.reason
        ? String(res.reason)
        : "This frame is blocked because it can crash the gateway.";
      const refHtml = res.oracle_ref
        ? ` <code>(${this._escapeHtml(res.oracle_ref)})</code>`
        : "";
      if (notice) {
        notice.className = "send-safety-notice safety-notice-blocked";
        notice.innerHTML = `<strong>⛔ ${this._escapeHtml(heading)}:</strong> ${this._escapeHtml(reason)}${refHtml}`;
        notice.style.display = "block";
      }
      this._syncSendButtonState();
      return;
    }

    if (res && res.severity === "warning") {
      const target = res.target_model ? this._formatModelName(res.target_model) : "";
      const delegated = res.delegated_from ? this._formatModelName(res.delegated_from) : "";
      const heading = target && delegated
        ? `Caution (routed to ${target} via ${delegated})`
        : "Caution";
      const reason = res.reason
        ? String(res.reason)
        : "This frame may stall replies or crash specific gateway models.";
      let modelsHtml = "";
      if (
        Array.isArray(res.affected_models) &&
        res.affected_models.length > 0 &&
        !res.affected_models.some(
          (m) => reason.includes(String(m)) || reason.includes(this._formatModelName(m))
        )
      ) {
        const displayModels = res.affected_models.map((m) => this._formatModelName(m));
        modelsHtml = ` <span>(Affected models: ${this._escapeHtml(displayModels.join(", "))})</span>`;
      }
      const refHtml = res.oracle_ref
        ? ` <code>(${this._escapeHtml(res.oracle_ref)})</code>`
        : "";
      if (notice) {
        notice.className = "send-safety-notice safety-notice-warning";
        notice.innerHTML = `<strong>⚠️ ${this._escapeHtml(heading)}:</strong> ${this._escapeHtml(reason)}${modelsHtml}${refHtml}`;
        notice.style.display = "block";
      }
      this._syncSendButtonState();
      return;
    }

    this._clearSafetyNotice();
    this._syncSendButtonState();
  }

  _scheduleFrameCheck() {
    if (this._checkTimeout) {
      clearTimeout(this._checkTimeout);
      this._checkTimeout = null;
    }
    if (!this._sendArmed) return;
    const root = this.shadowRoot;
    const input = root && root.getElementById("send-frame");
    const frame = input ? String(input.value || "").trim() : "";

    if (!frame) {
      this._checkSeq++;
      this._lastCheck = null;
      this._clearSafetyNotice();
      this._syncSendButtonState();
      return;
    }

    if (this._lastCheck && this._lastCheck.frame === frame) {
      this._syncSendButtonState();
      return;
    }

    // Input changed: clear stale block/warning state immediately until backend validates the new frame.
    this._checkSeq++;
    this._lastCheck = null;
    this._clearSafetyNotice();
    this._syncSendButtonState();

    this._checkTimeout = setTimeout(() => {
      this._checkTimeout = null;
      this._runFrameCheck(frame);
    }, 150);
  }

  async _runFrameCheck(frame) {
    if (!this._sendArmed || !this._hass) return null;
    const clean = String(frame || "").trim();
    if (!clean) {
      this._lastCheck = null;
      this._clearSafetyNotice();
      this._syncSendButtonState();
      return null;
    }

    const seq = ++this._checkSeq;
    try {
      const res = await this._hass.callWS(
        this._wsPayload("myhome/bus_monitor/check_frame", { frame: clean })
      );
      if (seq !== this._checkSeq || !this._sendArmed) return null;
      const input = this.shadowRoot && this.shadowRoot.getElementById("send-frame");
      const current = input ? String(input.value || "").trim() : "";
      if (current !== clean) return null;

      this._lastCheck = { frame: clean, result: res || {} };
      this._applySafetyVerdict(clean, res || {});
      return res || {};
    } catch (err) {
      if (seq === this._checkSeq) {
        console.debug("MyHOME Bus Monitor: Frame safety preflight failed", err);
      }
      return null;
    }
  }

  _showBanner(className, html, timeoutMs) {
    const banner = this.shadowRoot.getElementById("feedback-banner");
    if (!banner) return;
    if (this._bannerTimeout) {
      clearTimeout(this._bannerTimeout);
      this._bannerTimeout = null;
    }
    banner.className = `feedback-banner ${className}`;
    banner.innerHTML = html;
    banner.style.display = "flex";
    this._bannerTimeout = this._later(() => {
      banner.style.display = "none";
    }, timeoutMs);
  }

  _togglePause() {
    this._isPaused = !this._isPaused;
    const btn = this.shadowRoot.getElementById("btn-pause");
    if (btn) {
      this._buttonText(btn, this._isPaused ? "resume" : "pause");
    }
    if (this._isPaused && this._tracing) this._setTracing(false);
    this._updateBadge();
  }

  async _clearBuffer() {
    this._bufferRevision++;
    this._frames = [];
    this._traceStartedAt = null;
    this._lastSweepAt = null;
    this._setTracing(false);
    this._setCaptureMode("trace");
    this._updateFrameList();
    this._updateStats();
    if (this._hass) {
      try {
        await this._hass.callWS(
          this._wsPayload("myhome/bus_monitor/clear")
        );
      } catch (err) {
        console.warn("Could not clear backend bus monitor", err);
      }
    }
  }

  async _sendCustomFrame() {
    if (!this._sendArmed || this._isSending) return;
    const root = this.shadowRoot;
    const input = root && root.getElementById("send-frame");
    const frame = input ? String(input.value || "").trim() : "";
    if (!frame || !this._hass) return;

    if (this._checkTimeout) {
      clearTimeout(this._checkTimeout);
      this._checkTimeout = null;
    }

    const configSeq = this._configSeq;

    if (!this._lastCheck || this._lastCheck.frame !== frame) {
      this._isSending = true;
      this._syncSendButtonState();
      try {
        await this._runFrameCheck(frame);
      } finally {
        if (configSeq === this._configSeq) {
          this._isSending = false;
          this._syncSendButtonState();
        }
      }
      if (configSeq !== this._configSeq || !this._sendArmed) return;
      const curAfterCheck = this.shadowRoot && this.shadowRoot.getElementById("send-frame");
      const curFrameAfterCheck = curAfterCheck
        ? String(curAfterCheck.value || "").trim()
        : "";
      if (curFrameAfterCheck !== frame) return;
      if (this._lastCheck && this._lastCheck.frame === frame && this._lastCheck.result) {
        if (
          this._lastCheck.result.blocked === true ||
          this._lastCheck.result.severity === "warning"
        ) {
          return;
        }
      }
    } else if (this._lastCheck.result && this._lastCheck.result.blocked === true) {
      this._applySafetyVerdict(frame, this._lastCheck.result);
      return;
    }

    this._checkSeq++;
    this._isSending = true;
    this._syncSendButtonState();
    try {
      await this._hass.callWS(
        this._wsPayload("myhome/bus_monitor/send", { frame: frame })
      );
      if (configSeq !== this._configSeq) return;
      const curInput = this.shadowRoot && this.shadowRoot.getElementById("send-frame");
      const curFrame = curInput ? String(curInput.value || "").trim() : "";
      if (curInput && curFrame === frame) {
        curInput.value = "";
        this._checkSeq++;
        this._lastCheck = null;
        this._clearSafetyNotice();
      } else if (curFrame) {
        this._scheduleFrameCheck();
      }
    } catch (err) {
      if (configSeq !== this._configSeq) return;
      const errMsg = (err && typeof err === "object" && err.message)
        ? String(err.message)
        : String(err || "Unknown error");
      const curInput = this.shadowRoot && this.shadowRoot.getElementById("send-frame");
      const curFrame = curInput ? String(curInput.value || "").trim() : "";
      if (this._sendArmed) {
        if (curFrame === frame) {
          this._checkSeq++;
          if (err && typeof err === "object" && err.code === "invalid_format") {
            this._lastCheck = {
              frame,
              result: { blocked: true, reason: errMsg },
            };
          } else {
            this._lastCheck = null;
          }
          this._showSendError(errMsg);
        } else if (curFrame) {
          this._scheduleFrameCheck();
        }
      } else {
        this._checkSeq++;
        this._lastCheck = null;
      }
      this._showBanner(
        "banner-warning",
        `<span><strong>⚠️ Frame rejected:</strong> ${this._escapeHtml(errMsg)}</span>`,
        8000
      );
    } finally {
      if (configSeq === this._configSeq) {
        this._isSending = false;
        this._syncSendButtonState();
      }
    }
  }

  _updateStats() {
    const root = this.shadowRoot;
    if (!root) return;
    const buf = root.getElementById("stat-buffer");
    const max = root.getElementById("stat-max");
    const rx = root.getElementById("stat-rx");
    const tx = root.getElementById("stat-tx");
    const queue = root.getElementById("stat-queue");
    const gwEl = root.getElementById("stat-gateway");
    const gwWrap = root.getElementById("stat-gateway-wrap");
    const ver = root.getElementById("stat-version");
    if (buf) buf.textContent = this._frames.length;
    if (max) max.textContent = this._maxDisplayFrames;
    if (rx) rx.textContent = this._stats.total_rx;
    if (tx) tx.textContent = this._stats.total_tx;
    const gw = this._gatewayInfo || {};
    if (queue) queue.textContent = gw.queue_depth != null ? gw.queue_depth : 0;
    if (gwEl || gwWrap) {
      const cp = gw.crash_protections;
      const modelCandidates = [cp && cp.model_key, gw.model_key, gw.model]
        .filter((v) => v != null)
        .map((v) => String(v).trim().toUpperCase().replace(/^(?:LEGRAND|BTICINO)\s+/, ""));
      const isModelKnown = Boolean(
        (cp && cp.model_known) ||
        modelCandidates.some((m) => KNOWN_GATEWAY_MODELS.has(m))
      );
      const knownKey =
        (!cp || isModelKnown) &&
        gw.model_key &&
        String(gw.model_key).trim();
      const rawModel = this._formatModelName(
        knownKey ||
        (gw.model && String(gw.model).trim()) ||
        "Unknown"
      );
      const fw = gw.firmware && String(gw.firmware).trim();
      const hasFw = fw && fw.toLowerCase() !== "unknown";
      const gwLabel = hasFw ? `${rawModel} (${fw})` : rawModel;
      let gwTooltip = `Target gateway: ${gwLabel}`;
      if (cp && typeof cp === "object") {
        const blanketCount = Number(cp.blanket_rule_count) || 0;
        const gwRules = Array.isArray(cp.gateway_rules) ? cp.gateway_rules : [];
        const totalGuards = blanketCount + gwRules.length;
        if (gwRules.length > 0) {
          gwTooltip += ` — ${totalGuards} crash guards active (${blanketCount} blanket, ${gwRules.length} ${rawModel}-specific)`;
        } else if (isModelKnown) {
          gwTooltip += ` — ${blanketCount} blanket crash guards active`;
        } else {
          gwTooltip += ` — ${blanketCount} blanket crash guards active (gateway model unknown; model-specific crash frames warn)`;
        }
        if (Array.isArray(cp.delegated_peers) && cp.delegated_peers.length > 0) {
          const peerLabels = cp.delegated_peers
            .map((p) => {
              if (typeof p === "string") return this._formatModelName(p);
              if (p && typeof p === "object") {
                return this._formatModelName(p.model_key || p.model || p.mac || "");
              }
              return "";
            })
            .filter(Boolean);
          if (peerLabels.length > 0) {
            gwTooltip += `; delegated peers: ${peerLabels.join(", ")}`;
          }
        }
      }
      if (gwEl) {
        gwEl.textContent = gwLabel;
        gwEl.title = gwTooltip;
      }
      if (gwWrap) {
        gwWrap.title = gwTooltip;
      }
    }
    if (ver) {
      const intVer = gw.integration_version || CARD_VERSION;
      const owndVer = gw.ownd_version;
      ver.textContent = owndVer && owndVer !== "unknown" ? `v${intVer} (OWNd ${owndVer})` : `v${intVer}`;
    }
  }

  async _copyToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (err) {
        console.warn("MyHOME Bus Monitor: navigator.clipboard.writeText failed, trying fallback", err);
      }
    }
    try {
      const textArea = document.createElement("textarea");
      textArea.value = text;
      textArea.style.position = "fixed";
      textArea.style.left = "-999999px";
      textArea.style.top = "-999999px";
      document.body.appendChild(textArea);
      textArea.focus();
      textArea.select();
      const success = document.execCommand("copy");
      document.body.removeChild(textArea);
      return success;
    } catch (e) {
      console.error("MyHOME Bus Monitor: clipboard copy failed", e);
      return false;
    }
  }

  _scrubSingleExportFrame(token) {
    if (
      EXPORT_AUTH_NEGOTIATION_RE.test(token) ||
      EXPORT_OPEN_AUTH_RE.test(token) ||
      EXPORT_HMAC_PROOF_RE.test(token)
    ) {
      return "*#REDACTED##";
    }

    const mWho5 = EXPORT_WHO5_CODE_PARAM_RE.exec(token);
    if (mWho5) {
      return `*${mWho5[1]}#0${mWho5[2]}`;
    }

    const mNet = EXPORT_WHO13_NET_RE.exec(token);
    if (mNet) {
      const arity = (mNet[4].match(/\*/g) || []).length;
      return `*#13*${mNet[1]}*${mNet[2]}${mNet[3]}${"*0".repeat(arity)}##`;
    }

    const mHost = EXPORT_WHO13_HOSTNAME_RE.exec(token);
    if (mHost) {
      return `*#13*${mHost[1]}*${mHost[2]}27*0##`;
    }

    const mDiagMac = EXPORT_WHO10XX_MAC_RE.exec(token);
    if (mDiagMac) {
      const arity = (mDiagMac[4].match(/\*/g) || []).length;
      return `*#${mDiagMac[1]}*${mDiagMac[2]}*${mDiagMac[3]}12${"*0".repeat(arity)}##`;
    }

    let cur = token;
    let mDevParam;
    while ((mDevParam = EXPORT_WHO10XX_DEVID_PARAM_RE.exec(cur)) !== null) {
      cur = `*${mDevParam[1]}#0${mDevParam[2]}`;
    }

    const mDevDim = EXPORT_WHO10XX_DEVID_DIM_RE.exec(cur);
    if (mDevDim) {
      const arity = (mDevDim[4].match(/\*/g) || []).length;
      return `*#${mDevDim[1]}*${mDevDim[2]}*${mDevDim[3]}13${"*0".repeat(arity)}##`;
    }

    if (cur !== token) {
      return cur;
    }

    const mRds = EXPORT_RDS_TEXT_RE.exec(token);
    if (mRds) {
      return `*#${mRds[1]}*0##`;
    }

    if (!EXPORT_ASCII_BUS_FRAME_RE.test(token)) {
      const mInner = /\s+(\*.+##)$/s.exec(token);
      if (mInner) {
        const sepEnd = mInner.index + mInner[0].length - mInner[1].length;
        const prefixPart = token.slice(0, mInner.index);
        const sepPart = token.slice(mInner.index, sepEnd);
        return (
          prefixPart.replace(EXPORT_TRUNCATED_SENSITIVE_RE, "*#REDACTED##") +
          sepPart +
          this._scrubExportFrame(mInner[1])
        );
      }
    }

    return token;
  }

  _scrubExportFrame(raw) {
    const cleaned = String(raw ?? "").trim();
    if (!cleaned) return "";

    const parts = [];
    let pos = 0;
    for (const match of cleaned.matchAll(EXPORT_FRAME_TOKEN_RE)) {
      if (match.index > pos) {
        parts.push(
          cleaned
            .slice(pos, match.index)
            .replace(EXPORT_TRUNCATED_SENSITIVE_RE, "*#REDACTED##")
        );
      }
      parts.push(this._scrubSingleExportFrame(match[0]));
      pos = match.index + match[0].length;
    }

    if (pos < cleaned.length) {
      parts.push(
        cleaned.slice(pos).replace(EXPORT_TRUNCATED_SENSITIVE_RE, "*#REDACTED##")
      );
    }

    return parts.join("");
  }

  _generateDiagnosticPayload() {
    const haVersion =
      (this._hass && this._hass.config && this._hass.config.version) ||
      (this.hass && this.hass.config && this.hass.config.version) ||
      "Unknown";
    const gw = this._gatewayInfo || {};
    const integrationVersion = gw.integration_version || CARD_VERSION;
    const owndVersion = gw.ownd_version || "Unknown";
    const timestamp = new Date().toISOString();

    const model = gw.model || "Unknown";
    const manufacturer = gw.manufacturer || "BTicino";
    const firmware = gw.firmware || "Unknown";
    const macPrefix =
      gw.mac_prefix ||
      (this._config && this._config.mac ? this._config.mac.substring(0, 8) : "Unknown");

    // The bundle is meant to be pasted into a public issue: name the transport,
    // never the address (LAN IP / port) or the browser.
    const conn =
      gw.connection_type === "serial"
        ? "USB / Serial"
        : gw.connection_type === "tcp" || gw.host
          ? "Ethernet TCP"
          : "Unknown";

    const queuePacing = gw.queue_pacing != null ? `${gw.queue_pacing}s` : "0.0s";
    const workerCount = gw.worker_count != null ? gw.worker_count : 1;
    const queueDepth = gw.queue_depth != null ? gw.queue_depth : 0;
    const isConnected =
      gw.is_connected != null ? (gw.is_connected ? "Connected" : "Disconnected") : "Unknown";

    const totalRx = this._stats && this._stats.total_rx != null ? this._stats.total_rx : 0;
    const totalTx = this._stats && this._stats.total_tx != null ? this._stats.total_tx : 0;
    const captured = this._stats && this._stats.captured != null ? this._stats.captured : this._frames.length;
    const bufferDepth = `${this._frames.length} / ${this._maxDisplayFrames}`;

    const activeFilter = [];
    if (this._filterWho !== "all") activeFilter.push(`WHO=${this._filterWho}`);
    if (this._filterWhere) activeFilter.push(`WHERE=${this._filterWhere}`);
    if (this._filterDir !== "all") activeFilter.push(`DIR=${this._filterDir.toUpperCase()}`);
    const filterDesc = activeFilter.length > 0 ? activeFilter.join(", ") : "None (All frames)";

    const visible = this._visibleFrames();
    const captureKind = this._captureKind();
    const frameLines = visible.map((f) => {
      const timeStr = this._formatFrameTime(f);
      const dir = (f.direction || "rx").toUpperCase();
      return `[${timeStr}] [${dir}] ${this._scrubExportFrame(f.raw || "")}`;
    });

    const framesText =
      frameLines.length > 0
        ? frameLines.join("\n")
        : "(No bus frames recorded in buffer)";

    return `### MyHOME Diagnostic Bundle

**Environment:**
- **Home Assistant Version:** ${haVersion}
- **Integration Version:** ${integrationVersion}
- **OWNd Protocol Engine:** ${owndVersion}
- **Timestamp:** ${timestamp}

**Active Gateway Configuration:**
- **Model:** ${model} (${manufacturer})
- **Firmware:** ${firmware}
- **Connection:** ${conn}
- **MAC Prefix:** ${macPrefix}
- **Queue Pacing:** ${queuePacing}
- **Worker Count:** ${workerCount}
- **Connection Status:** ${isConnected}

**Buffer Telemetry:**
- **Total RX Frames:** ${totalRx}
- **Total TX Frames:** ${totalTx}
- **Total Captured:** ${captured}
- **Buffer Depth:** ${bufferDepth}
- **Capture Kind:** ${captureKind === "sweep" ? "Bus sweep (device inventory)" : "Passive trace"}
- **Gateway Queue Depth:** ${queueDepth}
- **Active Card Filter:** ${filterDesc}

<details><summary>OpenWebNet Bus Trace</summary>

\`\`\`
${framesText}
\`\`\`
</details>`;
  }

  async _handleSweepBus() {
    const generation = this._subscriptionGeneration;
    const btn = this.shadowRoot.getElementById("btn-sweep");
    if (btn) {
      this._buttonText(btn, "sweeping");
      btn.disabled = true;
    }

    const banner = this.shadowRoot.getElementById("feedback-banner");
    if (this._bannerTimeout) {
      clearTimeout(this._bannerTimeout);
      this._bannerTimeout = null;
    }

    if (this._hass) {
      const prevMode = this._captureMode;
      const prevSweepAt = this._lastSweepAt;
      try {
        await this._clearBuffer();
        if (generation !== this._subscriptionGeneration) return;
        if (this._isPaused) this._togglePause();
        this._lastSweepAt = Date.now() / 1000;
        this._setCaptureMode("sweep");
        if (banner) {
          banner.className = "feedback-banner banner-success";
          banner.innerHTML = `
            <span><strong>${this._label("sweepStarted")}</strong> ${this._label("sweepHelp")}</span>
          `;
          banner.style.display = "flex";
          this._bannerTimeout = this._later(() => {
            if (banner) banner.style.display = "none";
          }, 6000);
        }
        const mac = this._config?.mac == null ? "" : String(this._config.mac).trim();
        await this._hass.callService("myhome", "sweep_bus", mac ? { gateway: mac } : {});
        if (generation !== this._subscriptionGeneration) return;
      } catch (err) {
        if (generation !== this._subscriptionGeneration) return;
        if (this._bannerTimeout) {
          clearTimeout(this._bannerTimeout);
          this._bannerTimeout = null;
        }
        this._lastSweepAt = prevSweepAt;
        this._setCaptureMode(prevMode);
        console.error("MyHOME Bus Monitor: Error triggering sweep_bus service", err);
        if (banner) {
          banner.className = "feedback-banner banner-warning";
          banner.innerHTML = `
            <span><strong>${this._label("sweepFailed")}</strong> ${this._escapeHtml(err?.message || String(err))}</span>
          `;
          banner.style.display = "flex";
          this._bannerTimeout = this._later(() => {
            if (banner) banner.style.display = "none";
          }, 6000);
        }
      }
    }

    this._later(() => {
      if (btn) {
        this._buttonText(btn, "sweep");
        btn.disabled = false;
      }
    }, 3000);
  }

  _visibleFrames() {
    // What the user sees: the ring buffer with the active WHO / WHERE / direction filters applied.
    return this._frames.filter((f) => this._matchesFilter(f));
  }

  _captureKind() {
    // The kind is what the user chose: Start Trace / Clear -> "trace", Sweep Bus -> "sweep".
    return this._captureMode === "sweep" ? "sweep" : "trace";
  }

  _captureFilters() {
    return {
      who: this._filterWho === "all" ? null : String(this._filterWho),
      where: this._filterWhere ? this._filterWhere.trim() : null,
      direction: this._filterDir === "all" ? null : this._filterDir,
    };
  }

  _captureFilterSlug() {
    const parts = [];
    if (this._filterWho !== "all") {
      const whoSlug = String(this._filterWho).trim().replace(/[^a-z0-9]+/gi, "").slice(0, 16);
      if (whoSlug) parts.push(`who${whoSlug}`);
    }
    if (this._filterDir !== "all") {
      const dirSlug = String(this._filterDir).trim().replace(/[^a-z0-9]+/gi, "").slice(0, 12).toLowerCase();
      if (dirSlug) parts.push(dirSlug);
    }
    if (this._filterWhere) {
      const whereSlug = this._filterWhere.trim().replace(/[^a-z0-9]+/gi, "").slice(0, 12).toLowerCase();
      if (whereSlug) parts.push(whereSlug);
    }
    return parts.length ? parts.join("-") : "all";
  }

  _refreshExportLabel() {
    const root = this.shadowRoot;
    if (!root) return;
    const kind = this._captureKind();
    const btn = root.getElementById("btn-export");
    this._buttonText(btn, kind === "sweep" ? "exportSweep" : "export");
    const reportBtn = root.getElementById("btn-report");
    this._buttonText(reportBtn, kind === "sweep" ? "reportSweep" : "report");
  }

  async _handleExportTrace() {
    const generation = this._subscriptionGeneration;
    const btn = this.shadowRoot.getElementById("btn-export");
    if (btn) this._buttonText(btn, "exporting");

    const configSeq = this._configSeq;
    if (this._hass) {
      try {
        const infoRes = await this._hass.callWS(
          this._wsPayload("myhome/bus_monitor/info")
        );
        if (generation !== this._subscriptionGeneration) return;
        if (infoRes && configSeq === this._configSeq) {
          if (infoRes.gateway) this._gatewayInfo = infoRes.gateway;
          if (infoRes.stats) {
            this._stats = Object.assign({}, this._stats, infoRes.stats);
          }
          if (infoRes.gateway || infoRes.stats) this._updateStats();
        }
      } catch (err) {
        console.debug("MyHOME Bus Monitor: Falling back to cached gateway telemetry", err);
      }
    }

    if (generation !== this._subscriptionGeneration) return;
    const haVersion =
      (this._hass && this._hass.config && this._hass.config.version) ||
      (this.hass && this.hass.config && this.hass.config.version) ||
      "";
    const integrationVersion = (this._gatewayInfo && this._gatewayInfo.integration_version) || CARD_VERSION;
    const owndVersion = (this._gatewayInfo && this._gatewayInfo.ownd_version) || "Unknown";

    const timestampIso = new Date().toISOString();
    const timestampFile = timestampIso.replace(/[:.]/g, "-").slice(0, 19);

    const frames = this._visibleFrames();
    const kind = this._captureKind();
    const firstTs = frames.length ? frames[0].timestamp : null;
    const lastTs = frames.length ? frames[frames.length - 1].timestamp : null;
    const modelSlug = String((this._gatewayInfo && this._gatewayInfo.model) || "gateway").replace(/[^a-z0-9]+/gi, "");

    const tracePayload = {
      context: (this._gatewayInfo && this._gatewayInfo.context) || "scs",
      capture: {
        kind,
        started_at: kind === "sweep"
          ? (this._lastSweepAt ? new Date(this._lastSweepAt * 1000).toISOString() : null)
          : (this._traceStartedAt ? new Date(this._traceStartedAt * 1000).toISOString() : null),
        filters: this._captureFilters(),
        window: {
          first: firstTs != null ? new Date(firstTs * 1000).toISOString() : null,
          last: lastTs != null ? new Date(lastTs * 1000).toISOString() : null,
          frames: frames.length,
          buffer_frames: this._frames.length,
          buffer_depth: this._maxDisplayFrames,
          // the ring buffer had already wrapped: the true start of a sequence may be missing
          truncated: this._frames.length >= this._maxDisplayFrames,
        },
      },
      environment: {
        home_assistant_version: haVersion,
        integration_version: integrationVersion,
        ownd_version: owndVersion,
        exported_at: timestampIso,
      },
      gateway: {
        model: (this._gatewayInfo && this._gatewayInfo.model) || "Unknown",
        manufacturer: (this._gatewayInfo && this._gatewayInfo.manufacturer) || "BTicino",
        firmware: (this._gatewayInfo && this._gatewayInfo.firmware) || "Unknown",
        mac_prefix: (this._gatewayInfo && this._gatewayInfo.mac_prefix) || "Unknown",
        connection_type: (this._gatewayInfo && this._gatewayInfo.connection_type) || "tcp",
        queue_pacing: (this._gatewayInfo && this._gatewayInfo.queue_pacing) || "standard",
        is_connected: (this._gatewayInfo && this._gatewayInfo.is_connected) !== false,
        // How the model label was established (ssdp / manual / who13) and the
        // WHO=13 evidence behind it - so a trace never hides a mislabelled gateway.
        identification: (this._gatewayInfo && this._gatewayInfo.identification) || null,
      },
      telemetry: {
        total_rx: this._stats.total_rx,
        total_tx: this._stats.total_tx,
        captured_in_buffer: this._frames.length,
        buffer_depth: this._maxDisplayFrames,
        queue_depth: this._stats.queue_depth || 0,
      },
      frames: frames.map((f) => {
        const origRaw = String(f.raw ?? "").trim();
        const scrubbedRaw = this._scrubExportFrame(origRaw);
        const changed = scrubbedRaw !== origRaw;
        const redactedAuth = changed && scrubbedRaw === "*#REDACTED##";
        return {
          timestamp: f.timestamp,
          iso_time: f.iso_time || null,
          direction: f.direction || null,
          raw: scrubbedRaw,
          who: redactedAuth ? null : f.who,
          what: changed ? null : f.what,
          where: changed ? null : f.where,
          dimension: redactedAuth ? null : (f.dimension != null ? f.dimension : null),
          is_ack: redactedAuth ? false : !!f.is_ack,
          is_nack: redactedAuth ? false : !!f.is_nack,
        };
      }),
    };

    const blob = new Blob([JSON.stringify(tracePayload, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const fileName = `myhome_${kind}_${modelSlug}_${this._captureFilterSlug()}_${timestampFile}.json`;
    a.href = url;
    a.download = fileName;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);

    const banner = this.shadowRoot.getElementById("feedback-banner");
    if (this._bannerTimeout) {
      clearTimeout(this._bannerTimeout);
      this._bannerTimeout = null;
    }

    if (banner) {
      banner.className = "feedback-banner banner-success";
      banner.innerHTML = `
        <div style="display: flex; flex-direction: column; gap: 4px;">
          <span><strong>${this._label("exportedTrace")}</strong> <code>${this._escapeHtml(fileName)}</code></span>
          <span style="font-size: 0.75rem; opacity: 0.9;">${this._label("attachHelp")}</span>
        </div>
        <a href="https://github.com/orgs/OpenWebNet-HA/discussions/291" target="_blank" rel="noopener noreferrer" class="banner-link">${this._label("openDiscussion")}</a>
      `;
      banner.style.display = "flex";
      this._bannerTimeout = this._later(() => {
        if (banner) banner.style.display = "none";
      }, 9000);
    }

    if (btn) {
      this._buttonText(btn, "exported");
      this._later(() => {
        this._refreshExportLabel();
      }, 3000);
    }
  }

  async _handleReportIssue() {
    const generation = this._subscriptionGeneration;
    const btn = this.shadowRoot.getElementById("btn-report");
    if (btn) this._buttonText(btn, "generating");

    // Try fetching the freshest gateway & buffer telemetry from backend
    const reportConfigSeq = this._configSeq;
    if (this._hass) {
      try {
        const infoRes = await this._hass.callWS(
          this._wsPayload("myhome/bus_monitor/info")
        );
        if (generation !== this._subscriptionGeneration) return;
        if (infoRes && reportConfigSeq === this._configSeq) {
          if (infoRes.gateway) this._gatewayInfo = infoRes.gateway;
          if (infoRes.stats) {
            this._stats = Object.assign({}, this._stats, infoRes.stats);
          }
          if (infoRes.gateway || infoRes.stats) this._updateStats();
        }
      } catch (err) {
        // Continue with available state if backend call fails
        console.debug("MyHOME Bus Monitor: Falling back to cached gateway telemetry", err);
      }
    }

    if (generation !== this._subscriptionGeneration) return;
    const payload = this._generateDiagnosticPayload();
    const copied = await this._copyToClipboard(payload);
    if (generation !== this._subscriptionGeneration) return;

    const haVersion =
      (this._hass && this._hass.config && this._hass.config.version) ||
      (this.hass && this.hass.config && this.hass.config.version) ||
      "";
    const integrationVersion = (this._gatewayInfo && this._gatewayInfo.integration_version) || CARD_VERSION;
    const owndVersion = (this._gatewayInfo && this._gatewayInfo.ownd_version) || "Unknown";

    const issueUrl = `https://github.com/OpenWebNet-HA/MyHOME/issues/new?template=bug_report.yml&ha_version=${encodeURIComponent(haVersion)}&integration_version=${encodeURIComponent(integrationVersion)}&ownd_version=${encodeURIComponent(owndVersion)}`;

    const banner = this.shadowRoot.getElementById("feedback-banner");
    if (this._bannerTimeout) {
      clearTimeout(this._bannerTimeout);
      this._bannerTimeout = null;
    }

    if (banner) {
      if (copied) {
        banner.className = "feedback-banner banner-success";
        banner.innerHTML = `
          <div style="display: flex; flex-direction: column; gap: 4px;">
            <span><strong>${this._label("copied")}</strong> ${this._label("openingIssue")}</span>
            <span style="font-size: 0.75rem; opacity: 0.9;">${this._label("pasteHelp")}</span>
            <span style="font-size: 0.72rem; opacity: 0.85;">${this._label("logHelp")}</span>
          </div>
          <a href="${this._escapeHtml(issueUrl)}" target="_blank" rel="noopener noreferrer" class="banner-link">${this._label("openIssue")}</a>
        `;
      } else {
        banner.className = "feedback-banner banner-warning";
        banner.innerHTML = `
          <div style="display: flex; flex-direction: column; gap: 4px;">
            <span><strong>${this._label("clipboardFailed")}</strong> ${this._label("consolePayload")}</span>
            <span style="font-size: 0.75rem; opacity: 0.9;">${this._label("consoleHelp")}</span>
          </div>
          <a href="${this._escapeHtml(issueUrl)}" target="_blank" rel="noopener noreferrer" class="banner-link">${this._label("openIssue")}</a>
        `;
        console.log("MyHOME Diagnostic Payload:\n", payload);
      }
      banner.style.display = "flex";
      this._bannerTimeout = this._later(() => {
        if (banner) banner.style.display = "none";
      }, 9000);
    }

    if (btn) {
      this._buttonText(btn, copied ? "copiedOpened" : "checkConsole");
      this._later(() => {
        this._refreshExportLabel();
      }, 3000);
    }

    // Automatically open GitHub issue form in a new tab
    try {
      window.open(issueUrl, "_blank", "noopener,noreferrer");
    } catch (e) {
      console.warn("MyHOME Bus Monitor: window.open blocked by browser", e);
    }
  }

  _updateFrameList() {
    const container = this.shadowRoot.getElementById("stream");
    if (!container) return;
    const matching = this._frames.filter((f) => this._matchesFilter(f));
    if (matching.length === 0) {
      this._updatePlaceholder(this._frames.length > 0);
      return;
    }
    container.innerHTML = "";
    for (const frame of matching) {
      container.appendChild(this._createFrameNode(frame));
    }
    container.scrollTop = container.scrollHeight;
  }

  _appendFrameElement(frame) {
    if (!this._matchesFilter(frame)) return;
    const container = this.shadowRoot.getElementById("stream");
    if (!container) return;
    const placeholder = container.querySelector(".placeholder-msg");
    if (placeholder) {
      container.innerHTML = "";
    }
    container.appendChild(this._createFrameNode(frame));
    while (container.children.length > this._maxDisplayFrames) {
      container.removeChild(container.firstElementChild);
    }
    container.scrollTop = container.scrollHeight;
  }

  _escapeHtml(text) {
    return String(text ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  _createFrameNode(frame) {
    const div = document.createElement("div");
    div.className = "frame-line";

    const timeStr = this._formatFrameTime(frame);
    const dirClass = frame.direction === "rx" ? "dir-rx" : "dir-tx";
    const dirLabel = frame.direction ? String(frame.direction).toUpperCase() : "RX";
    const whoClass = this._getWhoClass(frame.who);
    const whoLabel = this._formatWho(frame.who);
    const whoCustomStyle = this._getWhoBadgeStyle(frame.who);

    let rawClass = "col-raw";
    if (frame.is_ack) rawClass += " raw-ack";
    if (frame.is_nack) rawClass += " raw-nack";

    div.innerHTML = `
      <span class="col-time">${this._escapeHtml(timeStr)}</span>
      <span class="col-dir ${dirClass}">${this._escapeHtml(dirLabel)}</span>
      <span class="col-who ${whoClass}" ${whoCustomStyle}>${this._escapeHtml(whoLabel)}</span>
      <span class="${rawClass}">${this._escapeHtml(frame.raw)}</span>
    `;
    return div;
  }

}
