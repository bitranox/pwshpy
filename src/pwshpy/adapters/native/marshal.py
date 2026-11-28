"""Shared marshaling seam for native values -> domain types.

One place converts foreign native representations into the domain object model,
so native adapters stay thin and the mapping is tested once.  .NET has its own
PSObject marshaling; both feed the same records.  The conversions are pure; the one
exception is :func:`skip_or_raise`, the shared skip-or-raise rule for an item a
listing cannot read, which logs a WARNING in its lenient mode.

Contents:
    * :func:`epoch_to_datetime` - POSIX timestamp -> aware UTC ``datetime``.
    * :func:`to_process_status` - raw status string -> :class:`ProcessStatus`.
    * :func:`to_task_run_level` / :func:`com_date_to_datetime` / :func:`to_task_result` -
      Task Scheduler principal run level, COM dates and ``LastTaskResult``.
    * :func:`to_task_duration` / :func:`to_task_multiple_instances` /
      :func:`from_task_multiple_instances` - Task Scheduler ``ExecutionTimeLimit`` and
      ``MultipleInstances``.
    * :func:`to_integrity_level` - mandatory-label RID -> :class:`IntegrityLevel`.
    * :func:`skip_or_raise` - the lenient/strict contract for an item a listing cannot read.
    * :func:`is_com_error` / :func:`com_hresult` / :func:`com_outer_hresult` /
      :func:`com_error_text` - recognise a pywin32 COM/Win32 error and read its unsigned
      HRESULT (unwrapped or as carried) and its text.
    * :func:`native_error` / :func:`native_error_for_hresult` - the typed
      :class:`~pwshpy.domain.errors.NativeCallError` for a caught native failure or a bare
      HRESULT, upgraded to :class:`~pwshpy.domain.errors.NativeAccessDeniedError` for a
      refusal for lack of rights.
"""

from __future__ import annotations

import errno
import logging
import re
import socket
from datetime import datetime, timedelta, timezone
from typing import Final, NamedTuple, cast

from ...domain.enums import (
    AceType,
    AddressFamily,
    ConnectionState,
    EventLevel,
    IntegrityLevel,
    ProcessStatus,
    RegistryHive,
    RegistryValueType,
    ServiceKind,
    ServiceStartType,
    ServiceState,
    TaskMultipleInstances,
    TaskRunLevel,
    TaskState,
    TransportProtocol,
)
from ...domain.errors import ConfigurationError, NativeAccessDeniedError, NativeCallError


def epoch_to_datetime(value: float | None) -> datetime | None:
    """Convert a POSIX timestamp to an aware UTC ``datetime`` (``None`` passes through).

    Example:
        >>> epoch_to_datetime(0)
        datetime.datetime(1970, 1, 1, 0, 0, tzinfo=datetime.timezone.utc)
        >>> epoch_to_datetime(None) is None
        True
    """
    if value is None:
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc)


def to_process_status(raw: str | None) -> ProcessStatus:
    """Map a native status string to :class:`ProcessStatus`, falling back to ``UNKNOWN``.

    Example:
        >>> to_process_status("running") is ProcessStatus.RUNNING
        True
        >>> to_process_status("something-new") is ProcessStatus.UNKNOWN
        True
        >>> to_process_status(None) is ProcessStatus.UNKNOWN
        True
    """
    if raw is None:
        return ProcessStatus.UNKNOWN
    try:
        return ProcessStatus(raw)
    except ValueError:
        return ProcessStatus.UNKNOWN


def to_process_name(raw: str | None, *, strip_exe: bool) -> str:
    """Normalize a psutil process name toward ``Get-Process`` semantics.

    psutil reports the executable file name (``python.exe`` on Windows); the
    PowerShell ``Get-Process`` reference reports the base name (``python``).
    When ``strip_exe`` is set (the adapter passes ``sys.platform == 'win32'``) a
    single trailing ``.exe`` is removed so pwshpy matches Get-Process; otherwise
    the name is returned verbatim (a Wine ``foo.exe`` on Linux keeps its suffix).

    Example:
        >>> to_process_name("python.exe", strip_exe=True)
        'python'
        >>> to_process_name("python.exe", strip_exe=False)
        'python.exe'
        >>> to_process_name(None, strip_exe=True)
        ''
    """
    name = raw or ""
    if strip_exe and name.lower().endswith(".exe"):
        return name[:-4]
    return name


def to_connection_state(raw: str | None) -> ConnectionState:
    """Map a native TCP-state string to :class:`ConnectionState` (fallback ``NONE``).

    Example:
        >>> to_connection_state("LISTEN") is ConnectionState.LISTEN
        True
        >>> to_connection_state("something-odd") is ConnectionState.NONE
        True
        >>> to_connection_state(None) is ConnectionState.NONE
        True
    """
    if raw is None:
        return ConnectionState.NONE
    try:
        return ConnectionState(raw)
    except ValueError:
        return ConnectionState.NONE


def to_transport_protocol(socket_type: int) -> TransportProtocol:
    """Map a socket type to :class:`TransportProtocol` (stream is TCP, else UDP).

    Example:
        >>> import socket
        >>> to_transport_protocol(socket.SOCK_STREAM) is TransportProtocol.TCP
        True
        >>> to_transport_protocol(socket.SOCK_DGRAM) is TransportProtocol.UDP
        True
    """
    return TransportProtocol.TCP if socket_type == socket.SOCK_STREAM else TransportProtocol.UDP


def to_address_family(family: int) -> AddressFamily:
    """Map a socket address family to :class:`AddressFamily` (fallback ``OTHER``).

    Example:
        >>> import socket
        >>> to_address_family(socket.AF_INET) is AddressFamily.IPV4
        True
        >>> to_address_family(socket.AF_INET6) is AddressFamily.IPV6
        True
        >>> to_address_family(socket.AF_UNSPEC) is AddressFamily.OTHER
        True
    """
    if family == socket.AF_INET:
        return AddressFamily.IPV4
    if family == socket.AF_INET6:
        return AddressFamily.IPV6
    return AddressFamily.OTHER


