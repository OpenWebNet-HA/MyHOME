"""Repair issues and diagnostics for the MyHOME integration."""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Iterable, Mapping
from typing import Any, Literal

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import selector, translation
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.issue_registry import (
    IssueSeverity,
    async_create_issue,
    async_delete_issue,
)

from .const import (
    CALIBRATION_MAX_RUN,
    CALIBRATION_MIN_RUN,
    CONF_BUS_TOPOLOGY,
    CONF_COVER_TRAVEL_TIMES,
    CONF_DELEGATED_WHOS,
    CONF_GATEWAY_ROLE,
    CONF_PRIMARY_GATEWAY,
    DEFAULT_TRAVEL_TIME,
    DOMAIN,
    ISSUE_GATEWAY_FAILOVER,
    ISSUE_PRIMARY_GATEWAY_MISSING,
    ISSUE_SHARED_BUS_DETECTED,
    ROLE_PRIMARY,
    ROLE_SECONDARY,
    TOPOLOGY_SHARED,
)
from .cover_calibration import _actuator_cutoff
from .data import get_runtime_data
from .discovery import Address, parse_unique_id
from .expose import is_exposed_on_bus
from .ignored import IgnoredAddresses
from .topology import (
    entry_for_mac,
    entry_mac,
    entry_model,
    infer_shared_bus_topology,
    validate_shared_bus_topology,
)
from .typing_compat import flow_schema
from .where_grammar import canonical_point_address

_LOGGER = logging.getLogger(__name__)

ISSUE_GATEWAY_AUTH = "gateway_authentication_failed"
ISSUE_BUS_COLLISION = "bus_collision_storm"
ISSUE_GATEWAY_IDENTITY = "gateway_identity_mismatch"
ISSUE_UNKNOWN_GATEWAY_MODEL = "unknown_gateway_model"
ISSUE_UNCONFIGURED_TIMEZONE = "unconfigured_timezone"

ISSUE_GATEWAY_IDENTITY_CORRECTED = "gateway_identity_corrected"
ISSUE_INCOMPATIBLE_DECODER = "incompatible_decoder_platform"
ISSUE_INVALID_DECODER = "invalid_decoder"
ISSUE_AMBIGUOUS_COMPANION = "ambiguous_companion"
ISSUE_MULTIPLE_AUDIO_GATEWAYS = "multiple_audio_gateways"
ISSUE_LEGACY_YAML_IMPORTED = "legacy_yaml_imported"
ISSUE_COVER_CALIBRATION_CUTOFF = "cover_calibration_cutoff"
ISSUE_COVER_LEGACY_CUTOFF = "cover_legacy_calibration_cutoff"
ISSUE_COVER_MANUAL_CALIBRATION = "cover_manual_calibration"

_STOP_ECHO_WAIT_SECONDS = 0.35
_SELECT_COVER_FINISH = "__finish__"


def async_create_legacy_yaml_imported_issue(
    hass: HomeAssistant, entry_id: str, gateway_name: str
) -> None:
    """Create an informational repair issue when myhome.yaml is migrated to ConfigEntry.options."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_LEGACY_YAML_IMPORTED}_{entry_id}",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_LEGACY_YAML_IMPORTED,
        translation_placeholders={"gateway": gateway_name},
    )


def async_create_unknown_model_issue(hass: HomeAssistant, entry_id: str, code: str) -> None:
    """Create a repair issue asking the user to report an unknown WHO=13 code."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_UNKNOWN_GATEWAY_MODEL}_{entry_id}",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_UNKNOWN_GATEWAY_MODEL,
        translation_placeholders={"code": code},
        learn_more_url="https://github.com/OpenWebNet-HA/MyHOME/issues/new?template=device_request.yml",
    )


def async_delete_unknown_model_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the unknown model issue."""
    async_delete_issue(hass, DOMAIN, f"{ISSUE_UNKNOWN_GATEWAY_MODEL}_{entry_id}")


def async_create_unconfigured_timezone_issue(hass: HomeAssistant, entry_id: str, gateway_name: str) -> None:
    """Create a repair issue when the gateway reports an unconfigured timezone (999)."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_UNCONFIGURED_TIMEZONE}_{entry_id}",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_UNCONFIGURED_TIMEZONE,
        translation_placeholders={"gateway": gateway_name},
        learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#unconfigured-timezone",
    )


def async_delete_unconfigured_timezone_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the unconfigured timezone issue once the gateway returns a valid timezone."""
    async_delete_issue(hass, DOMAIN, f"{ISSUE_UNCONFIGURED_TIMEZONE}_{entry_id}")


def async_create_identity_issue(
    hass: HomeAssistant, entry_id: str, configured: str, reported: str, code: str, source: str, official: bool
) -> None:
    """Ask the owner to confirm a gateway whose WHO=13 device type contradicts the configured model."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_GATEWAY_IDENTITY}_{entry_id}",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_GATEWAY_IDENTITY,
        translation_placeholders={
            "configured": configured,
            "reported": reported,
            "code": code,
            "source": source,
            "basis": "the OpenWebNet specification" if official else "field evidence from other installations",
        },
    )


def async_delete_identity_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Clear the identity issue once the reported and configured models agree."""
    async_delete_issue(hass, DOMAIN, f"{ISSUE_GATEWAY_IDENTITY}_{entry_id}")


def async_create_identity_corrected_issue(
    hass: HomeAssistant, entry_id: str, previous: str, corrected: str, code: str
) -> None:
    """Inform the owner that a manually chosen model was corrected from an official WHO=13 code."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_GATEWAY_IDENTITY_CORRECTED}_{entry_id}",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_GATEWAY_IDENTITY_CORRECTED,
        translation_placeholders={"previous": previous, "corrected": corrected, "code": code},
    )


def async_create_auth_issue(hass: HomeAssistant, entry_id: str, gateway_name: str) -> None:
    """Create a repair issue when gateway authentication fails."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_GATEWAY_AUTH}_{entry_id}",
        is_fixable=False,
        severity=IssueSeverity.ERROR,
        translation_key=ISSUE_GATEWAY_AUTH,
        translation_placeholders={"gateway": gateway_name},
    )


def async_delete_auth_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the authentication repair issue once resolved."""
    async_delete_issue(hass, DOMAIN, f"{ISSUE_GATEWAY_AUTH}_{entry_id}")


def async_create_collision_issue(hass: HomeAssistant, entry_id: str, collision_count: int) -> None:
    """Create a repair issue when excessive SCS bus collisions are detected."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_BUS_COLLISION}_{entry_id}",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_BUS_COLLISION,
        translation_placeholders={"count": str(collision_count)},
    )


def async_delete_collision_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the collision repair issue once bus traffic normalizes."""
    async_delete_issue(hass, DOMAIN, f"{ISSUE_BUS_COLLISION}_{entry_id}")


def _canonical_shared_bus_pair(mac_a: str, mac_b: str) -> tuple[str, str, str]:
    """Return sorted clean MACs and canonical issue ID."""
    clean_a = mac_a.replace(":", "").lower()
    clean_b = mac_b.replace(":", "").lower()
    first, second = sorted([clean_a, clean_b])
    return first, second, f"{ISSUE_SHARED_BUS_DETECTED}_{first}_{second}"


def async_create_shared_bus_issue(hass: HomeAssistant, mac_a: str, mac_b: str) -> None:
    """Create a repair issue when two gateways observe the same SCS bus traffic."""
    _, _, issue_id = _canonical_shared_bus_pair(mac_a, mac_b)
    disp_a, disp_b = sorted([mac_a, mac_b])

    _LOGGER.info("Detected shared SCS bus between %s and %s; repair issue created (%s)", disp_a, disp_b, issue_id)
    async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_SHARED_BUS_DETECTED,
        translation_placeholders={
            "gateway_a": disp_a,
            "gateway_b": disp_b,
        },
        learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#unconfigured-shared-bus-detected",
        data={"mac_a": mac_a, "mac_b": mac_b},
    )


def async_delete_shared_bus_issue(hass: HomeAssistant, mac_a: str, mac_b: str) -> None:
    """Delete the shared bus repair issue once the gateways are configured."""
    clean_a, clean_b, issue_id = _canonical_shared_bus_pair(mac_a, mac_b)
    _LOGGER.debug("Dismissed shared SCS bus repair issue %s for %s and %s", issue_id, mac_a, mac_b)
    async_delete_issue(hass, DOMAIN, issue_id)
    domain_data = hass.data.get(DOMAIN)
    if isinstance(domain_data, dict):
        evidence_map = domain_data.get("_shared_bus_evidence")
        if isinstance(evidence_map, dict):
            evidence_map.pop((clean_a, clean_b), None)
            evidence_map.pop((mac_a, mac_b), None)
            evidence_map.pop((mac_b, mac_a), None)
            evidence_map.pop(tuple(sorted([mac_a, mac_b])), None)


def async_create_failover_issue(
    hass: HomeAssistant,
    primary_mac: str,
    standby_mac: str,
    primary_name: str,
    standby_name: str,
) -> None:
    """Create a repair issue when primary gateway fails over to standby."""
    clean_pri = primary_mac.replace(":", "").lower()
    issue_id = f"{ISSUE_GATEWAY_FAILOVER}_{clean_pri}"
    _LOGGER.warning(
        "Primary gateway %s (%s) offline; failover activated on warm standby %s (%s)",
        primary_name,
        primary_mac,
        standby_name,
        standby_mac,
    )
    async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_GATEWAY_FAILOVER,
        translation_placeholders={
            "primary": f"{primary_name} ({primary_mac})",
            "standby": f"{standby_name} ({standby_mac})",
        },
        learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#gateway-failover-active-warm-standby-high-availability",
    )


