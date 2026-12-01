"""The configured command-session count is capped by the gateway profile (issue #425)."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.const import DOMAIN
from custom_components.myhome.gateway import MyHOMEGatewayHandler, command_session_limit

MAC = "00:03:50:02:1b:35"


@pytest.mark.parametrize(
    ("model", "limit"),
    [
        ("MH200N", 1),
        ("MH200", 1),  # one command session, like the MH200N
        ("MH201", 1),
        ("MH202", 2),
        ("F454", 4),
        ("F455", 4),
        ("F461", 4),
        ("MyHomeServer1", 4),
        ("Unknown Gateway", None),  # generic profile: its limit is a guess
        (None, None),
    ],
)
def test_command_session_limit(model, limit) -> None:
    assert command_session_limit(model) == limit


def _entry(model: str, workers: int) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.40", "port": 20000, "password": "12345", "mac": MAC, "name": model},
        options={"command_worker_count": workers, "generate_events": False},
        unique_id=MAC,
    )


def _gateway_patches():
    return [
        patch("custom_components.myhome.gateway.OWNSession.test_connection", return_value={"Success": True, "Message": None}),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.listening_loop"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.send"),
        patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.send_status_request"),
    ]


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> list[int]:
    entry.add_to_hass(hass)
    started: list[int] = []

    async def fake_sending_loop(self, worker_id: int) -> None:
        started.append(worker_id)

    patches = _gateway_patches()
    patches.append(patch("custom_components.myhome.gateway.MyHOMEGatewayHandler.sending_loop", fake_sending_loop))
    for p in patches:
        p.start()
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        for p in patches:
            p.stop()
    return started


async def test_setup_caps_workers_to_gateway_limit(hass: HomeAssistant, caplog) -> None:
    entry = _entry("MH200N", 3)
    started = await _setup(hass, entry)

    assert started == [0]
    assert "accepts at most 1 command session(s) but 3 were configured" in caplog.text
    # Stored, so diagnostics and the options form agree with what runs.
    assert entry.options["command_worker_count"] == 1


async def test_setup_keeps_workers_within_limit(hass: HomeAssistant, caplog) -> None:
    entry = _entry("F454", 3)
    started = await _setup(hass, entry)

    assert sorted(started) == [0, 1, 2]
    assert entry.options["command_worker_count"] == 3
    assert "command session(s) but" not in caplog.text


async def test_setup_keeps_workers_for_unknown_model(hass: HomeAssistant, caplog) -> None:
    started = await _setup(hass, _entry("Unknown Gateway", 2))

    assert sorted(started) == [0, 1]
    assert "command session(s) but" not in caplog.text


async def test_options_flow_rejects_workers_above_gateway_limit(hass: HomeAssistant) -> None:
    entry = _entry("MH200N", 1)
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "user"})
    assert result["type"] == FlowResultType.FORM
    assert result["description_placeholders"]["session_limit"] == "1"

    rejected = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"command_worker_count": 3, "generate_events": False, "address": "192.0.2.40", "password": "12345"},
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {"command_worker_count": "worker_count_above_gateway_limit"}
    assert rejected["description_placeholders"] == {"session_limit": "1", "session_default": "1", "model": "MH200N"}

    with patch("homeassistant.config_entries.ConfigEntries.async_reload", return_value=True):
        accepted = await hass.config_entries.options.async_configure(
            rejected["flow_id"],
            user_input={"command_worker_count": 1, "generate_events": False, "address": "192.0.2.40", "password": "12345"},
        )
        await hass.async_block_till_done()
    assert accepted["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options["command_worker_count"] == 1


async def test_options_flow_checks_the_newly_chosen_model(hass: HomeAssistant) -> None:
    """Switching an MH200N entry to an F454 in the same submit allows 3 sessions."""
    entry = _entry("MH200N", 1)
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "user"})
    with patch("homeassistant.config_entries.ConfigEntries.async_reload", return_value=True):
        accepted = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={
                "command_worker_count": 3,
                "generate_events": False,
                "address": "192.0.2.40",
                "password": "12345",
                "name": "F454",
            },
        )
        await hass.async_block_till_done()
    assert accepted["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options["command_worker_count"] == 3


async def test_options_flow_suggests_a_count_within_the_limit(hass: HomeAssistant) -> None:
    """An entry not set up since upgrading still stores 3; the form offers 1, not a value it rejects."""
    entry = _entry("MH200N", 3)
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "user"})
    field = next(k for k in result["data_schema"].schema if k == "command_worker_count")
    assert field.description["suggested_value"] == 1


def _handler(workers: int) -> SimpleNamespace:
    return SimpleNamespace(log_id="[test]", sending_workers=[MagicMock(name=f"send_{i}") for i in range(workers)])


def test_corrected_model_stops_excess_workers(caplog) -> None:
    """An "F454" entry started 3 workers; WHO=13 says MH200N, so 2 of them stop."""
    handler = _handler(3)
    workers = list(handler.sending_workers)

    MyHOMEGatewayHandler._trim_sending_workers(handler, "MH200N")

    assert handler.sending_workers == workers[:1]
    workers[0].cancel.assert_not_called()
    workers[1].cancel.assert_called_once()
    workers[2].cancel.assert_called_once()
    assert "stopping 2 of 3 command workers" in caplog.text


@pytest.mark.parametrize(("model", "workers"), [("F454", 3), ("MH200N", 1), ("Unknown Gateway", 3)])
def test_corrected_model_keeps_workers_within_limit(model, workers) -> None:
    handler = _handler(workers)
    before = list(handler.sending_workers)

    MyHOMEGatewayHandler._trim_sending_workers(handler, model)

    assert handler.sending_workers == before
    for worker in before:
        worker.cancel.assert_not_called()


async def test_options_form_keeps_the_chosen_model_after_a_rejected_submit(
    hass: HomeAssistant,
) -> None:
    """When switching F454 -> MH200N is rejected for worker count, the re-shown form keeps MH200N and caps suggested workers."""
    entry = _entry("F454", 3)
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "user"})
    assert result["type"] == FlowResultType.FORM

    rejected = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            "command_worker_count": 3,
            "generate_events": False,
            "address": "192.0.2.40",
            "password": "12345",
            "name": "MH200N",
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {"command_worker_count": "worker_count_above_gateway_limit"}
    assert rejected["description_placeholders"] == {
        "session_limit": "1",
        "session_default": "1",
        "model": "MH200N",
    }
    name_field = next(k for k in rejected["data_schema"].schema if k == "name")
    assert name_field.default() == "MH200N"
    workers_field = next(
        k for k in rejected["data_schema"].schema if k == "command_worker_count"
    )
    assert workers_field.description["suggested_value"] == 1


async def test_options_submit2_persists_model_host_password_after_invalid_ip_rejection(
    hass: HomeAssistant,
) -> None:
    """Changing model + host + password across an invalid_ip rejection must NOT mutate self.data early and drop updates on Submit 2."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="F454 Gateway",
        data={"host": "192.0.2.40", "port": 20000, "password": "12345", "mac": MAC, "name": "F454"},
        options={"command_worker_count": 1, "generate_events": False},
        unique_id=MAC,
    )
    entry.add_to_hass(hass)

    init = await hass.config_entries.options.async_init(entry.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    assert init["type"] == FlowResultType.FORM

    rejected = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            "command_worker_count": 1,
            "generate_events": True,
            "address": "not-an-ip",
            "password": "99999",
            "name": "MH200N",
            "ignored_addresses": "1/05",
            "standalone_zones": "2",
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {"address": "invalid_ip"}
    addr_field = next(k for k in rejected["data_schema"].schema if k == "address")
    assert addr_field.description["suggested_value"] == "not-an-ip"
    pw_field = next(k for k in rejected["data_schema"].schema if k == "password")
    assert pw_field.description["suggested_value"] == "99999"

    # Submit 2 fixes only the IP while keeping the new model and password.
    with patch("homeassistant.config_entries.ConfigEntries.async_reload", return_value=True):
        accepted = await hass.config_entries.options.async_configure(
            rejected["flow_id"],
            user_input={
                "command_worker_count": 1,
                "generate_events": True,
                "address": "192.0.2.99",
                "password": "99999",
                "name": "MH200N",
                "ignored_addresses": "1/05",
                "standalone_zones": "2",
            },
        )
        await hass.async_block_till_done()
    assert accepted["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data["name"] == "MH200N"
    assert entry.data["host"] == "192.0.2.99"
    assert entry.data["password"] == "99999"
    assert entry.data["model_source"] == "manual"
    assert entry.title == "MH200N Gateway"


async def test_options_submit2_persists_data_after_topology_rejection(
    hass: HomeAssistant,
) -> None:
    """Rejecting topology (who_not_supported_by_gateway) preserves submitted fields and persists model/host/password on Submit 2."""
    primary = MockConfigEntry(
        domain=DOMAIN,
        title="F461 Gateway",
        data={
            "host": "192.0.2.10",
            "port": 20000,
            "mac": "00:03:50:11:11:11",
            "name": "F461",
            "password": "12345",
        },
        options={
            "bus_topology": "shared",
            "gateway_role": "primary",
            "command_worker_count": 1,
        },
        unique_id="00:03:50:11:11:11",
    )
    follower = _entry("F454", 1)
    primary.add_to_hass(hass)
    follower.add_to_hass(hass)

    init = await hass.config_entries.options.async_init(follower.entry_id)
    init = await hass.config_entries.options.async_configure(init["flow_id"], {"next_step_id": "user"})
    assert init["type"] == FlowResultType.FORM

    rejected = await hass.config_entries.options.async_configure(
        init["flow_id"],
        user_input={
            "command_worker_count": 1,
            "generate_events": False,
            "address": "192.0.2.77",
            "password": "54321",
            "name": "F461",
            "bus_topology": "shared",
            "gateway_role": "secondary",
            "primary_gateway": "00:03:50:11:11:11",
            "delegated_whos": ["6"],
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {"delegated_whos": "who_not_supported_by_gateway"}
    topo_field = next(k for k in rejected["data_schema"].schema if k == "bus_topology")
    assert topo_field.description["suggested_value"] == "shared"
    role_field = next(k for k in rejected["data_schema"].schema if k == "gateway_role")
    assert role_field.description["suggested_value"] == "secondary"

    # Submit 2 fixes only delegated_whos; model, host, and password must all persist!
    with patch("homeassistant.config_entries.ConfigEntries.async_reload", return_value=True):
        accepted = await hass.config_entries.options.async_configure(
            rejected["flow_id"],
            user_input={
                "command_worker_count": 1,
                "generate_events": False,
                "address": "192.0.2.77",
                "password": "54321",
                "name": "F461",
                "bus_topology": "shared",
                "gateway_role": "secondary",
                "primary_gateway": "00:03:50:11:11:11",
                "delegated_whos": ["1"],
            },
        )
        await hass.async_block_till_done()
    assert accepted["type"] == FlowResultType.CREATE_ENTRY
    assert follower.data["name"] == "F461"
    assert follower.data["host"] == "192.0.2.77"
    assert follower.data["password"] == "54321"
    assert follower.data["model_source"] == "manual"
    assert follower.options["delegated_whos"] == [1]


async def test_reconfigure_keeps_submitted_fields_on_invalid_ip(
    hass: HomeAssistant,
) -> None:
    """A rejected reconfigure submit preserves the user's edited host, port, and password."""
    entry = _entry("F454", 1)
    entry.add_to_hass(hass)

    init = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reconfigure", "entry_id": entry.entry_id},
    )
    assert init["type"] == FlowResultType.FORM

    rejected = await hass.config_entries.flow.async_configure(
        init["flow_id"],
        user_input={
            "host": "bad-host",
            "port": 20001,
            "password": "77777",
        },
    )
    assert rejected["type"] == FlowResultType.FORM
    assert rejected["errors"] == {"host": "invalid_ip"}
    host_field = next(k for k in rejected["data_schema"].schema if k == "host")
    port_field = next(k for k in rejected["data_schema"].schema if k == "port")
    pw_field = next(k for k in rejected["data_schema"].schema if k == "password")
    assert host_field.default() == "bad-host"
    assert port_field.default() == 20001
    assert pw_field.description["suggested_value"] == "77777"