# Native win32 REG_* type ids -> RegistryValueType (see winreg REG_* constants).
_REGISTRY_TYPE_BY_INT: dict[int, RegistryValueType] = {
    0: RegistryValueType.REG_NONE,
    1: RegistryValueType.REG_SZ,
    2: RegistryValueType.REG_EXPAND_SZ,
    3: RegistryValueType.REG_BINARY,
    4: RegistryValueType.REG_DWORD,
    5: RegistryValueType.REG_DWORD_BIG_ENDIAN,
    6: RegistryValueType.REG_LINK,
    7: RegistryValueType.REG_MULTI_SZ,
    8: RegistryValueType.REG_RESOURCE_LIST,
    9: RegistryValueType.REG_FULL_RESOURCE_DESCRIPTOR,
    10: RegistryValueType.REG_RESOURCE_REQUIREMENTS_LIST,
    11: RegistryValueType.REG_QWORD,
}

# Both short (HKLM) and long (HKEY_LOCAL_MACHINE) hive tokens, upper-cased.
_REGISTRY_HIVE_BY_NAME: dict[str, RegistryHive] = {
    "HKEY_CLASSES_ROOT": RegistryHive.HKCR,
    "HKCR": RegistryHive.HKCR,
    "HKEY_CURRENT_USER": RegistryHive.HKCU,
    "HKCU": RegistryHive.HKCU,
    "HKEY_LOCAL_MACHINE": RegistryHive.HKLM,
    "HKLM": RegistryHive.HKLM,
    "HKEY_USERS": RegistryHive.HKU,
    "HKU": RegistryHive.HKU,
    "HKEY_CURRENT_CONFIG": RegistryHive.HKCC,
    "HKCC": RegistryHive.HKCC,
}


def to_registry_value_type(value_type: int) -> RegistryValueType:
    """Map a native ``REG_*`` type id to :class:`RegistryValueType` (fallback ``UNKNOWN``).

    An id no member names reads as UNKNOWN rather than as ``REG_NONE``: REG_NONE is a real type
    a value can have, so the fallback would claim something the registry never said.

    Example:
        >>> to_registry_value_type(1) is RegistryValueType.REG_SZ
        True
        >>> to_registry_value_type(11) is RegistryValueType.REG_QWORD
        True
        >>> to_registry_value_type(999) is RegistryValueType.UNKNOWN
        True
    """
    return _REGISTRY_TYPE_BY_INT.get(value_type, RegistryValueType.UNKNOWN)


_REGISTRY_TYPE_TO_INT: dict[RegistryValueType, int] = {v: k for k, v in _REGISTRY_TYPE_BY_INT.items()}


def from_registry_value_type(value_type: RegistryValueType) -> int:
    """Map a :class:`RegistryValueType` back to its native ``REG_*`` type id (for writes).

    Raises:
        ConfigurationError: ``value_type`` is :attr:`~RegistryValueType.UNKNOWN`, which only
            marks a value read back with a type id pwshpy does not name; it has no id to write.

    Example:
        >>> from_registry_value_type(RegistryValueType.REG_SZ)
        1
        >>> from_registry_value_type(RegistryValueType.REG_QWORD)
        11
        >>> from_registry_value_type(RegistryValueType.UNKNOWN)
        Traceback (most recent call last):
        ...
        pwshpy.domain.errors.ConfigurationError: registry value type 'Unknown' cannot be written: ...
    """
    try:
        return _REGISTRY_TYPE_TO_INT[value_type]
    except KeyError:
        raise ConfigurationError(_unwritable("registry value type", value_type)) from None


def to_registry_hive(name: str) -> RegistryHive:
    """Map a hive token (short ``HKLM`` or long ``HKEY_LOCAL_MACHINE``) to :class:`RegistryHive`.

    Raises ``KeyError`` for an unknown hive; the adapter maps that to a clean
    :class:`~pwshpy.domain.errors.NativeCallError`.

    Example:
        >>> to_registry_hive("HKLM") is RegistryHive.HKLM
        True
        >>> to_registry_hive("hkey_current_user") is RegistryHive.HKCU
        True
    """
    return _REGISTRY_HIVE_BY_NAME[name.upper()]


def normalize_registry_data(data: bytes | int | str | list[str] | None) -> str | int | list[str] | None:
    """Normalize a raw registry datum to a JSON-safe value (``bytes`` -> hex string).

    Example:
        >>> normalize_registry_data(bytes([0, 255]))
        '00ff'
        >>> normalize_registry_data(["a", "b"])
        ['a', 'b']
        >>> normalize_registry_data(4)
        4
    """
    if isinstance(data, bytes):
        return data.hex()
    return data


# win32 SERVICE_* current-state ids -> ServiceState.
_SERVICE_STATE_BY_INT: dict[int, ServiceState] = {
    1: ServiceState.STOPPED,
    2: ServiceState.START_PENDING,
    3: ServiceState.STOP_PENDING,
    4: ServiceState.RUNNING,
    5: ServiceState.CONTINUE_PENDING,
    6: ServiceState.PAUSE_PENDING,
    7: ServiceState.PAUSED,
}

# win32 SERVICE_*_START ids -> ServiceStartType.
_SERVICE_START_TYPE_BY_INT: dict[int, ServiceStartType] = {
    0: ServiceStartType.BOOT,
    1: ServiceStartType.SYSTEM,
    2: ServiceStartType.AUTOMATIC,
    3: ServiceStartType.MANUAL,
    4: ServiceStartType.DISABLED,
}

