/** Shared rendering helpers for panel sections. All interpolated data is escaped. */
export const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[char]);

const focusKey = (element) => JSON.stringify([
  element.tagName, element.dataset.action, element.dataset.id, element.dataset.operation,
  element.dataset.group, element.getAttribute("href"),
  element.closest(".who-group")?.dataset.who,
  element.closest(".device-group")?.dataset.entry,
  element.closest(".device-group")?.dataset.device,
]);

/** Restore the same inventory action, never a different device or gateway. */
export function replacePreservingFocus(container, html) {
  const active = container.getRootNode().activeElement;
  const key = active && container.contains(active) ? focusKey(active) : null;
  container.innerHTML = html;
  if (key === null) return;
  const replacement = [...container.querySelectorAll("button, a")].find((element) =>
    focusKey(element) === key && !element.closest("[hidden]"));
  replacement?.focus({ preventScroll: true });
}

/** Normalize a browser/HA locale string ("it_IT.UTF-8" -> "it-IT") into a valid BCP 47 tag, falling back to "en". */
export function normalizeLocale(language) {
  const tag = String(language || "en").trim().replace(/\..*$/, "").replace(/_/g, "-");
  if (!tag) return "en";
  try { return Intl.getCanonicalLocales(tag)[0] || "en"; }
  catch { return "en"; }
}

/** A number for display in the user's language (comma in Italian), trailing zeros dropped. */
export function decimal(value, digits, language) {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  const options = { maximumFractionDigits: digits, useGrouping: false };
  try { return new Intl.NumberFormat(normalizeLocale(language), options).format(Number(value)); }
  catch { return new Intl.NumberFormat("en", options).format(Number(value)); }
}