def async_delete_failover_issue(hass: HomeAssistant, primary_mac: str) -> None:
    """Delete the failover repair issue once primary gateway reconnects."""
    clean_pri = primary_mac.replace(":", "").lower()
    issue_id = f"{ISSUE_GATEWAY_FAILOVER}_{clean_pri}"
    _LOGGER.info("Primary gateway %s reconnected; failover resolved", primary_mac)
    async_delete_issue(hass, DOMAIN, issue_id)


def async_create_primary_missing_issue(hass: HomeAssistant, entry_id: str, gateway_name: str, primary: str) -> None:
    """A secondary/standby whose primary is gone or no longer a shared primary."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_PRIMARY_GATEWAY_MISSING}_{entry_id}",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_PRIMARY_GATEWAY_MISSING,
        translation_placeholders={"gateway": gateway_name, "primary": primary},
        learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#primary-gateway-missing",
    )


def async_delete_primary_missing_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the missing-primary issue once the secondary points at a valid primary."""
    async_delete_issue(hass, DOMAIN, f"{ISSUE_PRIMARY_GATEWAY_MISSING}_{entry_id}")


def async_create_incompatible_decoder_issue(
    hass: HomeAssistant, entry_id: str, decoder_id: str, platform: str
) -> None:
    """Create a repair issue when a configured decoder platform does not support streaming URLs."""
    slug_id = decoder_id.replace(".", "_")
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_INCOMPATIBLE_DECODER}_{entry_id}_{slug_id}",
        is_fixable=True,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_INCOMPATIBLE_DECODER,
        translation_placeholders={"decoder": decoder_id, "platform": platform},
        learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/configuration/use_cases/#music-assistant",
        data={"entry_id": entry_id, "decoder_id": decoder_id, "platform": platform},
    )


def async_create_decoder_config_issue(
    hass: HomeAssistant,
    entry_id: str,
    decoder_id: str,
    issue_key: str,
    placeholders: dict[str, str],
) -> None:
    """Flag a decoder slot the user has to fix in the options (not fixable from the repair)."""
    async_create_issue(
        hass,
        DOMAIN,
        f"{issue_key}_{entry_id}_{decoder_id.replace('.', '_')}",
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=issue_key,
        translation_placeholders={"decoder": decoder_id, **placeholders},
        learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/configuration/use_cases/#music-assistant",
    )


def async_sync_decoder_config_issues(
    hass: HomeAssistant, entry_id: str, issue_key: str, flagged: Iterable[str]
) -> None:
    """Drop the ``issue_key`` issues of decoders that are no longer flagged."""
    prefix = f"{issue_key}_{entry_id}_"
    keep = {f"{prefix}{decoder_id.replace('.', '_')}" for decoder_id in flagged}
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in keep:
            async_delete_issue(hass, DOMAIN, issue_id)


def async_sync_multiple_audio_gateways_issue(hass: HomeAssistant, gateway_titles: list[str]) -> None:
    """Warn while more than one gateway serves sound zones (see issue #426).

    Sound addressing drops the bus interface, so the zones of two audio matrices
    on different gateways can collide on one entity id and one environment.
    """
    if len(gateway_titles) < 2:
        async_delete_issue(hass, DOMAIN, ISSUE_MULTIPLE_AUDIO_GATEWAYS)
        return
    async_create_issue(
        hass,
        DOMAIN,
        ISSUE_MULTIPLE_AUDIO_GATEWAYS,
        is_fixable=False,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_MULTIPLE_AUDIO_GATEWAYS,
        translation_placeholders={"gateways": ", ".join(sorted(gateway_titles))},
        learn_more_url="https://github.com/OpenWebNet-HA/MyHOME/issues/426",
    )


class IncompatibleDecoderRepairFlow(RepairsFlow):
    """Handler for fixing an incompatible streaming decoder."""

    def __init__(self, data: dict[str, Any]) -> None:
        """Initialize the flow."""
        self._entry_id: str = str(data.get("entry_id") or "")
        self._decoder_id: str = str(data.get("decoder_id") or "")
        self._platform: str = str(data.get("platform") or "")
        self._companion_id: str | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Handle the first step of the repair flow."""
        from .decoder_companion import async_find_streaming_companion

        self._companion_id = async_find_streaming_companion(self.hass, self._decoder_id)

        if self._companion_id:
            return await self.async_step_confirm_companion()
        return await self.async_step_missing_companion()

    async def async_step_confirm_companion(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm adopting the DLNA companion for the incompatible decoder."""
        if user_input is not None:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry and self._companion_id:
                # We do not rewrite the slot; we just reload the entry so the dynamic
                # bridge discovers the companion during setup.
                self.hass.config_entries.async_schedule_reload(self._entry_id)
            return self.async_create_entry(data={})

        return self.async_show_form(
            step_id="confirm_companion",
            description_placeholders={
                "decoder": self._decoder_id,
                "platform": self._platform,
                "companion": self._companion_id or "",
            },
        )

    async def async_step_missing_companion(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Inform the user how to configure DLNA DMR for this device."""
        if user_input is not None:
            from .decoder_companion import async_find_streaming_companion

            companion = async_find_streaming_companion(self.hass, self._decoder_id)
            if companion:
                self._companion_id = companion
                return await self.async_step_confirm_companion()
            return self.async_abort(reason="companion_still_missing")

        return self.async_show_form(
            step_id="missing_companion",
            description_placeholders={
                "decoder": self._decoder_id,
                "platform": self._platform,
            },
        )


class SharedBusRepairFlow(RepairsFlow):
    """Handler for automatically configuring an unconfigured shared bus."""

    def __init__(self, data: dict[str, Any]) -> None:
        """Initialize the repair flow."""
        self._mac_a: str = str(data.get("mac_a") or "")
        self._mac_b: str = str(data.get("mac_b") or "")

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm applying the recommended shared-bus topology."""
        entry_a = entry_for_mac(self.hass, self._mac_a)
        entry_b = entry_for_mac(self.hass, self._mac_b)

        if not entry_a or not entry_b:
            return self.async_abort(reason="gateway_missing")

        rec = infer_shared_bus_topology(entry_a, entry_b)
        pri_entry = entry_a if entry_mac(entry_a) == rec.primary_mac else entry_b
        sec_entry = entry_b if pri_entry is entry_a else entry_a

        if user_input is not None:
            # Prepare Primary settings
            pri_opts = dict(pri_entry.options)
            pri_opts[CONF_BUS_TOPOLOGY] = TOPOLOGY_SHARED
            pri_opts[CONF_GATEWAY_ROLE] = ROLE_PRIMARY
            pri_opts.pop(CONF_PRIMARY_GATEWAY, None)
            pri_opts.pop(CONF_DELEGATED_WHOS, None)

            # Prepare Secondary/Standby settings
            sec_opts = dict(sec_entry.options)
            sec_opts[CONF_BUS_TOPOLOGY] = TOPOLOGY_SHARED
            sec_opts[CONF_GATEWAY_ROLE] = rec.role
            sec_opts[CONF_PRIMARY_GATEWAY] = rec.primary_mac
            if rec.role == ROLE_SECONDARY:
                sec_opts[CONF_DELEGATED_WHOS] = sorted(rec.delegated_whos)
            else:
                sec_opts.pop(CONF_DELEGATED_WHOS, None)

            # Atomic validation: validate BOTH primary and secondary proposed topologies
            # BEFORE applying changes to either config entry. If either validation fails,
            # abort without modifying either entry.
            pri_errs = validate_shared_bus_topology(self.hass, pri_entry, pri_opts)
            sec_errs = validate_shared_bus_topology(
                self.hass, sec_entry, sec_opts, target_primary_options=pri_opts
            )
            if pri_errs or sec_errs:
                return self.async_abort(reason="invalid_topology")

            orig_pri_opts = dict(pri_entry.options)
            orig_sec_opts = dict(sec_entry.options)
            try:
                self.hass.config_entries.async_update_entry(pri_entry, options=pri_opts)
                self.hass.config_entries.async_update_entry(sec_entry, options=sec_opts)
            except Exception:
                self.hass.config_entries.async_update_entry(pri_entry, options=orig_pri_opts)
                self.hass.config_entries.async_update_entry(sec_entry, options=orig_sec_opts)
                raise

            # Reload both entries
            self.hass.config_entries.async_schedule_reload(pri_entry.entry_id)
            self.hass.config_entries.async_schedule_reload(sec_entry.entry_id)

            async_delete_shared_bus_issue(self.hass, self._mac_a, self._mac_b)
            _LOGGER.info(
                "Applied recommended shared bus topology via 1-click repair: Primary=%s (%s), Follower=%s (%s, role=%s, delegated WHOs=%s)",
                entry_model(pri_entry),
                rec.primary_mac,
                entry_model(sec_entry),
                rec.secondary_mac,
                rec.role,
                sorted(rec.delegated_whos),
            )
            return self.async_create_entry(data={})

        subsystems = (
            ", ".join(f"WHO {w}" for w in sorted(rec.delegated_whos))
            if rec.delegated_whos
            else "None (Warm Standby failover)"
        )
        return self.async_show_form(
            step_id="init",
            description_placeholders={
                "primary": f"{entry_model(pri_entry)} ({rec.primary_mac})",
                "secondary": f"{entry_model(sec_entry)} ({rec.secondary_mac})",
                "role": rec.role.title(),
                "subsystems": subsystems,
                "rationale": rec.rationale,
            },
        )


def _cover_issue_slug(device_id: str) -> str:
    """Return a stable, registry-safe slug for a cover device_id."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", str(device_id))


def cover_calibration_notification_id(entry_id: str | None, device_id: str) -> str:
    """Return the deterministic persistent_notification ID for one cover's calibration status."""
    slug = _cover_issue_slug(device_id)
    if entry_id:
        return f"{DOMAIN}_cover_calibration_{entry_id}_{slug}"
    return f"{DOMAIN}_cover_calibration_{slug}"


def cover_manual_calibration_notification_id(
    entry_id: str, device_id: str | None = None
) -> str:
    """Return the deterministic persistent_notification ID for guided cover calibration."""
    if device_id:
        return f"{DOMAIN}_cover_manual_calibration_{entry_id}_{_cover_issue_slug(device_id)}"
    return f"{DOMAIN}_cover_manual_calibration_{entry_id}"


def async_create_cover_manual_calibration_issue(
    hass: HomeAssistant,
    entry_id: str,
    *,
    gateway_name: str = "MyHOME",
    device_id: str | None = None,
    entity_id: str | None = None,
    cover_name: str | None = None,
) -> str:
    """Create a fixable guided cover calibration repair issue (gateway-scoped or per-cover)."""
    if device_id:
        slug = _cover_issue_slug(device_id)
        issue_id = f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry_id}_{slug}"
        label = cover_name or device_id
        placeholders = {"target": label}
        data: dict[str, Any] = {
            "entry_id": entry_id,
            "device_id": str(device_id),
            "entity_id": entity_id or "",
            "cover_name": label,
            "gateway_name": gateway_name,
            "reason": "manual",
        }
    else:
        issue_id = f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry_id}"
        placeholders = {"target": gateway_name}
        data = {
            "entry_id": entry_id,
            "gateway_name": gateway_name,
            "reason": "manual",
        }
    async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_COVER_MANUAL_CALIBRATION,
        translation_placeholders=placeholders,
        learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#guided-cover-travel-time-calibration",
        data=data,
    )
    issue_reg = ir.async_get(hass)
    existing = issue_reg.async_get_issue(DOMAIN, issue_id)
    if existing is not None and existing.dismissed_version is not None:
        issue_reg.async_ignore(DOMAIN, issue_id, False)
    return issue_id