# Primary service-type bits, checked in priority order (interactive flag last).
_SERVICE_KIND_BITS: tuple[tuple[int, ServiceKind], ...] = (
    (0x01, ServiceKind.KERNEL_DRIVER),
    (0x02, ServiceKind.FILE_SYSTEM_DRIVER),
    (0x04, ServiceKind.ADAPTER),
    (0x08, ServiceKind.RECOGNIZER_DRIVER),
    (0x10, ServiceKind.WIN32_OWN_PROCESS),
    (0x20, ServiceKind.WIN32_SHARE_PROCESS),
    (0x100, ServiceKind.INTERACTIVE_PROCESS),
)


def to_service_state(state: int) -> ServiceState:
    """Map a win32 ``SERVICE_*`` state id to :class:`ServiceState` (fallback ``UNKNOWN``).

    An id no member names reads as UNKNOWN, never as ``STOPPED``: a caller acting on "stopped"
    (starting it, or treating it as down) would act on a state the service never reported.

    Example:
        >>> to_service_state(4) is ServiceState.RUNNING
        True
        >>> to_service_state(1) is ServiceState.STOPPED
        True
        >>> to_service_state(99) is ServiceState.UNKNOWN
        True
    """
    return _SERVICE_STATE_BY_INT.get(state, ServiceState.UNKNOWN)


def to_service_start_type(start_type: int) -> ServiceStartType:
    """Map a win32 ``SERVICE_*_START`` id to :class:`ServiceStartType` (fallback ``UNKNOWN``).

    An id no member names reads as UNKNOWN, never as ``MANUAL``, a real start mode.

    Example:
        >>> to_service_start_type(2) is ServiceStartType.AUTOMATIC
        True
        >>> to_service_start_type(4) is ServiceStartType.DISABLED
        True
        >>> to_service_start_type(99) is ServiceStartType.UNKNOWN
        True
    """
    return _SERVICE_START_TYPE_BY_INT.get(start_type, ServiceStartType.UNKNOWN)


_SERVICE_START_TYPE_TO_INT: dict[ServiceStartType, int] = {v: k for k, v in _SERVICE_START_TYPE_BY_INT.items()}


def from_service_start_type(start_type: ServiceStartType) -> int:
    """Map a :class:`ServiceStartType` back to its win32 ``SERVICE_*_START`` id (for ChangeServiceConfig).

    Raises:
        ConfigurationError: ``start_type`` is :attr:`~ServiceStartType.UNKNOWN`, which only marks
            a start mode read back that pwshpy does not name; it has no id to write.

    Example:
        >>> from_service_start_type(ServiceStartType.AUTOMATIC)
        2
        >>> from_service_start_type(ServiceStartType.DISABLED)
        4
        >>> from_service_start_type(ServiceStartType.UNKNOWN)
        Traceback (most recent call last):
        ...
        pwshpy.domain.errors.ConfigurationError: service start type 'Unknown' cannot be written: ...
    """
    try:
        return _SERVICE_START_TYPE_TO_INT[start_type]
    except KeyError:
        raise ConfigurationError(_unwritable("service start type", start_type)) from None


def _unwritable(what: str, member: RegistryValueType | ServiceStartType) -> str:
    """The refusal text for a write of a member that only describes an unrecognised read.

    Example:
        >>> _unwritable("service start type", ServiceStartType.UNKNOWN)
        "service start type 'Unknown' cannot be written: it marks a value pwshpy read back but does not recognise"
    """
    return f"{what} {member.value!r} cannot be written: it marks a value pwshpy read back but does not recognise"


def to_service_kind(service_type: int) -> ServiceKind:
    """Map win32 service-type flags to the primary :class:`ServiceKind`.

    Drivers win over process types; the interactive-process flag is used only
    when no other bit is set.

    Example:
        >>> to_service_kind(0x20) is ServiceKind.WIN32_SHARE_PROCESS
        True
        >>> to_service_kind(0x10 | 0x100) is ServiceKind.WIN32_OWN_PROCESS
        True
    """
    for bit, kind in _SERVICE_KIND_BITS:
        if service_type & bit:
            return kind
    return ServiceKind.WIN32_OWN_PROCESS


# win32 event Level ids -> EventLevel (mirrors .NET StandardEventLevel).
_EVENT_LEVEL_BY_INT: dict[int, EventLevel] = {
    0: EventLevel.LOG_ALWAYS,
    1: EventLevel.CRITICAL,
    2: EventLevel.ERROR,
    3: EventLevel.WARNING,
    4: EventLevel.INFORMATION,
    5: EventLevel.VERBOSE,
}

_EVENT_TIME_RE = re.compile(r"^(?P<base>.*T\d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d+))?(?P<tz>.*)$")


def to_event_level(level: int) -> EventLevel:
    """Map a win32 event ``Level`` id to :class:`EventLevel` (fallback ``UNKNOWN``).

    A provider may define its own levels above 5; such an id reads as UNKNOWN, never as
    ``INFORMATION``, so a filter for errors or warnings is not told a severity the event lacks.

    Example:
        >>> to_event_level(2) is EventLevel.ERROR
        True
        >>> to_event_level(99) is EventLevel.UNKNOWN
        True
    """
    return _EVENT_LEVEL_BY_INT.get(level, EventLevel.UNKNOWN)


def parse_event_time(system_time: str | None) -> datetime | None:
    """Parse an event XML ``SystemTime`` (ISO 8601, 100-ns precision) to an aware UTC datetime.

    The FILETIME fraction has up to 7 digits; Python's datetime caps at 6, so it
    is truncated.

    Example:
        >>> parse_event_time("2026-07-07T15:03:14.2206901Z")
        datetime.datetime(2026, 7, 7, 15, 3, 14, 220690, tzinfo=datetime.timezone.utc)
        >>> parse_event_time(None) is None
        True
    """
    if not system_time:
        return None
    text = system_time.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    match = _EVENT_TIME_RE.match(text)
    if match is None:  # pragma: no cover - defensive; EvtRender always emits ISO
        return None
    frac = match.group("frac")
    iso = match.group("base") + (f".{frac[:6]}" if frac else "") + match.group("tz")
    try:
        return datetime.fromisoformat(iso)
    except ValueError:  # pragma: no cover - defensive
        return None


