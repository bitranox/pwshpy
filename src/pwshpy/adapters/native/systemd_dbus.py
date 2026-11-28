"""Shared systemd D-Bus plumbing (jeepney) for the services and timers adapters.

This is the native interface ``systemctl`` itself speaks - talk to the systemd Manager
over the system bus, never shell out and scrape text. ``jeepney`` (pure-Python D-Bus, a
base Linux dependency) is loaded lazily through ``importlib``: importing this module is
safe on Windows/macOS; calling it without jeepney raises :class:`PlatformUnsupportedError`.

Contents:
    * :class:`LoadState` / :class:`ActiveState` / :class:`UnitFileState` - the systemd unit states,
      parsed once where they are read off the bus; a value systemd adds later reads as ``UNKNOWN``.
    * :class:`UnitType` - the unit-file suffix of the unit types the adapters list (``.timer``, ``.service``).
    * :class:`JobMethod` - the Manager method that queues a unit's start, stop or restart job.
    * :class:`Jeepney` / :func:`load_jeepney` - the lazily imported jeepney modules, shared by every
      jeepney adapter (systemd, Secret Service).
    * :class:`Bus` - a live system-bus connection plus the jeepney handles.
    * :func:`open_bus` - open the system bus (the caller closes it).
    * :func:`is_error` - whether a reply is a D-Bus error, by jeepney's own ``MessageType``.
    * :func:`call` - one Manager method call, mapping a D-Bus error to :class:`NativeCallError`.
    * :func:`unit_property` / :func:`active_state` - read a ``Unit`` (or, with ``interface``, a
      ``Timer`` / ``Service``) property of a loaded unit.
    * :func:`live_active_state` - the ``ActiveState`` of a unit object, where a failed read raises.
    * :func:`path_active_state` - the ``ActiveState`` of a unit object already resolved.
    * :func:`has_pending_job` - whether a unit still has a job queued or running.
    * :func:`unit_path` / :func:`path_property` - resolve a unit's object path once, then read
      several properties from it (one ``GetUnit`` instead of one per property).
    * :func:`load_unit_path` - the same, but ``LoadUnit`` loads an unloaded unit from its file
      (None for a name with no unit file, which systemd answers as a ``not-found`` object).
    * :func:`load_unit` - :func:`load_unit_path` that raises when the ``LoadUnit`` call or the
      ``LoadState`` read fails, for a caller that must tell "no such unit" from "could not ask".
    * :func:`load_unit_state` - :func:`load_unit` that also returns the ``LoadState`` it read
      (:class:`LoadedUnit`).
    * :func:`unit_files` - every unit file of one type with its UnitFileState (:class:`UnitFile`): the units
      ``ListUnits`` omits because nothing has loaded them (a stopped, disabled service or timer).
    * :class:`UnitFileListing` - one listing's unit files, fetched once, which also answers the file
      state of its loaded units.
    * :data:`UNLISTED_LOAD_STATES` / :data:`UNLISTED_FILE_STATES` - the states that are no unit
      of their own, so a listing skips them.
    * :func:`is_unlisted_unit` - the one skip rule for a ``ListUnits`` entry: not-found or masked,
      and not running.
    * :func:`list_units` - the ``ListUnits`` reply parsed once into :class:`ListedUnit` entries.

A read systemd refuses (``AccessDenied`` / ``InteractiveAuthorizationRequired``) raises
:class:`~pwshpy.domain.errors.NativeAccessDeniedError` from every lookup and read here, never
the "not loaded", "no unit file" or default answer the helpers give for a unit or property that
is genuinely absent: a refusal says nothing about the unit.
"""

from __future__ import annotations

import importlib
from enum import Enum
from typing import Any, NamedTuple, cast

from ...domain.errors import NativeAccessDeniedError, NativeCallError, PlatformUnsupportedError
from .dbus_errors import error_name, reply_error
from .marshal import native_error