def async_delete_cover_manual_calibration_issue(
    hass: HomeAssistant,
    entry_id: str,
    device_id: str | None = None,
) -> None:
    """Delete a per-cover or gateway-scoped guided cover calibration issue and its notification."""
    if device_id:
        canon = _canonical_cover_device_id(device_id)
        alias = _legacy_zero_padded_alias(canon)
        for key in dict.fromkeys(k for k in (str(device_id), canon, alias) if k):
            slug = _cover_issue_slug(key)
            async_delete_issue(
                hass, DOMAIN, f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry_id}_{slug}"
            )
            persistent_notification.async_dismiss(
                hass, cover_manual_calibration_notification_id(entry_id, key)
            )
    else:
        async_delete_issue(hass, DOMAIN, f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry_id}")
        persistent_notification.async_dismiss(
            hass, cover_manual_calibration_notification_id(entry_id)
        )


def async_prune_gateway_manual_calibration_if_none(
    hass: HomeAssistant, entry_id: str
) -> None:
    """Delete a gateway-scoped manual calibration issue when zero calibratable covers remain."""
    issue_id = f"{ISSUE_COVER_MANUAL_CALIBRATION}_{entry_id}"
    if ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None:
        return
    probe = CoverManualCalibrationRepairFlow({"entry_id": entry_id})
    probe.hass = hass
    if not probe._calibratable_gateway_covers():
        async_delete_cover_manual_calibration_issue(hass, entry_id)


def async_create_cover_cutoff_issue(
    hass: HomeAssistant,
    entry_id: str,
    device_id: str,
    entity_id: str | None,
    cover_name: str,
    limit_seconds: float,
    elapsed_seconds: float,
) -> None:
    """Create a fixable repair issue when auto-calibration hits the actuator's run-time limit."""
    slug = _cover_issue_slug(device_id)
    limit_str = f"{limit_seconds:.0f}"
    seconds_str = f"{elapsed_seconds:.1f}"
    async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry_id}_{slug}",
        is_fixable=True,
        severity=IssueSeverity.WARNING,
        translation_key=ISSUE_COVER_CALIBRATION_CUTOFF,
        translation_placeholders={
            "name": cover_name,
            "limit": limit_str,
            "seconds": seconds_str,
        },
        learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#cover-actuator-run-time-cutoff",
        data={
            "entry_id": entry_id,
            "device_id": str(device_id),
            "entity_id": entity_id or "",
            "cover_name": cover_name,
            "reason": "cutoff",
            "limit": limit_str,
            "seconds": seconds_str,
        },
    )


def async_delete_cover_cutoff_issue(
    hass: HomeAssistant,
    entry_id: str,
    device_id: str,
    entity_id: str | None = None,
) -> None:
    """Delete any active cutoff or legacy cutoff repair issue and dismiss its notification."""
    canon = _canonical_cover_device_id(device_id)
    alias = _legacy_zero_padded_alias(canon)
    for key in dict.fromkeys(k for k in (str(device_id), canon, alias) if k):
        slug = _cover_issue_slug(key)
        async_delete_issue(
            hass, DOMAIN, f"{ISSUE_COVER_CALIBRATION_CUTOFF}_{entry_id}_{slug}"
        )
        async_delete_issue(
            hass, DOMAIN, f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry_id}_{slug}"
        )
        persistent_notification.async_dismiss(
            hass, cover_calibration_notification_id(entry_id, key)
        )


def async_sync_legacy_cover_cutoff_issues(
    hass: HomeAssistant,
    entry_id: str,
    flagged_covers: list[dict[str, Any]],
) -> None:
    """Create/update per-cover legacy cutoff repair issues and prune resolved ones."""
    prefix = f"{ISSUE_COVER_LEGACY_CUTOFF}_{entry_id}_"
    keep: set[str] = set()

    for item in flagged_covers:
        device_id = str(item.get("device_id") or "")
        if not device_id:
            continue
        slug = _cover_issue_slug(device_id)
        issue_id = f"{prefix}{slug}"
        keep.add(issue_id)

        cover_name = str(item.get("name") or item.get("cover_name") or device_id)
        entity_id = str(item.get("entity_id") or "")
        raw_down = item.get("down")
        raw_up = item.get("up")
        down_str = (
            f"{float(raw_down):.1f}"
            if isinstance(raw_down, (int, float)) and not isinstance(raw_down, bool)
            else "?"
        )
        up_str = (
            f"{float(raw_up):.1f}"
            if isinstance(raw_up, (int, float)) and not isinstance(raw_up, bool)
            else "?"
        )

        async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            severity=IssueSeverity.WARNING,
            translation_key=ISSUE_COVER_LEGACY_CUTOFF,
            translation_placeholders={
                "name": cover_name,
                "down": down_str,
                "up": up_str,
            },
            learn_more_url="https://openwebnet-ha.github.io/MyHOME/latest/diagnostics/repair-issues/#legacy-cover-cutoff-travel-time-detected",
            data={
                "entry_id": entry_id,
                "device_id": device_id,
                "entity_id": entity_id,
                "cover_name": cover_name,
                "reason": "legacy",
                "down": down_str,
                "up": up_str,
            },
        )

    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in keep:
            async_delete_issue(hass, DOMAIN, issue_id)


def _travel_time_schema(default_down: float, default_up: float) -> Any:
    """Return the flow schema for entering down/up travel times."""
    num_selector = selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=CALIBRATION_MIN_RUN,
            max=CALIBRATION_MAX_RUN,
            step=0.1,
            unit_of_measurement="s",
            mode=selector.NumberSelectorMode.BOX,
        )
    )
    return flow_schema(
        {
            vol.Required("travel_time_down", default=round(default_down, 1)): num_selector,
            vol.Required("travel_time_up", default=round(default_up, 1)): num_selector,
        }
    )


def _legacy_zero_padded_alias(device_id: str) -> str | None:
    """Return legacy 4-digit ``000X`` option key for canonical ``01``..``09`` covers."""
    base, sep, rest = str(device_id).partition("#")
    if len(base) == 2 and base[0] == "0" and base[1] != "0":
        return f"00{base}{sep}{rest}"
    return None


def _canonical_cover_device_id(device_id: str) -> str:
    """Normalize a WHO=2 cover bus-address key (strip optional ``2-`` prefix and ``000X`` -> ``0X``)."""
    dev = str(device_id)
    if dev.startswith("2-"):
        dev = dev[2:]
    return canonical_point_address(dev)


def resolve_cover_label(
    hass: HomeAssistant,
    entity_id: str | None,
    fallback: str,
    cover: Any = None,
) -> str:
    """Return the user-visible cover name from registry, device, entity, or state."""
    if entity_id:
        reg_entry = er.async_get(hass).async_get(entity_id)
        if reg_entry is not None:
            if reg_entry.name:
                return reg_entry.name
            compat_name = getattr(reg_entry, "compat_name", None)
            if isinstance(compat_name, str) and compat_name:
                return compat_name
            if reg_entry.device_id:
                dev = dr.async_get(hass).async_get(reg_entry.device_id)
                if dev is not None and (dev.name_by_user or dev.name):
                    return str(dev.name_by_user or dev.name)
            if reg_entry.original_name:
                return reg_entry.original_name
    display = getattr(cover, "_display_name", None)
    if isinstance(display, str) and display:
        return display
    if entity_id:
        state = hass.states.get(entity_id)
        if state is not None and state.attributes.get("friendly_name"):
            return str(state.attributes["friendly_name"])
    return fallback


def _cover_is_moving_or_settling(cover: Any) -> bool:
    """Return True if the cover motor is moving, probing, queued to move, or settling."""
    return bool(
        getattr(cover, "is_opening", False)
        or getattr(cover, "is_closing", False)
        or getattr(cover, "_pre_move_stop_gen", None) is not None
        or getattr(cover, "_pending_cmd", None) in ("open", "close")
        or getattr(cover, "_probing_p2p_direction", None) is not None
    )