# Task Scheduler TASK_STATE ids -> TaskState.
_TASK_STATE_BY_INT: dict[int, TaskState] = {
    0: TaskState.UNKNOWN,
    1: TaskState.DISABLED,
    2: TaskState.QUEUED,
    3: TaskState.READY,
    4: TaskState.RUNNING,
}


def to_task_state(state: int) -> TaskState:
    """Map a Task Scheduler ``TASK_STATE`` id to :class:`TaskState` (fallback ``UNKNOWN``).

    Example:
        >>> to_task_state(3) is TaskState.READY
        True
        >>> to_task_state(99) is TaskState.UNKNOWN
        True
    """
    return _TASK_STATE_BY_INT.get(state, TaskState.UNKNOWN)


def to_task_run_level(value: int) -> TaskRunLevel:
    """Map ``TASK_RUNLEVEL`` (0 limited, 1 highest) to :class:`TaskRunLevel`.

    Example:
        >>> to_task_run_level(1) is TaskRunLevel.HIGHEST, to_task_run_level(0) is TaskRunLevel.LIMITED
        (True, True)
    """
    return TaskRunLevel.HIGHEST if value == 1 else TaskRunLevel.LIMITED


#: Lower bound of each mandatory integrity band (winnt.h SECURITY_MANDATORY_*_RID), highest first.
#: Bands, not exact values: a token can carry an in-between RID such as MEDIUM_PLUS (0x2100).
_INTEGRITY_BANDS = (
    (0x5000, IntegrityLevel.PROTECTED),
    (0x4000, IntegrityLevel.SYSTEM),
    (0x3000, IntegrityLevel.HIGH),
    (0x2000, IntegrityLevel.MEDIUM),
    (0x1000, IntegrityLevel.LOW),
)


def to_integrity_level(rid: int) -> IntegrityLevel:
    """Map a mandatory-label RID (the last part of ``S-1-16-<rid>``) to :class:`IntegrityLevel`.

    Example:
        >>> to_integrity_level(0x3000).value, to_integrity_level(0x2100).value, to_integrity_level(0).value
        ('High', 'Medium', 'Untrusted')
    """
    for floor, level in _INTEGRITY_BANDS:
        if rid >= floor:
            return level
    return IntegrityLevel.UNTRUSTED


# Task Scheduler "no value" sentinels, kept together in one place. Measured on a real Task
# Scheduler (Windows 11 25H2, 2026-10-21): a task that never ran reads LastRunTime 1999-11-30
# 00:00 (Get-ScheduledTaskInfo prints the same date, so it is the service's own sentinel, not a
# pywin32 artefact) and LastTaskResult SCHED_S_TASK_HAS_NOT_RUN; a task with no next run reads
# NextRunTime as the VT_DATE zero 1899-12-30; a task that is running reads LastTaskResult
# SCHED_S_TASK_RUNNING until it finishes.
_COM_DATE_NEVER_BEFORE_YEAR = 1900  # any COM date before this is the VT_DATE zero (1899-12-30)
_TASK_NEVER_RAN = datetime(1999, 11, 30)  # LastRunTime of a task that never ran
_TASK_HAS_NOT_RUN = 0x41303  # SCHED_S_TASK_HAS_NOT_RUN: LastTaskResult of a task that never ran
_TASK_RUNNING = 0x41301  # SCHED_S_TASK_RUNNING: LastTaskResult while the task runs (no result yet)
_TASK_NO_RESULT = frozenset({_TASK_HAS_NOT_RUN, _TASK_RUNNING})


def com_date_to_datetime(value: datetime | None) -> datetime | None:
    """Map a Task Scheduler COM date (local wall time) to aware UTC; the "never" sentinels -> None.

    The repeated hour at a DST fall-back resolves to the DST offset (fold=0): a VT_DATE cannot
    carry which of the two instants it meant.

    Example:
        >>> com_date_to_datetime(datetime(1899, 12, 30)) is None, com_date_to_datetime(datetime(1999, 11, 30)) is None
        (True, True)
        >>> labelled = com_date_to_datetime(datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc))
        >>> labelled == datetime(2026, 10, 21, 12, 0).astimezone(timezone.utc)
        True
    """
    if value is None:
        return None
    # A VT_DATE has no zone and holds local wall time, yet pywin32 hands it back labelled with a
    # UTC-like TimeZoneInfo('GMT Standard Time'). Honouring that label put every run time off by
    # the host's UTC offset (measured: 18:53 "UTC" for a run at 16:53 UTC on a CEST host), so the
    # label is dropped and the wall time read as local.
    wall = datetime(value.year, value.month, value.day, value.hour, value.minute, value.second, value.microsecond)
    if wall.year < _COM_DATE_NEVER_BEFORE_YEAR or wall == _TASK_NEVER_RAN:
        return None
    return wall.astimezone(timezone.utc)


def to_task_result(value: int) -> int | None:
    """Map ``LastTaskResult`` to an unsigned 32-bit code; has-not-run / still-running -> None.

    Example:
        >>> to_task_result(0), to_task_result(0x41303), to_task_result(0x41301)
        (0, None, None)
    """
    code = value & 0xFFFFFFFF  # pywin32 can hand an HRESULT back signed; Get-ScheduledTaskInfo prints it unsigned
    return None if code in _TASK_NO_RESULT else code


