"""Comprehensive unit, git-history, CLI, and live self-check tests for verify_frenck_standards.py."""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from pathlib import Path

import pytest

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
    """Verify inline # noqa: FRENCK-..., # noqa: FRENCK, base-prefix, and extra code suppression."""
    lines = [
        "x = 1  # noqa: FRENCK-STY-01",
        "y = 2  # noqa: FRENCK",
        "z = 3  # noqa: FRENCK-EXC-02",
        "w = 4  # noqa: PLC0415",
        "clean = 5",
    ]
    assert is_noqa_suppressed(lines, 1, "FRENCK-STY-01") is True
    assert is_noqa_suppressed(lines, 1, "FRENCK-STY-02") is False
    assert is_noqa_suppressed(lines, 2, "FRENCK-CFG-08") is True
    assert is_noqa_suppressed(lines, 3, "FRENCK-EXC-02-EXTRA") is True
    assert is_noqa_suppressed(lines, 4, "FRENCK-STY-04", ("PLC0415",)) is True
    assert is_noqa_suppressed(lines, 5, "FRENCK-STY-01") is False

    suppressed = _audit_comp(
        "const.py",
        """
        VENDOR = "BTicino S.p.A."  # noqa: FRENCK-STY-01
        VENDOR_TWO = "BTicino S.p.A."  # noqa: FRENCK
        """,
    )
    assert _rules_for(suppressed, "FRENCK-STY-01") == []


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