MANAGER_PATH = "/org/freedesktop/systemd1"
MANAGER_BUS = "org.freedesktop.systemd1"
MANAGER_IFACE = "org.freedesktop.systemd1.Manager"
UNIT_IFACE = "org.freedesktop.systemd1.Unit"
TIMER_IFACE = "org.freedesktop.systemd1.Timer"  # LastTriggerUSec, NextElapseUSecRealtime, Unit
SERVICE_IFACE = "org.freedesktop.systemd1.Service"  # ExecMainCode, ExecMainStatus, ExecMainStartTimestamp
_PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"
#: systemd's D-Bus error for a unit it has not loaded: ``GetUnit`` of a stopped, absent or ill-named unit,
#: and ``StopUnit`` of an inactive unit whose load state is an error ("Unit X not loaded."; measured on 259).
NO_SUCH_UNIT = "org.freedesktop.systemd1.NoSuchUnit"


class LoadState(str, Enum):
    """A unit's ``LoadState`` (org.freedesktop.systemd1(5)); a value not named here is :attr:`UNKNOWN`.

    systemd grows its state lists between releases, so an unnamed value must not fail a listing:
    it reads as UNKNOWN, which no rule here matches - a unit in it is listed and loaded, as before
    these states were typed.

    Example:
        >>> LoadState("not-found") is LoadState.NOT_FOUND, LoadState("from-the-future") is LoadState.UNKNOWN
        (True, True)
    """

    STUB = "stub"
    LOADED = "loaded"
    NOT_FOUND = "not-found"
    BAD_SETTING = "bad-setting"
    ERROR = "error"
    MERGED = "merged"
    MASKED = "masked"
    UNKNOWN = "unknown"  # not a systemd value: the fallback for one this list does not name

    @classmethod
    def _missing_(cls, value: object) -> LoadState:
        return cls.UNKNOWN


class ActiveState(str, Enum):
    """A unit's ``ActiveState`` (org.freedesktop.systemd1(5)); a value not named here is :attr:`UNKNOWN`.

    ``maintenance`` and ``refreshing`` are named but, like UNKNOWN, fall to every mapping's default:
    no rule or table here lists them, so the service listing reports them as ``ServiceState.UNKNOWN``.

    Example:
        >>> ActiveState("failed") is ActiveState.FAILED, ActiveState("from-the-future") is ActiveState.UNKNOWN
        (True, True)
    """

    ACTIVE = "active"
    RELOADING = "reloading"
    INACTIVE = "inactive"
    FAILED = "failed"
    ACTIVATING = "activating"
    DEACTIVATING = "deactivating"
    MAINTENANCE = "maintenance"
    REFRESHING = "refreshing"
    UNKNOWN = "unknown"  # not a systemd value: the fallback for one this list does not name

    @classmethod
    def _missing_(cls, value: object) -> ActiveState:
        return cls.UNKNOWN


class UnitFileState(str, Enum):
    """A unit file's ``UnitFileState`` (org.freedesktop.systemd1(5)); a value not named here is :attr:`UNKNOWN`.

    :attr:`EMPTY` is systemd's ``""`` (no unit file state to report), which callers also use for a
    ``GetUnitFileState`` that did not answer. UNKNOWN matches no rule or table, as an unnamed text
    value did before these states were typed.

    Example:
        >>> UnitFileState("enabled-runtime") is UnitFileState.ENABLED_RUNTIME, UnitFileState("") is UnitFileState.EMPTY
        (True, True)
        >>> UnitFileState("from-the-future") is UnitFileState.UNKNOWN
        True
    """

    ENABLED = "enabled"
    ENABLED_RUNTIME = "enabled-runtime"
    LINKED = "linked"
    LINKED_RUNTIME = "linked-runtime"
    ALIAS = "alias"
    MASKED = "masked"
    MASKED_RUNTIME = "masked-runtime"
    STATIC = "static"
    INDIRECT = "indirect"
    DISABLED = "disabled"
    GENERATED = "generated"
    TRANSIENT = "transient"
    BAD = "bad"
    EMPTY = ""
    UNKNOWN = "unknown"  # not a systemd value: the fallback for one this list does not name

    @classmethod
    def _missing_(cls, value: object) -> UnitFileState:
        return cls.UNKNOWN


#: ListUnits LoadStates that are no unit to list while stopped: not-found is a name some unit
#: references with no unit file behind it; masked is made unstartable on purpose. A running unit in
#: either state is still listed (:func:`is_unlisted_unit`).
UNLISTED_LOAD_STATES = frozenset({LoadState.NOT_FOUND, LoadState.MASKED})

