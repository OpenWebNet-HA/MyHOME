/**
 * WCAG 2.1 AA contrast & CSS cascade regressions for the Bus Monitor, panel shell, and calibration stylesheets.
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { after, describe, test } from "node:test";
import { JSDOM } from "jsdom";

import { block, cascadeCss, topLevel, weight, winner } from "./css-cascade.mjs";
import { panelCss } from "./panel-css.mjs";

const dom = new JSDOM("<!doctype html><body></body>");
after(() => dom.window.close());

const PANEL_DIR = new URL("../../custom_components/myhome/frontend/panel/", import.meta.url);
const readPanel = (name) => readFileSync(new URL(name, PANEL_DIR), "utf8").replace(/\r\n/g, "\n");
const panelShellCss = readPanel("myhome-panel.css");
const calibrationCss = readPanel("panel-calibration.css");
const busViewSource = readPanel("panel-bus-monitor-view.js");
const busViewCss = busViewSource.match(/<style>([\s\S]*?)<\/style>/)?.[1] || "";

function hexToRgb(hex) {
  let clean = hex.replace("#", "").trim();
  if (clean.length === 3) clean = clean.split("").map((c) => c + c).join("");
  return [0, 2, 4].map((i) => parseInt(clean.slice(i, i + 2), 16));
}

function srgbMix(rgb1, pct1, rgb2) {
  const w = pct1 / 100;
  return rgb1.map((v, i) => v * w + rgb2[i] * (1 - w));
}

function relativeLuminance(rgb) {
  const [r, g, b] = rgb.map((v) => {
    const s = v / 255;
    return s <= 0.04045 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrastRatio(rgb1, rgb2) {
  const l1 = relativeLuminance(rgb1);
  const l2 = relativeLuminance(rgb2);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

/** Resolve a hex literal, CSS var(...), transparent (over backdrop), or color-mix(in srgb, A P%, B) expression against a theme map. */
function resolveColor(expr, vars, backdrop = null) {
  const s = expr.trim();
  if (s.startsWith("#")) return hexToRgb(s);
  if (s === "black") return [0, 0, 0];
  if (s === "white") return [255, 255, 255];
  if (s === "transparent" && backdrop) return backdrop;
  if (s.startsWith("var(")) {
    const inner = s.slice(4, -1).trim();
    const comma = findTopLevelComma(inner);
    const name = (comma >= 0 ? inner.slice(0, comma) : inner).trim();
    const fallback = comma >= 0 ? inner.slice(comma + 1).trim() : "";
    if (vars[name]) return resolveColor(vars[name], vars, backdrop);
    if (fallback) return resolveColor(fallback, vars, backdrop);
    throw new Error(`Unresolved CSS variable: ${name}`);
  }
  const mixMatch = s.match(/^color-mix\(\s*in\s+srgb\s*,\s*(.+)\)$/);
  if (mixMatch) {
    const args = mixMatch[1];
    const comma = findTopLevelComma(args);
    const left = args.slice(0, comma).trim();
    const right = args.slice(comma + 1).trim();
    const pctMatch = left.match(/^(.*?)\s+(\d+(?:\.\d+)?)%$/);
    assert.ok(pctMatch, `Expected percentage in color-mix left arg: ${left}`);
    return srgbMix(resolveColor(pctMatch[1], vars, backdrop), parseFloat(pctMatch[2]), resolveColor(right, vars, backdrop));
  }
  throw new Error(`Unsupported color expression: ${s}`);
}

const pointerCascadeCss = cascadeCss.replace(block("@media (hover: none)", cascadeCss), "");

const escapeRegExp = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

