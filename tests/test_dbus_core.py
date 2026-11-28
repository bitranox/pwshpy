"""The jeepney loader and the error-reply test shared by every D-Bus adapter (``dbus_core``).

The fake core runs on every OS; the tests on replies jeepney built itself run where jeepney is
installed (Linux), proving the shared helpers judge the real library's objects too.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys

import pytest
from systemd_fake_bus import FakeCore, MessageType, Reply

from pwshpy.adapters.native import dbus_core, secret_service, systemd_dbus

_HAS_JEEPNEY = importlib.util.find_spec("jeepney") is not None
_MOVED = ("Jeepney", "load_jeepney", "is_error")


@pytest.mark.os_agnostic
def test_dbus_core_owns_the_shared_helpers() -> None:
    """The three helpers are dbus_core's public API, and its __all__ lists exactly them."""
    assert sorted(dbus_core.__all__) == sorted(_MOVED)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("name", _MOVED)
def test_systemd_dbus_no_longer_exports_the_shared_helpers(name: str) -> None:
    """systemd_dbus uses them but does not offer them: a caller imports them from dbus_core."""
    assert name not in systemd_dbus.__all__


@pytest.mark.os_agnostic
def test_both_adapters_use_the_one_shared_copy() -> None:
    """systemd and the Secret Service judge replies with the same function, so they cannot drift."""
    assert systemd_dbus.is_error is dbus_core.is_error
    assert secret_service.is_error is dbus_core.is_error
    assert secret_service.load_jeepney is dbus_core.load_jeepney


@pytest.mark.os_agnostic
@pytest.mark.parametrize("message_type", ["method_call", "method_return", "error", "signal"])
def test_is_error_compares_the_reply_type_against_the_cores_message_type(message_type: str) -> None:
    """Only ``MessageType.error`` of the core the bus carries is an error; every other D-Bus message type is not."""
    reply = Reply((), message_type=MessageType[message_type])
    assert dbus_core.is_error(reply, core=FakeCore()) is (message_type == "error")


@pytest.mark.os_agnostic
def test_is_error_does_not_take_a_lookalike_type_for_an_error() -> None:
    """A reply type that merely NAMES itself "error" is not jeepney's error type, so it is no error reply."""
    lookalike = type("T", (), {"name": "error"})
    reply = Reply((), message_type=lookalike)
    assert dbus_core.is_error(reply, core=FakeCore()) is False


@pytest.mark.os_linux
@pytest.mark.skipif(not _HAS_JEEPNEY, reason="needs jeepney (a Linux-only dependency)")
def test_is_error_without_a_core_judges_a_real_jeepney_reply() -> None:
    """With no core given, the installed jeepney decides, on replies jeepney itself built."""
    jeepney = importlib.import_module("jeepney")
    call = jeepney.new_method_call(jeepney.DBusAddress("/x", bus_name="x.y", interface="x.y"), "M")
    assert dbus_core.is_error(jeepney.new_error(call, "x.y.Failed", "s", ("no",))) is True
    assert dbus_core.is_error(jeepney.new_method_return(call)) is False


@pytest.mark.os_linux
@pytest.mark.skipif(not _HAS_JEEPNEY, reason="needs jeepney (a Linux-only dependency)")
def test_load_jeepney_returns_the_core_and_its_blocking_io() -> None:
    """The loader hands back the installed modules, the core and ``jeepney.io.blocking``."""
    loaded = dbus_core.load_jeepney("unused: jeepney is installed here")
    assert loaded.core is sys.modules["jeepney"]
    assert loaded.blocking is sys.modules["jeepney.io.blocking"]