#: ActiveStates of a unit that runs or is changing state. A unit whose file was deleted under it, or
#: that was masked without ``--now``, keeps running in one of these; Get-Service keeps listing such a
#: service (marked for deletion, or Disabled/Running), so the listings keep it too.
RUNNING_ACTIVE_STATES = frozenset(
    {ActiveState.ACTIVE, ActiveState.ACTIVATING, ActiveState.DEACTIVATING, ActiveState.RELOADING}
)

#: UnitFileStates of a unit file that is no unit of its own: masked is made unstartable on purpose;
#: alias is a second name for a unit listed under its real name.
UNLISTED_FILE_STATES = frozenset({UnitFileState.MASKED, UnitFileState.MASKED_RUNTIME, UnitFileState.ALIAS})


def is_unlisted_unit(load_state: LoadState, active_state: ActiveState) -> bool:
    """Whether a ``ListUnits`` entry is no unit to list: not-found or masked, and not running.

    Args:
        load_state: The entry's ``LoadState`` (``ListUnits`` field 2).
        active_state: The entry's ``ActiveState`` (``ListUnits`` field 3); systemd reports the two
            independently, so a not-found or masked unit can still be ``active``.

    Returns:
        True for a stopped (inactive or failed) not-found or masked unit, else False.

    Example:
        >>> is_unlisted_unit(LoadState.NOT_FOUND, ActiveState.INACTIVE)
        True
        >>> is_unlisted_unit(LoadState.MASKED, ActiveState.ACTIVE)
        False
    """
    return load_state in UNLISTED_LOAD_STATES and active_state not in RUNNING_ACTIVE_STATES


class UnitType(str, Enum):
    """The unit-file suffix of a unit type the adapters list or address (systemd.unit(5)).

    A closed choice made by the code (which listing, which unit of a task), never parsed from what
    systemd answers, so it has no UNKNOWN fallback. Iteration order is timer first, then service:
    a task is its ``.timer`` when it has one.

    Example:
        >>> [unit_type.value for unit_type in UnitType]
        ['.timer', '.service']
    """

    TIMER = ".timer"
    SERVICE = ".service"


class JobMethod(str, Enum):
    """The systemd Manager method that queues a unit's start, stop or restart job.

    Example:
        >>> JobMethod.STOP.value
        'StopUnit'
    """

    START = "StartUnit"
    STOP = "StopUnit"
    RESTART = "RestartUnit"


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


class Bus(NamedTuple):
    """A live system-bus connection plus the jeepney handles needed to call the Manager."""

    conn: Any
    core: Any
    mgr: Any


_SYSTEMD_UNSUPPORTED = (
    "systemd needs Windows (win32), or Linux with jeepney (a base Linux dependency; reinstall pwshpy)."
)


def open_bus() -> Bus:
    """Open a system-bus connection (the caller closes ``bus.conn``); jeepney is loaded lazily."""
    jeepney = load_jeepney(_SYSTEMD_UNSUPPORTED)
    try:
        conn = jeepney.blocking.open_dbus_connection(bus="SYSTEM")
    except OSError as exc:
        raise native_error(f"cannot connect to the system D-Bus: {exc}", exc) from exc
    mgr = jeepney.core.DBusAddress(MANAGER_PATH, bus_name=MANAGER_BUS, interface=MANAGER_IFACE)
    return Bus(conn=conn, core=jeepney.core, mgr=mgr)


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
    jeepney_core: Any = core if core is not None else load_jeepney(_SYSTEMD_UNSUPPORTED).core
    return bool(reply.header.message_type is jeepney_core.MessageType.error)


def call(bus: Bus, method: str, signature: str = "", body: tuple[Any, ...] = ()) -> Any:
    """Send one Manager method call and return its body, mapping a D-Bus error to NativeCallError.

    A refusal (``AccessDenied`` or ``InteractiveAuthorizationRequired``, mapped by
    :func:`~.dbus_errors.reply_error`) is a :class:`NativeAccessDeniedError`, so the CLI exits as for
    a ``PermissionError`` (13 on POSIX), like every other refused native call.
    """
    reply = bus.conn.send_and_get_reply(bus.core.new_method_call(bus.mgr, method, signature, body))
    if is_error(reply, core=bus.core):
        raise reply_error(f"systemd {method}", reply)
    return reply.body


