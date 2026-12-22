# Architecture & Anti-Drift Safeguards

This document explains the architectural separation between the **`OWNd`** OpenWebNet protocol library and the **`MyHOME`** Home Assistant custom integration, along with the multi-tiered **Anti-Drift Sentinel System** designed to ensure both codebases never diverge.

---

## 1. Architectural Overview: The Split Model

Starting with **MyHOME v2.0** and **OWNd 2.0**, the OpenWebNet protocol stack and the Home Assistant integration are cleanly decoupled into two dedicated repositories:

```mermaid
graph TD
    subgraph "Core Protocol Layer (OWNd)"
        A[OWNd Python Library] --> A1[OpenWebNet Frame Encoders / Decoders]
        A --> A2[Socket & Transport Handlers]
        A --> A3[Authentication Nonce / HMAC / SHA-256]
        A --> A4[Hardware Gateway Profiles]
        A --> A5[Event / Command Session Schedulers]
    end

    subgraph "Home Automation Layer (MyHOME)"
        B[MyHOME Integration] --> B1[Config Flow & Options UI]
        B --> B2[Platform Entities Light, Climate, Cover, Sensor, etc.]
        B --> B3[HA Device & Entity Registries]
        B --> B4[Diagnostics & In-Band Bus Monitor WebSocket]
    end

    A -->|Published via PyPI: OWNd==2.1.1b1| B
```

### Why Decouple?
1. **Single Source of Truth**: Protocol decoding, dimension parsing, and frame syntax rules exist in one authoritative library rather than duplicated or vendored across multiple projects.
2. **Reusability**: Other automation frameworks, standalone CLI tools, diagnostic bridges, and testing scripts can leverage `OWNd` without pulling in Home Assistant dependencies.
3. **Independent Release Cadence**: Protocol fixes and newly decoded WHO dimensions can be tested and released on PyPI independently.

---

## 2. The Drift Problem

When a core protocol library and a downstream consumer live in separate repositories, three critical divergence risks arise:

1. **Breaking Contract Changes**: A parameter change, field renaming, or return type modification in `OWNd` passes all `OWNd` unit tests but breaks `MyHOME` entities or listeners.
2. **Parser Regressions**: A change to a regular expression or frame parsing logic in `OWNd` causes downstream entity state updates or device triggers to silently fail.
3. **Dependency Desynchronization**: `MyHOME` pins a specific release in `manifest.json`, but development branches assume newer unreleased features (or vice versa).

To permanently prevent these issues, the project implements a **3-Pillar Anti-Drift Architecture**.

---

## 3. The 3-Pillar Anti-Drift Architecture

```mermaid
graph TD
    subgraph "Pillar 1: Shift-Left Downstream Canary (OWNd)"
        O1[OWNd PR or Commit] --> O2[Build Candidate OWNd Wheel]
        O2 --> O3[Checkout MyHOME integration]
        O3 --> O4[Run full MyHOME 12,046-test suite]
        O4 -->|Any failure| O5[Block OWNd PR from Merging]
        O4 -->|All green| O6[Allow OWNd Merge]
    end

    subgraph "Pillar 2: Upstream Canary CI (MyHOME)"
        M1[Weekly Cron Mon 05:00 UTC + Push/PR] --> M2[Test pinned, latest & git+master OWNd]
        M2 --> M3[Run MyHOME Smoke & Golden Superset Sync]
        M3 -->|Alert on failure| M4[Proactive Warning Before PyPI Release]
    end

    subgraph "Pillar 3: Automated Release Bump"
        R1[OWNd PyPI Release] --> R2[repository_dispatch Webhook]
        R2 --> R3[Auto-Bump manifest.json & PR in MyHOME]
    end
```

### Pillar 1: Downstream Integration Canary in `OWNd` (Shift-Left Sentinel)

The most effective safeguard is **Shift-Left Testing**: stopping breaking changes before they are ever merged into `OWNd`.

In `OpenWebNet-HA/OWNd/.github/workflows/ci.yml`, every PR and push to `master` triggers a downstream verification job:

- The runner builds and installs the candidate `OWNd` wheel.
- It clones the active branch of `OpenWebNet-HA/MyHOME` (`master` or `chore/release-*`).
- It runs the complete automated unit test suite of `MyHOME` (12,046 tests) with **strict 100.0% line coverage enforcement**.

> [!IMPORTANT]
> A pull request to `OWNd` **cannot merge** if it breaks any behavior, parser, or assumption in `MyHOME`.

---

### Pillar 2: Upstream Canary CI in `MyHOME` (Weekly & Push/PR Sentinel)

To detect upstream changes before they are tagged and released to PyPI, `MyHOME` runs an automated smoke and corpus-sync workflow (`.github/workflows/ownd-smoke.yml`):

- Runs weekly every Monday at 05:00 UTC (`cron: "0 5 * * 1"`), on pushes and pull requests across `master`, `chore/release-*`, and `feat/*` branches, and on manual `workflow_dispatch`.
- Exercises a 3-target matrix (`pinned`, `latest` PyPI release, and cutting-edge `dev` head):
  ```bash
  pip install git+https://github.com/OpenWebNet-HA/OWNd.git@master
  ```
- Runs `scripts/run_ownd_smoke.py` and enforces Cross-Repo Golden Corpus Staged-Superset Sync (`scripts/sync_golden_corpus.py --check`). If an unreleased commit in `OWNd` triggers a deprecation warning, behavioral divergence, or corpus mismatch, the team is alerted immediately.

---

### Pillar 3: Release Auto-Bump & Pin Enforcer

To keep production and development dependencies in lock-step:

1. **Strict Version Pinning**:
   `custom_components/myhome/manifest.json` pins exact releases:
   ```json
   {
     "requirements": [
       "OWNd==2.1.1b1"
     ]
   }
   ```
2. **PyPI Release Webhook**:
   When `OWNd` tags and publishes a new release to PyPI (e.g. `2.0.0b7`), a GitHub Actions `repository_dispatch` event notifies `MyHOME`. A dedicated workflow automatically updates `manifest.json`, regenerates the lockfile/specs, verifies 100% coverage, and opens a pre-validated PR.

---

## 4. Test Coverage & Quality Enforcers

Both repositories enforce automated zero-tolerance quality gates:

| Quality Gate | Standard | Enforced By |
|---|---|---|
| **Statement Coverage** | **Strict 100.0%** (0 missing lines across all integration modules) | `pytest --cov --cov-report=term-missing` |
| **Linting & Formatting** | **0 Ruff Violations** | `ruff check .` |
| **Home Assistant Standards** | **Gold / Platinum Scale** | `scripts/verify_ha_standards.py` |
| **Canonical Golden Corpus & Staged-Superset Sync** | **`MyHOME >= OWNd`** (520 schema-validated fixtures across 22 subsystem files including `who99_openzigbee.yaml`; 0 missing `OWNd` IDs, 0 divergent shared IDs, 0 raw-frame collisions, non-mutating `--check`) | `tools/golden/validate_corpus.py --check` & `scripts/sync_golden_corpus.py --check` |
| **Trace-to-Golden Structural Shape Ratchet** | **0 New Uncovered Trace Shapes** (every frame shape in the JSON traces under `tests/fixtures/` is covered by `tests/golden/corpus.json` or listed in a monotonically shrinking legacy baseline capped at 258 entries; Encyclopedia evidence is checked only with `--encyclopedia-evidence`) | `tools/golden/check_trace_shape_coverage.py` |
| **Upstream Compatibility** | `dev`, `beta`, `stable` | `.github/workflows/ha-upstream-compat.yml` |

By combining Shift-Left testing in `OWNd` with nightly canary builds and automated release bumping in `MyHOME`, protocol drift is structurally impossible.

---

## 5. Translation Lifecycle & Localization Anti-Drift (Crowdin)

Translation catalogs (`custom_components/myhome/translations/`) are subject to two common failure modes in Home Assistant custom components:

