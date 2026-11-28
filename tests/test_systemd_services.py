"""Native services via systemd D-Bus: pure mapping (os_agnostic) + a live read (Linux).

The ActiveState/UnitFileState mappings are pure functions, so they run on every OS, and so do
the listing and read-back tests over the fake system bus (``systemd_fake_bus``). The live D-Bus
read needs Linux + jeepney; it self-skips otherwise (so a CI lane without jeepney skips rather
than errors).
"""

from __future__ import annotations

import importlib.util
import logging
import sys
import time
from collections.abc import Callable
from types import MappingProxyType
from typing import Any

import pytest
from systemd_fake_bus import ACCESS_DENIED, NO_REPLY, FakeConn, Message, Reply, use_bus

from pwshpy.adapters.native import systemd_dbus, systemd_services
from pwshpy.adapters.native.systemd_dbus import ActiveState, LoadState, UnitFileState
from pwshpy.adapters.native.systemd_services import (
    SystemdServiceController,
    iter_services,
    to_service_state,
    to_start_type,
)
from pwshpy.domain.enums import ServiceStartType, ServiceState
from pwshpy.domain.errors import ConfigurationError, NativeAccessDeniedError, NativeCallError, OperationTimeoutError
from pwshpy.domain.records import ServiceInfo

_HAS_JEEPNEY = importlib.util.find_spec("jeepney") is not None


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("active_state", "state"),
    [
        ("active", ServiceState.RUNNING),
        ("inactive", ServiceState.STOPPED),
        ("failed", ServiceState.STOPPED),
        ("activating", ServiceState.START_PENDING),
        ("deactivating", ServiceState.STOP_PENDING),
        ("reloading", ServiceState.CONTINUE_PENDING),
        ("maintenance", ServiceState.STOPPED),  # inactive while a cleanup runs
        ("refreshing", ServiceState.CONTINUE_PENDING),  # active, refreshing extensions, like reloading
        ("nonsense", ServiceState.UNKNOWN),  # parses to ActiveState.UNKNOWN
    ],
)
def test_active_state_maps(active_state: str, state: ServiceState) -> None:
    """A wire ActiveState, parsed, maps to the canonical ServiceState (unmapped or unknown -> Unknown)."""
    assert to_service_state(ActiveState(active_state)) is state


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("unit_file_state", "start_type"),
    [
        ("enabled", ServiceStartType.AUTOMATIC),
        ("enabled-runtime", ServiceStartType.AUTOMATIC),
        ("disabled", ServiceStartType.DISABLED),
        ("masked", ServiceStartType.DISABLED),
        ("static", ServiceStartType.MANUAL),
        ("indirect", ServiceStartType.MANUAL),
    ],
)
def test_unit_file_state_maps(unit_file_state: str, start_type: ServiceStartType) -> None:
    """A wire UnitFileState, parsed, maps to a ServiceStartType."""
    assert to_start_type(UnitFileState(unit_file_state)) is start_type


@pytest.mark.os_agnostic
@pytest.mark.parametrize("unit_file_state", ["something-new", "alias", "bad"])
def test_an_unmapped_unit_file_state_reads_as_unknown(unit_file_state: str) -> None:
    """A unit file systemd reports in a state with no start type reads as UNKNOWN, not a wrong guess."""
    assert to_start_type(UnitFileState(unit_file_state)) is ServiceStartType.UNKNOWN


@pytest.mark.os_agnostic
def test_an_empty_unit_file_state_is_none() -> None:
    """systemd's "" (no unit file state to report) has no start type at all: None, as for a transient unit."""
    assert to_start_type(UnitFileState("")) is None


@pytest.mark.os_agnostic
def test_the_active_state_table_is_read_only_and_names_every_known_state() -> None:
    """Every ActiveState systemd names has a row; only the fallback UNKNOWN is left to the default."""
    table = systemd_services._ACTIVE_STATE  # pyright: ignore[reportPrivateUsage] - pins the real table
    assert isinstance(table, MappingProxyType)
    assert set(table) == set(ActiveState) - {ActiveState.UNKNOWN}


@pytest.mark.os_agnostic
def test_the_unit_file_state_table_is_read_only_and_leaves_out_only_the_states_with_no_start_type() -> None:
    """alias, bad, "" and the fallback have no start type; every other UnitFileState has a row."""
    table = systemd_services._UNIT_FILE_STATE  # pyright: ignore[reportPrivateUsage] - pins the real table
    assert isinstance(table, MappingProxyType)
    no_start_type = {UnitFileState.ALIAS, UnitFileState.BAD, UnitFileState.EMPTY, UnitFileState.UNKNOWN}
    assert set(table) == set(UnitFileState) - no_start_type


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("enum", "wire", "member"),
    [
        (ActiveState, "maintenance", ActiveState.MAINTENANCE),
        (ActiveState, "something-new", ActiveState.UNKNOWN),
        (LoadState, "bad-setting", LoadState.BAD_SETTING),
        (LoadState, "something-new", LoadState.UNKNOWN),
        (UnitFileState, "", UnitFileState.EMPTY),
        (UnitFileState, "linked-runtime", UnitFileState.LINKED_RUNTIME),
        (UnitFileState, "something-new", UnitFileState.UNKNOWN),
    ],
)
def test_a_wire_state_parses_to_its_member_and_an_unknown_one_to_unknown(
    enum: type[ActiveState] | type[LoadState] | type[UnitFileState], wire: str, member: Any
) -> None:
    """A systemd state systemd adds later parses to UNKNOWN instead of failing the listing."""
    assert enum(wire) is member