async def _async_stop_cover_and_wait(cover: Any) -> bool:
    """Stop ``cover`` and wait for socket delivery when supported."""
    stop_wait = getattr(cover, "async_stop_and_wait_written", None)
    if callable(stop_wait):
        return bool(await stop_wait())
    await cover.async_stop_cover()
    return True


def _can_stop_reloaded_cover(cover: Any, direction: str | None) -> bool:
    """Return True if a reloaded cover instance can be safely stopped for our interrupted run."""
    stop_task = getattr(cover, "_stop_task", None)
    if (
        not hasattr(cover, "async_stop_cover")
        or getattr(cover, "_manual_timing_owner", None) is not None
        or getattr(cover, "_pending_cmd", None) is not None
        or getattr(cover, "_provisional_write_ts", None) is not None
        or getattr(cover, "_move_written", None) is not None
        or getattr(cover, "_pre_move_stop_gen", None) is not None
        or bool(getattr(cover, "_is_tilting", False))
        or bool(getattr(cover, "_calibrating", False))
        or bool(getattr(cover, "_following_scope", False))
        or (stop_task is not None and not stop_task.done())
    ):
        return False
    is_opening = bool(getattr(cover, "is_opening", False))
    is_closing = bool(getattr(cover, "is_closing", False))
    if not is_opening and not is_closing:
        return True
    return (
        (direction == "close" and is_closing and not is_opening)
        or (direction == "open" and is_opening and not is_closing)
    )


