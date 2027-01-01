"""Fixtures for MyHOME tests using pytest-homeassistant-custom-component."""
import asyncio
import contextlib
import importlib
import importlib.util
import json
import logging
import os
import platform
import re
import subprocess
import sys
import warnings
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

# Python 3.13 compatibility for pytest-homeassistant-custom-component:
# In Python 3.13, HassEventLoopPolicy.get_event_loop() raises RuntimeError when
# the loop is cleared after each test while enable_event_loop_debug autouse fixture
# calls asyncio.get_event_loop().set_debug(True).
try:
    import pytest_homeassistant_custom_component.patch_recorder  # noqa: F401
except (ImportError, AssertionError):
    pass

try:
    from homeassistant.runner import HassEventLoopPolicy

    _orig_get_event_loop = HassEventLoopPolicy.get_event_loop

    def _safe_get_event_loop(self):
        try:
            return _orig_get_event_loop(self)
        except RuntimeError:
            loop = self.new_event_loop()
            self.set_event_loop(loop)
            return loop

    HassEventLoopPolicy.get_event_loop = _safe_get_event_loop
except ImportError:
    pass

_OWND_REPO_URL = "https://github.com/OpenWebNet-HA/OWNd.git"
_OWND_DEFAULT_BRANCHES = frozenset({"master", "main"})
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _has_paired_ownd_branch(branch: str) -> bool:
    """Return True if ``branch`` is a safe non-default branch present on OpenWebNet-HA/OWNd."""
    candidate = branch.strip()
    if (
        not candidate
        or candidate in _OWND_DEFAULT_BRANCHES
        or ".." in candidate
        or not _SAFE_BRANCH_RE.fullmatch(candidate)
    ):
        return False
    try:
        res = subprocess.run(
            ["git", "ls-remote", "--heads", _OWND_REPO_URL, "--", f"refs/heads/{candidate}"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False
    if res.returncode != 0:
        return False
    expected_ref = f"refs/heads/{candidate}"
    return any(
        line.split("\t", 1)[1] == expected_ref
        for line in res.stdout.splitlines()
        if "\t" in line
    )


def _ha_constraint_args() -> list[str]:
    """Return ``['-c', path]`` when Home Assistant's ``package_constraints.txt`` exists."""
    try:
        import homeassistant

        constraints = os.path.join(
            os.path.dirname(os.path.abspath(homeassistant.__file__)),
            "package_constraints.txt",
        )
        if os.path.isfile(constraints):
            return ["-c", constraints]
    except Exception:
        pass
    return []


def _install_ownd_for_tests(
    manifest_path: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Install OWNd from a paired CI branch, the manifest.json pin, or master if unreleased."""
    active_env = os.environ if env is None else env
    in_ci = bool(active_env.get("GITHUB_ACTIONS"))
    constraint_args = _ha_constraint_args()
    if manifest_path is None:
        manifest_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "custom_components",
            "myhome",
            "manifest.json",
        )

    if in_ci:
        branch = (active_env.get("GITHUB_HEAD_REF") or active_env.get("GITHUB_REF_NAME") or "").strip()
        if _has_paired_ownd_branch(branch):
            target = f"git+{_OWND_REPO_URL}@{branch}"
            subprocess.check_call([
                sys.executable,
                "-m",
                "pip",
                "install",
                *constraint_args,
                "--upgrade",
                "--force-reinstall",
                target,
            ])
            return target

    reqs: list[str] = []
    if os.path.exists(manifest_path):
        with open(manifest_path, encoding="utf-8") as f:
            raw_reqs = json.load(f).get("requirements", [])
            if isinstance(raw_reqs, list):
                reqs = [str(req) for req in raw_reqs]

    if reqs:
        try:
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", *constraint_args, *reqs]
            )
            return reqs[0]
        except subprocess.CalledProcessError:
            if not in_ci:
                raise
    elif not in_ci:
        raise RuntimeError(f"No requirements found in {manifest_path}")

    fallback = f"git+{_OWND_REPO_URL}@master"
    non_ownd_reqs = [req for req in reqs if not req.startswith("OWNd")]
    subprocess.check_call([
        sys.executable,
        "-m",
        "pip",
        "install",
        *constraint_args,
        "--upgrade",
        "--force-reinstall",
        fallback,
        *non_ownd_reqs,
    ])
    return fallback


# Ensure required integration dependencies declared in manifest.json are available in CI
if not os.environ.get("OWND_SMOKE_TEST"):
    try:
        import OWNd  # noqa: F401
        from OWNd.message import (  # noqa: F401
            OWNCenCommand,
            OWNHeatingCommand,
            OWNLightingCommand,
            OWNMessage,
            area_of_where,
            is_apl_address,
            normalize_where,
        )
        if not hasattr(OWNHeatingCommand, "central_status"):
            raise AttributeError("central_status not found on OWNHeatingCommand")
        if not hasattr(OWNLightingCommand, "get_hsv_color"):
            raise AttributeError("get_hsv_color not found on OWNLightingCommand")
        if not hasattr(OWNMessage, "is_zigbee"):
            raise AttributeError("is_zigbee not found on OWNMessage")
    except (ImportError, AttributeError):
        _install_ownd_for_tests()
        importlib.invalidate_caches()

        # Clean up any stray coverage data files generated by pip subprocesses
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for f_name in os.listdir(repo_root):
            if f_name == ".coverage" or f_name.startswith(".coverage."):
                try:
                    os.remove(os.path.join(repo_root, f_name))
                except OSError:
                    pass

# Ensure repository custom_components directory is discoverable even when
# pytest-homeassistant-custom-component redirects custom_components package path
try:
    import custom_components
    _repo_cc = os.path.abspath(
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "custom_components")
    )
    if hasattr(custom_components, "__path__") and _repo_cc not in custom_components.__path__:
        custom_components.__path__.insert(0, _repo_cc)
except ImportError:
    pass

import pytest  # noqa: E402
from homeassistant.core import State  # noqa: E402
from homeassistant.helpers import deprecation as ha_deprecation  # noqa: E402
from homeassistant.helpers import frame as ha_frame  # noqa: E402
from pytest_homeassistant_custom_component.syrupy import (  # noqa: E402
    ANY,
    HomeAssistantSnapshotExtension,
    HomeAssistantSnapshotSerializer,
)
from syrupy.assertion import SnapshotAssertion  # noqa: E402
from syrupy.types import SerializableData  # noqa: E402

try:
    from aiohttp.web_exceptions import NotAppKeyWarning
    warnings.filterwarnings("ignore", category=NotAppKeyWarning)
except ImportError:
    pass

def _bridge_phcc_restore_cache(common_mod, ha_rs, json_encoder, dt_util_mod) -> bool:
    """Bridge HA 2026.11+ RestoreStateData registry-ID indexing (core#183906) in-memory."""
    if not hasattr(ha_rs.RestoreStateData, "_async_load_stored_states") or hasattr(
        common_mod, "_mock_restore_cache"
    ):
        return False

    def _compat_mock_restore_cache(hass, states):
        data = ha_rs.async_get(hass)
        now = dt_util_mod.utcnow()
        stored_states = []
        for state, extra_data in states:
            restored_state = state.as_dict()
            restored_state = {
                **restored_state,
                "attributes": json.loads(
                    json.dumps(restored_state["attributes"], cls=json_encoder)
                ),
            }
            stored_states.append(
                {"state": restored_state, "extra_data": extra_data, "last_seen": now}
            )
        data._async_load_stored_states(stored_states)
        assert (
            len(data.last_states_by_entity_id)
            + len(data.last_states_by_entity_registry_id)
            == len(states)
        ), f"Duplicate entity_id? {states}"

    def _compat_mock_restore_cache_plain(hass, states):
        _compat_mock_restore_cache(hass, [(state, None) for state in states])

    def _compat_mock_restore_cache_extra(hass, states):
        _compat_mock_restore_cache(hass, states)

    common_mod._mock_restore_cache = _compat_mock_restore_cache
    common_mod.mock_restore_cache = _compat_mock_restore_cache_plain
    common_mod.mock_restore_cache_with_extra_data = _compat_mock_restore_cache_extra
    return True


# Bridge HA 2026.11+ RestoreStateData registry-ID indexing (core#183906) when
# pytest-homeassistant-custom-component is older than 2026.11 and common.py was
# not pre-patched by scripts/seed_core_translations.py.
try:
    from homeassistant.helpers import restore_state as _ha_rs

    if hasattr(_ha_rs.RestoreStateData, "_async_load_stored_states"):
        from homeassistant.helpers.json import JSONEncoder as _HAJSONEncoder
        from homeassistant.util import dt as _ha_dt_util  # noqa: ICN001
        from pytest_homeassistant_custom_component import common as _phcc_common

        _bridge_phcc_restore_cache(_phcc_common, _ha_rs, _HAJSONEncoder, _ha_dt_util)
except ImportError:
    pass


# NOTE FOR MAINTAINERS:
# Home Assistant Core emits custom-integration deprecation notices as logging.WARNING
# records rather than raising Python DeprecationWarning exceptions. If future HA Core
# releases introduce new deprecation warning phrasings on entity/component loggers,
# update _LOG_DEPRECATION_RE below (and the matching check in scripts/run_ha_container_smoke.py).
_LOG_DEPRECATION_RE = re.compile(
    r"("
    r"Detected that custom integration 'myhome'"
    r"|The deprecated .+ from myhome\b"
    r"|custom_components\.myhome\b.*\b(?:deprecated|will be unsupported from Home Assistant|will stop working in Home Assistant|will be removed in HA Core|will break in Home Assistant)"
    r"|is deprecated\. Please rename .+ in .*custom_components[/\\]myhome"
    r"|Entity .+custom_components\.myhome\..+Instead it should use self\.async_write_ha_state\(\)"
    r")",
    re.DOTALL,
)


class _HADeprecationGuard(logging.Handler):
    """Intercept Home Assistant deprecation reports targeting the myhome integration.

    Home Assistant Core reports custom integration deprecations through three
    ``logging.WARNING`` paths rather than raising ``DeprecationWarning``:
    1. ``homeassistant.helpers.frame._report_usage`` (runtime API deprecations;
       normally deduplicated per call-site via ``_REPORTED_INTEGRATIONS``).
    2. ``homeassistant.helpers.deprecation._print_deprecation_warning_internal_impl``
       (deprecated constants, aliases, enums, classes, functions, and ``hass`` args).
    3. Direct ``WARNING`` logs on ``homeassistant.*`` or ``custom_components.myhome.*``
       from entity ``__init_subclass__`` checks, deprecated attribute checks, or
       ``@deprecated_substitute`` property wrappers.

    Because channels (1) and (2) hook private HA helper functions to extract exact
    file/line metadata and bypass per-session deduplication, both hooks are installed
    via ``getattr(..., None)`` with flexible ``*args, **kwargs`` signatures. If a
    future HA Core version renames or removes those private helpers, ``emit()``
    automatically falls back to matching the rendered ``WARNING`` log messages via
    ``_LOG_DEPRECATION_RE``.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.import_time_records: list[str] = []
        self.all_import_time_records: list[str] = []
        self.current_test_records: list[str] | None = None
        self.active_capture: list[str] | None = None
        self._orig_report_usage = getattr(ha_frame, "_report_usage", None)
        self._orig_print_deprecation = getattr(
            ha_deprecation, "_print_deprecation_warning_internal_impl", None
        )

    def install(self) -> None:
        """Install hooks on Home Assistant's frame, deprecation, and root logger."""
        if self._orig_report_usage is not None:
            ha_frame._report_usage = self._on_report_usage
        if self._orig_print_deprecation is not None:
            ha_deprecation._print_deprecation_warning_internal_impl = self._on_print_deprecation
        root_logger = logging.getLogger()
        if self not in root_logger.handlers:
            root_logger.addHandler(self)

    def record(self, entry: str) -> None:
        """Record a deprecation message into the active capture, current test, or import list."""
        if self.active_capture is not None:
            if entry not in self.active_capture:
                self.active_capture.append(entry)
            return
        if self.current_test_records is not None:
            if entry not in self.current_test_records:
                self.current_test_records.append(entry)
            return
        if entry not in self.import_time_records:
            self.import_time_records.append(entry)
        if entry not in self.all_import_time_records:
            self.all_import_time_records.append(entry)

    def _on_report_usage(self, *args, **kwargs):
        ignore_behavior = getattr(
            getattr(ha_frame, "ReportBehavior", None), "IGNORE", None
        )
        if (
            ignore_behavior is not None
            and kwargs.get("custom_integration_behavior") == ignore_behavior
        ):
            return self._orig_report_usage(*args, **kwargs)
        what = args[1] if len(args) > 1 else kwargs.get("what", "<unknown>")
        breaks_in_ha_version = kwargs.get("breaks_in_ha_version")
        integration_domain = kwargs.get("integration_domain")
        integration_frame = kwargs.get("integration_frame")
        if integration_domain == "myhome" or (
            integration_frame is not None
            and getattr(integration_frame, "integration", None) == "myhome"
        ):
            loc = (
                f"{integration_frame.relative_filename}:{integration_frame.line_number}"
                if integration_frame is not None
                else "myhome"
            )
            breaks = f" (breaks in HA {breaks_in_ha_version})" if breaks_in_ha_version else ""
            self.record(f"[frame.report_usage] {loc}: {what}{breaks}")
        return self._orig_report_usage(*args, **kwargs)

    def _on_print_deprecation(self, *args, **kwargs):
        obj_name = args[0] if len(args) > 0 else kwargs.get("obj_name", "<unknown>")
        module_name = args[1] if len(args) > 1 else kwargs.get("module_name", "<unknown>")
        replacement = args[2] if len(args) > 2 else kwargs.get("replacement", "<unknown>")
        description = args[3] if len(args) > 3 else kwargs.get("description", "object")
        verb = args[4] if len(args) > 4 else kwargs.get("verb", "used")
        breaks_in_ha_version = (
            args[5] if len(args) > 5 else kwargs.get("breaks_in_ha_version")
        )
        get_ig_frame = getattr(ha_frame, "get_integration_frame", None)
        missing_frame_exc = getattr(ha_frame, "MissingIntegrationFrame", Exception)
        ig_frame = None
        if callable(get_ig_frame):
            try:
                ig_frame = get_ig_frame()
            except missing_frame_exc:
                ig_frame = None
        if ig_frame is not None and getattr(ig_frame, "integration", None) == "myhome":
            loc = f"{ig_frame.relative_filename}:{ig_frame.line_number}"
            breaks = f" (breaks in HA {breaks_in_ha_version})" if breaks_in_ha_version else ""
            self.record(
                f"[deprecation] {loc}: The deprecated {description} {module_name}.{obj_name} "
                f"was {verb} from myhome; use {replacement} instead{breaks}"
            )
        return self._orig_print_deprecation(*args, **kwargs)

    def emit(self, record: logging.LogRecord) -> None:
        if not record.name.startswith(("homeassistant.", "custom_components.myhome")):
            return
        # When _orig_report_usage is hooked, channel 1 already records frame reports
        # with source file/line metadata; if HA renames _report_usage, fall through.
        if record.name == "homeassistant.helpers.frame" and self._orig_report_usage is not None:
            return
        try:
            msg = record.getMessage()
        except Exception:
            return
        # Likewise, skip duplicate channel 2 log records only when the private hook is active.
        if (
            self._orig_print_deprecation is not None
            and msg.startswith("The deprecated ")
            and " from myhome" in msg
        ):
            return
        if _LOG_DEPRECATION_RE.search(msg):
            self.record(f"[log:{record.name}] {msg}")


def get_ha_deprecation_guard() -> _HADeprecationGuard:
    """Return the process-wide Home Assistant deprecation guard singleton."""
    guard = getattr(ha_frame, "_myhome_deprecation_guard", None)
    if guard is None:
        guard = _HADeprecationGuard()
        guard.install()
        setattr(ha_frame, "_myhome_deprecation_guard", guard)
    else:
        # Ensure our handler stays attached if pytest resets root logger handlers
        root_logger = logging.getLogger()
        if guard not in root_logger.handlers:
            root_logger.addHandler(guard)
    return guard


@contextlib.contextmanager
def capture_ha_deprecations():
    """Temporarily capture HA deprecation notices for assertions in guard tests."""
    guard = get_ha_deprecation_guard()
    captured: list[str] = []
    prev = guard.active_capture
    guard.active_capture = captured
    try:
        yield captured
    finally:
        guard.active_capture = prev


# Install immediately at conftest load time so collection-time imports are covered.
get_ha_deprecation_guard()


# Defined before auto_enable_custom_integrations so pytest sets this fixture up
# before `hass` and tears it down *after* `hass` finishes unloading config entries.
@pytest.fixture(autouse=True)
def fail_on_ha_deprecations():
    """Fail any test that triggers a Home Assistant deprecation in myhome."""
    guard = get_ha_deprecation_guard()
    reported = getattr(ha_frame, "_REPORTED_INTEGRATIONS", None)
    if hasattr(reported, "clear"):
        reported.clear()
    guard.current_test_records = []
    try:
        yield
    finally:
        records = list(guard.import_time_records) + list(guard.current_test_records or [])
        guard.import_time_records.clear()
        guard.current_test_records = None
    if records:
        pytest.fail(
            "Home Assistant deprecation(s) detected in custom_components/myhome:\n  - "
            + "\n  - ".join(records)
        )


# This fixture allows us to load custom components in tests
@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable custom integrations for all tests."""
    try:
        from pytest_socket import enable_socket
        enable_socket()
    except ImportError:
        pass
    yield


@pytest.fixture(autouse=True)
def ignore_third_party_warnings():
    """Ensure third-party aiohttp NotAppKeyWarning does not abort test runs."""
    import warnings
    try:
        from aiohttp.web_exceptions import NotAppKeyWarning
        warnings.filterwarnings("ignore", category=NotAppKeyWarning)
    except ImportError:
        pass
    yield


@pytest.fixture
def event_loop():
    """Create an instance of the default event loop for each test case."""
    try:
        from pytest_socket import enable_socket
        enable_socket()
    except ImportError:
        pass
    policy = asyncio.get_event_loop_policy()
    loop = policy.new_event_loop()
    yield loop
    loop.close()


def pytest_configure(config):
    """Configure pytest to ignore third-party HA dependency warnings."""
    get_ha_deprecation_guard()
    if importlib.util.find_spec("pytest_freezer") is None:
        config.addinivalue_line(
            "markers", "freeze_time(...): use freezegun to freeze time"
        )
    config.addinivalue_line(
        "filterwarnings",
        "ignore::aiohttp.web_exceptions.NotAppKeyWarning",
    )
    config.addinivalue_line(
        "filterwarnings",
        "ignore::DeprecationWarning:homeassistant.*",
    )
    config.addinivalue_line(
        "filterwarnings",
        "ignore::DeprecationWarning:pytest_asyncio.*",
    )
    config.addinivalue_line(
        "filterwarnings",
        "ignore:The event_loop fixture provided by pytest-asyncio.*:DeprecationWarning",
    )
    config.addinivalue_line(
        "filterwarnings",
        "ignore:pytest-asyncio detected an unclosed event loop.*:DeprecationWarning",
    )
    config.addinivalue_line(
        "filterwarnings",
        "ignore::pluggy.PluggyTeardownRaisedWarning",
    )


def pytest_sessionstart(session):
    """Set the event loop policy to Selector on Windows to avoid _ssock AttributeError."""
    if platform.system() == "Windows":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


class PatchedHomeAssistantSnapshotSerializer(HomeAssistantSnapshotSerializer):
    """Normalize State snapshots across differing Home Assistant core versions."""

    @classmethod
    def _serializable_state(cls, data: State) -> SerializableData:
        res = super()._serializable_state(data)
        if isinstance(res, dict):
            if "last_reported" not in res:
                res["last_reported"] = ANY
            attrs = res.get("attributes")
            if isinstance(attrs, dict):
                from homeassistant.util.read_only_dict import ReadOnlyDict
                # HA 2026 uses StrEnum attribute keys; snapshots compare the
                # public state names and values, regardless of the key class.
                attrs = {str(key): value for key, value in attrs.items()}
                # HA 2026.11 adds temperature_unit to climate state; older
                # cores omit it, so keep it out of the snapshot.
                if data.domain == "climate":
                    attrs.pop("temperature_unit", None)
                attrs = ReadOnlyDict(attrs)
                res["attributes"] = attrs
            if isinstance(attrs, dict) and "supported_features" in attrs:
                feat = attrs["supported_features"]
                if hasattr(feat, "value") and (feat.value & 384) and (feat.value & 1):
                    from homeassistant.components.climate import ClimateEntityFeature
                    from homeassistant.util.read_only_dict import ReadOnlyDict
                    new_attrs = dict(attrs)
                    new_attrs["supported_features"] = ClimateEntityFeature(feat.value & ~384)
                    res["attributes"] = ReadOnlyDict(new_attrs)
        return res


class PatchedHomeAssistantSnapshotExtension(HomeAssistantSnapshotExtension):
    serializer_class = PatchedHomeAssistantSnapshotSerializer


@pytest.fixture
def snapshot(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """Return snapshot assertion fixture with the Home Assistant extension."""
    return snapshot.use_extension(PatchedHomeAssistantSnapshotExtension)



def attach_runtime(hass, config_entry, mac=None, gateway=None):
    """Bind a ``MyHOMERuntimeData`` to ``config_entry`` from a seeded legacy mapping.

    Many tests describe a gateway as ``hass.data[DOMAIN][mac] = {"entity": gw,
    "platforms": {...}}`` the way the integration stored it before the
    ``runtime-data`` migration. Production code only reads
    ``entry.runtime_data`` now, so this builds the typed container over the
    *same* dict objects (mutations stay visible through both paths) and attaches
    it to the entry. Returns the runtime data.
    """
    from custom_components.myhome.const import CONF_ENTITIES, CONF_ENTITY, CONF_PLATFORMS, DOMAIN
    from custom_components.myhome.data import MyHOMERuntimeData

    if mac is None:
        mac = config_entry.data.get("mac")
    domain_data = hass.data.setdefault(DOMAIN, {}) if isinstance(hass.data, dict) else {}
    legacy = domain_data.setdefault(mac, {}) if mac is not None else {}
    if gateway is None:
        gateway = legacy.get(CONF_ENTITY)
    if gateway is None:
        gateway = MagicMock()
        gateway.mac = mac
    legacy.setdefault(CONF_ENTITY, gateway)
    runtime = MyHOMERuntimeData(
        gateway=gateway,
        platforms=legacy.setdefault(CONF_PLATFORMS, {}),
        entities=legacy.setdefault(CONF_ENTITIES, {}),
        decoder_pool=legacy.get("decoder_pool"),
    )
    config_entry.runtime_data = runtime
    return runtime


def attach_platform(entity, config_entry):
    """Give a directly constructed entity the platform link HA would set.

    Entities reach their runtime data through ``self.platform.config_entry``;
    tests that instantiate entities without an EntityPlatform use this to
    provide it.
    """
    entity.platform = SimpleNamespace(config_entry=config_entry)
    return entity


def bind_entity(hass, entity, mac=None, gateway=None):
    """Attach a directly built entity to a config entry backed by the seeded legacy mapping.

    Combines :func:`attach_runtime` and :func:`attach_platform`; returns the entry.
    """
    entry = MagicMock()
    entry.data = {"mac": mac if mac is not None else getattr(entity._gateway_handler, "mac", None)}
    attach_runtime(hass, entry, entry.data["mac"], gateway or entity._gateway_handler)
    attach_platform(entity, entry)
    return entry


@pytest.fixture
def attach_gateway(hass):
    """Return a helper that registers a gateway the way async_setup_entry does.

    Creates a config entry for ``mac`` and exposes ``gateway`` through
    ``entry.runtime_data`` (the only source of truth) and the deprecated
    ``hass.data[DOMAIN][mac]`` alias. ``legacy_only=True`` leaves
    ``runtime_data`` unset, i.e. an entry that is not set up.
    """
    from homeassistant.const import CONF_MAC
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.myhome.const import CONF_ENTITY, DOMAIN

    def _attach(mac, gateway, monitor=None, *, legacy_only=False):
        if monitor is not None:
            gateway.bus_monitor = monitor
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_MAC: mac}, unique_id=mac)
        entry.add_to_hass(hass)
        domain_data = hass.data.setdefault(DOMAIN, {})
        domain_data[mac] = {CONF_ENTITY: gateway, "bus_monitor": getattr(gateway, "bus_monitor", None)}
        if not legacy_only:
            attach_runtime(hass, entry, mac, gateway)
        return entry

    return _attach


@pytest.fixture
def fast_bus_pacing(monkeypatch):
    """Shrink the paced-sweep waits: mock gateways answer at once or never drain the queue."""
    monkeypatch.setattr("custom_components.myhome.gateway.PACED_WRITE_TIMEOUT", 0.05)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_CAP", 0.05)
    monkeypatch.setattr("custom_components.myhome.gateway.BUS_QUIET_PERIOD", 0.005)


@pytest.fixture(autouse=True)
def _cancel_open_central_cycles(monkeypatch: pytest.MonkeyPatch):
    """Cancel the wait for the central unit's optional flags at the end of a test.

    ``DeviceHealth._begin_central_cycle`` waits ``CENTRAL_FLAGS_SETTLE`` after the central unit's
    remote-control frame; unloading the entry cancels it (``clear_all``). A test that feeds
    such a frame through a real handler and never unloads would leave the timer behind.
    """
    from custom_components.myhome.device_health import DeviceHealth

    created: list[DeviceHealth] = []
    original = DeviceHealth.__init__

    def _init(self: DeviceHealth, *args: object, **kwargs: object) -> None:
        original(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(DeviceHealth, "__init__", _init)
    yield
    for health in created:
        for cancel in list(health._central_cycles.values()):
            cancel()
        health._central_cycles.clear()


@pytest.fixture(autouse=True)
def _cancel_open_light_holds(monkeypatch: pytest.MonkeyPatch):
    """Cancel any open WHO=1 hold release timers at the end of a test.

    ``LightHoldTracker.observe`` arms a release timer after each wall-control
    dimming step; unloading the entry cancels it (``close_listener`` -> ``cancel_all``).
    A test that feeds step frames through a real handler without unloading would
    otherwise leave the timer behind.
    """
    from custom_components.myhome.light_hold import LightHoldTracker

    created: list[LightHoldTracker] = []
    original = LightHoldTracker.__init__

    def _init(self: LightHoldTracker, *args: object, **kwargs: object) -> None:
        original(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(LightHoldTracker, "__init__", _init)
    yield
    for tracker in created:
        tracker.cancel_all()


_MYHOME_CC_DIR = os.path.normcase(os.path.realpath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "custom_components", "myhome")) + os.sep)
_EXC_SLOTS_CACHE: dict[str, set[str]] | None = None


def _load_exc_slots() -> dict[str, set[str]]:
    from scripts.exception_translation_check import extract_placeholders

    raw = json.loads(Path(_MYHOME_CC_DIR, "strings.json").read_text(encoding="utf-8")).get("exceptions", {})
    return {k: extract_placeholders(str(v.get("message", ""))) for k, v in raw.items() if isinstance(v, Mapping)}


@pytest.fixture(autouse=True)
def _guard_myhome_exception_translations(monkeypatch: pytest.MonkeyPatch):
    """Verify every HomeAssistantError instantiated by custom_components/myhome is translated."""
    global _EXC_SLOTS_CACHE
    from homeassistant.exceptions import HomeAssistantError

    if _EXC_SLOTS_CACHE is None:
        _EXC_SLOTS_CACHE = _load_exc_slots()
    expected_map, orig_init, violations = _EXC_SLOTS_CACHE, HomeAssistantError.__init__, []

    def _guarded_init(self: HomeAssistantError, *args: object, **kwargs: object) -> None:
        orig_init(self, *args, **kwargs)
        mod = type(self).__module__
        in_myhome, frame = mod == "custom_components.myhome" or mod.startswith("custom_components.myhome."), sys._getframe(1)
        while frame is not None and frame.f_code.co_name == "__init__" and frame.f_locals.get("self") is self:
            in_myhome = in_myhome or os.path.normcase(os.path.realpath(frame.f_code.co_filename)).startswith(_MYHOME_CC_DIR)
            frame = frame.f_back
        if not (in_myhome or (frame is not None and os.path.normcase(os.path.realpath(frame.f_code.co_filename)).startswith(_MYHOME_CC_DIR))):
            return
        td, tk, ph = self.translation_domain, self.translation_key, self.translation_placeholders
        got = dict(ph) if ph is not None else {}
        if td != "myhome" or not isinstance(tk, str) or tk not in expected_map:
            err = f"{type(self).__name__} missing valid myhome translation_domain/key (domain={td!r}, key={tk!r})"
        elif set(got) != expected_map[tk]:
            err = f"{type(self).__name__}({tk!r}) placeholder keys {sorted(got)} != expected {sorted(expected_map[tk])}"
        elif bad := [k for k, v in got.items() if not isinstance(v, str)]:
            err = f"{type(self).__name__}({tk!r}) non-str placeholder values for {bad}"
        else:
            return
        violations.append(err)
        raise AssertionError(err)

    monkeypatch.setattr(HomeAssistantError, "__init__", _guarded_init)
    yield violations
    assert not violations, "\n".join(violations)


if importlib.util.find_spec("pytest_freezer") is None:
    import freezegun

    freezegun.configure(extend_ignore_list=["_pytest.terminal", "_pytest.runner"])

    @pytest.fixture
    def freezer(request):
        """Provide freezegun time control when pytest-freezer is not installed."""
        marker = request.node.get_closest_marker("freeze_time")
        args = getattr(marker, "args", ())
        kwargs = getattr(marker, "kwargs", {})
        with freezegun.freeze_time(*args, **kwargs) as frozen:
            yield frozen
