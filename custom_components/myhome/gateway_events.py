"""Gateway event dispatcher for MyHOME.

Parses incoming OpenWebNet frames, dispatches Home Assistant bus events,
and registers CEN/CEN+ scenario pushbuttons in the device registry.
"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, cast

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util.async_ import create_eager_task
from OWNd.message import (
    OWNActuatorLockEvent,
    OWNAlarmEvent,
    OWNAutomationEvent,
    OWNAuxEvent,
    OWNCENEvent,
    OWNCENPlusEvent,
    OWNDoorEntryEvent,
    OWNDryContactEvent,
    OWNEnergyCommand,
    OWNEnergyEvent,
    OWNGatewayCommand,
    OWNGatewayEvent,
    OWNHeatingCommand,
    OWNHeatingEvent,
    OWNLightingEvent,
    OWNMessage,
    OWNScenarioPlusEvent,
    OWNSceneEvent,
)

from .actuator_lock import actuator_locks_of
from .const import (
    BUS_ROUTING,
    CONF_LONG_PRESS,
    CONF_LONG_PRESS_REPEAT,
    CONF_LONG_RELEASE,
    CONF_ROTARY_CCW_FAST,
    CONF_ROTARY_CCW_SLOW,
    CONF_ROTARY_CW_FAST,
    CONF_ROTARY_CW_SLOW,
    CONF_SHORT_PRESS,
    CONF_SHORT_RELEASE,
    DOMAIN,
    LOGGER,
    redact_serial_port_for_log,
)
from .cover_translation import movement_translation
from .gateway_confirm import echo_watchdog_of
from .light_hold import light_hold_tracker_of
from .myhome_device import gateway_address_family
from .topology import defined_callable, peer_handles_who
from .where_grammar import (
    central_report_zone,
    central_unit_season,
    central_unit_where,
    controlled_zone_address,
    controlled_zone_parts,
    effective_message_where,
    four_zone_central_where,
    four_zone_central_zone,
    is_central_unit_report,
    is_probe,
    thermo_event_interface,
    where_param,
)

if TYPE_CHECKING:
    from .gateway import MyHOMEGatewayHandler

# WHO 8 call kinds of the entrance panels PE1..PE4 (6: handset to handset, 14: pager).
ENTRANCE_PANEL_KINDS = frozenset({1, 2, 3, 4})


def ambiguous_central_report(handler: Any, message: Any) -> bool:
    """Gen A flattens a known 4695 to #0. Never infer a 3550 from that address."""
    if central_unit_where(message) is None:
        return False
    source = getattr(message, "_source_gateway", None) or handler
    from .gateway import (  # frenck-ignore: FRENCK-STY-04 - breaks circular import with gateway.py
        four_zone_topology,
        who4_capability,
    )

    if who4_capability(source, "supports_four_zone_central") is not False:
        return False
    interface = thermo_event_interface(message)
    return any(bus == interface for bus, _ in four_zone_topology(handler).masters)


def note_central_unit_report(handler: Any, message: Any) -> tuple[bool, bool]:
    """Keep what a report of a central unit (``is_central_unit_report``) says about the plant.

    Returns ``(news, found_by_zone)``. ``news``: a central unit, or the season of the one on
    the gateway's own bus, has just become known, and the zones are told. ``found_by_zone``:
    the central unit of the gateway's own bus has just become known from its report about a
    zone (``*4*110*#3##``), so it has no entity yet and its status is asked once
    (``request_central_status``).

    A report from behind an interface (built, no capture holds one: ``*4*110*#3#4#01##``) is
    another bus's central unit and says nothing about this one: the zones of the gateway's own bus stay what they are (a
    plant with no central unit of its own keeps its standalone thermostats), nothing is asked
    and nobody is told. ``has_central_unit`` is the gateway's own bus only.

    A report of a 4-zone central unit (WHERE ``#0#N``) is not enough by itself: the zones of
    such a plant are written directly (#994). A report of a 99-zone central unit (``#0``) or a
    report that names a zone in the central form still puts the zones under a central unit.

    Called for the event session and for the replies of the command session
    (``GatewayEventDispatcher.note_central_unit``), and by the entity for a frame handed to
    it directly (``climate._handle_event``).
    """
    # Both sessions can deliver evidence before climate discovery has created
    # the zone. Keep it on the gateway, separate from the local 3550 flag.
    from .gateway import (  # frenck-ignore: FRENCK-STY-04 - breaks circular import with gateway.py
        four_zone_topology,
    )

    if ambiguous_central_report(handler, message):
        LOGGER.debug("Ignoring ambiguous #0 report: gateway collapses configured #0#N to #0")
        return False, False
    interface = thermo_event_interface(message)
    if (central := four_zone_central_where(message)) is not None:
        if getattr(message, "dimension", None) is None and (master := four_zone_central_zone(central)):
            four_zone_topology(handler).masters.add((interface, master))
        return False, False
    if (compound := controlled_zone_address(message)) is not None:
        if getattr(message, "is_dimension_writing", False) is not True and (parts := controlled_zone_parts(compound)):
            four_zone_topology(handler).confirm(interface, *parts)
        return False, False
    if interface is not None:
        return False, False
    news = getattr(handler, "has_central_unit", False) is not True
    zone = central_report_zone(message)
    if zone is not None and getattr(message, "is_dimension_writing", False) is not True:
        four_zone_topology(handler).reported_by_3550.add(zone)
    found_by_zone = news and zone is not None
    handler.has_central_unit = True
    resolved = getattr(handler, "central_unit_reported", None)
    if callable(resolved):
        resolved()
    season = central_unit_season(message)
    if season is not None:
        news = news or getattr(handler, "central_season", None) != season
        handler.central_season = season
    return news, found_by_zone


