"""Per-cover overrides and revision-bound shared profile impact previews."""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import voluptuous as vol
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .cover_geometry import geometry_impact, stamp_geometry
from .cover_profile_provenance import DIRECTIONS, evidence
from .cover_profiles import PROFILE, ProfileError, commit_profiles, snapshot
from .cover_settings import (
    KEYS,
    centimetres,
    clear_check,
    enter_slats,
    enter_travel,
    profile_times_changed,
    reference_profile,
    resolve,
    seconds,
    set_overrides,
)

OVERRIDE_PATCH = vol.All({vol.In(KEYS): vol.Any(None, seconds)}, vol.Length(min=1))


def shared_preview(store: Any, entity: Any, profile_id: str, profile: dict[str, Any], *, clear_overrides: tuple[str, ...] = (),
                   clears_checks: bool | None = None) -> dict[str, Any]:
    """Include every stored follower, even when its registry/runtime is absent.

    With `clears_checks` (a calibration's save: whether the profile's times change) each row says whether that
    cover loses its check (`loses_check`): another cover than the one saved, with a check stored.
    """
    target_unique = entity.unique_id if entity is not None else None
    previous = store.data["profiles"][profile_id]
    reference_before = resolve(profile=previous, native=None, overrides={}, default=None)
    reference_after = resolve(profile={**profile, "provenance": previous["provenance"]}, native=None, overrides={}, default=None)
    records = {record.unique_id: record for record in er.async_entries_for_config_entry(
        er.async_get(store.hass), store.entry_id) if record.domain == "cover" and record.platform == DOMAIN}
    followers = []
    for unique, assigned in store.data["assignments"].items():
        if assigned != profile_id:
            continue
        record, cover = records.get(unique), store.covers.get(unique)
        overrides = store.data["covers"].get(unique, {}).get("overrides", {})
        travel = store.data["covers"].get(unique, {}).get("travel_cm")
        remaining = {key: value for key, value in overrides.items()
                     if not (unique == target_unique and key in clear_overrides)}
        before = resolve(profile=previous, native=None, overrides=overrides, default=None, travel_cm=travel)
        after = resolve(profile={**profile, "provenance": previous["provenance"]}, native=None,
                        overrides=remaining, default=None, travel_cm=travel)
        if record is None:
            continue
        followers.append({
            **({"loses_check": bool(clears_checks) and unique != target_unique
                and store.data["covers"].get(unique, {}).get("check_cm") is not None} if clears_checks is not None else {}),
            "entity_id": record.entity_id,
            "name": record.name or record.original_name or record.entity_id,
            "available": bool(not record.disabled_by and cover and cover.available),
            "disabled": record.disabled_by is not None,
            **geometry_impact(before, after),
            "changes": {direction: {
                "before": before[direction]["value"],
                "after": after[direction]["value"],
                "scaled": after[direction]["scaled"],
                "overridden": direction in overrides and not (unique == target_unique and direction in clear_overrides),
                **({"override_removed": direction in overrides and unique == target_unique and direction in clear_overrides} if clear_overrides else {}),
            } for direction in DIRECTIONS},
        })
    # Bind confirmation to the exact proposal, gateway, target and saved revision.
    # Runtime motion/availability can change without invalidating the configuration.
    payload = [store.entry_id, target_unique, store.data["revision"], profile_id, profile, clear_overrides]
    token = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    keys = set(profile) | ({"reference_travel_cm"} if "reference_travel_cm" in previous else set()) | ({"geometry"} if "geometry" in previous else set())
    return {"revision": store.data["revision"], "profile_id": profile_id,
            **geometry_impact(reference_before, reference_after),
            "before": {key: previous.get(key) for key in keys}, "after": {key: profile.get(key) for key in keys},
            "followers": followers, "confirmation": token}


async def mutate_settings(hass: Any, store: Any, entry: Any, entity: Any, msg: dict[str, Any]) -> Any:
    """Called under the gateway lock after common target/ownership/revision checks."""
    data = copy.deepcopy(store.data)
    action = msg["action"]
    if action == "travel":
        if "travel_cm" not in msg:
            raise vol.Invalid("travel_cm is required")
        record = data["covers"].setdefault(entity.unique_id, {"overrides": {}})
        travel_before = record.get("travel_cm")
        if msg["travel_cm"] is None:
            record.pop("travel_cm", None)
        else:
            record["travel_cm"] = centimetres(msg["travel_cm"])
        set_overrides(data, entity.unique_id, record["overrides"])
        # A profile with a reference travel scales this cover's times to its own travel: another travel gives
        # it other times, and the stored check described the old ones.
        assigned = data["profiles"].get(data["assignments"].get(entity.unique_id))
        if (assigned is not None and assigned.get("reference_travel_cm") is not None
                and data["covers"].get(entity.unique_id, {}).get("travel_cm") != travel_before):
            clear_check(data, entity.unique_id)
        affected = [entity.unique_id]
    elif action == "manual_travel":
        # The travel entered on the cover's card; what it changes depends on the cover (`travel_edit`).
        if "travel_cm" not in msg:
            raise vol.Invalid("travel_cm is required")
        affected = enter_travel(data, entity.unique_id, msg["travel_cm"])
        if any(store.covers[unique].native_calibration_busy() for unique in affected if unique in store.covers):
            raise ProfileError("calibration_busy")
    elif action == "manual_slats":
        # What the card says of the cover's slats; only for a cover without a profile.
        if "slats" not in msg:
            raise vol.Invalid("slats is required")
        enter_slats(data, entity.unique_id, msg["slats"])
        affected = [entity.unique_id]
    elif action == "overrides":
        patch = OVERRIDE_PATCH(msg.get("overrides", {}))
        overrides = data["covers"].get(entity.unique_id, {}).get("overrides", {})
        for direction, value in patch.items():
            if value is None:
                overrides.pop(direction, None)
            elif direction not in overrides or overrides[direction]["value"] != value:
                overrides[direction] = {"value": value, "provenance": evidence("manual", entity.unique_id)}
        set_overrides(data, entity.unique_id, overrides)
        # Times entered by hand: the stored check described other times.
        if patch:
            clear_check(data, entity.unique_id)
        affected = [entity.unique_id]
    else:
        profile_id = msg.get("profile_id")
        if profile_id not in data["profiles"]:
            raise ProfileError("profile_not_found")
        if data["assignments"].get(entity.unique_id) != profile_id:
            raise ProfileError("profile_shared")
        profile = reference_profile(PROFILE(msg.get("profile", {})), data["profiles"][profile_id])
        preview = shared_preview(store, entity, profile_id, profile)
        if action == "preview":
            return preview
        if msg.get("confirmation") != preview["confirmation"]:
            raise ProfileError("preview_required")
        affected = [unique for unique, assigned in data["assignments"].items() if assigned == profile_id]
        if any(store.covers[unique].native_calibration_busy() for unique in affected if unique in store.covers):
            raise ProfileError("calibration_busy")
        previous = data["profiles"][profile_id]
        profile["provenance"] = {
            direction: copy.deepcopy(previous["provenance"][direction])
            if previous[f"{direction}_time"] == profile[f"{direction}_time"]
            else evidence("manual", entity.unique_id) for direction in DIRECTIONS
        }
        stamp_geometry(profile, previous, entity.unique_id)
        data["profiles"][profile_id] = profile
        # New times for every cover that follows the profile: their stored checks no longer apply.
        if profile_times_changed(previous, profile):
            for unique in affected:
                clear_check(data, unique)
    await commit_profiles(hass, store, entry.entry_id, data, affected)
    return snapshot(hass, store, entry, entity)
