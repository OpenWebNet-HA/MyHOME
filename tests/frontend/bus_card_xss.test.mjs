/**
 * HTML-escaping and XSS regression tests for custom_components/myhome/frontend/myhome-bus-card.js.
 *
 * Covers Frenck's hacs/default#15020 review findings (unescaped config title and dynamic
 * frame WHO options in _render()) as well as every other DOM/innerHTML sink across the card.
 */
import { readFileSync } from "node:fs";
import path from "node:path";
import { test } from "node:test";
import assert from "node:assert/strict";
import { CARD_PATH, loadCard, frame } from "./harness.mjs";

const XSS_PAYLOADS = [
  '<img src=x onerror=alert(1)>',
  '" onmouseover="alert(1)',
  "</option><script>alert(1)</script>",
  "' onclick='alert(1)&<>",
];

function freshCard(opts = {}) {
  const ctx = loadCard();
  return { ...ctx, card: ctx.create(opts) };
}

test("_escapeHtml escapes all five HTML special characters and handles non-strings cleanly", () => {
  const { card } = freshCard();
  assert.equal(
    card._escapeHtml(`<img src="x" alt='y' &>`),
    "&lt;img src=&quot;x&quot; alt=&#039;y&#039; &amp;&gt;"
  );
  assert.equal(card._escapeHtml(null), "");
  assert.equal(card._escapeHtml(undefined), "");
  assert.equal(card._escapeHtml(""), "");
  assert.equal(card._escapeHtml(0), "0");
  assert.equal(card._escapeHtml(false), "false");
  assert.equal(card._escapeHtml(42), "42");
});

test("Frenck #1: configured title is escaped in both title attribute and visible text", () => {
  for (const payload of XSS_PAYLOADS) {
    const { card } = freshCard();
    card.setConfig({ title: payload });
    const html = card.shadowRoot.innerHTML;
    const escaped = card._escapeHtml(payload);

    assert.ok(
      html.includes(`<span class="title" title="${escaped}">📡 ${escaped}</span>`),
      `expected escaped title span for payload: ${payload}`
    );
    assert.ok(!html.includes(payload), `raw unescaped payload leaked into shadowRoot.innerHTML: ${payload}`);
  }
});

test("title handles nullish, empty, and numeric config values safely", () => {
  const { card } = freshCard();

  card.setConfig({ title: null });
  assert.ok(
    card.shadowRoot.innerHTML.includes(
      '<span class="title" title="MyHOME OpenWebNet Bus Monitor">📡 MyHOME OpenWebNet Bus Monitor</span>'
    )
  );

  card.setConfig({ title: undefined });
  assert.ok(
    card.shadowRoot.innerHTML.includes(
      '<span class="title" title="MyHOME OpenWebNet Bus Monitor">📡 MyHOME OpenWebNet Bus Monitor</span>'
    )
  );

  card._config = {};
  card._render();
  assert.ok(
    card.shadowRoot.innerHTML.includes(
      '<span class="title" title="MyHOME OpenWebNet Bus Monitor">📡 MyHOME OpenWebNet Bus Monitor</span>'
    )
  );

  card.setConfig({ title: "" });
  assert.ok(card.shadowRoot.innerHTML.includes('<span class="title" title="">📡 </span>'));

  card.setConfig({ title: 0 });
  assert.ok(card.shadowRoot.innerHTML.includes('<span class="title" title="0">📡 0</span>'));
});

test("Frenck #2: dynamic frame WHO values and catalog labels are escaped in _render() <option> tags", () => {
  for (const payload of XSS_PAYLOADS) {
    const { card } = freshCard();
    card._frames = [frame("*99*1*1##", { who: payload })];
    card._filterWho = payload;
    card._render();
    const html = card.shadowRoot.innerHTML;
    const escaped = card._escapeHtml(payload);

    assert.ok(
      html.includes(`<option value="${escaped}" selected>Subsystem (WHO=${escaped})</option>`),
      `expected escaped <option> for WHO payload: ${payload}`
    );
    assert.ok(!html.includes(payload), `raw unescaped WHO payload leaked into shadowRoot.innerHTML: ${payload}`);
  }

  // Catalog entry containing '&' (WHO=14 "Actuator Diagnostics & Lock") must be HTML-escaped too.
  const { card } = freshCard();
  card._render();
  assert.ok(
    card.shadowRoot.innerHTML.includes(
      '<option value="14">Actuator Diagnostics &amp; Lock (WHO=14)</option>'
    )
  );
});