# The ISO 8601 duration subset Task Scheduler stores: it normalises a written PT{n}S into days,
# hours, minutes and seconds (PT90S reads back PT1M30S, 2**31-1 s reads back P24855DT3H14M7S;
# measured on Windows 11, 2026-10-25). Years and months are refused: their length depends on
# the calendar. [0-9] with a digit cap, not \d: \d takes non-ASCII digits, and an uncapped run
# reaches int()'s 4300-digit limit.
_TASK_DURATION = re.compile(
    r"P(?:(?P<days>[0-9]{1,10})D)?(?:T(?=[0-9])(?:(?P<hours>[0-9]{1,12})H)?"
    r"(?:(?P<minutes>[0-9]{1,14})M)?(?:(?P<seconds>[0-9]{1,16})S)?)?"
)


def to_task_duration(value: str) -> timedelta | None:
    """Parse a Task Scheduler duration (``PnDTnHnMnS``, whole seconds) into a ``timedelta``.

    Returns None for anything outside that form - a fraction, years or months, weeks, an
    empty string, a value beyond ``timedelta`` - so an unknown value is reported unknown,
    never guessed. ``"PT0S"`` is ``timedelta(0)``, which Task Scheduler reads as "no limit".

    Example:
        >>> to_task_duration("PT1M30S"), to_task_duration("PT0S"), to_task_duration("P1Y")
        (datetime.timedelta(seconds=90), datetime.timedelta(0), None)
    """
    match = _TASK_DURATION.fullmatch(value)
    if match is None or not any(match.groupdict().values()):
        return None
    parts = {name: int(digits) for name, digits in match.groupdict().items() if digits is not None}
    try:
        return timedelta(**parts)
    except OverflowError:  # more days than timedelta holds
        return None


# Task Scheduler TASK_INSTANCES_POLICY ids <-> TaskMultipleInstances.
_TASK_INSTANCES_BY_INT: dict[int, TaskMultipleInstances] = {
    0: TaskMultipleInstances.PARALLEL,
    1: TaskMultipleInstances.QUEUE,
    2: TaskMultipleInstances.IGNORE_NEW,
    3: TaskMultipleInstances.STOP_EXISTING,
}
_TASK_INSTANCES_TO_INT: dict[TaskMultipleInstances, int] = {v: k for k, v in _TASK_INSTANCES_BY_INT.items()}


def to_task_multiple_instances(value: int) -> TaskMultipleInstances | None:
    """Map a ``TASK_INSTANCES_POLICY`` id to :class:`TaskMultipleInstances`; an unknown id -> None.

    Example:
        >>> to_task_multiple_instances(2) is TaskMultipleInstances.IGNORE_NEW, to_task_multiple_instances(9)
        (True, None)
    """
    return _TASK_INSTANCES_BY_INT.get(value)


def from_task_multiple_instances(policy: TaskMultipleInstances) -> int:
    """Map a :class:`TaskMultipleInstances` to the ``TASK_INSTANCES_POLICY`` id ITaskSettings takes.

    Example:
        >>> from_task_multiple_instances(TaskMultipleInstances.STOP_EXISTING)
        3
    """
    return _TASK_INSTANCES_TO_INT[policy]


# Win32 ACCESS_DENIED_* ACE type ids (all other DACL ACE types grant access).
_DENY_ACE_TYPES = frozenset({1, 6, 10, 12})


def to_ace_type(ace_type: int) -> AceType:
    """Map a Win32 DACL ACE type id to :class:`AceType` (denied types -> DENY, else ALLOW).

    Example:
        >>> to_ace_type(0) is AceType.ALLOW
        True
        >>> to_ace_type(1) is AceType.DENY
        True
    """
    return AceType.DENY if ace_type in _DENY_ACE_TYPES else AceType.ALLOW


def skip_or_raise(what: str, exc: Exception, *, strict: bool, log: logging.Logger) -> None:
    """Raise NativeCallError naming ``what`` under ``strict``; otherwise log a WARNING on ``log``.

    The one contract every read listing applies to an item it cannot read (a folder, a task, a
    unit): the lenient default still skips it, so a non-elevated caller lists what it CAN read,
    but never silently - a skipped item reads exactly like "no such item" to a caller that looks
    it up, so the log says what was not read and why. ``log`` is the calling adapter's own module
    logger, so the warning carries that adapter's name, not this module's.

    Args:
        what: Names the item and the read that failed, e.g. ``"cannot load service unit 'x'"``.
        exc: The failure; chained as the cause of the raised error.
        strict: True raises; False logs and returns, letting the caller skip the item.
        log: The logger the WARNING goes to.

    Raises:
        NativeCallError: Under ``strict``, as ``"<what>: <exc>"``.

    Example:
        >>> try:
        ...     skip_or_raise("cannot read 'x'", OSError("denied"), strict=True, log=logging.getLogger("demo"))
        ... except NativeCallError as exc:
        ...     print(exc)
        cannot read 'x': denied
    """
    if strict:
        raise native_error(f"{what}: {exc}", exc) from exc
    log.warning("skipped (pass strict=True to raise instead) - %s: %s", what, exc)


#: pywin32's ``pywintypes.com_error`` and ``pywintypes.error``. Matched by class name AND module
#: because pywintypes is importable only on Windows, and a portable module must not import it;
#: the name alone would admit ``struct.error``, ``zlib.error`` and every other ``error`` class.
_COM_ERROR_NAMES = frozenset({"com_error", "error"})
_PYWINTYPES_MODULE = "pywintypes"
_HRESULT_MASK = 0xFFFFFFFF
#: DISP_E_EXCEPTION: a late-bound IDispatch call reports that the callee raised, with the
#: callee's own status in excepinfo[5] (the scode) and its text in excepinfo[2]; the outer code
#: alone would read "Exception occurred" for every such failure.
_DISP_E_EXCEPTION = 0x80020009
_EXCEPINFO_DESCRIPTION = 2
_EXCEPINFO_SCODE = 5
_ARG_EXCEPINFO = 2
#: HRESULT_FROM_WIN32 (winerror.h): a Win32 code in 1..0xFFFF takes FACILITY_WIN32 and the
#: failure bit; 0 stays success, and anything wider is already an HRESULT.
_FACILITY_WIN32_FAILURE = 0x80070000
_WIN32_CODE_MAX = 0xFFFF
#: Where each class keeps its text in ``args``: com_error is (hresult, strerror, excepinfo,
#: argerror), error is (winerror, funcname, strerror).
_STRERROR_ARG = {"com_error": 1, "error": 2}


