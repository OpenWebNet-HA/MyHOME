/** Native bus section. The shell owns navigation; this module owns its view/stream. */
const viewUrl = new URL("panel-bus-monitor-view.js", import.meta.url);
viewUrl.search = new URL(import.meta.url).search;

function renderEmpty(container, message) {
  const box = document.createElement("div");
  box.className = "empty";
  const heading = document.createElement("h2");
  heading.textContent = String(message ?? "");
  const note = document.createElement("p");
  note.className = "muted";
  box.append(heading, note);
  container.replaceChildren(box);
}

export class BusMonitorSection {
  constructor(loadView = () => import(viewUrl.href)) {
    this._loadView = loadView;
    this._generation = 0;
    this.view = null;
    this._key = null;
    this._container = null;
    this._loading = false;
  }

  set hass(value) {
    this._hass = value;
    if (this.view) this.view.hass = value;
  }

  hasView() {
    return Boolean(this.view?.isConnected);
  }

  reconnect() {
    return Boolean(this.view?.isConnected && this.view.reconnect?.());
  }

  setVisible(container, visible) {
    const target = container || this._container;
    if (target) target.hidden = !visible;
    if (visible) this.view?.scrollToLatest?.();
  }

  clear() {
    this._generation++;
    this._loading = false;
    this.view?.remove();
    this.view = null;
    this._key = null;
    this._container = null;
  }

  async render({ container, entry, t }) {
    const previousContainer = this._container;
    this._container = container;
    const key = JSON.stringify([entry?.entry_id, entry?.mac, entry?.monitor_available]);
    if (key === this._key) {
      if (this.view && container.contains(this.view)) {
        this.view.setHeading(`${t("bus")} · ${entry.title}`);
        this.view.scrollToLatest?.();
        return;
      }
      if (!this.view && (!entry?.monitor_available || !entry?.mac?.trim())) {
        renderEmpty(container, t(entry ? "monitorOffline" : "monitorSelect"));
        return;
      }
      if (this._loading && previousContainer === container) return;
    }
    this.clear();
    this._container = container;
    this._key = key;
    if (!entry?.monitor_available || !entry?.mac?.trim()) {
      renderEmpty(container, t(entry ? "monitorOffline" : "monitorSelect"));
      return;
    }
    const generation = this._generation;
    this._loading = true;
    try {
      renderEmpty(container, t("monitorLoading"));
      const { BusMonitorView } = await this._loadView();
      if (generation !== this._generation || !container.isConnected) return;
      if (!customElements.get("myhome-panel-bus-monitor")) {
        customElements.define("myhome-panel-bus-monitor", class extends BusMonitorView {});
      }
      const view = document.createElement("myhome-panel-bus-monitor");
      view.configure({ mac: entry.mac, title: `${t("bus")} · ${entry.title}`, max_frames: 500 });
      container.replaceChildren(view);
      this.view = view;
      view.hass = this._hass;
    } catch {
      if (generation === this._generation) {
        this.view?.remove();
        this.view = null;
        this._key = null;
        if (container.isConnected) renderEmpty(container, t("monitorError"));
      }
    } finally {
      if (generation === this._generation) {
        this._loading = false;
        if (!this.view && !container.isConnected) this._key = null;
      }
    }
  }
}
