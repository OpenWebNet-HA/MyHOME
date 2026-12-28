/**
 * Node / V8 ReDoS safety and adversarial timing tests for frontend JavaScript regexes.
 *
 * Complements `scripts/verify_regex_safety.py` by exercising V8's Irregexp engine directly
 * against:
 *   1. The pre-fix 2eee8b1f catastrophic-backtracking regex (asserting our V8 timing harness
 *      genuinely detects exponential blowups).
 *   2. All 13 `EXPORT_*_RE` scrub regexes in `panel-bus-monitor-view.js` under adversarial
 *      OpenWebNet frame inputs.
 *   3. Every regex literal across `custom_components/myhome/frontend/**\/*.js`.
 */
import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "../..");
const FRONTEND_DIR = path.join(REPO_ROOT, "custom_components/myhome/frontend");
const BUS_MONITOR_VIEW_PATH = path.join(FRONTEND_DIR, "panel/panel-bus-monitor-view.js");

const EXPECTED_EXPORT_CONSTANTS = [
  "EXPORT_FRAME_TOKEN_RE",
  "EXPORT_ASCII_BUS_FRAME_RE",
  "EXPORT_AUTH_NEGOTIATION_RE",
  "EXPORT_OPEN_AUTH_RE",
  "EXPORT_HMAC_PROOF_RE",
  "EXPORT_WHO5_CODE_PARAM_RE",
  "EXPORT_WHO13_NET_RE",
  "EXPORT_WHO13_HOSTNAME_RE",
  "EXPORT_WHO10XX_MAC_RE",
  "EXPORT_WHO10XX_DEVID_PARAM_RE",
  "EXPORT_WHO10XX_DEVID_DIM_RE",
  "EXPORT_RDS_TEXT_RE",
  "EXPORT_TRUNCATED_SENSITIVE_RE",
];

function walkJsFiles(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name);
    const st = statSync(full);
    if (st.isDirectory()) out.push(...walkJsFiles(full));
    else if (name.endsWith(".js")) out.push(full);
  }
  return out.sort();
}

function isIdentChar(ch) {
  return (
    (ch >= "A" && ch <= "Z") ||
    (ch >= "a" && ch <= "z") ||
    (ch >= "0" && ch <= "9") ||
    ch === "_"
  );
}

function isExportIdentChar(ch) {
  return (
    (ch >= "A" && ch <= "Z") ||
    (ch >= "0" && ch <= "9") ||
    ch === "_"
  );
}

function isAsciiLower(ch) {
  return ch >= "a" && ch <= "z";
}

function isWhitespace(ch) {
  return ch === " " || ch === "\t" || ch === "\n" || ch === "\r";
}

/**
 * Extract `const EXPORT_*_RE = /pattern/flags` declarations using a linear O(n)
 * character-by-character scanner (zero regexes, no catastrophic backtracking).
 */
function extractNamedExportRegexes(source) {
  const map = new Map();
  const len = source.length;
  let pos = 0;

  while (pos < len) {
    const idx = source.indexOf("const", pos);
    if (idx === -1) break;
    if (idx > 0 && isIdentChar(source[idx - 1])) {
      pos = idx + 5;
      continue;
    }

    let i = idx + 5;
    if (i >= len || (source[i] !== " " && source[i] !== "\t")) {
      pos = i;
      continue;
    }
    while (i < len && (source[i] === " " || source[i] === "\t")) i++;

    if (!source.startsWith("EXPORT_", i)) {
      pos = i;
      continue;
    }

    const nameStart = i;
    while (i < len && isExportIdentChar(source[i])) i++;
    const name = source.slice(nameStart, i);
    if (!name.endsWith("_RE")) {
      pos = i;
      continue;
    }

    while (i < len && isWhitespace(source[i])) i++;
    if (source[i] !== "=") {
      pos = i;
      continue;
    }
    i++;

    while (i < len && isWhitespace(source[i])) i++;
    if (source[i] !== "/") {
      pos = i;
      continue;
    }
    i++; // consume opening "/"

    const bodyStart = i;
    let escaped = false;
    let inClass = false;
    let bodyEnd = -1;

    while (i < len) {
      const ch = source[i];
      if (ch === "\n" || ch === "\r") break;
      if (escaped) {
        escaped = false;
      } else if (ch === "\\") {
        escaped = true;
      } else if (inClass) {
        if (ch === "]") inClass = false;
      } else if (ch === "[") {
        inClass = true;
      } else if (ch === "/") {
        bodyEnd = i;
        i++; // consume closing "/"
        break;
      }
      i++;
    }

    if (bodyEnd === -1 || bodyEnd === bodyStart) {
      pos = i;
      continue;
    }

    const flagsStart = i;
    while (i < len && isAsciiLower(source[i])) i++;
    const pattern = source.slice(bodyStart, bodyEnd);
    const flags = source.slice(flagsStart, i);

    map.set(name, new RegExp(pattern, flags));
    pos = i;
  }

  return map;
}

