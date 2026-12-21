"""Native event log on Linux via the systemd journal (journald).

The portable counterpart to the win32evtlog adapter: reads system events from journald.
It **streams** through a journald cursor (one entry at a time, newest first), so it holds
the memory-bounded discipline exactly - ``get_win_event(...).take(10)`` reads only the ten
most-recent entries no matter how large the journal.

``systemd.journal`` (the ``systemd-python`` package) is Linux-only, so it is loaded lazily
through ``importlib`` and funnelled through an ``Any`` alias (the same seam the registry /
pwd-grp adapters use): importing this module is safe on Windows and macOS, and calling it
off Linux raises :class:`PlatformUnsupportedError`.

Contents:
    * :func:`to_event_level` - syslog PRIORITY (0-7) -> canonical :class:`EventLevel` (pure).
    * :func:`to_entry` - one journal-entry dict -> :class:`EventLogEntry` (pure).
    * :func:`iter_event_log` - stream the journal newest-first.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from typing import Any, cast

from ...domain.enums import EventLevel
from ...domain.errors import PlatformUnsupportedError
from ...domain.records import EventLogEntry
from .marshal import native_error


def _load_journal() -> Any:
    """Import ``systemd.journal`` (the real one), working around lib_log_rich's stub.

    lib_log_rich registers an empty ``systemd`` / ``systemd.journal`` in ``sys.modules``
    (its optional-journald-backend handling) that has no ``Reader`` and shadows the real
    ``systemd-python`` package. If the cached module lacks ``Reader``, evict that stub and
    load the real package (lib_log_rich keeps its own reference, so it is unaffected).
    """
    cached = sys.modules.get("systemd.journal")
    if cached is not None and hasattr(cached, "Reader"):
        return cached
    sys.modules.pop("systemd.journal", None)
    sys.modules.pop("systemd", None)
    try:
        journal = importlib.import_module("systemd.journal")
    except ImportError as exc:  # pragma: no cover - only off Linux / without systemd-python
        raise PlatformUnsupportedError(
            "the event log needs Windows (win32evtlog), or Linux with the journald extra "
            "(pip install 'pwshpy[journald]')."
        ) from exc
    if not hasattr(journal, "Reader"):  # pragma: no cover - defensive
        raise PlatformUnsupportedError("systemd.journal has no Reader; reinstall the systemd-python package.")
    return journal


# syslog PRIORITY levels (RFC 5424): 0 emerg .. 7 debug.
_EMERG = 0
_DEBUG = 7
_CRIT_MAX = 2  # emerg / alert / crit
_ERR = 3
_WARNING = 4
_INFO_MAX = 6  # notice / info (5 and 6)
_DEFAULT_PRIORITY = 6  # info, when an entry carries no PRIORITY field


def to_event_level(priority: int) -> EventLevel:
    """Map a syslog ``PRIORITY`` (0-7) to the canonical :class:`EventLevel`.

    A priority outside 0-7 is none syslog defines, so it reads as :attr:`EventLevel.UNKNOWN`
    rather than as the nearest end of the range.

    Example:
        >>> to_event_level(3).value, to_event_level(4).value, to_event_level(6).value
        ('Error', 'Warning', 'Information')
        >>> to_event_level(9).value
        'Unknown'
    """
    if not _EMERG <= priority <= _DEBUG:
        return EventLevel.UNKNOWN
    if priority <= _CRIT_MAX:
        return EventLevel.CRITICAL
    if priority == _ERR:
        return EventLevel.ERROR
    if priority == _WARNING:
        return EventLevel.WARNING
    if priority <= _INFO_MAX:
        return EventLevel.INFORMATION
    return EventLevel.VERBOSE  # 7 debug


def _field_values(value: object) -> list[object]:
    """A journal field as the list of its values: a field an entry holds twice arrives as a list."""
    return list(cast("list[object]", value)) if isinstance(value, list) else [value]


def _field_text(value: object) -> str:
    """A journal field as text, whatever the program that logged it wrote.

    systemd-python returns the raw bytes of a value that is not UTF-8, and a list when an entry holds
    the field more than once. Any local program can log such an entry, so neither may end the
    stream: undecodable bytes read as U+FFFD, repeated values as one line each.

    Example:
        >>> _field_text("up"), _field_text(b"up"), _field_text(["a", "b"])
        ('up', 'up', 'a\\nb')
    """
    return "\n".join(
        item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
        for item in _field_values(value)
    )


def _entry_level(value: object) -> EventLevel:
    """The level of an entry's ``PRIORITY`` field; the most severe one when it is repeated.

    A value that is no number is a priority syslog does not define, so it reads as
    :attr:`EventLevel.UNKNOWN`; an entry without the field is informational.

    Example:
        >>> _entry_level(None).value, _entry_level([6, 3]).value, _entry_level(b"urgent").value
        ('Information', 'Error', 'Unknown')
    """
    if value is None:
        return to_event_level(_DEFAULT_PRIORITY)
    numbers = [item for item in _field_values(value) if isinstance(item, int)]
    defined = [number for number in numbers if _EMERG <= number <= _DEBUG]
    return to_event_level(min(defined)) if defined else EventLevel.UNKNOWN


def to_entry(log_name: str, entry: Mapping[str, Any]) -> EventLogEntry:
    """Marshal one journal-entry mapping into an :class:`EventLogEntry`.

    journald exposes no stable numeric record/event id (its identity is the string cursor),
    so ``record_id`` and ``event_id`` are 0; the useful fields - time, level, provider, host,
    uid, message - all map. The timestamp is normalized to aware UTC. A field that is not UTF-8 or that
    the entry holds more than once still reads as text (:func:`_field_text`).

    Example:
        >>> from datetime import datetime, timezone
        >>> e = to_entry("System", {"PRIORITY": 3, "MESSAGE": "boom", "SYSLOG_IDENTIFIER": "sshd",
        ...     "_HOSTNAME": "box", "_UID": 0,
        ...     "__REALTIME_TIMESTAMP": datetime(2026, 1, 1, tzinfo=timezone.utc)})
        >>> e.level.value, e.provider_name, e.user_id, e.message
        ('Error', 'sshd', '0', 'boom')
    """
    timestamp = entry.get("__REALTIME_TIMESTAMP")
    time_created = timestamp.astimezone(timezone.utc) if isinstance(timestamp, datetime) else None
    uid = entry.get("_UID")
    message = entry.get("MESSAGE")
    return EventLogEntry(
        log_name=log_name,
        record_id=0,
        event_id=0,
        level=_entry_level(entry.get("PRIORITY")),
        provider_name=_field_text(
            entry.get("SYSLOG_IDENTIFIER") or entry.get("_SYSTEMD_UNIT") or entry.get("_COMM") or ""
        ),
        time_created=time_created,
        machine_name=_field_text(entry.get("_HOSTNAME") or ""),
        user_id=None if uid is None else _field_text(uid),
        message=None if message is None else _field_text(message),
    )


def iter_event_log(log_name: str) -> Iterator[EventLogEntry]:
    """Stream the systemd journal newest-first as :class:`EventLogEntry` records (like Get-WinEvent).

    ``log_name`` is a systemd unit filter (``"sshd"`` / ``"nginx.service"``); ``"System"``,
    ``"*"`` or an empty string reads the whole journal. Per journalctl(1), root and members of
    ``systemd-journal``, ``adm`` or ``wheel`` read the whole system journal; anyone else reads
    only the entries their own journal files hold.

    Example:
        >>> import sys
        >>> callable(iter_event_log)
        True
    """
    journal = _load_journal()
    try:
        reader = journal.Reader()
    except OSError as exc:
        raise native_error(f"cannot open the systemd journal: {exc}", exc) from exc
    try:
        if log_name and log_name not in ("System", "*"):
            unit = log_name if "." in log_name else f"{log_name}.service"
            reader.add_match(_SYSTEMD_UNIT=unit)
        reader.seek_tail()
        while True:
            entry = reader.get_previous()
            if not entry:
                break
            yield to_entry(log_name, entry)
    except OSError as exc:
        raise native_error(f"error reading the systemd journal: {exc}", exc) from exc
    finally:
        reader.close()


__all__ = ["iter_event_log", "to_entry", "to_event_level"]
