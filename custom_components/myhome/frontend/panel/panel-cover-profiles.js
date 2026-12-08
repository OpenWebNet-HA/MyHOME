/** Single-cover profile editor. Navigation/connection changes invalidate all UI work. */
const url = new URL("panel-dom.js", import.meta.url);
url.search = new URL(import.meta.url).search;
const { escapeHtml: esc, decimal, normalizeLocale } = await import(url.href);
const geometryUrl = new URL("panel-cover-geometry.js", import.meta.url); geometryUrl.search = url.search;
const geometry = await import(geometryUrl.href);
const presentationUrl = new URL("panel-profile-presentation.js", import.meta.url); presentationUrl.search = url.search;
const { duration, savedEvidence, usageLabel } = await import(presentationUrl.href);

const calibrationUrl = new URL("panel-cover-calibration.js", import.meta.url);
calibrationUrl.search = url.search;
const { CoverCalibration } = await import(calibrationUrl.href);

export class CoverProfileEditor {
  constructor() { this._generation = 0; this._calibration = new CoverCalibration(); }

  close() {
    this._calibration.close();
    this._generation++;
    Promise.resolve(this._unsubscribe?.()).catch(() => {});
    this._unsubscribe = null;
    clearInterval(this._fallback);
    document.removeEventListener("visibilitychange", this._visibility);
    this.dialog?.close();
    this.dialog?.remove();
    this.dialog = null;
  }

  async open({ host, hass, entity, t, onSaved, onWizard }) {
    this.close();
    const generation = this._generation;
    this._context = { host, hass, entity, t, onSaved, onWizard, generation };
    this._editorMode = null;
    this._lastEditorMode = null;
    const address = entity.address;
    const addressLabel = address ? [
      `${t("address")}: ${address.raw ?? t("addressUnknown")}`,
      ...(address.a != null && address.pl != null ? [`A: ${address.a}`, `PL: ${address.pl}`] : []),
      ...(address.interface != null ? [`${t("busInterface")}: ${address.interface}`] : []),
    ].join(" · ") : "";
    this._unavailable = !hass.states?.[entity.entity_id] || ["unknown", "unavailable"].includes(hass.states[entity.entity_id].state);
    this._data = null;
    this._preview = null;
    this._noticedRevision = -1;
    this._stale = this._calibrating = this._syncFailed = false;
    host.innerHTML = `<dialog class="cover-profile-dialog" aria-labelledby="profile-title">
      <header class="dialog-head"><div class="dialog-icon" aria-hidden="true"><ha-icon icon="mdi:window-shutter-settings"></ha-icon></div>
        <div class="dialog-head-text"><h2 id="profile-title">${esc(t("coverProfiles"))}</h2>
        <p class="muted">${esc(entity.name || entity.original_name || hass.states?.[entity.entity_id]?.attributes?.friendly_name || entity.entity_id)}</p>
        ${addressLabel ? `<p class="muted profile-dialog-address">${esc(addressLabel)} · WHO 2</p>` : ""}</div>
        <button type="button" id="profile-export" class="icon-button" title="${esc(t("profileExport"))}" aria-label="${esc(t("profileExport"))}" aria-describedby="profile-export-help"><ha-icon icon="mdi:download-outline" aria-hidden="true"></ha-icon></button>
        <button type="button" class="help" data-help="profile-scope-help" aria-expanded="false" aria-controls="profile-scope-help" title="${esc(t("help"))}" aria-label="${esc(t("help"))}">?</button></header>
      <p id="profile-scope-help" class="help-text muted" hidden>${esc(t("profileScope"))}</p>
      <p id="profile-export-help" hidden>${esc(t("profileExportHelp"))}</p>
      <div id="profile-body"><p class="muted" role="status">${esc(t("loading"))}</p></div>
      <footer class="dialog-foot">
        <p id="profile-export-status" role="status" class="muted"></p>
        <button type="button" id="profile-close">${esc(t("close"))}</button>
      </footer>
    </dialog>`;
    this.dialog = host.querySelector("dialog");
    this.dialog.addEventListener("click", (event) => {
      const trigger = event.target.closest("[data-help]");
      if (!trigger) return;
      event.preventDefault();
      const text = this.dialog.querySelector(`#${trigger.dataset.help}`);
      if (!text) return;
      text.hidden = !text.hidden;
      trigger.setAttribute("aria-expanded", String(!text.hidden));
      const details = trigger.closest("details");
      if (details && !text.hidden) details.open = true;
    });
    host.querySelector("#profile-close").onclick = () => this.close();
    host.querySelector("#profile-export").onclick = () => this._export();
    this.dialog.oncancel = (event) => { event.preventDefault(); this.close(); };
    this.dialog.showModal();
    this._visibility = () => { if (!document.hidden) this._refresh(true); };
    document.addEventListener("visibilitychange", this._visibility);
    try {
      // Subscribe first: an edit between subscription and read cannot be missed.
      try {
        const unsubscribe = await hass.connection.subscribeMessage((event) => {
          if (!this._current(generation) || event.entry_id !== entity.entry_id) return;
          if (event.kind === "removed") { this.close(); return; }
          if (!Number.isInteger(event.revision) || event.revision < 0) return;
          this._noticedRevision = Math.max(this._noticedRevision, event.revision);
          this._refresh();
        }, { type: "myhome/cover_profiles/subscribe", entry_id: entity.entry_id });
        if (!this._current(generation)) { await unsubscribe(); return; }
        this._unsubscribe = unsubscribe;
      } catch {
        if (!this._current(generation)) return;
        this._syncFailed = true;
        this._fallback = setInterval(() => { if (!document.hidden) this._refresh(true); }, 15000);
      }
      const data = await hass.callWS({ type: "myhome/cover_profiles/read", entry_id: entity.entry_id, entity_id: entity.entity_id });
      if (!this._current(generation)) return;
      this._data = data;
      this._render();
      this._refresh();
    } catch (error) {
      if (this._current(generation)) host.querySelector("#profile-body").textContent = this._error(error);
    }
  }