@pytest.mark.os_agnostic
def test_unknown_states_read_off_the_bus_keep_a_service_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ListUnits row and a unit file whose states this version does not know still list, as Unknown.

    The unknown LoadState matches no skip rule; the unknown UnitFileState and ActiveState read
    Unknown, never a guessed start type or Stopped.
    """
    props: dict[tuple[str, str, str], Any] = {
        ("cold.service", _UNIT, "ActiveState"): "from-the-future",
        ("cold.service", _UNIT, "Description"): "Cold daemon",
    }
    conn = FakeConn(
        [("new.service", "New daemon", "from-the-future")],
        props,
        frozenset({"cold.service"}),
        file_states={"cold.service": "from-the-future"},
        load_states={"new.service": "from-the-future"},
        unloaded=frozenset({"cold.service"}),
    )
    use_bus(monkeypatch, conn)
    assert [(s.name, s.display_name, s.status, s.start_type) for s in iter_services()] == [
        ("new.service", "New daemon", ServiceState.UNKNOWN, None),
        ("cold.service", "Cold daemon", ServiceState.UNKNOWN, ServiceStartType.UNKNOWN),
    ]


@pytest.mark.os_agnostic
def test_list_units_parses_each_listunits_entry_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_units names the ListUnits fields the listings read and parses both states; unknown ones are UNKNOWN."""
    conn = FakeConn(
        [("b.service", "B daemon", "active"), ("a.timer", "A timer", "from-the-future")],
        {},
        load_states={"a.timer": "from-the-future"},
    )
    use_bus(monkeypatch, conn)
    assert systemd_dbus.list_units(systemd_dbus.open_bus()) == [
        systemd_dbus.ListedUnit("b.service", "B daemon", LoadState.LOADED, ActiveState.ACTIVE, "/u/b.service"),
        systemd_dbus.ListedUnit("a.timer", "A timer", LoadState.UNKNOWN, ActiveState.UNKNOWN, "/u/a.timer"),
    ]


@pytest.mark.os_agnostic
def test_list_units_raises_when_listunits_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ListUnits the manager answers with an error is a NativeCallError naming the call."""
    use_bus(monkeypatch, FakeConn([], {}, failing=frozenset({"ListUnits"})))
    with pytest.raises(NativeCallError, match="systemd ListUnits failed"):
        systemd_dbus.list_units(systemd_dbus.open_bus())


@pytest.mark.os_linux
@pytest.mark.skipif(not sys.platform.startswith("linux") or not _HAS_JEEPNEY, reason="needs Linux + jeepney")
def test_live_read_yields_services() -> None:
    """A live D-Bus read yields typed .service records (ListUnits is unprivileged)."""
    services = {s.name: s for s in iter_services()}
    assert services
    assert all(isinstance(s, ServiceInfo) for s in services.values())
    assert all(s.name.endswith(".service") for s in services.values())
    assert all(s.service_type is None for s in services.values())  # no Windows ServiceType on Linux


# --- Listing and read-back over the fake system bus ---------------------------------------------

_UNIT = systemd_dbus.UNIT_IFACE
_NOTHING_FAILS: frozenset[str] = frozenset()


def _listing_conn(*, failing: frozenset[str] = frozenset()) -> FakeConn:
    """A box's services as systemd 259 reports them.

    ListUnits: a running service, one ``not-found`` (referenced, no unit file) and one ``masked``.
    Unit files only (unloaded): a stopped disabled service and a static vendor service under
    /usr/lib, plus a masked one, an alias, a template and a stale file whose LoadUnit answers
    ``not-found`` - none of those last four is a service of its own.
    """
    props: dict[tuple[str, str, str], Any] = {
        ("sshd.service", _UNIT, "ActiveState"): "active",
        ("acpid.service", _UNIT, "ActiveState"): "inactive",
        ("acpid.service", _UNIT, "Description"): "ACPI event daemon",
        ("vendor.service", _UNIT, "ActiveState"): "inactive",
        ("vendor.service", _UNIT, "Description"): "Vendor daemon",
    }
    unit_files = frozenset(
        {
            "sshd.service",
            "acpid.service",
            "vendor.service",
            "veiled.service",
            "gone.service",
            "alias.service",
            "getty@.service",
            "stale.service",
            "job.timer",
        }
    )
    return FakeConn(
        [
            ("sshd.service", "OpenSSH server", "active"),
            ("ghost.service", "ghost.service", "inactive"),
            ("veiled.service", "veiled.service", "inactive"),
            ("job.timer", "A timer", "active"),
        ],
        props,
        unit_files,
        file_states={
            "acpid.service": "disabled",
            "vendor.service": "static",
            "veiled.service": "masked",
            "gone.service": "masked",
            "alias.service": "alias",
        },
        failing=failing,
        unloaded=frozenset({"acpid.service", "vendor.service"}),
        load_states={"ghost.service": "not-found", "veiled.service": "masked", "stale.service": "not-found"},
        file_dirs={"vendor.service": "/usr/lib/systemd/system"},
    )


@pytest.mark.os_agnostic
@pytest.mark.parametrize("failing", [_NOTHING_FAILS, frozenset({"ListUnitFilesByPatterns"})])
def test_iter_services_lists_a_stopped_disabled_service(
    monkeypatch: pytest.MonkeyPatch, failing: frozenset[str]
) -> None:
    """A stopped, disabled service is unloaded, so ListUnits misses it; its unit file lists it.

    Like Get-Service listing a stopped service. Each service once (no duplicate for the loaded
    one); a not-found or masked unit, an alias, a template and a stale file are no services. The
    second case is a systemd without ListUnitFilesByPatterns (before 230), where the full
    ListUnitFiles is filtered instead.
    """
    conn = _listing_conn(failing=failing)
    use_bus(monkeypatch, conn)
    sshd, acpid, vendor = list(iter_services())
    assert (sshd.name, sshd.display_name, sshd.status) == ("sshd.service", "OpenSSH server", ServiceState.RUNNING)
    assert (acpid.name, acpid.display_name) == ("acpid.service", "ACPI event daemon")
    assert (acpid.status, acpid.start_type) == (ServiceState.STOPPED, ServiceStartType.DISABLED)
    # A vendor unit under /usr/lib is a real service too; static has no Windows twin and reads Manual.
    assert (vendor.name, vendor.display_name, vendor.start_type) == (
        "vendor.service",
        "Vendor daemon",
        ServiceStartType.MANUAL,
    )
    assert conn.closed is True


@pytest.mark.os_agnostic
def test_iter_services_skips_a_not_found_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ListUnits entry whose LoadState is not-found names a service with no unit file: not listed.

    Get-Service lists no service that does not exist; systemd keeps such a name loaded only
    because another unit references it, and its Description reads back as the bare name.
    """
    conn = FakeConn(
        [("ghost.service", "ghost.service", "inactive"), ("real.service", "Real", "active")],
        {("real.service", _UNIT, "ActiveState"): "active"},
        frozenset({"real.service"}),
        load_states={"ghost.service": "not-found"},
    )
    use_bus(monkeypatch, conn)
    assert [s.name for s in iter_services()] == ["real.service"]