test("max_frames config injection is rejected in setConfig() and escaped in _render()", () => {
  const { card } = freshCard();
  const payload = '<img src=x onerror=alert(1)>';

  card.setConfig({ max_frames: payload });
  assert.equal(card._maxDisplayFrames, 500);
  assert.ok(card.shadowRoot.innerHTML.includes('<span id="stat-max">500</span>'));
  assert.ok(!card.shadowRoot.innerHTML.includes(payload));

  // Defense in depth: even if _maxDisplayFrames is mutated directly, _render() escapes it.
  card._maxDisplayFrames = payload;
  card._render();
  assert.ok(
    card.shadowRoot.innerHTML.includes(`<span id="stat-max">${card._escapeHtml(payload)}</span>`)
  );
  assert.ok(!card.shadowRoot.innerHTML.includes(payload));
});

test("_render() escapes filter-where input attribute", () => {
  const { card } = freshCard();
  const payload = '" onfocus="alert(1)" autofocus="';
  card._filterWhere = payload;
  card._render();
  const html = card.shadowRoot.innerHTML;
  assert.ok(html.includes(`value="${card._escapeHtml(payload)}"`));
  assert.ok(!html.includes(payload));
});

test("_createFrameNode() escapes direction, who, raw, and time fields", () => {
  const dirPayload = '<img src=x onerror="&#97;&#108;&#101;&#114;&#116;(1)">';
  const whoPayload = '</option><script>alert(1)</script>';
  const rawPayload = '<img src=x onerror=alert(1)>&"\'';

  const { card } = freshCard();
  const node = card._createFrameNode(
    frame(rawPayload, { direction: dirPayload, who: whoPayload, timestamp: 1700000000 })
  );

  assert.ok(node.innerHTML.includes(card._escapeHtml(dirPayload.toUpperCase())));
  assert.ok(node.innerHTML.includes(card._escapeHtml(`WHO=${whoPayload}`)));
  assert.ok(node.innerHTML.includes(card._escapeHtml(rawPayload)));
  assert.ok(!node.innerHTML.includes("<img"));
  assert.ok(!node.innerHTML.includes("<IMG"));
  assert.ok(!node.innerHTML.includes("<script"));
  assert.ok(!node.innerHTML.includes("</option>"));

  // Non-string direction should not throw TypeError.
  const numericDirNode = card._createFrameNode(frame("*1*1*11##", { direction: 123, who: "1" }));
  assert.ok(numericDirNode.innerHTML.includes('<span class="col-dir dir-tx">123</span>'));
});

test("prototype property names in frame.who do not resolve Object.prototype entries", () => {
  const { card, el } = freshCard();
  for (const protoName of ["toString", "constructor", "__proto__", "valueOf"]) {
    assert.equal(card._formatWho(protoName), `WHO=${protoName}`);
    assert.equal(card._getWhoClass(protoName), "who-default");
    assert.match(card._getWhoBadgeStyle(protoName), /^style="background: hsl\(\d+(?:\.\d+)?, 45%, 18%\); color: hsl\(\d+(?:\.\d+)?, 85%, 75%\);"$/);

    card._ensureWhoRegistered(protoName);
    const added = el("filter-who").options.find((opt) => opt.value === protoName);
    assert.ok(added, `expected option registered for ${protoName}`);
    assert.equal(added.textContent, `Subsystem (WHO=${protoName})`);
  }
});

test("_ensureWhoRegistered() uses DOM value/textContent rather than HTML parsing", () => {
  const { card, el } = freshCard();
  const payload = '</option><script>alert(1)</script>';
  card._ensureWhoRegistered(payload);
  const opt = el("filter-who").options.find((o) => o.value === payload);
  assert.ok(opt);
  assert.equal(opt.value, payload);
  assert.equal(opt.textContent, `Subsystem (WHO=${payload})`);
  assert.equal(opt.innerHTML, "");
});

