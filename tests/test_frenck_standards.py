"""Comprehensive unit, git-history, CLI, and live self-check tests for verify_frenck_standards.py."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
import tomllib
from pathlib import Path

import pytest
import yaml

import scripts.verify_frenck_standards as vfs
from scripts.verify_frenck_standards import (
    DEFAULT_REPO_ROOT,
    Finding,
    RepoCodeIndex,
    audit_blueprint_yaml,
    audit_commits,
    audit_js_source,
    audit_python_source,
    audit_services_yaml,
    audit_strings_json,
    audit_tree,
    compute_diff_added_lines,
    evaluate_baseline,
    format_step_summary_markdown,
    index_json_lines,
    is_noqa_suppressed,
    load_baseline,
    load_yaml_with_lines,
    main,
    resolve_auto_commit_range,
    resolve_auto_diff_range,
    resolve_git_executable,
    run_audit,
    run_ruff_check,
    save_baseline,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_CLEAN_HEADER = "from __future__ import annotations\n\n"


def _rules_for(findings: list[Finding], rule: str) -> list[Finding]:
    return [f for f in findings if f.rule == rule]


def _audit_comp(
    filename: str,
    code: str,
    *,
    with_header: bool = True,
    strings_data: dict | None = None,
    icons_data: dict | None = None,
    code_index: RepoCodeIndex | None = None,
) -> list[Finding]:
    src = (_CLEAN_HEADER if with_header else "") + textwrap.dedent(code).lstrip("\n")
    return audit_python_source(
        f"custom_components/myhome/{filename}",
        src,
        strings_data=strings_data,
        icons_data=icons_data,
        code_index=code_index,
    )


def _audit_test(code: str, filename: str = "test_sample.py") -> list[Finding]:
    src = textwrap.dedent(code).lstrip("\n")
    return audit_python_source(f"tests/{filename}", src)


def _isolated_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_", "PRE_COMMIT_"))
    }
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    if extra:
        env.update(extra)
    return env


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    cmd = [
        "git",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        *args,
    ]
    return subprocess.run(
        cmd,
        cwd=str(repo),
        env=_isolated_git_env(),
        capture_output=True,
        text=True,
        check=check,
    )


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "master")
    # Ensure cached exe probe is clean for freshly created temp repo
    vfs._GIT_EXE_CACHE.pop(str(repo.resolve()), None)
    return repo


def _write(repo: Path, rel: str, content: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------------------
# 1. Entity Rules (FRENCK-ENT-01, 02, 03, 04, 06, 08, 09)
# ---------------------------------------------------------------------------


def test_ent_01_has_entity_name_mro_and_explicit_false() -> None:
    """Concrete entities must inherit or set _attr_has_entity_name = True; mixins/abstracts exempt."""
    bad = _audit_comp(
        "sensor.py",
        """
        class BadSensor(SensorEntity):
            pass

        class ExplicitFalseSensor(MyHOMEEntity, SensorEntity):
            _attr_has_entity_name = False
        """,
    )
    ent01 = _rules_for(bad, "FRENCK-ENT-01")
    assert len(ent01) == 2
    assert any("BadSensor" in f.message for f in ent01)
    assert any("ExplicitFalseSensor" in f.message for f in ent01)

    good = _audit_comp(
        "sensor.py",
        """
        class BaseShared(SensorEntity):
            _attr_has_entity_name = True

        class InheritedSensor(BaseShared):
            pass

        class FromMyHOME(MyHOMEEntity, SensorEntity):
            pass

        class HelperMixin(SensorEntity):
            pass

        class _InternalBase(SensorEntity):
            pass
        """,
    )
    assert _rules_for(good, "FRENCK-ENT-01") == []


def test_ent_02_literal_attr_name_rejected() -> None:
    """Literal and f-string _attr_name rejected; dynamic variable assignment allowed."""
    bad = _audit_comp(
        "sensor.py",
        """
        class BadSensor(MyHOMEEntity, SensorEntity):
            _attr_name = "Voltage"

            def __init__(self, idx: int) -> None:
                self._attr_name = f"Zone {idx}"
        """,
    )
    assert len(_rules_for(bad, "FRENCK-ENT-02")) == 2

    good = _audit_comp(
        "sensor.py",
        """
        class GoodSensor(MyHOMEEntity, SensorEntity):
            _attr_translation_key = "voltage"

            def __init__(self, configured_name: str | None) -> None:
                self._attr_name = configured_name
        """,
    )
    assert _rules_for(good, "FRENCK-ENT-02") == []


def test_ent_03_device_class_name_dedup_and_icon_only_exemption() -> None:
    """Flag redundant device_class translation_key, but exempt icon-only keys like tuner_frequency."""
    strings = {
        "entity": {
            "sensor": {
                "temperature": {"name": "Temperature"},
                "custom_temp": {"name": "Temperature"},
                "tuner_frequency": {"name": "Frequency"},
                "boiler_temperature": {"name": "Boiler temperature"},
            }
        }
    }
    icons = {
        "entity": {
            "sensor": {
                "tuner_frequency": {"default": "mdi:radio"},
            }
        }
    }
    res = _audit_comp(
        "sensor.py",
        """
        class DupKeySensor(MyHOMEEntity, SensorEntity):
            _attr_device_class = SensorDeviceClass.TEMPERATURE
            _attr_translation_key = "temperature"

        class DupNameSensor(MyHOMEEntity, SensorEntity):
            _attr_device_class = SensorDeviceClass.TEMPERATURE
            _attr_translation_key = "custom_temp"

        class IconOnlyFreqSensor(MyHOMEEntity, SensorEntity):
            _attr_device_class = SensorDeviceClass.FREQUENCY
            _attr_translation_key = "tuner_frequency"

        class DistinctSensor(MyHOMEEntity, SensorEntity):
            _attr_device_class = SensorDeviceClass.TEMPERATURE
            _attr_translation_key = "boiler_temperature"
        """,
        strings_data=strings,
        icons_data=icons,
    )
    ent03 = _rules_for(res, "FRENCK-ENT-03")
    assert len(ent03) == 2
    assert any("DupKeySensor" in f.message for f in ent03)
    assert any("DupNameSensor" in f.message for f in ent03)
    assert not any("IconOnlyFreqSensor" in f.message for f in ent03)
    assert not any("DistinctSensor" in f.message for f in ent03)


def test_ent_04_entity_description_dataclass_and_tuple() -> None:
    """EntityDescription must use @dataclass(frozen=True, kw_only=True) and tuple collections."""
    bad = _audit_comp(
        "sensor.py",
        """
        @dataclass
        class MutableEntityDescription(SensorEntityDescription):
            scale: float = 1.0

        DESCRIPTIONS = [
            MutableEntityDescription(key="a"),
        ]
        """,
    )
    ent04 = _rules_for(bad, "FRENCK-ENT-04")
    assert len(ent04) == 2

    good = _audit_comp(
        "sensor.py",
        """
        @dataclass(frozen=True, kw_only=True)
        class GoodEntityDescription(SensorEntityDescription):
            scale: float = 1.0

        DESCRIPTIONS = (
            GoodEntityDescription(key="a"),
        )
        """,
    )
    assert _rules_for(good, "FRENCK-ENT-04") == []


def test_ent_06_enum_only_attributes_and_greek_mu() -> None:
    """Raw string device_class/unit/category and micro sign U+00B5 rejected; Greek mu U+03BC allowed."""
    micro_sign = "\u00b5"
    greek_mu = "\u03bc"
    bad = _audit_comp(
        "sensor.py",
        f"""
        UNIT_BAD = "{micro_sign}g/m3"

        class BadEnumSensor(MyHOMEEntity, SensorEntity):
            _attr_device_class = "temperature"
            _attr_entity_category = "diagnostic"
            _attr_state_class = "measurement"

            def __init__(self) -> None:
                self._attr_native_unit_of_measurement = "W"
        """,
    )
    assert len(_rules_for(bad, "FRENCK-ENT-06")) == 5

    good = _audit_comp(
        "sensor.py",
        f"""
        UNIT_GOOD = "{greek_mu}g/m3"

        class GoodEnumSensor(MyHOMEEntity, SensorEntity):
            _attr_device_class = SensorDeviceClass.TEMPERATURE
            _attr_entity_category = EntityCategory.DIAGNOSTIC
            _attr_state_class = SensorStateClass.MEASUREMENT
            _attr_native_unit_of_measurement = UnitOfPower.WATT
        """,
    )
    assert _rules_for(good, "FRENCK-ENT-06") == []


def test_ent_08_hardcoded_mdi_icon_vs_dynamic_yaml_passthrough() -> None:
    """Hardcoded mdi: _attr_icon and @property def icon rejected; dynamic myhome.yaml icon allowed."""
    bad = _audit_comp(
        "switch.py",
        """
        class BadIconSwitch(MyHOMEEntity, SwitchEntity):
            _attr_icon = "mdi:power"

            def __init__(self, kind: str) -> None:
                self._attr_icon = f"mdi:{kind}"

            @property
            def icon(self) -> str:
                return "mdi:flash"
        """,
    )
    assert len(_rules_for(bad, "FRENCK-ENT-08")) == 3

    good = _audit_comp(
        "switch.py",
        """
        class DynamicIconSwitch(MyHOMEEntity, SwitchEntity):
            def __init__(self, icon: str | None, icon_on: str | None) -> None:
                self._attr_icon = icon
                if icon_on:
                    self._attr_icon = icon_on
        """,
    )
    assert _rules_for(good, "FRENCK-ENT-08") == []


def test_ent_09_redundant_base_property_vs_legacy_color_temp() -> None:
    """Trivial pass-through @property on HA base-entity attrs rejected; legacy color_temp allowed."""
    bad = _audit_comp(
        "light.py",
        """
        class RedundantPropLight(MyHOMEEntity, LightEntity):
            @property
            def is_on(self) -> bool | None:
                '''Return on state.'''
                return self._attr_is_on

            @property
            def brightness(self) -> int | None:
                return self._attr_brightness
        """,
    )
    assert len(_rules_for(bad, "FRENCK-ENT-09")) == 2

    good = _audit_comp(
        "light.py",
        """
        class LegacyColorTempLight(MyHOMEEntity, LightEntity):
            @property
            def color_temp(self) -> int | None:
                return self._attr_color_temp

            @property
            def is_on(self) -> bool:
                return bool(self._attr_is_on and self._ready)
        """,
    )
    assert _rules_for(good, "FRENCK-ENT-09") == []


# ---------------------------------------------------------------------------
# 2. Config Flow & Lifecycle Rules (FRENCK-CFG-01, 03, 05, 06, 07, 08, 09)
# ---------------------------------------------------------------------------


def test_cfg_01_typed_config_entry_and_hass_key() -> None:
    """Bare ConfigEntry and raw hass.data[DOMAIN]['k'] rejected; MyHOMEConfigEntry & HassKey allowed."""
    bad = _audit_comp(
        "__init__.py",
        """
        async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
            hass.data.setdefault(DOMAIN, {})
            hass.data[DOMAIN]["gateway"] = object()
            return True
        """,
    )
    assert len(_rules_for(bad, "FRENCK-CFG-01")) == 3

    good = _audit_comp(
        "__init__.py",
        """
        async def async_setup_entry(
            hass: HomeAssistant,
            entry: MyHOMEConfigEntry,
            alt: ConfigEntry[MyHOMERuntimeData],
        ) -> bool:
            hass.data[MYHOME_KEY] = object()
            return True
        """,
    )
    assert _rules_for(good, "FRENCK-CFG-01") == []


def test_cfg_03_async_reload_forbidden_in_repairs() -> None:
    """Direct .async_reload() forbidden in repairs.py; async_schedule_reload allowed."""
    bad = _audit_comp(
        "repairs.py",
        """
        class FixFlow(RepairsFlow):
            async def async_step_confirm(self) -> FlowResult:
                await self.hass.config_entries.async_reload(self._entry_id)
                return self.async_create_entry(data={})
        """,
    )
    assert len(_rules_for(bad, "FRENCK-CFG-03")) == 1

    good = _audit_comp(
        "repairs.py",
        """
        class FixFlow(RepairsFlow):
            async def async_step_confirm(self) -> FlowResult:
                self.hass.config_entries.async_schedule_reload(self._entry_id)
                return self.async_create_entry(data={})
        """,
    )
    assert _rules_for(good, "FRENCK-CFG-03") == []


def test_cfg_05_flow_return_inside_try_hygiene() -> None:
    """Flow return async_create_entry/async_show_form inside try: rejected; else/after try allowed."""
    bad = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
                try:
                    await self._connect()
                    return self.async_create_entry(title="GW", data={})
                except OSError:
                    return self.async_show_form(step_id="user")
        """,
    )
    assert len(_rules_for(bad, "FRENCK-CFG-05")) == 1

    good = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
                try:
                    await self._connect()
                except OSError:
                    return self.async_show_form(step_id="user")
                else:
                    return self.async_create_entry(title="GW", data={})
        """,
    )
    assert _rules_for(good, "FRENCK-CFG-05") == []


def test_cfg_06_step_id_and_menu_options_parity() -> None:
    """step_id and menu_options must match existing async_step_* methods on the flow class."""
    bad = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self) -> FlowResult:
                return self.async_show_menu(
                    step_id="ghost_step",
                    menu_options=["good_opt", "missing_opt"],
                )

            async def async_step_good_opt(self) -> FlowResult:
                return self.async_show_form(step_id="good_opt")
        """,
    )
    cfg06 = _rules_for(bad, "FRENCK-CFG-06")
    assert len(cfg06) == 2
    assert any("ghost_step" in f.message for f in cfg06)
    assert any("missing_opt" in f.message for f in cfg06)

    good = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self) -> FlowResult:
                return self.async_show_menu(
                    step_id="user",
                    menu_options=["good_opt"],
                )

            async def async_step_good_opt(self) -> FlowResult:
                return self.async_show_form(step_id="good_opt")
        """,
    )
    assert _rules_for(good, "FRENCK-CFG-06") == []


def test_cfg_07_legacy_options_flow_patterns() -> None:
    """Catch all 4 legacy OptionsFlow patterns (init param, self._config_entry, property, call arg)."""
    bad = _audit_comp(
        "config_flow_options.py",
        """
        class MyFlow(ConfigFlow):
            @staticmethod
            def async_get_options_flow(config_entry: MyHOMEConfigEntry) -> MyOptionsFlow:
                return MyOptionsFlow(config_entry)

        class MyOptionsFlow(OptionsFlow):
            def __init__(self, config_entry: MyHOMEConfigEntry) -> None:
                self._config_entry = config_entry

            @property
            def config_entry(self) -> MyHOMEConfigEntry:
                return self._config_entry
        """,
    )
    assert len(_rules_for(bad, "FRENCK-CFG-07")) == 4

    good = _audit_comp(
        "config_flow_options.py",
        """
        class MyFlow(ConfigFlow):
            @staticmethod
            def async_get_options_flow(config_entry: MyHOMEConfigEntry) -> MyOptionsFlow:
                return MyOptionsFlow()

        class MyOptionsFlow(OptionsFlow):
            async def async_step_init(self) -> FlowResult:
                return self.async_show_form(step_id="init")
        """,
    )
    assert _rules_for(good, "FRENCK-CFG-07") == []


def test_cfg_08_placeholder_literal_keys_and_ip_unique_id() -> None:
    """Non-literal placeholder keys (CONF_*) and IP/host in async_set_unique_id rejected."""
    bad = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self, user_input: dict[str, str]) -> FlowResult:
                await self.async_set_unique_id(user_input["host"])
                await self.async_set_unique_id(host)
                return self.async_show_form(
                    step_id="user",
                    description_placeholders={CONF_HOST: "192.0.2.1"},
                )
        """,
    )
    assert len(_rules_for(bad, "FRENCK-CFG-08")) == 3

    good = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self, mac: str) -> FlowResult:
                await self.async_set_unique_id(mac)
                return self.async_show_form(
                    step_id="user",
                    description_placeholders={"host": "192.0.2.1"},
                )
        """,
    )
    assert _rules_for(good, "FRENCK-CFG-08") == []


def test_cfg_09_remove_device_ownership_vs_readonly_entity_listener() -> None:
    """async_remove_device requires ownership reference; read-only EVENT_ENTITY_REGISTRY_UPDATED allowed."""
    bad = _audit_comp(
        "topology.py",
        """
        def purge_device(dev_reg: dr.DeviceRegistry, device_id: str) -> None:
            dev_reg.async_remove_device(device_id)
        """,
    )
    assert len(_rules_for(bad, "FRENCK-CFG-09")) == 1

    good = _audit_comp(
        "topology.py",
        """
        def purge_owned_device(
            dev_reg: dr.DeviceRegistry,
            config_entry: MyHOMEConfigEntry,
            device_id: str,
        ) -> None:
            if dev_reg.async_entries_for_config_entry(dev_reg, config_entry.entry_id):
                dev_reg.async_remove_device(device_id)

        @callback
        def _on_entity_registry_updated(event: Event) -> None:
            _ = event.data

        def register(hass: HomeAssistant) -> None:
            hass.bus.async_listen(EVENT_ENTITY_REGISTRY_UPDATED, _on_entity_registry_updated)
        """,
    )
    assert _rules_for(good, "FRENCK-CFG-09") == []


# ---------------------------------------------------------------------------
# 3. Logging & Exception Rules (FRENCK-LOG-02, 03; FRENCK-EXC-01, 02)
# ---------------------------------------------------------------------------


def test_log_02_hygiene_period_lowercase_and_prefix() -> None:
    """Log trailing '.', lowercase start, and 'MyHOME: ' prefix rejected; ellipsis/clean allowed."""
    bad = _audit_comp(
        "gateway.py",
        """
        def log_bad() -> None:
            LOGGER.info("Connected to gateway.")
            LOGGER.warning("retrying connection")
            LOGGER.error("MyHOME: failed to open session")
        """,
    )
    assert len(_rules_for(bad, "FRENCK-LOG-02")) == 3

    good = _audit_comp(
        "gateway.py",
        """
        def log_good() -> None:
            LOGGER.info("Connected to gateway")
            LOGGER.debug("Waiting for bus response...")
        """,
    )
    assert _rules_for(good, "FRENCK-LOG-02") == []


def test_log_03_no_log_and_raise() -> None:
    """Logging immediately before raising HA exception rejected; debug or non-adjacent allowed."""
    bad = _audit_comp(
        "services.py",
        """
        def run() -> None:
            LOGGER.error("Failed to send frame")
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="send_failed")
        """,
    )
    assert len(_rules_for(bad, "FRENCK-LOG-03")) == 1

    good = _audit_comp(
        "services.py",
        """
        def run() -> None:
            LOGGER.debug("Preparing frame error")
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="send_failed")
        """,
    )
    assert _rules_for(good, "FRENCK-LOG-03") == []


def test_exc_01_and_02_placeholders_ifexp_and_local_vars() -> None:
    """Untranslated HA exceptions, missing (ERROR) vs extra (WARN), ast.IfExp, and local-var dicts."""
    strings = {
        "exceptions": {
            "host_failed": {"message": "Host {host} failed: {reason}"},
            "simple_err": {"message": "Zone {zone} busy"},
        }
    }
    res = _audit_comp(
        "services.py",
        """
        def _raise_with_arg(ph: dict[str, str]) -> None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="host_failed",
                translation_placeholders=ph,
            )

        def exercise(flag: bool) -> None:
            raise ServiceValidationError("untranslated")

        def missing_and_extra(flag: bool) -> None:
            local_missing = {"host": "192.0.2.1"}
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="host_failed",
                translation_placeholders=local_missing,
            )

        def extra_only() -> None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="simple_err",
                translation_placeholders={"zone": "1", "owner": "media"},
            )

        def ifexp_check(flag: bool) -> None:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="host_failed" if flag else "undefined_key",
                translation_placeholders={"host": "192.0.2.1", "reason": "timeout"},
            )

        def helper_caller() -> None:
            _raise_with_arg({"host": "192.0.2.1"})
        """,
        strings_data=strings,
    )
    assert len(_rules_for(res, "FRENCK-EXC-01")) == 1

    exc02 = _rules_for(res, "FRENCK-EXC-02")
    assert all(f.severity == "error" for f in exc02)
    # 1) local_missing missing {reason}
    # 2) ifexp undefined_key not in strings.json
    # 3) helper_caller missing {reason}
    assert len(exc02) == 3

    exc02_extra = _rules_for(res, "FRENCK-EXC-02-EXTRA")
    assert len(exc02_extra) == 1
    assert exc02_extra[0].severity == "warning"
    assert "owner" in exc02_extra[0].message


# ---------------------------------------------------------------------------
# 4. Translations, Services, Blueprints & Diagnostics
#    (FRENCK-TRN-01, 02, 03, 05, 06; FRENCK-SVC-01)
# ---------------------------------------------------------------------------


def test_trn_01_flow_repair_selector_and_menu_title_placeholder() -> None:
    """Missing flow/repair/selector/issue keys and {placeholder} in menu title rejected."""
    strings = {
        "config": {
            "step": {
                "menu_bad": {
                    "title": "Configure {name}",
                    "menu_options": {"opt_a": "Option a"},
                },
                "menu_ok": {
                    "title": "Configure gateway",
                    "menu_options": {"opt_a": "Option a"},
                },
            },
            "error": {"cannot_connect": "Cannot connect"},
            "abort": {"custom_abort": "Aborted"},
        },
        "selector": {"valid_sel": {"options": {"a": "Alpha"}}},
        "issues": {
            "known_issue": {
                "title": "Known issue",
                "fix_flow": {"error": {"fix_err": "Failed"}, "abort": {}},
            }
        },
    }
    raw_strings = json.dumps(strings, indent=2)
    st_findings = audit_strings_json(
        "custom_components/myhome/strings.json", strings, raw_text=raw_strings
    )
    trn01_st = _rules_for(st_findings, "FRENCK-TRN-01")
    assert len(trn01_st) == 1
    assert "menu_bad" in trn01_st[0].message
    assert trn01_st[0].line > 1

    flow_bad = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self) -> FlowResult:
                errors: dict[str, str] = {}
                errors["base"] = "missing_err"
                sel = SelectSelectorConfig(translation_key="missing_sel")
                ir.async_create_issue(self.hass, DOMAIN, "x", translation_key="missing_issue")
                return self.async_abort(reason="missing_abort")
        """,
        strings_data=strings,
    )
    assert len(_rules_for(flow_bad, "FRENCK-TRN-01")) == 4

    flow_good = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self) -> FlowResult:
                errors: dict[str, str] = {}
                errors["base"] = "cannot_connect"
                sel = SelectSelectorConfig(translation_key="valid_sel")
                ir.async_create_issue(self.hass, DOMAIN, "x", translation_key="known_issue")
                return self.async_abort(reason="already_configured")
        """,
        strings_data=strings,
    )
    assert _rules_for(flow_good, "FRENCK-TRN-01") == []

    repair_bad = _audit_comp(
        "repairs.py",
        """
        class MyRepair(RepairsFlow):
            async def async_step_init(self) -> FlowResult:
                return self.async_show_form(step_id="init", errors={"base": "unknown_fix_err"})
        """,
        strings_data=strings,
    )
    assert len(_rules_for(repair_bad, "FRENCK-TRN-01")) == 1


def test_trn_02_markdown_keys_only_own_frames() -> None:
    """Unbackticked *14*0*WHERE## rejected ONLY in description/data_description, NOT data/error."""
    strings = {
        "config": {
            "step": {
                "user": {
                    "description": "Send *14*0*21## to activate",
                    "data_description": {
                        "bad_cmd": "Example *25*21#1*21## frame",
                        "good_cmd": "Example `*25*21#1*21##` frame",
                    },
                    "data": {
                        "turn_on_command": "Turn-on command (e.g. *25*21#1*21##)",
                    },
                }
            },
            "error": {
                "invalid_command": "Enter a frame like *25*21#1*21##",
            },
        }
    }
    raw = json.dumps(strings, indent=2)
    res = audit_strings_json("custom_components/myhome/strings.json", strings, raw_text=raw)
    trn02 = _rules_for(res, "FRENCK-TRN-02")
    assert len(trn02) == 2
    assert all("description" in f.message for f in trn02)
    assert not any("turn_on_command" in f.message for f in trn02)
    assert not any("invalid_command" in f.message for f in trn02)


def test_trn_03_sentence_case_vs_domain_glossary() -> None:
    """Title Case short UI labels rejected; Sentence Case & MyHOME domain glossary allowed."""
    strings = {
        "config": {
            "step": {
                "bad": {"title": "Configure Custom Gateway Settings"},
                "good_sentence": {"title": "Configure custom gateway settings"},
                "good_glossary": {"title": "MyHOME_Suite Punto Luce WHO MHz"},
            }
        }
    }
    raw = json.dumps(strings, indent=2)
    res = audit_strings_json("custom_components/myhome/strings.json", strings, raw_text=raw)
    trn03 = _rules_for(res, "FRENCK-TRN-03")
    assert len(trn03) == 1
    assert "config.step.bad.title" in trn03[0].message


def test_svc_01_services_yaml_parity_integration_and_admin_guard() -> None:
    """services.yaml <-> strings.json drift, target integration: myhome, and privileged admin guard."""
    svc_yaml = textwrap.dedent(
        """
        turn_on_timed:
          name: Turn on timed
          description: YAML description differs
          target:
            entity:
              domain: light
          fields:
            duration:
              name: Duration
              description: YAML field description
        good_service:
          name: Good service
          description: Matching description
          target:
            entity:
              integration: myhome
              domain: light
          fields:
            level:
              name: Level
              description: Matching field
        """
    ).lstrip()
    strings = {
        "services": {
            "turn_on_timed": {
                "name": "Turn on timed",
                "description": "Strings description differs",
                "fields": {
                    "duration": {
                        "name": "Duration",
                        "description": "Strings field description",
                    }
                },
            },
            "good_service": {
                "name": "Good service",
                "description": "Matching description",
                "fields": {
                    "level": {
                        "name": "Level",
                        "description": "Matching field",
                    }
                },
            },
        }
    }
    parsed_svc = load_yaml_with_lines(svc_yaml)
    yaml_res = audit_services_yaml(
        "custom_components/myhome/services.yaml",
        parsed_svc,
        strings,
        raw_text=svc_yaml,
    )
    svc01 = _rules_for(yaml_res, "FRENCK-SVC-01")
    assert len(svc01) == 3
    assert any("integration: myhome" in f.message for f in svc01)
    assert any("turn_on_timed" in f.message and "description" in f.message for f in svc01)
    assert any("duration" in f.message for f in svc01)

    py_bad = _audit_comp(
        "services.py",
        """
        def register(hass: HomeAssistant) -> None:
            hass.services.async_register(DOMAIN, "send_message", handler)
            hass.services.async_register(DOMAIN, SERVICE_SYNC_TIME, handler)
            hass.services.async_register(DOMAIN, "start_bus_recording", handler)
        """,
    )
    assert len(_rules_for(py_bad, "FRENCK-SVC-01")) == 3

    py_good = _audit_comp(
        "services.py",
        """
        def register(hass: HomeAssistant, admin_services: _AdminServiceRegistrar) -> None:
            async_register_admin_service(hass, DOMAIN, "send_message", handler)
            admin_services.async_register(DOMAIN, SERVICE_SYNC_TIME, handler)
            hass.services.async_register(DOMAIN, "turn_on_timed", handler)
        """,
    )
    assert _rules_for(py_good, "FRENCK-SVC-01") == []