@pytest.mark.os_agnostic
def test_iter_services_reads_each_unloaded_service_with_one_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unloaded service costs one LoadUnit and no GetUnitFileState: the file listing has its state."""
    conn = _listing_conn()
    use_bus(monkeypatch, conn)
    list(iter_services())
    assert "GetUnit" not in conn.methods
    # acpid, vendor and the stale file are read via LoadUnit; masked, alias and template files never are.
    assert conn.methods.count("LoadUnit") == 3
    assert conn.methods.count("GetUnitFileState") == 1  # only the loaded sshd


@pytest.mark.os_agnostic
def test_iter_services_still_lists_loaded_services_when_no_unit_file_listing_answers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fail-soft: with both unit-file listings refused, the loaded services are still listed (and it is logged)."""
    conn = _listing_conn(failing=frozenset({"ListUnitFilesByPatterns", "ListUnitFiles"}))
    use_bus(monkeypatch, conn)
    with caplog.at_level(logging.DEBUG, logger=systemd_services.__name__):
        assert [s.name for s in iter_services()] == ["sshd.service"]
    # [86] a WARNING, not a debug line: every unloaded service is missing from what was listed.
    assert [r.levelno for r in caplog.records if "unit files" in r.getMessage()] == [logging.WARNING]


@pytest.mark.os_agnostic
def test_strict_raises_when_no_unit_file_listing_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """[86] strict=True: the refused unit-file listing raises instead of dropping every unloaded service.

    Lazy: the loaded service from ListUnits is yielded first; the raise comes with the file pass.
    """
    conn = _listing_conn(failing=frozenset({"ListUnitFilesByPatterns", "ListUnitFiles"}))
    use_bus(monkeypatch, conn)
    services = iter_services(strict=True)
    assert next(services).name == "sshd.service"
    with pytest.raises(NativeCallError, match="service unit files"):
        list(services)
    assert conn.closed is True


def _refused_load_conn(failure: str) -> FakeConn:
    """Two unloaded service files; reading the first fails at ``failure``.

    ``LoadUnit``: the LoadUnit call itself fails. ``LoadState``: LoadUnit answers, but reading
    the loaded object's LoadState fails - which must not pass for systemd saying "not-found".
    """
    props: dict[tuple[str, str, str], Any] = {
        ("good.service", _UNIT, "ActiveState"): "inactive",
        ("good.service", _UNIT, "Description"): "Good daemon",
    }
    return FakeConn(
        [],
        props,
        frozenset({"denied.service", "good.service"}),
        file_states={"denied.service": "disabled", "good.service": "disabled"},
        unloaded=frozenset({"denied.service", "good.service"}),
        refused_loads=frozenset({"denied.service"}) if failure == "LoadUnit" else frozenset(),
        refused_reads=frozenset({("denied.service", "LoadState")}) if failure == "LoadState" else frozenset(),
    )


_LOAD_FAILURES = ["LoadUnit", "LoadState"]


@pytest.mark.os_agnostic
@pytest.mark.parametrize("failure", _LOAD_FAILURES)
def test_strict_raises_naming_a_service_file_that_cannot_be_loaded(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """[86] strict=True: a listed service file whose LoadUnit call or LoadState read fails raises, naming it."""
    conn = _refused_load_conn(failure)
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeCallError, match=r"'denied\.service'") as caught:
        list(iter_services(strict=True))
    assert failure in str(caught.value)
    assert conn.closed is True