  updateState(hass) {
    if (!this.dialog) return;
    const state = hass?.states?.[this._context?.entity.entity_id];
    const unavailable = !state || ["unknown", "unavailable"].includes(state.state);
    if (unavailable !== this._unavailable) { this._unavailable = unavailable; this._refresh(true); }
    const attrs = state?.attributes;
    if (!attrs) return;
    for (const direction of ["opening", "closing"]) {
      const effective = this.dialog.querySelector(`#profile-effective-${direction}`);
      const value = attrs[`${direction}_time`] ?? attrs.travel_time;
      if (effective && value != null) effective.textContent = duration(value, hass.language);
    }
    const pending = this.dialog.querySelector("#profile-pending");
    if (this._data?.effective?.slat_time_s && (attrs.current_position != null) !== this._data.position_known) this._refresh(true);
    if (pending && typeof attrs.cover_profile_pending === "boolean") pending.hidden = !attrs.cover_profile_pending;
    if (typeof attrs.cover_profile_pending === "boolean" && attrs.cover_profile_pending !== this._data?.pending) this._refresh(true);
  }

  _current(generation) { return generation === this._generation && this.dialog?.isConnected; }

  _draft() {
    const form = this.dialog?.querySelector("#profile-form");
    return form ? JSON.stringify([...["profile", "profile_name", "opening_time", "closing_time", "override_opening", "override_closing"]
      .map((name) => form.elements[name].value), form.elements.travel_cm?.value, form.elements.reference_travel_cm?.value, form.elements.motion_model?.value,
      ...geometry.geometryKeys.map((key) => form.elements[key]?.value),
      !form.querySelector("#profile-delete-confirmation").hidden,
      ...["opening", "closing"].map((direction) => form.elements[`use_${direction}`].checked),
      form.querySelector("#cal-mode").value, form.querySelector("#cal-direction").value, form.querySelector("#cal-no-slats").checked,
      Boolean(this._preview)]) : null;
  }

  _markStale(message = this._context.t("profileChanged")) {
    this._stale = true;
    this._preview = null;
    this.dialog.querySelector("#profile-impact").hidden = true;
    const error = this.dialog.querySelector("#profile-error");
    error.textContent = message;
    error.hidden = false;
    this.dialog.querySelector("#profile-reload").hidden = false;
    for (const button of this.dialog.querySelectorAll("[data-profile-action], #profile-delete, #profile-calibrate, #profile-calibrate-batch")) button.disabled = true;
  }

  async _refresh(force = false) {
    const { generation, hass, entity } = this._context;
    if (!this._current(generation) || !this._data || this._calibrating || this._stale
        || this._saving === generation || this._refreshing === generation
        || (!force && this._noticedRevision <= this._data.revision)) return;
    let failed = false;
    this._refreshing = generation;
    try {
      const data = await hass.callWS({ type: "myhome/cover_profiles/read", entry_id: entity.entry_id, entity_id: entity.entity_id });
      if (!this._current(generation) || this._calibrating || this._saving === generation) return;
      if (data.revision < this._data.revision) return;
      const availabilityChanged = data.writable !== this._data.writable || (data.reason ?? null) !== (this._data.reason ?? null);
      if (data.revision === this._data.revision && !availabilityChanged) {
        for (const key of ["calibration", "effective", "effective_opening_time", "effective_closing_time", "effective_travel_time", "pending", "model", "position_known"]) this._data[key] = data[key];
        this._renderRecovery();
        return;
      }
      if (this._draft() !== this._baseline) {
        this._markStale(availabilityChanged ? this._context.t("profileAvailabilityChanged") : undefined);
        return;
      }
      this._data = data;
      this._render();
    } catch (error) {
      failed = true;
      if (!this._current(generation) || this._calibrating) return;
      const box = this.dialog.querySelector("#profile-error");
      box.textContent = this._error(error);
      box.hidden = false;
      this.dialog.querySelector("#profile-reload").hidden = false;
    } finally {
      if (this._current(generation)) {
        this._refreshing = null;
        if (!failed && this._noticedRevision > this._data.revision) this._refresh();
      }
    }
  }
  _error(error) {
    const { t } = this._context;
    const key = `profileError_${error.code}`;
    return t(key) === key ? t("profileError") : t(key);
  }

  _renderRecovery() {
    const { t } = this._context, data = this._data, session = data.calibration;
    const scaling = this.dialog.querySelector("#profile-scaling-status");
    const motionStatus = this.dialog.querySelector("#profile-motion-status");
    if (motionStatus) motionStatus.innerHTML = geometry.geometrySummary(data.effective, t, data.position_known, this._context.hass.language);
    if (scaling) scaling.textContent = ["opening", "closing"].map((direction) => `${t(direction === "opening" ? "calStepOpening" : "calStepClosing")}: ${t(data.effective?.[direction]?.origin === "override" ? "profilePersonalValue" : data.effective?.[direction]?.scaled ? "profileScaled" : "profileNotScaled")}`).join(" · ");
    for (const direction of ["opening", "closing"]) this.dialog.querySelector(`#profile-effective-${direction}`).textContent = duration(data[`effective_${direction}_time`] ?? data.effective_travel_time, this._context.hass.language);
    this.dialog.querySelector("#profile-pending").hidden = !data.pending;
    const box = this.dialog.querySelector("#cal-recovery");
    box.hidden = !session;
    const guided = session?.owner_present ?? session?.attached;
    box.querySelector("p").textContent = session ? `${session.entity_id} · ${t(session.waiting_for_stop ? "calWaitingForStop" : session.phase === "paused" ? "calPausedBadge" : guided ? "calAttachedElsewhere" : "calDetached")}` : "";
    const resume = box.querySelector("#cal-resume");
    // A session that reports its owner's presence can always be opened, present owner or not:
    // the owner's own tab gets its view back at once, any other tab reads it with Stop available.
    resume.hidden = !session || session.waiting_for_stop || session.recoverable === false
      || (session.owner_present === undefined && !!session.attached);
    resume.onclick = () => {
      this._calibrating = true;
      const context = this._context;
      this._calibration.open({ ...context, resume: this._data.calibration,
        host: this.dialog.querySelector("#profile-body"),
        onCancel: () => this.open(context), onSaved: () => { context.onSaved(t("saved")); this.open(context); } });
    };
    box.querySelector("#cal-refresh").onclick = () => this._refresh(true);
    // Home Assistant refuses these writes (calibration_busy) while a session is active or its Stop is pending: say so instead.
    // An interrupted session still listed for "Open session" no longer holds them.
    const busy = !!session && (!["interrupted", "cancelled", "saved"].includes(session.phase) || !!session.waiting_for_stop);
    const form = this.dialog.querySelector("#profile-form");
    for (const control of form.querySelectorAll('[name="travel_cm"], [data-profile-action="travel"], [data-profile-action="overrides"], [name^="use_"]')) control.disabled = !data.writable || busy;
    for (const direction of ["opening", "closing"]) form.elements[`override_${direction}`].disabled = !data.writable || busy || !form.elements[`use_${direction}`].checked;
    for (const line of form.querySelectorAll("[data-profile-busy]")) line.hidden = !busy;
    for (const id of ["profile-calibrate", "profile-calibrate-batch", "profile-wizard"]) {
      const button = this.dialog.querySelector(`#${id}`);
      if (button) button.disabled = !!session || !data.writable || this._stale;
    }
    const unlinkButton = this.dialog.querySelector("#profile-unlink");
    if (unlinkButton) unlinkButton.disabled = busy || this._stale;
  }