def unit_path(bus: Bus, name: str) -> str | None:
    """The object path of a loaded unit, or None when it is not loaded.

    Args:
        bus: The open system-bus connection.
        name: The unit name, e.g. ``"sshd.service"``.

    Returns:
        The unit's D-Bus object path, or None when systemd answers :data:`NO_SUCH_UNIT` (a stopped
        unit is unloaded, so ``GetUnit`` answers "not loaded" for it).

    Raises:
        NativeAccessDeniedError: systemd refused the ``GetUnit`` call.
        NativeCallError: ``GetUnit`` failed any other way (no reply from a busy systemd). Like a
            refusal, that says nothing about the unit, so it never reads as "not loaded". Decided by
            the D-Bus error NAME, never its message text.

    Example:
        >>> callable(unit_path)
        True
    """
    try:
        (path,) = call(bus, "GetUnit", "s", (name,))
    except NativeCallError as exc:
        if exc.dbus_error_name != NO_SUCH_UNIT:
            raise
        return None  # a stopped/absent unit unloads -> GetUnit reports "not loaded"
    return str(path)


class ListedUnit(NamedTuple):
    """One ``ListUnits`` entry, its wire fields parsed: the fields the listings read, by name.

    ``ListUnits`` answers ``a(ssssssouso)``: 0 name, 1 description, 2 LoadState, 3 ActiveState,
    4 SubState, 5 following unit, 6 the unit object path, 7 job id, 8 job type, 9 job path.
    """

    name: str
    description: str
    load_state: LoadState
    active_state: ActiveState
    path: str


def list_units(bus: Bus) -> list[ListedUnit]:
    """Every unit systemd has loaded (``ListUnits``) as a :class:`ListedUnit`, in the order systemd lists them.

    A state systemd added later reads as ``UNKNOWN`` (:class:`LoadState` / :class:`ActiveState`), so
    an entry never fails the listing.

    Raises:
        NativeCallError: When systemd answers ``ListUnits`` with an error.

    Example:
        >>> ListedUnit("a.timer", "A", LoadState("loaded"), ActiveState("from-the-future"), "/u/a").active_state
        <ActiveState.UNKNOWN: 'unknown'>
    """
    (units,) = call(bus, "ListUnits")
    return [
        ListedUnit(
            name=str(unit[0]),
            description=str(unit[1]),
            load_state=LoadState(str(unit[2])),
            active_state=ActiveState(str(unit[3])),
            path=str(unit[6]),
        )
        for unit in units
    ]


class LoadedUnit(NamedTuple):
    """A unit :func:`load_unit_state` loaded: its object path and the ``LoadState`` read with it."""

    path: str
    load_state: LoadState


def load_unit_state(bus: Bus, name: str) -> LoadedUnit | None:
    """The object path and ``LoadState`` of a unit, loaded from its file if needed; None if it has none.

    systemd answers ``LoadUnit`` for a valid name with NO unit file too (measured on 259): the
    object's ``LoadState`` is ``not-found`` and every property reads a default - ``User`` ``""``,
    which would read as root. So one ``LoadState`` read turns that into None, letting callers apply
    their "unknown" defaults. The state comes back with the path so a caller that also judges
    masked units needs no second read, which could fail where the first succeeded.

    For an alias name ``LoadUnit`` returns the object of the unit the alias names (measured on 259:
    ``sshd.service`` answers the ``ssh.service`` object); that object's ``Id`` is the real name.

    Raises:
        NativeCallError: When the ``LoadUnit`` call itself or the ``LoadState`` read fails (an
            invalid name, a refused or broken bus call): systemd gave no answer, which is not
            the same as "no such unit".
    """
    (path,) = call(bus, "LoadUnit", "s", (name,))
    resolved = str(path)
    # None, not "not-found", as the default: a failed read must not pass for systemd's answer.
    load_state = path_property(bus, resolved, "LoadState", None)
    if load_state is None:
        raise NativeCallError(f"cannot read the LoadState of '{name}'")
    state = LoadState(str(load_state))
    if state is LoadState.NOT_FOUND:
        return None
    return LoadedUnit(resolved, state)


