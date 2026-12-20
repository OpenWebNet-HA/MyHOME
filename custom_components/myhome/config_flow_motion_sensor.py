"""Config subentry flow for manually declared WHO=1 motion sensors."""

from __future__ import annotations

import typing

import voluptuous as vol
from homeassistant.config_entries import ConfigSubentryFlow, SubentryFlowResult
from homeassistant.const import CONF_NAME
from homeassistant.helpers import selector
from voluptuous import Required

from .const import (
    BUS_ROUTING,
    CONF_BUS_INTERFACE,
    CONF_INVERTED,
    CONF_TIMEOUT,
    CONF_WHERE,
    CONF_WHO,
    MAX_MOTION_TIMEOUT,
    MIN_MOTION_TIMEOUT,
    SUBENTRY_TYPE_EXPOSE,
    SUBENTRY_TYPE_MOTION_SENSOR,
)
from .data import get_runtime_data
from .expose import is_exposed_on_bus
from .ignored import IgnoredAddresses
from .motion_sensor import (
    load_motion_sensor_subentries as load_motion_sensor_subentries,
)
from .motion_sensor import (
    parse_motion_sensor_timeout,
    parse_motion_sensor_where,
    prune_motion_sensor_subentry_entity,
)
from .typing_compat import flow_schema
from .where_grammar import diagnose_apl_where


