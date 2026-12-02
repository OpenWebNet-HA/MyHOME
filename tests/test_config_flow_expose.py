"""Regression tests for ExposeSubentryFlowHandler duplicate-check hygiene."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.myhome.config_flow_expose import (
    CONF_EXPOSE_AREA,
    CONF_EXPOSE_POINT,
    ExposeSubentryFlowHandler,
)
from custom_components.myhome.const import DOMAIN, SUBENTRY_TYPE_EXPOSE
from custom_components.myhome.data import MyHOMERuntimeData
from custom_components.myhome.expose import ExposeManager


def _make_gateway(mac: str = "00:03:50:aa:bb:cc") -> MagicMock:
    gw = MagicMock()
    gw.mac = mac
    gw.model = "F454"
    gw.model_name = "F454"
    gw.gateway = MagicMock(profile=None)
    gw.send = AsyncMock()
    return gw


@pytest.mark.asyncio
async def test_deleted_expose_subentry_does_not_block_readd(hass: HomeAssistant) -> None:
    """A stale binding in runtime.expose_manager after subentry deletion must not block re-add."""
    hass.states.async_set("light.kitchen", "off")
    hass.states.async_set("light.hall", "off")

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.10", "port": 20000, "mac": "00:03:50:aa:bb:cc", "name": "F454"},
        unique_id="00:03:50:aa:bb:cc",
    )
    entry.add_to_hass(hass)

    sub_deleted = ConfigSubentry(
        data={"who": 1, "where": "11", "entity_id": "light.kitchen"},
        subentry_type=SUBENTRY_TYPE_EXPOSE,
        title="WHO 1 / WHERE 11",
        unique_id=None,
    )
    sub_active = ConfigSubentry(
        data={"who": 1, "where": "12", "entity_id": "light.hall"},
        subentry_type=SUBENTRY_TYPE_EXPOSE,
        title="WHO 1 / WHERE 12",
        unique_id=None,
    )
    hass.config_entries.async_add_subentry(entry, sub_deleted)
    hass.config_entries.async_add_subentry(entry, sub_active)

    gw = _make_gateway()
    yaml_expose = [{"who": 1, "where": "13", "entity_id": "light.hall"}]
    mgr = ExposeManager(hass, entry, gw, yaml_expose)
    entry.runtime_data = MyHOMERuntimeData(
        gateway=gw,
        platforms={},
        entities={},
        expose=yaml_expose,
        expose_manager=mgr,
    )

    # Delete sub_deleted from entry.subentries while leaving the stale binding in mgr.bindings
    hass.config_entries.async_remove_subentry(entry, sub_deleted.subentry_id)
    assert any(b.subentry_id == sub_deleted.subentry_id for b in mgr.bindings)

    flow = ExposeSubentryFlowHandler()
    flow.hass = hass
    flow.handler = (entry.entry_id, SUBENTRY_TYPE_EXPOSE)
    flow.context = {"source": "user"}

    # 1. Re-adding WHO=1 WHERE=11 succeeds despite stale deleted-subentry binding in mgr.bindings
    res_readd = await flow.async_step_who_1(
        {
            CONF_EXPOSE_AREA: "1",
            CONF_EXPOSE_POINT: "1",
            "entity_id": "light.kitchen",
        }
    )
    assert res_readd["type"] == FlowResultType.CREATE_ENTRY
    assert res_readd["data"]["who"] == 1
    assert res_readd["data"]["where"] == "11"

    # 2. Active subentry WHO=1 WHERE=12 still triggers already_configured
    flow_dup_active = ExposeSubentryFlowHandler()
    flow_dup_active.hass = hass
    flow_dup_active.handler = (entry.entry_id, SUBENTRY_TYPE_EXPOSE)
    flow_dup_active.context = {"source": "user"}
    res_active = await flow_dup_active.async_step_who_1(
        {
            CONF_EXPOSE_AREA: "1",
            CONF_EXPOSE_POINT: "2",
            "entity_id": "light.hall",
        }
    )
    assert res_active["type"] == FlowResultType.FORM
    assert res_active["errors"]["base"] == "already_configured"

    # 3. YAML-sourced binding (subentry_id=None) WHO=1 WHERE=13 still triggers already_configured
    flow_dup_yaml = ExposeSubentryFlowHandler()
    flow_dup_yaml.hass = hass
    flow_dup_yaml.handler = (entry.entry_id, SUBENTRY_TYPE_EXPOSE)
    flow_dup_yaml.context = {"source": "user"}
    res_yaml = await flow_dup_yaml.async_step_who_1(
        {
            CONF_EXPOSE_AREA: "1",
            CONF_EXPOSE_POINT: "3",
            "entity_id": "light.hall",
        }
    )
    assert res_yaml["type"] == FlowResultType.FORM
    assert res_yaml["errors"]["base"] == "already_configured"