test("_handleExportTrace() sanitizes filter slugs and escapes fileName in feedback banner", async () => {
  const { card, el, downloads } = freshCard({ model: '<img src=x onerror=alert(1)>' });
  card._filterWho = '<img src=x onerror=alert(1)>';
  card._filterDir = '" onmouseover="alert(1)';
  card._filterWhere = '<script>alert(1)</script>';
  card._frames = [frame("*1*1*11##", { who: card._filterWho })];

  await card._handleExportTrace();

  const { fileName } = downloads.at(-1);
  assert.match(fileName, /^[A-Za-z0-9_.-]+\.json$/);
  const bannerHtml = el("feedback-banner").innerHTML;
  assert.ok(bannerHtml.includes(`<code>${card._escapeHtml(fileName)}</code>`));
  assert.ok(!bannerHtml.includes("<img"));
  assert.ok(!bannerHtml.includes("<script"));
  assert.ok(!bannerHtml.includes("onmouseover="));
});

test("_handleSweepBus() escapes error messages and survives nullish errors", async () => {
  const { card, el } = freshCard();
  const payload = '<img src=x onerror=alert(1)>';
  card._hass.callService = async () => {
    throw new Error(payload);
  };

  await card._handleSweepBus();
  const bannerHtml = el("feedback-banner").innerHTML;
  assert.ok(bannerHtml.includes(card._escapeHtml(payload)));
  assert.ok(!bannerHtml.includes(payload));

  card._hass.callService = async () => {
    throw null;
  };
  await card._handleSweepBus();
  assert.ok(el("feedback-banner").innerHTML.includes("null"));
});

test("_handleReportIssue() URL-encodes and HTML-escapes gateway/HA versions in banner links", async () => {
  const { card, el } = freshCard();
  const versionPayload = '" onmouseover="alert(1)\'<script>';
  card._hass.config.version = versionPayload;
  card._gatewayInfo = {
    model: '<img src=x onerror=alert(1)>',
    integration_version: versionPayload,
    ownd_version: versionPayload,
  };
  const opened = [];
  globalThis.window.open = (url) => opened.push(url);

  // Branch 1: clipboard failure (banner-warning)
  await card._handleReportIssue();
  const warnHtml = el("feedback-banner").innerHTML;
  assert.equal(opened.length, 1);
  assert.ok(warnHtml.includes(`href="${card._escapeHtml(opened[0])}"`));
  assert.ok(!warnHtml.includes(versionPayload));
  assert.ok(!warnHtml.includes("onmouseover="));
  assert.ok(!warnHtml.includes("<script>"));

  // Branch 2: clipboard success (banner-success)
  globalThis.window.isSecureContext = true;
  Object.defineProperty(globalThis, "navigator", {
    value: { userAgent: "node-test", clipboard: { writeText: async () => {} } },
    configurable: true,
  });
  await card._handleReportIssue();
  const okHtml = el("feedback-banner").innerHTML;
  assert.equal(opened.length, 2);
  assert.ok(okHtml.includes(`href="${card._escapeHtml(opened[1])}"`));
  assert.ok(!okHtml.includes(versionPayload));
  assert.ok(!okHtml.includes("onmouseover="));
  assert.ok(!okHtml.includes("<script>"));
});

test("_updateStats() writes gateway metadata via textContent only", () => {
  const { card, el } = freshCard();
  const payload = '<img src=x onerror=alert(1)>';
  card._gatewayInfo = {
    integration_version: payload,
    ownd_version: payload,
    queue_depth: payload,
  };
  card._updateStats();
  assert.equal(el("stat-version").innerHTML, "");
  assert.equal(el("stat-version").textContent, `v${payload} (OWNd ${payload})`);
  assert.equal(el("stat-queue").innerHTML, "");
  assert.equal(el("stat-queue").textContent, payload);
});