@pytest.mark.os_agnostic
@pytest.mark.parametrize("failure", _LOAD_FAILURES)
def test_lenient_skips_a_service_file_that_cannot_be_loaded_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    """[86] The default lists on past a service file it cannot load, but logs a WARNING naming it.

    Before, the skip was silent, so an unreadable service read exactly like "no such service".
    """
    use_bus(monkeypatch, _refused_load_conn(failure))
    with caplog.at_level(logging.WARNING, logger=systemd_services.__name__):
        assert [s.name for s in iter_services()] == ["good.service"]
    (warning,) = caplog.records
    assert warning.levelno == logging.WARNING
    assert "'denied.service'" in warning.getMessage()
    assert failure in warning.getMessage()


@pytest.mark.os_agnostic
@pytest.mark.parametrize("failing", [_NOTHING_FAILS, frozenset({"ListUnitFilesByPatterns"})])
def test_strict_lists_a_readable_box_like_lenient_and_keeps_the_deliberate_filtering(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failing: frozenset[str]
) -> None:
    """[86] strict changes only read FAILURES: not-found, masked, alias, template and stale units stay unlisted.

    The listing box holds every kind of unit the listing filters on purpose; strict must neither
    raise on them nor list them, and must yield what the default yields, with no warning. The
    second case falls back to ListUnitFiles, which answers, so it is no failure either.
    """
    use_bus(monkeypatch, _listing_conn(failing=failing))
    with caplog.at_level(logging.WARNING, logger=systemd_services.__name__):
        lenient = [s.to_dict() for s in iter_services()]
        use_bus(monkeypatch, _listing_conn(failing=failing))
        strict = [s.to_dict() for s in iter_services(strict=True)]
    assert strict == lenient
    assert [s["name"] for s in strict] == ["sshd.service", "acpid.service", "vendor.service"]
    assert caplog.records == []


def _two_service_conn(refusal: str) -> FakeConn:
    """Two services, ``denied.service`` first; systemd refuses one read of it, named by ``refusal``.

    ``GetUnitFileState``: both are loaded (``ListUnits`` lists them) and the start type lookup of
    the first is refused. ``Description``: both are unloaded unit files and reading the first's
    description is refused.
    """
    loaded = refusal == "GetUnitFileState"
    props: dict[tuple[str, str, str], Any] = {}
    for name in ("denied.service", "good.service"):
        props[(name, _UNIT, "ActiveState")] = "inactive"
        props[(name, _UNIT, "Description")] = name.split(".")[0]
    return FakeConn(
        [("denied.service", "denied", "inactive"), ("good.service", "good", "inactive")] if loaded else [],
        props,
        frozenset({"denied.service", "good.service"}),
        file_states={"denied.service": "disabled", "good.service": "disabled"},
        unloaded=frozenset() if loaded else frozenset({"denied.service", "good.service"}),
        denied_calls=frozenset({("GetUnitFileState", "denied.service")}) if loaded else frozenset(),
        refused_reads=frozenset() if loaded else frozenset({("denied.service", "Description")}),
    )


_REFUSALS = ["GetUnitFileState", "Description"]


@pytest.mark.os_agnostic
@pytest.mark.parametrize("refusal", _REFUSALS)
def test_lenient_skips_a_service_systemd_refuses_to_read_and_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, refusal: str
) -> None:
    """[250] A refused read skips that service with a WARNING naming the refusal; the next is listed.

    Before, the refused read answered as an absent value, so the service was listed as one with no
    start type or an empty description.
    """
    use_bus(monkeypatch, _two_service_conn(refusal))
    with caplog.at_level(logging.WARNING, logger=systemd_services.__name__):
        assert [s.name for s in iter_services()] == ["good.service"]
    (warning,) = caplog.records
    assert "'denied.service'" in warning.getMessage()
    assert ACCESS_DENIED in warning.getMessage()


@pytest.mark.os_agnostic
@pytest.mark.parametrize("refusal", _REFUSALS)
def test_strict_raises_on_a_service_systemd_refuses_to_read(monkeypatch: pytest.MonkeyPatch, refusal: str) -> None:
    """[250] strict=True: the refused read raises a NativeAccessDeniedError naming the service."""
    conn = _two_service_conn(refusal)
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeAccessDeniedError, match=r"'denied\.service'"):
        list(iter_services(strict=True))
    assert conn.closed is True


@pytest.mark.os_agnostic
@pytest.mark.parametrize("strict", [False, True])
def test_a_property_read_failure_keeps_the_service_with_its_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, strict: bool
) -> None:
    """[86] Only dropping an ITEM is a strict failure: an unreadable Description still defaults to "".

    The service is listed in both modes; strict does not escalate a single field's default. The read
    fails for another reason than a refusal: a refused read skips the service ([250],
    ``test_lenient_skips_a_service_systemd_refuses_to_read_and_warns``).
    """
    conn = FakeConn(
        [],
        {("good.service", _UNIT, "ActiveState"): "inactive", ("good.service", _UNIT, "Description"): "Good"},
        frozenset({"good.service"}),
        file_states={"good.service": "disabled"},
        unloaded=frozenset({"good.service"}),
        broken_reads=frozenset({("good.service", "Description")}),
    )
    use_bus(monkeypatch, conn)
    with caplog.at_level(logging.WARNING, logger=systemd_services.__name__):
        assert [(s.name, s.display_name) for s in iter_services(strict=strict)] == [("good.service", "")]
    assert caplog.records == []


