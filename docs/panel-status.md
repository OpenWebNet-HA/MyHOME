# Administration panel: implementation and validation status

The MyHOME administration panel ([PR #374](https://github.com/OpenWebNet-HA/MyHOME/pull/374))
and its upstream follow-up PRs
([#1077](https://github.com/OpenWebNet-HA/MyHOME/pull/1077),
[#1085](https://github.com/OpenWebNet-HA/MyHOME/pull/1085),
[#1091](https://github.com/OpenWebNet-HA/MyHOME/pull/1091),
[#1101](https://github.com/OpenWebNet-HA/MyHOME/pull/1101),
[#1109](https://github.com/OpenWebNet-HA/MyHOME/pull/1109),
[#1114](https://github.com/OpenWebNet-HA/MyHOME/pull/1114),
[#1116](https://github.com/OpenWebNet-HA/MyHOME/pull/1116),
[#1118](https://github.com/OpenWebNet-HA/MyHOME/pull/1118),
[#1137](https://github.com/OpenWebNet-HA/MyHOME/pull/1137),
[#1151](https://github.com/OpenWebNet-HA/MyHOME/pull/1151), and
[#1159](https://github.com/OpenWebNet-HA/MyHOME/pull/1159)) are **shipped in
`v2.1.0`** on `master`.
Panel asset version: **0.43.0** (`PANEL_VERSION` in `custom_components/myhome/panel.py`).

This page is the current implementation and validation status reference for
`v2.1.0`. Versioned notes and mockup tables in older guides
describe their stated historical baselines.

## Implemented in `v2.1.0`

| Area | Current behaviour |
| --- | --- |
| Administration | Configure entry point, optional global sidebar shortcut, gateway selection cards, dedicated **Gateway & hub** utility grouping (`#1085`), WHO inventory with **All** / category pills and search auto-expansion (`#1085`), native names/areas, and integrated per-gateway Bus Monitor with trace persistence across tab switches and refreshes (`#1085`). |
| Deep-links & retired buttons (`#1109`) | Gateway devices expose `homeassistant://myhome?entry_id=...`; timed WHO 2 cover devices expose `homeassistant://myhome?entry_id=...&tab=calibration&cover=...` (multi-unit OpenZigBee shutter devices with multiple enabled timed units link to `tab=calibration`), and cutoff Repair dialogs link to the root-relative `/myhome?entry_id=...&tab=calibration&cover=...` path (required by Home Assistant's `ha-markdown` sanitizer). Retired `button.<cover>_calibrate_travel_time` and `button.<gateway>_calibrate_all_covers` entities are automatically pruned on startup/reload while `myhome.calibrate_cover` and `myhome.stop_cover_calibration` remain available for automations. |
| WHO 2 navigation | Devices, Profiles and Calibration; the Calibration tab owns profile assignment and unlinking. |
| Calibration view | One suggested action per cover, an Overview/Details dialog, local travel/slat editing, a shared Change profile sheet, stale-revision refresh, filter-chip refit and 44 px touch targets on `Sort by` (`#1091`). |
| Basic calibration | Guided opening/closing runs and, when applicable, a separate lift-off step for slats. A tape measure is not required for this path. |
| Tape refinement | Geometry measurements and a positioning check, including refinement using saved times (`keep_times`). Times measured on the source cover are preserved when its reference travel is corrected. |
| Profile persistence, WHO 14 & cutoff guards | Revision checks, atomic storage, and unload save-in-flight protection (`#1114`); a shared profile can be updated only from its source cover (follower calibration creates its own profile). Orphan cover references are pruned safely while protecting registered disabled covers (`#1085`). Hardened whole-minute configurator cutoff detection (including `M >= 2` timer windows, `#1114`) and panel-governed cutoff Repair clearing (`#1077`), WHO 14 panel calibration start/refusal and mid-session lock interruption guards, shared-bus `WHO = 2` calibration delegation, and `myhome.stop_cover_calibration` hardening (`#1114`), plus nonlinear restore and stop-before-move handling (`#1116`). |
| Shared save | Preview requested on arrival at review. Save is disabled until the current preview is available; Retry refreshes a refused preview without saving. A fresh tap saves, with explicit impact or unchanged-followers wording, revision-locked saves past unrelated edits (`#1091`), and save-in-flight close coordination (`#1101`). |
| Unified exit & recovery (`#1091`, `#1101`) | Every wizard exit door (header **✕**, Escape, Back, tab/gateway switch, or leaving to another Home Assistant page) routes through one guarded exit table with immediate Stop priority, a 10-second wait ceiling, control-epoch protection against stale cancels, and **10-minute maximum suspended-session retention** (`ABSENT_LEASE_SECONDS = 600`) when left without its owner. |
| Accessibility, mobile & browser support | Responsive sheets/dialogs, layered module loading for Safari, full truncated cover name in the steps sheet, instructions matching the actual measurement order, WCAG 2.1 AA (`>= 4.5:1`) contrast across light and dark themes (`#1085`), normalized English/Italian locale handling (`#1085`), and deterministic keyboard/view listener teardown with `WeakRef` calibration view cleanup (`#1118`). |

The Calibration tab measures one cover at a time. Its former **Calibrate in
sequence** entry was removed; the existing profile-dialog batch measurement
remains separate. Basic/tape calibration saves to a new profile or an eligible
shared profile, not to a cover-only calibration destination.

## Merged work

### Upstream integration (`OpenWebNet-HA/MyHOME`, `v2.1.0`)

| PR | Delivered |
| --- | --- |
| [#374](https://github.com/OpenWebNet-HA/MyHOME/pull/374) | Dedicated MyHOME administration panel shipped in `v2.1.0` (consolidating fork PRs `#15`–`#24`, upstream `#977` alignment, and updated Figma cover illustrations). |
| [#1077](https://github.com/OpenWebNet-HA/MyHOME/pull/1077) | Hardened cover cutoff calibration guards, panel-governed cutoff Repair clearing, gateway-wide panel calibration contention guards, and panel-targeted cutoff Repair links. |
| [#1085](https://github.com/OpenWebNet-HA/MyHOME/pull/1085) | Preserved Bus Monitor trace across tab switches and refreshes (500-frame UI buffer), WCAG 2.1 AA contrast across light/dark themes, **Gateway & hub** grouping, **All** category pill with search auto-expansion, locale normalization, and orphan cover-profile cleanup. |
| [#1091](https://github.com/OpenWebNet-HA/MyHOME/pull/1091) | Calibration tab `#374` review follow-ups: motor stop before leaving, refused-start retries, revision-locked saves past unrelated edits, stale-revision refresh, filter-chip refit, and 44 px touch targets. |
| [#1101](https://github.com/OpenWebNet-HA/MyHOME/pull/1101) | Unified wizard exit flow (single exit table across all close/navigation doors, immediate Stop priority, 10 s wait ceiling, control-epoch cancel guard, save-in-flight close coordination) and 10-minute maximum suspended-session retention (`ABSENT_LEASE_SECONDS = 600`). |
| [#1109](https://github.com/OpenWebNet-HA/MyHOME/pull/1109) | Replaced legacy cover calibration buttons with `homeassistant://myhome?...` gateway, timed cover, and multi-unit OpenZigBee device links plus `/myhome?...` cutoff Repair deep-links, panel URL query routing, and synthetic history-layer cleanup. |
| [#1114](https://github.com/OpenWebNet-HA/MyHOME/pull/1114) | Dedicated panel calibration session WHO 14 start/refusal and mid-session lock interruption guards, shared-bus `WHO = 2` calibration delegation, unload save-in-flight awaiting, `M >= 2` multi-minute cutoff window sync, and `myhome.stop_cover_calibration` hardening. |
| [#1116](https://github.com/OpenWebNet-HA/MyHOME/pull/1116) | Cover runtime hardening for nonlinear restore (`tilt` / relay-hold), `slat_tilt` `is_closed` preservation, and stop-before-nonlinear-move handling. |
| [#1118](https://github.com/OpenWebNet-HA/MyHOME/pull/1118) | Panel frontend lifecycle hygiene: deterministic `followKeyboard` listener teardown, `WeakRef`-backed calibration view registry cleanup, and scoped `<myhome-bus-card>` compatibility registration and versioning. |
| [#1137](https://github.com/OpenWebNet-HA/MyHOME/pull/1137) | Hardened cutoff Repairs root-relative `/myhome?...` deep-links, fixed cached `<myhome-panel>` warm re-attach `_start()` ordering and `popstate` reconnect layer management, and verified `panel-tests` CI gates. |
| [#1151](https://github.com/OpenWebNet-HA/MyHOME/pull/1151) | Scoped pending cover deep-link synthetic history layer pops to the exact URL and cold mounts, preventing URL-sync `popstate` Back-button traps. |
| [#1159](https://github.com/OpenWebNet-HA/MyHOME/pull/1159) | Listed Home Assistant disabled covers that still reference a shared travel profile in the Calibration tab and allowed unlinking them cleanly so unused profiles can be deleted. |

### Fork development history (`xtimmy86x/MyHOME`, consolidated into `#374`)

All PR numbers in this table refer to `xtimmy86x/MyHOME`, merged prior to upstream `#374`
(starting from `feat/myhome-sidepanel` through
[`60c40ed8`](https://github.com/xtimmy86x/MyHOME/commit/60c40ed8e2bb530c3b55f716d67714acd2fd4750)
and upstream `chore/release-2.0.1` through
[`35467360`](https://github.com/OpenWebNet-HA/MyHOME/commit/354673602b5c5e64fc27a1ff659c2a694361b4ec)):

| PR | Delivered |
| --- | --- |
| [#15](https://github.com/xtimmy86x/MyHOME/pull/15), [#16](https://github.com/xtimmy86x/MyHOME/pull/16) | Gateway status-reply handling and calibration backend: basic measurement, saved-time refinement, precision/evidence and monitor-copy correlation. |
| [#17](https://github.com/xtimmy86x/MyHOME/pull/17), [#18](https://github.com/xtimmy86x/MyHOME/pull/18) | Panel module loading, Calibration tab, wizard and Change profile. |
| [#19](https://github.com/xtimmy86x/MyHOME/pull/19), [#20](https://github.com/xtimmy86x/MyHOME/pull/20) | Preserve source timings, contain session-event failures, recover from refused starts and retry profile assignment. |
| [#21](https://github.com/xtimmy86x/MyHOME/pull/21) | Upstream `chore/release-2.0.1` integrated through `80657600`, preserving panel profiles, nonlinear timing and Dimension 10 promotion protections. |
| [#22](https://github.com/xtimmy86x/MyHOME/pull/22), [#23](https://github.com/xtimmy86x/MyHOME/pull/23) | Cover-name/measurement-order improvements and preview-before-save handling for shared profiles. |
| [#24](https://github.com/xtimmy86x/MyHOME/pull/24) | Upstream #975 integrated with sidepanel timing guards; installation test reported successful by the maintainer. |

[Fork #14](https://github.com/xtimmy86x/MyHOME/pull/14) remains the design discussion,
not a PR intended for merge.

## Validation evidence

- Every merged upstream PR in `v2.1.0` (`#374`, `#1077`, `#1085`,
  `#1091`, `#1101`, `#1109`, `#1114`, `#1116`, `#1118`, `#1137`, `#1151`, `#1159`) passed CI across backend pytest (100%
  line coverage), frontend JSDOM panel suites (including WCAG 2.1 AA contrast,
  Bus Monitor persistence, unified exit state matrices, and deep-link routing),
  strict typing, Ruff, hassfest, HACS validation, and Home Assistant
  architectural checks.
- Pre-merge `#977` alignment baseline: **9,245 backend tests** (plus 11 focused
  WHO 14 / concurrency tests) at **100% line coverage** (30,697 statements
  across 95 modules) and **1,026 frontend tests** on Python 3.14.10, Home
  Assistant 2026.10.4 and OWNd 2.0.2.
- The maintainer reported successful installation tests of fork PRs `#21` and
  `#24`; earlier contributor checks covered delayed/refused shared previews,
  retries, unchanged followers, simulated complete wizard paths, and the
  corrected source-travel case.
- Automated and simulated results do not by themselves establish positioning
  accuracy across every physical installation; combined real-hardware validation
  continues across field deployments.

## Remaining work and scope limits

1. **Ongoing physical validation:** continue validating basic
   calibration with/without slats, tape refinement, profile assignment/unlinking,
   source/follower behaviour, shared updates, Stop, reconnect, deep-link
   navigation, and intermediate-position accuracy across physical installations.
2. **Independent verification and preview-only flows:** the check performed inside
   geometry calibration is implemented. A separate check-only workflow is still
   follow-up work. The old path B profile-check and path C points-only designs
   remain development previews, disabled by default; assigning a profile through
   Change profile is implemented and must not be confused with those previews.

## References

- [MyHOME Administration Panel guide and version history](sidepanel.md)
- [Calibration UI: current behaviour and historical mockups](panel-calibration-screens.md)
- [Calibration session guide and historical protocol notes](cover-calibration.md)
- [Open a cover's Calibration view from another tab](panel-calibration-open-cover.md)
- [Coordination discussion #419](https://github.com/orgs/OpenWebNet-HA/discussions/419)
