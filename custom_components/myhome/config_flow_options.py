"""Options flow handler for MyHOME."""

from __future__ import annotations

import ipaddress
import typing
from types import SimpleNamespace

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, OptionsFlowWithReload
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PASSWORD
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import selector
from voluptuous import All, Coerce, In, Range, Required

from .config_flow_audio import OptionsFlowAudioMixin
from .config_flow_topology import OptionsFlowTopologyMixin
from .const import (
    CONF_ADDRESS,
    CONF_AUTO_JOIN_STREAMING,
    CONF_BROADCAST_RESYNC,
    CONF_CLEAR_PASSWORD,
    CONF_FIRMWARE,
    CONF_GENERATE_EVENTS,
    CONF_IGNORED_ADDRESSES,
    CONF_OWN_PASSWORD,
    CONF_REAPPLY_ACTUATOR_LOCKS,
    CONF_SERIAL_PORT,
    CONF_STANDALONE_ZONES,
    CONF_TRANSITION_MODE,
    CONF_TUNER_PICTURES,
    CONF_WORKER_COUNT,
    DEFAULT_AUTO_JOIN_STREAMING,
    DEFAULT_TRANSITION_MODE,
    DOMAIN,
    IDENTIFICATION_MANUAL,
    IDENTIFICATION_SERIAL,
    SUPPORTED_GATEWAY_MODELS,
)
from .gateway import (
    _resolve_model_key,
    async_delete_unsupported_gateway_issue,
    command_session_default,
    command_session_limit,
    gateway_remote_blocked_whos,
)
from .ignored import validate_ignored_addresses
from .legacy_yaml import CONF_MIGRATED_YAML_PLATFORMS
from .panel import (
    CONF_SHOW_SIDEBAR,
    async_get_panel_sidebar,
    async_set_panel_sidebar,
    panel_gateway_path,
)
from .repairs import async_delete_legacy_yaml_imported_issue
from .topology import (
    entry_for_mac,
    entry_is_follower,
    entry_mac,
    entry_primary_mac,
    topology_signature,
)
from .typing_compat import flow_schema
from .where_grammar import validate_standalone_zones

CONF_CLEAR_MIGRATED_YAML = "clear_migrated_yaml"

_PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)