  async _selectBatch() {
    if (this._calibrating || this._saving === this._generation || this._stale) return;
    if (!this._requireSavedTravel()) return;
    this._calibrating = true;
    const context = this._context;
    const { hass, entity, t, generation } = context;
    const host = this.dialog.querySelector("#profile-body");
    host.innerHTML = `<h3>${esc(t("calBatchTitle"))}</h3><p>${esc(t("calBatchSelectHelp"))}</p>
      <p id="batch-error" role="alert"></p><div id="batch-selection">${esc(t("loading"))}</div>
      <div class="actions"><button type="button" id="batch-continue" disabled>${esc(t("calBatchContinue"))}</button>
      <button type="button" id="batch-back">${esc(t("cancel"))}</button></div>`;
    host.querySelector("#batch-back").onclick = () => this.open(context);
    try {
      const data = await hass.callWS({ type: "myhome/cover_calibration/targets", entry_id: entity.entry_id });
      if (!this._current(generation)) return;
      const list = host.querySelector("#batch-selection");
      list.innerHTML = data.targets.map((item) => `<label class="batch-target"><input type="checkbox" value="${esc(item.entity_id)}" ${item.reason ? "disabled" : ""}>
        <span>${esc(item.name)}<small class="muted">${esc(item.entity_id)}${item.reason ? ` · ${esc(t(`profileError_${item.reason}`))}` : ""}</small></span></label>`).join("") || esc(t("calBatchEmpty"));
      const selected = () => [...list.querySelectorAll("input:checked:not(:disabled)")].map((input) => input.value);
      const next = host.querySelector("#batch-continue");
      list.onchange = () => {
        const count = selected().length;
        next.disabled = count === 0 || count > data.max_batch;
        host.querySelector("#batch-error").textContent = count > data.max_batch ? `${t("calBatchLimit")}: ${data.max_batch}` : "";
      };
      next.onclick = () => {
        const ids = selected();
        if (next.disabled || !ids.length || ids.length > data.max_batch) return;
        next.disabled = true;
        this._calibration.open({ ...context, host, mode: "automatic", entity_ids: ids, revision: data.revision,
          onCancel: () => this.open(context), onSaved: () => { context.onSaved(t("saved")); this.open(context); } });
      };
    } catch (error) {
      if (this._current(generation)) {
        host.querySelector("#batch-selection").textContent = "";
        host.querySelector("#batch-error").textContent = this._error(error);
      }
    }
  }

  async _export() {
    const { hass, entity, generation, t } = this._context;
    if (this._exporting === generation) return;
    this._exporting = generation;
    const button = this.dialog.querySelector("#profile-export");
    const status = this.dialog.querySelector("#profile-export-status");
    button.disabled = true;
    status.textContent = t("profileExporting");
    try {
      const data = await hass.callWS({ type: "myhome/cover_profiles/export", entry_id: entity.entry_id });
      if (!this._current(generation)) return;
      const blob = new Blob([JSON.stringify(data, null, 2) + "\n"], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      try {
        link.href = url;
        link.download = `myhome-calibration-${entity.entry_id.replace(/[^a-zA-Z0-9_-]/g, "_")}-r${data.revision}.json`;
        document.body.append(link);
        link.click();
      } finally {
        link.remove();
        // Allow browsers to start the download before releasing its object URL.
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
      status.textContent = t("profileExported");
    } catch {
      if (this._current(generation)) status.textContent = t("profileExportError");
    } finally {
      if (this._exporting === generation) this._exporting = null;
      if (this._current(generation)) button.disabled = false;
    }
  }

  _renderProvenance(profile) {
    const { t, hass } = this._context;
    const host = this.dialog.querySelector("#profile-provenance");
    const dateText = (value) => {
      if (!value || Number.isNaN(new Date(value).getTime())) return t("profileDateUnknown");
      try { return new Intl.DateTimeFormat(normalizeLocale(hass.language), { dateStyle: "medium", timeStyle: "short" }).format(new Date(value)); }
      catch { return new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "short" }).format(new Date(value)); }
    };
    const icons = { manual: "mdi:pencil-outline", guided: "mdi:timer-outline", automatic: "mdi:robot-outline", unknown: "mdi:help-circle-outline", configured: "mdi:file-code-outline" };
    const wasOpen = host.querySelector("#profile-provenance-help")?.hidden === false;
    host.innerHTML = `<div class="profile-origin-head"><span class="muted">${esc(t("profileProvenance"))}</span>
      <button type="button" class="help" data-help="profile-provenance-help" aria-expanded="${wasOpen}" aria-controls="profile-provenance-help" title="${esc(t("help"))}" aria-label="${esc(t("help"))}">?</button></div>
      <p id="profile-provenance-help" class="help-text muted" ${wasOpen ? "" : "hidden"}>${esc(t("profileProvenanceHelp"))}</p>
      <div class="profile-origin-grid">${["opening", "closing"].map((direction) => {
      const meta = profile?.provenance?.[direction];
      const source = profile ? (["manual", "guided", "automatic"].includes(meta?.source) ? meta.source : "unknown") : "configured";
      const parts = [
        `<span class="profile-origin-source">${esc(t(`profileSource_${source}`))}</span>`,
        meta?.inherited ? `<span>${esc(t("profileEvidenceInherited"))}</span>` : "",
        meta?.origin_entity_id || meta?.inherited ? `<span>${esc(t("profileOriginCover"))}: ${esc(meta.origin_name || meta.origin_entity_id || t("profileMissingCover"))}</span>` : "",
        ["manual", "guided", "automatic"].includes(source) ? `<span>${esc(t(source !== "manual" ? "profileMeasuredAt" : "profileModifiedAt"))}: ${esc(dateText(meta.recorded_at))}</span>` : "",
      ].filter(Boolean);
      return `<p class="profile-origin" data-origin-direction="${direction}"><ha-icon icon="${icons[source]}" aria-hidden="true"></ha-icon><span class="profile-origin-text">${parts.join("")}</span></p>`;
    }).join("")}</div>`;
  }