def load_unit(bus: Bus, name: str) -> str | None:
    """The object path of :func:`load_unit_state`; None when the unit has no unit file.

    Raises:
        NativeCallError: When the ``LoadUnit`` call itself or the ``LoadState`` read fails.
    """
    loaded = load_unit_state(bus, name)
    return None if loaded is None else loaded.path


def load_unit_path(bus: Bus, name: str) -> str | None:
    """:func:`load_unit`, but a failed ``LoadUnit`` call or ``LoadState`` read is also None (fail-soft).

    For field read-backs and the controllers, whose callers apply their "unknown" defaults to None.

    Raises:
        NativeAccessDeniedError: systemd refused the ``LoadUnit`` call or the ``LoadState`` read: a
            refusal never reads as a unit with nothing to read.
    """
    try:
        return load_unit(bus, name)
    except NativeAccessDeniedError:
        raise
    except NativeCallError:
        return None  # an invalid unit name or an unreadable unit: nothing to read


class UnitFile(NamedTuple):
    """One entry of a unit-file listing: the unit name and its file's ``UnitFileState``."""

    name: str
    state: UnitFileState


def unit_files(bus: Bus, suffix: UnitType | str) -> list[UnitFile]:
    """Every unit file of type ``suffix`` (``*.timer`` / ``*.service``) as a :class:`UnitFile`, templates excluded.

    ``ListUnitFilesByPatterns`` lets systemd filter (systemd >= 230); an older manager lacks it, so
    the full ``ListUnitFiles`` is filtered here instead. A template (``name@.service``) is no unit
    until instantiated: ``LoadUnit`` cannot load it. Raises :class:`NativeCallError` when neither
    listing answers; a caller that lists loaded units first can fall back to those alone.

    Args:
        bus: The open system-bus connection.
        suffix: The unit type to list, as a :class:`UnitType` or its suffix string (``".timer"``).
    """
    suffix_text = UnitType(suffix).value
    try:
        (files,) = call(bus, "ListUnitFilesByPatterns", "asas", ([], [f"*{suffix_text}"]))
    except NativeCallError:
        (files,) = call(bus, "ListUnitFiles")
    named = ((str(path).rsplit("/", 1)[-1], state) for path, state in files)
    return [
        UnitFile(name, UnitFileState(str(state)))
        for name, state in named
        if name.endswith(suffix_text) and not name.endswith(f"@{suffix_text}")
    ]


def unit_property(bus: Bus, name: str, prop: str, default: Any, *, interface: str = UNIT_IFACE) -> Any:
    """Read one property of a loaded unit; ``default`` if the unit is not loaded or lacks it.

    A ``GetUnit`` that fails for another reason than "not loaded" raises (:func:`unit_path`).
    ``interface`` picks the property's D-Bus interface: the generic ``Unit`` one by default, or
    the type-specific :data:`TIMER_IFACE` / :data:`SERVICE_IFACE` for a timer's or service's own
    properties (systemd exposes those only under the type's interface). To read several
    properties of one unit, resolve :func:`unit_path` once and use :func:`path_property`.
    """
    return path_property(bus, unit_path(bus, name), prop, default, interface=interface)


def path_property(bus: Bus, path: str | None, prop: str, default: Any, *, interface: str = UNIT_IFACE) -> Any:
    """Read one property from a unit object ``path``; ``default`` for a None path or a missing property.

    Args:
        bus: The open system-bus connection.
        path: The unit's object path (from :func:`unit_path` / :func:`load_unit`), or None.
        prop: The property name, e.g. ``"ActiveState"``.
        default: Returned for a None ``path`` or when systemd answers the read with an error.
        interface: The D-Bus interface that holds ``prop`` (the unit interface by default).

    Returns:
        The property's value, unwrapped from its D-Bus variant, or ``default``.

    Raises:
        NativeAccessDeniedError: systemd refused the read (``AccessDenied`` or
            ``InteractiveAuthorizationRequired``): a refusal is not a missing property, so it never
            reads as ``default``.

    Example:
        >>> path_property(None, None, "ActiveState", "unknown")
        'unknown'
    """
    if path is None:
        return default
    reply = _get_property(bus, path, prop, interface)
    if is_error(reply, core=bus.core):
        error = reply_error(f"systemd Get {prop} of {path}", reply)
        if isinstance(error, NativeAccessDeniedError):
            raise error
        return default
    return _property_value(reply)