@pytest.mark.os_agnostic
def test_iter_services_lists_unit_files_only_when_the_loaded_services_are_consumed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lazy: taking the first (loaded) service costs no unit-file listing and no LoadUnit."""
    conn = _listing_conn()
    use_bus(monkeypatch, conn)
    first = next(iter_services())
    assert first.name == "sshd.service"
    assert "ListUnitFilesByPatterns" not in conn.methods
    assert "ListUnitFiles" not in conn.methods
    assert "LoadUnit" not in conn.methods


def _acpid_conn() -> FakeConn:
    """One stopped, disabled, unloaded service, as a real host holds it after Stop-Service or a disable."""
    props: dict[tuple[str, str, str], Any] = {
        ("acpid.service", _UNIT, "ActiveState"): "inactive",
        ("acpid.service", _UNIT, "Description"): "ACPI event daemon",
    }
    return FakeConn(
        [],
        props,
        frozenset({"acpid.service"}),
        file_states={"acpid.service": "disabled"},
        unloaded=frozenset({"acpid.service"}),
    )


@pytest.mark.os_agnostic
def test_set_startup_reads_back_an_unloaded_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disabling a stopped service leaves it unloaded; the read-back still names it (LoadUnit, not GetUnit)."""
    conn = _acpid_conn()
    use_bus(monkeypatch, conn)
    info = SystemdServiceController().set_startup("acpid.service", ServiceStartType.DISABLED)
    assert conn.verbs == ["DisableUnitFiles", "Reload"]
    assert (info.display_name, info.status, info.start_type) == (
        "ACPI event daemon",
        ServiceState.STOPPED,
        ServiceStartType.DISABLED,
    )
    assert conn.closed is True


@pytest.mark.os_agnostic
def test_set_startup_refuses_unknown_before_touching_the_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    """UNKNOWN is no start type to write: a ConfigurationError, as on Windows, and no call reaches systemd."""
    conn = _acpid_conn()
    use_bus(monkeypatch, conn)
    with pytest.raises(ConfigurationError, match="Unknown"):
        SystemdServiceController().set_startup("acpid.service", ServiceStartType.UNKNOWN)
    assert conn.verbs == []


@pytest.mark.os_agnostic
def test_stop_reads_back_a_service_that_unloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stopped service unloads; the post-stop read-back still carries its description."""
    conn = _acpid_conn()
    use_bus(monkeypatch, conn)
    info = SystemdServiceController().stop("acpid.service", timeout=1.0)
    assert conn.verbs == ["StopUnit"]
    assert (info.name, info.display_name, info.status) == ("acpid.service", "ACPI event daemon", ServiceState.STOPPED)


@pytest.mark.os_agnostic
def test_read_back_of_a_not_found_name_reports_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """LoadUnit answers a name with no unit file (not-found); its Description, the bare name, is not reported."""
    conn = FakeConn([], {})
    use_bus(monkeypatch, conn)
    info = SystemdServiceController().stop("ghost.service", timeout=1.0)
    assert (info.display_name, info.status, info.start_type) == ("", ServiceState.STOPPED, None)


def _orphan_service_conn(load_state: str, active_state: str) -> FakeConn:
    """A loaded ``busy.service`` whose ListUnits LoadState is ``load_state`` while it is ``active_state``.

    not-found: its unit file was deleted under it (no file, GetUnitFileState refuses). masked: a
    ``systemctl mask`` without ``--now`` left it running (its file state reads masked).
    """
    masked = load_state == "masked"
    return FakeConn(
        [("busy.service", "Busy daemon", active_state)],
        {("busy.service", _UNIT, "ActiveState"): active_state},
        frozenset({"busy.service"}) if masked else frozenset(),
        file_states={"busy.service": "masked"} if masked else None,
        load_states={"busy.service": load_state},
    )


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("load_state", "start_type"), [("not-found", None), ("masked", ServiceStartType.DISABLED)])
@pytest.mark.parametrize(
    ("active_state", "status"),
    [
        ("active", ServiceState.RUNNING),
        ("activating", ServiceState.START_PENDING),
        ("deactivating", ServiceState.STOP_PENDING),
        ("reloading", ServiceState.CONTINUE_PENDING),
    ],
)
def test_iter_services_lists_a_running_service_whose_unit_is_gone_or_masked(
    monkeypatch: pytest.MonkeyPatch,
    load_state: str,
    start_type: ServiceStartType | None,
    active_state: str,
    status: ServiceState,
) -> None:
    """Get-Service keeps listing a running service marked for deletion, and a masked one as Disabled/Running."""
    conn = _orphan_service_conn(load_state, active_state)
    use_bus(monkeypatch, conn)
    services = list(iter_services())
    assert [(s.name, s.display_name, s.status, s.start_type) for s in services] == [
        ("busy.service", "Busy daemon", status, start_type)
    ]


@pytest.mark.os_agnostic
@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("load_state", ["not-found", "masked"])
@pytest.mark.parametrize("active_state", ["inactive", "failed"])
def test_iter_services_skips_a_stopped_service_whose_unit_is_gone_or_masked(
    monkeypatch: pytest.MonkeyPatch, load_state: str, active_state: str, strict: bool
) -> None:
    """Stopped, a not-found or masked service is no service: only a reference or an unstartable name is left.

    Deliberate filtering, not a read failure, so ``strict`` skips it the same way.
    """
    conn = _orphan_service_conn(load_state, active_state)
    use_bus(monkeypatch, conn)
    assert list(iter_services(strict=strict)) == []


@pytest.mark.os_agnostic
def test_iter_services_lists_a_cached_not_found_service_whose_file_appeared(monkeypatch: pytest.MonkeyPatch) -> None:
    """systemd cached the name as not-found, then its file was written without a daemon-reload.

    ListUnits still reports the cached not-found, so that pass skips it; the unit-file pass must
    still list it, read through LoadUnit, which reloads it from the new file.
    """
    props: dict[tuple[str, str, str], Any] = {
        ("late.service", _UNIT, "ActiveState"): "inactive",
        ("late.service", _UNIT, "Description"): "Late daemon",
    }
    conn = FakeConn(
        [("late.service", "late.service", "inactive")],
        props,
        frozenset({"late.service"}),
        file_states={"late.service": "disabled"},
        load_states={"late.service": "not-found"},
        appeared=frozenset({"late.service"}),
    )
    use_bus(monkeypatch, conn)
    assert [(s.name, s.display_name, s.start_type) for s in iter_services()] == [
        ("late.service", "Late daemon", ServiceStartType.DISABLED)
    ]


@pytest.mark.os_agnostic
def test_read_back_of_a_running_not_found_service_reports_its_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """LoadUnit reads a service whose file was deleted under it as not-found, yet it still runs.

    The read-back after a stop that has not settled yet must say so, not report Stopped.
    """
    conn = _orphan_service_conn("not-found", "deactivating")
    use_bus(monkeypatch, conn)
    info = SystemdServiceController().stop("busy.service", wait=False)
    assert conn.verbs == ["StopUnit"]
    assert (info.name, info.status) == ("busy.service", ServiceState.STOP_PENDING)


def _settling_conn(
    active_state: str,
    *,
    failing: frozenset[str] = frozenset(),
    walks: dict[str, list[str]] | None = None,
    result: str | None = None,
) -> FakeConn:
    """A loaded service in ``active_state``; frozen there (like a hung stop) unless ``walks`` moves it.

    ``result`` is its ``Service.Result`` (unreadable when None).
    """
    props: dict[tuple[str, str, str], Any] = {
        ("wuauserv.service", _UNIT, "ActiveState"): active_state,
        ("wuauserv.service", _UNIT, "Description"): "Update daemon",
    }
    if result is not None:
        props[("wuauserv.service", systemd_dbus.SERVICE_IFACE, "Result")] = result
    return FakeConn([], props, frozenset({"wuauserv.service"}), failing=failing, walks=walks)


@pytest.mark.os_agnostic
def test_stop_without_wait_returns_the_state_right_after_stop_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """wait=False sends StopUnit and reads the unit back once, never polling it to inactive."""
    conn = _settling_conn("deactivating")
    use_bus(monkeypatch, conn)
    started = time.monotonic()
    info = SystemdServiceController().stop("wuauserv.service", wait=False)
    # The default 30 s timeout would be spent polling a unit that never leaves deactivating.
    assert time.monotonic() - started < 5
    assert conn.verbs == ["StopUnit"]
    assert info.status is ServiceState.STOP_PENDING
    assert conn.closed is True


@pytest.mark.os_agnostic
def test_a_waiting_stop_that_stays_deactivating_raises_operation_timeout_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deadline raises its own type, as on Windows, instead of returning the unsettled state."""
    conn = _settling_conn("deactivating")
    use_bus(monkeypatch, conn)
    with pytest.raises(OperationTimeoutError) as caught:
        SystemdServiceController().stop("wuauserv.service", timeout=0.3)
    assert caught.value.timeout == 0.3
    assert conn.closed is True