  _requireSavedTravel() {
    const field = this.dialog.querySelector('[name="travel_cm"]');
    if (!field || (field.value === "" ? null : Number(field.value)) === (this._data.travel_cm ?? null)) return true;
    const box = this.dialog.querySelector("#profile-error");
    box.textContent = this._context.t("profileSaveTravelFirst"); box.hidden = false;
    field.closest("details").open = true;
    this._sections.add("calibration");
    field.focus();
    return false;
  }

  _render() {
    const { host, t } = this._context;
    const data = this._data;
    this._preview = null;
    const assigned = data.profiles.find((profile) => profile.id === data.assigned_profile_id);
    const disabled = data.writable ? "" : "disabled";
    const canUnlinkOnly = !data.writable && data.reason !== "advanced_cover" && Boolean(data.assigned_profile_id);
    this._sections ??= new Set();
    const open = (name) => this._sections.has(name) ? "open" : "";
    const chevron = `<ha-icon class="section-chevron" icon="mdi:chevron-down" aria-hidden="true"></ha-icon>`;
    host.querySelector("#profile-body").innerHTML = `
      ${this._syncFailed ? `<p class="notice">${esc(t("profileSyncFallback"))}</p>` : ""}
      <form id="profile-form">
      <section class="profile-summary" aria-label="${esc(t("profileSectionStatus"))}">
        <div class="profile-summary-heading"><div class="profile-assigned"><span class="muted">${esc(t("profileAssigned"))}</span><strong>${esc(assigned?.name || t("profileDefault"))}</strong></div>
          ${assigned ? `<span class="count"><ha-icon icon="mdi:link-variant" aria-hidden="true"></ha-icon>${esc(usageLabel(assigned.uses ?? assigned.assigned_to?.length ?? 0, t))}</span>` : ""}</div>
        <div class="profile-stats">
          <div class="profile-stat"><ha-icon icon="mdi:arrow-up-bold-outline" aria-hidden="true"></ha-icon><span class="muted">${esc(t("profileEffectiveOpening"))}</span>
            <span class="profile-stat-value"><span id="profile-effective-opening">${esc(duration(data.effective_opening_time ?? data.effective_travel_time, this._context.hass.language))}</span><small>s</small></span></div>
          <div class="profile-stat"><ha-icon icon="mdi:arrow-down-bold-outline" aria-hidden="true"></ha-icon><span class="muted">${esc(t("profileEffectiveClosing"))}</span>
            <span class="profile-stat-value"><span id="profile-effective-closing">${esc(duration(data.effective_closing_time ?? data.effective_travel_time, this._context.hass.language))}</span><small>s</small></span></div>
        </div>
        <p id="profile-pending" class="profile-pending" role="status" ${data.pending ? "" : "hidden"}>${esc(t("profilePending"))}</p>
        <div class="actions profile-summary-actions">
          <button type="button" id="profile-change-open" aria-expanded="${this._sections.has("assign")}" aria-controls="profile-choice" ${disabled}>${esc(t("profileChange"))}</button>
          <button type="button" id="profile-edit-open" class="ghost" ${!assigned || !data.writable ? "disabled" : ""}>${esc(t("profileEditAssigned"))}</button>
        </div>
        <section id="profile-choice" class="profile-choice" data-section="assign" aria-label="${esc(t("profileChange"))}" ${this._sections.has("assign") ? "" : "hidden"}>
          <div class="profile-assign-row">
            <label>${esc(t("profileChoose"))}<select name="profile" ${disabled}>
              <option value="">${esc(t("profileDefault"))}</option>
              ${data.profiles.map((profile) => `<option value="${esc(profile.id)}">${esc(profile.name)} · ${esc(duration(profile.opening_time ?? profile.travel_time, this._context.hass.language))} / ${esc(duration(profile.closing_time ?? profile.travel_time, this._context.hass.language))} s</option>`).join("")}
            </select></label>
            <button type="button" class="primary" data-profile-action="assign" ${disabled}>${esc(t("profileAssign"))}</button>
          </div>
          <button type="button" id="profile-new-open" class="ghost">${esc(t("profileNewManual"))}</button>
        </section>
        <details class="profile-meta"><summary>${esc(t("profileDetails"))}</summary>
          <div class="profile-summary-evidence"><span class="muted">${esc(t("profileAssignedEvidence"))}</span>${savedEvidence(assigned, t, this._context.hass.language)}</div>

        ${data.height_scaling ? `<p class="muted" id="profile-scaling-status">${["opening", "closing"].map((direction) => `${esc(t(direction === "opening" ? "calStepOpening" : "calStepClosing"))}: ${esc(t(data.effective?.[direction]?.origin === "override" ? "profilePersonalValue" : data.effective?.[direction]?.scaled ? "profileScaled" : "profileNotScaled"))}`).join(" · ")}</p>` : ""}
        <p class="muted" id="profile-motion-status">${geometry.geometrySummary(data.effective, t, data.position_known, this._context.hass.language)}</p>
        </details>
      </section>
      ${!data.writable ? `<p class="notice">${esc(t(`profileError_${data.reason}`))}</p>` : ""}
      <p class="muted" id="profile-override-status" ${Object.values(data.configured || {}).some((item) => item.origin === "override") ? "" : "hidden"}>${esc(t("profileOverridesActive"))}</p>
        <details data-cover-home class="profile-details" data-section="calibration" ${open("calibration")}>
          <summary><span class="profile-details-title">${esc(t("profileSectionCalibrate"))}</span><span class="profile-details-hint" id="cal-hint"></span>${chevron}</summary>
          <div class="profile-details-body">
          ${data.height_scaling ? `<label>${esc(t("profileCoverTravel"))}<span class="input-suffix"><input name="travel_cm" type="number" min="0.1" max="10000" step="any" inputmode="decimal" value="${esc(data.travel_cm ?? "")}" aria-describedby="profile-travel-help" ${disabled}><span>cm</span></span></label>
            <p class="muted">${esc(t("profileTravelPrerequisite"))}</p>
            <button type="button" data-profile-action="travel" ${disabled}>${esc(t("profileSaveTravel"))}</button>
            <p class="notice" data-profile-busy hidden>${esc(t("profileMeasurementBusy"))}</p>` : ""}
            <div id="cal-recovery" class="notice" hidden><p></p>
              <button type="button" id="cal-resume">${esc(t("calOpenSession"))}</button>
              <button type="button" id="cal-refresh">${esc(t("calRefresh"))}</button>
            </div>
            <div class="profile-times">
              <label>${esc(t("calMode"))}<select id="cal-mode" ${disabled}><option value="guided">${esc(t("calGuided"))}</option><option value="automatic">${esc(t("calAutomatic"))}</option><option value="geometry">${esc(t("calGeometry"))}</option></select></label>
              <label>${esc(t("calScope"))}<select id="cal-direction" aria-describedby="cal-scope-help" ${disabled}><option value="">${esc(t("calBothDirections"))}</option><option value="opening">${esc(t("calOnlyOpening"))}</option><option value="closing">${esc(t("calOnlyClosing"))}</option></select></label>
            </div>
            <label class="profile-override-toggle" id="cal-slats-field" hidden><input type="checkbox" id="cal-no-slats" aria-describedby="cal-no-slats-help" ${disabled}> ${esc(t("calNoSlats"))}</label>
            <p id="cal-no-slats-help" class="muted" hidden>${esc(t("calNoSlatsHelp"))}</p>
            <button type="button" id="profile-calibrate" class="primary profile-calibrate" ${disabled}><ha-icon icon="mdi:timer-outline" aria-hidden="true"></ha-icon><span id="cal-label">${esc(t("calTitle"))}</span></button>
            <button type="button" id="profile-calibrate-batch" class="ghost profile-calibrate-batch" ${disabled}><ha-icon icon="mdi:select-group" aria-hidden="true"></ha-icon><span>${esc(t("calBatchTitle"))}</span></button>
            ${this._context.onWizard ? `<button type="button" id="profile-wizard" class="ghost profile-wizard" ${disabled}><ha-icon icon="mdi:window-shutter-settings" aria-hidden="true"></ha-icon><span>${esc(t("calNewWizard"))}</span></button>` : ""}
            <details class="profile-meta calibration-guide" id="profile-calibration-guide"><summary>${esc(t("profileCalibrationGuide"))}</summary>
              ${data.height_scaling ? `<p class="muted" id="profile-travel-help">${esc(t("profileTravelHelp"))}</p>` : ""}
              <p id="cal-scope-help" class="muted">${esc(t("calSingleDirectionGuided"))}</p>
              <p id="cal-help-text" class="muted">${esc(t("calQuickRequirement"))}</p>
              ${data.scaling || data.height_scaling ? `<p class="muted" id="profile-unscaled"></p>` : ""}
            </details>
          </div>
        </details>
        <section class="profile-editor-screen" data-section="edit" hidden>
          <button type="button" id="profile-editor-back" class="ghost">← ${esc(t("profileBackCover"))}</button>
          <h3 id="profile-editor-heading" tabindex="-1"></h3>
          <p id="edit-hint" class="muted"></p>
          <div class="profile-details-body">
            <p id="profile-edit-scope" class="notice"></p>
            <label>${esc(t("profileName"))}<input name="profile_name" maxlength="64" required ${disabled}></label>
            ${data.height_scaling ? `<label>${esc(t("profileReferenceTravel"))}<span class="input-suffix"><input name="reference_travel_cm" type="number" min="0.1" max="10000" step="any" inputmode="decimal" aria-describedby="profile-reference-help" ${disabled}><span>cm</span></span></label>
              <details class="profile-meta"><summary>${esc(t("profileAdaptation"))}</summary><p id="profile-reference-help" class="muted">${esc(t("profileReferenceHelp"))}</p></details>` : ""}
            <div class="profile-times">
              <label>${esc(t("profileOpeningTime"))}<span class="input-suffix"><input name="opening_time" type="number" min="1" max="600" step="any" inputmode="decimal" required ${disabled}><span>s</span></span></label>
              <label>${esc(t("profileClosingTime"))}<span class="input-suffix"><input name="closing_time" type="number" min="1" max="600" step="any" inputmode="decimal" required ${disabled}><span>s</span></span></label>
            </div>
            ${data.nonlinear ? geometry.geometryFields(t) : ""}
            <details class="profile-meta"><summary>${esc(t("profileProvenance"))}</summary><div id="profile-provenance" class="profile-provenance"></div></details>
            <div class="actions">
              <button type="button" class="primary" data-profile-action="update">${esc(t("profileUpdate"))}</button>
              <button type="button" class="primary" data-profile-action="shared">${esc(t("profileSharedPreview"))}</button>
              <button type="button" class="primary" data-profile-action="new" ${disabled}>${esc(t("profileCreate"))}</button>
            </div>
            <div id="profile-impact" class="profile-confirm" hidden aria-live="polite"></div>
            <details class="profile-meta" id="profile-management"><summary>${esc(t("profileMore"))}</summary>
            <p id="profile-usage" class="muted profile-usage"></p>
            <button type="button" id="profile-delete" class="danger"><ha-icon icon="mdi:delete-outline" aria-hidden="true"></ha-icon><span>${esc(t("profileDelete"))}</span></button>
            <div id="profile-delete-confirmation" class="profile-confirm" hidden>
              <p id="profile-delete-prompt"></p>
              <div class="actions">
                <button type="button" class="danger-solid" data-profile-action="delete">${esc(t("profileDeleteConfirm"))}</button>
                <button type="button" id="profile-delete-cancel">${esc(t("cancel"))}</button>
              </div>
            </div>
            </details>
          </div>
        </section>
        <details data-cover-home class="profile-details" data-section="advanced" ${open("advanced")}>
          <summary><span class="profile-details-title">${esc(t("profileCoverAdvanced"))}</span><span class="profile-details-hint">${esc(t("profilePersonalValues"))}</span>${chevron}</summary>
          <div class="profile-details-body">
            <fieldset class="profile-section"><legend>${esc(t("profilePersonalValues"))}</legend>
              <details class="profile-meta"><summary>${esc(t("profilePersonalHelpTitle"))}</summary><p class="muted">${esc(t("profileOverrideHelp"))}</p></details>
              ${["opening", "closing"].map((direction) => {
                const item = data.configured?.[direction];
                const own = item?.origin === "override";
                // Shown to a tenth like the summary (a point: it is a number field); the saved value is sent back unchanged unless edited.
                const exact = item?.value ?? data.default_travel_time, rounded = exact == null ? "" : decimal(exact, 1, "en");
                return `<label class="profile-override"><span class="profile-override-toggle"><input type="checkbox" name="use_${direction}" ${own ? "checked" : ""} ${disabled}> ${esc(t(direction === "opening" ? "profileEffectiveOpening" : "profileEffectiveClosing"))}</span>
                  <span class="input-suffix"><input name="override_${direction}" aria-label="${esc(t("profilePersonalValues"))}: ${esc(t(direction === "opening" ? "profileEffectiveOpening" : "profileEffectiveClosing"))}" type="number" min="1" max="600" step="any" inputmode="decimal" value="${esc(rounded)}" data-exact="${esc(exact ?? "")}" data-shown="${esc(rounded)}" ${data.writable && own ? "" : "disabled"}><span>s</span></span></label>`;
              }).join("")}
              <p class="notice" data-profile-busy hidden>${esc(t("profileMeasurementBusy"))}</p>
              <button type="button" data-profile-action="overrides" ${disabled}>${esc(t("profileSavePersonal"))}</button>
            </fieldset>

          </div>
        </details>
        <p id="profile-error" class="error" role="alert" hidden></p>
        <button type="button" id="profile-reload" hidden><ha-icon icon="mdi:reload" aria-hidden="true"></ha-icon><span>${esc(t("profileReload"))}</span></button>
      </form>`;
    if (canUnlinkOnly) {
      const unlinkButton = document.createElement("button");
      unlinkButton.type = "button";
      unlinkButton.id = "profile-unlink";
      unlinkButton.className = "ghost";
      unlinkButton.dataset.profileAction = "unlink";
      unlinkButton.textContent = t("profileUnlink");
      host.querySelector(".profile-summary-actions")?.append(unlinkButton);
    }
    for (const section of host.querySelectorAll(".profile-details")) {
      section.addEventListener("toggle", () => {
        if (section.open) this._sections.add(section.dataset.section);
        else this._sections.delete(section.dataset.section);
      });
    }
    const updateCalibrationLabels = () => {
      const mode = host.querySelector("#cal-mode").value;
      const scope = host.querySelector("#cal-direction");
      const scopeLabel = scope.selectedOptions[0]?.textContent || t("calBothDirections");
      host.querySelector("#cal-label").textContent = mode !== "guided" ? t(mode === "geometry" ? "calGeometry" : "calAutomatic") : `${t("calMeasure")}: ${scopeLabel.toLocaleLowerCase()}`;
      host.querySelector("#cal-hint").textContent = `${t(mode === "geometry" ? "calGeometry" : mode === "automatic" ? "calAutomatic" : "calGuided")} · ${scopeLabel.toLocaleLowerCase()}`;
      // The slat choice is sent with the start of a slat and roll measurement only.
      for (const id of ["#cal-slats-field", "#cal-no-slats-help"]) host.querySelector(id).hidden = mode !== "geometry";
    };
    host.querySelector("#profile-calibrate-batch").onclick = () => this._selectBatch();
    // The new wizard lives in the Calibration tab; the measurement above stays available beside it.
    const wizard = host.querySelector("#profile-wizard");
    if (wizard) wizard.onclick = () => {
      if (this._stale || !data.writable || this._calibrating) return;
      const { entity, onWizard } = this._context;
      this.close();
      onWizard(entity);
    };
    host.querySelector("#cal-mode").onchange = () => {
      const scope = host.querySelector("#cal-direction");
      if (host.querySelector("#cal-mode").value !== "guided") scope.value = "";
      updateCalibrationLabels();
    };
    host.querySelector("#cal-direction").onchange = () => {
      // A partial measurement uses the guided protocol; keep the choice accessible
      // even when the operator selected automatic measurement first.
      if (host.querySelector("#cal-direction").value) host.querySelector("#cal-mode").value = "guided";
      updateCalibrationLabels();
    };
    updateCalibrationLabels();
    this._renderRecovery();
    if (data.calibration) host.querySelector('[data-section="calibration"]').open = true;
    host.querySelector("#profile-calibrate").onclick = () => {
      if (this._saving === this._generation || !data.writable || this._stale) return;
      if (!this._requireSavedTravel()) return;
      this._calibrating = true;
      const context = this._context;
      const mode = host.querySelector("#cal-mode").value;
      const direction = mode === "guided" ? host.querySelector("#cal-direction").value : "";
      // The calibration view sends it only with the slat and roll measurement.
      const slats = !host.querySelector("#cal-no-slats").checked;
      this._calibration.open({ ...context, mode, direction, slats, host: host.querySelector("#profile-body"), revision: data.revision,
        onCancel: () => this.open(context), onSaved: () => { context.onSaved(t("saved")); this.open(context); } });
    };
    const form = host.querySelector("#profile-form");
    form.elements.profile.value = data.assigned_profile_id || "";
    const clearPreview = () => { this._preview = null; form.querySelector("#profile-impact").hidden = true; };
    form.addEventListener("input", clearPreview);
    form.addEventListener("change", () => { geometry.geometryControls(form, data.writable); clearPreview(); });
    for (const direction of ["opening", "closing"]) {
      form.elements[`use_${direction}`].onchange = () => {
        form.elements[`override_${direction}`].disabled = !data.writable || !form.elements[`use_${direction}`].checked;
        clearPreview();
      };
    }
    const select = () => {
      clearPreview();
      const profile = data.profiles.find((item) => item.id === form.elements.profile.value);
      form.elements.profile_name.value = profile?.name || "";
      geometry.fillGeometry(form, profile, data.writable);
      if (form.elements.reference_travel_cm) form.elements.reference_travel_cm.value = profile?.reference_travel_cm ?? "";
      const scaling = form.querySelector("#profile-unscaled");
      if (scaling) scaling.textContent = geometry.scalingText(assigned, t);
      for (const direction of ["opening", "closing"]) {
        form.elements[`${direction}_time`].value = profile?.[`${direction}_time`] ?? profile?.travel_time ?? data.default_travel_time ?? "";
      }
      this._renderProvenance(profile);
      form.querySelector("#edit-hint").textContent = profile
        ? `${profile.name} · ${duration(profile.opening_time ?? profile.travel_time, this._context.hass.language)} / ${duration(profile.closing_time ?? profile.travel_time, this._context.hass.language)} s`
        : t("profileDefault");
      form.querySelector("#profile-delete-confirmation").hidden = true;
      form.querySelector("#profile-delete").hidden = !data.writable || !profile || profile.uses !== 0;
      form.querySelector("#profile-usage").classList.toggle("is-warning", profile?.uses > 0);
      form.querySelector("#profile-usage").textContent = profile?.uses > 0
        ? `${t("profileInUse")}: ${(profile.assigned_to || []).map((item) => `${item.name || item.entity_id || t("profileMissingCover")}${item.disabled ? ` (${t("disabled")})` : ""}`).join(", ") || profile.uses}. ${t("profileDeleteHelp")}`
        : profile ? t("profileUnused") : "";
      form.querySelector('[data-profile-action="shared"]').hidden = !data.writable || !profile
        || profile.id !== data.assigned_profile_id || profile.uses <= 1;
      form.querySelector('[data-profile-action="update"]').hidden = !data.writable || !profile
        || profile.id !== data.assigned_profile_id || profile.uses > 1;
    };
    form.querySelector("#profile-delete").onclick = () => {
      const profile = data.profiles.find((item) => item.id === form.elements.profile.value);
      if (!data.writable || !profile || profile.uses !== 0) return;
      form.querySelector("#profile-delete-prompt").textContent = `${t("profileDeletePrompt")} “${profile.name}”?`;
      form.querySelector("#profile-delete-confirmation").hidden = false;
      form.querySelector('[data-profile-action="delete"]').focus();
    };
    form.querySelector("#profile-delete-cancel").onclick = () => {
      form.querySelector("#profile-delete-confirmation").hidden = true;
      form.querySelector("#profile-delete").focus();
    };
    select();
    host.querySelector("#profile-change-open").onclick = () => {
      const choice = host.querySelector("#profile-choice");
      choice.hidden = !choice.hidden;
      host.querySelector("#profile-change-open").setAttribute("aria-expanded", String(!choice.hidden));
      if (choice.hidden) this._sections.delete("assign");
      else { this._sections.add("assign"); form.elements.profile.focus(); }
    };
    host.querySelector("#profile-edit-open").onclick = () => {
      if (this._stale || !data.writable || !assigned) return;
      if (form.elements.profile.value !== assigned.id) { form.elements.profile.value = assigned.id; select(); }
      this._showEditor("edit", true);
    };
    host.querySelector("#profile-new-open").disabled = !data.writable;
    host.querySelector("#profile-new-open").onclick = () => {
      if (this._stale || !data.writable) return;
      if (this._lastEditorMode !== "new" || form.elements.profile.value !== "") {
        form.elements.profile.value = ""; select();
      }
      this._showEditor("new", true);
    };
    host.querySelector("#profile-editor-back").onclick = () => this._showEditor(null, true);
    this._showEditor(this._editorMode);
    this._baseline = this._draft();
    form.elements.profile.onchange = select;
    form.onsubmit = (event) => event.preventDefault();
    for (const button of form.querySelectorAll("[data-profile-action]")) button.onclick = () => this._save(button.dataset.profileAction);
    host.querySelector("#profile-reload").onclick = () => this.open(this._context);
  }