def _get_property(bus: Bus, path: str, prop: str, interface: str) -> Any:
    """Send one ``Properties.Get`` and return the reply, an error reply included."""
    props = bus.core.DBusAddress(path, bus_name=MANAGER_BUS, interface=_PROPERTIES_IFACE)
    return bus.conn.send_and_get_reply(bus.core.new_method_call(props, "Get", "ss", (interface, prop)))


def _property_value(reply: Any) -> Any:
    value: Any = reply.body[0]
    if isinstance(value, tuple):  # a D-Bus variant arrives as (signature, value); take the value
        value = cast("Any", value[-1])
    return value


def _live_property(bus: Bus, path: str | None, prop: str, default: Any) -> Any:
    """A ``Unit`` property a caller's decision rests on: ``default`` only for a None path, any failure raises.

    Unlike :func:`path_property`, whose default suits a listing's field: a failed ``Job`` or
    ``ActiveState`` read would end a wait early. A unit that unloads between the lookup and this read
    costs nothing: systemd answers ``Get`` on the path of a unit it has not loaded with the defaults, no
    error (measured on 259).
    """
    if path is None:
        return default
    reply = _get_property(bus, path, prop, UNIT_IFACE)
    if is_error(reply, core=bus.core):
        raise reply_error(f"systemd Get {prop} of {path}", reply)
    return _property_value(reply)


def path_active_state(bus: Bus, path: str | None) -> ActiveState:
    """The ActiveState of the unit object ``path``; INACTIVE for a None path or a failed read (a refusal raises).

    Example:
        >>> path_active_state(None, None) is ActiveState.INACTIVE
        True
    """
    return ActiveState(str(path_property(bus, path, "ActiveState", ActiveState.INACTIVE.value)))


def live_active_state(bus: Bus, path: str | None) -> ActiveState:
    """The ActiveState of the unit object ``path``, INACTIVE only for a None path; a failed read raises.

    Example:
        >>> live_active_state(None, None) is ActiveState.INACTIVE
        True
    """
    return ActiveState(str(_live_property(bus, path, "ActiveState", ActiveState.INACTIVE.value)))


def active_state(bus: Bus, name: str) -> ActiveState:
    """The unit's ActiveState, or INACTIVE when it is not loaded; any other failed read raises (:func:`unit_path`)."""
    return live_active_state(bus, unit_path(bus, name))


def has_pending_job(bus: Bus, name: str) -> bool:
    """Whether the unit has a job queued or running (``Unit.Job`` is ``(0, "/")`` when it has none).

    The job, not the ActiveState, says whether a start/stop is still on its way: a Type=oneshot
    unit's start job ends with the unit inactive, and right after RestartUnit an active unit still
    reads active. An unloaded unit has no job; a lookup or read that fails any other way raises,
    because reading it as "no job" would end a caller's wait early.
    """
    job: Any = _live_property(bus, unit_path(bus, name), "Job", (0, "/"))
    if not isinstance(job, tuple) or not job:
        return False
    return int(cast("Any", job[0])) != 0


#: What GetUnitFileState answers when a name has no unit file (see :func:`live_unit_file_state`).
_NO_UNIT_FILE = frozenset({"org.freedesktop.DBus.Error.FileNotFound", "org.freedesktop.DBus.Error.InvalidArgs"})


def unit_file_state(bus: Bus, name: str) -> UnitFileState | None:
    """GetUnitFileState for one unit; ``None`` for a transient unit that has no unit file.

    Raises:
        NativeAccessDeniedError: systemd refused the call; a refusal never reads as "no unit file".
    """
    try:
        (state,) = call(bus, "GetUnitFileState", "s", (name,))
    except NativeAccessDeniedError:
        raise
    except NativeCallError:
        return None
    return UnitFileState(str(state))


def live_unit_file_state(bus: Bus, name: str) -> UnitFileState | None:
    """GetUnitFileState where a decision rests on it: ``None`` only when systemd says there is no file.

    Unlike :func:`unit_file_state`, whose ``None`` suits a listing's field: a busy systemd read as "no file"
    turns a timer into an on-demand task. systemd answers FileNotFound for a name with no unit file, a
    transient unit included, and InvalidArgs for an invalid name (both measured on 259).

    Raises:
        NativeCallError: Any other failure, a refusal as :class:`NativeAccessDeniedError`.
    """
    try:
        (state,) = call(bus, "GetUnitFileState", "s", (name,))
    except NativeCallError as exc:
        if exc.dbus_error_name in _NO_UNIT_FILE:
            return None
        raise
    return UnitFileState(str(state))


