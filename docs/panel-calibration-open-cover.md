# Opening a cover's Calibration card from another tab

The Calibration tab (WHO 2 covers) shows each timed cover's card (its details: times and precision, profile and values, last
calibration) in its own overlay. Another tab of the panel (such as Profiles or Devices) or the panel shell's URL deep-link
router (`#1109`) can open that card for a given cover.

In `v2.1.0`, `MyHomePanel._applyCalibrationDeepLink` (`custom_components/myhome/frontend/panel/myhome-panel.js`) calls
`calibrationTab.requestCover(...)` with `{ replace: true, returnTo }` whenever a user opens a timed cover device link or
cutoff Repair deep-link (`/myhome?entry_id=<entry_id>&tab=calibration&cover=<entity_id>`). Wiring an additional button from
the Devices or Profiles tab through `panel._openCalibrationCover(...)` remains optional for those tabs.

## Calibration tab

```js
calibrationTab.requestCover(entryId, entityId, { returnTo = null, replace = false } = {}) // → boolean
```

- `entryId`: the gateway's config entry id; `entityId`: the cover's entity id.
- The card opens as soon as the tab has read that gateway (immediately if it already has). It is the same card a tap on
  the cover's row opens, in the same overlay, with the same actions.
- `returnTo` (optional function) is called once, with no arguments, when the card and anything opened from it
  (*Change profile*, a calibration flow) have closed and the Calibration list is shown again (for example, deep-link
  routing uses `returnTo` to strip `?cover=` and clean up the synthetic history layer on close). It is not called if the
  cover is not in the tab (unknown, removed, or a cover with a position sensor) or if the tab is cleared first.
- With `replace: false` (the default), returns `false` and does nothing while the tab already shows something over its
  list: a wizard, an open session, a card, *Change profile*, or a modal dialog. A request is never queued behind them,
  so a card never opens by surprise later.
- With `replace: true` (used by `#1109` deep-link routing after `leaveWizardForNavigation({ keepLayer: true })`), an
  open modal dialog or *Change profile* sheet is closed and an open cover card switches in place to the requested cover
  (updating `returnTo`), while still returning `false` if the tab is currently in wizard mode (`_mode.kind !== "list"`).
- A request survives the tab's own reset when the panel shows the tab right after it, as long as the gateway is shown.
- Known limit: the tab shows one gateway's covers at a time. For a cover of a gateway other than the one shown,
  `requestCover` returns `true` but nothing opens yet: the request waits until that gateway is shown in the tab.

## Panel shell

```js
panel._openCalibrationCover(entity, options) // → boolean
```

The twin of `_openCalibrationWizard`: it switches to the Calibration tab of WHO 2 (the single-category view included),
calls `requestCover(entity.entry_id, entity.entity_id, options)` and scrolls the tab into view. `entity` is an entity of
the panel's inventory; `options` is passed through (`{ returnTo, replace }`). It returns what `requestCover` returned.

## What it does not do

It reads and writes nothing: the card loads the same overview as the list. It does not change the Profiles or Devices
tabs, their dialogs or their controls.

Tests: `tests/frontend/calibration-shell.test.mjs`, `tests/frontend/panel-deep-links.test.mjs`.