def is_com_error(exc: BaseException) -> bool:
    """Return whether ``exc`` is a pywin32 COM/Win32 error (``pywintypes.com_error`` or ``.error``).

    A caller uses it to tell a native failure, which it wraps in
    :class:`~pwshpy.domain.errors.NativeCallError`, from any other exception, which is not
    pwshpy's to translate and propagates unchanged.

    Args:
        exc: Any exception a pywin32 call raised.

    Returns:
        True when the exception's class is named ``com_error`` or ``error`` and is defined in
        ``pywintypes``.

    Example:
        >>> class com_error(Exception): ...
        >>> com_error.__module__ = "pywintypes"
        >>> is_com_error(com_error())
        True
        >>> import struct
        >>> is_com_error(struct.error("a class named error, but not pywin32's"))
        False
    """
    cls = type(exc)
    return cls.__name__ in _COM_ERROR_NAMES and cls.__module__ == _PYWINTYPES_MODULE


def _as_int(value: object) -> int | None:
    """``value`` when it is an int (a bool is not a status code), else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _arg(exc: BaseException, index: int) -> object:
    """``exc.args[index]``, or ``None`` when ``args`` is shorter."""
    return exc.args[index] if len(exc.args) > index else None


def _own_hresult(exc: BaseException) -> int | None:
    """The HRESULT the error itself carries, unsigned and not unwrapped; ``None`` for none.

    ``.hresult`` first; ``args[0]`` only for a ``com_error``, whose first argument is an
    HRESULT (a ``pywintypes.error`` keeps a Win32 code there, see :func:`_win32_code`).
    """
    code = _as_int(getattr(exc, "hresult", None))
    if code is None and type(exc).__name__ == "com_error":
        code = _as_int(_arg(exc, 0))
    return None if code is None else code & _HRESULT_MASK


def _win32_code(exc: BaseException) -> int | None:
    """The Win32 code an error carries: ``.winerror``, else a ``pywintypes.error``'s ``args[0]``."""
    code = _as_int(getattr(exc, "winerror", None))
    if code is None and type(exc).__name__ == "error":
        code = _as_int(_arg(exc, 0))
    return code


def _callee_excepinfo(exc: BaseException, own: int | None) -> tuple[object, ...] | None:
    """The full excepinfo of a DISP_E_EXCEPTION (``.excepinfo``, else ``args[2]``), else ``None``."""
    if own != _DISP_E_EXCEPTION:
        return None
    info: object = getattr(exc, "excepinfo", None)
    if info is None:
        info = _arg(exc, _ARG_EXCEPINFO)
    if not isinstance(info, tuple):
        return None
    fields = cast("tuple[object, ...]", info)  # pywin32's excepinfo is an untyped 6-tuple
    return fields if len(fields) > _EXCEPINFO_SCODE else None


def _callee_scode(fields: tuple[object, ...] | None) -> int | None:
    """The callee's nonzero status from an excepinfo, unsigned; ``None`` when it names none."""
    scode = None if fields is None else _as_int(fields[_EXCEPINFO_SCODE])
    if scode is None:
        return None
    return (scode & _HRESULT_MASK) or None


def _win32_to_hresult(code: int) -> int:
    """HRESULT_FROM_WIN32: ``0x8007xxxx`` for a Win32 code, 0 stays 0, anything else masked."""
    if 0 < code <= _WIN32_CODE_MAX:
        return _FACILITY_WIN32_FAILURE | code
    return code & _HRESULT_MASK


def com_outer_hresult(exc: BaseException) -> int | None:
    """Return the HRESULT a pywin32 error itself carries, unsigned, WITHOUT unwrapping.

    For a DISP_E_EXCEPTION this is ``0x80020009`` itself, where :func:`com_hresult` gives the
    callee's status; a caller compares the two to tell a message which code it shows. A Win32
    code is mapped as HRESULT_FROM_WIN32, as in :func:`com_hresult`.

    Args:
        exc: Any exception a pywin32 call raised.

    Returns:
        The unsigned HRESULT, or ``None`` when ``exc`` is not a pywin32 error or carries no
        int code.

    Example:
        >>> class com_error(Exception):
        ...     hresult = -2147352567
        ...     excepinfo = (0, "source", "No network", None, 0, -2145107924)
        >>> com_error.__module__ = "pywintypes"
        >>> f"0x{com_outer_hresult(com_error()):08X}"
        '0x80020009'
        >>> com_outer_hresult(ValueError()) is None
        True
    """
    if not is_com_error(exc):
        return None
    own = _own_hresult(exc)
    if own is not None:
        return own
    win32 = _win32_code(exc)
    return None if win32 is None else _win32_to_hresult(win32)