1. **Schema & String Drift**: Modifying `strings.json` without updating `en.json`, or having lingering orphaned keys in community locales (`nl`, `fr`, `it`) when features are deprecated.
2. **Translation Decay**: Non-English catalogs falling behind the English source over time.

### Single Source of Truth & Developer Workflow

* **Why two English files?**: While standard Home Assistant custom integrations only require `translations/en.json` at runtime, MyHOME adopts the Home Assistant core convention of maintaining `custom_components/myhome/strings.json` as the human-authored source of truth. `translations/en.json` is the compiled runtime and Crowdin distribution file. Maintaining both satisfies Quality Scale Gold rule `entity-translations` and provides a clean build-target for Crowdin.
* **Developer Workflow**: Developers only edit `strings.json`. Never edit `translations/en.json` manually.
* **Synchronizer Tool (`scripts/manage_translations.py`)**:
    * `python scripts/manage_translations.py sync-en`: Compiles and aligns `translations/en.json` from `strings.json` with standard formatting.
    * `python scripts/manage_translations.py prune`: Scans all non-English translation catalogs and prunes obsolete keys no longer present in `strings.json`.
    * `python scripts/manage_translations.py status`: Reports coverage percentages, missing keys, and orphaned key counts across all locales.
    * `python scripts/manage_translations.py check`: Strict sentinel run in CI (`quality-scale.yml`) verifying both `en.json` synchronization and 0 orphaned keys.
* **Architectural Enforcer**: `scripts/verify_ha_standards.py` validates deep structural equality between `strings.json` and `translations/en.json` under Quality Scale Gold rule `entity-translations`.

### Crowdin Integration & Continuous Localization
Community translations are managed through **Crowdin** and synchronized via `.github/workflows/crowdin.yml`:

* **Required Repository Secrets & Settings**:
    * `CROWDIN_PROJECT_ID`: The numeric Crowdin project identifier.
    * `CROWDIN_PERSONAL_TOKEN`: A Crowdin Personal Access Token with project/translation permissions.
    * `CROWDIN_GH_TOKEN` *(optional, recommended)*: A fine-grained GitHub PAT scoped solely to `OpenWebNet-HA/MyHOME` (`Contents: Read and write`, `Pull requests: Read and write`). When set, `crowdin/github-action` uses it via `GH_TOKEN` so automated translation PRs immediately trigger all required status checks on `master`; when omitted, the workflow falls back to `GITHUB_TOKEN` (requiring a maintainer to close and reopen the PR to run required checks).
    * **Workflow PR Permission**: Enable **Settings → Actions → General → Workflow permissions → "Allow GitHub Actions to create and approve pull requests"**.
* **One-Time Translation Seeding**: On initial repository setup, maintainers trigger `workflow_dispatch` with `upload_sources: true`, `upload_translations: true`, and `download_translations: false`. The workflow passes `auto_approve_imported: true` and `import_eq_suggestions: true` during seeding so existing `nl.json`, `fr.json`, and `it.json` translations — including terms identical to English such as `MyHOME`, `Gateway`, `Password`, and `Port` — are imported as approved strings.
* **Push to Branch (`master`)**: Pushing changes to `strings.json` or `en.json` on `master` automatically uploads updated English sources to Crowdin.
* **Scheduled / Dispatch Pull Requests**: Weekly scheduled jobs (Sundays at 02:00 UTC) download only complete catalogs (`skip_untranslated_files: true`) with `export_only_approved: true` and `skip_untranslated_strings: false`. Skipping incomplete files prevents partially translated new languages from failing the strict 100% key-parity CI gate (`scripts/manage_translations.py check` and `scripts/verify_ha_standards.py`), while `crowdin.yml` maps Home Assistant's regional/script codes (`en-GB`, `es-419`, `pt-BR`, `sr-Latn`, `zh-Hans`, `zh-Hant`) so regional locales never collide with base files like `en.json`. Downloads push to `l10n_crowdin_v2` and open clean PRs targeting `master`.