class GatewayEventDispatcher:
    """Dispatches bus and integration events from gateway monitor frames."""

    def __init__(
        self,
        handler: MyHOMEGatewayHandler,
        cen_devices: set[tuple[int, Any]] | None = None,
    ) -> None:
        """Initialize the event dispatcher."""
        self.handler = handler
        self._zone_status_tasks: dict[str, asyncio.Task[Any]] = {}
        self._cen_devices: set[tuple[int, Any]] = (
            cen_devices if cen_devices is not None else set()
        )

    @property
    def _logger(self) -> Any:
        from . import gateway as gw_module

        return getattr(gw_module, "LOGGER", LOGGER)

    @property
    def hass(self) -> HomeAssistant:
        """Return HomeAssistant instance."""
        return self.handler.hass

    @property
    def cen_devices(self) -> set[tuple[int, Any]]:
        """Return the registered CEN device set."""
        return self._cen_devices

    def _request_zone_status(self, where: str) -> None:
        """Never hold the event reader while the paced read waits for events."""
        pending = self._zone_status_tasks.get(where)
        if pending is not None and not pending.done() and not pending.cancelling():
            return
        route = defined_callable(self.handler, "_who4_target")
        target = route() if route else self.handler
        task = create_eager_task(
            self.handler.send_status_request(OWNHeatingCommand.status(where)),
            name=f"myhome_zone_status_{where}",
        )
        self._zone_status_tasks[where] = task
        cleanups = [
            hooks for gateway in dict.fromkeys((self.handler, target))
            if isinstance(hooks := getattr(gateway, "_who4_session_cleanup", None), set)
        ]
        for hooks in cleanups:
            hooks.add(task.cancel)

        def finish(done: asyncio.Task[Any]) -> None:
            for hooks in cleanups:
                hooks.discard(done.cancel)
            if self._zone_status_tasks.get(where) is done:
                del self._zone_status_tasks[where]
            if not done.cancelled() and (exc := done.exception()) is not None:
                self._logger.debug("%s Zone %s status request failed", self.handler.log_id, where, exc_info=exc)

        task.add_done_callback(finish)

    def ensure_cen_device(
        self,
        who: int,
        object_id: int | str,
        model: str | None = None,
    ) -> None:
        """Ensure CEN/CEN+ scenario unit is registered in device registry."""
        if getattr(self.handler, "is_standby", False) or not self._is_active_for_who(who):
            # Standby gateways never register devices on their own config entry,
            # and followers/primaries only register for their active subsystems.
            return

        device_key = (who, object_id)
        obj_str = str(object_id)
        if device_key in self._cen_devices or (who, obj_str) in self._cen_devices:
            return

        config_entry = getattr(self.handler, "config_entry", None)
        if not config_entry or not hasattr(config_entry, "entry_id") or not isinstance(config_entry.entry_id, str):
            return
        if self.handler.device_registry_id is None:
            self._logger.debug(
                "%s Deferring %s device %s until the gateway device is registered.",
                self.handler.log_id,
                "CEN+" if who == 25 else "CEN",
                obj_str,
            )
            return

        try:
            device_registry = dr.async_get(self.hass)
            type_name = "CEN+" if who == 25 else "CEN"
            via_kwargs: dict[str, Any] = {}
            if self.handler.device_registry_id:
                via_kwargs["via_device_id"] = self.handler.device_registry_id

            wire_ident = (DOMAIN, f"{self.handler.mac}-{who}-{obj_str}")
            identifiers = {wire_ident}

            # Only pure numeric addresses with leading zeros (e.g. "0512") have a normalized decimal form.
            # Routed addresses containing '#' (e.g. "36#4#01") must never strip routing or collide with base units.
            norm_str: str | None = None
            if obj_str.isdigit() and len(obj_str) > 1 and obj_str.startswith("0"):
                norm_str = str(int(obj_str))

            if hasattr(device_registry, "async_get_device_by_identifier"):
                existing_wire_dev = device_registry.async_get_device_by_identifier(
                    wire_ident, config_entry_id=config_entry.entry_id
                )
                existing_norm_dev = (
                    device_registry.async_get_device_by_identifier(
                        (DOMAIN, f"{self.handler.mac}-{who}-{norm_str}"),
                        config_entry_id=config_entry.entry_id,
                    )
                    if norm_str is not None
                    else None
                )
            else:
                existing_wire_dev = device_registry.async_get_device(identifiers={wire_ident})
                existing_norm_dev = (
                    device_registry.async_get_device(
                        identifiers={(DOMAIN, f"{self.handler.mac}-{who}-{norm_str}")}
                    )
                    if norm_str is not None
                    else None
                )

            # Prevent passing multiple identifiers if two separate devices already exist in the registry,
            # which would cause async_get_or_create to raise ValueError.
            if existing_norm_dev is not None and existing_wire_dev is None:
                # Alias the wire identifier onto the existing normalized device
                identifiers.add((DOMAIN, f"{self.handler.mac}-{who}-{norm_str}"))

            # Preserve existing user-facing device name if the device already exists
            existing_dev = existing_wire_dev or existing_norm_dev
            dev_name = (
                existing_dev.name
                if existing_dev and isinstance(existing_dev.name, str) and existing_dev.name
                else f"{type_name} Unit {obj_str}"
            )

            device_registry.async_get_or_create(
                config_entry_id=config_entry.entry_id,
                identifiers=identifiers,
                name=dev_name,
                manufacturer="BTicino",
                model=model or f"{type_name} Scenario Control",
                **via_kwargs,
            )
            self._cen_devices.add(device_key)
            self._cen_devices.add((who, obj_str))
            if norm_str is not None and (existing_norm_dev is not None or existing_wire_dev is None):
                self._cen_devices.add((who, norm_str))
            try:
                self._cen_devices.add((who, int(object_id)))
            except (ValueError, TypeError):
                pass
        except Exception as err:
            self._logger.debug("Could not auto-register %s device %s: %s", who, object_id, err)

    _ensure_cen_device = ensure_cen_device

    @staticmethod
    def _intercom_call_kind(message: OWNMessage) -> int | None:
        """Call kind of a WHO 8 call (`*8*1#<kind>#<mm>*<where>##`), or None when unreadable."""
        kind = getattr(message, "call_kind", None)
        if kind is None:
            pub_params = getattr(message, "what_param", None)
            priv_params = getattr(message, "_what_param", None)
            params = (
                pub_params
                if isinstance(pub_params, (list, tuple))
                else priv_params
                if isinstance(priv_params, (list, tuple))
                else []
            )
            kind = params[0] if params else None
        try:
            return int(kind) if kind is not None else None
        except (TypeError, ValueError):
            return None

    def _is_active_for_who(self, who: int | None) -> bool:
        """Return True if this gateway is the active owner for this WHO subsystem."""
        if getattr(self.handler, "is_standby", False):
            # Standby is only active for bus events if failover is active (primary is offline)
            # and no connected secondary that routes this subsystem already owns it.
            primary_gw = self.handler._get_primary_gateway()
            if primary_gw is not None and not primary_gw.is_connected and who is not None:
                if who in getattr(primary_gw, "delegated_away_whos", set()):
                    sec_fn = getattr(primary_gw, "_get_secondary_for_who", None)
                    sec = sec_fn(who) if callable(sec_fn) else None
                    if (
                        sec is not None
                        and getattr(sec, "is_connected", False)
                        and peer_handles_who(sec, who)
                    ):
                        return False
                return bool(self.handler._profile_supports_who(who))
            return False

        if getattr(self.handler, "is_secondary", False):
            return (
                who is not None
                and who in getattr(self.handler, "delegated_whos", set())
                and peer_handles_who(self.handler, who)
            )

        # Primary or standalone
        if who is None or who not in getattr(self.handler, "delegated_away_whos", set()):
            return True
        sec_fn = getattr(self.handler, "_get_secondary_for_who", None)
        sec = sec_fn(who) if callable(sec_fn) else None
        return sec is not None and not peer_handles_who(sec, who)

    def _is_active_for_who14(self) -> bool:
        """Return True if this gateway should observe inbound WHO=14 lock events."""
        if (
            self._is_active_for_who(1)
            or self._is_active_for_who(2)
            or self._is_active_for_who(14)
        ):
            return True
        if getattr(self.handler, "is_secondary", False):
            pri_fn = getattr(self.handler, "_get_primary_gateway", None)
            primary = pri_fn() if callable(pri_fn) else None
            if primary is not None:
                who14_fn = getattr(primary, "_who14_secondary", None)
                if callable(who14_fn) and (
                    who14_fn(available_only=True) is self.handler
                    or who14_fn() is self.handler
                ):
                    return True
        return False

    def _observe_health(self, message: OWNMessage, who: int) -> None:
        """Feed a lighting frame to the tracker that owns this address's issues.

        A warm standby hands the frame to its primary's tracker: the primary's entry
        owns the issue, so it still clears when the primary returns and stops
        listening to the standby. A failure here must not cost the frame its handling.
        """
        try:
            if not self._is_active_for_who(who - 1000 if who > 1000 else who):
                return
            health = self.handler.health_owner()
            if health is not None:
                health.observe(message)
        except Exception:
            self._logger.exception("%s Device health could not process `%s`", self.handler.log_id, message)

    def note_central_unit(self, message: Any) -> tuple[bool, bool]:
        """``note_central_unit_report`` for a frame that is a central unit's report, else nothing.

        For both sessions: the event session's frames (``process_message``) and the replies
        the command session collected and the event session did not show
        (``gateway_sessions``). Without the second, a central unit first seen in the reply
        to its status request got its entity, whose constructor marks the plant as having a
        central unit, and the zones were never told.
        """
        if isinstance(message, OWNHeatingEvent) and not message.is_translation and is_central_unit_report(message):
            return note_central_unit_report(self.handler, message)
        return False, False

    def tell_central_unit(self, message: Any, news: bool, found_by_zone: bool) -> None:
        """After the frame was dispatched: pass on what ``note_central_unit`` found."""
        from . import gateway as gw_module

        dispatcher_send = getattr(gw_module, "async_dispatcher_send", async_dispatcher_send)
        if news:
            # The central unit, or its season, has just become known. Its own ``#0`` frame
            # reaches every zone through the central unit's entity; a report about one zone
            # (``*4*110*#3##``, all a quarter-hour push brings) reaches that zone only, so
            # the others are told here: a zone that reported its season earlier is compared
            # now, and what a zone offers follows the plant it turns out to be on.
            dispatcher_send(self.hass, f"myhome_central_season_{self.handler.mac}")
        if found_by_zone:
            msg_who = getattr(message, "who", getattr(message, "_who", None))
            who_int = int(msg_who) if msg_who is not None and str(msg_who).isdigit() else None
            if self._is_active_for_who(who_int):
                # Known from its report about a zone, with no frame of its own: asked for its
                # status once, so that it gets its entity (``request_central_status``).
                self.handler.request_central_status()

    def _log_heating_command(self, message: OWNHeatingCommand) -> None:
        """Emit a clean DEBUG log for a handled WHO=4 OWNHeatingCommand without a zone poll."""
        human_log = getattr(message, "human_readable_log", None)
        if isinstance(human_log, str) and human_log and human_log != str(message):
            self._logger.debug("%s %s", self.handler.log_id, human_log)
        elif bool(getattr(message, "is_dimension_writing", False)):
            self._logger.debug(
                "%s Heating dimension write: `%s`",
                self.handler.log_id,
                message,
            )
        else:
            self._logger.debug(
                "%s Heating command: `%s`",
                self.handler.log_id,
                message,
            )

    async def process_message(self, message: Any) -> None:
        """Process a received message and dispatch to Home Assistant."""
        from . import gateway as gw_module

        dispatcher_send = getattr(gw_module, "async_dispatcher_send", async_dispatcher_send)

        if message is None:
            self._logger.debug("%s Data received is not a message: `None`", self.handler.log_id)
            return

        if str(message) in ("*#*1##", "*#*0##"):
            # Gateways such as MyHomeServer1 occasionally leak a stray session-level
            # ACK/NACK (*#*1## / *#*0##) onto the *99*1## monitor stream under heavy
            # WHO 4 bus load (#886); it carries no bus or entity state.
            self._logger.debug(
                "%s Ignored stray gateway ACK/NACK on event session: `%s`",
                self.handler.log_id,
                message,
            )
            return

        note_frame = getattr(self.handler, "note_event_frame", None)
        if callable(note_frame):
            note_frame()

        msg_who = getattr(message, "who", getattr(message, "_who", None))
        who_int = int(msg_who) if msg_who is not None and str(msg_who).isdigit() else None

        if getattr(self.handler, "generate_events", False) and self._is_active_for_who(who_int):
            raw_host = getattr(self.handler.gateway, "host", None)
            raw_serial = getattr(self.handler, "serial_port", None)
            gw_label = str(
                raw_host
                if raw_host
                else (
                    redact_serial_port_for_log(raw_serial)
                    if isinstance(raw_serial, str) and raw_serial
                    else getattr(self.handler, "model", "")
                )
            )
            if isinstance(message, OWNMessage):
                event_content = {"gateway": gw_label}
                event_content.update(message.event_content)
                self.hass.bus.async_fire("myhome_message_event", event_content)
            else:
                self.hass.bus.async_fire(
                    "myhome_message_event",
                    {"gateway": gw_label, "message": str(message)},
                )

        # Before the entities see the frame: the central unit's entity hands its mode to its
        # zones while it handles it, and they compare their season with this one.
        if isinstance(message, OWNMessage) and getattr(message, "_source_gateway", None) is None:
            setattr(message, "_source_gateway", self.handler)
        central = self.note_central_unit(message)
        if isinstance(message, OWNMessage):
            dispatcher_send(self.hass, f"myhome_message_{self.handler.mac}", message)
            self.tell_central_unit(message, *central)
            self.handler._correlate_shared_bus_traffic(message)
            self.handler._bridge_to_primary(message)
            echo_watchdog = echo_watchdog_of(self.handler)
            if echo_watchdog is not None:
                echo_watchdog.status_seen(message)
            # Diagnostic WHOs (1001 for lighting) belong to their functional subsystem:
            # on a shared bus only that subsystem's owner raises the device's issues.
            if who_int in (1, 4, 1001):
                self._observe_health(message, who_int)

        if not isinstance(message, OWNMessage):
            self._logger.warning(
                "%s Data received is not a message: `%s`",
                self.handler.log_id,
                message,
            )
        elif (
            isinstance(message, OWNLightingEvent)
            or isinstance(message, OWNAutomationEvent)
            or isinstance(message, OWNDryContactEvent)
            or isinstance(message, OWNAuxEvent)
            or isinstance(message, OWNHeatingEvent)
        ):
            light_hold_handled = False
            if isinstance(message, OWNLightingEvent) and self._is_active_for_who(1):
                hold_tracker = None
                if getattr(self.handler, "is_standby", False):
                    pri_fn = getattr(self.handler, "_get_primary_gateway", None)
                    primary_gw = pri_fn() if callable(pri_fn) else None
                    if primary_gw is not None:
                        hold_tracker = light_hold_tracker_of(primary_gw)
                if hold_tracker is None:
                    hold_tracker = light_hold_tracker_of(self.handler)
                if hold_tracker is not None:
                    light_hold_handled = hold_tracker.observe(
                        message, receiving_handler=self.handler
                    )
            if not message.is_translation:
                if isinstance(message, OWNLightingEvent) and self._is_active_for_who(1):
                    what_val = getattr(message, "what", None)
                    is_toggle = (
                        getattr(message, "is_toggle", False) is True
                        or what_val == 32
                    )
                    is_zb_bcast = (
                        getattr(message, "is_zigbee", False) is True
                        and str(getattr(message, "where", "")) == "0"
                    )
                    if (
                        not getattr(message, "is_group", False)
                        and not getattr(message, "is_area", False)
                        and not getattr(message, "is_general", False)
                        and not is_zb_bcast
                        and message.is_on is not None
                        and message.dimension is None
                        and what_val not in (30, 31, 32, 34, 39)
                        and not is_toggle
                    ):
                        # Only an actuator's own on/off status is a member echo: motion
                        # frames, illuminance / PIR dimension pushes, WHAT 30/31 dim
                        # steps, and ZigBee WHAT 32/34/39 events must not cancel or
                        # count towards a resync sweep (#367, ownkb:record:r000288).
                        self.handler._resync_manager.handle_ptp_echo(message)

                    dim = getattr(message, "dimension", None)
                    is_not_dimension = not (isinstance(dim, int) and not isinstance(dim, bool))

                    if is_toggle and is_not_dimension:
                        event_data: dict[str, Any] = {
                            "message": str(message),
                            "where": effective_message_where(
                                message,
                                address_family=gateway_address_family(self.handler),
                            ),
                            "event": "toggle",
                            "gateway_mac": self.handler.mac,
                        }
                        entry_id = getattr(
                            getattr(self.handler, "config_entry", None), "entry_id", None
                        )
                        if isinstance(entry_id, str) and entry_id:
                            event_data["entry_id"] = entry_id
                        self.hass.bus.async_fire(
                            "myhome_zigbee_light_event",
                            event_data,
                        )

                    # A dim step (WHAT 30/31) says the light changed, not that it is on (#367).
                    # It fires no on/off event but still resyncs its members, whether OWNd
                    # reports its `is_on` as True (2.0.0b11) or None.
                    is_dim_step = what_val in (30, 31)

                    if (message.is_on is not None or is_dim_step) and is_not_dimension:
                        event = "on" if message.is_on else "off"
                        if is_dim_step:
                            pass  # no on/off event; the members are still resynced below
                        elif message.is_general:
                            self.hass.bus.async_fire(
                                "myhome_general_light_event",
                                {"message": str(message), "event": event},
                            )
                        elif message.is_area:
                            self.hass.bus.async_fire(
                                "myhome_area_light_event",
                                {
                                    "message": str(message),
                                    "area": message.area,
                                    "event": event,
                                },
                            )
                        elif message.is_group:
                            self.hass.bus.async_fire(
                                "myhome_group_light_event",
                                {
                                    "message": str(message),
                                    "group": message.group,
                                    "event": event,
                                },
                            )
                        if (
                            getattr(message, "is_general", False)
                            or getattr(message, "is_area", False)
                            or getattr(message, "is_group", False)
                            or is_zb_bcast
                        ):
                            self.handler._schedule_resync(message)
                elif (
                    isinstance(message, OWNAutomationEvent)
                    and self._is_active_for_who(2)
                    # Only a command frame that states the motion is an open/close/stop
                    # event (#367). As for WHO 1, a dimension frame is never one. This is
                    # a defensive parser invariant, not a readback actuators send: a real
                    # shutter reports DIMENSION 10 on its own point-to-point address, never
                    # on a group, area or general WHERE. OWNd still parses a grammatically
                    # valid scope DIMENSION 10 frame (`*#2*#5*10*10*50*001*0##`) with
                    # `is_opening` / `is_closing` False, which must not become a stop nor
                    # fire the gateway's `centralized_shutter_stop` trigger. A WHAT outside
                    # the table leaves `is_opening` / `is_closing` None and states nothing.
                    and not (
                        isinstance(getattr(message, "dimension", None), int)
                        and not isinstance(getattr(message, "dimension", None), bool)
                    )
                    and (message.is_opening is not None or message.is_closing is not None)
                ):
                    if message.is_opening and not message.is_closing:
                        event = "open"
                    elif message.is_closing and not message.is_opening:
                        event = "close"
                    else:
                        event = "stop"

                    where_val = (
                        effective_message_where(
                            message,
                            address_family=gateway_address_family(self.handler),
                        )
                        or "0"
                    )

                    auto_payload: dict[str, Any] = {
                        "message": str(message),
                        "event": event,
                        "where": where_val,
                        "gateway_mac": self.handler.mac,
                    }
                    config_entry = getattr(self.handler, "config_entry", None)
                    if config_entry and hasattr(config_entry, "entry_id") and isinstance(config_entry.entry_id, str):
                        auto_payload["entry_id"] = config_entry.entry_id

                    if message.is_general:
                        self.hass.bus.async_fire(
                            "myhome_general_automation_event",
                            auto_payload,
                        )
                        dispatcher_send(
                            self.hass,
                            f"myhome_general_automation_event_{self.handler.mac}",
                            auto_payload,
                        )
                    elif message.is_area:
                        area_payload = dict(auto_payload)
                        area_payload["area"] = getattr(message, "area", None)
                        self.hass.bus.async_fire(
                            "myhome_area_automation_event",
                            area_payload,
                        )
                        dispatcher_send(
                            self.hass,
                            f"myhome_area_automation_event_{self.handler.mac}",
                            area_payload,
                        )
                    elif message.is_group:
                        group_payload = dict(auto_payload)
                        group_payload["group"] = getattr(message, "group", None)
                        self.hass.bus.async_fire(
                            "myhome_group_automation_event",
                            group_payload,
                        )
                        dispatcher_send(
                            self.hass,
                            f"myhome_group_automation_event_{self.handler.mac}",
                            group_payload,
                        )
            elif light_hold_handled:
                self._logger.debug(
                    "%s Handled WHO=1 wall-control hold step translation `%s`",
                    self.handler.log_id,
                    message,
                )
            elif (movement := movement_translation(message)) is not None:
                # Covers hold it and take it as the movement when no status follows (cover_translation).
                self._logger.debug(
                    "%s Holding command translation `%s` in case no status follows: %s",
                    self.handler.log_id,
                    message,
                    movement.human_readable_log,
                )
            else:
                self._logger.debug(
                    "%s Ignoring translation message `%s`",
                    self.handler.log_id,
                    message,
                )
        elif (
            isinstance(message, OWNHeatingCommand)
            and message.dimension in (11, 14)
            # A setpoint WRITE (``*#4*2*#14*0200*2##``, ``*#4*#2*#14*0280*1##``:
            # central_restore_3100_live_2026-11-12, plants/issue_333_myhomeserver1) or
            # fan-speed WRITE (``*#4*2*#11*1##``, Gen C/D ``D1 02 0B`` echo) seen on the
            # bus is followed by a read of the zone. The REQUEST of the same dimension
            # (``*#4*2*14##``, ``*#4*2*11##``) parses to the same class and dimension and
            # changes nothing: it must not start a read.
            and bool(getattr(message, "is_dimension_writing", False))
            and self._is_active_for_who(4)
        ):
            iface = getattr(message, "interface", None)
            raw_tail = where_param(message)
            tail = raw_tail if isinstance(raw_tail, list) else []
            has_interface = (isinstance(iface, str) and bool(iface)) or (
                len(tail) == 2 and tail[0] == "4"
            )
            if has_interface:
                if getattr(self.handler, "interface_zone_request_refused", False):
                    self._log_heating_command(message)
                    return
                raw_iface = iface if isinstance(iface, str) and iface else str(tail[1])
                if (
                    not raw_iface.isascii()
                    or not raw_iface.isdigit()
                    or len(raw_iface) > 2
                    or not (1 <= int(raw_iface) <= 15)
                ):
                    self._log_heating_command(message)
                    return
                iface_str: str | None = raw_iface.zfill(2)
                base_tail = tail[:-2] if len(tail) >= 2 and tail[-2] == "4" else []
            else:
                iface_str = None
                base_tail = tail
            where_str = str(message.where or "")
            where = where_str[1:] if where_str.startswith("#") else where_str
            if (
                not where
                or not where.isascii()
                or not where.isdigit()
                or len(where) > 2
                or int(where) == 0
                or is_probe(where)
                or base_tail
            ):
                self._log_heating_command(message)
                return
            where = str(int(where))
            if iface_str is not None:
                where = f"{where}{BUS_ROUTING}{iface_str}"
            if message.dimension == 14:
                if getattr(self.handler, "supports_zone_status", True):
                    self._logger.debug(
                        "%s Received heating command, sending query to zone %s",
                        self.handler.log_id,
                        where,
                    )
                    self._request_zone_status(where)
                elif callable(getattr(self.handler, "request_zone_dimension", None)):
                    # Gateways where *#4*Z## is unsupported or stalls ~9 s (e.g. F455, #674)
                    # still answer single-dimension *#4*Z*14## and *#4*Z*12## in ~0.1 s:
                    # requesting both updates the commanded setpoint and the setpoint in force.
                    self._logger.debug(
                        "%s Received heating setpoint write echo, requesting dimensions 14 and 12 for zone %s",
                        self.handler.log_id,
                        where,
                    )
                    self.handler.request_zone_dimension(where, 14)
                    self.handler.request_zone_dimension(where, 12)
                else:
                    self._log_heating_command(message)
            elif message.dimension == 11:
                if callable(getattr(self.handler, "request_zone_dimension", None)):
                    self._logger.debug(
                        "%s Received heating fan speed write echo, requesting dimension 11 for zone %s",
                        self.handler.log_id,
                        where,
                    )
                    self.handler.request_zone_dimension(where, 11)
                else:
                    self._log_heating_command(message)
        elif isinstance(message, OWNHeatingCommand):
            # Other WHO=4 commands seen on the event session — such as Gen D
            # actuator ``#20`` writes (``*#4*3#2*#20*1##``), schedule ``#7``
            # writes, local-control ``#5`` writes, holiday ``#30``-``#32``
            # writes, standby ``#11``/``#14`` writes, or echoed dimension
            # requests — have already been dispatched via ``myhome_message_<mac>``
            # above (consumed by thermo switch / pump binary_sensor entities
            # where applicable) and need no follow-up zone poll.
            self._log_heating_command(message)
        elif isinstance(message, OWNCENPlusEvent):
            event = None
            if message.is_short_pressed:
                event = CONF_SHORT_PRESS
            elif message.is_held:
                event = CONF_LONG_PRESS
            elif message.is_still_held:
                event = CONF_LONG_PRESS_REPEAT
            elif message.is_released:
                event = CONF_LONG_RELEASE
            elif getattr(message, "is_slowly_turned_cw", False) is True:
                event = CONF_ROTARY_CW_SLOW
            elif getattr(message, "is_quickly_turned_cw", False) is True:
                event = CONF_ROTARY_CW_FAST
            elif getattr(message, "is_slowly_turned_ccw", False) is True:
                event = CONF_ROTARY_CCW_SLOW
            elif getattr(message, "is_quickly_turned_ccw", False) is True:
                event = CONF_ROTARY_CCW_FAST
            else:
                event = None
            raw_obj = str(message.object)
            clean_obj = raw_obj.split("#")[0]
            try:
                obj_val: int | str = int(clean_obj)
            except (ValueError, TypeError):  # pragma: no cover - defensive
                obj_val = raw_obj
            try:
                pb_val: int | None = int(message.push_button)
            except (ValueError, TypeError):  # pragma: no cover - defensive
                pb_val = message.push_button

            target_mac: str | None = self.handler.mac
            config_entry = getattr(self.handler, "config_entry", None)
            target_entry_id = getattr(config_entry, "entry_id", None) if config_entry else None

            if getattr(self.handler, "is_standby", False):
                primary_gw = self.handler._get_primary_gateway()
                if primary_gw is not None and not primary_gw.is_connected and self.handler._profile_supports_who(25):
                    target_mac = primary_gw.mac
                    pri_entry = getattr(primary_gw, "config_entry", None)
                    target_entry_id = getattr(pri_entry, "entry_id", None) if pri_entry else None
                else:
                    target_mac = None

            if target_mac is not None and self._is_active_for_who(25):
                self.handler._ensure_cen_device(25, raw_obj)
                cenplus_payload: dict[str, Any] = {
                    "object": obj_val,
                    "pushbutton": pb_val,
                    "event": event,
                    "where": raw_obj,
                    "gateway_mac": target_mac,
                }
                if target_entry_id and isinstance(target_entry_id, str):
                    cenplus_payload["entry_id"] = target_entry_id
                self.hass.bus.async_fire("myhome_cenplus_event", cenplus_payload)
                dispatcher_send(self.hass, f"myhome_cenplus_event_{target_mac}", cenplus_payload)
            self._logger.debug(
                "%s %s",
                self.handler.log_id,
                message.human_readable_log,
            )
        elif isinstance(message, OWNScenarioPlusEvent):
            raw_obj = str(message.object) if getattr(message, "object", None) is not None else ""
            if not raw_obj and getattr(message, "where", None) is not None:  # pragma: no cover - defensive
                raw_obj = str(message.where)
            clean_obj = raw_obj.split("#")[0]
            try:
                obj_val = int(clean_obj)
            except (ValueError, TypeError):  # pragma: no cover - defensive
                obj_val = raw_obj

            target_mac = self.handler.mac
            config_entry = getattr(self.handler, "config_entry", None)
            target_entry_id = getattr(config_entry, "entry_id", None) if config_entry else None

            if getattr(self.handler, "is_standby", False):
                primary_gw = self.handler._get_primary_gateway()
                if primary_gw is not None and not primary_gw.is_connected and self.handler._profile_supports_who(25):
                    target_mac = primary_gw.mac
                    pri_entry = getattr(primary_gw, "config_entry", None)
                    target_entry_id = getattr(pri_entry, "entry_id", None) if pri_entry else None
                else:
                    target_mac = None

            if target_mac is not None and self._is_active_for_who(25):
                if raw_obj:
                    self.handler._ensure_cen_device(25, raw_obj, model="CEN+ Scenario Plus Control")
                scenarioplus_payload: dict[str, Any] = {
                    "object": obj_val,
                    "action": getattr(message, "action", None),
                    "where": raw_obj,
                    "gateway_mac": target_mac,
                }
                if target_entry_id and isinstance(target_entry_id, str):
                    scenarioplus_payload["entry_id"] = target_entry_id
                self.hass.bus.async_fire("myhome_scenario_plus_event", scenarioplus_payload)
                dispatcher_send(self.hass, f"myhome_scenario_plus_event_{target_mac}", scenarioplus_payload)
            self._logger.debug(
                "%s %s",
                self.handler.log_id,
                message.human_readable_log,
            )
        elif isinstance(message, OWNCENEvent):
            event = None
            if message.is_pressed:
                event = CONF_SHORT_PRESS
            elif message.is_released_after_short_press:
                event = CONF_SHORT_RELEASE
            elif message.is_held:
                event = CONF_LONG_PRESS
            elif message.is_released_after_long_press:
                event = CONF_LONG_RELEASE
            else:
                event = None
            raw_obj = str(message.object)
            clean_obj = raw_obj.split("#")[0]
            try:
                obj_val = int(clean_obj)
            except (ValueError, TypeError):  # pragma: no cover - defensive
                obj_val = raw_obj
            try:
                pb_val = int(cast(int, message.push_button))
            except (ValueError, TypeError):  # pragma: no cover - defensive
                pb_val = message.push_button

            target_mac = self.handler.mac
            config_entry = getattr(self.handler, "config_entry", None)
            target_entry_id = getattr(config_entry, "entry_id", None) if config_entry else None

            if getattr(self.handler, "is_standby", False):
                primary_gw = self.handler._get_primary_gateway()
                if primary_gw is not None and not primary_gw.is_connected and self.handler._profile_supports_who(15):
                    target_mac = primary_gw.mac
                    pri_entry = getattr(primary_gw, "config_entry", None)
                    target_entry_id = getattr(pri_entry, "entry_id", None) if pri_entry else None
                else:
                    target_mac = None

            if target_mac is not None and self._is_active_for_who(15):
                self.handler._ensure_cen_device(15, raw_obj)
                cen_payload: dict[str, Any] = {
                    "object": obj_val,
                    "pushbutton": pb_val,
                    "event": event,
                    "where": raw_obj,
                    "gateway_mac": target_mac,
                }
                if target_entry_id and isinstance(target_entry_id, str):
                    cen_payload["entry_id"] = target_entry_id
                self.hass.bus.async_fire("myhome_cen_event", cen_payload)
                dispatcher_send(self.hass, f"myhome_cen_event_{target_mac}", cen_payload)
            self._logger.debug(
                "%s %s",
                self.handler.log_id,
                message.human_readable_log,
            )
        elif isinstance(message, OWNAlarmEvent) and self._is_active_for_who(5):
            self.hass.bus.async_fire(
                "myhome_alarm_event",
                {
                    "where": str(message.where),
                    "state": message.state_name,
                    "state_code": message.state_code,
                    "is_alarm": message.is_alarm,
                    "message": str(message),
                },
            )
            self._logger.debug(
                "%s %s",
                self.handler.log_id,
                message.human_readable_log,
            )
        elif isinstance(message, OWNGatewayEvent) or isinstance(message, OWNGatewayCommand):
            self._logger.debug(
                "%s %s",
                self.handler.log_id,
                message.human_readable_log,
            )
            if isinstance(message, OWNGatewayEvent):
                self.handler._handle_gateway_diagnostics(message)
        elif isinstance(message, OWNDoorEntryEvent) or getattr(message, "who", None) in (6, 8):
            if getattr(message, "is_translation", False):
                self._logger.debug(
                    "%s Ignoring translation message `%s`",
                    self.handler.log_id,
                    message,
                )
                return
            who = getattr(message, "who", None)
            what_pub = getattr(message, "what", None)
            what = what_pub if isinstance(what_pub, (int, str)) else getattr(message, "_what", None)
            where_val = getattr(message, "where", "")
            # WHO 8 WHAT 1 starts any call session. Only the entrance panels (kinds 1-4)
            # ring the door; internal handset calls (kind 6), external intercom calls
            # across SCS interfaces (kind 7), and pager broadcasts (kind 14) from
            # libqtdevices TS10_1_0_23 must not, and a kind that cannot be read fails
            # closed. Older OWNd releases flag every WHAT 1 as an incoming call, so WHO 8
            # never trusts the library's is_call / is_incoming_call. Receive-only legacy
            # bt_vct PE-underflow events (e.g. *8*1#1#2#2-4000*10##) report raw SCS
            # addresses outside 4000..4095 and must fail closed too.
            is_who8_call = (
                who == 8
                and what == 1
                and self._intercom_call_kind(message) in ENTRANCE_PANEL_KINDS
                and getattr(message, "is_pe_underflow", False) is not True
            )
            is_broadcast = getattr(message, "is_broadcast_call", who == 6 and what == 6 and str(where_val) == "4100")
            # WHO 6 WHAT 20 is not in the published WHO 6 table (WHAT 0, 6, 9, 10, 11, 12,
            # 18, 22) and no bus capture of it exists in this repository: unverified.
            is_chime = getattr(message, "is_chime", who == 6 and what == 20)
            if who == 8:
                is_call = is_who8_call
            else:
                is_incoming = getattr(message, "is_incoming_call", who == 6 and what == 6)
                is_call = getattr(message, "is_call", is_incoming or is_chime)

            target_mac = self.handler.mac
            config_entry = getattr(self.handler, "config_entry", None)
            target_entry_id = getattr(config_entry, "entry_id", None) if config_entry else None

            if getattr(self.handler, "is_standby", False):
                primary_gw = self.handler._get_primary_gateway()
                if (
                    primary_gw is not None
                    and not primary_gw.is_connected
                    and who is not None
                    and self.handler._profile_supports_who(who)
                ):
                    target_mac = primary_gw.mac
                    pri_entry = getattr(primary_gw, "config_entry", None)
                    target_entry_id = getattr(pri_entry, "entry_id", None) if pri_entry else None
                else:
                    target_mac = None

            # On a shared bus every gateway sees the same frame; only the active owner
            # of the subsystem may announce it or each ring fires once per gateway.
            if target_mac is not None and is_call and self._is_active_for_who(who):
                event_name = (
                    "broadcast_call"
                    if is_broadcast
                    else "chime"
                    if is_chime
                    else "call"
                )
                doorbell_payload = {
                    "where": str(where_val),
                    "event": event_name,
                    "is_broadcast": is_broadcast,
                    "gateway_mac": target_mac,
                }
                if target_entry_id and isinstance(target_entry_id, str):
                    doorbell_payload["entry_id"] = target_entry_id
                self.hass.bus.async_fire("myhome_doorbell_event", doorbell_payload)
                dispatcher_send(self.hass, f"myhome_doorbell_event_{target_mac}", doorbell_payload)
            self._logger.debug(
                "%s %s",
                self.handler.log_id,
                getattr(message, "human_readable_log", str(message)),
            )
        elif getattr(message, "who", None) == 1013:
            if getattr(message, "dimension", getattr(message, "_dimension", None)) == 1:
                self.handler._handle_gateway_identity_diagnostics(message)
            else:
                self._logger.debug(
                    "%s Unhandled WHO=1013 diagnostic message: `%s`",
                    self.handler.log_id,
                    message,
                )
        elif (
            getattr(message, "who", None) == 18
            or isinstance(message, (OWNEnergyEvent, OWNEnergyCommand))
        ):
            self._logger.debug(
                "%s Energy telemetry message: `%s`",
                self.handler.log_id,
                message,
            )
        elif isinstance(message, OWNSceneEvent):
            target_mac = self.handler.mac
            config_entry = getattr(self.handler, "config_entry", None)
            target_entry_id = getattr(config_entry, "entry_id", None) if config_entry else None

            if getattr(self.handler, "is_standby", False):
                primary_gw = self.handler._get_primary_gateway()
                if primary_gw is not None and not primary_gw.is_connected and self.handler._profile_supports_who(17):
                    target_mac = primary_gw.mac
                    pri_entry = getattr(primary_gw, "config_entry", None)
                    target_entry_id = getattr(pri_entry, "entry_id", None) if pri_entry else None
                else:
                    target_mac = None

            if target_mac is not None and self._is_active_for_who(17):
                scene_val: int | str | None = message.scenario
                if message.scenario is not None:
                    try:
                        scene_val = int(message.scenario)
                    except ValueError:
                        pass

                scene_payload: dict[str, Any] = {
                    "scenario": scene_val,
                    "where": str(message.where),
                    "state": message.state,
                    "is_on": message.is_on,
                    "is_enabled": message.is_enabled,
                    "gateway_mac": target_mac,
                }
                if target_entry_id and isinstance(target_entry_id, str):
                    scene_payload["entry_id"] = target_entry_id

                self.hass.bus.async_fire("myhome_scene_event", scene_payload)
                dispatcher_send(self.hass, f"myhome_scene_event_{target_mac}", scene_payload)

                self._logger.debug(
                    "%s %s",
                    self.handler.log_id,
                    message.human_readable_log,
                )
        elif isinstance(message, OWNActuatorLockEvent):
            if message.is_translation:
                self._logger.debug(
                    "%s Ignoring translation message `%s`",
                    self.handler.log_id,
                    message,
                )
            else:
                self._logger.debug(
                    "%s %s",
                    self.handler.log_id,
                    message.human_readable_log,
                )
                if self._is_active_for_who14():
                    actuator_locks = actuator_locks_of(self.handler)
                    if actuator_locks is not None:
                        actuator_locks.observe(message)
        else:
            self._logger.debug(
                "%s Unsupported message type: `%s`",
                self.handler.log_id,
                message,
            )

    _process_message = process_message