test("_scrubExportFrame() scrubs WHO=5 PINs, WHO=13 IP/MAC/hostname/EUI-64, WHO=10xx IDs, auth, and RDS while keeping bare *#<WHO>##", () => {
  const { card } = freshCard();

  // Bare *#<WHO>## status queries and regular traffic stay intact
  for (const safe of [
    "*#1##",
    "*#4##",
    "*#5##",
    "*#13##",
    "*#1001##",
    "*#1013##",
    "*1*1*12##",
    "*#*1##",
    "*#*0##",
    "*#13**27##",
    "*#13**27*#*#*1##",
    "*5*8*0##",
    "*8*9#1#2*2-4000##",
    "*8*9#1#2*2-4000#2##",
    "*8*1#1#2#2-4000*10##",
    "*#2*12*10*10*-4*001*0##",
  ]) {
    assert.equal(card._scrubExportFrame(safe), safe);
  }
  assert.equal(
    card._scrubExportFrame("*98*1234 *8*9#1#2*2-4000##"),
    "*#REDACTED## *8*9#1#2*2-4000##"
  );
  assert.equal(card._scrubExportFrame("  "), "");

  // WHO=5 alarm PINs (including leading-zero WHO)
  assert.equal(card._scrubExportFrame("*5*36#123456*0##"), "*5*36#0*0##");
  assert.equal(card._scrubExportFrame("*5*50#9876#11100000*0##"), "*5*50#0#11100000*0##");
  assert.equal(card._scrubExportFrame("*05*36#9876*0##"), "*05*36#0*0##");

  // WHO=13 IP, MAC, EUI-64, hostname (including leading-zero and leading-hyphen)
  assert.equal(card._scrubExportFrame("*#13**10*192*168*1*50##"), "*#13**10*0*0*0*0##");
  assert.equal(card._scrubExportFrame("*#013**010*192*168*1*50##"), "*#13**10*0*0*0*0##");
  assert.equal(card._scrubExportFrame("*#13**12*00*03*50*ab*cd*ef##"), "*#13**12*0*0*0*0*0*0##");
  assert.equal(
    card._scrubExportFrame("*#13**12*00*12*4b*00*18*ed*a1*b2##"),
    "*#13**12*0*0*0*0*0*0*0*0##"
  );
  assert.equal(card._scrubExportFrame("*#13**27*MyHost##"), "*#13**27*0##");
  assert.equal(card._scrubExportFrame("*#013**027*-myhost##"), "*#13**27*0##");
  assert.equal(card._scrubExportFrame("*#13**27*72#79#83#84##"), "*#13**27*0##");

  // WHO=10xx MAC and DeviceID
  assert.equal(card._scrubExportFrame("*#1013**12*00*03*50*ab*cd*ef##"), "*#1013**12*0*0*0*0*0*0##");
  assert.equal(card._scrubExportFrame("*#01001*1*012*0*3*80*17*34*51##"), "*#1001*1*12*0*0*0*0*0*0##");
  assert.equal(card._scrubExportFrame("*1001*11#5234376*0##"), "*1001*11#0*0##");
  assert.equal(card._scrubExportFrame("*#1001*10*13*5234376##"), "*#1001*10*13*0##");

  // Auth, RDS, concatenated streams, and truncated fragments
  assert.equal(card._scrubExportFrame("*98*2##"), "*#REDACTED##");
  assert.equal(card._scrubExportFrame("*#987654##*#*1##"), "*#REDACTED##*#*1##");
  assert.equal(card._scrubExportFrame("*#16*1*8*RadioName##"), "*#16*1*8*0##");
  assert.equal(card._scrubExportFrame("*#22*#1*10*LocalFM##"), "*#22*#1*10*0##");
  assert.equal(card._scrubExportFrame("*#16*1*8*-FM-##"), "*#16*1*8*0##");
  assert.equal(card._scrubExportFrame("*#22*#1*10*@Radio##"), "*#22*#1*10*0##");
  assert.equal(card._scrubExportFrame("*#016*1*08*.Station##"), "*#016*1*08*0##");
  assert.equal(card._scrubExportFrame("*#022*#1*010*!News##"), "*#022*#1*010*0##");
  assert.equal(card._scrubExportFrame("*#16*1*8##"), "*#16*1*8##");
  assert.equal(card._scrubExportFrame("*#22*#1*10##"), "*#22*#1*10##");
  assert.equal(card._scrubExportFrame("*#16*1*8*#*#*1##"), "*#16*1*8*#*#*1##");
  assert.equal(card._scrubExportFrame("*#22*#1*10*#*#*1##"), "*#22*#1*10*#*#*1##");
  assert.equal(card._scrubExportFrame("*#13**10*192*168"), "*#REDACTED##");
  assert.equal(card._scrubExportFrame("*5*36#123456"), "*#REDACTED##");
  assert.equal(card._scrubExportFrame("*98*2 *#*1##"), "*#REDACTED## *#*1##");
  assert.equal(card._scrubExportFrame("*98*1234-5678*0##"), "*#REDACTED##");
  assert.equal(card._scrubExportFrame("*098*1234-5678*0##"), "*#REDACTED##");
  assert.equal(card._scrubExportFrame("*98*1234\n5678##"), "*#REDACTED##");
  assert.equal(card._scrubExportFrame("*98*1234-5678"), "*#REDACTED##");
  assert.equal(
    card._scrubExportFrame("*98*1234-5678 *8*9#1#2*2-4000##"),
    "*#REDACTED## *8*9#1#2*2-4000##"
  );
  assert.equal(card._scrubExportFrame("*98*1234-5678 *#*1##"), "*#REDACTED## *#*1##");
  assert.equal(
    card._scrubExportFrame("*1*1234-5678*0 *98*1234-5678*0##"),
    "*1*1234-5678*0 *#REDACTED##"
  );
  assert.equal(
    card._scrubExportFrame("*98*foo bar *8*9#1#2*2-4000##"),
    "*#REDACTED## *8*9#1#2*2-4000##"
  );
  assert.equal(card._scrubExportFrame("*98*foo bar   *#*1##"), "*#REDACTED##   *#*1##");
  assert.equal(card._scrubExportFrame("*98*foo bar"), "*#REDACTED##");
});

