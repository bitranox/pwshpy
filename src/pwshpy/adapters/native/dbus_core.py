"""The jeepney loader and the error-reply test, shared by every jeepney adapter (systemd, Secret Service).

Both D-Bus adapters load jeepney the same lazy way and judge a reply the same way, so the two
live here rather than in either adapter: the Secret Service store has no business importing the
systemd module for them. ``jeepney`` (pure-Python D-Bus, a base Linux dependency) is imported
through ``importlib`` only when called, so importing this module is safe on Windows/macOS.

Contents:
    * :class:`Jeepney` - the lazily imported jeepney modules (the core and its blocking io).
    * :func:`load_jeepney` - import them, raising :class:`PlatformUnsupportedError` without jeepney.
    * :func:`is_error` - whether a reply is a D-Bus error, by jeepney's own ``MessageType``.
"""

from __future__ import annotations

import importlib
from typing import Any, NamedTuple

from ...domain.errors import PlatformUnsupportedError

#: The refusal for :func:`is_error` called without a core where jeepney is missing; every adapter
#: passes its bus's core, so only a direct caller reaches it and no adapter names the use.
_DBUS_UNSUPPORTED = "D-Bus needs Linux with jeepney (a base Linux dependency; reinstall pwshpy)."


class Jeepney(NamedTuple):
    """The two jeepney modules a D-Bus adapter uses: the core (messages, addresses) and its blocking io."""

    core: Any
    blocking: Any


def load_jeepney(unsupported: str) -> Jeepney:
    """Import jeepney (core + blocking io) lazily, so importing an adapter is safe off Linux.

    Args:
        unsupported: The message of the :class:`PlatformUnsupportedError` raised without jeepney,
            naming what the caller needed it for (jeepney is a base Linux dependency, so only an
            odd Linux install, or another OS, lacks it).

    Returns:
        The imported modules.

    Raises:
        PlatformUnsupportedError: jeepney is not installed.
    """
    try:
        core = importlib.import_module("jeepney")
        blocking = importlib.import_module("jeepney.io.blocking")
    except ImportError as exc:  # pragma: no cover - jeepney is a base Linux dep
        raise PlatformUnsupportedError(unsupported) from exc
    return Jeepney(core=core, blocking=blocking)


def is_error(reply: Any, *, core: Any = None) -> bool:
    """Whether a D-Bus ``reply`` is an error reply, judged by jeepney's own ``MessageType``.

    Args:
        reply: A reply as jeepney's ``send_and_get_reply`` returns it.
        core: The jeepney core module the reply came from (``Bus.core``). Passed by every adapter
            call, so the module the connection was opened with decides, and a test bus that stands in
            for jeepney (which is Linux-only) supplies its ``MessageType`` the same way. Omitted, the
            installed jeepney is loaded.

    Returns:
        True when the reply's message type is ``MessageType.error``.

    Raises:
        PlatformUnsupportedError: ``core`` is omitted and jeepney is not installed.
    """
    jeepney_core: Any = core if core is not None else load_jeepney(_DBUS_UNSUPPORTED).core
    return bool(reply.header.message_type is jeepney_core.MessageType.error)


__all__ = ["Jeepney", "is_error", "load_jeepney"]
