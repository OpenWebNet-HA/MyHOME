"""Support for a declared MyHome lighting group (WHO=1, WHERE=#G).

A group is not discoverable on the bus (#248 / #368): the user declares
``gateway + group number + name`` in ``myhome.yaml``, the same place
``lock_features`` (#364) lives for DALI capability locking. The entity is an
``assumed_state`` light unless ``members`` names the point-to-point lights
that belong to the group, in which case its state is derived from those
members the way core's ``light.group`` does.
"""

import asyncio
import logging
import time
from collections.abc import Mapping
from typing import Any, cast

from homeassistant.components.light import (  # type: ignore[attr-defined, unused-ignore]
    ColorMode,
    LightEntity,
    LightEntityStateAttribute,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from OWNd.message import OWNLightingCommand, OWNLightingEvent

from .const import (
    BUS_ROUTING,
    DOMAIN,
    eight_bits_to_min_percent,
    percent_to_eight_bits,
)
from .myhome_device import MyHOMEEntity, gateway_address_family
from .typing_compat import (
    LIGHT_SERVICE_ARG_BRIGHTNESS,
    LIGHT_SERVICE_ARG_COLOR_TEMP_KELVIN,
    LIGHT_SERVICE_ARG_HS_COLOR,
)
from .where_grammar import (
    ZIGBEE_BROADCAST_WHERE_RE,
    expose_message_where,
    is_valid_hs_tuple,
    parse_zigbee_group_where,
)

LOGGER = logging.getLogger(__name__)
_GROUP_COARSE_ECHO_TTL_S = 8.0
_GROUP_CMD_QUEUE_MAX_S = 30.0
_UNSET = object()


def _is_restored_unavailable(state: Any) -> bool:
    """Return True for a synthetic HA restored-unavailable placeholder state."""
    return (
        isinstance(state, State)
        and state.state == STATE_UNAVAILABLE
        and state.attributes.get("restored") is True
    )


def _color_modes_from_flags(dimmable: bool, color_temp: bool, rgb: bool, hs: bool) -> tuple[set[ColorMode], ColorMode | None]:
    """Derive supported colour modes from the ``dimmable``/``color_temp``/``rgb``/``hs`` flags.

    Shared by :class:`~.light.MyHOMELight` and :class:`MyHOMELightGroup` so a group
    declares its capabilities the same way a light does. Lives here (not in
    ``light.py``) so ``light.py`` can import :class:`MyHOMELightGroup` at module
    level without a circular import.
    """
    modes = set()
    color_mode = None
    if rgb or hs:
        modes.add(ColorMode.HS)
        color_mode = ColorMode.HS
    if color_temp:
        modes.add(ColorMode.COLOR_TEMP)
        if ColorMode.HS not in modes:
            color_mode = ColorMode.COLOR_TEMP
    if not (modes & {ColorMode.HS, ColorMode.COLOR_TEMP}):
        if dimmable:
            modes.add(ColorMode.BRIGHTNESS)
            color_mode = ColorMode.BRIGHTNESS
        else:
            modes.add(ColorMode.ONOFF)
            color_mode = ColorMode.ONOFF
    return modes, color_mode


class MyHOMELightGroup(MyHOMEEntity, LightEntity):
    """Representation of a MyHOME Lighting Group."""

    # MyHOMEEntity.async_added_to_hass() would otherwise poll before members are
    # resolved (see below); poll explicitly, after resolution, instead.
    _poll_on_add = False

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        device_id: str,
        group: int,
        gateway: Any,
        members: list[str],
        dimmable: bool,
        color_temp: bool,
        rgb: bool,
        hs: bool,
        icon: str | None = None,
        icon_on: str | None = None,
        raw_where: str | None = None,
    ) -> None:
        """Initialize the group."""
        base_where = raw_where if raw_where is not None else f"#{group}"
        is_zigbee_group = (
            parse_zigbee_group_where(
                base_where, address_family=gateway_address_family(gateway)
            )
            is not None
        )
        super().__init__(
            hass=hass,
            name=name,
            platform="light",
            device_id=device_id,
            who="1",
            where=base_where,
            manufacturer="Legrand / BTicino" if is_zigbee_group else "BTicino",
            model="Lighting Group",
            gateway=gateway,
        )
        self._on_icon = icon_on
        self._off_icon = icon
        if icon is not None:
            self._attr_icon = icon
        self._group = group
        self._declared_members = members
        self._member_entity_ids: list[str] = []
        self._unsub_members: CALLBACK_TYPE | None = None

        self._attr_assumed_state = not members
        self._attr_supported_color_modes, self._attr_color_mode = _color_modes_from_flags(dimmable, color_temp, rgb, hs)

        self._attr_extra_state_attributes = {
            "group": group,
            "members": members,
        }

        # Never claims to know the group's state until a frame or a member says so
        # (declaring a group here does not configure its membership on the bus).
        self._attr_is_on = None
        self._attr_brightness = None
        self._attr_color_temp_kelvin = None
        self._attr_hs_color = None
        _, _, raw_iface = str(device_id).partition(BUS_ROUTING)
        self._interface: str | None = (
            raw_iface.zfill(2) if raw_iface.isdigit() else (raw_iface or None)
        )
        self._full_where = f"{base_where}{BUS_ROUTING}{self._interface}" if self._interface else base_where
        self._is_zigbee_group: bool = is_zigbee_group
        if is_zigbee_group:
            self._is_zigbee = True
        # Last known brightness (0-100%), used as HSV "value" when only hue/saturation
        # are being set so a colour change never silently zeroes the group's level.
        # For groups with declared members the displayed brightness is derived from
        # member states (_update_from_members); this field only tracks the last
        # *commanded* value and may diverge if a member does not acknowledge.
        self._last_brightness_pct = 100
        self._retained_coarse_level: tuple[int, int, int] | None = None
        self._coarse_echo_until: float = 0.0
        self._coarse_echo_token: list[Any] | None = None

    def _clear_coarse_echo_window(self) -> None:
        self._coarse_echo_until = 0.0
        self._coarse_echo_token = None

    def _anchor_coarse_window(
        self,
        written: Any,
        *,
        rollback_retained: Any = _UNSET,
        rollback_state: tuple[bool | None, int | None, int] | None = None,
    ) -> None:
        token: list[Any] = [written]
        self._coarse_echo_until = time.monotonic() + _GROUP_CMD_QUEUE_MAX_S
        self._coarse_echo_token = token

        def _on_written(_: Any = None) -> None:
            failed = isinstance(written, asyncio.Future) and (
                written.cancelled() or written.exception() is not None
            )
            if self._coarse_echo_token is not token:
                return
            if failed:
                self._clear_coarse_echo_window()
                if rollback_retained is not _UNSET:
                    self._retained_coarse_level = rollback_retained
                if rollback_state is not None:
                    prev_is_on, prev_bri, prev_pct = rollback_state
                    self._attr_is_on = prev_is_on
                    self._attr_brightness = prev_bri
                    self._last_brightness_pct = prev_pct
                    if self.hass is not None:
                        self.async_schedule_update_ha_state()
                return
            write_ts = written.result() if isinstance(written, asyncio.Future) else None
            anchor = (
                float(write_ts)
                if isinstance(write_ts, (int, float)) and not isinstance(write_ts, bool)
                else time.monotonic()
            )
            self._coarse_echo_until = anchor + _GROUP_COARSE_ECHO_TTL_S

        if isinstance(written, asyncio.Future) and not written.done():
            written.add_done_callback(_on_written)
        else:
            _on_written()

    def _poll_targets_group(self, sent: Any) -> bool:
        sent_where = expose_message_where(sent)
        if not sent_where or sent_where == "0":
            return sent_where == "0"
        if sent_where == self._full_where:
            return True
        if self._interface is not None:
            return sent_where == f"0{BUS_ROUTING}{self._interface}"
        bcast = ZIGBEE_BROADCAST_WHERE_RE.fullmatch(sent_where)
        return bcast is not None and (bcast.group(1) or "00") == "00"

    def _is_from_poll(self, msg: Any) -> bool:
        if getattr(msg, "is_status_reply", False) is True:
            return True
        if getattr(msg, "_from_status_request", False) is True:
            return True
        gw = self._gateway_handler
        if getattr(gw, "sweep_active", False) is True:
            return True
        in_flight = getattr(getattr(gw, "_command_pool", None), "_in_flight_messages", ())
        for sent in tuple(in_flight):
            if (
                getattr(sent, "who", None) == 1
                and (
                    getattr(sent, "is_status_request", False) is True
                    or getattr(sent, "is_dimension_request", False) is True
                )
                and self._poll_targets_group(sent)
            ):
                return True
        return False

    def _declared_member_unique_ids(self) -> list[tuple[str, str]]:
        """Return ``(where_spec, unique_id)`` pairs for all declared member lights."""
        pairs: list[tuple[str, str]] = []
        for w in self._declared_members:
            member_key = (
                f"{w}{BUS_ROUTING}{self._interface}"
                if self._interface and BUS_ROUTING not in str(w)
                else str(w)
            )
            # The entity unique_id is `{mac}-1-{w}` (or `{mac}-1-{w}#4#{iface}`)
            pairs.append((str(w), f"{self._gateway_handler.mac}-1-{member_key}"))
        return pairs

    @callback
    def _unsub_member_tracker(self) -> None:
        """Stop listening to member light state changes."""
        if self._unsub_members is not None:
            self._unsub_members()
            self._unsub_members = None

    @callback
    def _refresh_member_tracking(
        self,
        *,
        warn_missing: bool = False,
        update_state: bool = True,
    ) -> None:
        """Re-resolve member entity IDs from the registry and follow their state changes."""
        self._unsub_member_tracker()
        self._member_entity_ids = []
        registry = er.async_get(self.hass)
        for w, unique_id in self._declared_member_unique_ids():
            entity_id = registry.async_get_entity_id("light", DOMAIN, unique_id)
            reg_entry = registry.async_get(entity_id) if entity_id else None
            if entity_id and (reg_entry is None or reg_entry.disabled is not True):
                self._member_entity_ids.append(entity_id)
            elif warn_missing and not entity_id:
                LOGGER.warning(
                    "Group %s could not resolve member WHERE %s (unique_id: %s)",
                    self._full_where,
                    w,
                    unique_id,
                )
        if self._member_entity_ids:
            self._unsub_members = async_track_state_change_event(
                self.hass, self._member_entity_ids, self._async_member_changed
            )
            if update_state:
                self._update_from_members()

    async def async_added_to_hass(self) -> None:
        """Register callbacks."""
        await super().async_added_to_hass()

        # Resolve members if any
        if self._declared_members:
            resync_mgr = getattr(self._gateway_handler, "_resync_manager", None)
            register_fn = getattr(resync_mgr, "register_group_members", None)
            if callable(register_fn):
                register_fn(self._full_where, self._declared_members)
                self.async_on_remove(lambda: register_fn(self._full_where, []))
            member_uids = {uid for _, uid in self._declared_member_unique_ids()}
            self._refresh_member_tracking(
                warn_missing=not self._has_been_removed, update_state=True
            )
            self.async_on_remove(self._unsub_member_tracker)

            @callback
            def _handle_registry_updated(event: Event[Any]) -> None:
                data = event.data
                action = data.get("action")
                entity_id = str(data.get("entity_id") or "")
                if action == "remove":
                    if entity_id not in self._member_entity_ids:
                        return
                    self._refresh_member_tracking(warn_missing=False, update_state=True)
                    if not self._member_entity_ids:
                        self._attr_available = True
                    self.async_write_ha_state()
                    return
                changes = data.get("changes")
                relevant_update = action == "update" and (
                    "old_entity_id" in data
                    or (isinstance(changes, Mapping) and "disabled_by" in changes)
                )
                if action != "create" and not relevant_update:
                    return
                reg_entry = er.async_get(self.hass).async_get(entity_id)
                if reg_entry is None or reg_entry.unique_id not in member_uids:
                    return
                if reg_entry.disabled:
                    self._refresh_member_tracking(warn_missing=False, update_state=True)
                    if not self._member_entity_ids:
                        self._attr_available = True
                    self.async_write_ha_state()
                    return
                member_state = self.hass.states.get(entity_id)
                has_state = member_state is not None and not _is_restored_unavailable(member_state)
                self._refresh_member_tracking(warn_missing=False, update_state=has_state)
                if has_state:
                    self.async_write_ha_state()

            self.async_on_remove(
                self.hass.bus.async_listen(
                    er.EVENT_ENTITY_REGISTRY_UPDATED, _handle_registry_updated
                )
            )

        # Members (if any) are resolved above; async_update() itself skips the
        # bus poll when there are members, so this is only ever a real request
        # for an assumed-state group (and skipped on rename re-adds).
        if not self._has_been_removed:
            await self.async_update()

    @callback
    def handle_event(self, msg: Any) -> None:
        """Handle group messages from the bus (assumed-state mode only).

        With declared members the group's state is derived from those members'
        own entities (see :meth:`_update_from_members`); a group broadcast frame
        carries no per-member truth and is ignored in that mode.
        """
        if self._member_entity_ids:
            return

        if getattr(msg, "who", None) != 1 or getattr(msg, "is_translation", False):
            return

        if not getattr(msg, "is_group", False) or str(getattr(msg, "group", "")) != str(self._group):
            return

        msg_raw_iface = getattr(msg, "interface", None)
        msg_iface = (
            msg_raw_iface.zfill(2)
            if isinstance(msg_raw_iface, str) and msg_raw_iface.isdigit()
            else (msg_raw_iface if isinstance(msg_raw_iface, str) and msg_raw_iface else None)
        )
        if msg_iface != self._interface:
            return

        # Parse status from the frame (assumed mode only updates attributes). A WHAT
        # 30/31 dim step moves the group one level but says nothing about whether it
        # is on, whatever `is_on` OWNd gives it (#367).
        if (
            isinstance(msg, OWNLightingEvent)
            and getattr(msg, "dimension", None) is None
            and getattr(msg, "what", None) not in (30, 31)
        ):
            if msg.is_on is True:
                self._attr_is_on = True
            elif msg.is_on is False:
                self._attr_is_on = False
                self._clear_coarse_echo_window()
            preset = getattr(msg, "brightness_preset", None)
            preset_pct = getattr(msg, "brightness_preset_percent", None)
            if (
                isinstance(preset_pct, int)
                and not isinstance(preset_pct, bool)
                and 0 < preset_pct <= 100
            ):
                if (
                    self._is_zigbee_group
                    and isinstance(preset, int)
                    and not isinstance(preset, bool)
                    and self._retained_coarse_level is not None
                    and self._retained_coarse_level[0] == preset
                    and (self._is_from_poll(msg) or time.monotonic() <= self._coarse_echo_until)
                ):
                    _, ret_pct, ret_u8 = self._retained_coarse_level
                    self._attr_brightness = ret_u8
                    self._last_brightness_pct = ret_pct
                else:
                    raw_preset_u8 = percent_to_eight_bits(preset_pct)
                    if (
                        self._is_zigbee_group
                        and isinstance(preset, int)
                        and not isinstance(preset, bool)
                    ):
                        self._retained_coarse_level = (
                            preset,
                            preset_pct,
                            raw_preset_u8,
                        )
                    self._clear_coarse_echo_window()
                    self._attr_brightness = raw_preset_u8
                    self._last_brightness_pct = preset_pct

        # Also parse dimension frames (status replies and the gateway's echo of a
        # group dimension write, *#1*#G*#D*...##, which OWNd parses as a command).
        dim = getattr(msg, "dimension", None)
        if dim == 1:
            pct = getattr(msg, "brightness", None)
            if isinstance(pct, int) and not isinstance(pct, bool) and 0 <= pct <= 100:
                self._retained_coarse_level = None
                self._clear_coarse_echo_window()
                self._attr_brightness = percent_to_eight_bits(pct)
                if pct > 0:
                    self._last_brightness_pct = pct
        elif dim == 14:
            kelvin = getattr(msg, "color_temp_kelvin", None)
            if isinstance(kelvin, int) and not isinstance(kelvin, bool):
                self._attr_color_temp_kelvin = kelvin
        elif dim == 12:
            hs_val = getattr(msg, "hs_color", getattr(msg, "hs", None))
            raw_v = getattr(msg, "value", None)
            if is_valid_hs_tuple(hs_val, raw_v):
                self._retained_coarse_level = None
                self._clear_coarse_echo_window()
                self._attr_hs_color = hs_val

        if self._on_icon and self._off_icon:
            self._attr_icon = self._on_icon if self._attr_is_on else self._off_icon
        self.async_write_ha_state()

    @callback
    def _async_member_changed(self, event: Event[Any]) -> None:
        """Update state from members."""
        if _is_restored_unavailable(event.data.get("new_state")):
            return
        self._update_from_members()
        if self._on_icon and self._off_icon:
            self._attr_icon = self._on_icon if self._attr_is_on else self._off_icon
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        if not self._member_entity_ids:
            return super().available
        return super().available and getattr(self, "_attr_available", True)

    @callback
    def _update_from_members(self) -> None:
        """Calculate mean values from members."""
        if not self._member_entity_ids:
            return

        states = [
            self.hass.states.get(entity_id)
            for entity_id in self._member_entity_ids
        ]
        states_list: list[State] = [s for s in states if s is not None]

        self._attr_available = any(s.state != "unavailable" for s in states_list)
        if not states_list:
            return

        self._attr_is_on = any(s.state == "on" for s in states_list)

        if self._attr_is_on:
            brightnesses: list[float] = [
                float(s.attributes.get(LightEntityStateAttribute.BRIGHTNESS, 0) or 0)
                for s in states_list
                if s.state == "on"
                and s.attributes.get(LightEntityStateAttribute.BRIGHTNESS) is not None
            ]
            if brightnesses:
                self._attr_brightness = round(sum(brightnesses) / len(brightnesses))
            else:
                self._attr_brightness = None

            color_temps: list[float] = [
                float(s.attributes.get(LightEntityStateAttribute.COLOR_TEMP_KELVIN, 0) or 0)
                for s in states_list
                if s.state == "on"
                and s.attributes.get(LightEntityStateAttribute.COLOR_TEMP_KELVIN) is not None
            ]
            if color_temps:
                self._attr_color_temp_kelvin = round(sum(color_temps) / len(color_temps))
            else:
                self._attr_color_temp_kelvin = None

            hs_colors: list[tuple[float, float]] = [
                cast(tuple[float, float], s.attributes.get(LightEntityStateAttribute.HS_COLOR))
                for s in states_list
                if s.state == "on"
                and s.attributes.get(LightEntityStateAttribute.HS_COLOR) is not None
            ]
            if hs_colors:
                # Naive average for hs colors
                h = sum(c[0] for c in hs_colors) / len(hs_colors)
                s = sum(c[1] for c in hs_colors) / len(hs_colors)
                self._attr_hs_color = (h, s)
            else:
                self._attr_hs_color = None
        else:
            self._attr_brightness = None
            self._attr_color_temp_kelvin = None
            self._attr_hs_color = None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the group on."""
        if "transition" in kwargs:
            LOGGER.debug(
                "%s: Transition parameter %ss ignored (group commands do not support software transitions)",
                self._display_name,
                kwargs["transition"],
            )

        if (
            LIGHT_SERVICE_ARG_BRIGHTNESS in kwargs
            and int(kwargs[LIGHT_SERVICE_ARG_BRIGHTNESS]) <= 0
        ):
            # Dimension 1 level 100 (0 %) is NACKed by the gateway; an explicit 0 means off.
            await self.async_turn_off()
            return

        # Dispatch color temperature if specified (takes precedence over HS color
        # if both are provided in a single service call, matching core behavior).
        if LIGHT_SERVICE_ARG_COLOR_TEMP_KELVIN in kwargs:
            mired = int(1000000 / kwargs[LIGHT_SERVICE_ARG_COLOR_TEMP_KELVIN])
            await self._gateway_handler.send(
                OWNLightingCommand.set_color_temperature(self._full_where, mired)
            )
            if not self._member_entity_ids:
                self._attr_color_temp_kelvin = kwargs[LIGHT_SERVICE_ARG_COLOR_TEMP_KELVIN]
                self._attr_is_on = True

        # Dispatch HS color if specified
        elif LIGHT_SERVICE_ARG_HS_COLOR in kwargs:
            h, s = kwargs[LIGHT_SERVICE_ARG_HS_COLOR]
            if LIGHT_SERVICE_ARG_BRIGHTNESS in kwargs:
                v_level = eight_bits_to_min_percent(kwargs[LIGHT_SERVICE_ARG_BRIGHTNESS])
            else:
                v_level = self._last_brightness_pct
            self._retained_coarse_level = None
            self._clear_coarse_echo_window()
            await self._gateway_handler.send(
                OWNLightingCommand.set_hsv_color(
                    self._full_where, int(h), int(s), v_level
                )
            )
            if not self._member_entity_ids:
                self._attr_hs_color = (h, s)
                if LIGHT_SERVICE_ARG_BRIGHTNESS in kwargs:
                    self._attr_brightness = kwargs[LIGHT_SERVICE_ARG_BRIGHTNESS]
                self._attr_is_on = True
            if v_level > 0:
                self._last_brightness_pct = v_level

        # Dispatch brightness if specified (and not already included in HSV frame)
        if (
            LIGHT_SERVICE_ARG_BRIGHTNESS in kwargs
            and LIGHT_SERVICE_ARG_HS_COLOR not in kwargs
        ):
            raw_u8 = max(0, min(255, int(kwargs[LIGHT_SERVICE_ARG_BRIGHTNESS])))
            level = eight_bits_to_min_percent(raw_u8)
            if self._is_zigbee_group:
                cmd = OWNLightingCommand.set_brightness(
                    self._full_where,
                    level,
                    zigbee=True,
                    gateway=getattr(self._gateway_handler, "profile", None),
                )
            else:
                cmd = OWNLightingCommand.set_brightness(self._full_where, level)
            prev_state = (
                self._attr_is_on,
                self._attr_brightness,
                self._last_brightness_pct,
            )
            prev_retained = self._retained_coarse_level
            written = await self._gateway_handler.send(cmd)
            if level > 0:
                self._last_brightness_pct = level
            if not self._member_entity_ids:
                self._attr_brightness = raw_u8
                self._attr_is_on = True
                if self._is_zigbee_group and cmd.brightness_preset is not None:
                    self._retained_coarse_level = (
                        cmd.brightness_preset,
                        level,
                        raw_u8,
                    )
                    self._anchor_coarse_window(
                        written,
                        rollback_retained=prev_retained,
                        rollback_state=prev_state,
                    )
        elif (
            LIGHT_SERVICE_ARG_COLOR_TEMP_KELVIN not in kwargs
            and LIGHT_SERVICE_ARG_HS_COLOR not in kwargs
        ):
            # Plain switch on only if no color or brightness command was sent
            written_plain = await self._gateway_handler.send(
                OWNLightingCommand.switch_on(self._full_where)
            )
            if not self._member_entity_ids:
                self._attr_is_on = True
                if self._is_zigbee_group and self._retained_coarse_level is not None:
                    self._anchor_coarse_window(written_plain)

        if self._on_icon and self._off_icon:
            self._attr_icon = self._on_icon if self._attr_is_on else self._off_icon
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the group off."""
        self._clear_coarse_echo_window()
        await self._gateway_handler.send(OWNLightingCommand.switch_off(self._full_where))
        if not self._member_entity_ids:
            self._attr_is_on = False
            if self._on_icon and self._off_icon:
                self._attr_icon = self._on_icon if self._attr_is_on else self._off_icon
        self.async_write_ha_state()

    async def async_turn_on_timed(self, **kwargs: Any) -> None:
        """Groups have no native timer support; the SERVICE_TURN_ON_TIMED service refuses them."""
        raise HomeAssistantError(
            "Timed on/off is not supported for a lighting group",
            translation_domain=DOMAIN,
            translation_key="group_no_timer",
            translation_placeholders={"name": self._display_name},
        )

    async def async_update(self) -> None:
        """Update state."""
        if self._member_entity_ids:
            return
        await self._gateway_handler.send_status_request(OWNLightingCommand.status(self._full_where))
        if self._is_zigbee_group:
            return
        # A colour mode implies brightness in the HA light model, and the level
        # arrives on Dimension 1 whatever the colour mode (mirrors MyHOMELight).
        color_modes = self.supported_color_modes or set()
        if color_modes & {ColorMode.BRIGHTNESS, ColorMode.HS, ColorMode.COLOR_TEMP}:
            await self._gateway_handler.send_status_request(OWNLightingCommand.get_brightness(self._full_where))
        if ColorMode.COLOR_TEMP in color_modes:
            await self._gateway_handler.send_status_request(OWNLightingCommand.get_color_temperature(self._full_where))
        if ColorMode.HS in color_modes:
            await self._gateway_handler.send_status_request(OWNLightingCommand.get_hsv_color(self._full_where))