/** Resolve the winning CSS property value when `element` is hovered under `@media (hover: hover)`. */
function hoverWinner(element, property, css = pointerCascadeCss) {
  element.setAttribute("data-sim-hover", "");
  try {
    let best = null;
    let order = 0;
    const declaration = new RegExp(`(?:^|;)\\s*${escapeRegExp(property)}\\s*:\\s*([^;]+)`);
    for (const [, selectors, body] of css.matchAll(/(?<=^|[{}])\s*([^{}@]+?)\s*\{([^{}]*)\}/g)) {
      order += 1;
      const value = body.match(declaration)?.[1]?.trim();
      if (!value) continue;
      for (const selector of topLevel(selectors)) {
        const matchable = selector.replace(/:hover\b/g, "[data-sim-hover]");
        let hit = false;
        try { hit = element.matches(matchable); } catch { /* selectors jsdom does not know */ }
        const w = weight(selector);
        if (hit && (!best || w > best.w || (w === best.w && order >= best.order))) best = { w, order, value, selector };
      }
    }
    return best?.value ?? "";
  } finally {
    element.removeAttribute("data-sim-hover");
  }
}

function findTopLevelComma(text) {
  let depth = 0;
  for (let i = 0; i < text.length; i++) {
    if (text[i] === "(") depth++;
    else if (text[i] === ")") depth--;
    else if (text[i] === "," && depth === 0) return i;
  }
  return -1;
}

function extractCssVar(cssText, name) {
  const m = cssText.match(new RegExp(`${escapeRegExp(name)}\\s*:\\s*([^;]+);`));
  assert.ok(m, `Expected CSS variable ${name}`);
  return m[1].trim();
}

function extractRuleProp(cssText, selectorRegex, prop) {
  const m = cssText.match(new RegExp(`(?:^|\\n)\\s*${selectorRegex}\\s*\\{([^}]*)\\}`));
  assert.ok(m, `Expected rule matching ${selectorRegex}`);
  const p = m[1].match(new RegExp(`(?:^|;)\\s*${escapeRegExp(prop)}\\s*:\\s*([^;]+)`));
  assert.ok(p, `Expected ${prop} in rule matching ${selectorRegex}`);
  return p[1].trim();
}

const HA_THEMES = {
  haLight: {
    "--primary-background-color": "#fafafa",
    "--card-background-color": "#ffffff",
    "--ha-card-background": "#ffffff",
    "--secondary-background-color": "#e5e5e5",
    "--primary-text-color": "#212121",
    "--secondary-text-color": "#727272",
    "--divider-color": "#e0e0e0",
    "--primary-color": "#03a9f4",
    "--success-color": "#43a047",
    "--warning-color": "#ffa600",
    "--error-color": "#db4437",
  },
  fallbackLight: {
    "--primary-background-color": "#f5f7f9",
    "--card-background-color": "#ffffff",
    "--ha-card-background": "#ffffff",
    "--secondary-background-color": "#eef2f5",
    "--primary-text-color": "#182b37",
    "--secondary-text-color": "#64757c",
    "--divider-color": "#e0e6ea",
    "--primary-color": "#03a9f4",
    "--success-color": "#1e8e5a",
    "--warning-color": "#c77c0f",
    "--error-color": "#d0453f",
  },
  haDark: {
    "--primary-background-color": "#111111",
    "--card-background-color": "#1c1c1c",
    "--ha-card-background": "#1c1c1c",
    "--secondary-background-color": "#282828",
    "--primary-text-color": "#e1e1e1",
    "--secondary-text-color": "#9b9b9b",
    "--divider-color": "#333333",
    "--primary-color": "#03a9f4",
    "--success-color": "#43a047",
    "--warning-color": "#ffa600",
    "--error-color": "#db4437",
  },
};

const BUS_VAR_NAMES = [
  "--bus-surface",
  "--bus-surface-secondary",
  "--bus-text",
  "--bus-text-secondary",
  "--bus-divider",
  "--bus-success",
  "--bus-warning",
  "--bus-error",
  "--bus-success-ink",
  "--bus-warning-ink",
  "--bus-error-ink",
];
const BUS_VARS = Object.fromEntries(BUS_VAR_NAMES.map((n) => [n, extractCssVar(busViewCss, n)]));