@pytest.mark.os_agnostic
def test_a_waiting_start_that_stays_activating_raises_operation_timeout_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """start and restart share the wait, so their deadline is the same distinct error."""
    use_bus(monkeypatch, _settling_conn("activating"))
    with pytest.raises(OperationTimeoutError) as caught:
        SystemdServiceController().start("wuauserv.service", timeout=0.3)
    assert caught.value.timeout == 0.3


@pytest.mark.os_agnostic
@pytest.mark.parametrize("wait", [True, False])
def test_a_refused_stop_unit_is_native_call_error_not_a_timeout(monkeypatch: pytest.MonkeyPatch, *, wait: bool) -> None:
    """A StopUnit systemd refuses stays a plain NativeCallError in both forms."""
    use_bus(monkeypatch, _settling_conn("active", failing=frozenset({"StopUnit"})))
    with pytest.raises(NativeCallError) as caught:
        SystemdServiceController().stop("wuauserv.service", wait=wait)
    assert not isinstance(caught.value, OperationTimeoutError)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("method", "verb", "walk"),
    [
        ("start", "StartUnit", ["activating", "activating", "inactive"]),
        ("restart", "RestartUnit", ["deactivating", "activating", "inactive"]),
    ],
)
def test_a_start_whose_job_ends_inactive_returns_promptly(
    monkeypatch: pytest.MonkeyPatch, method: str, verb: str, walk: list[str]
) -> None:
    """A Type=oneshot unit without RemainAfterExit (or a simple one exiting 0) ends inactive.

    Its job is done once the unit leaves activating, so the start is settled there and reports
    the state it reached instead of waiting for an active that never comes.
    """
    conn = _settling_conn("inactive", walks={verb: walk})
    use_bus(monkeypatch, conn)
    started = time.monotonic()
    info = getattr(SystemdServiceController(), method)("wuauserv.service", timeout=3.0)
    assert time.monotonic() - started < 2
    assert info.status is ServiceState.STOPPED
    assert conn.verbs == [verb]