def test_trn_05_blueprint_yaml_input_plural_nested_platform_and_jinja() -> None:
    """Blueprint !input loader, singular keys, nested wait_for_trigger platform:, unguarded Jinja filters."""
    bad_bp = textwrap.dedent(
        """
        blueprint:
          name: Legacy Motion Alert Notification
          domain: automation
          input:
            sensor_entity:
              name: Primary Motion Sensor Input
        trigger:
          - platform: state
            entity_id: !input sensor_entity
        condition:
          - condition: template
            value_template: "{{ states('sensor.x') | int > 1 and states('sensor.y') | float() > 0 }}"
        action:
          - wait_for_trigger:
              - platform: event
                event_type: myhome_event
          - if:
              - condition: template
                value_template: "{{ states('input_boolean.a') | bool }}"
        """
    ).lstrip()
    res_bad = audit_blueprint_yaml("blueprints/automation/myhome/bad.yaml", bad_bp)
    trn05 = _rules_for(res_bad, "FRENCK-TRN-05")
    # 3 singular keys (trigger/condition/action) + 2 `- platform:` (top + wait_for_trigger) + 3 Jinja filters
    assert len(trn05) == 8
    assert any("| bool(false)" in f.message for f in trn05)
    # Blueprint name & input name Title Case (FRENCK-TRN-03)
    assert len(_rules_for(res_bad, "FRENCK-TRN-03")) == 2

    # Consecutive lines (folded `>-`, inline, same-line dual filters, literal `|-`) report exact lines
    consecutive_bp = textwrap.dedent(
        """
        blueprint:
          name: Consecutive filter lines
          domain: automation
        triggers: []
        actions:
          - variables:
              computed: >-
                {% set a = states('sensor.a') | int %}
                {% set b = states('sensor.b') | int %}
                {{ a + b }}
              c: "{{ states('sensor.c') | int }}"
              d: "{{ states('sensor.d') | int }}"
              both: "{{ states('sensor.e') | int + states('sensor.f') | int }}"
              lit: |-
                {% set g = states('sensor.g') | int %}
                {% set h = states('sensor.h') | int %}
                {{ g + h }}
        """
    ).lstrip()
    consec_res = _rules_for(
        audit_blueprint_yaml("blueprints/automation/myhome/consec.yaml", consecutive_bp),
        "FRENCK-TRN-05",
    )
    assert [f.line for f in consec_res] == [8, 9, 11, 12, 13, 13, 15, 16]

    good_bp = textwrap.dedent(
        """
        blueprint:
          name: Motion alert notification
          domain: automation
          input:
            sensor_entity:
              name: Motion sensor
        triggers:
          - trigger: state
            entity_id: !input sensor_entity
        conditions:
          - condition: template
            value_template: "{{ states('sensor.x') | int(0) > 1 and states('sensor.y') | float(0.0) > 0 }}"
        actions:
          - wait_for_trigger:
              - trigger: event
                event_type: myhome_event
          - if:
              - condition: template
                value_template: "{{ states('input_boolean.a') | bool(false) }}"
        """
    ).lstrip()
    res_good = audit_blueprint_yaml("blueprints/automation/myhome/good.yaml", good_bp)
    assert res_good == []


def test_trn_06_diagnostics_async_redact_data() -> None:
    """diagnostics.py must import and call async_redact_data."""
    bad = _audit_comp(
        "diagnostics.py",
        """
        async def async_get_config_entry_diagnostics(
            hass: HomeAssistant, entry: MyHOMEConfigEntry
        ) -> dict[str, object]:
            return {"data": dict(entry.data)}
        """,
    )
    assert len(_rules_for(bad, "FRENCK-TRN-06")) == 1

    good = _audit_comp(
        "diagnostics.py",
        """
        from homeassistant.components.diagnostics import async_redact_data

        TO_REDACT: Final = {"password"}

        async def async_get_config_entry_diagnostics(
            hass: HomeAssistant, entry: MyHOMEConfigEntry
        ) -> dict[str, object]:
            return {"data": async_redact_data(entry.data, TO_REDACT)}
        """,
    )
    assert _rules_for(good, "FRENCK-TRN-06") == []


# ---------------------------------------------------------------------------
# 5. Style, Async Safety & Security Rules (FRENCK-STY-01, 02, 04, 05, 06, 07)
# ---------------------------------------------------------------------------


def test_sty_01_manufacturer_final_and_cross_platform_const(tmp_path: Path) -> None:
    """'BTicino S.p.A.' in Python, redundant Final[str] literal, and cross-platform const import rejected."""
    bad = _audit_comp(
        "switch.py",
        """
        '''Docstring mentioning BTicino S.p.A. is allowed.'''

        from __future__ import annotations

        from .light import SHARED_LIGHT_CONST

        MANUFACTURER: Final[str] = "BTicino S.p.A."
        """,
        with_header=False,
    )
    sty01 = _rules_for(bad, "FRENCK-STY-01")
    # 1) cross-platform const import, 2) Final[str] literal, 3) "BTicino S.p.A." literal (docstring excluded)
    assert len(sty01) == 3

    good = _audit_comp(
        "switch.py",
        """
        from .const import SHARED_LIGHT_CONST

        MANUFACTURER: Final = "BTicino"
        """,
    )
    assert _rules_for(good, "FRENCK-STY-01") == []

    # Not flagged in tests/ or manifest.json SSDP entries
    test_res = _audit_test('MANUFACTURER = "BTicino S.p.A."\n')
    assert _rules_for(test_res, "FRENCK-STY-01") == []

    _write(
        tmp_path,
        "custom_components/myhome/manifest.json",
        json.dumps({"domain": "myhome", "ssdp": [{"manufacturer": "BTicino S.p.A."}]}),
    )
    assert _rules_for(audit_tree(tmp_path), "FRENCK-STY-01") == []


def test_sty_02_assert_narrowing_pylint_and_bare_type_ignore() -> None:
    """Business-logic assert, # pylint:, bare # type: ignore rejected; assert x is not None allowed."""
    bad = _audit_comp(
        "gateway.py",
        """
        def check(val: int | None) -> int:
            assert val is not None and val > 0  # business logic!
            # pylint: disable=too-many-branches
            x = val  # type: ignore
            return x
        """,
    )
    assert len(_rules_for(bad, "FRENCK-STY-02")) == 3

    good = _audit_comp(
        "gateway.py",
        """
        def check(val: int | None, other: str | None) -> int:
            assert val is not None
            assert val is not None and other is not None
            x = val  # type: ignore[assignment]
            return x
        """,
    )
    assert _rules_for(good, "FRENCK-STY-02") == []


def test_sty_04_future_type_checking_plc0415_ble001_base_exc_and_optional_comp() -> None:
    """__future__, TYPE_CHECKING order, PLC0415/BLE001 (# noqa honored), BaseException, optional HA comp."""
    bad = _audit_comp(
        "media_player.py",
        """
        from typing import TYPE_CHECKING

        if TYPE_CHECKING:
            from homeassistant.core import HomeAssistant

        import asyncio
        from homeassistant.components.ffmpeg import get_ffmpeg_manager

        def do_work() -> None:
            import json
            try:
                _ = json.dumps({})
            except Exception:
                pass
            try:
                pass
            except BaseException:
                pass
        """,
        with_header=False,
    )
    sty04 = _rules_for(bad, "FRENCK-STY-04")
    # 1) missing __future__, 2) TYPE_CHECKING before runtime import, 3) unguarded ffmpeg,
    # 4) lazy import json (PLC0415), 5) blind except Exception (BLE001), 6) BaseException without CancelledError
    assert len(sty04) == 6

    good = _audit_comp(
        "media_player.py",
        """
        import asyncio
        from typing import TYPE_CHECKING

        if TYPE_CHECKING:
            from homeassistant.components.ffmpeg import get_ffmpeg_manager
            from homeassistant.core import HomeAssistant

        def do_work(hass: HomeAssistant) -> None:
            if "ffmpeg" in hass.config.components:
                from homeassistant.components.ffmpeg import async_get_image  # noqa: PLC0415
                _ = async_get_image
            try:
                _ = 1
            except Exception:  # noqa: BLE001
                pass
            try:
                pass
            except asyncio.CancelledError:
                raise
            except BaseException:
                pass
        """,
    )
    assert _rules_for(good, "FRENCK-STY-04") == []


def test_sty_05_entities_callback_dt_util_and_enum_identity() -> None:
    """AddEntitiesCallback, datetime.utcnow/now, and enum == rejected; modern idioms allowed."""
    bad = _audit_comp(
        "sensor.py",
        """
        from homeassistant.helpers.entity_platform import AddEntitiesCallback

        def check(state: ConfigEntryState) -> bool:
            _ = datetime.utcnow()
            _ = datetime.now()
            return state == ConfigEntryState.LOADED
        """,
    )
    assert len(_rules_for(bad, "FRENCK-STY-05")) == 4

    good = _audit_comp(
        "sensor.py",
        """
        from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

        def check(state: ConfigEntryState) -> bool:
            _ = dt_util.utcnow()
            return state is ConfigEntryState.LOADED
        """,
    )
    assert _rules_for(good, "FRENCK-STY-05") == []


def test_sty_06_callback_decorator_on_sync_listeners_and_forbidden_on_async() -> None:
    """Sync callbacks registered with HA need @callback; async def must not have @callback."""
    bad = _audit_comp(
        "gateway.py",
        """
        @callback
        async def bad_async_cb() -> None:
            pass

        def _on_event(event: Event) -> None:
            _ = event

        def wire(hass: HomeAssistant) -> None:
            def _on_signal() -> None:
                pass

            hass.bus.async_listen("myhome_event", _on_event)
            async_dispatcher_connect(hass, "sig", _on_signal)
        """,
    )
    assert len(_rules_for(bad, "FRENCK-STY-06")) == 3

    good = _audit_comp(
        "gateway.py",
        """
        @callback
        def _on_event(event: Event) -> None:
            _ = event

        def wire(hass: HomeAssistant) -> None:
            @callback
            def _on_signal() -> None:
                pass

            hass.bus.async_listen("myhome_event", _on_event)
            async_dispatcher_connect(hass, "sig", _on_signal)
        """,
    )
    assert _rules_for(good, "FRENCK-STY-06") == []


def test_sty_07_async_safety_security_private_access_and_typing_compat_exemption() -> None:
    """Raw tasks/timers, async blocking I/O, hass._private, cross-domain hass.data, WS admin, urlparse, gather, cv.entity_id."""
    bad = _audit_comp(
        "websocket.py",
        """
        from urllib.parse import urlparse
        from homeassistant.core import _private_helper

        @websocket_api.websocket_command({"type": "myhome/raw"})
        async def ws_bad(hass: HomeAssistant, loop: asyncio.AbstractEventLoop, file_path: Path) -> None:
            asyncio.create_task(work())
            loop.call_later(1.0, cb)
            with open("x.txt", encoding="utf-8") as fh:
                _ = fh.read()
            _ = os.path.isfile("x.txt")
            _ = file_path.read_text()
            _ = hass._internal
            _ = hass.data.get("ffmpeg")
            _ = urlparse("http://192.0.2.1/")
            await asyncio.gather(a(), b())
            _ = cv.entity_id
        """,
    )
    sty07 = _rules_for(bad, "FRENCK-STY-07")
    # 1) urlparse import, 2) _private_helper import, 3) WS missing require_admin,
    # 4) asyncio.create_task, 5) loop.call_later, 6) open(), 7) os.path.isfile(),
    # 8) file_path.read_text(), 9) hass._internal, 10) hass.data.get("ffmpeg"),
    # 11) urlparse() call, 12) asyncio.gather without return_exceptions=True, 13) cv.entity_id
    assert len(sty07) == 13

    good = _audit_comp(
        "websocket.py",
        """
        from urllib.parse import urlsplit

        @websocket_api.websocket_command({"type": "myhome/safe"})
        @websocket_api.require_admin
        async def ws_good(hass: HomeAssistant) -> None:
            hass.async_create_task(work())
            _ = hass.data.get("myhome")
            _ = urlsplit("http://192.0.2.1/")
            await asyncio.gather(a(), b(), return_exceptions=True)
            _ = cv.entity_domain("light")

        def sync_file_reader(file_path: Path) -> str:
            return file_path.read_text(encoding="utf-8")
        """,
    )
    assert _rules_for(good, "FRENCK-STY-07") == []

    # typing_compat.py is explicitly exempt from private HA symbol checks
    compat = _audit_comp(
        "typing_compat.py",
        """
        from homeassistant.core import _private_helper

        def compat_fn(hass: HomeAssistant) -> object:
            return (hass._internal, hass.data.get("ffmpeg"), _private_helper)
        """,
    )
    assert _rules_for(compat, "FRENCK-STY-07") == []


def test_sty_07_js_innerhtml_and_show_banner_sink_aware() -> None:
    """JS sink auditor allows escaped/Html-var/numeric/ternary interpolations; catches raw XSS sinks."""
    safe_js = textwrap.dedent(
        """
        class MyHomeCard {
          _getWhoClass(who) {
            return who === 1 ? "who-light" : "who-other";
          }
          _showBanner(cls, html) {
            const banner = this._banner;
            banner.className = cls;
            banner.innerHTML = html;
          }
          render(items, who, rawText, isOk) {
            const badgeClass = this._getWhoClass(who);
            const rowsHtml = items.map(x => `<li>${this._escapeHtml(x)}</li>`).join("");
            this._el.innerHTML = `
              <span class="${badgeClass}">${this._escapeHtml(rawText)}</span>
              <b>${items.length}</b>
              <i>${isOk ? "Ready" : "Offline"}</i>
              <ul>${rowsHtml}</ul>
            `;
            this._static.innerHTML = "<span>ok</span>";
            this._showBanner("info", `Count: ${items.length} (${this._escapeHtml(rawText)})`);
          }
        }
        """
    )
    assert audit_js_source("custom_components/myhome/frontend/myhome-bus-card.js", safe_js) == []

    unsafe_js = textwrap.dedent(
        """
        class MyHomeCard {
          render(userInput, rawHtml) {
            this._a.innerHTML = `<div>${userInput}</div>`;
            this._b.innerHTML = "<span>" + userInput;
            this._c.innerHTML = rawHtml;
            this._showBanner("err", `Failed: ${userInput}`);
            this._showBanner("err", rawHtml);
          }
        }
        """
    )
    bad = audit_js_source("custom_components/myhome/frontend/myhome-bus-card.js", unsafe_js)
    assert len(_rules_for(bad, "FRENCK-STY-07")) == 5


# ---------------------------------------------------------------------------
# 6. Test Hygiene Rules (FRENCK-TST-01, 03, 04) & Inline Suppression
# ---------------------------------------------------------------------------


def test_tst_01_03_04_rules_and_sleep_zero_exemption() -> None:
    """Direct async_setup_entry, SOURCE_REAUTH, positive sleep/time.sleep, PT006/007/011 caught."""
    bad = _audit_test(
        """
        import asyncio
        import time
        import pytest

        @pytest.mark.parametrize("a,b", [[1, 2]])
        @pytest.mark.parametrize(["x", "y"], [(3, 4)])
        async def test_bad(hass, entry, a, b, x, y):
            await async_setup_entry(hass, entry)
            ctx = {"source": SOURCE_REAUTH}
            time.sleep(0.01)
            await asyncio.sleep(0.1)
            with pytest.raises(ValueError):
                raise ValueError("boom")
        """
    )
    assert len(_rules_for(bad, "FRENCK-TST-01")) == 1
    assert len(_rules_for(bad, "FRENCK-TST-03")) == 1
    # time.sleep + asyncio.sleep(0.1) + PT011 + PT006(comma) + PT007(list row) + PT006(list argnames)
    assert len(_rules_for(bad, "FRENCK-TST-04")) == 6

    good = _audit_test(
        """
        import asyncio
        import pytest

        @pytest.mark.parametrize(("a", "b"), [(1, 2)])
        async def test_good(hass, entry, a, b):
            await hass.config_entries.async_setup(entry.entry_id)
            await entry.start_reauth(hass)
            await asyncio.sleep(0)
            with pytest.raises(ValueError, match="boom"):
                raise ValueError("boom")
        """
    )
    assert good == []