const PANEL_VAR_NAMES = [
  "--panel-border", "--panel-accent", "--panel-accent-soft", "--panel-surface", "--panel-surface-2",
  "--panel-text", "--panel-text-2", "--panel-success", "--panel-warning", "--panel-error",
  "--panel-accent-text", "--panel-success-text", "--panel-warning-text", "--panel-error-text",
];
const PANEL_VARS = Object.fromEntries(PANEL_VAR_NAMES.map((n) => [n, extractCssVar(panelShellCss, n)]));

describe("Bus Monitor WCAG AA contrast in HA light and dark themes", () => {
  test("badges, crash-guard safety notices, and feedback banners achieve >= 4.5:1 in light and dark themes", () => {
    const selectors = [
      ["\\.badge-live", "badge-live"],
      ["\\.badge-connecting", "badge-connecting"],
      ["\\.badge-disconnected", "badge-disconnected"],
      ["\\.badge-unauthorized", "badge-unauthorized"],
      ["\\.badge-paused", "badge-paused"],
      ["\\.badge-recording", "badge-recording"],
      ["\\.safety-notice-blocked", "safety-notice-blocked"],
      ["\\.safety-notice-warning", "safety-notice-warning"],
      ["\\.banner-success", "banner-success"],
      ["\\.banner-warning", "banner-warning"],
    ];

    for (const [themeName, haVars] of Object.entries(HA_THEMES)) {
      const env = { ...haVars, ...BUS_VARS };
      for (const [sel, label] of selectors) {
        const fg = resolveColor(extractRuleProp(busViewCss, sel, "color"), env);
        const bg = resolveColor(extractRuleProp(busViewCss, sel, "background"), env);
        const ratio = contrastRatio(fg, bg);
        assert.ok(ratio >= 4.5, `${themeName} ${label} contrast ${ratio.toFixed(2)}:1 < 4.5:1`);
      }
    }

    // Legacy hardcoded low-contrast light-theme literals must not reappear.
    for (const staleHex of ["#f57c00", "#ff9800", "#e65100", "#ef5350", "#d32f2f"]) {
      assert.equal(busViewCss.toLowerCase().includes(staleHex), false, `stale hardcoded hex ${staleHex}`);
    }
  });

  test("Copy Trace and all Bus Monitor toolbar/stream buttons (including opaque :hover states) achieve >= 4.5:1", () => {
    // Regression #26 #2d: no opacity fading on button:hover rules.
    assert.doesNotMatch(busViewCss, /:hover\s*\{[^}]*opacity\s*:/, "button hover must use opaque colors, never opacity");

    for (const [themeName, haVars] of Object.entries(HA_THEMES)) {
      const env = { ...haVars, ...BUS_VARS };
      for (const [sel, hoverSel, label] of [
        ["\\.btn-trace", "\\.btn-trace:hover", "btn-trace"],
        ["\\.btn-sweep", "\\.btn-sweep:hover", "btn-sweep"],
        ["\\.btn-export", "\\.btn-export:hover", "btn-export"],
        ["\\.btn-report", "\\.btn-report:hover", "btn-report (Copy Trace)"],
        ["\\.btn-help", "\\.btn-help:hover", "btn-help"],
        ["\\.btn-help\\.open", "\\.btn-help\\.open:hover", "btn-help.open"],
        ["button", "button:hover", "default button (Send)"],
        ["button\\.btn-secondary", "button\\.btn-secondary:hover", "btn-secondary"],
      ]) {
        const fg = resolveColor(extractRuleProp(busViewCss, sel, "color"), env);
        const bg = resolveColor(extractRuleProp(busViewCss, sel, "background"), env);
        const hoverBg = resolveColor(extractRuleProp(busViewCss, hoverSel, "background"), env);
        assert.ok(contrastRatio(fg, bg) >= 4.5, `${themeName} ${label} rest: ${contrastRatio(fg, bg).toFixed(2)}:1`);
        assert.ok(contrastRatio(fg, hoverBg) >= 4.5, `${themeName} ${label} hover: ${contrastRatio(fg, hoverBg).toFixed(2)}:1`);
      }
    }

    // Stream frame badges and timestamps on #1e1e1e dark terminal background.
    const streamBg = hexToRgb("#1e1e1e");
    for (const sel of ["\\.col-time", "\\.placeholder-msg", "\\.raw-ack", "\\.raw-nack"]) {
      const fg = hexToRgb(extractRuleProp(busViewCss, sel, "color"));
      const ratio = contrastRatio(fg, streamBg);
      assert.ok(ratio >= 4.5, `${sel} on stream bg contrast ${ratio.toFixed(2)}:1 < 4.5:1`);
    }
    for (const sel of [
      "\\.dir-rx", "\\.dir-tx", "\\.who-light", "\\.who-cover", "\\.who-thermo", "\\.who-alarm",
      "\\.who-cen", "\\.who-sound", "\\.who-energy", "\\.who-access", "\\.who-video", "\\.who-diag", "\\.who-default",
    ]) {
      const fg = hexToRgb(extractRuleProp(busViewCss, sel, "color"));
      const bg = hexToRgb(extractRuleProp(busViewCss, sel, "background"));
      const ratio = contrastRatio(fg, bg);
      assert.ok(ratio >= 4.5, `${sel} contrast ${ratio.toFixed(2)}:1 < 4.5:1`);
    }
  });
});