# How many loaded units a listing asks GetUnitFileState for before it takes the states from the
# unit-file listing instead. A consumer that stops early (``take(5)``) pays one cheap call per unit;
# one that goes further almost always reads the unloaded units too, and that pass needs the listing
# anyway. Measured on a host with 253 services: GetUnitFileState ~1.1 ms per unit, the listing ~0.4 s
# once, a full listing 903 -> 675 ms.
_LOOKUPS_BEFORE_LISTING = 16


class UnitFileListing:
    """One iteration's unit-file listing of one type, shared by its loaded-unit and unit-file passes.

    The loaded-unit pass needs each unit's file state and the unit-file pass needs the listing, which
    carries the same state (``ListUnitFiles`` and ``GetUnitFileState`` both read it from the unit-file
    lookup). So past :data:`_LOOKUPS_BEFORE_LISTING` loaded units the states come from the listing,
    fetched once. A name the listing lacks (a transient unit, a template instance, which have no file
    of their own there) still asks ``GetUnitFileState``, so the answer is the same either way.

    A failed listing is not kept: the loaded-unit pass falls back to ``GetUnitFileState`` without a
    word, and :meth:`files` asks again for the unit-file pass, whose caller reports the failure.

    Example:
        >>> UnitFileListing(cast(Bus, None), UnitType.SERVICE).unit_type is UnitType.SERVICE
        True
    """

    def __init__(self, bus: Bus, unit_type: UnitType, *, lookups_before_listing: int = _LOOKUPS_BEFORE_LISTING) -> None:
        self._bus = bus
        self.unit_type = unit_type
        self._lookups_left = lookups_before_listing
        self._files: list[UnitFile] | None = None
        self._states: dict[str, UnitFileState] | None = None
        self._listing_failed = False

    def files(self) -> list[UnitFile]:
        """The unit files of this type (:func:`unit_files`), listed once.

        Raises:
            NativeCallError: Neither listing answers; the next call asks again.
        """
        if self._files is None:
            self._files = unit_files(self._bus, self.unit_type)
        return self._files

    def state_of(self, name: str) -> UnitFileState | None:
        """The file state of loaded unit ``name``, as :func:`unit_file_state` answers it.

        Raises:
            NativeAccessDeniedError: systemd refused the ``GetUnitFileState`` this falls back to.
        """
        states = self._listed_states()
        if states is not None and name in states:
            return states[name]
        return unit_file_state(self._bus, name)

    def _listed_states(self) -> dict[str, UnitFileState] | None:
        if self._states is not None or self._listing_failed:
            return self._states
        if self._lookups_left > 0:
            self._lookups_left -= 1
            return None
        try:
            files = self.files()
        except NativeCallError:
            # Not reported here: the unit-file pass asks again and reports it (warning or strict raise).
            self._listing_failed = True
            return None
        self._states = {unit.name: unit.state for unit in files}
        return self._states


__all__ = [
    "ActiveState",
    "Bus",
    "MANAGER_BUS",
    "NO_SUCH_UNIT",
    "RUNNING_ACTIVE_STATES",
    "SERVICE_IFACE",
    "TIMER_IFACE",
    "UNIT_IFACE",
    "UNLISTED_FILE_STATES",
    "UNLISTED_LOAD_STATES",
    "active_state",
    "call",
    "has_pending_job",
    "is_error",
    "Jeepney",
    "JobMethod",
    "load_jeepney",
    "is_unlisted_unit",
    "error_name",
    "reply_error",
    "ListedUnit",
    "LoadState",
    "LoadedUnit",
    "list_units",
    "load_unit",
    "load_unit_path",
    "load_unit_state",
    "open_bus",
    "live_active_state",
    "live_unit_file_state",
    "path_active_state",
    "path_property",
    "UnitFile",
    "UnitFileListing",
    "UnitFileState",
    "UnitType",
    "unit_file_state",
    "unit_files",
    "unit_path",
    "unit_property",
]