class CoverManualCalibrationRepairFlow(RepairsFlow):
    """Guided Start -> Stop manual timing, numeric entry, or reset flow for timed covers."""

    def __init__(self, data: dict[str, Any]) -> None:
        """Initialize the manual cover calibration repair flow."""
        self._entry_id: str = str(data.get("entry_id") or "")
        self._device_id: str = str(data.get("device_id") or "")
        self._entity_id: str = str(data.get("entity_id") or "")
        self._gateway_name: str = str(data.get("gateway_name") or "MyHOME")
        self._cover_name: str = str(
            data.get("cover_name") or data.get("name") or self._device_id or "Cover"
        )
        raw_reason = str(data.get("reason") or "")
        self._reason: str = raw_reason or ("manual" if not self._device_id else "cutoff")
        self._gateway_scoped: bool = self._reason == "manual" and not bool(self._device_id)
        self._limit: str = str(data.get("limit") or "")
        self._seconds: str = str(data.get("seconds") or "")
        self._stored_down: str = str(data.get("down") or "")
        self._stored_up: str = str(data.get("up") or "")
        self._moving: bool = False
        self._moving_direction: str | None = None
        self._homing: bool = False
        self._run_started_at: float | None = None
        self._expected_run_gen: int | None = None
        self._first_direction: Literal["close", "open"] = "close"
        self._measured_down: float | None = None
        self._measured_up: float | None = None
        self._last_confirmed_end_stop: Literal["open", "closed"] | None = None
        self._last_confirmed_gen: int | None = None
        self._last_confirmed_cover: Any | None = None
        self._last_saved_name: str = ""
        self._last_saved_down: float | None = None
        self._last_saved_up: float | None = None
        self._manual_timing_cover: Any | None = None
        self._pre_run_snapshot: dict[str, Any] | None = None

    def _reset_cover_measurements(self) -> None:
        """Clear per-cover timing measurements and end-stop confirmation state."""
        self._first_direction = "close"
        self._homing = False
        self._measured_down = None
        self._measured_up = None
        self._last_confirmed_end_stop = None
        self._last_confirmed_gen = None
        self._last_confirmed_cover = None
        self._pre_run_snapshot = None

    def _cover_matches_target(
        self,
        cover: Any,
        target_dev_id: str,
        ent_reg: er.EntityRegistry,
    ) -> bool:
        """Return True if a live cover matches this flow's config entry, WHO=2, and bus address."""
        if str(getattr(cover, "_who", "")) != "2":
            return False
        if getattr(cover, "scope", None) is not None:
            return False
        if _canonical_cover_device_id(str(getattr(cover, "_device_id", ""))) != target_dev_id:
            return False
        gw_entry = getattr(getattr(cover, "_gateway_handler", None), "config_entry", None)
        gw_entry_id = getattr(gw_entry, "entry_id", None)
        if gw_entry_id is not None and str(gw_entry_id) != self._entry_id:
            return False

        cov_reg = getattr(cover, "registry_entry", None)
        cov_eid = getattr(cover, "entity_id", None)
        live_reg = ent_reg.async_get(cov_eid) if isinstance(cov_eid, str) and cov_eid else None
        has_reg_entry_id = False
        for reg in (cov_reg, live_reg):
            if reg is None:
                continue
            if getattr(reg, "domain", "cover") != "cover":
                return False
            if getattr(reg, "disabled_by", None) is not None:
                return False
            reg_entry_id = getattr(reg, "config_entry_id", None)
            if reg_entry_id is not None:
                if str(reg_entry_id) != self._entry_id:
                    return False
                has_reg_entry_id = True
        return gw_entry_id is not None or has_reg_entry_id

    def _owns_manual_timing(self, cover: Any | None) -> bool:
        """Return True if this flow still owns the cover's manual timing run."""
        if cover is None:
            return False
        if hasattr(cover, "begin_manual_timing"):
            return getattr(cover, "_manual_timing_owner", None) is self
        return self._manual_timing_cover is cover

    def _resolve_live_cover(self) -> tuple[Any | None, str | None]:
        """Resolve the live loaded WHO=2 cover for this config entry and bus address."""
        target_dev_id = _canonical_cover_device_id(self._device_id)
        if not self._entry_id or not target_dev_id:
            return None, None
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return None, None

        cover: Any | None = None
        matched_entity_id: str | None = None
        ent_reg = er.async_get(self.hass)
        runtime = get_runtime_data(entry)
        if runtime is not None:
            runtime_covers = runtime.entities.get("cover") or {}
            alias = _legacy_zero_padded_alias(target_dev_id)
            candidate_keys = dict.fromkeys(
                k
                for k in (
                    self._device_id,
                    target_dev_id,
                    f"2-{target_dev_id}",
                    alias,
                    f"2-{alias}" if alias is not None else None,
                )
                if k
            )
            for key in candidate_keys:
                candidate = runtime_covers.get(key)
                if candidate is not None and self._cover_matches_target(
                    candidate, target_dev_id, ent_reg
                ):
                    cover = candidate
                    break

        if cover is None:
            entity_comp = self.hass.data.get(DATA_INSTANCES, {}).get("cover")
            if entity_comp is not None and hasattr(entity_comp, "get_entity"):
                gw_mac = runtime.mac if runtime is not None else ""
                raw_entry_mac = (
                    entry.data.get(CONF_MAC)
                    if isinstance(getattr(entry, "data", None), Mapping)
                    else None
                )
                entry_mac_val = str(raw_entry_mac) if raw_entry_mac else gw_mac
                for reg_entry in er.async_entries_for_config_entry(ent_reg, self._entry_id):
                    if (
                        reg_entry.domain != "cover"
                        or not reg_entry.unique_id
                        or reg_entry.disabled_by is not None
                    ):
                        continue
                    who, dev_id = parse_unique_id(reg_entry.unique_id, gw_mac, entry_mac_val)
                    if (
                        (who is None or who == "2")
                        and _canonical_cover_device_id(dev_id) == target_dev_id
                    ):
                        candidate = entity_comp.get_entity(reg_entry.entity_id)
                        if candidate is not None and self._cover_matches_target(
                            candidate, target_dev_id, ent_reg
                        ):
                            cover = candidate
                            matched_entity_id = reg_entry.entity_id
                            break

        if cover is None:
            return None, None

        resolved_id = getattr(cover, "entity_id", None) or matched_entity_id
        if resolved_id:
            self._entity_id = resolved_id
        return cover, resolved_id

    def _is_native_cover(
        self,
        cover: Any,
        entity_id: str | None,
        *,
        device_id: str | None = None,
    ) -> bool:
        """Return True if the cover reports native position rather than timed travel."""
        if bool(getattr(cover, "_advanced", False)):
            return True
        target_dev_id = device_id if device_id is not None else self._device_id
        if not target_dev_id:
            return False
        from .cover import is_native_point_cover

        entry = (
            self.hass.config_entries.async_get_entry(self._entry_id)
            if self._entry_id
            else None
        )
        gw_mac = str(getattr(getattr(cover, "_gateway_handler", None), "mac", "") or "")
        return is_native_point_cover(
            self.hass, entry, gw_mac, target_dev_id, entity_id=entity_id
        )

    def _is_explicit_simple_cover(self, cover: Any) -> bool:
        """Return True if the cover is explicitly configured with ``strategy: simple``."""
        return getattr(cover, "_strategy_name", None) == "simple"

    def _has_stored_calibration(self, cover: Any) -> bool:
        """Return True if the cover has a persisted calibration record in config entry options."""
        stored_fn = getattr(cover, "stored_record", None) or getattr(
            cover, "_stored_record", None
        )
        return callable(stored_fn) and stored_fn() is not None

    async def _async_selector_labels(self) -> tuple[str, str]:
        """Return localized ``(uncalibrated_suffix, finish_label)`` for ``select_cover``."""
        lang = getattr(getattr(self.hass, "config", None), "language", None) or "en"
        translations = await translation.async_get_translations(
            self.hass, lang, "selector", {DOMAIN}
        )
        base = f"component.{DOMAIN}.selector.cover_manual_calibration_target.options"
        uncal = translations.get(f"{base}.uncalibrated_suffix") or "uncalibrated"
        finish = (
            translations.get(f"{base}.finish")
            or "Finish and close guided calibration"
        )
        return uncal, finish

    def _calibratable_gateway_covers(
        self, uncalibrated_suffix: str = "uncalibrated"
    ) -> list[tuple[str, str, str, str | None, bool]]:
        """Return sorted ``(device_id, plain_name, dropdown_label, entity_id, is_calibrated)`` for this gateway."""
        if not self._entry_id:
            return []
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return []
        runtime = get_runtime_data(entry)
        ignored = IgnoredAddresses.from_config_entry(entry)
        ent_reg = er.async_get(self.hass)

        candidates: list[tuple[Any, str | None]] = []
        if runtime is not None:
            for cov in (runtime.entities.get("cover") or {}).values():
                candidates.append((cov, getattr(cov, "entity_id", None)))
        if not candidates:
            entity_comp = self.hass.data.get(DATA_INSTANCES, {}).get("cover")
            if entity_comp is not None and hasattr(entity_comp, "get_entity"):
                for reg_entry in er.async_entries_for_config_entry(ent_reg, self._entry_id):
                    if reg_entry.domain != "cover" or reg_entry.disabled_by is not None:
                        continue
                    cov = entity_comp.get_entity(reg_entry.entity_id)
                    if cov is not None:
                        candidates.append((cov, reg_entry.entity_id))

        seen: set[str] = set()
        results: list[tuple[str, str, str, str | None, bool]] = []
        for cov, eid in candidates:
            raw_dev_id = str(getattr(cov, "_device_id", "") or "")
            dev_id = _canonical_cover_device_id(raw_dev_id)
            if not dev_id or dev_id in seen:
                continue
            if not self._cover_matches_target(cov, dev_id, ent_reg):
                continue
            addr = Address.from_device_id(dev_id)
            if ignored.is_ignored(2, addr.where, addr.interface):
                continue
            if is_exposed_on_bus(self.hass, entry, 2, dev_id):
                continue
            resolved_eid = getattr(cov, "entity_id", None) or eid
            if self._is_native_cover(cov, resolved_eid, device_id=dev_id):
                continue
            if self._is_explicit_simple_cover(cov):
                continue
            seen.add(dev_id)
            plain_name = resolve_cover_label(
                self.hass, resolved_eid, f"Cover {addr.suffix}", cover=cov
            )
            cal_src = getattr(cov, "_calibration_source", "default")
            strat = getattr(cov, "strategy", None)
            is_calibrated = cal_src != "default" and not bool(
                getattr(strat, "assumed_state", False)
            )
            if is_calibrated:
                down_v = float(getattr(cov, "_travel_time_down", DEFAULT_TRAVEL_TIME))
                up_v = float(getattr(cov, "_travel_time_up", DEFAULT_TRAVEL_TIME))
                dropdown_label = f"{plain_name} ({down_v:.1f} s ↓ / {up_v:.1f} s ↑)"
            else:
                dropdown_label = f"{plain_name} ({uncalibrated_suffix})"
            results.append((dev_id, plain_name, dropdown_label, resolved_eid, is_calibrated))

        results.sort(key=lambda item: (item[4], item[1].lower(), item[0]))
        return results

    def _prune_native_stale_calibration_and_abort(
        self, entity_id: str | None
    ) -> RepairsFlowResult:
        """Clean stale travel-time records for a promoted native cover and abort."""
        if self._entry_id:
            entry = self.hass.config_entries.async_get_entry(self._entry_id)
            if entry is not None and self._device_id:
                options = dict(getattr(entry, "options", None) or {})
                stored = options.get(CONF_COVER_TRAVEL_TIMES)
                if isinstance(stored, Mapping):
                    canon = _canonical_cover_device_id(self._device_id)
                    alias = _legacy_zero_padded_alias(canon)
                    keys_to_drop = {self._device_id, canon} | (
                        {alias} if alias is not None else set()
                    )
                    if any(k in stored for k in keys_to_drop):
                        updated = {k: v for k, v in stored.items() if k not in keys_to_drop}
                        if updated:
                            options[CONF_COVER_TRAVEL_TIMES] = updated
                        else:
                            options.pop(CONF_COVER_TRAVEL_TIMES, None)
                        self.hass.config_entries.async_update_entry(entry, options=options)
            if self._device_id:
                async_delete_cover_cutoff_issue(
                    self.hass, self._entry_id, self._device_id, entity_id
                )
                async_delete_cover_manual_calibration_issue(
                    self.hass, self._entry_id, self._device_id
                )
            async_prune_gateway_manual_calibration_if_none(self.hass, self._entry_id)
            if entry is not None:
                from .cover import async_sync_cover_calibration_issues

                async_sync_cover_calibration_issues(self.hass, entry)
        return self.async_abort(reason="cover_reports_position")

    def _preflight_cover(self) -> tuple[Any | None, str | None, RepairsFlowResult | None]:
        """Resolve the live cover and verify it is still a calibratable WHO=2 cover."""
        cover, entity_id = self._resolve_live_cover()
        if cover is None:
            self.async_remove()
            return None, None, self.async_abort(reason="cover_missing")
        if self._is_native_cover(cover, entity_id):
            self.async_remove()
            return None, None, self._prune_native_stale_calibration_and_abort(entity_id)
        if self._is_explicit_simple_cover(cover):
            self.async_remove()
            if self._entry_id and self._device_id:
                async_delete_cover_cutoff_issue(
                    self.hass, self._entry_id, self._device_id, entity_id
                )
                async_delete_cover_manual_calibration_issue(
                    self.hass, self._entry_id, self._device_id
                )
                async_prune_gateway_manual_calibration_if_none(
                    self.hass, self._entry_id
                )
            return None, None, self.async_abort(reason="cover_not_calibratable")
        self._cover_name = resolve_cover_label(
            self.hass, entity_id, self._cover_name, cover=cover
        )
        return cover, entity_id, None

    def _is_busy_with_other_calibration(self, cover: Any) -> bool:
        """Return True if another calibration or manual timing session owns ``cover``."""
        owner = getattr(cover, "_manual_timing_owner", None)
        if owner is not None and owner is not self:
            return True
        hub = getattr(cover, "calibration_hub", None)
        return bool(
            getattr(cover, "_calibrating", False)
            or getattr(hub, "is_calibrating", False)
            or bool(getattr(hub, "queued_covers", None))
            or bool(getattr(hub, "is_batch_running", False))
        )

    def _motion_error_abort(self, cover: Any) -> RepairsFlowResult:
        """Return ``cover_unavailable`` when the cover/gateway is offline, else ``save_failed``."""
        if not bool(getattr(cover, "available", True)):
            return self.async_abort(reason="cover_unavailable")
        return self.async_abort(reason="save_failed")

    def _preflight_motion(self, cover: Any) -> RepairsFlowResult | None:
        """Verify cover availability, lock state, and exclusive timing ownership before moving."""
        if not bool(getattr(cover, "available", True)):
            return self.async_abort(reason="cover_unavailable")
        if getattr(cover, "actuator_locked", None) is True:
            return self.async_abort(reason="cover_locked")
        if self._is_busy_with_other_calibration(cover):
            return self.async_abort(reason="calibration_in_progress")
        if hasattr(cover, "begin_manual_timing") and not cover.begin_manual_timing(self):
            return self.async_abort(reason="calibration_in_progress")
        self._manual_timing_cover = cover
        return None

    def _read_last_run(self, cover: Any | None, entity_id: str | None) -> dict[str, Any] | None:
        """Read the current last_run metadata from the cover entity or HA state."""
        if cover is not None:
            last_run = getattr(cover, "_last_run", None)
            if isinstance(last_run, Mapping) and last_run:
                return dict(last_run)
        if entity_id:
            state = self.hass.states.get(entity_id)
            if state is not None:
                sec = state.attributes.get("last_run_seconds")
                direction = state.attributes.get("last_run_direction")
                ended_at = state.attributes.get("last_run_ended_at")
                if sec is not None or direction is not None or ended_at is not None:
                    return {
                        "seconds": sec,
                        "direction": direction,
                        "ended_at": ended_at,
                    }
        return None

    def _usable_prefill_value(self, raw_val: Any) -> float | None:
        """Return a valid travel-time prefill value, rejecting actuator cutoff durations."""
        if not isinstance(raw_val, (int, float)) or isinstance(raw_val, bool):
            return None
        val = float(raw_val)
        if not (CALIBRATION_MIN_RUN <= val <= CALIBRATION_MAX_RUN):
            return None
        if self._reason in ("cutoff", "legacy") and _actuator_cutoff(val) is not None:
            return None
        return val

    def _default_travel_times(
        self, cover: Any | None, entity_id: str | None
    ) -> tuple[float, float]:
        """Determine sensible pre-fill values for manual travel-time entry."""
        down = float(DEFAULT_TRAVEL_TIME)
        up = float(DEFAULT_TRAVEL_TIME)
        state = self.hass.states.get(entity_id) if entity_id else None

        raw_down = (
            getattr(cover, "_travel_time_down", None)
            if cover is not None
            else (state.attributes.get("travel_time_down") if state is not None else None)
        )
        raw_up = (
            getattr(cover, "_travel_time_up", None)
            if cover is not None
            else (state.attributes.get("travel_time_up") if state is not None else None)
        )
        if (usable_down := self._usable_prefill_value(raw_down)) is not None:
            down = usable_down
        if (usable_up := self._usable_prefill_value(raw_up)) is not None:
            up = usable_up

        if self._measured_down is not None:
            down = self._measured_down
        if self._measured_up is not None:
            up = self._measured_up

        return round(down, 1), round(up, 1)

    def _fresh_last_run_seconds(
        self, cover: Any | None, entity_id: str | None, direction: str
    ) -> float | None:
        """Return unclamped bus-anchored last_run_seconds if it matches this run and direction."""
        last_run = self._read_last_run(cover, entity_id)
        if not isinstance(last_run, Mapping):
            return None
        if last_run.get("direction") != direction:
            return None
        sec = last_run.get("seconds")
        if not isinstance(sec, (int, float)) or isinstance(sec, bool) or float(sec) <= 0:
            return None
        if self._pre_run_snapshot is not None:
            same_ended = last_run.get("ended_at") == self._pre_run_snapshot.get("ended_at")
            if dict(last_run) == self._pre_run_snapshot or (
                last_run.get("ended_at") is not None and same_ended
            ):
                return None
        return float(sec)

    async def _start_motion(
        self,
        cover: Any,
        entity_id: str | None,
        direction: str,
        *,
        homing: bool = False,
    ) -> RepairsFlowResult | None:
        """Claim manual timing and start closing or opening the cover."""
        abort_res = self._preflight_motion(cover)
        if abort_res is not None:
            return abort_res
        self._pre_run_snapshot = self._read_last_run(cover, entity_id)
        self._run_started_at = None
        self._expected_run_gen = None
        self._moving = True
        self._moving_direction = direction
        self._homing = homing
        try:
            if direction == "close":
                await cover.async_close_cover()
            else:
                await cover.async_open_cover()
        except BaseException:
            self._moving = False
            self._moving_direction = None
            self._homing = False
            self._run_started_at = None
            self._restore_manual_timing()
            raise
        expected_flag = "is_closing" if direction == "close" else "is_opening"
        owns_timing = self._owns_manual_timing(cover)
        started_ok = (
            owns_timing
            and bool(getattr(cover, expected_flag, False))
            and not bool(getattr(cover, "_is_tilting", False))
        )
        if not started_ok:
            self._moving = False
            self._moving_direction = None
            self._homing = False
            self._run_started_at = None
            try:
                if owns_timing and _cover_is_moving_or_settling(cover):
                    await _async_stop_cover_and_wait(cover)
            finally:
                self._restore_manual_timing()
            if homing:
                return await self.async_step_homing_open_retry()
            if direction == "close":
                return await self.async_step_timed_close_retry()
            return await self.async_step_timed_open_retry()
        self._expected_run_gen = getattr(cover, "_run_generation", None)
        cover_started = getattr(cover, "_run_started_at", None)
        self._run_started_at = (
            float(cover_started)
            if isinstance(cover_started, (int, float))
            else time.monotonic()
        )
        return None

    async def _stop_homing_motion(self, cover: Any) -> bool:
        """Stop an untimed homing run and release manual timing ownership."""
        was_moving = self._moving
        prev_cover = self._manual_timing_cover
        self._moving = False
        self._moving_direction = None
        self._homing = False
        self._run_started_at = None
        self._expected_run_gen = None
        owns_timing = self._owns_manual_timing(cover)
        reloaded_stop_target = (
            was_moving
            and prev_cover is not None
            and cover is not prev_cover
            and _can_stop_reloaded_cover(cover, "open")
        )
        try:
            if (owns_timing and _cover_is_moving_or_settling(cover)) or reloaded_stop_target:
                return await _async_stop_cover_and_wait(cover)
            return True
        finally:
            self._restore_manual_timing()

    async def _stop_motion_and_measure(
        self, cover: Any, entity_id: str | None, direction: str
    ) -> float | None:
        """Stop a continuously moving run and capture valid duration, or return None to retry."""
        was_moving = self._moving
        moving_direction = self._moving_direction or direction
        prev_cover = self._manual_timing_cover
        self._moving = False
        self._moving_direction = None
        started_at = self._run_started_at
        self._run_started_at = None
        expected_gen = self._expected_run_gen
        self._expected_run_gen = None
        expected_flag = "is_closing" if direction == "close" else "is_opening"
        owns_timing = self._owns_manual_timing(cover)
        reloaded_stop_target = (
            was_moving
            and prev_cover is not None
            and cover is not prev_cover
            and _can_stop_reloaded_cover(cover, moving_direction)
        )
        continuous_motion = (
            owns_timing
            and (expected_gen is None or getattr(cover, "_run_generation", None) == expected_gen)
            and bool(getattr(cover, expected_flag, False))
            and not bool(getattr(cover, "_is_tilting", False))
            and getattr(cover, "actuator_locked", None) is not True
        )
        try:
            if not continuous_motion:
                if (owns_timing and _cover_is_moving_or_settling(cover)) or reloaded_stop_target:
                    await _async_stop_cover_and_wait(cover)
                return None

            live_started = getattr(cover, "_run_started_at", None)
            if isinstance(live_started, (int, float)):
                started_at = float(live_started)

            stop_ok = await _async_stop_cover_and_wait(cover)
            if not stop_ok:
                return None

            measured = self._fresh_last_run_seconds(cover, entity_id, direction)
            if (
                measured is None
                and getattr(cover, "_run_started_at", None) is not None
            ):
                deadline = time.monotonic() + _STOP_ECHO_WAIT_SECONDS
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                    measured = self._fresh_last_run_seconds(cover, entity_id, direction)
                    if measured is not None or getattr(cover, "_run_started_at", None) is None:
                        break
            if _cover_is_moving_or_settling(cover):
                return None
            raw_duration = (
                measured
                if measured is not None
                else (
                    time.monotonic() - started_at
                    if started_at is not None
                    else float(DEFAULT_TRAVEL_TIME)
                )
            )
            if not (
                math.isfinite(raw_duration)
                and CALIBRATION_MIN_RUN <= raw_duration <= CALIBRATION_MAX_RUN
            ):
                return None
            return round(raw_duration, 1)
        finally:
            self._restore_manual_timing()

    def _restore_manual_timing(self) -> None:
        """Restore timer settling for this flow's owner token without stopping the motor."""
        target = self._manual_timing_cover
        self._manual_timing_cover = None
        if target is not None and hasattr(target, "end_manual_timing"):
            target.end_manual_timing(self)

    async def _async_validate_and_save(
        self,
        step_id: str,
        cover: Any,
        entity_id: str | None,
        user_input: dict[str, Any],
        placeholders: dict[str, str],
    ) -> RepairsFlowResult:
        """Validate submitted down/up travel times, persist on live cover, and clear issues."""
        if self._is_busy_with_other_calibration(cover):
            return self.async_abort(reason="calibration_in_progress")

        errors: dict[str, str] = {}
        try:
            down = float(user_input["travel_time_down"])
            up = float(user_input["travel_time_up"])
        except (KeyError, TypeError, ValueError):
            down, up = self._default_travel_times(cover, entity_id)
            errors["base"] = "invalid_travel_time"
        else:
            if (
                not math.isfinite(down)
                or not math.isfinite(up)
                or not (CALIBRATION_MIN_RUN <= down <= CALIBRATION_MAX_RUN)
                or not (CALIBRATION_MIN_RUN <= up <= CALIBRATION_MAX_RUN)
            ):
                errors["base"] = "invalid_travel_time"

        if not errors:
            try:
                await cover.async_set_travel_time(
                    travel_time_down=round(down, 1),
                    travel_time_up=round(up, 1),
                )
            except ServiceValidationError as err:
                err_key = getattr(err, "translation_key", None)
                errors["base"] = (
                    err_key
                    if isinstance(err_key, str)
                    and err_key
                    and err_key != "travel_time_out_of_range"
                    else "invalid_travel_time"
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Failed saving manual travel times for %s: %s", entity_id, err)
                return self.async_abort(reason="save_failed")
            else:
                rounded_down = round(down, 1)
                rounded_up = round(up, 1)
                if (
                    step_id == "confirm_save"
                    and self._last_confirmed_end_stop is not None
                    and self._last_confirmed_cover is cover
                    and cover is not None
                    and (
                        self._last_confirmed_gen is None
                        or getattr(cover, "_run_generation", None)
                        == self._last_confirmed_gen
                    )
                    and not _cover_is_moving_or_settling(cover)
                ):
                    if (
                        self._last_confirmed_end_stop == "open"
                        and hasattr(cover, "confirm_open_end_stop")
                    ):
                        cover.confirm_open_end_stop()
                    elif (
                        self._last_confirmed_end_stop == "closed"
                        and hasattr(cover, "confirm_closed_end_stop")
                    ):
                        cover.confirm_closed_end_stop()
                if self._entry_id and self._device_id:
                    async_delete_cover_cutoff_issue(
                        self.hass, self._entry_id, self._device_id, entity_id
                    )
                    async_delete_cover_manual_calibration_issue(
                        self.hass, self._entry_id, self._device_id
                    )
                if self._gateway_scoped:
                    self._last_saved_name = self._cover_name
                    self._last_saved_down = rounded_down
                    self._last_saved_up = rounded_up
                    return await self.async_step_saved_next()
                return self.async_create_entry(data={})

        clamped_down = (
            min(CALIBRATION_MAX_RUN, max(CALIBRATION_MIN_RUN, down))
            if math.isfinite(down)
            else float(DEFAULT_TRAVEL_TIME)
        )
        clamped_up = (
            min(CALIBRATION_MAX_RUN, max(CALIBRATION_MIN_RUN, up))
            if math.isfinite(up)
            else float(DEFAULT_TRAVEL_TIME)
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=_travel_time_schema(clamped_down, clamped_up),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_select_cover(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Pick a calibratable cover on this gateway (gateway-scoped manual calibration)."""
        uncal_suffix, finish_label = await self._async_selector_labels()
        choices = self._calibratable_gateway_covers(uncal_suffix)
        if not choices:
            if self._entry_id:
                async_delete_cover_manual_calibration_issue(self.hass, self._entry_id)
            return self.async_abort(reason="no_calibratable_covers")
        if user_input is not None:
            selected = str(user_input.get("cover") or "")
            if selected == _SELECT_COVER_FINISH:
                return await self.async_step_finish()
            for dev_id, plain_name, _label, eid, _is_cal in choices:
                if dev_id == selected:
                    self._device_id = dev_id
                    self._entity_id = eid or ""
                    self._cover_name = plain_name
                    self._reset_cover_measurements()
                    return await self.async_step_init()
            return self.async_abort(reason="cover_missing")
        self._device_id = ""
        self._entity_id = ""
        self._cover_name = ""
        self._reset_cover_measurements()
        options = [
            *(
                selector.SelectOptionDict(value=dev_id, label=dropdown_label)
                for dev_id, _plain, dropdown_label, _eid, _is_cal in choices
            ),
            selector.SelectOptionDict(value=_SELECT_COVER_FINISH, label=finish_label),
        ]
        return self.async_show_form(
            step_id="select_cover",
            data_schema=flow_schema(
                {
                    vol.Required("cover", default=choices[0][0]): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options,
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
            description_placeholders={"gateway": self._gateway_name},
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Show the repair menu: guided timing, manual entry, or reset to default."""
        if self._gateway_scoped and not self._device_id:
            return await self.async_step_select_cover()
        cover, _entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        if self._reason == "legacy":
            placeholders = {
                "name": self._cover_name,
                "down": self._stored_down or "?",
                "up": self._stored_up or "?",
            }
        elif self._reason == "manual":
            placeholders = {"name": self._cover_name}
        else:
            placeholders = {
                "name": self._cover_name,
                "seconds": self._seconds or "?",
                "limit": self._limit or "?",
            }
        menu_options = ["timed_start_choice", "manual_entry"]
        if self._has_stored_calibration(cover):
            menu_options.append("reset_default")
        if self._gateway_scoped:
            menu_options.append("finish")
        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options,
            description_placeholders=placeholders,
        )

    async def async_step_timed_start_choice(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Ask the starting position before beginning guided Start -> Stop measurement."""
        _cover, _entity_id, abort_res = self._preflight_cover()
        if abort_res is not None:
            return abort_res
        self._reset_cover_measurements()
        return self.async_show_menu(
            step_id="timed_start_choice",
            menu_options=["timed_close_start", "timed_open_start", "homing_open_start"],
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_timed_close_start(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Start guided timing from fully open (close first, then open)."""
        self._reset_cover_measurements()
        self._first_direction = "close"
        return await self.async_step_timed_close_ready()

    async def async_step_timed_open_start(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Start guided timing from fully closed (open first, then close)."""
        self._reset_cover_measurements()
        self._first_direction = "open"
        return await self.async_step_timed_open_ready()

    async def async_step_homing_open_start(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Move the cover to its fully open end stop before timing the closing run."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        self._reset_cover_measurements()
        self._first_direction = "close"
        try:
            motion_abort = await self._start_motion(cover, entity_id, "open", homing=True)
        except HomeAssistantError as err:
            _LOGGER.warning("Failed starting homing open for %s: %s", entity_id, err)
            return self._motion_error_abort(cover)
        if motion_abort is not None:
            return motion_abort
        return await self.async_step_homing_open_stop()

    async def async_step_homing_open_stop(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Stop the untimed homing open run and proceed to timing the closing run."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        if user_input is not None:
            try:
                stop_ok = await self._stop_homing_motion(cover)
            except HomeAssistantError as err:
                _LOGGER.warning("Failed stopping homing open for %s: %s", entity_id, err)
                return self._motion_error_abort(cover)
            if not stop_ok or _cover_is_moving_or_settling(cover):
                if not bool(getattr(cover, "available", True)):
                    return self.async_abort(reason="cover_unavailable")
                return await self.async_step_homing_open_retry()
            return await self.async_step_timed_close_ready()
        return self.async_show_form(
            step_id="homing_open_stop",
            data_schema=flow_schema({}),
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_homing_open_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Prompt when the homing open run did not start or failed to stop cleanly."""
        _cover, _entity_id, abort_res = self._preflight_cover()
        if abort_res is not None:
            return abort_res
        self._reset_cover_measurements()
        return self.async_show_menu(
            step_id="homing_open_retry",
            menu_options=["homing_open_start", "timed_close_start", "manual_entry"],
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_timed_close_ready(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Prepare to start a timed closing run."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        self._measured_down = None
        self._last_confirmed_end_stop = None
        self._last_confirmed_gen = None
        self._last_confirmed_cover = None
        if user_input is not None:
            try:
                motion_abort = await self._start_motion(cover, entity_id, "close")
            except HomeAssistantError as err:
                _LOGGER.warning("Failed starting timed close for %s: %s", entity_id, err)
                return self._motion_error_abort(cover)
            if motion_abort is not None:
                return motion_abort
            return await self.async_step_timed_close_stop()
        return self.async_show_form(
            step_id="timed_close_ready",
            data_schema=flow_schema({}),
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_timed_close_stop(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Stop the cover when it reaches the closed end stop and record down time."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        if user_input is not None:
            try:
                measured_down = await self._stop_motion_and_measure(cover, entity_id, "close")
            except HomeAssistantError as err:
                _LOGGER.warning("Failed stopping timed close for %s: %s", entity_id, err)
                return self._motion_error_abort(cover)
            if measured_down is None:
                self._measured_down = None
                self._last_confirmed_end_stop = None
                self._last_confirmed_gen = None
                self._last_confirmed_cover = None
                if not bool(getattr(cover, "available", True)):
                    return self.async_abort(reason="cover_unavailable")
                return await self.async_step_timed_close_retry()
            self._measured_down = measured_down
            self._last_confirmed_end_stop = "closed"
            self._last_confirmed_gen = getattr(cover, "_run_generation", None)
            self._last_confirmed_cover = cover
            return await self.async_step_timed_close_check()
        return self.async_show_form(
            step_id="timed_close_stop",
            data_schema=flow_schema({}),
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_timed_close_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Prompt to repeat closing run when the cover stopped before Stop or failed bounds."""
        _cover, _entity_id, abort_res = self._preflight_cover()
        if abort_res is not None:
            return abort_res
        self._measured_down = None
        self._last_confirmed_end_stop = None
        self._last_confirmed_gen = None
        self._last_confirmed_cover = None
        return self.async_show_menu(
            step_id="timed_close_retry",
            menu_options=["timed_close_ready", "manual_entry"],
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_timed_close_check(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm whether the cover reached its closed end stop before keeping closing time."""
        _cover, _entity_id, abort_res = self._preflight_cover()
        if abort_res is not None:
            return abort_res
        down_val = (
            self._measured_down if self._measured_down is not None else float(DEFAULT_TRAVEL_TIME)
        )
        menu_options = (
            ["timed_open_ready", "use_same_time", "timed_close_ready", "manual_entry"]
            if self._first_direction == "close"
            else ["confirm_save", "timed_close_ready", "manual_entry"]
        )
        return self.async_show_menu(
            step_id="timed_close_check",
            menu_options=menu_options,
            description_placeholders={
                "name": self._cover_name,
                "down": f"{down_val:.1f}",
            },
        )

    async def async_step_timed_open_ready(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Prepare to start a timed opening run."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        self._measured_up = None
        self._last_confirmed_end_stop = None
        self._last_confirmed_gen = None
        self._last_confirmed_cover = None
        if user_input is not None:
            try:
                motion_abort = await self._start_motion(cover, entity_id, "open")
            except HomeAssistantError as err:
                _LOGGER.warning("Failed starting timed open for %s: %s", entity_id, err)
                return self._motion_error_abort(cover)
            if motion_abort is not None:
                return motion_abort
            return await self.async_step_timed_open_stop()
        return self.async_show_form(
            step_id="timed_open_ready",
            data_schema=flow_schema({}),
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_timed_open_stop(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Stop the cover when it reaches the open end stop and record up time."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        if user_input is not None:
            try:
                measured_up = await self._stop_motion_and_measure(cover, entity_id, "open")
            except HomeAssistantError as err:
                _LOGGER.warning("Failed stopping timed open for %s: %s", entity_id, err)
                return self._motion_error_abort(cover)
            if measured_up is None:
                self._measured_up = None
                self._last_confirmed_end_stop = None
                self._last_confirmed_gen = None
                self._last_confirmed_cover = None
                if not bool(getattr(cover, "available", True)):
                    return self.async_abort(reason="cover_unavailable")
                return await self.async_step_timed_open_retry()
            self._measured_up = measured_up
            self._last_confirmed_end_stop = "open"
            self._last_confirmed_gen = getattr(cover, "_run_generation", None)
            self._last_confirmed_cover = cover
            return await self.async_step_timed_open_check()
        return self.async_show_form(
            step_id="timed_open_stop",
            data_schema=flow_schema({}),
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_timed_open_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Prompt to repeat opening run when the cover stopped before Stop or failed bounds."""
        _cover, _entity_id, abort_res = self._preflight_cover()
        if abort_res is not None:
            return abort_res
        self._measured_up = None
        self._last_confirmed_end_stop = None
        self._last_confirmed_gen = None
        self._last_confirmed_cover = None
        return self.async_show_menu(
            step_id="timed_open_retry",
            menu_options=["timed_open_ready", "manual_entry"],
            description_placeholders={"name": self._cover_name},
        )

    async def async_step_timed_open_check(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm whether the cover reached its open end stop before continuing or saving."""
        _cover, _entity_id, abort_res = self._preflight_cover()
        if abort_res is not None:
            return abort_res
        up_val = (
            self._measured_up if self._measured_up is not None else float(DEFAULT_TRAVEL_TIME)
        )
        menu_options = (
            ["timed_close_ready", "use_same_time", "timed_open_ready", "manual_entry"]
            if self._first_direction == "open"
            else ["confirm_save", "timed_open_ready", "manual_entry"]
        )
        return self.async_show_menu(
            step_id="timed_open_check",
            menu_options=menu_options,
            description_placeholders={
                "name": self._cover_name,
                "up": f"{up_val:.1f}",
            },
        )

    async def async_step_use_same_time(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Apply leg 1's measured duration to both closing and opening directions."""
        if self._first_direction == "close" and self._measured_down is not None:
            self._measured_up = self._measured_down
        elif self._measured_up is not None:
            self._measured_down = self._measured_up
        return await self.async_step_confirm_save()

    async def async_step_saved_next(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Offer calibrating another cover or finishing the gateway-scoped session."""
        return self.async_show_menu(
            step_id="saved_next",
            menu_options=["select_cover", "finish"],
            description_placeholders={
                "name": self._last_saved_name,
                "down": f"{self._last_saved_down or 0.0:.1f}",
                "up": f"{self._last_saved_up or 0.0:.1f}",
            },
        )

    async def async_step_reset_next(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Offer calibrating another cover or finishing after resetting one cover."""
        return self.async_show_menu(
            step_id="reset_next",
            menu_options=["select_cover", "finish"],
            description_placeholders={"name": self._last_saved_name},
        )

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Finish the gateway-scoped calibration repair flow and dismiss its notification."""
        if self._entry_id:
            async_delete_cover_manual_calibration_issue(self.hass, self._entry_id)
        return self.async_create_entry(data={})

    async def async_step_manual_entry(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Manually enter closing and opening travel times."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        placeholders = {"name": self._cover_name}
        if user_input is not None:
            return await self._async_validate_and_save(
                "manual_entry", cover, entity_id, user_input, placeholders
            )
        default_down, default_up = self._default_travel_times(cover, entity_id)
        return self.async_show_form(
            step_id="manual_entry",
            data_schema=_travel_time_schema(default_down, default_up),
            description_placeholders=placeholders,
        )

    async def async_step_confirm_save(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Review and save measured travel times."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        fallback_down, fallback_up = self._default_travel_times(cover, entity_id)
        down_val = self._measured_down if self._measured_down is not None else fallback_down
        up_val = self._measured_up if self._measured_up is not None else fallback_up
        placeholders = {
            "name": self._cover_name,
            "down": f"{down_val:.1f}",
            "up": f"{up_val:.1f}",
        }
        if user_input is not None:
            return await self._async_validate_and_save(
                "confirm_save", cover, entity_id, user_input, placeholders
            )
        return self.async_show_form(
            step_id="confirm_save",
            data_schema=_travel_time_schema(down_val, up_val),
            description_placeholders=placeholders,
        )

    async def async_step_reset_default(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm resetting travel times back to default/YAML and clearing repair issues."""
        cover, entity_id, abort_res = self._preflight_cover()
        if abort_res is not None or cover is None:
            return abort_res or self.async_abort(reason="cover_missing")
        if user_input is not None:
            if self._is_busy_with_other_calibration(cover):
                return self.async_abort(reason="calibration_in_progress")
            try:
                await cover.async_reset_travel_time()
            except HomeAssistantError as err:
                _LOGGER.warning("Failed resetting travel times for %s: %s", entity_id, err)
                return self.async_abort(reason="save_failed")
            if self._entry_id and self._device_id:
                async_delete_cover_cutoff_issue(
                    self.hass, self._entry_id, self._device_id, entity_id
                )
                async_delete_cover_manual_calibration_issue(
                    self.hass, self._entry_id, self._device_id
                )
            if self._gateway_scoped:
                self._last_saved_name = self._cover_name
                return await self.async_step_reset_next()
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="reset_default",
            data_schema=flow_schema({}),
            description_placeholders={"name": self._cover_name},
        )

    @callback
    def async_remove(self) -> None:
        """Stop the motor and restore timer settling if the modal is dismissed mid-run."""
        expected_gen = self._expected_run_gen
        self._expected_run_gen = None
        moving_direction = self._moving_direction
        self._moving_direction = None
        self._homing = False
        if not self._moving:
            self._restore_manual_timing()
            return
        self._moving = False
        self._run_started_at = None
        hass: HomeAssistant | None = getattr(self, "hass", None)
        cover = self._manual_timing_cover
        owns_run = self._owns_manual_timing(cover)
        self._manual_timing_cover = None
        if cover is not None and hasattr(cover, "end_manual_timing"):
            cover.end_manual_timing(self)
        if hass is None:
            return
        live_cover, _ = self._resolve_live_cover() if cover is not None else (None, None)
        reloaded_target = (
            live_cover
            if live_cover is not None
            and live_cover is not cover
            and _can_stop_reloaded_cover(live_cover, moving_direction)
            else None
        )
        if reloaded_target is not None:
            target_cover: Any = reloaded_target
            run_gen: int | None = getattr(reloaded_target, "_run_generation", None)
            reloaded_was_moving = _cover_is_moving_or_settling(reloaded_target)
            is_reloaded = True
        elif (
            owns_run
            and cover is not None
            and hasattr(cover, "async_stop_cover")
            and _cover_is_moving_or_settling(cover)
        ):
            target_cover = cover
            run_gen = expected_gen
            reloaded_was_moving = False
            is_reloaded = False
        else:
            return

        async def _stop_if_still_our_run(
            stop_cover: Any = target_cover,
            stop_gen: int | None = run_gen,
            reloaded: bool = is_reloaded,
            was_moving_at_remove: bool = reloaded_was_moving,
            stop_dir: str | None = moving_direction,
        ) -> None:
            cur_gen = getattr(stop_cover, "_run_generation", None)
            if reloaded:
                if not _can_stop_reloaded_cover(stop_cover, stop_dir):
                    return
                now_moving = _cover_is_moving_or_settling(stop_cover)
                if was_moving_at_remove:
                    if not now_moving or (stop_gen is not None and cur_gen != stop_gen):
                        return
                elif stop_gen is not None:
                    valid_gens = (stop_gen, stop_gen + 1) if now_moving else (stop_gen,)
                    if cur_gen not in valid_gens:
                        return
            else:
                allowed_gens = (
                    (stop_gen, stop_gen + 1)
                    if stop_gen is not None and bool(getattr(stop_cover, "_advanced", False))
                    else ((stop_gen,) if stop_gen is not None else ())
                )
                if (
                    (stop_gen is not None and cur_gen not in allowed_gens)
                    or getattr(stop_cover, "_manual_timing_owner", None) is not None
                    or not _cover_is_moving_or_settling(stop_cover)
                ):
                    return
            try:
                await stop_cover.async_stop_cover()
            except HomeAssistantError as err:
                _LOGGER.warning(
                    "Failed stopping cover %s after calibration dialog dismissal: %s",
                    getattr(
                        stop_cover,
                        "entity_id",
                        self._entity_id or self._device_id,
                    ),
                    err,
                )

        hass.async_create_task(_stop_if_still_our_run())


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, Any] | None,
) -> RepairsFlow:
    """Create a repair fix flow."""
    if issue_id.startswith(f"{ISSUE_INCOMPATIBLE_DECODER}_"):
        flow: RepairsFlow = IncompatibleDecoderRepairFlow(data or {})
        flow.hass = hass
        return flow
    if issue_id.startswith(f"{ISSUE_SHARED_BUS_DETECTED}_"):
        shared_flow: RepairsFlow = SharedBusRepairFlow(data or {})
        shared_flow.hass = hass
        return shared_flow
    if (
        issue_id.startswith(f"{ISSUE_COVER_CALIBRATION_CUTOFF}_")
        or issue_id.startswith(f"{ISSUE_COVER_LEGACY_CUTOFF}_")
        or issue_id.startswith(f"{ISSUE_COVER_MANUAL_CALIBRATION}_")
    ):
        flow_data = dict(data or {})
        if "reason" not in flow_data:
            if issue_id.startswith(f"{ISSUE_COVER_LEGACY_CUTOFF}_"):
                flow_data["reason"] = "legacy"
            elif issue_id.startswith(f"{ISSUE_COVER_MANUAL_CALIBRATION}_"):
                flow_data["reason"] = "manual"
            else:
                flow_data["reason"] = "cutoff"
        cover_flow: RepairsFlow = CoverManualCalibrationRepairFlow(flow_data)
        cover_flow.hass = hass
        return cover_flow
    from homeassistant.components.repairs import ConfirmRepairFlow

    confirm_flow: RepairsFlow = ConfirmRepairFlow()
    confirm_flow.hass = hass
    return confirm_flow


def async_delete_incompatible_decoder_issue(
    hass: HomeAssistant, entry_id: str, decoder_id: str
) -> None:
    """Delete the incompatible decoder repair issue."""
    slug_id = decoder_id.replace(".", "_")
    async_delete_issue(hass, DOMAIN, f"{ISSUE_INCOMPATIBLE_DECODER}_{entry_id}_{slug_id}")


def async_prune_incompatible_decoder_issues(
    hass: HomeAssistant, entry_id: str, configured_decoders: Iterable[str]
) -> None:
    """Delete the incompatible-decoder issues of decoders that are no longer configured.

    The issue id carries the decoder's entity_id with dots replaced, which
    cannot be turned back into an entity_id; the comparison is therefore made
    on issue ids, built here by the same rule the create helper uses.
    """
    prefix = f"{ISSUE_INCOMPATIBLE_DECODER}_{entry_id}_"
    keep = {
        f"{prefix}{decoder_id.replace('.', '_')}" for decoder_id in configured_decoders
    }
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in keep:
            async_delete_issue(hass, DOMAIN, issue_id)