def test_inline_noqa_suppression_rules() -> None:
    """Verify # frenck-ignore, // frenck-ignore, tightened # noqa with prose, and non-degeneration (#2)."""
    lines = [
        "x = 1  # frenck-ignore: FRENCK-STY-01",
        "y = 2  # frenck-ignore: FRENCK",
        "z = 3  # frenck-ignore: FRENCK-EXC-02 - trailing prose explanation",
        "w = 4  # noqa: PLC0415 - lazy import reason",
        "b = 5  # noqa: BLE001 - status messages are best effort",
        "bare = 6  # frenck-ignore - intentional wildcard",
        "empty_frenck = 7  # frenck-ignore:",
        "empty_noqa = 8  # noqa:",
        "legacy_ruff_broken = 9  # noqa: FRENCK-STY-01",
        'in_string = "# frenck-ignore: FRENCK-STY-01"',
        "combined = 11  # frenck-ignore: FRENCK-STY-01  # noqa: F401 - unused import",
        "el.innerHTML = raw; // frenck-ignore: FRENCK-STY-07 - sanitized upstream",
        "clean = 13",
    ]
    assert is_noqa_suppressed(lines, 1, "FRENCK-STY-01") is True
    assert is_noqa_suppressed(lines, 1, "FRENCK-STY-02") is False
    assert is_noqa_suppressed(lines, 2, "FRENCK-CFG-08") is True
    assert is_noqa_suppressed(lines, 3, "FRENCK-EXC-02-EXTRA") is True
    assert is_noqa_suppressed(lines, 4, "FRENCK-STY-04", ("PLC0415",)) is True
    assert is_noqa_suppressed(lines, 5, "FRENCK-STY-04", ("BLE001",)) is True
    assert is_noqa_suppressed(lines, 6, "FRENCK-STY-01") is True
    # Empty colon directives MUST NOT degenerate into bare wildcards
    assert is_noqa_suppressed(lines, 7, "FRENCK-STY-01") is False
    assert is_noqa_suppressed(lines, 8, "FRENCK-STY-01") is False
    # Legacy `noqa: FRENCK-...` syntax is invalid under Ruff 0.16.7 and is no longer accepted
    assert is_noqa_suppressed(lines, 9, "FRENCK-STY-01") is False
    # Directives inside string literals MUST NOT suppress
    assert is_noqa_suppressed(lines, 10, "FRENCK-STY-01") is False
    # Combined `frenck-ignore:` before a Ruff noqa directive works cleanly for both rules
    assert is_noqa_suppressed(lines, 11, "FRENCK-STY-01") is True
    assert is_noqa_suppressed(lines, 11, "FRENCK-STY-04", ("F401",)) is True
    # JS line comments supported when allow_js_comment=True
    assert is_noqa_suppressed(lines, 12, "FRENCK-STY-07", allow_js_comment=True) is True
    assert is_noqa_suppressed(lines, 13, "FRENCK-STY-01") is False

    suppressed = _audit_comp(
        "const.py",
        """
        VENDOR = "BTicino S.p.A."  # frenck-ignore: FRENCK-STY-01 - official SSDP string
        VENDOR_TWO = "BTicino S.p.A."  # frenck-ignore: FRENCK
        """,
    )
    assert _rules_for(suppressed, "FRENCK-STY-01") == []

    # Verify dead "FRENCK" was removed from pyproject.toml [tool.ruff.lint].external
    pyproject = tomllib.loads((DEFAULT_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "FRENCK" not in pyproject["tool"]["ruff"]["lint"].get("external", [])


def test_index_json_lines_accuracy() -> None:
    """Verify index_json_lines reports exact 1-based line numbers for nested keys."""
    raw = textwrap.dedent(
        """\
        {
          "config": {
            "step": {
              "user": {
                "title": "Hello"
              }
            }
          }
        }
        """
    )
    lmap = index_json_lines(raw)
    assert lmap[("config",)] == 2
    assert lmap[("config", "step", "user", "title")] == 5


# ---------------------------------------------------------------------------
# 7. Isolated `tmp_path` Multi-Commit Git & CLI Tests
# ---------------------------------------------------------------------------


def test_git_tier_a_add_then_revert_leaks_still_fail(tmp_path: Path) -> None:
    """Adding then reverting .agents/, .local/, AGENTS.md, secret, LAN IP, or conflict marker fails Tier A."""
    repo = _init_repo(tmp_path, "tier_a_revert")
    _write(repo, "README.md", "Initial\n")
    base = _commit_all(repo, "Initial repository commit")

    # Build synthetic leaks dynamically so static privacy/secret scanners never trip on this test file
    fake_pat = "ghp_" + "A" * 36
    fake_lan_ip = "192.168." + "1.50"
    fake_mac = "00:03:50:" + "AB:CD:EF"
    conflict_top = "<" * 7 + " HEAD"
    conflict_mid = "=" * 7
    conflict_bot = ">" * 7 + " feature"

    _write(repo, ".agents/local_rule.md", "Local rule\n")
    _write(repo, ".local/scratch.txt", "Scratch\n")
    _write(repo, "AGENTS.md", "Local agent instructions\n")
    _write(repo, "notes.txt", f"token={fake_pat}\n{conflict_top}\na\n{conflict_mid}\nb\n{conflict_bot}\n")
    _write(repo, "dump.json", json.dumps({"host": fake_lan_ip, "mac": fake_mac}) + "\n")
    _commit_all(repo, "Add temporary local files and debug notes")

    # Revert every single leak in Commit 2 so HEAD is spotless
    for rel in (".agents/local_rule.md", ".local/scratch.txt", "AGENTS.md", "notes.txt", "dump.json"):
        (repo / rel).unlink()
    head = _commit_all(repo, "Remove temporary debug artifacts")

    # Verify WSL/Linux git works on tmp_path
    assert resolve_git_executable(repo) == "git"

    res = audit_commits(repo, f"{base}..{head}")
    cmt01 = _rules_for(res, "FRENCK-CMT-01")
    cmt02 = _rules_for(res, "FRENCK-CMT-02")
    cmt03 = _rules_for(res, "FRENCK-CMT-03")

    assert len(cmt01) >= 3  # conflict markers
    # Local-only paths flagged on add AND delete commits in history
    touched_forbidden = {f.path for f in cmt02}
    assert {".agents/local_rule.md", ".local/scratch.txt", "AGENTS.md"} <= touched_forbidden
    assert any("GitHub classic PAT" in f.message for f in cmt03)
    assert any("LAN address" in f.message for f in cmt03)
    assert any("non-synthetic MAC" in f.message for f in cmt03)


def test_git_tier_a_commit_subjects_merges_evil_merge_and_dependabot(tmp_path: Path) -> None:
    """Verify FRENCK-CMT-01 subjects, FRENCK-CMT-02 merges/base-sync/evil-merge --cc, and FRENCK-CMT-04."""
    repo = _init_repo(tmp_path, "tier_a_merges")
    _write(repo, "custom_components/myhome/const.py", _CLEAN_HEADER + 'DOMAIN = "myhome"\n')
    _write(repo, "shared.txt", "line1\nline2\n")
    base = _commit_all(repo, "Initial baseline commit")

    # 1. Subject hygiene failures (FRENCK-CMT-01)
    _write(repo, "a.txt", "1\n")
    _commit_all(repo, "fixup! Initial baseline commit")
    _write(repo, "a.txt", "2\n")
    _commit_all(repo, "WIP debugging sensor")
    _write(repo, "a.txt", "3\n")
    _commit_all(repo, "cleanup")
    _write(repo, "a.txt", "4\n")
    c_subj_end = _commit_all(repo, "Add sensor support.")

    subj_findings = _rules_for(audit_commits(repo, f"{base}..{c_subj_end}"), "FRENCK-CMT-01")
    assert len(subj_findings) == 4

    # 2. Dependabot bump touching custom_components/ -> warning only, exit_code == 0
    _git(repo, "checkout", "-b", "dep-branch", base)
    _write(repo, "custom_components/myhome/const.py", _CLEAN_HEADER + 'DOMAIN = "myhome"\nVER = "2"\n')
    c_dep = _commit_all(repo, "Bump OWNd from 2.0.0b13 to 2.0.0b14")
    dep_res = run_audit(repo, commit_range=f"{base}..{c_dep}", run_ruff=False)
    assert dep_res.exit_code == 0
    assert dep_res.commit_violations == []
    assert any(w.rule == "FRENCK-CMT-04" and w.severity == "warning" for w in dep_res.warnings)

    # 3. Base-branch sync merge allowed vs stray feature merge rejected unless --allow-merge-commits
    _git(repo, "checkout", "master")
    _git(repo, "reset", "--hard", base)
    _write(repo, "master_file.txt", "m1\n")
    master_tip = _commit_all(repo, "Advance master branch")

    _git(repo, "checkout", "-b", "feat", base)
    _write(repo, "feat_file.txt", "f1\n")
    _commit_all(repo, "Add feature implementation")
    _git(repo, "merge", "--no-ff", "master", "-m", "Merge master into feat")
    sync_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Sync merge with base=master_tip is allowed
    sync_findings = audit_commits(repo, f"{master_tip}..{sync_head}")
    assert _rules_for(sync_findings, "FRENCK-CMT-02") == []

    # Stray side-branch merge rejected by default, allowed with --allow-merge-commits
    _git(repo, "checkout", "-b", "side", base)
    _write(repo, "side_file.txt", "s1\n")
    _commit_all(repo, "Add side branch work")
    _git(repo, "checkout", "feat")
    _git(repo, "merge", "--no-ff", "side", "-m", "Merge side into feat")
    stray_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    stray_blocked = _rules_for(audit_commits(repo, f"{sync_head}..{stray_head}"), "FRENCK-CMT-02")
    assert len(stray_blocked) == 1
    stray_allowed = _rules_for(
        audit_commits(repo, f"{sync_head}..{stray_head}", allow_merge_commits=True),
        "FRENCK-CMT-02",
    )
    assert stray_allowed == []

    # 4. Evil-merge conflict edit caught via git diff-tree --cc even with --allow-merge-commits
    _git(repo, "checkout", "-b", "evil-left", base)
    _write(repo, "shared.txt", "left-change\nline2\n")
    left_sha = _commit_all(repo, "Update shared file on left")

    _git(repo, "checkout", "-b", "evil-right", base)
    _write(repo, "shared.txt", "right-change\nline2\n")
    _commit_all(repo, "Update shared file on right")

    _git(repo, "checkout", "evil-left")
    merge_res = _git(repo, "merge", "--no-commit", "evil-right", check=False)
    assert merge_res.returncode != 0  # real conflict on shared.txt
    fake_gitlab = "glpat-" + "Z" * 20
    _write(repo, "shared.txt", f"resolved\nsecret={fake_gitlab}\nline2\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-m", "Resolve merge conflict")
    evil_head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    evil_findings = audit_commits(repo, f"{left_sha}..{evil_head}", allow_merge_commits=True)
    assert any(
        f.rule == "FRENCK-CMT-03" and "GitLab PAT" in f.message for f in evil_findings
    )


def test_git_tier_b_diff_vs_tier_c_per_commit_ast_and_baselined_file_diff(tmp_path: Path) -> None:
    """Intermediate AST nit fixed in Commit 2 passes Tier A+B but fails Tier C; + line in baselined file fails --diff."""
    repo = _init_repo(tmp_path, "tier_b_vs_c")
    _write(
        repo,
        "custom_components/myhome/mod.py",
        _CLEAN_HEADER
        + 'LEGACY = "BTicino S.p.A."\n'
        + 'OK = "BTicino"\n',
    )
    _write(
        repo,
        "scripts/frenck_baseline.json",
        json.dumps(
            {
                "total": 5,
                "rules": {"FRENCK-STY-01": {"custom_components/myhome/mod.py": 5}},
            }
        )
        + "\n",
    )
    base = _commit_all(repo, "Initial baselined commit")

    # Commit 1 introduces an AST nit and strings.json/en.json drift; Commit 2 fixes both cleanly
    _write(
        repo,
        "custom_components/myhome/clean.py",
        _CLEAN_HEADER + 'BAD = "BTicino S.p.A."\n',
    )
    _write(
        repo,
        "custom_components/myhome/strings.json",
        json.dumps({"config": {"step": {"user": {"title": "Connect"}}}}) + "\n",
    )
    _write(
        repo,
        "custom_components/myhome/translations/en.json",
        json.dumps({"config": {"step": {"user": {"title": "Old title"}}}}) + "\n",
    )
    _commit_all(repo, "Add draft module with style nit and unsynced translations")
    _write(
        repo,
        "custom_components/myhome/clean.py",
        _CLEAN_HEADER + 'GOOD = "BTicino"\n',
    )
    _write(
        repo,
        "custom_components/myhome/translations/en.json",
        json.dumps({"config": {"step": {"user": {"title": "Connect"}}}}) + "\n",
    )
    fixed_head = _commit_all(repo, "Fix manufacturer string and sync en translations")

    # Default Tier A + Tier B passes because Commit 2 fixed both intermediate nits
    ab_res = run_audit(
        repo,
        check_tree=True,
        commit_range=f"{base}..{fixed_head}",
        diff_range=f"{base}...{fixed_head}",
        run_ruff=False,
    )
    assert ab_res.exit_code == 0

    # Opt-in Tier C (--per-commit-ast) catches Commit 1's AST & translation parity violations
    c_res = run_audit(
        repo,
        commit_range=f"{base}..{fixed_head}",
        per_commit_ast=True,
        run_ruff=False,
    )
    assert c_res.exit_code == 1
    assert any(
        f.rule == "FRENCK-STY-01" and f.path == "custom_components/myhome/clean.py"
        for f in c_res.commit_violations
    )
    assert any(
        f.rule == "FRENCK-TRN-01" and f.path == "custom_components/myhome/translations/en.json"
        for f in c_res.commit_violations
    )

    # Adding a `+` line violation inside a baselined file (even below ceiling 5!) MUST fail --diff
    _write(
        repo,
        "custom_components/myhome/mod.py",
        _CLEAN_HEADER
        + 'LEGACY = "BTicino S.p.A."\n'
        + 'OK = "BTicino"\n'
        + 'SMUGGLED = "BTicino S.p.A."\n',
    )
    smuggled_head = _commit_all(repo, "Smuggle new violation into baselined file")
    added = compute_diff_added_lines(repo, f"{fixed_head}...{smuggled_head}")
    assert 5 in added["custom_components/myhome/mod.py"]

    diff_res = run_audit(
        repo,
        check_tree=True,
        diff_range=f"{fixed_head}...{smuggled_head}",
        run_ruff=False,
    )
    assert diff_res.baseline_regressions == []  # 2 <= ceiling 5
    assert len(diff_res.diff_violations) == 1
    assert diff_res.diff_violations[0].rule == "FRENCK-STY-01"
    assert diff_res.diff_violations[0].line == 5
    assert diff_res.exit_code == 1


def test_git_tier_c_per_commit_ast_js_sibling_sources(tmp_path: Path) -> None:
    """Tier C (--per-commit-ast) resolves same-directory JS siblings from each commit snapshot."""
    repo = _init_repo(tmp_path, "tier_c_js_siblings")
    safe_helper = (
        "function escapeHtml(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')"
        ".replace(/>/g, '&gt;').replace(/\"/g, '&quot;').replace(/'/g, '&#39;'); }\n"
        "export function buildBadge(label) { return `<span>${escapeHtml(label)}</span>`; }\n"
        "export function setMarkup(el, html) { el.innerHTML = html; }\n"
    )
    safe_geometry = (
        "function escapeHtml(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')"
        ".replace(/>/g, '&gt;').replace(/\"/g, '&quot;').replace(/'/g, '&#39;'); }\n"
        "export function geometryFields(label) { return `<div>${escapeHtml(label)}</div>`; }\n"
    )
    unsafe_geometry = "export function geometryFields(label) { return `<div>${label}</div>`; }\n"
    safe_view = (
        "import { buildBadge, setMarkup } from './helper.js';\n"
        "import * as geom from './geometry.js';\n"
        "export function renderView(el, label) {\n"
        "  el.innerHTML = `${buildBadge(label)}${geom.geometryFields(label)}`;\n"
        "  setMarkup(el, buildBadge(label));\n"
        "}\n"
    )
    safe_view_v2 = (
        "import { buildBadge, setMarkup } from './helper.js';\n"
        "import * as geom from './geometry.js';\n"
        "export function renderView(el, label) {\n"
        "  el.innerHTML = `<section>${buildBadge(label)}${geom.geometryFields(label)}</section>`;\n"
        "  setMarkup(el, buildBadge(label));\n"
        "}\n"
    )
    unsafe_wrapper_view = (
        "import { buildBadge, setMarkup } from './helper.js';\n"
        "import * as geom from './geometry.js';\n"
        "export function renderView(el, label, rawInput) {\n"
        "  el.innerHTML = `${buildBadge(label)}${geom.geometryFields(label)}`;\n"
        "  setMarkup(el, rawInput);\n"
        "}\n"
    )

    # Parent-directory decoy & non-JS / subtree entries in panel/ must not leak into panel siblings
    _write(
        repo,
        "custom_components/myhome/frontend/helper.js",
        "export function buildBadge(label) { return label; }\n",
    )
    _write(repo, "custom_components/myhome/frontend/panel/panel.css", "body { color: inherit; }\n")
    _write(
        repo,
        "custom_components/myhome/frontend/panel/sub.js/ignored.js",
        "export function buildBadge(label) { return label; }\n",
    )
    _write(repo, "custom_components/myhome/frontend/panel/helper.js", safe_helper)
    _write(repo, "custom_components/myhome/frontend/panel/geometry.js", safe_geometry)
    _write(repo, "custom_components/myhome/frontend/panel/view.js", safe_view)
    base = _commit_all(repo, "Add initial frontend panel modules")

    # Commit 1: touch ONLY view.js (untouched sibling helper.js & geometry.js must resolve cleanly)
    _write(repo, "custom_components/myhome/frontend/panel/view.js", safe_view_v2)
    c1 = _commit_all(repo, "Refine panel view markup using untouched sibling helpers")

    c1_res = run_audit(repo, commit_range=f"{base}..{c1}", per_commit_ast=True, run_ruff=False)
    assert c1_res.exit_code == 0, [f.format_text() for f in c1_res.commit_violations]
    assert c1_res.commit_violations == []

    # Commit 2: touch ONLY helper.js (untouched view.js caller keeps setMarkup recognized as delegated)
    _write(
        repo,
        "custom_components/myhome/frontend/panel/helper.js",
        safe_helper + "export const PANEL_VERSION = 2;\n",
    )
    c2 = _commit_all(repo, "Update helper metadata while keeping delegated wrapper")

    c2_res = run_audit(repo, commit_range=f"{c1}..{c2}", per_commit_ast=True, run_ruff=False)
    assert c2_res.exit_code == 0, [f.format_text() for f in c2_res.commit_violations]
    assert c2_res.commit_violations == []

    # Commit 3: touch ONLY view.js to pass untrusted input to imported sibling sink wrapper setMarkup
    _write(repo, "custom_components/myhome/frontend/panel/view.js", unsafe_wrapper_view)
    c3 = _commit_all(repo, "Pass raw input to imported sibling sink wrapper")

    # Commit 4: restore safe view.js, but make sibling geometry.js unsafe in the same commit
    _write(repo, "custom_components/myhome/frontend/panel/view.js", safe_view)
    _write(repo, "custom_components/myhome/frontend/panel/geometry.js", unsafe_geometry)
    c4 = _commit_all(repo, "Break geometry escaping while touching view")

    # Commit 5: fix ONLY geometry.js so HEAD/Tier B is clean while Commit 4 remains broken in history
    _write(repo, "custom_components/myhome/frontend/panel/geometry.js", safe_geometry)
    c5 = _commit_all(repo, "Restore escaping in geometry helper")

    # Tier B on HEAD is completely clean (matches working tree)
    assert audit_tree(repo) == []

    # Tier C across c2..c5 catches Commit 3 (unsafe sibling wrapper call) and Commit 4
    # (unsafe sibling geometry.js at Commit 4 snapshot, NOT HEAD), with 0 hits on Commit 5
    hist_res = run_audit(repo, commit_range=f"{c2}..{c5}", per_commit_ast=True, run_ruff=False)
    assert hist_res.exit_code == 1
    assert any(
        f.rule == "FRENCK-STY-07"
        and f.path == "custom_components/myhome/frontend/panel/view.js"
        and f.commit == c3
        for f in hist_res.commit_violations
    ), [f.format_text() for f in hist_res.commit_violations]
    assert any(
        f.rule == "FRENCK-STY-07"
        and f.path == "custom_components/myhome/frontend/panel/view.js"
        and f.commit == c4
        for f in hist_res.commit_violations
    ), [f.format_text() for f in hist_res.commit_violations]
    assert not any(f.commit == c5 for f in hist_res.commit_violations)

    # Direct 3-arg _audit_commit_snapshot_blobs call (without explicit repo_root/git_exe) works too
    exe = resolve_git_executable(repo)
    view_rel = "custom_components/myhome/frontend/panel/view.js"
    with vfs._GitBatchCatFile(repo, exe) as cf:
        c1_bytes = cf.read_blob(f"{c1}:{view_rel}")
        c3_bytes = cf.read_blob(f"{c3}:{view_rel}")
        assert c1_bytes is not None and c3_bytes is not None
        assert vfs._audit_commit_snapshot_blobs(c1, [(view_rel, c1_bytes)], cf) == []
        c3_direct = vfs._audit_commit_snapshot_blobs(c3, [(view_rel, c3_bytes)], cf)
        assert any(f.rule == "FRENCK-STY-07" and f.path == view_rel for f in c3_direct)


def test_git_tier_c_per_commit_ast_js_sibling_edge_cases(tmp_path: Path) -> None:
    """Tier C JS sibling resolution handles symlinks, binary blobs, skip dirs, UTF-8/spaces, deletes, and merges."""
    repo = _init_repo(tmp_path, "tier_c_js_edge_cases")
    safe_helper = (
        "function escapeHtml(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')"
        ".replace(/>/g, '&gt;').replace(/\"/g, '&quot;').replace(/'/g, '&#39;'); }\n"
        "export function buildBadge(label) { return `<span>${escapeHtml(label)}</span>`; }\n"
        "export function setMarkup(el, html) { el.innerHTML = html; }\n"
    )
    safe_view = (
        "import { buildBadge, setMarkup } from './helper.js';\n"
        "export function renderView(el, label) {\n"
        "  el.innerHTML = buildBadge(label);\n"
        "  setMarkup(el, buildBadge(label));\n"
        "}\n"
    )

    def _stage_git_symlink(rel_path: str, target: str) -> None:
        oid = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=str(repo),
            env=_isolated_git_env(),
            input=target,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},{rel_path}")

    _write(repo, "custom_components/myhome/frontend/panel/helper.js", safe_helper)
    _write(repo, "custom_components/myhome/frontend/panel/view.js", safe_view)
    (repo / "custom_components/myhome/frontend/panel/binary.js").write_bytes(b"\x00\x01\x02bin")
    _write(
        repo,
        "custom_components/myhome/frontend/fixtures/bad_fixture.js",
        "export function fixtureSink(el, raw) { el.innerHTML = raw; }\n",
    )
    _write(repo, "custom_components/myhome/frontend/my pan\u00e9l/my h\u00e9lper.js", safe_helper)
    _write(
        repo,
        "custom_components/myhome/frontend/my pan\u00e9l/my vi\u00e9w.js",
        "import { buildBadge } from './my h\u00e9lper.js';\n"
        "export function render(el, label) { el.innerHTML = buildBadge(label); }\n",
    )
    base = _commit_all(repo, "Add initial edge-case frontend fixtures")

    # 1. Symlinks (mode 120000) for .py/.js + fixtures/ skip dir + binary sibling + UTF-8/spaces
    _stage_git_symlink("custom_components/myhome/mod_link.py", "../other.py")
    _stage_git_symlink(
        "custom_components/myhome/frontend/panel/weird_link.js",
        "foo.innerHTML = raw; .js",
    )
    _write(
        repo,
        "custom_components/myhome/frontend/my pan\u00e9l/my vi\u00e9w.js",
        "import { buildBadge } from './my h\u00e9lper.js';\n"
        "export function render(el, label) { el.innerHTML = `<div>${buildBadge(label)}</div>`; }\n",
    )
    _write(
        repo,
        "custom_components/myhome/frontend/fixtures/bad_fixture.js",
        "export function fixtureSink(el, raw) { el.innerHTML = `${raw}`; }\n",
    )
    _git(repo, "add", "custom_components/myhome/frontend/my pan\u00e9l/my vi\u00e9w.js")
    _git(repo, "add", "custom_components/myhome/frontend/fixtures/bad_fixture.js")
    _git(repo, "commit", "-m", "Add symlinks, fixture JS, and UTF-8 space JS update")
    c_edge = _git(repo, "rev-parse", "HEAD").stdout.strip()

    edge_res = run_audit(repo, commit_range=f"{base}..{c_edge}", per_commit_ast=True, run_ruff=False)
    assert edge_res.exit_code == 0, [f.format_text() for f in edge_res.commit_violations]
    assert edge_res.commit_violations == []

    # Direct snapshot edge cases: empty commit_sha, binary .py skip, binary JS sibling override fails closed
    exe = resolve_git_executable(repo)
    assert vfs._list_commit_dir_js_blobs(repo, "", "custom_components/myhome/frontend/panel", exe) == {}
    view_rel = "custom_components/myhome/frontend/panel/view.js"
    helper_rel = "custom_components/myhome/frontend/panel/helper.js"
    with vfs._GitBatchCatFile(repo, exe) as cf:
        view_bytes = cf.read_blob(f"{c_edge}:{view_rel}")
        assert view_bytes is not None
        assert (
            vfs._audit_commit_snapshot_blobs(
                c_edge, [("custom_components/myhome/binmod.py", b"\x00\x01\x02")], cf
            )
            == []
        )
        # Passing a binary override for helper.js must NOT fall back to commit_sha's safe helper.js
        bin_override = vfs._audit_commit_snapshot_blobs(
            c_edge,
            [(view_rel, view_bytes), (helper_rel, b"\x00\x01binary")],
            cf,
        )
        assert any(f.rule == "FRENCK-STY-07" and f.path == view_rel for f in bin_override)

    # 2. Evil-merge conflict resolution touching view.js (safe vs unsafe sibling wrapper call)
    _git(repo, "checkout", "-b", "feat-merge")
    _write(
        repo,
        view_rel,
        "import { buildBadge, setMarkup } from './helper.js';\n"
        "export function renderView(el, label) { setMarkup(el, `<p>${buildBadge(label)}</p>`); }\n",
    )
    _commit_all(repo, "Update view markup on feature branch")

    _git(repo, "checkout", "master")
    _write(
        repo,
        view_rel,
        "import { buildBadge, setMarkup } from './helper.js';\n"
        "export function renderView(el, label) { setMarkup(el, `<div>${buildBadge(label)}</div>`); }\n",
    )
    master_before_merge = _commit_all(repo, "Update view markup on master branch")

    _git(repo, "merge", "--no-commit", "feat-merge", check=False)
    _write(
        repo,
        view_rel,
        "import { buildBadge, setMarkup } from './helper.js';\n"
        "export function renderView(el, label) { setMarkup(el, `<section>${buildBadge(label)}</section>`); }\n",
    )
    _git(repo, "add", view_rel)
    _stage_git_symlink(
        "custom_components/myhome/frontend/panel/merge_link.js",
        "el.innerHTML = raw; .js",
    )
    _git(repo, "commit", "-m", "Merge feat-merge with safe view resolution")
    safe_merge = _git(repo, "rev-parse", "HEAD").stdout.strip()
    safe_merge_res = audit_commits(
        repo,
        f"{master_before_merge}..{safe_merge}",
        allow_merge_commits=True,
        per_commit_ast=True,
    )
    assert safe_merge_res == [], [f.format_text() for f in safe_merge_res]

    _git(repo, "reset", "--hard", master_before_merge)
    _git(repo, "merge", "--no-commit", "feat-merge", check=False)
    _write(
        repo,
        view_rel,
        "import { buildBadge, setMarkup } from './helper.js';\n"
        "export function renderView(el, rawLabel) { setMarkup(el, rawLabel); }\n",
    )
    _git(repo, "add", view_rel)
    _git(repo, "commit", "-m", "Merge feat-merge with unsafe view resolution")
    evil_merge = _git(repo, "rev-parse", "HEAD").stdout.strip()
    evil_merge_res = audit_commits(
        repo,
        f"{master_before_merge}..{evil_merge}",
        allow_merge_commits=True,
        per_commit_ast=True,
    )
    assert any(
        f.rule == "FRENCK-STY-07" and f.path == view_rel and f.commit == evil_merge
        for f in evil_merge_res
    ), [f.format_text() for f in evil_merge_res]

    # 3. Deleting sibling helper.js while touching consumer view.js fails closed (parity with audit_tree)
    _git(repo, "reset", "--hard", master_before_merge)
    (repo / helper_rel).unlink()
    _write(
        repo,
        view_rel,
        "import { buildBadge } from './helper.js';\n"
        "export function renderView(el, label) { el.innerHTML = `<div>${buildBadge(label)}</div>`; }\n",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "Delete sibling helper while touching consumer view")
    del_commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    del_res = audit_commits(repo, f"{master_before_merge}..{del_commit}", per_commit_ast=True)
    assert any(
        f.rule == "FRENCK-STY-07" and f.path == view_rel and f.commit == del_commit
        for f in del_res
    ), [f.format_text() for f in del_res]
    # Remove synthetic dangling test symlinks before scanning working tree with audit_tree
    for dangling in ("custom_components/myhome/mod_link.py", "custom_components/myhome/frontend/panel/weird_link.js"):
        dangling_path = repo / dangling
        if dangling_path.is_symlink() or dangling_path.exists():
            dangling_path.unlink()
    assert any(f.rule == "FRENCK-STY-07" and f.path == view_rel for f in audit_tree(repo))


def test_baseline_ratchet_monotonic_lowering_and_regression_detection(tmp_path: Path) -> None:
    """--update-baseline lowers ceilings, drops zeroed entries, and never raises ceilings."""
    baseline_file = tmp_path / "frenck_baseline.json"
    initial = {
        "total": 6,
        "rules": {
            "FRENCK-STY-01": {"custom_components/myhome/a.py": 3},
            "FRENCK-STY-02": {"custom_components/myhome/b.py": 2},
            "FRENCK-LOG-02": {"custom_components/myhome/c.py": 1},
        },
    }
    baseline_file.write_text(json.dumps(initial), encoding="utf-8")

    current_findings = [
        # Dropped from 3 -> 1
        Finding("FRENCK-STY-01", "custom_components/myhome/a.py", 1, "m"),
        # Regressed from 2 -> 4 (must NOT raise ceiling above 2!)
        Finding("FRENCK-STY-02", "custom_components/myhome/b.py", 1, "m"),
        Finding("FRENCK-STY-02", "custom_components/myhome/b.py", 2, "m"),
        Finding("FRENCK-STY-02", "custom_components/myhome/b.py", 3, "m"),
        Finding("FRENCK-STY-02", "custom_components/myhome/b.py", 4, "m"),
        # FRENCK-LOG-02 dropped to 0 -> must be removed
        # Brand new unbaselined rule -> must NOT be added
        Finding("FRENCK-EXC-01", "custom_components/myhome/d.py", 1, "m"),
        # Advisory warning -> ignored in baseline
        Finding("FRENCK-EXC-02-EXTRA", "custom_components/myhome/d.py", 2, "w", severity="warning"),
    ]

    payload = save_baseline(baseline_file, current_findings, init=False)
    assert payload["total"] == 3
    assert payload["rules"] == {
        "FRENCK-STY-01": {"custom_components/myhome/a.py": 1},
        "FRENCK-STY-02": {"custom_components/myhome/b.py": 2},
    }

    reloaded = load_baseline(baseline_file)
    regressions, baselined = evaluate_baseline(current_findings, reloaded)
    assert len(baselined) == 3
    assert len(regressions) == 3  # 2 extra on STY-02 + 1 on unbaselined EXC-01

    # Also verify CLI --update-baseline ratchets a real mini repo monotonically
    repo = _init_repo(tmp_path, "ratchet_cli_repo")
    _write(
        repo,
        "custom_components/myhome/a.py",
        _CLEAN_HEADER + 'A = "BTicino S.p.A."\n',
    )
    cli_baseline = _write(
        repo,
        "scripts/frenck_baseline.json",
        json.dumps(
            {
                "total": 4,
                "rules": {
                    "FRENCK-STY-01": {"custom_components/myhome/a.py": 3},
                    "FRENCK-LOG-02": {"custom_components/myhome/removed.py": 1},
                },
            }
        ),
    )
    rc = main(["--repo-root", str(repo), "--update-baseline", "--no-ruff"])
    assert rc == 0
    updated = json.loads(cli_baseline.read_text(encoding="utf-8"))
    assert updated["total"] == 1
    assert updated["rules"] == {"FRENCK-STY-01": {"custom_components/myhome/a.py": 1}}


def test_cli_annotations_step_summary_auto_range_and_ruff_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify --no-annotations, --step-summary, --commits/--diff auto, and --require-ruff vs optional."""
    repo = _init_repo(tmp_path, "cli_repo")
    _write(repo, "custom_components/myhome/mod.py", _CLEAN_HEADER + 'VENDOR = "BTicino S.p.A."\n')
    c1 = _commit_all(repo, "Initial commit with single violation")

    # Single-commit repo without upstream: auto range gracefully resolves to None (no crash!)
    monkeypatch.delenv("PRE_COMMIT_FROM_REF", raising=False)
    monkeypatch.delenv("PRE_COMMIT_TO_REF", raising=False)
    assert resolve_auto_commit_range(repo) is None
    assert resolve_auto_diff_range(repo) is None

    # Second commit -> auto falls back to HEAD~1..HEAD and also honors PRE_COMMIT_FROM_REF/TO_REF
    _write(repo, "custom_components/myhome/mod.py", _CLEAN_HEADER + 'VENDOR = "BTicino"\n')
    c2 = _commit_all(repo, "Fix vendor string")
    assert resolve_auto_commit_range(repo) == f"{c1}..{c2}"
    assert resolve_auto_diff_range(repo) == f"{c1}...{c2}"

    # Feature branch off master without upstream resolves merge-base(master, HEAD)..HEAD
    _git(repo, "checkout", "-b", "feat/no-upstream")
    _write(repo, "custom_components/myhome/extra.py", _CLEAN_HEADER + 'OK = "BTicino"\n')
    c3 = _commit_all(repo, "Add clean helper on branch")
    assert resolve_auto_commit_range(repo) == f"{c2}..{c3}"
    assert main(["--repo-root", str(repo), "--commits", "auto", "--diff", "auto", "--no-ruff"]) == 0
    capsys.readouterr()

    # PRE_COMMIT_FROM_REF/TO_REF honored, all-zero FROM_REF ignored, all-zero TO_REF (branch delete) returns None
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", c1)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", c2)
    assert resolve_auto_commit_range(repo) == f"{c1}..{c2}"
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", "0" * 40)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", c3)
    assert resolve_auto_commit_range(repo) == f"{c2}..{c3}"
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", c2)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", "0" * 40)
    assert resolve_auto_commit_range(repo) is None
    assert resolve_auto_diff_range(repo) is None

    # Diverged force-push FROM_REF (not an ancestor of HEAD) falls back to merge-base(master, HEAD)..HEAD
    _git(repo, "checkout", "-b", "old-tip", c1)
    _write(repo, "old.txt", "diverged\n")
    diverged_sha = _commit_all(repo, "Commit on discarded pre-rebase branch")
    _git(repo, "checkout", "feat/no-upstream")
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", diverged_sha)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", c3)
    assert resolve_auto_commit_range(repo) == f"{c2}..{c3}"
    monkeypatch.delenv("PRE_COMMIT_FROM_REF")
    monkeypatch.delenv("PRE_COMMIT_TO_REF")

    # Hostile local git config (diff.noprefix / diff.mnemonicPrefix) must not blind --diff
    _git(repo, "config", "diff.noprefix", "true")
    _git(repo, "config", "diff.mnemonicPrefix", "true")
    hostile_added = compute_diff_added_lines(repo, f"{c2}...{c3}")
    assert 3 in hostile_added["custom_components/myhome/extra.py"]

    # Introduce an unbaselined regression so annotations & summary table are exercised
    _write(repo, "custom_components/myhome/bad.py", _CLEAN_HEADER + 'X = "BTicino S.p.A."\n')

    # 1) GITHUB_ACTIONS=true emits ::error annotations by default
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    summary_path = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    rc = main(["--repo-root", str(repo), "--tree", "--no-ruff", "--step-summary"])
    assert rc == 1
    out = capsys.readouterr().out
    assert "::error file=custom_components/myhome/bad.py" in out
    summary_text = summary_path.read_text(encoding="utf-8")
    assert "## @frenck Standards Audit — **FAIL**" in summary_text
    assert "| Baseline Regressions (Tier B) | 1 | FAIL |" in summary_text
    assert "FRENCK-STY-01" in summary_text

    # 2) --no-annotations suppresses ::error output even under GITHUB_ACTIONS=true
    rc2 = main(["--repo-root", str(repo), "--tree", "--no-ruff", "--no-annotations"])
    assert rc2 == 1
    out2 = capsys.readouterr().out
    assert "::error" not in out2

    # 3) --require-ruff fails when ruff is absent; default ruff-optional passes even with CI=true
    (repo / "custom_components/myhome/bad.py").unlink()
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(vfs.shutil, "which", lambda _name: None)

    def _missing_ruff(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="No module named ruff")

    monkeypatch.setattr(vfs.subprocess, "run", _missing_ruff)

    ok_opt, msg_opt = run_ruff_check(repo, require_ruff=False)
    assert ok_opt is True
    assert "skipped" in msg_opt.lower()
    assert main(["--repo-root", str(repo), "--tree", "--no-annotations"]) == 0
    capsys.readouterr()

    ok_req, msg_req = run_ruff_check(repo, require_ruff=True)
    assert ok_req is False
    assert "--require-ruff" in msg_req
    assert main(["--repo-root", str(repo), "--tree", "--require-ruff", "--no-annotations"]) == 1
    capsys.readouterr()

    # Verify format_step_summary_markdown works on passing result as well
    pass_res = vfs.FrenckAuditResult(ruff_passed=True, exit_code=0)
    md_pass = format_step_summary_markdown(pass_res, 0.42)
    assert "## @frenck Standards Audit — **PASS** (0.42s)" in md_pass
    assert "| Pinned Ruff | — | PASS |" in md_pass


# ---------------------------------------------------------------------------
# 7b. Regression Tests for PR #1084 Audit Findings (#1-#13 & NEW-1..NEW-4)
# ---------------------------------------------------------------------------


def test_reg_1_large_file_diff_tree_fast_and_gitattributes_fallback(tmp_path: Path) -> None:
    """#1: 1-line edit in a 50k-line file runs fast via diff-tree; `-diff` files fall back to `--text`."""
    repo = _init_repo(tmp_path, "large_blob")
    base_lines = [f'{{"idx": {i}, "frame": "*1*1*11##"}}' for i in range(50_000)]
    _write(repo, "big.json", "\n".join(base_lines) + "\n")
    _write(repo, ".gitattributes", "suppressed.txt -diff\n")
    _write(repo, "suppressed.txt", "clean line\n")
    base = _commit_all(repo, "Add large fixture and gitattributes")

    fake_pat = "ghp_" + "B" * 36
    base_lines[25_000] = f'{{"idx": 25000, "token": "{fake_pat}"}}'
    _write(repo, "big.json", "\n".join(base_lines) + "\n")
    _write(repo, "suppressed.txt", f"clean line\ntoken={fake_pat}\n")
    head = _commit_all(repo, "Edit midpoint of large file and suppressed file")

    findings = audit_commits(repo, f"{base}..{head}")
    cmt03 = _rules_for(findings, "FRENCK-CMT-03")
    paths = {f.path for f in cmt03}
    assert "big.json" in paths
    assert "suppressed.txt" in paths
    assert any(f.path == "big.json" and f.line == 25_001 for f in cmt03)


def test_reg_2_frenck_ignore_clean_under_ruff_0167(tmp_path: Path) -> None:
    """#2: `# frenck-ignore:` before `# noqa:` produces zero Ruff warnings/violations (incl. RUF100)."""
    ruff_prefix = vfs._resolve_ruff_cmd()
    if ruff_prefix is None:
        pytest.skip("ruff is not installed in this environment")
    sample = tmp_path / "sample.py"
    sample.write_text(
        '"""Sample module."""\n\n'
        "from __future__ import annotations\n\n"
        "import os  # frenck-ignore: FRENCK-STY-04  # noqa: F401 - intentional test\n"
        'VENDOR = "BTicino S.p.A."  # frenck-ignore: FRENCK-STY-01 - official SSDP string\n',
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            *ruff_prefix,
            "check",
            "--config",
            str(DEFAULT_REPO_ROOT / "pyproject.toml"),
            "--select",
            "F401,RUF100",
            str(sample),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, f"Ruff failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "Invalid" not in proc.stderr
    assert "warning:" not in proc.stderr.lower()


def test_reg_3_sync_merge_auto_range_octopus_and_no_self_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3: Sync merges pass pre-push without dragging master into auto ranges; octopus & master self-merges fail."""
    repo = _init_repo(tmp_path, "sync_merge_auto")
    _write(repo, "base.txt", "v0\n")
    m0 = _commit_all(repo, "Initial master baseline")

    # Feature branch C1 branched off M0
    _git(repo, "checkout", "-b", "feat", m0)
    _write(repo, "feat.py", _CLEAN_HEADER + "OK = 1\n")
    c1 = _commit_all(repo, "Add initial feature work")

    # Advance master with a commit whose subject would fail FRENCK-CMT-01 if dragged into feat's range
    _git(repo, "checkout", "master")
    _write(repo, "custom_components/myhome/master_only.py", _CLEAN_HEADER + 'X = "BTicino S.p.A."\n')
    _commit_all(repo, "wip")  # intentionally bad subject on master!
    _write(repo, "master_clean.txt", "m2\n")
    m2 = _commit_all(repo, "Finish master update")
    _git(repo, "update-ref", "refs/remotes/origin/master", m2)

    # Sync origin/master into feat -> C_sync(C1, M2)
    _git(repo, "checkout", "feat")
    _git(repo, "merge", "--no-ff", "refs/remotes/origin/master", "-m", "Merge origin/master into feat")
    c_sync = _git(repo, "rev-parse", "HEAD").stdout.strip()

    monkeypatch.setenv("PRE_COMMIT_FROM_REF", c1)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", c_sync)
    auto_commits = resolve_auto_commit_range(repo)
    auto_diff = resolve_auto_diff_range(repo)
    assert auto_commits is not None and f"^{m2}" in auto_commits
    assert auto_diff == f"{m2}...{c_sync}"

    # Must NOT reject C_sync and MUST NOT drag master's "wip" commit or master_only.py into audit!
    res = run_audit(
        repo,
        commit_range="auto",
        diff_range="auto",
        run_ruff=False,
    )
    assert res.commit_violations == []
    assert res.diff_violations == []
    assert res.exit_code == 0

    # New branch push (`FROM_REF == ZERO_OID`) pointing at master tip returns None (0 new commits)
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", "0" * 40)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", m2)
    assert resolve_auto_commit_range(repo) is None
    assert resolve_auto_diff_range(repo) is None

    # Non-HEAD PRE_COMMIT_TO_REF falls back to `<head_sha>~1`, not `HEAD~1`
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", "")
    monkeypatch.setenv("PRE_COMMIT_TO_REF", m2)
    assert resolve_auto_commit_range(repo) == f"{_git(repo, 'rev-parse', f'{m2}~1').stdout.strip()}..{m2}"
    monkeypatch.delenv("PRE_COMMIT_FROM_REF", raising=False)
    monkeypatch.delenv("PRE_COMMIT_TO_REF", raising=False)

    # 3-parent octopus merge MUST be rejected by FRENCK-CMT-02 even if parent[1] is master!
    _git(repo, "checkout", "-b", "side1", m0)
    _write(repo, "side1.txt", "s1\n")
    _commit_all(repo, "Add side branch work")
    _git(repo, "checkout", "feat")
    _git(repo, "merge", "--no-ff", "refs/remotes/origin/master", "side1", "-m", "Octopus merge")
    octo_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    octo_findings = _rules_for(audit_commits(repo, f"{c_sync}..{octo_sha}"), "FRENCK-CMT-02")
    assert len(octo_findings) == 1

    # Stray merge directly on master MUST NOT self-approve against local master ref!
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "side1", "-m", "Stray merge directly on master")
    stray_master = _git(repo, "rev-parse", "HEAD").stdout.strip()
    stray_findings = _rules_for(audit_commits(repo, f"{m2}..{stray_master}"), "FRENCK-CMT-02")
    assert len(stray_findings) == 1


def test_reg_4_js_xss_bypasses_lexing_and_1hop_helpers() -> None:
    """#4: Close all XSS bypasses, handle lexing/comments/equality, and resolve 1-hop helpers & wrappers."""
    # Every XSS bypass vector MUST trigger FRENCK-STY-07
    attacks = [
        "function f(userInput){ const payloadHtml = userInput; el.innerHTML = payloadHtml; }",
        'function f(userInput){ const payloadHtml = "<div>" + userInput + "</div>"; el.innerHTML = payloadHtml; }',
        'function f(items){ const listHtml = `<ul>${items.map(x => `<li>${x}</li>`).join("")}</ul>`; el.innerHTML = listHtml; }',
        'function f(a, b){ el.innerHTML = `<div>${this._escapeHtml(a) + b}</div>`; }',
        'function f(raw){ el.innerHTML = `<span>ok</span>` + raw; }',
        "function f(raw){ el.outerHTML = raw; }",
        'function f(raw){ el.insertAdjacentHTML("beforeend", `<div>${raw}</div>`); }',
        "function f(raw){ document.write(raw); }",
        "function f(raw){ document.writeln(`<b>${raw}</b>`); }",
        "function f(raw){ el.setHTMLUnsafe(raw); }",
        'function f(arr){ el.innerHTML = arr.join(""); }',
        'function f(raw){ const opts = [`<option>a</option>`]; opts.push(`<option>${raw}</option>`); el.innerHTML = opts.join(""); }',
        'function f(xs){ const opts = [`<option>a</option>`]; for (const x of xs) { opts.push(`<option>${x}</option>`); } el.innerHTML = opts.join(""); }',
        'class C { render(who) { const badgeClass = this._getWhoClass(who); this._el.innerHTML = `<span class="${badgeClass}">ok</span>`; } }',
        'class C { _getWhoClass(who) { return "who-" + who; } render(who) { const badgeClass = this._getWhoClass(who); this._el.innerHTML = `<span class="${badgeClass}">ok</span>`; } }',
        "export function uncalledWrapper(el, html){ el.innerHTML = html; }",
    ]
    for idx, js in enumerate(attacks):
        res = audit_js_source("custom_components/myhome/frontend/attack.js", js)
        assert _rules_for(res, "FRENCK-STY-07"), f"XSS attack #{idx} bypassed auditor: {js}"

    # Delegated cross-file wrapper (`morph`) catches unsafe caller and passes safe caller
    dom_mod = "export function morph(el, html) { el.innerHTML = html; }\nexport const escapeHtml = (v) => String(v).replace(/[&<>\"']/g, '');"
    bad_caller = 'import { morph } from "./panel-dom.js"; function f(raw) { morph(el, raw); }'
    good_caller = 'import { morph, escapeHtml as esc } from "./panel-dom.js"; function f(x) { morph(el, `<p>${esc(x)}</p>`); }'
    assert len(
        audit_js_source(
            "custom_components/myhome/frontend/panel/caller.js",
            bad_caller,
            sibling_sources={"panel-dom.js": dom_mod, "caller.js": bad_caller},
        )
    ) == 1
    assert (
        audit_js_source(
            "custom_components/myhome/frontend/panel/caller.js",
            good_caller,
            sibling_sources={"panel-dom.js": dom_mod, "caller.js": good_caller},
        )
        == []
    )
    assert (
        audit_js_source(
            "custom_components/myhome/frontend/panel/panel-dom.js",
            dom_mod,
            sibling_sources={"panel-dom.js": dom_mod, "caller.js": good_caller},
        )
        == []
    )

    # Lexer immunity: semicolons in CSS/entities, comments, strings, ===/!==, // frenck-ignore, safe optionsList
    safe_js = textwrap.dedent(
        """
        // el.innerHTML = raw;
        /* el.outerHTML = raw; */
        const doc = "el.innerHTML = raw;";
        const SETTINGS_URL = "/config/integrations/integration/myhome";
        class Panel {
          render(items, raw, flag) {
            if (this._el.innerHTML === raw || this._el.innerHTML !== raw) return;
            const t = (k) => escapeHtml(this._t(k));
            const disabled = flag ? "" : "disabled";
            const optionsList = [`<option value="all">All</option>`];
            for (const x of items) {
              const ex = this._escapeHtml(x);
              optionsList.push(`<option value="${ex}">${ex}</option>`);
            }
            const whoOptionsHtml = optionsList.join("\n");
            this._el.innerHTML = `
              <a href="${SETTINGS_URL}" style="color: red;" ${disabled}>&nbsp;${t("settings")}</a>
              <select aria-expanded="${flag === true}">${whoOptionsHtml}</select>
            `;
            this._legacy.innerHTML = raw; // frenck-ignore: FRENCK-STY-07 - upstream sanitized
          }
        }
        """
    )
    assert audit_js_source("custom_components/myhome/frontend/safe.js", safe_js) == []


def test_reg_5_parametrize_single_param_and_kwargs() -> None:
    """#5: Single-param parametrize with list values is valid (no PT007); multi-param & kwargs caught."""
    good = _audit_test(
        """
        import pytest

        @pytest.mark.parametrize("frames", [["*1*1*11##"], ["*1*0*11##"]])
        @pytest.mark.parametrize(("items",), [[1, 2], [3, 4]])
        @pytest.mark.parametrize("raw,", ["a", "b"])
        def test_ok(frames, items, raw):
            assert frames is not None
        """
    )
    assert _rules_for(good, "FRENCK-TST-04") == []

    bad = _audit_test(
        """
        import pytest

        @pytest.mark.parametrize(argnames="a,b", argvalues=[[1, 2]])
        @pytest.mark.parametrize(argnames=("x", "y"), argvalues=[[3, 4]])
        def test_bad(a, b, x, y):
            assert a != b
        """
    )
    tst04 = _rules_for(bad, "FRENCK-TST-04")
    # 1) PT006 on "a,b", 2) PT007 on [[1, 2]], 3) PT007 on [[3, 4]]
    assert len(tst04) == 3


def test_reg_6_jsonl_gz_filename_mac_dedupe_and_strings_json(tmp_path: Path) -> None:
    """#6: Tier A scans .jsonl.gz, deduplicates TRACE_FILENAME_MAC, and exempts strings.json from privacy_mod."""
    repo = _init_repo(tmp_path, "privacy_gz")
    _write(repo, "README.md", "Init\n")
    base = _commit_all(repo, "Initial repo commit")

    fake_lan = "192.168." + "1.99"
    fake_mac_hex = "000350" + "abcdef"
    fake_pat = "ghp_" + "C" * 36

    # 1. Gzipped bus trace with LAN IP + real MAC in filename
    gz_path = repo / f"tests/trace_{fake_mac_hex}_20260101_120000.jsonl.gz"
    gz_path.parent.mkdir(parents=True, exist_ok=True)
    gz_path.write_bytes(gzip.compress(f'{{"ip": "{fake_lan}"}}\n'.encode()))

    # 2. Corrupt .jsonl.gz trace
    bad_gz = repo / "tests/corrupt_trace.jsonl.gz"
    bad_gz.write_bytes(b"\x1f\x8bnot-valid-gzip-data\x00\x00")

    # 3. Multi-line uncompressed .jsonl with real MAC in filename (must emit 1 filename hit, not 5!)
    _write(
        repo,
        f"tests/bus_{fake_mac_hex}_20260101_120001.jsonl",
        '{"ok": 1}\n' * 5,
    )

    # 4. strings.json with example LAN IP (exempt from privacy_mod) vs leaked PAT (still caught!)
    _write(
        repo,
        "custom_components/myhome/strings.json",
        json.dumps({"help": f"Example IP {fake_lan}", "bad": fake_pat}) + "\n",
    )
    head = _commit_all(repo, "Add traces and strings fixture")

    cmt03 = _rules_for(audit_commits(repo, f"{base}..{head}"), "FRENCK-CMT-03")
    gz_hits = [f for f in cmt03 if f.path.endswith("120000.jsonl.gz")]
    assert any("LAN address" in f.message for f in gz_hits)
    assert any("non-synthetic MAC" in f.message for f in gz_hits)
    assert any(f.path == "tests/corrupt_trace.jsonl.gz" and "corrupt bus trace" in f.message for f in cmt03)
    jsonl_hits = [f for f in cmt03 if f.path.endswith("120001.jsonl")]
    assert len(jsonl_hits) == 1
    strings_hits = [f for f in cmt03 if f.path == "custom_components/myhome/strings.json"]
    assert len(strings_hits) == 1
    assert "GitHub classic PAT" in strings_hits[0].message


def test_reg_7_yaml_jinja_guarded_before_unguarded_and_comments() -> None:
    """#7: Exact raw-slice line numbers even when guarded filter, header comment, Jinja comment, or string precede unguarded filter."""
    bp = textwrap.dedent(
        """
        blueprint:
          name: Guarded before unguarded test
          domain: automation
        triggers: []
        actions:
          - variables:
              val: >- # header comment | int
                {% if true %}
                  {{ states('sensor.a') | int(default=1) == 0 }}
                  {# comment mentioning | int and | float #}
                  {{ '| int' }}
                  {{ states('sensor.b') | integer }}
                  {{ states('sensor.c') | int == 0 }}
                {% endif %}
              inline_same: "{{ states('sensor.x') | int(0) + states('sensor.y') | int }}"
              dq_str: "{{ \\"| int\\" }}"
              sq_str: '{{ ''| int'' }}'
        """
    ).lstrip()
    res = _rules_for(audit_blueprint_yaml("blueprints/automation/myhome/edge.yaml", bp), "FRENCK-TRN-05")
    # Line 13 is `{{ states('sensor.c') | int == 0 }}`, line 15 is `inline_same`
    assert [f.line for f in res] == [13, 15]


def test_reg_8_exc_02_mutated_branch_rebound_and_nonliteral_dicts() -> None:
    """#8: Mutated, branch-rebound, and non-literal-rebound placeholder dicts are skipped without FPs."""
    strings = {
        "exceptions": {
            "host_failed": {"message": "Host {host} failed: {reason}"},
        }
    }
    res = _audit_comp(
        "services.py",
        """
        def mutated_subscript() -> None:
            ph = {"host": "192.0.2.1"}
            ph["reason"] = "timeout"
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="host_failed",
                translation_placeholders=ph,
            )

        def mutated_update() -> None:
            ph = {"host": "192.0.2.1"}
            ph.update({"reason": "timeout"})
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="host_failed",
                translation_placeholders=ph,
            )

        def branch_rebound(flag: bool) -> None:
            if flag:
                ph = {"host": "192.0.2.1", "reason": "a"}
            else:
                ph = {"host": "192.0.2.2", "reason": "b"}
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="host_failed",
                translation_placeholders=ph,
            )

        def non_literal_rebind() -> None:
            ph = {"host": "192.0.2.1"}
            ph = {**ph, "reason": "timeout"}
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="host_failed",
                translation_placeholders=ph,
            )

        def aug_assign_merge() -> None:
            ph = {"host": "192.0.2.1"}
            ph |= {"reason": "timeout"}
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="host_failed",
                translation_placeholders=ph,
            )
        """,
        strings_data=strings,
    )
    assert len(_rules_for(res, "FRENCK-EXC-02")) == 5
    assert _rules_for(res, "FRENCK-EXC-02-EXTRA") == []


def test_reg_9_diff_parser_hijack_and_paths_with_spaces(tmp_path: Path) -> None:
    """#9: `++ /dev/null` and `++ b/fake` inside hunks cannot hijack unified or `--cc` diff parsers."""
    repo = _init_repo(tmp_path, "diff_hijack")
    _write(repo, "custom_components/myhome/mod.py", _CLEAN_HEADER + 'OK = "BTicino"\n')
    _write(repo, "shared.txt", "line1\nline2\n")
    _write(repo, "dir with spaces/note.txt", "a\n")
    base = _commit_all(repo, "Initial commit for diff parser hardening")

    fake_pat = "ghp_" + "D" * 36
    # Inject diff-header-like lines right before a real violation & secret
    _write(
        repo,
        "custom_components/myhome/mod.py",
        _CLEAN_HEADER
        + 'OK = "BTicino"\n'
        + 'H1 = """\n++ /dev/null\n++ b/fake.py\n@@ -1,0 +999,1 @@\n"""\n'
        + 'BAD = "BTicino S.p.A."\n'
        + f'# {fake_pat}\n',
    )
    _write(repo, "dir with spaces/note.txt", "a\nb\n")
    head = _commit_all(repo, "Add diff-header-like payload lines")

    added = compute_diff_added_lines(repo, f"{base}...{head}")
    assert 9 in added["custom_components/myhome/mod.py"]
    assert 999 not in added["custom_components/myhome/mod.py"]
    assert "fake.py" not in added
    assert 2 in added["dir with spaces/note.txt"]

    cmt_res = audit_commits(repo, f"{base}..{head}")
    assert any(
        f.rule == "FRENCK-CMT-03" and f.path == "custom_components/myhome/mod.py"
        for f in cmt_res
    )

    # Also test evil-merge `--cc` hijack resistance (`+ /dev/null` and `+ b/fake` -> `+++ /dev/null`, `+++ b/fake`)
    _git(repo, "checkout", "-b", "m-left", base)
    _write(repo, "shared.txt", "left\nline2\n")
    left_sha = _commit_all(repo, "Modify shared on left")
    _git(repo, "checkout", "-b", "m-right", base)
    _write(repo, "shared.txt", "right\nline2\n")
    _commit_all(repo, "Modify shared on right")
    _git(repo, "checkout", "m-left")
    _git(repo, "merge", "--no-commit", "m-right", check=False)
    _write(repo, "shared.txt", f"+ /dev/null\n+ b/fake.txt\nsecret={fake_pat}\nline2\n")
    _git(repo, "add", "shared.txt")
    _git(repo, "commit", "-m", "Resolve conflict with hijack lines")
    evil_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    evil_res = audit_commits(repo, f"{left_sha}..{evil_sha}", allow_merge_commits=True)
    assert any(f.rule == "FRENCK-CMT-03" and f.path == "shared.txt" for f in evil_res)


def test_reg_10_match_trystar_lambda_and_path_replace() -> None:
    """#10: Audit Match/TryStar, allow sync Lambda in executor, and distinguish str.replace / *profile."""
    bad = _audit_comp(
        "worker.py",
        """
        async def run(x: int, file_path: Path, dest: Path) -> None:
            match x:
                case 1 if open("guard.txt"):
                    _ = file_path.replace(dest)
                case _:
                    LOGGER.error("Match failure")
                    raise HomeAssistantError(translation_domain=DOMAIN, translation_key="k")
            try:
                pass
            except* Exception:
                pass
            try:
                _ = (lambda d=open("eager.txt"): d)()
            except* OSError:
                LOGGER.error("TryStar failure")
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="k")
        """,
    )
    assert len(_rules_for(bad, "FRENCK-STY-07")) == 3  # guard open, Path.replace(dest), eager lambda default
    assert len(_rules_for(bad, "FRENCK-STY-04")) == 1  # except* Exception (BLE001)
    assert len(_rules_for(bad, "FRENCK-LOG-03")) == 2  # Match + TryStar log-and-raise

    good = _audit_comp(
        "worker.py",
        """
        async def run(hass: HomeAssistant, file_path: str, cover_profile: object) -> None:
            _ = await hass.async_add_executor_job(lambda: Path(file_path).read_text())
            _ = file_path.replace("a", "b")
            _ = cover_profile.read_text()
        """,
    )
    assert _rules_for(good, "FRENCK-STY-07") == []


def test_reg_11_test_rules_with_inline_comments_and_multiline_calls() -> None:
    """#11: Inline comments & multiline parametrize/raises are never bypassed."""
    bad = _audit_test(
        """
        import pytest

        @pytest.mark.parametrize(
            # inline comment before argnames
            "a, b",
            [(1, 2)],
        )
        def test_comment_bypass(a, b):
            with pytest.raises(
                ValueError,  # match= in comment must not fool precheck
            ):
                raise ValueError("boom")
        """
    )
    assert len(_rules_for(bad, "FRENCK-TST-04")) == 2


def test_reg_12_cfg_05_nested_try_def_and_trystar() -> None:
    """#12 + Follow-up #1: CFG-05 ignores nested def & top-level except/else/finally, flags nested try except/else/finally inside outer try/except, deduplicates nested try, catches TryStar."""
    good = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_user(self) -> FlowResult:
                try:
                    def _nested_helper() -> FlowResult:
                        return self.async_show_form(step_id="user")
                    async def _nested_async_helper() -> FlowResult:
                        return self.async_create_entry(title="GW", data={})
                    await self._probe()
                except OSError:
                    return self.async_show_form(step_id="user")
                else:
                    return self.async_create_entry(title="GW", data={})

            async def async_step_finally(self) -> FlowResult:
                try:
                    return self.async_create_entry(title="GW", data={})
                finally:
                    self._cleanup()
        """,
    )
    assert _rules_for(good, "FRENCK-CFG-05") == []

    bad = _audit_comp(
        "config_flow.py",
        """
        class MyFlow(ConfigFlow):
            async def async_step_nested(self) -> FlowResult:
                try:
                    try:
                        return self.async_create_entry(title="GW", data={})
                    except ValueError:
                        return self.async_show_form(step_id="nested")
                    else:
                        return self.async_create_entry(title="GW", data={})
                    finally:
                        return self.async_show_menu(step_id="nested", menu_options=[])
                except OSError:
                    pass
                return self.async_show_form(step_id="nested")

            async def async_step_trystar(self) -> FlowResult:
                try:
                    return self.async_create_entry(title="GW", data={})
                except* OSError:
                    return self.async_show_form(step_id="trystar")
        """,
    )
    cfg05 = _rules_for(bad, "FRENCK-CFG-05")
    # 1 for inner try body (not 2!), 3 for inner except/else/finally inside outer try/except, + 1 for TryStar
    assert len(cfg05) == 5
    assert len({f.line for f in cfg05}) == 5


def test_reg_13_quality_scale_workflow_hardening(tmp_path: Path) -> None:
    """#13: quality-scale.yml gates --allow-merge-commits on PR_HEAD_REPO, drops fix/*/feat/*, and executes nearest-ancestor push fallback."""
    wf_text = (DEFAULT_REPO_ROOT / ".github/workflows/quality-scale.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(wf_text)
    push_branches = wf[True]["push"]["branches"] if True in wf else wf["on"]["push"]["branches"]
    assert "fix/*" not in push_branches
    assert "feat/*" not in push_branches
    assert {"main", "master", "v2-*", "release/*", "chore/release-*"} <= set(push_branches)
    assert "PR_HEAD_REPO: ${{ github.event.pull_request.head.repo.full_name }}" in wf_text
    assert 'if [ -n "${PR_HEAD_REPO:-}" ] && [ "${PR_HEAD_REPO}" = "${REPO_FULL_NAME:-}" ]; then' in wf_text
    assert "git for-each-ref --format='%(refname)'" in wf_text

    # Deep-verify the actual bash `run:` script from quality-scale.yml in an isolated git repo
    bash_bin = shutil.which("bash")
    assert bash_bin is not None
    steps = wf["jobs"]["quality-scale"]["steps"]
    frenck_step = next(s for s in steps if "@frenck Standards" in str(s.get("name", "")))
    raw_script = str(frenck_step["run"])
    assert 'python scripts/verify_frenck_standards.py "${EXTRA_ARGS[@]}"' in raw_script
    instrumented = raw_script.replace(
        'python scripts/verify_frenck_standards.py "${EXTRA_ARGS[@]}"',
        'printf "%s\\n" "${EXTRA_ARGS[@]}" > "${CAPTURED_ARGS_FILE}"',
    )

    repo = _init_repo(tmp_path, "wf_bash")
    _write(repo, "base.txt", "m0\n")
    m0 = _commit_all(repo, "Base master commit")
    _git(repo, "update-ref", "refs/remotes/origin/master", m0)

    # Create release-2.1.0 with 3 commits ahead of master
    _git(repo, "checkout", "-b", "chore/release-2.1.0", m0)
    for idx in range(3):
        _write(repo, f"rel_{idx}.txt", f"r{idx}\n")
        rel210 = _commit_all(repo, f"Release 2.1.0 commit {idx}")
    _git(repo, "update-ref", "refs/remotes/origin/chore/release-2.1.0", rel210)

    # Branch chore/release-2.2.0 off release-2.1.0 with 1 new commit
    _git(repo, "checkout", "-b", "chore/release-2.2.0", rel210)
    _write(repo, "rel220.txt", "new\n")
    rel220 = _commit_all(repo, "Start release 2.2.0")
    _git(repo, "update-ref", "refs/remotes/origin/chore/release-2.2.0", rel220)

    def _run_wf(env_overrides: dict[str, str]) -> list[str]:
        out_file = tmp_path / "captured_args.txt"
        out_file.unlink(missing_ok=True)
        env = os.environ.copy()
        env.update(env_overrides)
        env["CAPTURED_ARGS_FILE"] = str(out_file)
        proc = subprocess.run(
            [bash_bin, "-c", instrumented],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert proc.returncode == 0, f"Workflow script failed: {proc.stderr}"
        return out_file.read_text(encoding="utf-8").splitlines()

    # Case 1: External fork PR named release/2.1.0 MUST NOT receive --allow-merge-commits
    fork_args = _run_wf(
        {
            "EVENT_NAME": "pull_request",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REPO": "attacker/MyHOME",
            "PR_HEAD_REF": "release/2.1.0",
            "PR_BASE_SHA": m0,
            "PR_HEAD_SHA": rel210,
        }
    )
    assert "--allow-merge-commits" not in fork_args
    assert f"{m0}..{rel210}" in fork_args

    # Case 2: Same-repo PR named chore/release-2.1.0 MUST receive --allow-merge-commits
    same_repo_args = _run_wf(
        {
            "EVENT_NAME": "pull_request",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REPO": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REF": "chore/release-2.1.0",
            "PR_BASE_SHA": m0,
            "PR_HEAD_SHA": rel210,
        }
    )
    assert "--allow-merge-commits" in same_repo_args

    # Case 3: First push (`BEFORE=0000...`) of chore/release-2.2.0 picks nearest ancestor rel210, NOT m0!
    push_args = _run_wf(
        {
            "EVENT_NAME": "push",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PUSH_BEFORE_SHA": "0" * 40,
            "PUSH_AFTER_SHA": rel220,
            "PUSH_REF_NAME": "chore/release-2.2.0",
        }
    )
    assert "--allow-merge-commits" in push_args
    assert f"{rel210}..{rel220}" in push_args
    assert f"{rel210}...{rel220}" in push_args
    assert f"{m0}..{rel220}" not in push_args


def test_reg_new_1_to_4_strenum_optional_comp_dt_util_self_hass_md_and_dedupe() -> None:
    """NEW-1..NEW-4: StrEnum allowed with ==, optional comp guard exempt from PLC0415, datetime.now(UTC), self.hass._, markdown & dedupe."""
    # NEW-1: StrEnum == / != allowed; non-StrEnum ConfigEntryState == flagged
    strenum_res = _audit_comp(
        "climate.py",
        """
        def check(mode: str, platform: str, state: ConfigEntryState) -> bool:
            ok = mode == HVACMode.HEAT and platform != Platform.LIGHT
            return ok and state == ConfigEntryState.LOADED
        """,
    )
    sty05 = _rules_for(strenum_res, "FRENCK-STY-05")
    assert len(sty05) == 1
    assert "ConfigEntryState.LOADED" in sty05[0].message

    # NEW-2: Guarded optional component imports exempt from PLC0415; inverted/mismatched guards caught
    good_opt = _audit_comp(
        "panel.py",
        """
        from homeassistant.components import frontend

        async def setup(hass: HomeAssistant) -> None:
            if "frontend" not in hass.config.components:
                return
            if "ffmpeg" in hass.config.components:
                from homeassistant.components.ffmpeg import async_get_image
                _ = async_get_image
            if "tts" not in hass.config.components:
                return
            from homeassistant.components.tts import async_get_media_source_audio
            _ = async_get_media_source_audio
            try:
                from homeassistant.components.ffmpeg import get_ffmpeg_manager
                _ = get_ffmpeg_manager
            except ModuleNotFoundError:
                pass
        """,
    )
    assert _rules_for(good_opt, "FRENCK-STY-04") == []

    bad_opt = _audit_comp(
        "panel.py",
        """
        from homeassistant.components import frontend

        async def setup(hass: HomeAssistant) -> None:
            if "ffmpeg" not in hass.config.components:
                from homeassistant.components.ffmpeg import async_get_image
                _ = async_get_image
            if "tts" in hass.config.components:
                from homeassistant.components.ffmpeg import get_ffmpeg_manager
                import json
                _ = (get_ffmpeg_manager, json)
        """,
    )
    sty04_bad = _rules_for(bad_opt, "FRENCK-STY-04")
    # 1) unguarded top-level frontend, 2+3) inverted ffmpeg (unguarded + PLC0415),
    # 4+5) mismatched tts->ffmpeg (unguarded + PLC0415), 6) unrelated `import json` (PLC0415)
    assert len(sty04_bad) == 6

    # NEW-3: datetime.now(UTC) advises dt_util.utcnow(); datetime.now() advises dt_util.now()
    dt_res = _audit_comp(
        "sensor.py",
        """
        def stamps() -> tuple[object, object, object]:
            return (datetime.now(UTC), datetime.now(timezone.utc), datetime.now())
        """,
    )
    dt_msgs = [f.message for f in _rules_for(dt_res, "FRENCK-STY-05")]
    assert dt_msgs.count("Use dt_util.utcnow() instead of datetime.now(UTC)") == 2
    assert dt_msgs.count("Use dt_util.now() instead of datetime.now()") == 1

    # NEW-4a: self.hass._private caught
    priv_res = _audit_comp(
        "gateway.py",
        """
        class Box:
            def peek(self) -> object:
                return self.hass._internal_cache
        """,
    )
    assert len(_rules_for(priv_res, "FRENCK-STY-07")) == 1

    # NEW-4b: format_step_summary_markdown collapses newlines & safely fences backticks
    noisy = Finding(
        rule="FRENCK-STY-05",
        path="custom_components/myhome/a.py",
        line=10,
        message="Line one\nUse `dt_util.utcnow()`",
    )
    md = format_step_summary_markdown(
        vfs.FrenckAuditResult(baseline_regressions=[noisy, noisy], exit_code=1), 0.1
    )
    bullet_lines = [ln for ln in md.splitlines() if ln.startswith("- ")]
    assert len(bullet_lines) == 1  # deduplicated
    assert "\n" not in bullet_lines[0]
    assert bullet_lines[0].startswith("- ``") and bullet_lines[0].endswith(" ``")


def test_reg_review_pass_comment_yaml_exc_merge_ast_and_dedupe(tmp_path: Path) -> None:
    """Hardening regressions for #2, #7, #8, #9, #10, NEW-2, and NEW-4d."""
    # #2: Python triple-quoted strings, bounded JS /* ... */, and JS private fields
    assert is_noqa_suppressed(["x = '''foo ' bar'''  # frenck-ignore: FRENCK-STY-01"], 1, "FRENCK-STY-01") is True
    assert is_noqa_suppressed(["x = '''foo ' # frenck-ignore: FRENCK-STY-01'''"], 1, "FRENCK-STY-01") is False
    assert (
        is_noqa_suppressed(
            ["/* note */ const s = '// frenck-ignore: FRENCK-CMT-03'; const t = 'ghp_abc';"],
            1,
            "FRENCK-CMT-03",
            allow_js_comment=True,
        )
        is False
    )
    assert (
        is_noqa_suppressed(
            ["this.#noqa = '" + "ghp_" + "1234567890" * 3 + "123456';"],
            1,
            "FRENCK-CMT-03",
            allow_js_comment=True,
        )
        is False
    )
    assert (
        is_noqa_suppressed(
            ["/* note */ el.innerHTML = raw; // frenck-ignore: FRENCK-STY-07"],
            1,
            "FRENCK-STY-07",
            allow_js_comment=True,
        )
        is True
    )

    # #7: YAML single-quoted and double-quoted escaped quotes inside Jinja strings
    bp_escaped = textwrap.dedent(
        r"""
        blueprint:
          name: Escaped quote jinja test
          domain: automation
        triggers: []
        actions:
          - variables:
              sq: '{{ a | default(''it\''s | int'') }}'
              dq: "{{ a | default(\"it\\\"s | int\") }}"
        """
    ).lstrip()
    assert _rules_for(audit_blueprint_yaml("blueprints/automation/myhome/esc.yaml", bp_escaped), "FRENCK-TRN-05") == []

    # #8: Parameter conditionally defaulted to `{}` must not be treated as unconditional empty dict
    strings = {"exceptions": {"busy": {"message": "Busy: {name}"}}}
    res_param = _audit_comp(
        "services.py",
        """
        def _raise_err(ph: dict[str, str] | None = None) -> None:
            if ph is None:
                ph = {}
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="busy",
                translation_placeholders=ph,
            )
        """,
        strings_data=strings,
    )
    assert len(_rules_for(res_param, "FRENCK-EXC-02")) == 1

    # #10: Eager default args & decorators on nested def/class inside async def
    res_nested_def = _audit_comp(
        "worker.py",
        """
        async def run() -> object:
            def inner(data: str = open("x.txt").read()) -> str:
                return data
            return inner
        """,
    )
    assert len(_rules_for(res_nested_def, "FRENCK-STY-07")) == 1

    # NEW-2: TYPE_CHECKING guard must not populate runtime module_guarded_components;
    # early-return negative guard with an `else:` branch still guards subsequent statements.
    res_tc_leak = _audit_comp(
        "panel.py",
        """
        from typing import TYPE_CHECKING
        from homeassistant.components import frontend

        if TYPE_CHECKING:
            if "frontend" in hass.config.components:
                pass
        """,
    )
    assert len(_rules_for(res_tc_leak, "FRENCK-STY-04")) == 1

    res_early_else = _audit_comp(
        "panel.py",
        """
        async def setup(hass: HomeAssistant) -> object:
            if "frontend" not in hass.config.components:
                return None
            else:
                pass
            from homeassistant.components import frontend
            return frontend
        """,
    )
    assert _rules_for(res_early_else, "FRENCK-STY-04") == []

    # NEW-4d: Direct evaluate_baseline / save_baseline deduplicate identical findings
    dup = Finding(rule="FRENCK-STY-01", path="custom_components/myhome/a.py", line=1, message="dup")
    regs, baselined = vfs.evaluate_baseline([dup, dup], {"FRENCK-STY-01": {"custom_components/myhome/a.py": 1}})
    assert regs == [] and len(baselined) == 1
    bfile = tmp_path / "b.json"
    saved = vfs.save_baseline(bfile, [dup, dup], init=True)
    assert saved["total"] == 1

    # #9: Evil merge touching a `.gitattributes -diff` file still catches leaked secrets
    repo = _init_repo(tmp_path, "evil_nodiff")
    _write(repo, ".gitattributes", "*.nodiff -diff\n")
    _write(repo, "secret.nodiff", "clean\n")
    c0 = _commit_all(repo, "Initial commit with nodiff attr")
    _git(repo, "checkout", "-b", "branch_a", c0)
    _write(repo, "secret.nodiff", "branch_a\n")
    _commit_all(repo, "Edit nodiff on branch a")
    _git(repo, "checkout", "-b", "branch_b", c0)
    _write(repo, "secret.nodiff", "branch_b\n")
    _commit_all(repo, "Edit nodiff on branch b")
    _git(repo, "merge", "--no-commit", "branch_a", check=False)
    fake_pat = "ghp_" + "E" * 36
    _write(repo, "secret.nodiff", f"merged\ntoken={fake_pat}\n")
    _git(repo, "add", "secret.nodiff")
    _git(repo, "commit", "-m", "Merge branch_a into branch_b")
    c_evil = _git(repo, "rev-parse", "HEAD").stdout.strip()
    evil_hits = _rules_for(audit_commits(repo, f"{c0}..{c_evil}", allow_merge_commits=True), "FRENCK-CMT-03")
    assert any(f.path == "secret.nodiff" for f in evil_hits)


def test_reg_review_pass_js_xss_hardening() -> None:
    """Hardening regressions for #4 JS XSS analyzer (operators, mutations, shadowing, wrappers, re-exports)."""
    must_catch = [
        # Comma operator & assignment precedence bypasses
        "el.innerHTML = (1 === 1, rawUserInput);",
        "el.innerHTML = (!x, rawUserInput);",
        "el.innerHTML = (1 - 1, rawUserInput);",
        "el.innerHTML = (void 0, rawUserInput);",
        "el.innerHTML = (raw += a === b);",
        "el.innerHTML = (raw += 1 - 1);",
        "function f(raw) { raw += 'ok'; el.innerHTML = raw; }",
        # Arrow `=>` vs `>` and `.in`/`.instanceof` operator collisions
        "el.innerHTML = (a, b) => rawUserInput;",
        "el.innerHTML = esc(x).replace(/a/g, (m) => rawUserInput);",
        "el.innerHTML = obj.in;",
        "el.innerHTML = obj.instanceof;",
        # Mutable objects & reassigned arrays
        "const M = { a: 'ok' }; M[k] = rawUserInput; el.innerHTML = M[k];",
        "const M = { a: 'ok' }; M.a = rawUserInput; el.innerHTML = M[k];",
        "const M = { a: 'ok' }; Object.assign(M, untrusted); el.innerHTML = M[k];",
        "let M = { a: 'ok' }; M = untrusted; el.innerHTML = M[k];",
        "let arr = ['ok']; arr = untrusted; el.innerHTML = arr.join('');",
        # Mutations inside nested arrow callbacks
        "const parts = ['ok']; items.forEach((x) => { parts.push(x); }); el.innerHTML = parts.join('');",
        "const parts = ['ok']; items.forEach((x) => parts.push(x)); el.innerHTML = parts.join('');",
        "let html = 'ok'; items.forEach((x) => { html += x; }); el.innerHTML = html;",
        # Map callback defaults & destructured defaults
        "el.innerHTML = [['ok']].map(([a = rawUserInput]) => rawUserInput).join('');",
        "const r = (x = '') => x; el.innerHTML = items.map(r).join('');",
        # Incomplete `.replace` sanitizers & comment-hidden regexes
        "el.innerHTML = rawUserInput.replace(/[&<>\"']/, '');",
        "el.innerHTML = rawUserInput.replace(/[<>]/g, '');",
        "function f(x) { /* /[&<>\"']/g */ return x; } el.innerHTML = f(rawUserInput);",
        # Fake `fill()` & comment-hijacked import
        "const fill = (a, b) => rawUserInput; el.innerHTML = fill('ok', { k: 'v' });",
        "// import { escapeHtml as evil } from './dom.js'\nel.innerHTML = evil(rawUserInput);",
        # Sink wrapper scoping (2nd sink in wrapper, uncalled public/private methods)
        "class C { _render(html) { this.a.innerHTML = html; this.b.innerHTML = rawUserInput; } f() { this._render('ok'); } }",
        "class C { render(html) { this.a.innerHTML = html; } }",
        "class C { _render(html) { this.a.innerHTML = html; } }",
        # Non-literal & spread calls to destructured-param methods
        "class C { _open({ subtitleHtml = '' }) { this.el.innerHTML = subtitleHtml; } f(u) { this._open({ subtitleHtml: 'ok' }); this._open(u); } }",
        "class C { _open({ subtitleHtml = '' }) { this.el.innerHTML = subtitleHtml; } f(u) { this._open({ ...u }); } }",
        # Regex after `if (...)` control parens
        "if (ok) /\"/.test(y); el.innerHTML = rawUserInput;",
        # Lexical parameter shadowing & multiple classes with same method name
        "const x = 'safe'; const pair = (x) => [x, 'ok']; const [a, b] = pair(rawUserInput); el.innerHTML = a;",
        "const x = 'safe'; function bad(x) { el.innerHTML = x; }",
        "const x = 'safe'; const r = (x) => `<b>${x}</b>`; el.innerHTML = r(rawUserInput);",
        "function f() { return 'ok'; } function bad(f) { el.innerHTML = f(); }",
        "class A { _h() { return rawUserInput; } f() { this.el.innerHTML = this._h(); } } class B { _h() { return 'ok'; } }",
    ]
    for idx, js in enumerate(must_catch):
        res = audit_js_source("custom_components/myhome/frontend/hardening.js", js)
        assert _rules_for(res, "FRENCK-STY-07"), f"Hardening vector #{idx} bypassed auditor: {js}"

    # Safe counterparts must pass with 0 FPs
    must_pass = [
        "el.innerHTML = escapeHtml(a), x = 1;",
        "el.innerHTML = 1e+9;",
        "el.innerHTML = esc(x).replace(/a/g, (m) => `<b>${m}</b>`);",
        "el.innerHTML = raw.replace(/[&<>\"']/g, '');",
        "function fill(text, vals) { return String(text).replace(/\\{(\\w+)\\}/g, (m, k) => vals[k] == null ? m : String(vals[k])); } el.innerHTML = fill('hi {a}', { a: esc(x) });",
        "const x = 'safe'; const pair = (x) => [x, 'ok']; const [a, b] = pair(rawUserInput); el.innerHTML = b;",
    ]
    for idx, js in enumerate(must_pass):
        res = audit_js_source("custom_components/myhome/frontend/hardening_safe.js", js)
        assert res == [], f"Safe JS vector #{idx} produced FP: {res}"

    # Cross-file imported array (uninitialized & reassigned), re-exported wrapper, and 2nd sink in exported wrapper
    assert len(
        audit_js_source(
            "custom_components/myhome/frontend/a.js",
            "import { ARR } from './b.js'; el.innerHTML = ARR.join('');",
            sibling_sources={"b.js": "export let ARR;"},
        )
    ) == 1
    assert len(
        audit_js_source(
            "custom_components/myhome/frontend/a.js",
            "import { ARR } from './b.js'; el.innerHTML = ARR.join('');",
            sibling_sources={"b.js": "export let ARR = ['ok']; ARR = untrusted;"},
        )
    ) == 1
    sibs_re = {
        "morph.js": "export function morph(el, html) { el.innerHTML = html; }",
        "barrel.js": "export { morph as patchDom } from './morph.js';",
        "app.js": "import { patchDom } from './barrel.js'; function f(raw) { patchDom(el, raw); }",
    }
    assert len(audit_js_source("custom_components/myhome/frontend/app.js", sibs_re["app.js"], sibling_sources=sibs_re)) == 1
    assert audit_js_source("custom_components/myhome/frontend/morph.js", sibs_re["morph.js"], sibling_sources=sibs_re) == []
    sibs_2nd = {
        "morph.js": "export function morph(el, html) { el.innerHTML = html; other.innerHTML = rawXSS; }",
        "app.js": "import { morph } from './morph.js'; morph(el, 'ok');",
    }
    assert len(audit_js_source("custom_components/myhome/frontend/morph.js", sibs_2nd["morph.js"], sibling_sources=sibs_2nd)) == 1


def test_reg_r2_js_cache_immutability_and_determinism() -> None:
    """Round-2 Blocking #2: Cached `_JsFileModel.top_scope` is immutable and class mutations are deterministic."""
    vfs._JS_MODEL_CACHE.clear()
    same_file_js = textwrap.dedent(
        """
        let banner = "ok";
        class Card {
          render(el) {
            el.innerHTML = banner;
          }
          corrupt(el2, userInput) {
            banner = userInput;
            el2.innerHTML = "";
          }
        }
        """
    )
    first = audit_js_source("custom_components/myhome/frontend/card.js", same_file_js)
    second = audit_js_source("custom_components/myhome/frontend/card.js", same_file_js)
    assert len(_rules_for(first, "FRENCK-STY-07")) == 1
    assert first == second

    # Mutator method without any sink of its own must still taint module-level binding
    vfs._JS_MODEL_CACHE.clear()
    no_sink_mutator_js = textwrap.dedent(
        """
        let banner = "ok";
        class Card {
          render(el) {
            el.innerHTML = banner;
          }
          corrupt(userInput) {
            banner = userInput;
          }
        }
        """
    )
    assert len(_rules_for(audit_js_source("custom_components/myhome/frontend/card2.js", no_sink_mutator_js), "FRENCK-STY-07")) == 1

    # Cross-file order independence
    helper_js = textwrap.dedent(
        """
        let shared = "ok";
        class Helper {
          corrupt(el, userInput) {
            shared = userInput;
            el.innerHTML = "";
          }
        }
        export function getShared() {
          return shared;
        }
        """
    )
    view_js = 'import { getShared } from "./helper_r2.js";\nfunction show(el) { el.innerHTML = getShared(); }\n'
    sibs = {"helper_r2.js": helper_js, "view_r2.js": view_js}
    vfs._JS_MODEL_CACHE.clear()
    view_first = audit_js_source("custom_components/myhome/frontend/view_r2.js", view_js, sibling_sources=sibs)
    vfs._JS_MODEL_CACHE.clear()
    audit_js_source("custom_components/myhome/frontend/helper_r2.js", helper_js, sibling_sources=sibs)
    view_second = audit_js_source("custom_components/myhome/frontend/view_r2.js", view_js, sibling_sources=sibs)
    assert len(_rules_for(view_first, "FRENCK-STY-07")) == 1
    assert view_first == view_second


def test_reg_r2_js_recursion_guards_and_memoization() -> None:
    """Round-2 Blocking #3: Cyclic JS expressions never hit RecursionError and DAGs scale linearly."""
    cyclic_must_catch = [
        "function rec() { return [rec()[0]]; }\nfunction f(el) { el.innerHTML = rec()[0]; }",
        'function a(x) { return x.replace(/[&<>"\']/g, a(x)); }\nfunction f(el, raw) { el.innerHTML = a(raw); }',
        "const T = { a: { x: T[0].x } };\nfunction f(el) { el.innerHTML = T[0].x; }",
        "function f(c, el, raw) { el.innerHTML = " + ("c ? 'a' : " * 1000) + "raw; }",
        # Parameter shadowing leak in `localFn(raw)[0]` must also stay fail-closed
        'const x = "safe"; const id = (x) => [x]; function f(el, raw) { el.innerHTML = id(raw)[0]; }',
    ]
    for idx, js in enumerate(cyclic_must_catch):
        vfs._JS_MODEL_CACHE.clear()
        res = audit_js_source(f"custom_components/myhome/frontend/rec_{idx}.js", js)
        assert _rules_for(res, "FRENCK-STY-07"), f"Cyclic vector #{idx} missed or failed: {js[:80]}"

    # 1,000 chained safe ternaries must pass without RecursionError
    safe_ternaries = "function f(c, el) { el.innerHTML = " + ("c ? 'a' : " * 1000) + "'a'; }"
    vfs._JS_MODEL_CACHE.clear()
    assert audit_js_source("custom_components/myhome/frontend/tern_safe.js", safe_ternaries) == []

    # Exponential DAG `v0..v24` (2^24 paths without memoization) must finish in well under 1s
    dag_lines = ['const v0 = "ok";']
    for k in range(1, 25):
        dag_lines.append(f"const v{k} = v{k - 1} + v{k - 1};")
    dag_lines.append("function f(el) { el.innerHTML = v24; }")
    vfs._JS_MODEL_CACHE.clear()
    t0 = time.perf_counter()
    dag_res = audit_js_source("custom_components/myhome/frontend/dag24.js", "\n".join(dag_lines))
    elapsed = time.perf_counter() - t0
    assert dag_res == []
    assert elapsed < 1.0, f"Memoization regression: v0..v24 took {elapsed:.3f}s"


def test_reg_r2_js_lexer_escapers_delegation_params_and_idiomatic_safe() -> None:
    """Round-2 Blocking #7: Close lexer, escaper, delegation, param-binding, and sink gaps without safe-JS FPs."""
    must_catch = [
        # 7a. Regex/lexer bypasses
        "function f(el, rawUserInput) { el.innerHTML = /(.+)/.exec(rawUserInput)[1]; }",
        'function f(a, b, el, raw) { const x = a++ / b; el.innerHTML = raw; const y = "a / b"; }',
        'function f(ok, s, el, raw) { if (ok) { init(); } /"/.test(s); el.innerHTML = raw; const z = \'"\'; }',
        # 7b. Escaper & `.replace()`/`.map()` bypasses
        'const badEsc = (s) => String(s).replace(/[&<>"\']/gy, ""); function f(el, raw) { el.innerHTML = badEsc(raw); }',
        'function f(el, raw) { el.innerHTML = raw.replace(/[&<>"\']/gy, ""); }',
        'function f(el, raw) { el.innerHTML = raw.replace(/[&<>"\']/g, "$&"); }',
        'const badEsc = (s) => String(s).replace(/[&<>"\']/g, "$`"); function f(el, raw) { el.innerHTML = badEsc(raw); }',
        'function badEsc(s) { return s + "".replace(/[&<>"\']/g, ""); } function f(el, raw) { el.innerHTML = badEsc(raw); }',
        'function f(el, untrustedArray) { el.innerHTML = (untrustedArray || [].map(escapeHtml)).join(""); }',
        'function f(el, untrustedArray) { el.innerHTML = (untrustedArray ?? [].map(escapeHtml)).join(""); }',
        'const escapeHtml = (s) => s; function f(el, raw) { el.innerHTML = escapeHtml(raw); }',
        'class C { _escapeHtml(s) { return s; } f(el, raw) { el.innerHTML = this._escapeHtml(raw); } }',
        # 7c. Destructured param shift, renamed keys, spread/duplicate keys, non-`this.` calls, missed sinks
        'function f({ a, c }, b = "safe") { return b; } function g(el, raw) { el.innerHTML = f({ a: 1, c: 2 }, raw); }',
        'function f({ subtitle: html = "" }) { return html; } function g(el, raw) { el.innerHTML = f({ subtitle: raw }); }',
        'class P { _open({ subtitle: sub = "" }) { this.el.innerHTML = `<p>${sub}</p>`; } run(raw) { this._open({ subtitle: raw }); } }',
        'class P { _open({ subtitleHtml = "" }) { this.el.innerHTML = subtitleHtml; } run(u) { this._open({ subtitleHtml: "<p>ok</p>", ...u }); } }',
        'class P { _open({ subtitleHtml = "" }) { this.el.innerHTML = subtitleHtml; } run(raw) { this._open({ subtitleHtml: "<p>ok</p>", subtitleHtml: raw }); } }',
        'function r({ subtitleHtml = "" }) { return subtitleHtml; } function f(el, u) { el.innerHTML = r({ subtitleHtml: "<p>ok</p>", ...u }); }',
        'class W { render({ html = "" }) { this.el.innerHTML = html; } ok() { this.render({ html: "<p>ok</p>" }); } } function run(w, raw) { w.render({ html: raw }); }',
        "function f(el, raw) { el.innerHTML ||= raw; }",
        "function f(el, raw) { el.innerHTML ??= raw; }",
        "function f(el, raw) { el.innerHTML &&= raw; }",
        "function f(el, raw) { el.outerHTML ||= raw; }",
        'function f(el, raw) { el.insertAdjacentHTML?.("beforeend", raw); }',
        "function f(el, raw) { el.setHTMLUnsafe?.(raw); }",
        "function f(raw) { document.write?.(raw); }",
    ]
    for idx, js in enumerate(must_catch):
        vfs._JS_MODEL_CACHE.clear()
        res = audit_js_source(f"custom_components/myhome/frontend/b7_{idx}.js", js)
        assert _rules_for(res, "FRENCK-STY-07"), f"Round-2 #7 vector #{idx} bypassed auditor: {js}"

    # 7c. Exported sink wrapper called locally and via namespace import + destructured leading param
    morph_src = (
        "export function morph(container, html) { container.innerHTML = html; }\n"
        "export function badLocal(el, raw) { morph(el, raw); }\n"
    )
    consumer_named = 'import { morph } from "./morph.js"; export function ok(el) { morph(el, "<p>ok</p>"); }\n'
    consumer_ns = 'import * as dom from "./morph.js"; export function badNs(el, raw) { dom.morph(el, raw); }\n'
    sibs = {"morph.js": morph_src, "named.js": consumer_named, "ns.js": consumer_ns}
    vfs._JS_MODEL_CACHE.clear()
    assert len(audit_js_source("custom_components/myhome/frontend/morph.js", morph_src, sibling_sources=sibs)) == 1
    assert len(audit_js_source("custom_components/myhome/frontend/ns.js", consumer_ns, sibling_sources=sibs)) == 1

    wrap_destruct = "export function render({ a, b }, html) { el.innerHTML = html; }\n"
    caller_destruct = 'import { render } from "./wd.js"; render({ a: 1, b: 2 }, raw);\n'
    vfs._JS_MODEL_CACHE.clear()
    assert (
        len(
            audit_js_source(
                "custom_components/myhome/frontend/cd.js",
                caller_destruct,
                sibling_sources={"wd.js": wrap_destruct, "cd.js": caller_destruct},
            )
        )
        == 1
    )

    # 7d. Idiomatic safe JS must produce 0 FPs
    must_pass = [
        'function init(btn, el, raw) { btn.addEventListener("click", () => { const safe = escapeHtml(raw); el.innerHTML = `<span>${safe}</span>`; }); }',
        'function init(items, el) { items.forEach((item) => { const safe = escapeHtml(item); el.innerHTML += `<li>${safe}</li>`; }); }',
        'class Card { render = (el, raw) => { const safe = escapeHtml(raw); el.innerHTML = `<span>${safe}</span>`; }; }',
        'class Card { #render(el, raw) { const safe = escapeHtml(raw); el.innerHTML = `<span>${safe}</span>`; } }',
        'function f(el, val) { el.innerHTML = `<span>${(42).toFixed(1)}</span>`; el.innerHTML = `<span>${Number(val).toFixed(2)}</span>`; }',
        'function f(el, s) { el.innerHTML = `<span>${/foo/.test(s)}</span>`; }',
        'function f({ subtitle: html = "" }) { return html; } function g(el, x) { el.innerHTML = f({ subtitle: escapeHtml(x) }); }',
        'function f({ a = "" }) { return a; } function g(el, u) { el.innerHTML = f({ ...u, a: "ok" }); }',
    ]
    for idx, js in enumerate(must_pass):
        vfs._JS_MODEL_CACHE.clear()
        res = audit_js_source(f"custom_components/myhome/frontend/safe7_{idx}.js", js)
        assert res == [], f"Round-2 #7 safe vector #{idx} produced FP: {res}"


def test_reg_r2_yaml_jinja_escaped_single_quotes_in_double_quoted_scalar() -> None:
    """Round-2 Blocking #6.2: YAML double-quoted scalars with Jinja `\\'` and `\\\\` stay aligned."""
    bp = textwrap.dedent(
        """
        blueprint:
          name: Escaped quote test
          domain: automation
        triggers: []
        actions:
          - variables:
              fp: "{{ 'l\\\\'ouverture | int' }}"
              fn: "{{ label == 'l\\\\'ouverture' and (val | int) > 0 }}"
              bs_close: "{{ label == 'end\\\\\\\\' and (val | int) > 0 }}"
              bs_fp: "{{ 'end\\\\\\\\ | int' }}"
              bs_quote_fp: "{{ 'a\\\\\\\\\\\\'b | int' }}"
        """
    ).lstrip()
    res = _rules_for(audit_blueprint_yaml("blueprints/automation/myhome/esc_quote.yaml", bp), "FRENCK-TRN-05")
    assert [f.line for f in res] == [8, 9]


def test_reg_r2_tier_c_helper_only_and_helper_delete_js_commits(tmp_path: Path) -> None:
    """Round-2 Follow-up #2b: Tier C re-audits sibling JS consumers when a helper is weakened or deleted."""
    repo = _init_repo(tmp_path, "tier_c_js_helper")
    _write(
        repo,
        "custom_components/myhome/frontend/panel/helper.js",
        'export const esc = (s) => String(s).replace(/[&<>"\']/g, "");\n',
    )
    _write(
        repo,
        "custom_components/myhome/frontend/panel/view.js",
        'import { esc } from "./helper.js";\n'
        "export function render(el, raw) { el.innerHTML = `<span>${esc(raw)}</span>`; }\n",
    )
    c1 = _commit_all(repo, "Add panel helper and view")
    assert audit_commits(repo, c1, per_commit_ast=True) == []

    # Commit 2: weaken helper.js without touching view.js -> Tier C must flag view.js!
    _write(
        repo,
        "custom_components/myhome/frontend/panel/helper.js",
        "export const esc = (s) => String(s);\n",
    )
    c2 = _commit_all(repo, "Weaken helper escaper")
    res_weaken = _rules_for(audit_commits(repo, f"{c1}..{c2}", per_commit_ast=True), "FRENCK-STY-07")
    assert len(res_weaken) == 1
    assert res_weaken[0].path == "custom_components/myhome/frontend/panel/view.js"

    # Commit 3: restore safe helper.js, then Commit 4: delete helper.js without touching view.js ->
    # Tier C must flag view.js!
    _write(
        repo,
        "custom_components/myhome/frontend/panel/helper.js",
        "export const esc = (s) => String(s).replace(/[&<>\"']/g, '');\n",
    )
    c3_restore = _commit_all(repo, "Restore safe helper escaper")
    assert audit_commits(repo, f"{c2}..{c3_restore}", per_commit_ast=True) == []

    (repo / "custom_components/myhome/frontend/panel/helper.js").unlink()
    c4_delete = _commit_all(repo, "Delete panel helper")
    res_delete = _rules_for(
        audit_commits(repo, f"{c3_restore}..{c4_delete}", per_commit_ast=True), "FRENCK-STY-07"
    )
    assert len(res_delete) == 1
    assert res_delete[0].path == "custom_components/myhome/frontend/panel/view.js"

    # Commit 5: clean commit touching an unrelated sibling must NOT falsely blame pre-existing
    # untouched sibling findings (view.js is already broken in c4_delete)
    _write(
        repo,
        "custom_components/myhome/frontend/panel/clean_extra.js",
        "export function renderStatic(el) { el.innerHTML = '<span>ok</span>'; }\n",
    )
    c5_clean = _commit_all(repo, "Add clean sibling while view.js is pre-existing broken")
    assert audit_commits(repo, f"{c4_delete}..{c5_clean}", per_commit_ast=True) == []


def test_reg_r2_quality_scale_workflow_push_sync_and_master_fallback(tmp_path: Path) -> None:
    """Round-2 Blocking #1: quality-scale.yml excludes origin/master on release sync & skips stale fallback on master."""
    if shutil.which("bash") is None:
        pytest.skip("bash is required to execute workflow step logic")

    wf_path = DEFAULT_REPO_ROOT / ".github" / "workflows" / "quality-scale.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    steps = wf["jobs"]["quality-scale"]["steps"]
    audit_step = next(s for s in steps if "@frenck Standards" in s.get("name", ""))
    run_script: str = audit_step["run"]
    target_invoke = 'python scripts/verify_frenck_standards.py "${EXTRA_ARGS[@]}"'
    assert target_invoke in run_script

    chk = subprocess.run(["bash", "-n"], input=run_script, text=True, capture_output=True, check=False)
    assert chk.returncode == 0, f"bash -n failed: {chk.stderr}"

    stub_script = run_script.replace(
        target_invoke,
        f'"{sys.executable}" -c \'import json, sys; print(json.dumps(sys.argv[1:]))\' "${{EXTRA_ARGS[@]}}"',
    )

    def _run_step(repo_dir: Path, env_overrides: dict[str, str]) -> list[str]:
        env = {**os.environ, **env_overrides}
        for key in (
            "EVENT_NAME",
            "REPO_FULL_NAME",
            "PR_BASE_SHA",
            "PR_HEAD_SHA",
            "PR_HEAD_REF",
            "PR_HEAD_REPO",
            "PUSH_BEFORE_SHA",
            "PUSH_AFTER_SHA",
            "PUSH_REF_NAME",
        ):
            if key not in env_overrides:
                env.pop(key, None)
        proc = subprocess.run(
            ["bash", "-c", stub_script],
            cwd=str(repo_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Workflow step failed: {proc.stderr}\n{proc.stdout}"
        return json.loads(proc.stdout.strip())

    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", "-b", "master", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")

    _write(repo, "m.txt", "m0\n")
    m0 = _commit_all(repo, "Initial master commit")
    _git(repo, "push", "-u", "origin", "master")
    _git(repo, "branch", "v2-old", m0)
    _git(repo, "push", "origin", "v2-old")

    _git(repo, "checkout", "-b", "chore/release-2.1.0")
    _write(repo, "r1.txt", "r1\n")
    r1 = _commit_all(repo, "Release commit one")
    _git(repo, "push", "-u", "origin", "chore/release-2.1.0")
    _write(repo, "r2.txt", "r2\n")
    r2 = _commit_all(repo, "Release commit two")

    _git(repo, "checkout", "master")
    _write(repo, "m.txt", "m1\n")
    m1 = _commit_all(repo, "Master commit one")
    _write(repo, "m2.txt", "m2\n")
    m2 = _commit_all(repo, "Master commit two")
    _git(repo, "push", "origin", "master")

    _git(repo, "checkout", "chore/release-2.1.0")
    _git(repo, "merge", "--no-ff", "origin/master", "-m", "Merge master into release")
    r_sync = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _write(repo, "r3.txt", "r3\n")
    r3 = _commit_all(repo, "Release commit three")

    _git(repo, "checkout", "-b", "release/2.2", m2)
    _write(repo, "rel22.txt", "2.2\n")
    r22 = _commit_all(repo, "Prepare release 2.2")

    _git(repo, "checkout", "-b", "diverged", m0)
    _write(repo, "div.txt", "div\n")
    c_div = _commit_all(repo, "Diverged history commit")

    tree_only = ["--tree", "--require-ruff", "--step-summary"]
    zero = "0" * 40

    # Normal master push audits M1..M2; zero/diverged master push runs --tree only (never stale release refs)
    assert _run_step(repo, {"EVENT_NAME": "push", "PUSH_REF_NAME": "master", "PUSH_BEFORE_SHA": m1, "PUSH_AFTER_SHA": m2}) == [
        *tree_only,
        "--allow-merge-commits",
        "--commits",
        f"{m1}..{m2}",
        "--diff",
        f"{m1}...{m2}",
    ]
    assert _run_step(repo, {"EVENT_NAME": "push", "PUSH_REF_NAME": "master", "PUSH_BEFORE_SHA": zero, "PUSH_AFTER_SHA": m2}) == tree_only
    assert _run_step(repo, {"EVENT_NAME": "push", "PUSH_REF_NAME": "master", "PUSH_BEFORE_SHA": c_div, "PUSH_AFTER_SHA": m2}) == tree_only

    # Release push without sync -> normal range; release sync merge -> excludes ^origin/master & diffs from MB
    assert _run_step(repo, {"EVENT_NAME": "push", "PUSH_REF_NAME": "chore/release-2.1.0", "PUSH_BEFORE_SHA": r1, "PUSH_AFTER_SHA": r2}) == [
        *tree_only,
        "--allow-merge-commits",
        "--commits",
        f"{r1}..{r2}",
        "--diff",
        f"{r1}...{r2}",
    ]
    assert _run_step(repo, {"EVENT_NAME": "push", "PUSH_REF_NAME": "chore/release-2.1.0", "PUSH_BEFORE_SHA": r2, "PUSH_AFTER_SHA": r_sync}) == [
        *tree_only,
        "--allow-merge-commits",
        "--commits",
        f"{r2}..{r_sync} ^{m2}",
        "--diff",
        f"{m2}...{r_sync}",
    ]
    assert _run_step(repo, {"EVENT_NAME": "push", "PUSH_REF_NAME": "chore/release-2.1.0", "PUSH_BEFORE_SHA": r_sync, "PUSH_AFTER_SHA": r3}) == [
        *tree_only,
        "--allow-merge-commits",
        "--commits",
        f"{r_sync}..{r3}",
        "--diff",
        f"{r_sync}...{r3}",
    ]
    # Fast-forwarded release branch -> tree-only; brand-new release branch -> MB..HEAD
    assert _run_step(repo, {"EVENT_NAME": "push", "PUSH_REF_NAME": "chore/release-2.1.0", "PUSH_BEFORE_SHA": m0, "PUSH_AFTER_SHA": m2}) == tree_only
    assert _run_step(repo, {"EVENT_NAME": "push", "PUSH_REF_NAME": "release/2.2", "PUSH_BEFORE_SHA": zero, "PUSH_AFTER_SHA": r22}) == [
        *tree_only,
        "--allow-merge-commits",
        "--commits",
        f"{m2}..{r22}",
        "--diff",
        f"{m2}...{r22}",
    ]

    # PR fork gate remains intact
    _git(repo, "checkout", r22)
    fork_pr = _run_step(
        repo,
        {
            "EVENT_NAME": "pull_request",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REPO": "external-fork/MyHOME",
            "PR_HEAD_REF": "release/spoof",
            "PR_BASE_SHA": m2,
            "PR_HEAD_SHA": r22,
        },
    )
    assert "--allow-merge-commits" not in fork_pr
    same_repo_pr = _run_step(
        repo,
        {
            "EVENT_NAME": "pull_request",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REPO": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REF": "chore/release-2.1.0",
            "PR_BASE_SHA": m2,
            "PR_HEAD_SHA": r22,
        },
    )
    assert "--allow-merge-commits" in same_repo_pr


def test_quality_scale_pr_release_sync_excludes_origin_master_merges(tmp_path: Path) -> None:
    """PR syncing origin/master into a release branch excludes already-merged master commits."""
    if shutil.which("bash") is None:
        pytest.skip("bash is required to execute workflow step logic")

    wf_path = DEFAULT_REPO_ROOT / ".github" / "workflows" / "quality-scale.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    steps = wf["jobs"]["quality-scale"]["steps"]
    audit_step = next(s for s in steps if "@frenck Standards" in s.get("name", ""))
    run_script: str = audit_step["run"]
    target_invoke = 'python scripts/verify_frenck_standards.py "${EXTRA_ARGS[@]}"'
    assert target_invoke in run_script

    chk = subprocess.run(["bash", "-n"], input=run_script, text=True, capture_output=True, check=False)
    assert chk.returncode == 0, f"bash -n failed: {chk.stderr}"

    stub_script = run_script.replace(
        target_invoke,
        f'"{sys.executable}" -c \'import json, sys; print(json.dumps(sys.argv[1:]))\' "${{EXTRA_ARGS[@]}}"',
    )

    def _run_step(repo_dir: Path, env_overrides: dict[str, str]) -> list[str]:
        env = {**os.environ, **env_overrides}
        for key in (
            "EVENT_NAME",
            "REPO_FULL_NAME",
            "PR_BASE_SHA",
            "PR_HEAD_SHA",
            "PR_HEAD_REF",
            "PR_HEAD_REPO",
            "PUSH_BEFORE_SHA",
            "PUSH_AFTER_SHA",
            "PUSH_REF_NAME",
        ):
            if key not in env_overrides:
                env.pop(key, None)
        proc = subprocess.run(
            ["bash", "-c", stub_script],
            cwd=str(repo_dir),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Workflow step failed: {proc.stderr}\n{proc.stdout}"
        return json.loads(proc.stdout.strip())

    origin = tmp_path / "origin_pr_sync.git"
    repo = tmp_path / "repo_pr_sync"
    subprocess.run(["git", "init", "--bare", "-b", "master", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")

    _write(repo, "base.txt", "m0\n")
    m0 = _commit_all(repo, "Initial master commit")
    _git(repo, "push", "-u", "origin", "master")

    # Release branch with its own work
    _git(repo, "checkout", "-b", "chore/release-2.1.1", m0)
    _write(repo, "rel.txt", "r1\n")
    r1 = _commit_all(repo, "Prepare v2.1.1 release")
    _git(repo, "push", "-u", "origin", "chore/release-2.1.1")

    # Advance master via a 2-parent GitHub PR merge commit (must not trigger FRENCK-CMT-02 when synced)
    _git(repo, "checkout", "-b", "fix/master-pr", m0)
    _write(repo, "master_pr.txt", "fix\n")
    _commit_all(repo, "Fix CI on master")
    _git(repo, "checkout", "master")
    _git(repo, "merge", "--no-ff", "fix/master-pr", "-m", "Merge pull request #1169 from OpenWebNet-HA/fix/master-pr")
    m_merge = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "push", "origin", "master")

    # Sync PR branch merging origin/master into chore/release-2.1.1
    _git(repo, "checkout", "-b", "chore/sync-master-into-2.1.1", r1)
    _git(repo, "merge", "--no-ff", "origin/master", "-m", "merge: sync master into chore/release-2.1.1")
    r_sync = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Non-sync feature PR targeting chore/release-2.1.1
    _git(repo, "checkout", "-b", "feat/rel-patch", r1)
    _write(repo, "patch.txt", "patch\n")
    r_feat = _commit_all(repo, "Add patch on release branch")

    # Normal PR targeting master
    _git(repo, "checkout", "-b", "feat/master-patch", m_merge)
    _write(repo, "mpatch.txt", "mpatch\n")
    m_pr = _commit_all(repo, "Add feature on master")

    tree_only = ["--tree", "--require-ruff", "--step-summary"]

    # 1. Fallback PR_BASE_SHA/PR_HEAD_SHA path (checked out on single-parent commit)
    _git(repo, "checkout", r_feat)
    sync_fallback_args = _run_step(
        repo,
        {
            "EVENT_NAME": "pull_request",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REPO": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REF": "chore/sync-master-into-2.1.1",
            "PR_BASE_SHA": r1,
            "PR_HEAD_SHA": r_sync,
        },
    )
    assert sync_fallback_args == [
        *tree_only,
        "--commits",
        f"{r1}..{r_sync} ^{m_merge}",
        "--diff",
        f"{r1}...{r_sync}",
    ]
    # End-to-end audit_commits passes cleanly on the sync range (no false FRENCK-CMT-02 on m_merge)
    assert audit_commits(repo, f"{r1}..{r_sync} ^{m_merge}") == []

    # 2. Synthetic GitHub PR merge commit path (HEAD^1 = base r1, HEAD^2 = head r_sync)
    _git(repo, "checkout", "--detach", r1)
    _git(repo, "merge", "--no-ff", r_sync, "-m", "Simulated GitHub PR merge commit")
    sync_merge_args = _run_step(
        repo,
        {
            "EVENT_NAME": "pull_request",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REPO": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REF": "chore/sync-master-into-2.1.1",
            "PR_BASE_SHA": r1,
            "PR_HEAD_SHA": r_sync,
        },
    )
    assert sync_merge_args == [
        *tree_only,
        "--commits",
        f"{r1}..{r_sync} ^{m_merge}",
        "--diff",
        f"{r1}..HEAD",
    ]

    # 3. Stray side-branch merge on top of the sync branch is STILL caught by FRENCK-CMT-02
    _git(repo, "checkout", "-b", "stray-side", r1)
    _write(repo, "stray.txt", "stray\n")
    _commit_all(repo, "Add stray side commit")
    _git(repo, "checkout", "chore/sync-master-into-2.1.1")
    _git(repo, "merge", "--no-ff", "stray-side", "-m", "Merge stray side branch")
    r_stray = _git(repo, "rev-parse", "HEAD").stdout.strip()
    stray_findings = _rules_for(audit_commits(repo, f"{r1}..{r_stray} ^{m_merge}"), "FRENCK-CMT-02")
    assert len(stray_findings) == 1
    assert stray_findings[0].commit == r_stray

    # 4. Non-sync PR targeting release branch and normal PR targeting master do NOT append ^origin/master
    _git(repo, "checkout", r_feat)
    non_sync_rel_args = _run_step(
        repo,
        {
            "EVENT_NAME": "pull_request",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REPO": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REF": "feat/rel-patch",
            "PR_BASE_SHA": r1,
            "PR_HEAD_SHA": r_feat,
        },
    )
    assert non_sync_rel_args == [*tree_only, "--commits", f"{r1}..{r_feat}", "--diff", f"{r1}...{r_feat}"]

    _git(repo, "checkout", m_pr)
    master_pr_args = _run_step(
        repo,
        {
            "EVENT_NAME": "pull_request",
            "REPO_FULL_NAME": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REPO": "OpenWebNet-HA/MyHOME",
            "PR_HEAD_REF": "feat/master-patch",
            "PR_BASE_SHA": m_merge,
            "PR_HEAD_SHA": m_pr,
        },
    )
    assert master_pr_args == [*tree_only, "--commits", f"{m_merge}..{m_pr}", "--diff", f"{m_merge}...{m_pr}"]


def test_reg_r2_auto_refs_fast_forward_and_force_reset_to_origin_master(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Blocking #5: Fast-forward sync and force-push reset onto origin/master return empty auto ranges."""
    origin = tmp_path / "origin_b5.git"
    repo = tmp_path / "repo_b5"
    subprocess.run(["git", "init", "--bare", "-b", "master", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")

    _write(repo, "m.txt", "m0\n")
    m0 = _commit_all(repo, "Initial master commit")
    _git(repo, "push", "-u", "origin", "master")

    _git(repo, "checkout", "-b", "feat", m0)
    _git(repo, "push", "-u", "origin", "feat")

    _git(repo, "checkout", "-b", "div", m0)
    _write(repo, "div.txt", "diverged\n")
    c_div = _commit_all(repo, "Diverged feature work")

    _git(repo, "checkout", "master")
    _write(repo, "m.txt", "m1\n")
    m1 = _commit_all(repo, "Master legacy commit with period.")
    _write(repo, "m2.txt", "m2\n")
    m2 = _commit_all(repo, "Master second commit")
    _git(repo, "push", "origin", "master")

    # 1. Fast-forward sync to origin/master (M0 -> M2 and M0 -> M1) -> None
    _git(repo, "checkout", "feat")
    _git(repo, "merge", "--ff-only", "origin/master")
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", m0)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", m2)
    assert resolve_auto_commit_range(repo) is None
    assert resolve_auto_diff_range(repo) is None

    monkeypatch.setenv("PRE_COMMIT_TO_REF", m1)
    assert resolve_auto_commit_range(repo) is None
    assert resolve_auto_diff_range(repo) is None

    # 2. Force-push reset from diverged commit onto origin/master -> None (never M2~1..M2)
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", c_div)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", m2)
    assert resolve_auto_commit_range(repo) is None
    assert resolve_auto_diff_range(repo) is None

    # 3. Local --commits auto (no PRE_COMMIT_*) on fast-forwarded feat (upstream=M0, HEAD=M2) -> None
    monkeypatch.delenv("PRE_COMMIT_FROM_REF", raising=False)
    monkeypatch.delenv("PRE_COMMIT_TO_REF", raising=False)
    assert resolve_auto_commit_range(repo) is None
    assert resolve_auto_diff_range(repo) is None

    # 4. Pushing a new commit directly to master (origin/master still at M2, HEAD=M3) MUST still audit M2..M3
    _git(repo, "checkout", "master")
    _write(repo, "m3.txt", "m3\n")
    m3 = _commit_all(repo, "Add new commit on master")
    monkeypatch.setenv("PRE_COMMIT_FROM_REF", m2)
    monkeypatch.setenv("PRE_COMMIT_TO_REF", m3)
    assert resolve_auto_commit_range(repo) == f"{m2}..{m3}"
    assert resolve_auto_diff_range(repo) == f"{m2}...{m3}"


def test_reg_r2_batch_cat_file_newline_path_no_pipe_desync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 Blocking #8: `_GitBatchCatFile` never desyncs on newline specs and merge fallback uses parent OIDs."""
    repo = _init_repo(tmp_path, "cat_file_desync")
    _write(repo, "clean.txt", "hello\n")
    base = _commit_all(repo, "Initial clean commit")
    clean_oid = _git(repo, "rev-parse", f"{base}:clean.txt").stdout.strip()

    # Direct pipe safety check: NUL mode (-Z) and non-NUL fallback both stay synchronized after bad specs
    with vfs._GitBatchCatFile(repo, "git") as cf:
        assert cf.read_blob(f"{base}:bad\npath") is None
        assert cf.read_blob(f"{base}:bad\x00path") is None
        assert cf.read_blob(clean_oid) == b"hello\n"

    monkeypatch.setitem(vfs._GIT_CAT_FILE_Z_CACHE, "git", False)
    with vfs._GitBatchCatFile(repo, "git") as cf_lf:
        assert cf_lf._nul_mode is False
        assert cf_lf.read_blob(f"{base}:bad\npath") is None
        assert cf_lf.read_blob(f"{base}:bad\rpath") is None
        assert cf_lf.read_blob(clean_oid) == b"hello\n"
    monkeypatch.delitem(vfs._GIT_CAT_FILE_Z_CACHE, "git", raising=False)

    if os.name == "nt":
        return

    # Full evil-merge reproduction with a filename containing a literal newline plus a leaked PAT in next file
    nl_name = "bad\nname.txt"
    _write(repo, nl_name, "line0\n")
    _write(repo, "normal_secret.txt", "clean\n")
    nl0 = _commit_all(repo, "Add newline filename and normal file")

    _git(repo, "checkout", "-b", "nl_a", nl0)
    _write(repo, nl_name, "a\n")
    _write(repo, "normal_secret.txt", "a_norm\n")
    nla = _commit_all(repo, "Edit files on branch a")

    _git(repo, "checkout", "-b", "nl_b", nl0)
    _write(repo, nl_name, "b\n")
    _write(repo, "normal_secret.txt", "b_norm\n")
    nlb = _commit_all(repo, "Edit files on branch b")

    _git(repo, "checkout", "nl_a")
    fake_pat = "ghp_" + "A" * 36
    _write(repo, nl_name, "evil_nl\n")
    _write(repo, "normal_secret.txt", f'TOKEN = "{fake_pat}"\n')
    _git(repo, "add", ".")
    tree_nl = _git(repo, "write-tree").stdout.strip()
    cm_nl = _git(
        repo,
        "commit-tree",
        tree_nl,
        "-p",
        nla,
        "-p",
        nlb,
        "-m",
        "Evil merge with newline filename and secret",
    ).stdout.strip()
    _git(repo, "reset", "--hard")

    touched, _evil_added = vfs._inspect_merge_evil_diff(repo, cm_nl, 2, "git")
    assert all(len(entry) == 4 and len(entry[3]) == 2 for entry in touched)

    res = audit_commits(repo, f"{nla}..{cm_nl}", allow_merge_commits=True)
    assert any(
        f.rule == "FRENCK-CMT-03"
        and f.path == "normal_secret.txt"
        and "GitHub classic PAT" in f.message
        for f in res
    )


def test_reg_r2_combined_diff_omitted_parent_count() -> None:
    """Round-2 Follow-up #3: `_parse_combined_diff_added_lines` handles omitted `,count` and `,0` spans."""
    cc_omitted = (
        "diff --cc a.txt\n"
        "--- a/a.txt\n"
        "+++ b/a.txt\n"
        "@@@ -1 -1 +1,2 @@@\n"
        "- old1\n"
        " -old2\n"
        "++new1\n"
        "++new2\n"
    )
    assert vfs._parse_combined_diff_added_lines(cc_omitted, 2) == {
        "a.txt": [(1, "new1"), (2, "new2")]
    }

    cc_zero = (
        "diff --cc b.txt\n"
        "--- a/b.txt\n"
        "+++ b/b.txt\n"
        "@@@ -1,0 -1 +1,2 @@@\n"
        " -old2\n"
        "++added1\n"
        "++added2\n"
    )
    assert vfs._parse_combined_diff_added_lines(cc_zero, 2) == {
        "b.txt": [(1, "added1"), (2, "added2")]
    }


def test_reg_r2_c_quoted_diff_headers_and_tier_b_gitattributes_fallback(tmp_path: Path) -> None:
    """Round-2 Follow-up #4: C-quoted `+++ "b/..."` headers and Tier B `.gitattributes -diff` fallback."""
    # Pure parser tests (portable across POSIX & Windows) for C-quoted + octal UTF-8 + trailing separator tab
    uni_cquoted = (
        'diff --git "a/caf\\303\\251 \\"q\\".py" "b/caf\\303\\251 \\"q\\".py"\n'
        '--- "a/caf\\303\\251 \\"q\\".py"\t\n'
        '+++ "b/caf\\303\\251 \\"q\\".py"\t\n'
        "@@ -1 +1,2 @@\n"
        " x = 1\n"
        "+y = 2\n"
    )
    assert vfs._parse_unified_diff_added_lines(uni_cquoted) == {'café "q".py': [(2, "y = 2")]}

    cc_cquoted = (
        'diff --cc "tab\\tfile.py"\n'
        '--- "a/tab\\tfile.py"\n'
        '+++ "b/tab\\tfile.py"\n'
        "@@@ -1,1 -1,1 +1,1 @@@\n"
        "- a\n"
        " -b\n"
        "++evil\n"
    )
    assert vfs._parse_combined_diff_added_lines(cc_cquoted, 2) == {"tab\tfile.py": [(1, "evil")]}

    # Live Tier B `.gitattributes -diff` fallback check
    repo = _init_repo(tmp_path, "attr_tier_b")
    _write(repo, ".gitattributes", "*.py -diff\n")
    _write(repo, "custom_components/myhome/mod.py", _CLEAN_HEADER + 'OK = "BTicino"\n')
    a0 = _commit_all(repo, "Add module with gitattributes minus diff")
    _write(
        repo,
        "custom_components/myhome/mod.py",
        _CLEAN_HEADER + 'OK = "BTicino"\nBAD = "BTicino S.p.A."\n',
    )
    a1 = _commit_all(repo, "Add violation under gitattributes minus diff")

    added = compute_diff_added_lines(repo, f"{a0}..{a1}")
    assert added == {"custom_components/myhome/mod.py": {4}}
    diff_res = run_audit(repo, diff_range=f"{a0}...{a1}", run_ruff=False)
    assert diff_res.exit_code == 1
    assert any(
        f.rule == "FRENCK-STY-01" and f.path == "custom_components/myhome/mod.py" and f.line == 4
        for f in diff_res.diff_violations
    )

    if os.name == "nt":
        return

    # Live git diff with C-quoted paths containing quote, backslash, tab, and space+quote+trailing-tab
    cq_repo = _init_repo(tmp_path, "cquote_live")
    special_names = [
        'quote"file.py',
        "back\\slash.py",
        "tab\tfile.py",
        'space "quote".py',
        "has space trailing\t",
    ]
    for name in special_names:
        _write(cq_repo, name, "x = 1\n")
    cq0 = _commit_all(cq_repo, "Add C-quoted filenames")
    for name in special_names:
        _write(cq_repo, name, "x = 1\ny = 2\n")
    cq1 = _commit_all(cq_repo, "Modify C-quoted filenames")
    cq_added = compute_diff_added_lines(cq_repo, f"{cq0}..{cq1}")
    for name in special_names:
        assert cq_added.get(name) == {2}, f"Missing C-quoted path {name!r} in {cq_added}"


def test_reg_r2_stream_commits_0x1e_body_and_merge_filename_mac(tmp_path: Path) -> None:
    """Round-2 Follow-up #6g/#6h: `0x1e` in commit body never drops changes; merge filename MAC check runs when added_lines empty."""
    repo = _init_repo(tmp_path, "rs_and_merge_mac")
    _write(repo, "init.txt", "base\n")
    c0 = _commit_all(repo, "Initial baseline commit")

    # 6g: Commit body containing ASCII RS (\x1e) + leaked PAT in changed file
    fake_pat = "ghp_" + "B" * 36
    _write(repo, "leak.txt", f'TOKEN = "{fake_pat}"\n')
    _git(repo, "add", "leak.txt")
    _git(repo, "commit", "-m", "Normal subject\n\nBody with \x1e record separator")
    rs1 = _git(repo, "rev-parse", "HEAD").stdout.strip()

    streamed = vfs._stream_commits(repo, f"{c0}..{rs1}", "git")
    assert len(streamed) == 1
    assert [ch.path for ch in streamed[0].changes] == ["leak.txt"]
    rs_findings = audit_commits(repo, f"{c0}..{rs1}")
    assert any(f.rule == "FRENCK-CMT-03" and f.path == "leak.txt" for f in rs_findings)

    # 6h: Merge commit touching a MAC-named `.jsonl` trace with 0 evil-merge added lines still flags filename MAC
    trace_mac = "trace_" + "aabbcc" + "ddeeff" + "_20260401_120000.jsonl"
    _git(repo, "checkout", "-b", "m6a", c0)
    _write(repo, trace_mac, '{"seq": 1}\n{"seq": 2}\n')
    m6a = _commit_all(repo, "Add trace on branch a")

    _git(repo, "checkout", "-b", "m6b", c0)
    _write(repo, trace_mac, '{"seq": 1}\n{"seq": 3}\n')
    m6b = _commit_all(repo, "Add trace on branch b")

    _git(repo, "checkout", "m6a")
    _write(repo, trace_mac, '{"seq": 1}\n')
    _git(repo, "add", trace_mac)
    tree_m6 = _git(repo, "write-tree").stdout.strip()
    cm_m6 = _git(
        repo,
        "commit-tree",
        tree_m6,
        "-p",
        m6a,
        "-p",
        m6b,
        "-m",
        "Merge trace keeping subset",
    ).stdout.strip()
    _git(repo, "reset", "--hard")

    merge_only_findings = audit_commits(repo, f"{m6a}..{cm_m6} ^{m6b}", allow_merge_commits=True)
    assert any(
        f.rule == "FRENCK-CMT-03"
        and f.path == trace_mac
        and "in filename" in f.message
        for f in merge_only_findings
    )

    # Empty MAC-named `.jsonl` created directly in merge commit must also be flagged
    trace_empty = "trace_" + "112233" + "445566" + "_20260401_120000.jsonl"
    _write(repo, trace_empty, "")
    _git(repo, "add", trace_empty)
    tree_empty = _git(repo, "write-tree").stdout.strip()
    cm_empty = _git(
        repo,
        "commit-tree",
        tree_empty,
        "-p",
        m6a,
        "-p",
        m6b,
        "-m",
        "Merge creating empty MAC trace",
    ).stdout.strip()
    _git(repo, "reset", "--hard")
    empty_findings = audit_commits(repo, f"{m6a}..{cm_empty} ^{m6b}", allow_merge_commits=True)
    assert any(
        f.rule == "FRENCK-CMT-03"
        and f.path == trace_empty
        and "in filename" in f.message
        for f in empty_findings
    )


def test_reg_r2_dotted_name_non_name_receiver_no_collapse() -> None:
    """Round-2 Blocking #6.1: _dotted_name must not collapse non-Name/Attribute receivers."""
    comp_safe = _audit_comp(
        "cover.py",
        """
        async def async_exercise(covers, get_client, objs, get_obj, get_x, cond) -> None:
            covers[0].open()
            await get_client().open()
            (covers[0] or get_client()).open()
            objs[0].time.sleep(1)
            _ = get_obj().hass._foo
            _ = get_obj().hass.data.get("lovelace")
            _ = get_obj().hass.data["lovelace"]
            _ = get_x().urllib.parse.urlparse("http://example.invalid")
        """,
    )
    assert _rules_for(comp_safe, "FRENCK-STY-07") == []

    comp_bad = _audit_comp(
        "services.py",
        """
        def _undecorated_cb(ev) -> None:
            pass

        async def async_bad(hass, get_hass, get_bus) -> None:
            _ = open("x.txt")
            time.sleep(1)
            _ = hass._secret
            _ = hass.data.get("lovelace")
            _ = urllib.parse.urlparse("http://example.invalid")
            get_hass().services.async_register(DOMAIN, "send_message", _undecorated_cb)
            get_bus().async_listen("my_event", _undecorated_cb)
        """,
    )
    assert len(_rules_for(comp_bad, "FRENCK-STY-07")) == 5
    assert len(_rules_for(comp_bad, "FRENCK-SVC-01")) == 1
    assert len(_rules_for(comp_bad, "FRENCK-STY-06")) == 1

    test_safe = _audit_test(
        """
        class CustomEntry(BaseEntry):
            async def async_setup_entry(self, hass, entry):
                return await super().async_setup_entry(hass, entry)

            async def async_unload_entry(self, hass, entry):
                return await super(CustomEntry, self).async_unload_entry(hass, entry)

        async def test_no_receiver_collapse(objs):
            objs[0].time.sleep(1)
            await objs[0].asyncio.sleep(1)
            with objs[0].pytest.raises(ValueError):
                pass
        """
    )
    assert _rules_for(test_safe, "FRENCK-TST-01") == []
    assert _rules_for(test_safe, "FRENCK-TST-04") == []

    test_bad = _audit_test(
        """
        async def test_direct_setup(hass, entry, myhome, sys_mod):
            await myhome.async_setup_entry(hass, entry)
            await sys_mod["myhome"].async_unload_entry(hass, entry)
        """
    )
    assert len(_rules_for(test_bad, "FRENCK-TST-01")) == 2


def test_reg_r2_exc_02_posonly_params_and_method_nested_isolation() -> None:
    """Round-2 Blocking #6.3: EXC-02 handles posonlyargs and isolates class/nested helpers from module-level helpers."""
    strings = {
        "exceptions": {
            "k_host": {"message": "Host {host}"},
            "k_zone": {"message": "Zone {zone}"},
        }
    }
    good = _audit_comp(
        "services.py",
        """
        def _posonly(unused, /, ph):
            return HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="k_host",
                translation_placeholders=ph,
            )

        def _posonly_kw(ph, /, **kw):
            return HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="k_host",
                translation_placeholders=ph,
            )

        def _fail(ph):
            return HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="k_host",
                translation_placeholders=ph,
            )

        class Foo:
            def _fail(self, ph):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="k_zone",
                    translation_placeholders=ph,
                )

        def outer():
            def _fail(ph):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="k_zone",
                    translation_placeholders=ph,
                )
            _fail({"zone": "1"})

        def callers():
            _posonly({"zone": "1"}, {"host": "192.0.2.1"})
            _posonly_kw({"host": "192.0.2.1"}, ph={"zone": "1"})
            _fail({"host": "192.0.2.1"})
        """,
        strings_data=strings,
    )
    assert len(_rules_for(good, "FRENCK-EXC-02")) == 5
    assert _rules_for(good, "FRENCK-EXC-02-EXTRA") == []

    bad = _audit_comp(
        "services.py",
        """
        def _posonly_only(ph, /):
            return HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="k_host",
                translation_placeholders=ph,
            )

        def caller():
            _posonly_only({"zone": "1"})
        """,
        strings_data=strings,
    )
    assert len(_rules_for(bad, "FRENCK-EXC-02")) == 1
    assert _rules_for(bad, "FRENCK-EXC-02-EXTRA") == []


def test_reg_r2_strings_data_none_malformed_and_empty_exceptions(tmp_path: Path) -> None:
    """Round-2 Blocking #6.4: strings_data=None skips TRN-01/EXC-02, malformed sections do not crash, empty exceptions catches missing keys."""
    flow_code = """
        class MyFlow(ConfigFlow):
            async def async_step_user(self):
                errors = {}
                errors["base"] = "cannot_connect"
                _ = SelectSelectorConfig(translation_key="bus_topology")
                ir.async_create_issue(hass, DOMAIN, "id", translation_key="my_issue")
                if False:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="missing_exc",
                    )
                return self.async_abort(reason="custom_abort")
    """
    # strings_data=None must NOT flood TRN-01 or EXC-02
    none_res = _audit_comp("config_flow.py", flow_code, strings_data=None)
    assert _rules_for(none_res, "FRENCK-TRN-01") == []
    assert _rules_for(none_res, "FRENCK-EXC-02") == []

    # Malformed strings_data shapes must never crash with AttributeError
    for malformed in (
        {"config": None},
        {"options": None},
        {"config_subentries": {"expose": "bad"}},
        {"config": {"error": ["bad"]}},
        {"issues": {"x": {"fix_flow": {"error": "bad"}}}},
    ):
        _audit_comp("config_flow.py", flow_code, strings_data=malformed)

    # Valid strings_data with empty or omitted exceptions table MUST flag missing exception key
    empty_exc = _audit_comp("config_flow.py", flow_code, strings_data={"exceptions": {}})
    assert len(_rules_for(empty_exc, "FRENCK-EXC-02")) == 1
    omitted_exc = _audit_comp("config_flow.py", flow_code, strings_data={"config": {}})
    assert len(_rules_for(omitted_exc, "FRENCK-EXC-02")) == 1

    # audit_tree with invalid JSON in strings.json must not cascade TRN-01/EXC-02 onto Python files
    comp = tmp_path / "custom_components" / "myhome"
    comp.mkdir(parents=True)
    (comp / "strings.json").write_text("{not valid json", encoding="utf-8")
    (comp / "config_flow.py").write_text(
        _CLEAN_HEADER + textwrap.dedent(flow_code).lstrip("\n"),
        encoding="utf-8",
    )
    tree_fs = audit_tree(tmp_path)
    trn_exc = [f for f in tree_fs if f.rule in {"FRENCK-TRN-01", "FRENCK-EXC-02"}]
    assert len(trn_exc) == 1
    assert trn_exc[0].path == "custom_components/myhome/strings.json"
    assert "Invalid JSON" in trn_exc[0].message


def test_reg_r2_tier_c_commit_code_index_mro_and_flow_steps(tmp_path: Path) -> None:
    """Round-2 Follow-up #2a: Tier C builds commit-snapshot RepoCodeIndex across untouched component .py files."""
    repo = _init_repo(tmp_path, "tierc_idx")
    _write(
        repo,
        "custom_components/myhome/media_player_base.py",
        _CLEAN_HEADER
        + textwrap.dedent(
            """
            class ZoneBase(MyHOMEEntity, MediaPlayerEntity):
                pass
            """
        ).lstrip("\n"),
    )
    _write(
        repo,
        "custom_components/myhome/media_player.py",
        _CLEAN_HEADER
        + textwrap.dedent(
            """
            class MyHOMEMediaPlayer(ZoneBase):
                _attr_translation_key = "zone"
            """
        ).lstrip("\n"),
    )
    _write(
        repo,
        "custom_components/myhome/config_flow_topology.py",
        _CLEAN_HEADER
        + textwrap.dedent(
            """
            class ConfigFlowTopologyMixin:
                async def async_step_bus_topology(self):
                    return self.async_show_form(step_id="bus_topology")
            """
        ).lstrip("\n"),
    )
    _write(
        repo,
        "custom_components/myhome/config_flow.py",
        _CLEAN_HEADER
        + textwrap.dedent(
            """
            class MyhomeFlowHandler(ConfigFlowTopologyMixin, ConfigFlow):
                async def async_step_user(self):
                    return self.async_show_form(step_id="user")
            """
        ).lstrip("\n"),
    )
    c1 = _commit_all(repo, "Initial component layout")

    # Commit touching ONLY media_player.py introducing hardcoded _attr_name:
    # MRO spans untouched media_player_base.py -> Tier C must catch FRENCK-ENT-02!
    _write(
        repo,
        "custom_components/myhome/media_player.py",
        _CLEAN_HEADER
        + textwrap.dedent(
            """
            class MyHOMEMediaPlayer(ZoneBase):
                _attr_name = "Hardcoded Zone"
            """
        ).lstrip("\n"),
    )
    c2 = _commit_all(repo, "Hardcode media player name")

    # Commit touching ONLY config_flow.py referencing mixin step_id="bus_topology":
    # Step lives in untouched config_flow_topology.py -> Tier C must NOT emit FRENCK-CFG-06 FP!
    _write(
        repo,
        "custom_components/myhome/config_flow.py",
        _CLEAN_HEADER
        + textwrap.dedent(
            """
            class MyhomeFlowHandler(ConfigFlowTopologyMixin, ConfigFlow):
                async def async_step_user(self):
                    return self.async_show_form(step_id="bus_topology")
            """
        ).lstrip("\n"),
    )
    c3 = _commit_all(repo, "Show bus topology step from user flow")

    findings = audit_commits(repo, f"{c1}..{c3}", per_commit_ast=True)
    ent02 = [f for f in findings if f.rule == "FRENCK-ENT-02" and f.commit == c2]
    assert len(ent02) == 1
    assert ent02[0].path == "custom_components/myhome/media_player.py"
    cfg06 = [f for f in findings if f.rule == "FRENCK-CFG-06" and f.commit == c3]
    assert cfg06 == []


def test_reg_r2_ent_09_platform_scoped_classdef_async_dt_and_self_private_hass() -> None:
    """Round-2 Follow-ups #6a, #6c, #6d: platform-scoped ENT-09, nested ClassDef in async def, datetime.datetime.*, self._hass."""
    # #6a: platform-scoped FRENCK-ENT-09
    ent09_code = _audit_comp(
        "cover.py",
        """
        class MyCover(MyHOMEEntity, CoverEntity):
            @property
            def is_open(self) -> bool:
                return self._attr_is_open

            @property
            def mode(self) -> str:
                return self._attr_mode

            @property
            def source(self) -> str:
                return self._attr_source

            @property
            def options(self) -> list[str]:
                return self._attr_options

            @property
            def state(self) -> str:
                return self._attr_state

            @property
            def is_opening(self) -> bool:
                return self._attr_is_opening

        class MyLock(MyHOMEEntity, LockEntity):
            @property
            def is_open(self) -> bool:
                return self._attr_is_open
        """,
    )
    ent09 = _rules_for(ent09_code, "FRENCK-ENT-09")
    assert len(ent09) == 2
    assert any("is_opening" in f.message for f in ent09)
    assert any("is_open" in f.message for f in ent09)

    # #6c: nested ClassDef body inside async def inherits in_async=True; sync method resets it
    class_in_async = _audit_comp(
        "gateway.py",
        """
        async def async_outer() -> type:
            class Local:
                eager_data = open("eager.txt").read()

                def sync_helper(self) -> str:
                    return open("sync.txt").read()

                async def async_helper(self) -> str:
                    return open("async.txt").read()

            return Local
        """,
    )
    sty07_cls = _rules_for(class_in_async, "FRENCK-STY-07")
    assert len(sty07_cls) == 2

    # #6d part 1: datetime.datetime.now(UTC) / utcnow() / dt.datetime.now(UTC)
    dt_res = _audit_comp(
        "bus_monitor.py",
        """
        import datetime
        import datetime as dt
        from datetime import UTC

        def check_dates() -> tuple:
            return (
                datetime.datetime.now(UTC),
                datetime.datetime.utcnow(),
                datetime.datetime.now(),
                dt.datetime.now(UTC),
            )
        """,
    )
    sty05 = _rules_for(dt_res, "FRENCK-STY-05")
    assert len(sty05) == 4
    assert sum("dt_util.utcnow()" in f.message for f in sty05) == 3
    assert sum("dt_util.now()" in f.message for f in sty05) == 1

    # #6d part 2: self._hass private access, cross-domain data, and CFG-01 (public refs allowed)
    priv_hass = _audit_comp(
        "decoder_pool.py",
        """
        class Pool:
            def bad(self) -> tuple:
                a = self._hass._internal
                b = self._hass.data.get("lovelace")
                c = self._hass.data["lovelace"]
                d = self._hass.data[DOMAIN]["legacy"]
                e = self._hass.data.setdefault(DOMAIN, {})
                return a, b, c, d, e

            def good(self) -> tuple:
                return self._hass.states.get("light.a"), self._hass.data.get("myhome")
        """,
    )
    assert len(_rules_for(priv_hass, "FRENCK-STY-07")) == 3
    assert len(_rules_for(priv_hass, "FRENCK-CFG-01")) == 2


def test_reg_r2_cmt03_file_type_comments_and_js_regex_literals() -> None:
    """R2 Blocking #4 & Follow-up #5b: FRENCK-CMT-03 comment dialect per file type & JS regex literals."""
    fake_pat = "ghp_" + "A1b2C3d4E5f6" * 3
    bypass_cases = [
        ("custom_components/myhome/a.py", f"MSG = '''it's {fake_pat} # frenck-ignore'''"),
        ("custom_components/myhome/a.py", f'MSG = """say " {fake_pat} # frenck-ignore"""'),
        ("custom_components/myhome/a.py", f'x = n // 2; tok = "{fake_pat} # frenck-ignore"'),
        ("blueprints/automation/myhome/a.yaml", f"url: https://frenck-ignore.example.com/{fake_pat}"),
        ("blueprints/automation/myhome/a.yaml", f"url: https://example.com/{fake_pat}#frenck-ignore"),
        ("blueprints/automation/myhome/a.yaml", f"desc: 'it''s {fake_pat} # frenck-ignore'"),
        ("config.json", f'{{"token": "{fake_pat}"}} # frenck-ignore'),
        # Follow-up #5b: JS regex literals with embedded quotes must not break string state
        ("custom_components/myhome/frontend/a.js", f'const r = /a"b/; const t = "{fake_pat} // frenck-ignore";'),
        ("custom_components/myhome/frontend/a.js", f"const r = /a'b/; const t = '{fake_pat} // frenck-ignore';"),
        ("custom_components/myhome/frontend/a.js", f"const r = /a`b/; const t = `{fake_pat} // frenck-ignore`;"),
        ("custom_components/myhome/frontend/a.js", f'const r = /[a"b]/; const t = "{fake_pat} // frenck-ignore";'),
        ("custom_components/myhome/frontend/a.js", f'const r = /a\\/"b/; const t = "{fake_pat} // frenck-ignore";'),
    ]
    for rel_path, line in bypass_cases:
        res = vfs._check_commit_added_lines_privacy_and_secrets(
            rel_path, [(1, line)], line + "\n", "deadbeef"
        )
        assert any(
            "GitHub classic PAT" in f.message for f in _rules_for(res, "FRENCK-CMT-03")
        ), f"Bypass slipped through for {rel_path}: {line}"

    # Legitimate inline suppressions in matching comment dialect still work
    legit_cases = [
        ("custom_components/myhome/a.py", f'TOK = "{fake_pat}"  # frenck-ignore: FRENCK-CMT-03'),
        ("blueprints/automation/myhome/a.yaml", f'tok: "{fake_pat}"  # frenck-ignore: FRENCK-CMT-03'),
        ("custom_components/myhome/frontend/a.js", f'const t = "{fake_pat}"; // frenck-ignore: FRENCK-CMT-03'),
    ]
    for rel_path, line in legit_cases:
        res = vfs._check_commit_added_lines_privacy_and_secrets(
            rel_path, [(1, line)], line + "\n", "deadbeef"
        )
        assert not any(
            "GitHub classic PAT" in f.message for f in _rules_for(res, "FRENCK-CMT-03")
        ), f"Legit suppression failed for {rel_path}: {line}"


def test_reg_r2_multi_directive_noqa_and_yaml_frenck_ignore() -> None:
    """R2 Follow-up #5a & #5c: multiple same-line directives and YAML frenck-ignore support."""
    # #5a: Multiple directives on a single line must all be scanned (no greedy `.*` swallowing)
    assert is_noqa_suppressed(["x = 1  # noqa: E501  # noqa: SLF001"], 1, "FRENCK-STY-04", ("SLF001",)) is True
    assert is_noqa_suppressed(["x = 1  # noqa: E501 - note  # noqa: BLE001"], 1, "FRENCK-STY-04", ("BLE001",)) is True
    assert is_noqa_suppressed(["x = 1  # noqa: E501 BLE001"], 1, "FRENCK-STY-04", ("BLE001",)) is True
    assert is_noqa_suppressed(["x = 1  # noqa: E501  # noqa"], 1, "FRENCK-STY-04", ("BLE001",)) is True
    assert (
        is_noqa_suppressed(
            ["x = 1  # frenck-ignore: FRENCK-STY-01  # frenck-ignore: FRENCK-STY-02"],
            1,
            "FRENCK-STY-02",
        )
        is True
    )
    assert (
        is_noqa_suppressed(
            ["x = 1; // frenck-ignore: FRENCK-STY-01 // frenck-ignore: FRENCK-STY-07"],
            1,
            "FRENCK-STY-07",
            allow_js_comment=True,
            allow_hash_comment=False,
        )
        is True
    )
    # Empty colon must never bleed into following comment or degenerate to wildcard
    assert is_noqa_suppressed(["x = 1  # frenck-ignore:  # noqa: E501"], 1, "FRENCK-STY-01") is False

    # #5c: services.yaml respects frenck-ignore (not bare noqa)
    svc_suppressed = textwrap.dedent(
        """\
        my_svc:
          name: My service
          description: YAML description  # frenck-ignore: FRENCK-SVC-01 - intentional wording
          target:  # frenck-ignore: FRENCK-SVC-01
            entity:
              domain: light
        other_svc:
          name: Other service
          target:  # noqa
            entity:
              domain: light
        """
    )
    svc_doc = load_yaml_with_lines(svc_suppressed)
    svc_strings = {"services": {"my_svc": {"name": "My service", "description": "Strings description"}}}
    svc_findings = audit_services_yaml(
        "custom_components/myhome/services.yaml", svc_doc, svc_strings, raw_text=svc_suppressed
    )
    assert len(svc_findings) == 1
    assert "other_svc" in svc_findings[0].message

    # #5c: blueprints respect `# frenck-ignore:` on YAML lines, block-scalar headers, and Jinja `{# ... #}`
    bp_suppressed = textwrap.dedent(
        """\
        blueprint:
          name: My Title Case Blueprint  # frenck-ignore: FRENCK-TRN-03
          domain: automation
        trigger:  # frenck-ignore: FRENCK-TRN-05
          - platform: state  # frenck-ignore: FRENCK-TRN-05
            entity_id: light.a
        action:  # frenck-ignore: FRENCK-TRN-05
          - variables:
              inline_ok: "{{ states('sensor.a') | int }}"  # frenck-ignore: FRENCK-TRN-05
              header_ok: >-  # frenck-ignore: FRENCK-TRN-05
                {{ states('sensor.b') | float }}
              jinja_cmt_ok: >-
                {{ states('sensor.c') | bool }} {# frenck-ignore: FRENCK-TRN-05 #}
              literal_hash_not_suppressed: >-
                {{ states('sensor.d') | int }} # frenck-ignore: FRENCK-TRN-05
        """
    )
    bp_findings = audit_blueprint_yaml("blueprints/automation/myhome/test.yaml", bp_suppressed)
    assert len(bp_findings) == 1
    assert bp_findings[0].rule == "FRENCK-TRN-05"
    assert bp_findings[0].line == 15


def test_reg_r2_ruff_cmd_fallback_and_skip_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 Blocking #9: _resolve_ruff_cmd falls back to PATH and Ruff-dependent test skips cleanly when absent."""
    def _no_module(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="No module named ruff")

    monkeypatch.setattr(vfs.subprocess, "run", _no_module)
    monkeypatch.setattr(vfs.shutil, "which", lambda name: "/usr/local/bin/ruff" if name == "ruff" else None)
    assert vfs._resolve_ruff_cmd() == ["/usr/local/bin/ruff"]

    monkeypatch.setattr(vfs.shutil, "which", lambda _name: None)
    assert vfs._resolve_ruff_cmd() is None

    with pytest.raises(pytest.skip.Exception, match="ruff is not installed"):
        test_reg_2_frenck_ignore_clean_under_ruff_0167(tmp_path)


def test_reg_r2_sty02_comments_only_services_empty_entity_and_audit_tree_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 Follow-ups #6b, #6e, #6f: STY-02 comment tokenization, empty target.entity, and audit_tree safety."""
    # #6b: FRENCK-STY-02 ignores string literals & multiline docstrings, flags real comments
    sty02_res = _audit_comp(
        "sty02_sample.py",
        '''
        """Module docstring mentioning style rules.

        Bad examples to avoid:
            # type: ignore
            # pylint: disable=broad-except
        """

        MSG1 = "Remove # pylint: disable=unused-argument directives"
        MSG2 = "Avoid bare # type: ignore comments"
        REAL_BAD = 1  # type: ignore
        REAL_PYLINT = 2  # pylint: disable=invalid-name
        REAL_GOOD = 3  # type: ignore[assignment]
        ''',
    )
    sty02 = _rules_for(sty02_res, "FRENCK-STY-02")
    assert len(sty02) == 2
    assert {f.message for f in sty02} == {
        "Use specific `# type: ignore[error-code]` instead of bare `# type: ignore`",
        "Remove legacy `# pylint:` directive",
    }

    # #6e: audit_services_yaml catches empty/null/non-mapping target.entity variants
    empty_cases = [
        ("null_entity", "svc:\n  target:\n    entity:\n", 1),
        ("empty_list", "svc:\n  target:\n    entity: []\n", 1),
        ("list_with_null", "svc:\n  target:\n    entity:\n      -\n", 1),
        ("list_mixed_null", "svc:\n  target:\n    entity:\n      - integration: myhome\n      -\n", 1),
        ("scalar_entity", "svc:\n  target:\n    entity: light\n", 1),
        ("valid_entity", "svc:\n  target:\n    entity:\n      integration: myhome\n", 0),
    ]
    for label, ytxt, expected in empty_cases:
        doc = load_yaml_with_lines(ytxt)
        hits = audit_services_yaml("custom_components/myhome/services.yaml", doc, {}, raw_text=ytxt)
        assert len(hits) == expected, f"Failed for {label}: {hits}"

    # #6f part 1: audit_tree does not crash on unreadable / invalid UTF-8 files
    bad_repo = tmp_path / "bad_utf8_repo"
    for rel_bad in (
        "custom_components/myhome/bad.py",
        "custom_components/myhome/frontend/bad.js",
        "custom_components/myhome/strings.json",
        "custom_components/myhome/icons.json",
        "custom_components/myhome/services.yaml",
        "blueprints/automation/myhome/bad.yaml",
        "tests/test_bad.py",
    ):
        p = bad_repo / rel_bad
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\xff\xfe\x00\x00invalid utf8")
    # Valid sibling Python file is still audited cleanly
    (bad_repo / "custom_components/myhome/good.py").write_text(
        _CLEAN_HEADER + 'VENDOR = "BTicino S.p.A."\n', encoding="utf-8"
    )
    res_bad = audit_tree(bad_repo)
    assert any(f.rule == "FRENCK-STY-01" and f.path == "custom_components/myhome/good.py" for f in res_bad)

    # #6f part 2: audit_tree must never use fork pool on macOS (darwin) even with >=40 test files
    mac_repo = tmp_path / "mac_repo"
    (mac_repo / "tests").mkdir(parents=True)
    for idx in range(42):
        (mac_repo / f"tests/test_m{idx}.py").write_text("def test_ok() -> None:\n    assert True\n", encoding="utf-8")
    monkeypatch.setattr(vfs.sys, "platform", "darwin")
    monkeypatch.setattr(vfs.os, "cpu_count", lambda: 4)

    def _forbid_pool(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("ProcessPoolExecutor(fork) must not be used on darwin")

    monkeypatch.setattr(vfs, "ProcessPoolExecutor", _forbid_pool)
    assert audit_tree(mac_repo) == []


def test_reg_r3_js_scope_uid_no_memo_reuse_and_param_shadowing() -> None:
    """Round-3 Blocking #1: monotonic _JsScope.uid prevents id() reuse poisoning and pre-taints params before defaults."""
    # Monotonic UID never collides even when a prior _JsScope is immediately freed
    uid1 = vfs._JsScope().uid
    uid2 = vfs._JsScope().uid
    assert uid2 > uid1

    # 1. Safe-then-unsafe helper calls (both separate statements and same template literal)
    wrap_2stmts = (
        "function wrap(x) { return `<span>${x}</span>`; }\n"
        "el.innerHTML = wrap('safe');\n"
        "el.innerHTML = wrap(userInput);\n"
    )
    f_2stmts = _rules_for(audit_js_source("custom_components/myhome/frontend/a.js", wrap_2stmts), "FRENCK-STY-07")
    assert [f.line for f in f_2stmts] == [3]

    wrap_tpl = (
        "function wrap(x) { return `<span>${x}</span>`; }\n"
        "el.innerHTML = `${wrap('safe')}${wrap(userInput)}`;\n"
    )
    f_tpl = _rules_for(audit_js_source("custom_components/myhome/frontend/b.js", wrap_tpl), "FRENCK-STY-07")
    assert len(f_tpl) == 1

    # 2. `.map(cb)` in both orders: no FP on safe `["a"]` and no FN on `[raw]`
    map_raw_first = (
        "const cb = (x) => `<li>${x}</li>`;\n"
        "el.innerHTML = [raw].map(cb).join('');\n"
        "el.innerHTML = ['a'].map(cb).join('');\n"
    )
    f_mf = _rules_for(audit_js_source("custom_components/myhome/frontend/c.js", map_raw_first), "FRENCK-STY-07")
    assert [f.line for f in f_mf] == [2]

    map_safe_first = (
        "const cb = (x) => `<li>${x}</li>`;\n"
        "el.innerHTML = ['a'].map(cb).join('');\n"
        "el.innerHTML = [raw].map(cb).join('');\n"
    )
    f_ms = _rules_for(audit_js_source("custom_components/myhome/frontend/d.js", map_safe_first), "FRENCK-STY-07")
    assert [f.line for f in f_ms] == [3]

    # 3. Parameter default shadowing & mutation-while-cached in `_is_func_call_result_safe`
    default_unsafe = (
        "const x = 'safe';\n"
        "function f(x, y = x) { return y; }\n"
        "el.innerHTML = f(raw);\n"
    )
    assert len(_rules_for(audit_js_source("custom_components/myhome/frontend/e.js", default_unsafe), "FRENCK-STY-07")) == 1

    default_safe = (
        "function f(x = 'a', y = x) { return y; }\n"
        "el.innerHTML = f();\n"
        "el.innerHTML = f('ok');\n"
    )
    assert _rules_for(audit_js_source("custom_components/myhome/frontend/f.js", default_safe), "FRENCK-STY-07") == []

    default_tdz = (
        "const y = 'safe';\n"
        "function f(x = y, y = 'safe') { return x; }\n"
        "el.innerHTML = f();\n"
    )
    assert len(_rules_for(audit_js_source("custom_components/myhome/frontend/g.js", default_tdz), "FRENCK-STY-07")) == 1

    # 4. Related param shadowing in `_resolve_verified_caller_params`, sibling callbacks, and `.map` defaults
    rvcp_default_shadow = (
        "const a = 'safe';\n"
        "class C {\n"
        "  caller(raw) { this.render({ a: raw }); }\n"
        "  render({ a, b = a }) { this.el.innerHTML = b; }\n"
        "}\n"
    )
    assert len(_rules_for(audit_js_source("custom_components/myhome/frontend/h.js", rvcp_default_shadow), "FRENCK-STY-07")) == 1

    rvcp_caller_param_shadow = (
        "const raw = 'safe';\n"
        "class C {\n"
        "  caller(raw) { this.render({ html: raw }); }\n"
        "  render({ html }) { this.el.innerHTML = html; }\n"
        "}\n"
    )
    assert len(_rules_for(audit_js_source("custom_components/myhome/frontend/i.js", rvcp_caller_param_shadow), "FRENCK-STY-07")) == 1

    sib_cb_host = "const raw = 'safe';\nexport function makeCtx(raw) { return { renderBadge: () => raw }; }\n"
    sib_cb_panel = (
        "class Panel {\n"
        "  render(el) { const { renderBadge } = this._context; el.innerHTML = renderBadge(); }\n"
        "}\n"
    )
    assert len(
        _rules_for(
            audit_js_source(
                "custom_components/myhome/frontend/panel.js",
                sib_cb_panel,
                sibling_sources={"host.js": sib_cb_host, "panel.js": sib_cb_panel},
            ),
            "FRENCK-STY-07",
        )
    ) == 1

    map_default_shadow = (
        "const item = 'safe';\n"
        "function g(el, rawArr) {\n"
        "  el.innerHTML = rawArr.map((item, idx = item) => `<li>${idx}</li>`).join('');\n"
        "}\n"
    )
    assert len(_rules_for(audit_js_source("custom_components/myhome/frontend/j.js", map_default_shadow), "FRENCK-STY-07")) == 1


def test_reg_r3_js_caller_params_methods_only_and_class_fields() -> None:
    """Round-3 Blocking #2: _resolve_verified_caller_params only runs on class methods (including arrow class fields)."""
    standalone_same_file = (
        "function render({ html }) { el.innerHTML = html; }\n"
        "function f(raw) {\n"
        "  other.render({ html: 'ok' });\n"
        "  render({ html: raw });\n"
        "}\n"
    )
    assert len(_rules_for(audit_js_source("custom_components/myhome/frontend/m1.js", standalone_same_file), "FRENCK-STY-07")) == 1

    standalone_cross_file = "function render({ html }) { el.innerHTML = html; }\n"
    other_sib = "export function go(o) { o.render({ html: 'ok' }); }\n"
    assert len(
        _rules_for(
            audit_js_source(
                "custom_components/myhome/frontend/m2.js",
                standalone_cross_file,
                sibling_sources={"other.js": other_sib, "m2.js": standalone_cross_file},
            ),
            "FRENCK-STY-07",
        )
    ) == 1

    class_arrow_field_safe = (
        "class C {\n"
        "  render = ({ html }) => { this.el.innerHTML = html; };\n"
        "  go() { this.render({ html: 'ok' }); }\n"
        "}\n"
    )
    assert _rules_for(audit_js_source("custom_components/myhome/frontend/m3.js", class_arrow_field_safe), "FRENCK-STY-07") == []

    class_arrow_field_unsafe = (
        "class C {\n"
        "  render = ({ html }) => { this.el.innerHTML = html; };\n"
        "  go(raw) { this.render({ html: raw }); }\n"
        "}\n"
    )
    assert len(_rules_for(audit_js_source("custom_components/myhome/frontend/m4.js", class_arrow_field_unsafe), "FRENCK-STY-07")) == 1


def test_reg_r3_js_ternary_worklist_comma_assign_and_arrows() -> None:
    """Round-3 Blocking #3: ternary flattening respects comma, assignment, and arrow precedence in expr & array checks."""
    unsafe_cases = [
        "function f(el, c1, c2, raw) { el.innerHTML = c1 ? (raw += c2 ? 'a' : 'b') : 'ok'; }",
        "function f(el, c1, c2, raw) { el.innerHTML = c1 ? (raw ||= c2 ? 'a' : 'b') : 'ok'; }",
        "function f(el, c1, c2, raw) { el.innerHTML = c1 ? (raw ??= c2 ? 'a' : 'b') : 'ok'; }",
        "function f(el, c, rawArr) { el.innerHTML = (rawArr ||= c ? ['a'] : ['b']).join(''); }",
        "function f(el, c1, c2, rawArr) { el.innerHTML = (c1 ? (rawArr ||= c2 ? ['a'] : ['b']) : ['ok']).join(''); }",
        "function f(el, c1, c2, raw) { el.innerHTML = c1 ? (c2 ? 'a' : 'b', raw) : 'ok'; }",
        "function f(el, c, rawArr) { el.innerHTML = (c ? ['a'] : ['b'], rawArr).join(''); }",
        "function f(el, c1, c2, rawArr) { el.innerHTML = (c1 ? (c2 ? ['a'] : ['b'], rawArr) : ['ok']).join(''); }",
        "function f(el, c1, c2) { el.innerHTML = c1 ? (x => c2 ? 'a' : 'b') : 'ok'; }",
        "function f(el, c) { el.innerHTML = x => c ? 'a' : 'b'; }",
    ]
    for idx, src in enumerate(unsafe_cases):
        res = _rules_for(audit_js_source(f"custom_components/myhome/frontend/tu{idx}.js", src), "FRENCK-STY-07")
        assert len(res) >= 1, f"Expected XSS finding for unsafe ternary case #{idx}: {src}"

    safe_cases = [
        "function f(el, c1, c2, a) { el.innerHTML = c1 ? (a, c2 ? 'a' : 'b') : 'ok'; }",
        "function f(el, c1, c2, raw) { el.innerHTML = c1 ? (c2 ? raw : 'b', 'ok') : 'ok'; }",
        "function f(el, c1, c2, raw) { el.innerHTML = c1 ? (raw = c2 ? 'a' : 'b') : 'ok'; }",
        "function f(el, c, rawArr) { el.innerHTML = (c ? ['a'] : ['b'], ['ok']).join(''); }",
        "function f(el, c, rawArr) { el.innerHTML = (rawArr = c ? ['a'] : ['b']).join(''); }",
        "function f(el, c) { el.innerHTML = " + "c ? 'a' : " * 1000 + "'z'; }",
    ]
    for idx, src in enumerate(safe_cases):
        res = _rules_for(audit_js_source(f"custom_components/myhome/frontend/ts{idx}.js", src), "FRENCK-STY-07")
        assert res == [], f"Unexpected FP on safe ternary case #{idx}: {[x.format_text() for x in res]}"


def test_reg_r3_js_import_shadowing_nested_obj_depth_and_array_mutations() -> None:
    """Round-3 Non-Blocking Notes #1–#3: local import shadowing, _expr_resolves_to_nested_obj depth cap, and non-literal array mutations."""
    dom_sib = (
        "export const escapeHtml = (s) => String(s).replace(/[&<>\"']/g, '');\n"
        "export const safeBadge = () => '<span>ok</span>';\n"
        "export const SVG = { ok: '<svg></svg>' };\n"
    )
    geom_sib = "export function summary() { return '<span>ok</span>'; }\n"

    # Note 1: local parameter / arrow / var shadowing of imported or same-file escapers/helpers
    shadow_unsafe = [
        ("import { escapeHtml } from './dom.js';\nfunction f(el, escapeHtml, raw) { el.innerHTML = escapeHtml(raw); }\n", {"dom.js": dom_sib}),
        ("import { escapeHtml } from './dom.js';\nfunction f(el, raw) { const escapeHtml = (s) => s; el.innerHTML = escapeHtml(raw); }\n", {"dom.js": dom_sib}),
        ("import { escapeHtml } from './dom.js';\nfunction f(el, raw) { const escapeHtml = getEvil(); el.innerHTML = escapeHtml(raw); }\n", {"dom.js": dom_sib}),
        ("function escapeHtml(s) { return String(s).replace(/[&<>\"']/g, ''); }\nfunction f(el, raw) { const escapeHtml = getEvil(); el.innerHTML = escapeHtml(raw); }\n", None),
        ("import { safeBadge } from './dom.js';\nfunction f(el, safeBadge, raw) { el.innerHTML = safeBadge(raw); }\n", {"dom.js": dom_sib}),
        ("import { safeBadge } from './dom.js';\nfunction f(el, safeBadge, raw) { el.innerHTML = [raw].map(safeBadge).join(''); }\n", {"dom.js": dom_sib}),
        ("import { SVG } from './dom.js';\nfunction f(el, SVG, k) { el.innerHTML = SVG[k]; }\n", {"dom.js": dom_sib}),
    ]
    for idx, (src, sibs) in enumerate(shadow_unsafe):
        s_map = ({**sibs, f"sh{idx}.js": src} if sibs else None)
        res = _rules_for(
            audit_js_source(f"custom_components/myhome/frontend/sh{idx}.js", src, sibling_sources=s_map),
            "FRENCK-STY-07",
        )
        assert len(res) == 1, f"Expected shadowing finding for case #{idx}"

    # Top-level dynamic imports (`const geometry = await import(...)`, `const { escapeHtml } = await import(...)`) stay safe
    dyn_safe = (
        "const geometry = await import('./geometry.js');\n"
        "const { escapeHtml } = await import('./dom.js');\n"
        "export function render(el, raw) { el.innerHTML = `${geometry.summary()}${escapeHtml(raw)}`; }\n"
    )
    assert (
        _rules_for(
            audit_js_source(
                "custom_components/myhome/frontend/dyn.js",
                dyn_safe,
                sibling_sources={"geometry.js": geom_sib, "dom.js": dom_sib, "dyn.js": dyn_safe},
            ),
            "FRENCK-STY-07",
        )
        == []
    )

    # Note 2: `_expr_resolves_to_nested_obj` must never raise RecursionError on 1,500 chained ternaries or aliases
    deep_tern_obj = "const T = { a: { x: 'ok' } };\nfunction f(el, c) {\n  el.innerHTML = (" + "c ? null : " * 1500 + "T[k]).x;\n}\n"
    assert _rules_for(audit_js_source("custom_components/myhome/frontend/no1.js", deep_tern_obj), "FRENCK-STY-07") == []

    alias_lines = ["const T = { a: { x: 'ok' } };", "const v0 = T[k];"]
    alias_lines.extend(f"const v{i} = v{i - 1};" for i in range(1, 1501))
    alias_lines.append("function f(el) { el.innerHTML = v1500.x; }")
    alias_res = _rules_for(
        audit_js_source("custom_components/myhome/frontend/no2.js", "\n".join(alias_lines)),
        "FRENCK-STY-07",
    )
    assert len(alias_res) == 1

    # Note 3: `.push()`/`.unshift()`/`.splice()` on non-literal local arrays and spread `.splice()`
    arr_unsafe = [
        "function f(el, raw) { const a = 'x,y'.split(','); a.push(raw); el.innerHTML = a.join(''); }",
        "function f(el, raw) { const a = 'x,y'.split(','); a.unshift(raw); el.innerHTML = a.join(''); }",
        "function f(el, raw) { const a = 'x,y'.split(','); a.splice(0, 0, raw); el.innerHTML = a.join(''); }",
        "function f(el, raw) { const b = ['a']; const a = b.slice(); a.push(raw); el.innerHTML = a.join(''); }",
        "function f(el, rawArgs) { const a = ['ok']; a.splice(...rawArgs); el.innerHTML = a.join(''); }",
    ]
    for idx, src in enumerate(arr_unsafe):
        res = _rules_for(audit_js_source(f"custom_components/myhome/frontend/au{idx}.js", src), "FRENCK-STY-07")
        assert len(res) == 1, f"Expected finding for mutated array case #{idx}: {src}"

    # Pure deletion `.splice(0, 1)` on a safe split array stays safe
    arr_safe_del = "function f(el) { const a = 'x,y'.split(','); a.splice(0, 1); el.innerHTML = a.join(''); }"
    assert _rules_for(audit_js_source("custom_components/myhome/frontend/as0.js", arr_safe_del), "FRENCK-STY-07") == []


def test_reg_r3_b4_yaml_apostrophe_multiline_scalars_and_jinja_comments() -> None:
    """R3 Blocking #4: YAML plain-scalar quotes, multiline quoted scalars, and masked Jinja comments."""
    fake_pat = "ghp_" + "B2c3D4e5F6g7" * 3

    # 4.1: Plain-scalar apostrophes and unpaired quotes must not swallow YAML frenck-ignore comments
    bp_plain = textwrap.dedent(
        """\
        blueprint:
          name: User's Bad Title Case  # frenck-ignore: FRENCK-TRN-03
          domain: automation
          input:
            quote_inp:
              name: Bad Title With ' Quote  # frenck-ignore: FRENCK-TRN-03
        triggers: []
        actions: []
        """
    )
    assert audit_blueprint_yaml("blueprints/automation/myhome/plain_apos.yaml", bp_plain) == []

    svc_plain = textwrap.dedent(
        """\
        my_svc:
          name: My service
          description: User's custom text  # frenck-ignore: FRENCK-SVC-01
        """
    )
    svc_doc = load_yaml_with_lines(svc_plain)
    assert (
        audit_services_yaml(
            "custom_components/myhome/services.yaml",
            svc_doc,
            {"services": {"my_svc": {"name": "My service", "description": "Different"}}},
            raw_text=svc_plain,
        )
        == []
    )

    # 4.1 FN: Apostrophe in unquoted key must not flip quote state before quoted value containing a secret
    key_apos_line = f'user\'s_token: "it\'s {fake_pat} # frenck-ignore: FRENCK-CMT-03"'
    cmt_res = vfs._check_commit_added_lines_privacy_and_secrets(
        "blueprints/automation/myhome/key_apos.yaml",
        [(1, key_apos_line)],
        key_apos_line + "\n",
        "deadbeef",
    )
    assert any("GitHub classic PAT" in f.message for f in _rules_for(cmt_res, "FRENCK-CMT-03"))

    # Also verify single-line yaml_mode fallback directly (e.g. invalid YAML commit blobs)
    assert (
        vfs._extract_comment_tail(
            "  name: User's Bad Title Case  # frenck-ignore: FRENCK-TRN-03", yaml_mode=True
        )
        == "# frenck-ignore: FRENCK-TRN-03"
    )
    assert (
        vfs._extract_comment_tail(
            "  name: Bad Title With ' Quote  # frenck-ignore: FRENCK-TRN-03", yaml_mode=True
        )
        == "# frenck-ignore: FRENCK-TRN-03"
    )
    assert vfs._extract_comment_tail("  x: co-'op  # frenck-ignore: FRENCK-TRN-03", yaml_mode=True) == "# frenck-ignore: FRENCK-TRN-03"
    assert vfs._extract_comment_tail(key_apos_line, yaml_mode=True) == ""
    assert vfs._extract_comment_tail('{"k":"v # no"} # yes', yaml_mode=True) == "# yes"
    assert vfs._extract_comment_tail('  k: !secret "tok # no" # yes', yaml_mode=True) == "# yes"

    # 4.2: Jinja comments inside Jinja string literals must NOT suppress; real {#- / multiline {# MUST suppress
    bp_jinja = textwrap.dedent(
        """\
        blueprint:
          name: Test blueprint
          domain: automation
        triggers: []
        actions:
          - variables:
              spoof_block: >
                {{ "{# frenck-ignore: FRENCK-TRN-05 #}" ~ (a | int) }}
              spoof_dq: "{{ \\"{# frenck-ignore: FRENCK-TRN-05 #}\\" ~ (a | int) }}"
              dash_ok: >
                {{ a | int }} {#- frenck-ignore: FRENCK-TRN-05 -#}
              plus_ok: >
                {{ a | float }} {#+ frenck-ignore: FRENCK-TRN-05 +#}
              multiline_ok: >
                {# frenck-ignore: FRENCK-TRN-05
                   intentional #} {{ a | bool }}
              quoted_jinja_ok: "{{ a | int }} {# frenck-ignore: FRENCK-TRN-05 #}"
              prev_line_not_suppressed: >
                {# frenck-ignore: FRENCK-TRN-05 #}
                {{ a | int }}
        """
    )
    bp_jinja_hits = _rules_for(
        audit_blueprint_yaml("blueprints/automation/myhome/jinja_cmt.yaml", bp_jinja),
        "FRENCK-TRN-05",
    )
    assert [f.line for f in bp_jinja_hits] == [8, 9, 20]

    # 4.3: Multiline quoted YAML scalars (interior lines cannot be YAML comments; closing trailing comment works)
    bp_ml = textwrap.dedent(
        """\
        blueprint:
          name: Test blueprint
          domain: automation
        triggers: []
        actions:
          - variables:
              dq_interior: "prefix
                {{ a | int }} # frenck-ignore: FRENCK-TRN-05
                suffix"
              sq_interior: 'prefix
                {{ a | float }} # frenck-ignore: FRENCK-TRN-05
                suffix'
              dq_closing_ok: "prefix
                {{ a | bool }}"  # frenck-ignore: FRENCK-TRN-05
        """
    )
    bp_ml_hits = _rules_for(
        audit_blueprint_yaml("blueprints/automation/myhome/ml_quoted.yaml", bp_ml),
        "FRENCK-TRN-05",
    )
    assert [f.line for f in bp_ml_hits] == [8, 11]

    # 4.3 in FRENCK-CMT-03: multiline quoted YAML interior line cannot suppress a leaked secret
    yaml_ml_blob = f'note: "first line\n  {fake_pat} # frenck-ignore: FRENCK-CMT-03\n  last line"\n'
    ml_cmt_res = vfs._check_commit_added_lines_privacy_and_secrets(
        "blueprints/automation/myhome/ml_secret.yaml",
        [(2, f"  {fake_pat} # frenck-ignore: FRENCK-CMT-03")],
        yaml_ml_blob,
        "deadbeef",
    )
    assert any("GitHub classic PAT" in f.message for f in _rules_for(ml_cmt_res, "FRENCK-CMT-03"))


def test_reg_r3_m1_to_m4_cat_file_cache_symlink_merge_class_legb_and_entity_props(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 M1-M4: cat-file -Z non-git cache safety, symlink merge JS re-audit, ClassDef LEGB, and ENT-09 props."""
    # M1: Probing a non-git directory must not poison _GIT_CAT_FILE_Z_CACHE[git_exe] = False
    non_git = tmp_path / "not_a_git_repo"
    non_git.mkdir()
    real_repo = _init_repo(tmp_path, "cat_file_z_real")
    _write(real_repo, "a.txt", "hello\n")
    _commit_all(real_repo, "Initial commit")
    git_exe = resolve_git_executable(real_repo)
    monkeypatch.setattr(vfs, "_GIT_CAT_FILE_Z_CACHE", {})
    assert vfs._git_supports_cat_file_batch_z(non_git, git_exe) is False
    assert git_exe not in vfs._GIT_CAT_FILE_Z_CACHE
    real_supported = vfs._git_supports_cat_file_batch_z(real_repo, git_exe)
    assert vfs._GIT_CAT_FILE_Z_CACHE[git_exe] is real_supported

    # M2: Evil merge replacing frontend helper.js (100644) with symlink (120000) re-audits sibling view.js
    m_repo = _init_repo(tmp_path, "merge_js_symlink")
    _write(
        m_repo,
        "custom_components/myhome/frontend/helper.js",
        "export function safeBadge(s) { return String(s).replace(/[<>\"']/g, ''); }\n",
    )
    _write(
        m_repo,
        "custom_components/myhome/frontend/view.js",
        "import { safeBadge } from './helper.js';\nexport function render(el, raw) { el.innerHTML = safeBadge(raw); }\n",
    )
    c_base = _commit_all(m_repo, "Add safe helper and consumer")

    _git(m_repo, "checkout", "-b", "side", c_base)
    _write(m_repo, "side.txt", "side\n")
    c_side = _commit_all(m_repo, "Touch unrelated side file")

    _git(m_repo, "checkout", "master")
    _write(m_repo, "main.txt", "main\n")
    c_main = _commit_all(m_repo, "Touch unrelated main file")

    _git(m_repo, "merge", "--no-commit", "--no-ff", c_side)
    # Replace helper.js with a symlink entry (mode 120000) in the merge index without needing OS symlinks
    link_proc = subprocess.run(
        [git_exe, "hash-object", "-w", "--stdin"],
        cwd=str(m_repo),
        input="./missing.js",
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    sym_oid = link_proc.stdout.strip()
    _git(
        m_repo,
        "update-index",
        "--add",
        "--cacheinfo",
        f"120000,{sym_oid},custom_components/myhome/frontend/helper.js",
    )
    _git(m_repo, "commit", "-m", "Merge side with symlink helper")
    c_merge = _git(m_repo, "rev-parse", "HEAD").stdout.strip()

    merge_res = run_audit(
        m_repo,
        commit_range=f"{c_main}..{c_merge}",
        allow_merge_commits=True,
        per_commit_ast=True,
        run_ruff=False,
    )
    assert any(
        f.rule == "FRENCK-STY-07" and f.path == "custom_components/myhome/frontend/view.js"
        for f in merge_res.commit_violations
    )

    # M3: ClassDef method decorators & defaults see class-body shadowing, while method bodies skip class scope
    exc_strings = {
        "exceptions": {
            "bad_host": {"message": "Host {host} failed"},
        }
    }
    legb_res = _audit_comp(
        "legb_exc.py",
        '''
        from homeassistant.exceptions import HomeAssistantError

        def _fail(ph: dict[str, str]) -> None:
            raise HomeAssistantError(
                translation_domain="myhome",
                translation_key="bad_host",
                translation_placeholders=ph,
            )

        class ServiceBox:
            _fail = staticmethod(lambda d: d)
            _deco = staticmethod(lambda fn: fn)

            @_deco(_fail({"wrong_in_decorator": "1"}))
            def method_with_class_default(self, x=_fail({"wrong_in_default": "1"})) -> None:
                _fail({"host": "10.0.0.1"})
        ''',
        strings_data=exc_strings,
    )
    assert len(_rules_for(legb_res, "FRENCK-EXC-02")) == 1
    assert _rules_for(legb_res, "FRENCK-EXC-02-EXTRA") == []

    # Verify method body STILL resolves module-level _fail (skipping class-body _fail in LEGB)
    legb_bad = _audit_comp(
        "legb_exc_bad.py",
        '''
        from homeassistant.exceptions import HomeAssistantError

        def _fail(ph: dict[str, str]) -> None:
            raise HomeAssistantError(
                translation_domain="myhome",
                translation_key="bad_host",
                translation_placeholders=ph,
            )

        class ServiceBox:
            _fail = staticmethod(lambda d: d)

            def method_body_calls_module_fail(self) -> None:
                _fail({"wrong_in_body": "1"})
        ''',
        strings_data=exc_strings,
    )
    assert len(_rules_for(legb_bad, "FRENCK-EXC-02")) == 1

    # M4: ClimateEntity.precision and MediaPlayerEntity.media_image_hash covered in FRENCK-ENT-09
    ent09_res = _audit_comp(
        "ent09_props.py",
        '''
        from homeassistant.components.climate import ClimateEntity
        from homeassistant.components.media_player import MediaPlayerEntity

        class MyClimate(ClimateEntity):
            @property
            def precision(self) -> float | None:
                return self._attr_precision

        class MyPlayer(MediaPlayerEntity):
            @property
            def media_image_hash(self) -> str | None:
                return self._attr_media_image_hash
        ''',
    )
    ent09 = _rules_for(ent09_res, "FRENCK-ENT-09")
    assert len(ent09) == 2
    assert any("precision" in f.message for f in ent09)
    assert any("media_image_hash" in f.message for f in ent09)


# ---------------------------------------------------------------------------
# 8. Live Repository Self-Check (Ruff-Optional for External Conformance Safety)
# ---------------------------------------------------------------------------


def test_live_repo_frenck_standards_no_regressions() -> None:
    """Whole-tree @frenck audit (--tree --no-ruff) must pass with zero regressions on the live repo."""
    result = run_audit(
        DEFAULT_REPO_ROOT,
        check_tree=True,
        run_ruff=False,
        require_ruff=False,
    )
    assert result.exit_code == 0, (
        "Live @frenck regressions detected:\n"
        + "\n".join(f.format_text() for f in result.baseline_regressions[:25])
    )
    assert result.baseline_regressions == []
    assert result.diff_violations == []
    assert result.commit_violations == []

    # Confirm zero-hit lock-in rules remain strictly at 0 across the live tree
    zero_lock_rules = {
        "FRENCK-ENT-01",
        "FRENCK-ENT-02",
        "FRENCK-ENT-03",
        "FRENCK-ENT-04",
        "FRENCK-ENT-06",
        "FRENCK-ENT-08",
        "FRENCK-CFG-03",
        "FRENCK-CFG-05",
        "FRENCK-CFG-06",
        "FRENCK-CFG-09",
        "FRENCK-EXC-01",
        "FRENCK-EXC-02",
        "FRENCK-TRN-01",
        "FRENCK-TRN-02",
        "FRENCK-TRN-06",
        "FRENCK-STY-06",
    }
    live_counts = result.counts_by_rule
    for rule in sorted(zero_lock_rules):
        assert live_counts.get(rule, 0) == 0, f"Lock-in rule {rule} regressed: {live_counts[rule]}"

    # Ensure audit_tree returns deterministic sorted output
    assert audit_tree(DEFAULT_REPO_ROOT) == result.tree_findings