  _showEditor(mode, focus = false) {
    this._editorMode = mode;
    if (mode) this._lastEditorMode = mode;
    const { t } = this._context, form = this.dialog.querySelector("#profile-form");
    this.dialog.querySelector(".profile-summary").hidden = Boolean(mode);
    for (const section of form.querySelectorAll("[data-cover-home]")) section.hidden = Boolean(mode);
    const editor = form.querySelector('[data-section="edit"]');
    editor.hidden = !mode;
    form.querySelector("#profile-editor-heading").textContent = t(mode === "new" ? "profileNewManual" : "profileEditAssigned");
    const profile = this._data.profiles.find((item) => item.id === form.elements.profile.value);
    form.querySelector("#profile-edit-scope").textContent = mode === "new" ? t("profileNewScope")
      : `${t("profileSharedScope")} ${usageLabel(profile?.uses ?? 0, t)}.`;
    // Keep the original mutation checks and preview flow. Only one save intent is visible.
    form.querySelector('[data-profile-action="new"]').hidden = mode !== "new";
    form.querySelector('[data-profile-action="update"]').hidden = mode === "new" || !this._data.writable || !profile || profile.id !== this._data.assigned_profile_id || profile.uses > 1;
    form.querySelector('[data-profile-action="shared"]').hidden = mode === "new" || !this._data.writable || !profile || profile.id !== this._data.assigned_profile_id || profile.uses <= 1;
    form.querySelector("#profile-management").hidden = mode === "new";
    if (!mode && this._lastEditorMode === "new") {
      form.querySelector("#profile-choice").hidden = false;
      form.querySelector("#profile-change-open").setAttribute("aria-expanded", "true");
      this._sections.add("assign");
    }
    if (focus) this.dialog.querySelector(mode ? "#profile-editor-heading" : this._lastEditorMode === "new" ? "#profile-new-open" : "#profile-edit-open").focus();
  }