@pytest.mark.os_agnostic
def test_a_restart_waits_for_its_job_not_for_the_active_state_it_started_from(monkeypatch: pytest.MonkeyPatch) -> None:
    """Right after RestartUnit an active unit still reads active; the restart is settled only when its job is."""
    conn = _settling_conn("active", walks={"RestartUnit": ["active", "deactivating", "activating", "active"]})
    use_bus(monkeypatch, conn)
    info = SystemdServiceController().restart("wuauserv.service", timeout=3.0)
    assert info.status is ServiceState.RUNNING
    # Every step of the walk was read: the wait did not stop at the leading 'active'.
    assert conn.steps_ahead("wuauserv.service") == ["active"]


@pytest.mark.os_agnostic
def test_a_stop_settles_when_its_job_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """A waiting stop of a deactivating unit returns Stopped once the stop job is done."""
    use_bus(monkeypatch, _settling_conn("active", walks={"StopUnit": ["deactivating", "deactivating", "inactive"]}))
    assert SystemdServiceController().stop("wuauserv.service", timeout=3.0).status is ServiceState.STOPPED


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("method", "verb", "walk"),
    [
        ("start", "StartUnit", ["activating", "activating", "failed"]),
        ("restart", "RestartUnit", ["deactivating", "activating", "failed"]),
    ],
)
def test_a_start_whose_job_ends_failed_raises_naming_the_result(
    monkeypatch: pytest.MonkeyPatch, method: str, verb: str, walk: list[str]
) -> None:
    """[C2]: a unit whose start job settles at failed did not start; that raises NativeCallError
    naming systemd's Service.Result, instead of returning a plain Stopped as if it had worked."""
    conn = _settling_conn("failed", walks={verb: walk}, result="exit-code")
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeCallError, match="exit-code") as caught:
        getattr(SystemdServiceController(), method)("wuauserv.service", timeout=3.0)
    assert not isinstance(caught.value, OperationTimeoutError)
    assert conn.verbs == [verb]
    assert conn.closed is True


def _refused_read_conn(active_state: str, refused: str, walks: dict[str, list[str]] | None = None) -> FakeConn:
    """The ``_settling_conn`` service, Result ``exit-code``, with its ``refused`` property read refused."""
    props: dict[tuple[str, str, str], Any] = {
        ("wuauserv.service", _UNIT, "ActiveState"): active_state,
        ("wuauserv.service", _UNIT, "Description"): "Update daemon",
        ("wuauserv.service", systemd_dbus.SERVICE_IFACE, "Result"): "exit-code",
    }
    return FakeConn(
        [],
        props,
        frozenset({"wuauserv.service"}),
        walks=walks,
        refused_reads=frozenset({("wuauserv.service", refused)}),
    )


@pytest.mark.os_agnostic
def test_a_failed_start_whose_result_read_is_refused_still_raises_the_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """[250] A refused Result read leaves the reason unnamed; the failed start is still the error raised."""
    conn = _refused_read_conn("failed", "Result", walks={"StartUnit": ["activating", "failed"]})
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeCallError, match=r"'wuauserv\.service' failed: systemd ended its job") as caught:
        SystemdServiceController().start("wuauserv.service", timeout=3.0)
    assert not isinstance(caught.value, NativeAccessDeniedError)
    assert "Result=" not in str(caught.value)


class _GetUnitBusyAfterFailed(FakeConn):
    """A bus whose GetUnit gets no reply once the unit has read ``failed``: only the Result lookup meets it."""

    def _get_unit(self, msg: Message) -> Reply:
        if self.reads and self.reads[-1][1] == "ActiveState":
            return Reply(("no reply",), error=True, error_name=NO_REPLY)
        return super()._get_unit(msg)


@pytest.mark.os_agnostic
def test_a_failed_start_whose_result_lookup_gets_no_reply_still_raises_the_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[350] The GetUnit behind the Result read failing leaves the reason unnamed, as a refused read does;
    the error raised is still that the start failed, never the lookup's own."""
    props: dict[tuple[str, str, str], Any] = {
        ("wuauserv.service", _UNIT, "ActiveState"): "failed",
        ("wuauserv.service", systemd_dbus.SERVICE_IFACE, "Result"): "exit-code",
    }
    conn = _GetUnitBusyAfterFailed(
        [], props, frozenset({"wuauserv.service"}), walks={"StartUnit": ["activating", "failed"]}
    )
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeCallError, match=r"'wuauserv\.service' failed: systemd ended its job") as caught:
        SystemdServiceController().start("wuauserv.service", timeout=3.0)
    assert "Result=" not in str(caught.value)


@pytest.mark.os_agnostic
def test_a_wait_whose_job_lookup_gets_no_reply_raises_instead_of_reporting_it_settled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[350] A busy systemd is not an unloaded unit: reading it as "no job" ended the wait at once and
    reported a stop that may still be running as finished."""
    props = {("wuauserv.service", _UNIT, "ActiveState"): "deactivating"}
    conn = FakeConn(
        [],
        props,
        frozenset({"wuauserv.service"}),
        lookup_errors={("GetUnit", "wuauserv.service"): NO_REPLY},
    )
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeCallError, match="NoReply"):
        SystemdServiceController().stop("wuauserv.service", timeout=3.0)
    assert conn.verbs == ["StopUnit"]
    assert conn.closed is True


@pytest.mark.os_agnostic
@pytest.mark.parametrize("strict", [False, True])
def test_a_listing_keeps_the_default_of_an_active_state_read_that_fails(
    monkeypatch: pytest.MonkeyPatch, *, strict: bool
) -> None:
    """[350] Only a verb's wait and read-back read strictly: one field of one unit must not end a listing."""
    conn = FakeConn(
        [],
        {("good.service", _UNIT, "Description"): "Good"},
        frozenset({"good.service"}),
        unloaded=frozenset({"good.service"}),
        broken_reads=frozenset({("good.service", "ActiveState")}),
    )
    use_bus(monkeypatch, conn)
    assert [(s.name, s.status) for s in iter_services(strict=strict)] == [("good.service", ServiceState.STOPPED)]