class MotionSensorSubentryFlowHandler(ConfigSubentryFlow):
    """Handle ConfigSubentryFlow for WHO=1 motion / PIR sensors."""

    def _build_schema(
        self, defaults: typing.Mapping[str, typing.Any]
    ) -> typing.Any:
        """Build form schema for adding or reconfiguring a motion sensor subentry."""
        where_raw = str(defaults.get(CONF_WHERE, "") or "")
        iface_raw = str(defaults.get(CONF_BUS_INTERFACE, "") or "")
        where_default = (
            f"{where_raw}{BUS_ROUTING}{iface_raw}"
            if where_raw and iface_raw and BUS_ROUTING not in where_raw
            else where_raw
        )
        name_default = str(defaults.get(CONF_NAME, "") or "")
        try:
            timeout_default = parse_motion_sensor_timeout(defaults.get(CONF_TIMEOUT))
        except ValueError:
            timeout_default = None
        inverted_default = bool(defaults.get(CONF_INVERTED, False))

        schema_dict: dict[typing.Any, typing.Any] = {
            Required(
                CONF_WHERE,
                description={"suggested_value": where_default},
            ): selector.TextSelector(),
            vol.Optional(
                CONF_NAME,
                description={"suggested_value": name_default},
            ): selector.TextSelector(),
            vol.Optional(
                CONF_TIMEOUT,
                description=(
                    {"suggested_value": timeout_default}
                    if timeout_default is not None
                    else None
                ),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=float(MIN_MOTION_TIMEOUT),
                    max=float(MAX_MOTION_TIMEOUT),
                    step=1.0,
                    unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_INVERTED,
                default=inverted_default,
            ): selector.BooleanSelector(),
        }
        return flow_schema(schema_dict)

    def _validate_and_clean(
        self,
        user_input: dict[str, typing.Any],
        *,
        exclude_subentry_id: str | None = None,
    ) -> tuple[dict[str, typing.Any], dict[str, str], dict[str, str], str]:
        """Validate subentry user_input and return (cleaned_data, errors, placeholders, title)."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}

        raw_where = user_input.get(CONF_WHERE)
        where_str = (
            ""
            if raw_where is None or isinstance(raw_where, bool)
            else str(raw_where).strip()
        )
        norm_where = ""
        norm_if: str | None = None
        if not where_str:
            errors[CONF_WHERE] = "where_required"
        else:
            diag = diagnose_apl_where(where_str)
            if diag is not None:
                err_key, err_placeholders = diag
                errors[CONF_WHERE] = err_key
                placeholders.update(err_placeholders)
            else:
                try:
                    norm_where, norm_if = parse_motion_sensor_where(
                        where_str, user_input.get(CONF_BUS_INTERFACE)
                    )
                except ValueError:
                    errors[CONF_WHERE] = "invalid_where_interface"

        raw_name = user_input.get(CONF_NAME)
        name = (
            ""
            if raw_name is None or isinstance(raw_name, bool)
            else str(raw_name).strip()
        )

        timeout: int | None = None
        try:
            timeout = parse_motion_sensor_timeout(user_input.get(CONF_TIMEOUT))
        except ValueError:
            errors[CONF_TIMEOUT] = "invalid_timeout"

        inverted = bool(user_input.get(CONF_INVERTED, False))

        if errors:
            return {}, errors, placeholders, ""

        entry = self._get_entry()
        candidate_pair = (norm_where, norm_if)
        full_where = (
            f"{norm_where}{BUS_ROUTING}{norm_if}" if norm_if else norm_where
        )

        if IgnoredAddresses.from_config_entry(entry).is_ignored(
            1, norm_where, norm_if
        ):
            errors[CONF_WHERE] = "address_ignored"
            return {}, errors, placeholders, ""

        if is_exposed_on_bus(self.hass, entry, 1, full_where):
            errors[CONF_WHERE] = "address_exposed"
            return {}, errors, placeholders, ""

        subentries = getattr(entry, "subentries", None) or {}
        for sub_id, subentry in subentries.items():
            if exclude_subentry_id and str(sub_id) == exclude_subentry_id:
                continue
            sub_type = getattr(subentry, "subentry_type", None)
            sdata = dict(getattr(subentry, "data", None) or {})
            if sub_type == SUBENTRY_TYPE_EXPOSE:
                if str(sdata.get(CONF_WHO)) != "1":
                    continue
                try:
                    e_where, e_if = parse_motion_sensor_where(
                        sdata.get(CONF_WHERE), sdata.get(CONF_BUS_INTERFACE)
                    )
                except ValueError:
                    continue
                if (e_where, e_if) == candidate_pair:
                    errors[CONF_WHERE] = "address_exposed"
                    return {}, errors, placeholders, ""
                continue
            if sub_type != SUBENTRY_TYPE_MOTION_SENSOR:
                continue
            try:
                s_where, s_if = parse_motion_sensor_where(
                    sdata.get(CONF_WHERE), sdata.get(CONF_BUS_INTERFACE)
                )
            except ValueError:
                continue
            if (s_where, s_if) == candidate_pair:
                errors["base"] = "already_configured"
                return {}, errors, placeholders, ""

        # Allow creating a subentry for an address that only exists as a bus-discovered
        # registry entity so users can configure a timeout override from the UI; only
        # reject explicit non-subentry YAML WHO=1 binary_sensor declarations.
        runtime = get_runtime_data(entry)
        if runtime is not None:
            for cfg in runtime.platforms.get("binary_sensor", {}).values():
                if not isinstance(cfg, dict) or str(cfg.get(CONF_WHO)) != "1":
                    continue
                if cfg.get("subentry_id"):
                    # Active subentries are checked live against ``entry.subentries`` above;
                    # deleting a subentry does not synchronously clear runtime_data before
                    # reload, so skipping subentry-sourced runtime entries lets users delete
                    # and re-add cleanly.
                    continue
                try:
                    c_where, c_if = parse_motion_sensor_where(
                        cfg.get(CONF_WHERE), cfg.get(CONF_BUS_INTERFACE)
                    )
                except ValueError:
                    continue
                if (c_where, c_if) == candidate_pair:
                    errors["base"] = "already_configured"
                    return {}, errors, placeholders, ""

        cleaned: dict[str, typing.Any] = {
            CONF_WHO: "1",
            CONF_WHERE: norm_where,
            CONF_INVERTED: inverted,
        }
        if norm_if is not None:
            cleaned[CONF_BUS_INTERFACE] = norm_if
        if name:
            cleaned[CONF_NAME] = name
        if timeout is not None:
            cleaned[CONF_TIMEOUT] = timeout

        title = (
            f"{name} (WHO 1 / WHERE {full_where})"
            if name
            else f"Motion Sensor (WHO 1 / WHERE {full_where})"
        )
        return cleaned, errors, placeholders, title

    async def async_step_user(
        self, user_input: dict[str, typing.Any] | None = None
    ) -> SubentryFlowResult:
        """Handle adding a new WHO=1 motion sensor subentry."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        if user_input is not None:
            cleaned, errors, placeholders, title = self._validate_and_clean(
                user_input
            )
            if not errors:
                entry = self._get_entry()
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_create_entry(title=title, data=cleaned)

        return self.async_show_form(
            step_id="user",
            data_schema=self._build_schema(user_input or {}),
            errors=errors,
            description_placeholders=placeholders or None,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, typing.Any] | None = None
    ) -> SubentryFlowResult:
        """Handle reconfiguring an existing WHO=1 motion sensor subentry."""
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        entry = self._get_entry()
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            cleaned, errors, placeholders, title = self._validate_and_clean(
                user_input, exclude_subentry_id=subentry.subentry_id
            )
            if not errors:
                old_data = dict(getattr(subentry, "data", None) or {})
                try:
                    old_pair: tuple[str, str | None] | None = parse_motion_sensor_where(
                        old_data.get(CONF_WHERE), old_data.get(CONF_BUS_INTERFACE)
                    )
                except ValueError:
                    old_pair = None
                new_pair = (cleaned[CONF_WHERE], cleaned.get(CONF_BUS_INTERFACE))
                if old_pair is not None and old_pair != new_pair:
                    prune_motion_sensor_subentry_entity(
                        self.hass,
                        entry,
                        old_pair[0],
                        old_pair[1],
                        subentry_id=subentry.subentry_id,
                    )
                return self.async_update_reload_and_abort(
                    entry, subentry, title=title, data=cleaned
                )

        defaults = (
            dict(user_input) if user_input is not None else dict(subentry.data)
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._build_schema(defaults),
            errors=errors,
            description_placeholders=placeholders or None,
        )