test("_scrubExportFrame() stays linear-time on adversarial repeated signed-field frames (ReDoS guard)", () => {
  const { card } = freshCard();
  const limitMs = 100;
  const measureCpuMs = (fn) => {
    const start = process.cpuUsage();
    const out = fn();
    const diff = process.cpuUsage(start);
    return { out, cpuMs: (diff.user + diff.system) / 1000 };
  };
  const payloads = [
    "*1" + "*-1111111111".repeat(12) + "x##",
    "*8" + "*-1111111111".repeat(12) + "x##",
    "*#2" + "*-1111111111".repeat(12) + "x##",
    "*8" + "*-1#1#1#1#1".repeat(12) + "x##",
    "*#2" + "*-1#1#1#1#1".repeat(12) + "x##",
    "*98*" + "1234-5678 ".repeat(50) + "x##",
    "*98*" + "1234-5678\n".repeat(50) + "x##",
  ];
  for (const payload of payloads) {
    let { out, cpuMs } = measureCpuMs(() => card._scrubExportFrame(payload));
    const samples = [cpuMs];
    if (cpuMs >= limitMs) {
      for (let retry = 0; retry < 2; retry++) {
        samples.push(measureCpuMs(() => card._scrubExportFrame(payload)).cpuMs);
      }
    }
    const bestMs = Math.min(...samples);
    assert.ok(
      bestMs < limitMs,
      `ReDoS timing guard failed (min ${bestMs.toFixed(2)} ms across ${samples.length} run(s)) for payload prefix ${payload.slice(0, 24)}`
    );
    if (payload.startsWith("*98*")) {
      assert.equal(out, "*#REDACTED##");
    }
  }
});