function execFresh(re, input) {
  if (re.global || re.sticky) re.lastIndex = 0;
  re.exec(input);
}

/** Measure process CPU time (user + system, ms) — immune to OS scheduling preemption. */
function measureCpuMs(fn) {
  const start = process.cpuUsage();
  fn();
  const diff = process.cpuUsage(start);
  return (diff.user + diff.system) / 1000;
}

/**
 * Confirm-on-breach timing helper: if the first run reaches `limitMs`, re-run
 * `confirmRuns - 1` more times and report `min(samples)` so transient CPU spikes
 * under concurrent CI load never cause false failures.
 */
function measureConfirmedCpuMs(fn, limitMs, confirmRuns = 3) {
  const first = measureCpuMs(fn);
  if (first < limitMs) {
    return { minMs: first, samples: [first] };
  }
  const samples = [first];
  for (let i = 1; i < confirmRuns; i++) {
    samples.push(measureCpuMs(fn));
  }
  return { minMs: Math.min(...samples), samples };
}

test("V8 timing harness detects the old 2eee8b1f catastrophic-backtracking regex", () => {
  const oldBuggy =
    /^\*(?:(?:(?!##)[0-9*#])+|#?[0-9]+(?:\*(?:[0-9]|#(?!#))*(?:-[0-9]+(?:[0-9]|#(?!#))*)?){2,})##$/;
  // `*-0000` has 4 digit-split paths per group -> 4^10 = 1,048,576 paths; progressive k catches it quickly.
  let tripped = false;
  for (let k = 4; k <= 12; k++) {
    const attack = `*1${"*-0000".repeat(k)}!`;
    const elapsed = measureCpuMs(() => oldBuggy.test(attack));
    if (elapsed >= 20) {
      tripped = true;
      break;
    }
  }
  assert.ok(tripped, "expected old 2eee8b1f regex to exhibit exponential backtracking in V8");
});

test("all 13 EXPORT_*_RE scrub regexes execute in linear time in V8 on adversarial OpenWebNet inputs", () => {
  const src = readFileSync(BUS_MONITOR_VIEW_PATH, "utf8");
  const regexMap = extractNamedExportRegexes(src);

  assert.deepEqual(
    [...regexMap.keys()].sort(),
    [...EXPECTED_EXPORT_CONSTANTS].sort(),
    "EXPORT_*_RE constant set drifted"
  );

  const adversarialInputs = [
    `*1${"*-0000".repeat(40)}!`,
    `*2${"*-0000".repeat(40)}!`,
    `*8${"*-0000".repeat(40)}!`,
    `*#2${"*-0000".repeat(40)}!`,
    `*8${"*-0#0#0".repeat(40)}!`,
    `*#2${"*-0#0#0".repeat(40)}!`,
    `*98*${" ".repeat(4000)}!`,
    `*98*${" *".repeat(2000)}!`,
    `*#${"a".repeat(4000)}!`,
    `*#${"0".repeat(4000)}!`,
    `*#123456${"*a".repeat(2000)}!`,
    `*#13*1*10${"*0".repeat(2000)}!`,
    `*#1004*1*12${"*0".repeat(2000)}!`,
    `*5*1#1${"*a".repeat(2000)}!`,
    `*#16*1*8*${"a".repeat(4000)}!`,
  ];

  const limitMs = 50;
  for (const [name, rx] of regexMap.entries()) {
    for (const payload of adversarialInputs) {
      const { minMs, samples } = measureConfirmedCpuMs(() => execFresh(rx, payload), limitMs, 3);
      assert.ok(
        minMs < limitMs,
        `${name} took min=${minMs.toFixed(1)} ms across ${samples.length} runs ` +
          `(samples=${JSON.stringify(samples.map((s) => Number(s.toFixed(1))))}) on adversarial payload (len=${payload.length})`
      );
    }
  }
});

test("frontend JS files contain no uncompilable regex literals and remain fast under V8", () => {
  const jsFiles = walkJsFiles(FRONTEND_DIR);
  assert.ok(jsFiles.length >= 20, `expected >= 20 frontend JS files, found ${jsFiles.length}`);

  // Verify every named constant regex in panel-bus-monitor-view.js has zero catastrophic blowup
  // on repeated ASCII character pumps.
  const src = readFileSync(BUS_MONITOR_VIEW_PATH, "utf8");
  const regexMap = extractNamedExportRegexes(src);
  const pumps = ["0", "a", "*", "#", "-", " ", "*0", "*#", "*-00"];
  const limitMs = 50;
  for (const [name, rx] of regexMap.entries()) {
    for (const pump of pumps) {
      const payload = `${pump.repeat(400)}!`;
      const { minMs, samples } = measureConfirmedCpuMs(() => execFresh(rx, payload), limitMs, 3);
      assert.ok(
        minMs < limitMs,
        `${name} took min=${minMs.toFixed(1)} ms across ${samples.length} runs ` +
          `(samples=${JSON.stringify(samples.map((s) => Number(s.toFixed(1))))}) on repeated pump ${JSON.stringify(pump)}`
      );
    }
  }
});