def _stop_without_wait(controller: SystemdServiceController) -> object:
    return controller.stop("wuauserv.service", wait=False)


def _disable(controller: SystemdServiceController) -> object:
    return controller.set_startup("wuauserv.service", ServiceStartType.DISABLED)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("verb", [_stop_without_wait, _disable], ids=["stop-no-wait", "set-startup"])
def test_a_read_back_whose_active_state_read_fails_raises_instead_of_reporting_stopped(
    monkeypatch: pytest.MonkeyPatch, verb: Callable[[SystemdServiceController], object]
) -> None:
    """[350] The unit is running and systemd does not answer the read: the default would report it as Stopped."""
    props = {("wuauserv.service", _UNIT, "ActiveState"): "active"}
    conn = FakeConn(
        [],
        props,
        frozenset({"wuauserv.service"}),
        broken_reads=frozenset({("wuauserv.service", "ActiveState")}),
    )
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeCallError, match="ActiveState"):
        verb(SystemdServiceController())
    assert conn.closed is True


@pytest.mark.os_agnostic
def test_a_stop_whose_unit_unloaded_under_the_wait_still_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    """[350] control: with no unit file left, GetUnit answers NoSuchUnit: no job, settled, and the absent unit
    reads back as stopped, because LoadUnit hands out an object that answers the not-found defaults
    (measured on 259)."""
    conn = FakeConn([], {})
    use_bus(monkeypatch, conn)
    info = SystemdServiceController().stop("wuauserv.service", timeout=3.0)
    assert info.status is ServiceState.STOPPED


@pytest.mark.os_agnostic
def test_a_refused_read_back_after_a_verb_raises_native_access_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    """[250] A read-back systemd refuses raises instead of reporting the service with default fields."""
    conn = _refused_read_conn("active", "Description")
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeAccessDeniedError, match="Description"):
        SystemdServiceController().start("wuauserv.service", timeout=3.0)
    assert conn.verbs == ["StartUnit"]
    assert conn.closed is True


@pytest.mark.os_agnostic
def test_a_failed_start_whose_result_cannot_be_read_still_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """[C2]: the failure is the ActiveState; an unreadable Result only leaves the reason unnamed."""
    conn = _settling_conn("failed", walks={"StartUnit": ["activating", "failed"]})
    use_bus(monkeypatch, conn)
    with pytest.raises(NativeCallError, match="failed"):
        SystemdServiceController().start("wuauserv.service", timeout=3.0)


def _many_loaded_conn(*, failing: frozenset[str] = frozenset()) -> FakeConn:
    """Twenty loaded services with unit files (svc17 disabled) plus a transient one with none, listed late."""
    names = [f"svc{i:02d}.service" for i in range(20)]
    units = [(name, f"Service {name}", "active") for name in names]
    units.insert(18, ("run-transient.service", "A transient unit", "active"))
    return FakeConn(
        units,
        {},
        frozenset(names),
        file_states={"svc17.service": "disabled"},
        failing=failing,
    )


@pytest.mark.os_agnostic
def test_iter_services_takes_late_start_types_from_the_one_unit_file_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the first loaded services the start types come from the listing the file pass needs anyway.

    The transient service has no unit file in the listing, so it still asks GetUnitFileState (and
    reads no start type, as before); every other answer equals what a per-unit lookup gives.
    """
    conn = _many_loaded_conn()
    use_bus(monkeypatch, conn)
    services = {s.name: s.start_type for s in iter_services()}
    assert len(services) == 21
    assert services["svc17.service"] is ServiceStartType.DISABLED
    assert services["run-transient.service"] is None
    assert all(services[f"svc{i:02d}.service"] is ServiceStartType.AUTOMATIC for i in range(20) if i != 17)
    assert conn.methods.count("GetUnitFileState") == 17  # the first 16 services plus the transient one
    assert conn.methods.count("ListUnitFilesByPatterns") == 1  # one listing serves both passes


@pytest.mark.os_agnostic
def test_iter_services_take_five_asks_five_lookups_and_no_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A short take stays cheap: no unit-file listing before the lookup budget is spent."""
    conn = _many_loaded_conn()
    use_bus(monkeypatch, conn)
    services = iter_services()
    assert [next(services).name for _ in range(5)] == [f"svc{i:02d}.service" for i in range(5)]
    assert conn.methods.count("GetUnitFileState") == 5
    assert "ListUnitFilesByPatterns" not in conn.methods
    assert "ListUnitFiles" not in conn.methods


@pytest.mark.os_agnostic
def test_a_failed_listing_falls_back_to_lookups_and_warns_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With no listing answering, every loaded service asks GetUnitFileState; the file pass warns once."""
    conn = _many_loaded_conn(failing=frozenset({"ListUnitFilesByPatterns", "ListUnitFiles"}))
    use_bus(monkeypatch, conn)
    with caplog.at_level(logging.DEBUG, logger=systemd_services.__name__):
        services = {s.name: s.start_type for s in iter_services()}
    assert services["svc17.service"] is ServiceStartType.DISABLED
    assert len(services) == 21
    assert conn.methods.count("GetUnitFileState") == 21
    assert [r.levelno for r in caplog.records if "unit files" in r.getMessage()] == [logging.WARNING]