test("EXPORT_ASCII_BUS_FRAME_RE scopes signed fields strictly to WHO=2 DIMENSION and WHO=8", () => {
  const viewSrc = readFileSync(
    path.join(path.dirname(CARD_PATH), "panel/panel-bus-monitor-view.js"),
    "utf8"
  );
  const asciiReMatch = viewSrc.match(/const EXPORT_ASCII_BUS_FRAME_RE =\s*(\/[^\n]+\/[a-z]*);/);
  assert.ok(asciiReMatch, "EXPORT_ASCII_BUS_FRAME_RE declaration not found");
  const EXPORT_ASCII_BUS_FRAME_RE = new Function(`return ${asciiReMatch[1]};`)();

  for (const valid of [
    "*1*1*12##",
    "*#*1##",
    "*8*9#1#2*2-4000##",
    "*8*9#1#2*2-4000#2##",
    "*8*1#1#2#2-4000*10##",
    "*#2*12*10*10*-4*001*0##",
  ]) {
    assert.ok(EXPORT_ASCII_BUS_FRAME_RE.test(valid), `expected valid bus frame match: ${valid}`);
  }

  for (const rejected of [
    "*1*1234-5678*0##",
    "*2*1234-5678*0##",
    "*#1234-5678##",
    "*1234-5678##",
    "*98*1234-5678*0##",
    "*098*1234-5678*0##",
    "*00-03-50-11-22-33##",
    "*1*00-03-50-11-22-33*11##",
    "*8*00-03-50-11-22-33*11##",
    "*8*9#1#2*2-##",
    "*#2*12*-#1##",
  ]) {
    assert.ok(!EXPORT_ASCII_BUS_FRAME_RE.test(rejected), `expected dashed secret/malformed frame rejected: ${rejected}`);
  }
});

test("Export Trace and Copy Trace scrub sensitive bus frames and preserve bare *#<WHO>## queries", async () => {
  const { card, downloads } = freshCard({ model: "F461" });
  card._frames = [
    { ...frame("*5*36#654321*0##", { who: "5", where: "0" }), what: "36#654321" },
    frame("*#13**10*192*168*42*99##", { who: "13", where: "" }),
    frame("*#13**12*00*03*50*ab*cd*ef##", { who: "13", where: "" }),
    frame("*#13**27*CasaRossi##", { who: "13", where: "" }),
    frame("*#1001*10*13*5234376##", { who: "1001", where: "10" }),
    frame("*#987654##", { who: null, where: null }),
    frame("*#1013##", { who: "1013", where: null }),
    frame("*1*1*12##", { who: "1", where: "12" }),
  ];

  // Copy Trace markdown payload
  const md = card._generateDiagnosticPayload();
  assert.ok(md.includes("*5*36#0*0##"));
  assert.ok(md.includes("*#13**10*0*0*0*0##"));
  assert.ok(md.includes("*#13**12*0*0*0*0*0*0##"));
  assert.ok(md.includes("*#13**27*0##"));
  assert.ok(md.includes("*#1001*10*13*0##"));
  assert.ok(md.includes("*#REDACTED##"));
  assert.ok(md.includes("*#1013##"));
  assert.ok(md.includes("*1*1*12##"));
  for (const secret of ["654321", "192*168*42*99", "ab*cd*ef", "CasaRossi", "5234376", "987654"]) {
    assert.ok(!md.includes(secret), `Copy Trace leaked secret: ${secret}`);
  }

  // Export Trace JSON payload
  await card._handleExportTrace();
  const { payload } = downloads.at(-1);
  assert.deepEqual(
    payload.frames.map((f) => f.raw),
    [
      "*5*36#0*0##",
      "*#13**10*0*0*0*0##",
      "*#13**12*0*0*0*0*0*0##",
      "*#13**27*0##",
      "*#1001*10*13*0##",
      "*#REDACTED##",
      "*#1013##",
      "*1*1*12##",
    ]
  );
  assert.equal(payload.frames[0].what, null);
  assert.equal(payload.frames[5].who, null);
  const serialized = JSON.stringify(payload);
  for (const secret of ["654321", "192*168*42*99", "ab*cd*ef", "CasaRossi", "5234376", "987654"]) {
    assert.ok(!serialized.includes(secret), `Export Trace leaked secret: ${secret}`);
  }
});

test("static button label toggles write textContent rather than innerHTML", async () => {
  const { card, el } = freshCard();
  card._setTracing(true);
  assert.equal(el("btn-trace").textContent, "⏹ Stop Trace");
  assert.equal(el("btn-trace").innerHTML, "");
  card._refreshExportLabel();
  assert.equal(el("btn-export").textContent, "💾 Export Trace");
  assert.equal(el("btn-export").innerHTML, "");
  assert.equal(el("btn-report").textContent, "📋 Copy Trace");
  assert.equal(el("btn-report").innerHTML, "");
});