  _renderImpact(data, message) {
    const { t } = this._context;
    this._preview = { message, confirmation: data.confirmation };
    const box = this.dialog.querySelector("#profile-impact");
    box.hidden = false;
    box.innerHTML = `<h4>${esc(t("profileSharedPreview"))}</h4>${geometry.geometryImpact(data, t)}
      <p>${esc(data.before.name)} → ${esc(data.after.name)} · ${esc(data.before.opening_time)} / ${esc(data.before.closing_time)} s → ${esc(data.after.opening_time)} / ${esc(data.after.closing_time)} s</p>
      ${"reference_travel_cm" in data.before || "reference_travel_cm" in data.after ? `<p>${esc(t("profileReferenceTravel"))}: ${esc(data.before.reference_travel_cm ?? "—")} → ${esc(data.after.reference_travel_cm ?? "—")} cm</p>` : ""}
      <p>${esc(t("profileImpactHelp"))}</p>
      <ul>${data.followers.map((item) => `<li>${geometry.geometryImpact(item, t)}<strong>${esc(item.name || item.entity_id || t("profileMissingCover"))}</strong>${item.available ? "" : ` · ${esc(t("profileUnavailableFollower"))}`}
        <p>${["opening", "closing"].map((direction) => {
          const change = item.changes[direction];
          return `${esc(t(direction === "opening" ? "profileEffectiveOpening" : "profileEffectiveClosing"))}: ${esc(change.before)} → ${esc(change.after)} s${change.overridden ? ` (${esc(t("profilePersonalValue"))})` : change.scaled ? ` (${esc(t("profileScaled"))})` : ""}`;
        }).join(" · ")}</p></li>`).join("")}</ul>
      <div class="actions"><button type="button" class="primary" data-profile-action="confirm_shared">${esc(t("profileConfirmShared"))}</button>
        <button type="button" id="profile-impact-cancel">${esc(t("cancel"))}</button></div>`;
    box.querySelectorAll("li").forEach((row, index) => {
      const item = data.followers[index];
      if (!item?.disabled) return;
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = t("disabled");
      row.querySelector("strong")?.after(" ", badge);
    });
    box.querySelector('[data-profile-action="confirm_shared"]').onclick = () => this._save("confirm_shared");
    box.querySelector("#profile-impact-cancel").onclick = () => { this._preview = null; box.hidden = true; };
  }