def com_hresult(exc: BaseException) -> int | None:
    """Return the HRESULT a pywin32 error carries, as an unsigned 32-bit int.

    pywin32 reports an HRESULT signed (``0x80070002`` arrives as ``-2147024894``), so it is
    masked to 32 bits, ready for ``0x%08X``. A DISP_E_EXCEPTION (``0x80020009``) is unwrapped
    to the callee's own status in ``excepinfo[5]`` when that is a nonzero int. A
    ``pywintypes.error`` carries a Win32 code on ``.winerror`` (or as ``args[0]``), which is
    mapped as HRESULT_FROM_WIN32 (5 becomes ``0x80070005``). ``None`` means no status could be
    read: either ``exc`` is not a pywin32 error (see :func:`is_com_error`, which a caller asks
    first when the two cases must be told apart) or it carries no int code.

    Args:
        exc: Any exception a pywin32 call raised.

    Returns:
        The unsigned HRESULT, or ``None``.

    Example:
        >>> class com_error(Exception):
        ...     hresult = -2147024894
        >>> com_error.__module__ = "pywintypes"
        >>> f"0x{com_hresult(com_error()):08X}"
        '0x80070002'
        >>> class error(Exception):
        ...     winerror = 5
        >>> error.__module__ = "pywintypes"
        >>> f"0x{com_hresult(error()):08X}"
        '0x80070005'
        >>> com_hresult(ValueError()) is None
        True
    """
    outer = com_outer_hresult(exc)
    if outer is None:
        return None
    scode = _callee_scode(_callee_excepinfo(exc, outer))
    return outer if scode is None else scode


def com_error_text(exc: BaseException) -> str:
    """Return the text a pywin32 error carries, for a message beside its HRESULT.

    For a DISP_E_EXCEPTION that is the callee's own description (``excepinfo[2]``) when it is
    a non-empty str, since the outer text only says "Exception occurred"; otherwise the
    error's ``strerror``. The text is localized, so it is for people: never decide on it.

    Args:
        exc: Any exception a pywin32 call raised.

    Returns:
        The text, or ``""`` when ``exc`` is not a pywin32 error or carries none.

    Example:
        >>> class com_error(Exception):
        ...     hresult = -2147352567
        ...     strerror = "Exception occurred."
        ...     excepinfo = (0, "source", "No network", None, 0, -2145107924)
        >>> com_error.__module__ = "pywintypes"
        >>> com_error_text(com_error())
        'No network'
        >>> com_error_text(ValueError("not pywin32's"))
        ''
    """
    if not is_com_error(exc):
        return ""
    fields = _callee_excepinfo(exc, com_outer_hresult(exc))
    description = None if fields is None else fields[_EXCEPINFO_DESCRIPTION]
    if isinstance(description, str) and description:
        return description
    text: object = getattr(exc, "strerror", None)
    if text is None:
        text = _arg(exc, _STRERROR_ARG[type(exc).__name__])
    return text if isinstance(text, str) else ""


#: E_ACCESSDENIED, which is also HRESULT_FROM_WIN32(ERROR_ACCESS_DENIED = 5).
E_ACCESSDENIED: Final = 0x80070005
#: The POSIX codes a refused-for-rights call reports; both map to PermissionError in CPython.
_DENIED_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
#: psutil.AccessDenied is not an OSError; matched by name AND module, like the pywin32 classes,
#: so a portable module never imports psutil just to recognise it.
_PSUTIL_DENIED = "AccessDenied"
_PSUTIL_MODULE = "psutil"


#: How many chain links :func:`_walked_links` follows below the given cause. A wrapper library
#: adds one or two; the bound also ends a chain that loops back on itself.
_MAX_CHAIN_LINKS: Final = 4


def _is_code_carrier(exc: BaseException) -> bool:
    """Whether ``exc`` carries its own code: pywin32's error, an OSError, or a pwshpy NativeCallError."""
    return is_com_error(exc) or isinstance(exc, (OSError, NativeCallError))


def _walked_links(cause: BaseException) -> list[BaseException]:
    """``cause`` and the links below it, down to and including the first code carrier.

    Each link follows ``__cause__``, else ``__context__`` ONLY when ``__suppress_context__`` is
    set, which is exactly a wrapper's ``raise ... from None``: lib_registry raises its own
    RegistryError that way over winreg's FileNotFoundError, so the suppressed context is the
    library's own caught native error. An unsuppressed context is never followed: Python sets
    it on any raise to whatever the thread is handling, including an exception a CALLER frames
    up is handling, so a KeyError raised inside a caller's ``except PermissionError:`` would
    otherwise take the caller's errno. One exotic gap remains: a wrapper's ``raise ... from
    None`` placed outside any ``except`` block still suppresses a context the caller set. At
    most :data:`_MAX_CHAIN_LINKS` links below ``cause`` are followed, which also ends a chain
    that loops back on itself.
    """
    links: list[BaseException] = []
    link: BaseException | None = cause
    for _ in range(_MAX_CHAIN_LINKS + 1):
        if link is None:
            break
        links.append(link)
        if _is_code_carrier(link):
            break
        link = _next_link(link)
    return links


def _next_link(link: BaseException) -> BaseException | None:
    """The explicit cause, else the context a ``from None`` suppressed; never an implicit one."""
    if link.__cause__ is not None:
        return link.__cause__
    return link.__context__ if link.__suppress_context__ else None


def _cause_hresult(cause: BaseException) -> int | None:
    """The unsigned HRESULT a caught error carries: pywin32 first, then an OSError's winerror."""
    if is_com_error(cause):
        return com_hresult(cause)
    # getattr, not cause.winerror: CPython sets winerror only on Windows (typeshed agrees).
    winerror = _as_int(getattr(cause, "winerror", None)) if isinstance(cause, OSError) else None
    return None if winerror is None else _win32_to_hresult(winerror)


def _is_psutil_denied(exc: BaseException) -> bool:
    """Whether ``exc`` is psutil's AccessDenied, matched by class name and root module."""
    cls = type(exc)
    return cls.__name__ == _PSUTIL_DENIED and cls.__module__.split(".")[0] == _PSUTIL_MODULE


class _Verdict(NamedTuple):
    """What :func:`_judge` read off a native error: its HRESULT and whether it is a refusal for rights."""

    hresult: int | None
    denied: bool