describe("Panel light/dark theme contrast, hover states, --panel-text, and floating toast", () => {
  test("the number beside «Disabled in Home Assistant» achieves >= 4.5:1 on its own fill across themes", () => {
    const host = dom.window.document.createElement("div");
    host.innerHTML = '<section class="cal-disabled"><h4 class="cal-disabled-title"><span>Disabled</span><span class="count">2</span></h4></section>';
    const count = host.querySelector(".count");
    for (const [themeName, haVars] of Object.entries(HA_THEMES)) {
      const env = { ...haVars, ...PANEL_VARS };
      const ratio = contrastRatio(resolveColor(winner(count, "color"), env), resolveColor(winner(count, "background"), env));
      assert.ok(ratio >= 4.5, `${themeName} number of disabled covers: ${ratio.toFixed(2)}:1 < 4.5:1`);
    }
  });

  test("panel semantic ink tokens, active .count pills, .cover-view-tabs, and .cal-current-chip achieve >= 4.5:1 across themes", () => {
    for (const [themeName, haVars] of Object.entries(HA_THEMES)) {
      const env = { ...haVars, ...PANEL_VARS };
      const card = resolveColor("var(--panel-surface)", env);
      for (const [inkVar, baseVar, tintPct] of [
        ["--panel-accent-text", "--panel-accent", 12],
        ["--panel-accent-text", "--panel-accent", 16],
        ["--panel-success-text", "--panel-success", 14],
        ["--panel-warning-text", "--panel-warning", 14],
        ["--panel-error-text", "--panel-error", 12],
      ]) {
        const fg = resolveColor(`var(${inkVar})`, env);
        const tinted = srgbMix(resolveColor(`var(${baseVar})`, env), tintPct, card);
        assert.ok(contrastRatio(fg, card) >= 4.5, `${themeName} ${inkVar} on card: ${contrastRatio(fg, card).toFixed(2)}:1`);
        assert.ok(contrastRatio(fg, tinted) >= 4.5, `${themeName} ${inkVar} on ${tintPct}% tint: ${contrastRatio(fg, tinted).toFixed(2)}:1`);
      }
    }

    // Verify computed CSS cascade winners across all shell & calibration controls.
    const host = dom.window.document.createElement("div");
    host.innerHTML = `
      <span class="badge online"></span>
      <span class="badge offline"></span>
      <span class="badge restored"></span>
      <span class="badge unavailable"></span>
      <div class="entity-row"><p class="state" data-tone="active"></p><div class="actions"><button></button></div></div>
      <div class="tabs"><button aria-pressed="true"><span class="count">3</span></button></div>
      <div class="who-buttons"><button class="who-pill-all" aria-pressed="true"><span class="count">9</span></button></div>
      <nav class="cover-view-tabs"><button aria-pressed="true">Devices</button></nav>
      <p class="profile-pending"></p>
      <p class="profile-usage is-warning"></p>
      <button class="cal-chip" aria-pressed="true"><span class="count">2</span></button>
      <span class="cal-chip cal-current-chip">Current profile</span>
      <span class="badge cal-badge" data-status="calibrated"></span>
      <span class="badge cal-badge" data-status="verified" data-tone="success"></span>
      <span class="chip cal-profile-chip"></span>
    `;
    dom.window.document.body.append(host);
    try {
      assert.equal(winner(host.querySelector(".badge.online"), "color"), "var(--panel-success-text)");
      assert.equal(winner(host.querySelector(".badge.offline"), "color"), "var(--panel-warning-text)");
      assert.equal(winner(host.querySelector(".badge.restored"), "color"), "var(--panel-warning-text)");
      assert.equal(winner(host.querySelector(".badge.unavailable"), "color"), "var(--panel-error-text)");
      assert.equal(winner(host.querySelector(".entity-row .state"), "color"), "var(--panel-accent-text)");
      assert.equal(winner(host.querySelector(".entity-row .actions button"), "color"), "var(--panel-accent-text)");
      assert.equal(winner(host.querySelector('.tabs button[aria-pressed="true"]'), "color"), "var(--panel-accent-text)");
      assert.equal(winner(host.querySelector('.who-buttons button[aria-pressed="true"]'), "color"), "var(--panel-accent-text)");
      assert.equal(winner(host.querySelector(".profile-pending"), "color"), "var(--panel-warning-text)");
      assert.equal(winner(host.querySelector(".profile-usage.is-warning"), "color"), "var(--panel-warning-text)");
      assert.equal(winner(host.querySelector('.cal-badge[data-status="calibrated"]'), "color"), "var(--panel-accent-text)");
      assert.equal(winner(host.querySelector('.cal-badge[data-status="verified"]'), "color"), "var(--panel-success-text)");
      assert.equal(winner(host.querySelector(".cal-profile-chip"), "color"), "var(--panel-accent-text)");

      // Regressions #26 #2a, #2b, #2c: verify resolved fg & opaque bg pairs mathematically against all themes.
      const pairs = [
        [host.querySelector(".cal-current-chip"), "cal-current-chip"],
        [host.querySelector('.tabs button[aria-pressed="true"] .count'), "active tab .count"],
        [host.querySelector('.who-buttons button[aria-pressed="true"] .count'), "active WHO/All pill .count"],
        [host.querySelector('.cal-chip[aria-pressed="true"] .count'), "active cal-chip .count"],
        [host.querySelector('.cover-view-tabs button[aria-pressed="true"]'), "active cover-view-tabs button"],
      ];
      for (const [el, label] of pairs) {
        const colorVal = winner(el, "color");
        const bgVal = winner(el, "background");
        assert.equal(colorVal, "var(--panel-accent-text)", `${label} color`);
        assert.match(bgVal, /var\(--panel-surface\)\)$/, `${label} must use opaque surface mix, got ${bgVal}`);
        for (const [themeName, haVars] of Object.entries(HA_THEMES)) {
          const env = { ...haVars, ...PANEL_VARS, "--cal-chip": "var(--panel-accent)" };
          const ratio = contrastRatio(resolveColor(colorVal, env), resolveColor(bgVal, env));
          assert.ok(ratio >= 4.5, `${themeName} ${label} contrast ${ratio.toFixed(2)}:1 < 4.5:1`);
        }
      }
    } finally {
      host.remove();
    }
  });

  test("calibration :hover states preserve --panel-accent-text and achieve >= 4.5:1 in HA light and dark themes", () => {
    const host = dom.window.document.createElement("div");
    host.innerHTML = `
      <div class="cal-tab">
        <button type="button" class="cal-disclosure-toggle">How it works</button>
        <button type="button" class="cal-chip" aria-pressed="true">Calibrated</button>
        <div class="cal-page">
          <div class="cal-page-tabs" role="tablist">
            <button type="button" role="tab" aria-selected="true">Overview</button>
          </div>
          <div class="cal-answer"><button type="button" class="cal-answer-change">Change</button></div>
          <button type="button" class="cal-user-link">Kitchen shutter</button>
        </div>
        <button type="button" class="wiz-action link">Link action</button>
        <button type="button" class="wiz-action text">Text action</button>
        <button type="button" class="wiz-link">Wizard link</button>
        <button type="button" class="wiz-more-toggle">More</button>
      </div>
      <div data-theme="dark">
        <div class="cal-tab">
          <button type="button" class="cal-disclosure-toggle">How it works</button>
          <button type="button" class="cal-chip" aria-pressed="true">Calibrated</button>
          <div class="cal-page">
            <div class="cal-page-tabs" role="tablist">
              <button type="button" role="tab" aria-selected="true">Overview</button>
            </div>
          </div>
          <button type="button" class="wiz-action link">Link action</button>
          <button type="button" class="wiz-action text">Text action</button>
          <button type="button" class="wiz-link">Wizard link</button>
          <button type="button" class="wiz-more-toggle">More</button>
        </div>
      </div>
    `;
    dom.window.document.body.append(host);
    try {
      const checks = [
        [host.querySelector('.cal-tab > .cal-page .cal-page-tabs button[aria-selected="true"]'), "selected page tab :hover (light)", ["haLight", "fallbackLight"]],
        [host.querySelector('[data-theme="dark"] .cal-page-tabs button[aria-selected="true"]'), "selected page tab :hover (dark)", ["haDark"]],
        [host.querySelector(".cal-tab > .cal-disclosure-toggle"), "cal-disclosure-toggle :hover (light)", ["haLight", "fallbackLight"]],
        [host.querySelector('[data-theme="dark"] .cal-disclosure-toggle'), "cal-disclosure-toggle :hover (dark)", ["haDark"]],
        [host.querySelector('.cal-tab > .cal-chip[aria-pressed="true"]'), "active cal-chip :hover (light)", ["haLight", "fallbackLight"]],
        [host.querySelector('[data-theme="dark"] .cal-chip[aria-pressed="true"]'), "active cal-chip :hover (dark)", ["haDark"]],
        [host.querySelector(".cal-answer > button.cal-answer-change"), "cal-answer-change :hover", ["haLight", "fallbackLight", "haDark"]],
        [host.querySelector("button.cal-user-link"), "cal-user-link :hover", ["haLight", "fallbackLight", "haDark"]],
        [host.querySelector(".cal-tab > .wiz-action.link"), "wiz-action.link :hover (light)", ["haLight", "fallbackLight"]],
        [host.querySelector('[data-theme="dark"] .wiz-action.link'), "wiz-action.link :hover (dark)", ["haDark"]],
        [host.querySelector(".cal-tab > .wiz-action.text"), "wiz-action.text :hover (light)", ["haLight", "fallbackLight"]],
        [host.querySelector('[data-theme="dark"] .wiz-action.text'), "wiz-action.text :hover (dark)", ["haDark"]],
        [host.querySelector(".cal-tab > .wiz-link"), "wiz-link :hover (light)", ["haLight", "fallbackLight"]],
        [host.querySelector('[data-theme="dark"] .wiz-link'), "wiz-link :hover (dark)", ["haDark"]],
        [host.querySelector(".cal-tab > .wiz-more-toggle"), "wiz-more-toggle :hover (light)", ["haLight", "fallbackLight"]],
        [host.querySelector('[data-theme="dark"] .wiz-more-toggle'), "wiz-more-toggle :hover (dark)", ["haDark"]],
      ];

      for (const [el, label, themeNames] of checks) {
        const fgExpr = hoverWinner(el, "color");
        const bgExpr = hoverWinner(el, "background") || "transparent";
        assert.equal(fgExpr, "var(--panel-accent-text)", `${label} hover color must stay --panel-accent-text`);
        for (const themeName of themeNames) {
          const env = { ...HA_THEMES[themeName], ...PANEL_VARS, "--cal-chip": "var(--panel-accent)" };
          const fg = resolveColor(fgExpr, env);
          for (const [backdropName, backdropVar] of [["surface", "--panel-surface"], ["page", "--primary-background-color"]]) {
            const backdrop = resolveColor(`var(${backdropVar})`, env);
            const bg = resolveColor(bgExpr, env, backdrop);
            const ratio = contrastRatio(fg, bg);
            assert.ok(ratio >= 4.5, `${themeName} ${label} on ${backdropName} (${bgExpr}): ${ratio.toFixed(2)}:1 < 4.5:1`);
          }
        }
      }
    } finally {
      host.remove();
    }
  });

  test("--panel-text is defined in myhome-panel.css and .cal-travel-confirm resolves with >= 4.5:1 contrast", () => {
    assert.match(panelShellCss, /--panel-text:\s*var\(--primary-text-color,\s*#182b37\);/);
    const fgExpr = extractRuleProp(calibrationCss, "\\.cal-travel-confirm", "color");
    for (const [themeName, haVars] of Object.entries(HA_THEMES)) {
      const env = { ...haVars, ...PANEL_VARS };
      const fg = resolveColor(fgExpr, env);
      const bg = resolveColor("var(--panel-surface)", env);
      const ratio = contrastRatio(fg, bg);
      assert.ok(ratio >= 4.5, `${themeName} .cal-travel-confirm contrast ${ratio.toFixed(2)}:1 < 4.5:1`);
    }
    assert.equal(block("@media (any-pointer: coarse), (pointer: coarse)", calibrationCss), "", "dropped coarse-pointer chip override stays removed");
  });

  test("#toast is a pointer-events:none Top-Layer popover overlay, hub/pill classes resolve in cascade, and dead rules are removed", () => {
    assert.match(panelShellCss, /#toast:empty \{ display: none; \}/);
    assert.match(panelShellCss, /#toast\[popover\]:popover-open\s*\{[^}]*inset:\s*auto;[^}]*margin:\s*0;/);
    assert.match(panelShellCss, /#toast\[popover\]::backdrop\s*\{\s*display:\s*none;\s*\}/);
    // Dead rules from #26 #7 must stay removed.
    assert.doesNotMatch(panelShellCss, /\.who-toolbar\b/, "unused .who-toolbar rules removed");
    assert.doesNotMatch(panelShellCss, /\.who-group\.gateway-hub-group \.who-heading h2 ha-icon/, "unused heading ha-icon rule removed");

    const host = dom.window.document.createElement("div");
    host.innerHTML = `
      <p id="toast" popover="manual">Saved</p>
      <div class="who-buttons"><button class="who-pill-all" data-who="all">All</button></div>
      <section class="who-group gateway-hub-group">
        <section class="device-group is-gateway-hub">
          <article class="entity-row is-restored"><span class="badge restored">Restored</span></article>
          <article class="entity-row is-unavailable"><span class="badge unavailable">Unavailable</span></article>
        </section>
      </section>
      <section id="monitor"></section>
    `;
    dom.window.document.body.append(host);
    try {
      const toast = host.querySelector("#toast");
      assert.equal(winner(toast, "position"), "fixed");
      assert.equal(winner(toast, "pointer-events"), "none");
      assert.equal(winner(toast, "z-index"), "30");
      assert.equal(winner(toast, "color"), "var(--panel-success-text)");
      assert.equal(winner(host.querySelector(".who-pill-all"), "font-weight"), "600");
      assert.match(winner(host.querySelector(".device-group.is-gateway-hub"), "background"), /var\(--panel-accent\) 3%, var\(--panel-surface\)/);
      assert.match(winner(host.querySelector(".entity-row.is-restored"), "border-inline-start"), /var\(--panel-warning\)/);
      assert.match(winner(host.querySelector(".entity-row.is-unavailable"), "border-inline-start"), /var\(--panel-error\)/);
      assert.match(panelShellCss, /#monitor \{[^}]*--myhome-bus-stream-height:\s*clamp\(380px, 52vh, 680px\);/);
      assert.ok(panelCss.includes("--panel-text:"));
    } finally {
      host.remove();
    }
  });
});