  async _save(action) {
    const { hass, entity, host, onSaved, generation, t } = this._context;
    const canUnlink = !this._data.writable && this._data.reason !== "advanced_cover" && Boolean(this._data.assigned_profile_id);
    const unlinking = action === "unlink" && canUnlink;
    if (this._saving === generation || (!this._data.writable && !unlinking) || this._stale) return;
    const form = host.querySelector("#profile-form");
    const savingProfile = ["new", "update", "shared"].includes(action);
    if (savingProfile && !["profile_name", "opening_time", "closing_time"].every((key) => form.elements[key].reportValidity())) return;
    if (savingProfile && !geometry.validGeometry(form)) return;
    if (savingProfile && form.elements.reference_travel_cm && !form.elements.reference_travel_cm.reportValidity()) return;
    if (action === "confirm_shared" && !this._preview) return;
    if (action === "delete") {
      const selected = this._data.profiles.find((item) => item.id === form.elements.profile.value);
      if (!selected || selected.uses !== 0 || form.querySelector("#profile-delete-confirmation").hidden) return;
    }
    let message = {
      type: "myhome/cover_profiles/write", entry_id: entity.entry_id, entity_id: entity.entity_id,
      revision: this._data.revision, action: savingProfile ? "save" : unlinking ? "assign" : action,
      profile_id: (action === "new" || unlinking) ? null : form.elements.profile.value || null,
    };
    if (savingProfile) message.profile = {
      ...geometry.readGeometry(form),
      name: form.elements.profile_name.value.trim(),
      opening_time: Number(form.elements.opening_time.value),
      closing_time: Number(form.elements.closing_time.value),
      ...(form.elements.reference_travel_cm ? { reference_travel_cm: form.elements.reference_travel_cm.value === "" ? null : Number(form.elements.reference_travel_cm.value) } : {}),
    };
    if (action === "travel") {
      if (!form.elements.travel_cm.reportValidity()) return;
      delete message.profile_id;
      message.travel_cm = form.elements.travel_cm.value === "" ? null : Number(form.elements.travel_cm.value);
    }
    if (action === "new" && form.elements.profile.value) message.copy_from_profile_id = form.elements.profile.value;
    if (action === "shared") message.action = "preview";
    if (action === "confirm_shared") message = { ...this._preview.message, action: "update_shared", confirmation: this._preview.confirmation };
    if (action === "overrides") {
      message.overrides = {};
      delete message.profile_id;
      for (const direction of ["opening", "closing"]) {
        const input = form.elements[`override_${direction}`];
        const own = form.elements[`use_${direction}`].checked;
        if (own && (!input.value || !input.reportValidity())) return;
        message.overrides[direction] = own ? Number(input.value === input.dataset.shown && input.dataset.exact !== "" ? input.dataset.exact : input.value) : null;
      }
    }
    this._saving = generation;
    const controls = [...form.querySelectorAll("input, select, button:not(.help)")];
    const disabledBefore = controls.map((control) => control.disabled);
    for (const control of controls) control.disabled = true;
    const errorBox = form.querySelector("#profile-error");
    errorBox.hidden = true;
    try {
      const data = await hass.callWS(message);
      if (!this._current(generation)) return;
      if (action === "shared") {
        this._renderImpact(data, message);
        return;
      }
      this._data = data;
      this._editorMode = null;
      this._lastEditorMode = null;
      this._render();
      onSaved(action === "delete" ? t("profileDeleted") : data.pending ? t("profilePending") : t("saved"));
    } catch (error) {
      if (!this._current(generation)) return;
      errorBox.textContent = this._error(error);
      errorBox.hidden = false;
      form.querySelector("#profile-reload").hidden = false;
      if (error.code === "revision_conflict") { this._stale = true; this._data.writable = false; }
    } finally {
      if (this._current(generation)) {
        this._saving = null;
        const unlinkAllowed = !this._data.writable && this._data.reason !== "advanced_cover" && Boolean(this._data.assigned_profile_id) && !this._stale;
        for (const [index, control] of controls.entries()) {
          control.disabled = control.id === "profile-reload" ? false
            : (control.dataset.profileAction === "unlink" && unlinkAllowed) ? false
              : disabledBefore[index] || !this._data.writable;
        }
        this._refresh();
      }
    }
  }
}