def _judge(native: BaseException) -> _Verdict:
    """The HRESULT ``native`` carries and whether it is a refusal for lack of rights, by code only.

    A pwshpy NativeCallError was typed when it was built and is taken as is: a COM-built
    denial carries its HRESULT and no errno, which the OSError reading below would lose. Else
    the HRESULT decides when there is one (a sharing violation whose errno CPython maps to
    EACCES is not a denial), and the errno when there is none.
    """
    if isinstance(native, NativeCallError):
        return _Verdict(native.hresult, isinstance(native, NativeAccessDeniedError))
    hresult = _cause_hresult(native)
    if hresult is not None:
        return _Verdict(hresult, hresult == E_ACCESSDENIED)
    return _Verdict(None, isinstance(native, OSError) and native.errno in _DENIED_ERRNOS)


def native_error(
    message: str, cause: BaseException, *, kind: type[NativeCallError] = NativeCallError
) -> NativeCallError:
    """Return the typed pwshpy error for a caught native failure; the caller raises it ``from cause``.

    The single place an adapter turns a caught exception into a
    :class:`~pwshpy.domain.errors.NativeCallError`, so every wrapped failure carries its HRESULT
    and a refusal for lack of rights becomes a
    :class:`~pwshpy.domain.errors.NativeAccessDeniedError` (a ``PermissionError`` too). The
    decision reads codes and types only, never the localized message text. A guard test
    (``tests/test_native_error_sites.py``) refuses a bare ``raise NativeCallError(...) from <cause>``
    anywhere in ``src``.

    The code is read from the EFFECTIVE native cause: ``cause`` itself when it is a pywin32 error,
    an ``OSError`` or a pwshpy ``NativeCallError``, else the first such error down its chain
    (``__cause__``, else a ``__context__`` that ``raise ... from None`` suppressed, at most four
    links). A wrapper library's own error carries no code, and lib_registry raises its
    RegistryError ``from None`` over winreg's ``OSError``, so judging only the given exception
    lost the Win32 code of every missing or denied registry key. An implicit, unsuppressed
    context is never read: it can be an unrelated exception a caller is handling. A
    ``NativeCallError`` found there (an outer handler re-wrapping one) is authoritative: its
    type, ``hresult`` and ``errno`` are kept. A psutil ``AccessDenied`` on the walked links is a
    denial whatever code its cause carries, because psutil also raises it for
    ERROR_PRIVILEGE_NOT_HELD (1314); the codes still come from the chain. The caller still
    raises ``from cause``, so the traceback keeps the original chain.

    Args:
        message: The human-readable description.
        cause: The exception the native call raised.
        kind: A more specific subclass the call site means (e.g. ``ElevationDeclinedError``);
            it is kept as is, never replaced by the access-denied type.

    Returns:
        The error to raise.

    Example:
        >>> import errno
        >>> type(native_error("read failed", PermissionError(errno.EACCES, "x"))).__name__
        'NativeAccessDeniedError'
        >>> native_error("lookup failed", KeyError("k")).hresult is None
        True
        >>> class RegistryError(Exception): ...
        >>> wrapper = RegistryError("key not found")
        >>> wrapper.__context__ = PermissionError(errno.EACCES, "x")
        >>> wrapper.__suppress_context__ = True  # what `raise ... from None` sets
        >>> type(native_error("open failed", wrapper)).__name__
        'NativeAccessDeniedError'
    """
    links = _walked_links(cause)
    native = links[-1] if _is_code_carrier(links[-1]) else cause
    verdict = _judge(native)
    hresult = verdict.hresult
    denied = verdict.denied or any(_is_psutil_denied(link) for link in links)
    # An explicit kind is the call site's own judgement (a declined UAC prompt is a decision,
    # not a missing right), so only the default is ever upgraded.
    if kind is not NativeCallError or not denied:
        return kind(message, hresult=hresult)
    denied = NativeAccessDeniedError(message, hresult=hresult)
    # Only errno: NativeAccessDeniedError.__reduce__ carries errno across pickle and no other
    # OSError slot, so a strerror or filename set here would be lost on a multiprocessing pipe.
    denied.errno = native.errno if isinstance(native, OSError) else None
    return denied


def native_error_for_hresult(message: str, hresult: int | None) -> NativeCallError:
    """Return the typed error for an HRESULT that crossed a process boundary as a plain int.

    Args:
        message: The human-readable description.
        hresult: The unsigned HRESULT, or ``None``.

    Returns:
        A :class:`~pwshpy.domain.errors.NativeAccessDeniedError` for E_ACCESSDENIED, else a
        :class:`~pwshpy.domain.errors.NativeCallError`, either with ``hresult`` set.

    Example:
        >>> type(native_error_for_hresult("x", 0x80070005)).__name__
        'NativeAccessDeniedError'
        >>> type(native_error_for_hresult("x", None)).__name__
        'NativeCallError'
    """
    cls = NativeAccessDeniedError if hresult == E_ACCESSDENIED else NativeCallError
    return cls(message, hresult=hresult)


__all__ = [
    "E_ACCESSDENIED",
    "com_date_to_datetime",
    "com_error_text",
    "com_hresult",
    "com_outer_hresult",
    "epoch_to_datetime",
    "from_registry_value_type",
    "from_service_start_type",
    "from_task_multiple_instances",
    "is_com_error",
    "native_error",
    "native_error_for_hresult",
    "normalize_registry_data",
    "parse_event_time",
    "skip_or_raise",
    "to_ace_type",
    "to_address_family",
    "to_connection_state",
    "to_event_level",
    "to_integrity_level",
    "to_process_name",
    "to_process_status",
    "to_registry_hive",
    "to_registry_value_type",
    "to_service_kind",
    "to_service_start_type",
    "to_service_state",
    "to_task_duration",
    "to_task_multiple_instances",
    "to_task_result",
    "to_task_run_level",
    "to_task_state",
    "to_transport_protocol",
]