class MyhomeOptionsFlowHandler(
    OptionsFlowAudioMixin, OptionsFlowTopologyMixin, OptionsFlowWithReload
):
    """Handle MyHome options (general settings + decoder mapping)."""

    def __init__(self, config_entry: ConfigEntry = None):  # type: ignore
        """Initialize MyHome options flow."""
        self._config_entry = config_entry
        self.options: dict[str, typing.Any] | None = None
        self.data: dict[str, typing.Any] | None = None

    @property
    def config_entry(self):  # type: ignore
        """Return the config entry for this options flow."""
        if self._config_entry is not None:
            return self._config_entry
        if hasattr(self, "handler") and self.hass:  # type: ignore
            return self.hass.config_entries.async_get_entry(self.handler)
        return None

    async def async_step_init(self, user_input: dict[str, typing.Any] | None = None) -> typing.Any:
        """Keep panel access separate from gateway connection settings."""
        return self.async_show_menu(step_id="init", menu_options=["panel", "user"])

    async def async_step_panel(self, user_input: dict[str, typing.Any] | None = None) -> typing.Any:
        """Link to this gateway's panel and manage its shared sidebar shortcut."""
        errors = {}
        if user_input is not None:
            try:
                await async_set_panel_sidebar(self.hass, user_input[CONF_SHOW_SIDEBAR])
            except OSError:
                errors["base"] = "panel_save_failed"
            else:
                return self.async_create_entry(title="", data=dict(self.config_entry.options))
        visible = await async_get_panel_sidebar(self.hass)
        return self.async_show_form(
            step_id="panel",
            data_schema=flow_schema({Required(CONF_SHOW_SIDEBAR, default=visible): bool}),
            description_placeholders={
                "panel_url": panel_gateway_path(self.config_entry.entry_id),
            },
            errors=errors,
        )

    def _initialize_options(self) -> None:
        """Prepare gateway settings only when entering their existing form."""
        data = dict(self.config_entry.data)
        options = dict(self.config_entry.options)
        options.setdefault(
            CONF_WORKER_COUNT, command_session_default(data.get(CONF_NAME))
        )
        options.setdefault(CONF_GENERATE_EVENTS, False)
        options.setdefault(CONF_BROADCAST_RESYNC, True)
        if CONF_SERIAL_PORT not in data:
            options.setdefault(CONF_REAPPLY_ACTUATOR_LOCKS, False)
            options.setdefault(CONF_TRANSITION_MODE, DEFAULT_TRANSITION_MODE)
            options.setdefault(CONF_AUTO_JOIN_STREAMING, DEFAULT_AUTO_JOIN_STREAMING)
        options.setdefault(CONF_IGNORED_ADDRESSES, [])
        self.options = options
        self.data = data

    async def async_step_user(self, user_input=None, errors=None):  # type: ignore
        """Manage general settings and decoder mapping."""
        errors = errors or {}
        limit_model: str | None = None

        if self.options is None:
            self._initialize_options()
        assert self.options is not None and self.data is not None
        has_stored_password = bool(self.data.get(CONF_PASSWORD))

        is_serial = CONF_SERIAL_PORT in self.data
        gateway = getattr(getattr(self.config_entry, "runtime_data", None), "gateway", None)
        supports_zones = True
        if is_serial:
            model = _resolve_model_key(self.data.get(CONF_NAME))
            supports_zones = getattr(gateway, "is_zigbee_address_family", False) is not True and model != "3578"
            if gateway is None and model not in {"3578", "L4686SDK"}:
                # The USB flow probes only OpenZigBee sticks. A renamed entry
                # can also retain its original connection in the registry.
                mac = self.data.get(CONF_MAC)
                supports_zones = self.data.get("model_source") != IDENTIFICATION_SERIAL and not any(
                    (dr.CONNECTION_ZIGBEE, mac) in device.connections
                    for device in dr.async_entries_for_config_entry(dr.async_get(self.hass), self.config_entry.entry_id)
                )
        snapshot = self.options.get(CONF_MIGRATED_YAML_PLATFORMS)
        has_snapshot = isinstance(snapshot, dict) and any(snapshot.values())

        if user_input is not None:
            if not is_serial:
                self._validate_audio_decoders(user_input, errors)

                limit_model = user_input.get(CONF_NAME, self.data.get(CONF_NAME))
                session_limit = command_session_limit(limit_model)
                if (
                    session_limit is not None
                    and int(user_input[CONF_WORKER_COUNT]) > session_limit
                ):
                    errors[CONF_WORKER_COUNT] = "worker_count_above_gateway_limit"

            # Home Assistant frontend (ha-selector-text / ha-form) omits non-required
            # fields from user_input when cleared. Defaulting to "" ensures self.options
            # is cleared to [] rather than preserving stale addresses (#612).
            ignored_raw = user_input.get(CONF_IGNORED_ADDRESSES, "")
            parsed_ignored, is_valid = validate_ignored_addresses(ignored_raw)
            if not is_valid:
                errors[CONF_IGNORED_ADDRESSES] = "invalid_ignored_address"

            standalone_zones: list[str] = []
            normalized_host: str | None = None
            submitted_password: typing.Any = None
            clear_password = False
            if supports_zones:
                # As for the ignored addresses: a cleared field is left out of user_input.
                standalone_zones, zones_valid = validate_standalone_zones(
                    user_input.get(CONF_STANDALONE_ZONES, "")
                )
                if not zones_valid:
                    errors[CONF_STANDALONE_ZONES] = "invalid_standalone_zone"

            if not is_serial:
                try:
                    normalized_host = str(
                        ipaddress.IPv4Address(user_input.get(CONF_ADDRESS))
                    )
                except ipaddress.AddressValueError:
                    errors[CONF_ADDRESS] = "invalid_ip"

                submitted_password = user_input.get(CONF_OWN_PASSWORD)
                clear_password = bool(user_input.get(CONF_CLEAR_PASSWORD, False))
                if clear_password and submitted_password:
                    errors[CONF_OWN_PASSWORD] = "password_and_clear_conflict"

                if not errors:
                    self._apply_topology(user_input, errors)

            if not errors:
                old_topo_sig = topology_signature(self.config_entry)
                old_primary_mac = entry_primary_mac(self.config_entry)
                self.options[CONF_IGNORED_ADDRESSES] = parsed_ignored
                if supports_zones:
                    self.options[CONF_STANDALONE_ZONES] = standalone_zones
                self.options.update(
                    {
                        CONF_WORKER_COUNT: (
                            1 if is_serial else user_input[CONF_WORKER_COUNT]
                        )
                    }
                )
                self.options.update(
                    {CONF_GENERATE_EVENTS: user_input[CONF_GENERATE_EVENTS]}
                )
                self.options.update(
                    {CONF_BROADCAST_RESYNC: user_input.get(CONF_BROADCAST_RESYNC, True)}
                )
                if has_snapshot and user_input.get(CONF_CLEAR_MIGRATED_YAML) is True:
                    self.options.pop(CONF_MIGRATED_YAML_PLATFORMS, None)
                    async_delete_legacy_yaml_imported_issue(self.hass, self.config_entry.entry_id)
                if is_serial:
                    self.options.pop(CONF_TRANSITION_MODE, None)
                    self.options.pop(CONF_REAPPLY_ACTUATOR_LOCKS, None)
                    return self.async_create_entry(title="", data=self.options)

                if CONF_REAPPLY_ACTUATOR_LOCKS in user_input:
                    self.options[CONF_REAPPLY_ACTUATOR_LOCKS] = bool(
                        user_input[CONF_REAPPLY_ACTUATOR_LOCKS]
                    )
                else:
                    self.options.setdefault(CONF_REAPPLY_ACTUATOR_LOCKS, False)
                self.options[CONF_TRANSITION_MODE] = user_input.get(
                    CONF_TRANSITION_MODE, DEFAULT_TRANSITION_MODE
                )

                self.options[CONF_AUTO_JOIN_STREAMING] = user_input.get(
                    CONF_AUTO_JOIN_STREAMING, DEFAULT_AUTO_JOIN_STREAMING
                )

                self._persist_audio_options(user_input)

                _model_update = False
                if CONF_NAME in user_input and user_input[CONF_NAME] != self.data.get(
                    CONF_NAME
                ):
                    self.data[CONF_NAME] = user_input[CONF_NAME]
                    # An explicit choice is authoritative: drop any earlier WHO=13 label so
                    # the next device-type reply cannot overwrite it (see gateway.py).
                    self.data["model_source"] = IDENTIFICATION_MANUAL
                    _model_update = True

                current_password = self.data.get(CONF_PASSWORD) or None
                if clear_password:
                    normalized_password = None
                elif submitted_password:
                    normalized_password = submitted_password
                else:
                    normalized_password = current_password
                _data_update = (
                    not (
                        self.data.get(CONF_HOST) == normalized_host
                        and current_password == normalized_password
                    )
                    or _model_update
                )
                self.data.update({CONF_HOST: normalized_host})
                self.data.update({CONF_PASSWORD: normalized_password})

                if _data_update:
                    update_kwargs: dict[str, typing.Any] = {"data": self.data}
                    if _model_update and self.config_entry.title.endswith("Gateway"):
                        update_kwargs["title"] = f"{user_input[CONF_NAME]} Gateway"
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, **update_kwargs
                    )
                    if not gateway_remote_blocked_whos(
                        self.data.get(CONF_NAME),
                        self.data.get(CONF_HOST),
                        self.data.get(CONF_FIRMWARE),
                    ):
                        async_delete_unsupported_gateway_issue(
                            self.hass, self.config_entry.entry_id
                        )
                    # OptionsFlowWithReload only schedules a reload when entry.options
                    # change. When only connection data changed (host, password, model)
                    # and options remain identical, schedule reload explicitly so the
                    # integration restarts with the new connection parameters.
                    if self.config_entry.options == self.options:
                        self.hass.config_entries.async_schedule_reload(
                            self.config_entry.entry_id
                        )

                # Changing a follower's topology/delegated WHOs/model can change its
                # shared-bus primary's WHO=14 button creation/pruning and delegated
                # subsystem discovery; OptionsFlowWithReload only reloads this entry.
                # When this entry itself is LOADED and about to reload, defer the
                # primary reload until async_unload_entry finishes clearing this
                # entry's old runtime_data so the primary never sees a stale handler.
                proposed = SimpleNamespace(options=self.options, data=self.data)
                new_topo_sig = topology_signature(proposed)
                new_primary_mac = entry_primary_mac(proposed)
                if new_topo_sig != old_topo_sig or (
                    _model_update and (old_primary_mac or new_primary_mac)
                ):
                    my_mac = entry_mac(self.config_entry)
                    pri_ids = [
                        pri_entry.entry_id
                        for pri_mac in dict.fromkeys(
                            m for m in (old_primary_mac, new_primary_mac) if m and m != my_mac
                        )
                        if (pri_entry := entry_for_mac(self.hass, pri_mac)) is not None
                        and getattr(pri_entry, "state", None) is ConfigEntryState.LOADED
                    ]
                    if pri_ids:
                        will_self_reload = (
                            getattr(self.config_entry, "state", None)
                            is ConfigEntryState.LOADED
                            and (_data_update or self.config_entry.options != self.options)
                        )
                        if will_self_reload:
                            pending = self.hass.data.setdefault(DOMAIN, {}).setdefault(
                                "_pending_primary_reloads", {}
                            )
                            pending[self.config_entry.entry_id] = pri_ids
                        else:
                            for pri_id in pri_ids:
                                self.hass.config_entries.async_schedule_reload(pri_id)

                return self.async_create_entry(title="", data=self.options)

        # ── Build form schema ─────────────────────────────────────────────
        submitted = user_input if (errors and user_input is not None) else None
        model_options = [m for m in SUPPORTED_GATEWAY_MODELS]
        current_model = self.data.get(CONF_NAME, "MyHomeServer1")
        if submitted and submitted.get(CONF_NAME):
            current_model = submitted[CONF_NAME]
        if current_model not in model_options:
            model_options.insert(0, current_model)
        # An entry that never finished setup since upgrading still stores a count
        # above its gateway's limit; do not offer it back only to reject it.
        suggested_workers = int(
            submitted[CONF_WORKER_COUNT]
            if submitted and CONF_WORKER_COUNT in submitted
            else self.options.get(CONF_WORKER_COUNT, 1)
        )
        current_limit = command_session_limit(current_model)
        if current_limit is not None:
            suggested_workers = min(suggested_workers, current_limit)

        suggested_ignored = (
            str(submitted.get(CONF_IGNORED_ADDRESSES) or "")
            if submitted is not None
            else (
                "\n".join(self.options.get(CONF_IGNORED_ADDRESSES, []))
                if isinstance(self.options.get(CONF_IGNORED_ADDRESSES), list)
                else str(self.options.get(CONF_IGNORED_ADDRESSES) or "")
            )
        )
        suggested_standalone = (
            str(submitted.get(CONF_STANDALONE_ZONES) or "")
            if submitted is not None
            else ", ".join(
                str(zone) for zone in self.options.get(CONF_STANDALONE_ZONES) or []
            )
        )

        if is_serial:
            schema_dict: dict[typing.Any, typing.Any] = {}
        else:
            schema_dict = {
                Required(
                    CONF_ADDRESS,
                    description={
                        "suggested_value": (
                            submitted.get(CONF_ADDRESS, "")
                            if submitted is not None
                            else (self.data.get(CONF_HOST) or "")
                        )
                    },
                ): str,
                vol.Optional(
                    CONF_NAME,
                    default=current_model,
                ): vol.Any(In(model_options), cv.string),
                vol.Optional(CONF_OWN_PASSWORD): vol.Maybe(_PASSWORD_SELECTOR),
            }
            if has_stored_password:
                schema_dict[
                    vol.Optional(
                        CONF_CLEAR_PASSWORD,
                        description={
                            "suggested_value": (
                                bool(submitted.get(CONF_CLEAR_PASSWORD, False))
                                if submitted is not None
                                else False
                            )
                        },
                        default=False,
                    )
                ] = selector.BooleanSelector()
            schema_dict[
                Required(
                    CONF_WORKER_COUNT,
                    description={"suggested_value": suggested_workers},
                )
            ] = All(Coerce(int), Range(min=1, max=10))

        schema_dict[
            Required(
                CONF_GENERATE_EVENTS,
                description={
                    "suggested_value": (
                        submitted.get(CONF_GENERATE_EVENTS, False)
                        if submitted is not None
                        else self.options.get(CONF_GENERATE_EVENTS, False)
                    )
                },
            )
        ] = bool
        schema_dict[
            vol.Optional(
                CONF_BROADCAST_RESYNC,
                description={
                    "suggested_value": (
                        submitted.get(CONF_BROADCAST_RESYNC, True)
                        if submitted is not None
                        else self.options.get(CONF_BROADCAST_RESYNC, True)
                    )
                },
                default=True,
            )
        ] = bool
        if not is_serial:
            schema_dict[
                vol.Optional(
                    CONF_TRANSITION_MODE,
                    description={
                        "suggested_value": (
                            submitted.get(CONF_TRANSITION_MODE, DEFAULT_TRANSITION_MODE)
                            if submitted is not None
                            else self.options.get(
                                CONF_TRANSITION_MODE, DEFAULT_TRANSITION_MODE
                            )
                        )
                    },
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[  # type: ignore[typeddict-item]
                        {
                            "value": "software_stepped",
                            "label": "software_stepped (recommended - reliable stepped fades)",
                        },
                        {
                            "value": "native",
                            "label": "native (pass through hardware speed param - only if your dimmers support it)",
                        },
                        {
                            "value": "auto",
                            "label": "auto (alias for software_stepped)",
                        },
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
            schema_dict[
                vol.Optional(
                    CONF_AUTO_JOIN_STREAMING,
                    description={
                        "suggested_value": (
                            submitted.get(
                                CONF_AUTO_JOIN_STREAMING, DEFAULT_AUTO_JOIN_STREAMING
                            )
                            if submitted is not None
                            else self.options.get(
                                CONF_AUTO_JOIN_STREAMING, DEFAULT_AUTO_JOIN_STREAMING
                            )
                        )
                    },
                    default=DEFAULT_AUTO_JOIN_STREAMING,
                )
            ] = selector.BooleanSelector()
        schema_dict[
            vol.Optional(
                CONF_IGNORED_ADDRESSES,
                description={"suggested_value": suggested_ignored},
            )
        ] = vol.Maybe(
            selector.TextSelector(selector.TextSelectorConfig(multiline=True))
        )

        if supports_zones:
            schema_dict[
                vol.Optional(
                    CONF_STANDALONE_ZONES,
                    description={"suggested_value": suggested_standalone},
                )
            ] = vol.Maybe(selector.TextSelector())
        if not is_serial:
            schema_dict[
                vol.Optional(
                    CONF_TUNER_PICTURES,
                    description={
                        "suggested_value": str(
                            (
                                submitted.get(CONF_TUNER_PICTURES)
                                if submitted is not None
                                else self.options.get(CONF_TUNER_PICTURES)
                            )
                            or ""
                        )
                    },
                )
            ] = vol.Maybe(
                selector.TextSelector(selector.TextSelectorConfig(multiline=True))
            )
            if not entry_is_follower(self.config_entry):
                schema_dict[
                    vol.Optional(
                        CONF_REAPPLY_ACTUATOR_LOCKS,
                        description={
                            "suggested_value": (
                                submitted.get(CONF_REAPPLY_ACTUATOR_LOCKS, False)
                                if submitted is not None
                                and CONF_REAPPLY_ACTUATOR_LOCKS in submitted
                                else self.options.get(
                                    CONF_REAPPLY_ACTUATOR_LOCKS, False
                                )
                            )
                        },
                        default=False,
                    )
                ] = bool
            self._append_audio_schema(schema_dict, user_input=submitted)
            self._append_topology_schema(schema_dict, user_input=submitted)

        if has_snapshot:
            schema_dict[
                vol.Optional(
                    CONF_CLEAR_MIGRATED_YAML,
                    default=False,
                    description={
                        "suggested_value": (submitted or {}).get(CONF_CLEAR_MIGRATED_YAML, False)
                    },
                )
            ] = bool

        return self.async_show_form(
            step_id="user",
            data_schema=flow_schema(schema_dict),
            errors=errors,
            description_placeholders={
                "session_limit": str(
                    command_session_limit(limit_model or current_model) or ""
                ),
                "session_default": str(
                    command_session_default(limit_model or current_model)
                ),
                "model": str(limit_model or current_model),
            },
        )
