"""Application ports - callable Protocol definitions for adapter functions.

Each Protocol class defines a ``__call__`` method whose signature exactly
matches the corresponding adapter function.  Existing module-level functions
satisfy these protocols automatically via structural subtyping (PEP 544).

System Role:
    Sits between domain and adapters.  Infrastructure types (``Config``)
    are imported under ``TYPE_CHECKING`` only so that import-linter layer
    contracts remain satisfied at runtime.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from ..domain.cim_methods import CimArgumentValue
from ..domain.enums import (
    AceType,
    DeployTarget,
    FileItemType,
    KnownFolder,
    LineEnding,
    OutputFormat,
    RegistryValueType,
    ServiceStartType,
)
from ..domain.packing import PackOptions
from ..domain.records import (
    AclEntry,
    CimInstance,
    CimMethodResult,
    CommandInfo,
    ComputerInfo,
    ConnectionTest,
    Credential,
    CurrentIdentity,
    DiskUsage,
    DnsRecord,
    EnvVar,
    EventLogEntry,
    FileSystemItem,
    Hotfix,
    LocalGroup,
    LocalUser,
    NetAdapter,
    NetConnection,
    NetIpAddress,
    PackedScript,
    ProcessInfo,
    ProcessResult,
    PSInvocationResult,
    PSRecord,
    RegistryKey,
    RegistryValue,
    ScheduledTaskInfo,
    ServiceInfo,
    ShortcutInfo,
    SystemUptime,
    WebResponse,
    WindowsImage,
    WindowsUpdate,
)
from ..domain.scheduling import TaskPrincipal, TaskSettings, TaskTrigger
from ..domain.shortcuts import ShortcutSpec

if TYPE_CHECKING:
    from lib_layered_config import Config


class ProcessSource(Protocol):
    """Enumerate the running processes as typed :class:`ProcessInfo` records (native)."""

    def __call__(self) -> Iterator[ProcessInfo]: ...


class NetConnectionSource(Protocol):
    """Enumerate open TCP sockets (IPv4 and IPv6) as typed :class:`NetConnection` records (native)."""

    def __call__(self) -> Iterator[NetConnection]: ...


class NetAdapterSource(Protocol):
    """Enumerate network interfaces as typed :class:`NetAdapter` records (native)."""

    def __call__(self) -> Iterator[NetAdapter]: ...


class NetIpAddressSource(Protocol):
    """Enumerate bound IP addresses as typed :class:`NetIpAddress` records (native)."""

    def __call__(self) -> Iterator[NetIpAddress]: ...


class NetUdpEndpointSource(Protocol):
    """Enumerate UDP sockets as typed :class:`NetConnection` records (native)."""

    def __call__(self) -> Iterator[NetConnection]: ...


class DiskSource(Protocol):
    """Enumerate mounted filesystems as typed :class:`DiskUsage` records (native).

    ``strict`` decides what happens to a volume whose usage cannot be read: False skips it with
    a logged WARNING, True raises :class:`~pwshpy.domain.errors.NativeCallError` naming it.
    """

    def __call__(self, *, strict: bool = False) -> Iterator[DiskUsage]: ...


class UptimeSource(Protocol):
    """Return system boot time + elapsed uptime as a :class:`SystemUptime` (native)."""

    def __call__(self) -> SystemUptime: ...


class EnvironmentSource(Protocol):
    """Enumerate environment variables as typed :class:`EnvVar` records (native)."""

    def __call__(self) -> Iterator[EnvVar]: ...


class DnsResolver(Protocol):
    """Resolve a host name to :class:`DnsRecord` addresses (native)."""

    def __call__(self, name: str, *, timeout: float | None = ...) -> Iterator[DnsRecord]: ...


class ConnectionTester(Protocol):
    """Probe TCP reachability of a host, returning a :class:`ConnectionTest` (native)."""

    def __call__(self, host: str, *, port: int = ..., timeout: float = ...) -> ConnectionTest: ...


class ProcessRunner(Protocol):
    """Run an external program from an argv list, returning a typed :class:`ProcessResult` (native)."""

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = ...,
        timeout: float | None = ...,
        env: Mapping[str, str] | None = ...,
        input_text: str | None = ...,
        wait_tree: bool = ...,
        max_output_bytes: int | None = ...,
    ) -> ProcessResult: ...


class CredentialPrompter(Protocol):
    """Interactively read a credential without echoing the password (native, portable)."""

    def __call__(self, username: str | None = ..., *, prompt: str = ..., target: str = ...) -> Credential: ...


class CredentialStore(Protocol):
    """Persist/read/remove credentials in the OS credential vault (native, **mutating**)."""

    def save(self, target: str, username: str, secret: str) -> Credential: ...
    def load(self, target: str) -> Credential | None: ...
    def delete(self, target: str) -> None: ...


class FileSystem(Protocol):
    """File/directory operations as typed records (native, portable; read + **mutating**).

    ``get_child_item``'s ``strict`` decides what happens to a folder below ``path`` that cannot
    be listed: False skips it with a logged WARNING, True raises
    :class:`~pwshpy.domain.errors.NativeCallError` naming it. ``path`` itself always raises.
    """

    def get_child_item(self, path: str, *, recurse: bool = ..., strict: bool = ...) -> Iterator[FileSystemItem]: ...
    def get_item(self, path: str) -> FileSystemItem: ...
    def get_content(self, path: str, *, encoding: str = ...) -> str: ...
    def get_content_lines(self, path: str, *, encoding: str = ...) -> Iterator[str]: ...
    def test_path(self, path: str) -> bool: ...
    def new_item(self, path: str, *, item_type: FileItemType = ...) -> FileSystemItem: ...
    def copy_item(self, source: str, destination: str, *, recurse: bool = ...) -> None: ...
    def move_item(self, source: str, destination: str) -> None: ...
    def remove_item(self, path: str, *, recurse: bool = ...) -> None: ...


class TextWriter(Protocol):
    """Write text to a file with a predictable encoding/BOM/newline (native, UTF-8-no-BOM default)."""

    def __call__(
        self, path: str | Path, text: str, *, encoding: str = ..., newline: LineEnding = ..., bom: bool = ...
    ) -> Path: ...


class RecordWriter(Protocol):
    """Write typed records to a file as UTF-8 JSON/JSONL, never a BOM (native)."""

    def __call__(self, path: str | Path, records: Iterable[PSRecord], *, jsonl: bool = ...) -> Path: ...


class TextStreamWriter(Protocol):
    """Stream text chunks to a file with a predictable encoding, memory-bounded (native)."""

    def __call__(
        self,
        path: str | Path,
        chunks: Iterable[str],
        *,
        encoding: str = ...,
        newline: LineEnding = ...,
        bom: bool = ...,
    ) -> Path: ...


class ScriptPacker(Protocol):
    """Pack a Python entry script and its local modules into a self-extracting ``.ps1`` (native)."""

    def __call__(
        self, entry: str | Path, dest: str | Path | None = ..., *, options: PackOptions = ...
    ) -> PackedScript: ...


class ScriptUnpacker(Protocol):
    """Restore the sources embedded in a packed ``.ps1`` (native, the inverse of packing)."""

    def __call__(self, source: str | Path, dest: str | Path, *, force: bool = ...) -> PackedScript: ...


class WebRequester(Protocol):
    """Perform an HTTP request, returning a typed :class:`WebResponse` (native, portable)."""

    def __call__(
        self,
        url: str,
        *,
        method: str = ...,
        headers: Mapping[str, str] | None = ...,
        body: str | None = ...,
        timeout: float = ...,
        skip_http_error_check: bool = ...,
        max_bytes: int | None = ...,
    ) -> WebResponse: ...


class RestInvoker(Protocol):
    """Perform an HTTP request and return the parsed JSON (native, portable)."""

    def __call__(
        self,
        url: str,
        *,
        method: str = ...,
        headers: Mapping[str, str] | None = ...,
        json_body: Any = ...,
        timeout: float = ...,
        skip_http_error_check: bool = ...,
        max_bytes: int | None = ...,
    ) -> Any: ...


class FileDownloader(Protocol):
    """Stream an HTTP download to a file, memory-bounded (native, portable)."""

    def __call__(self, url: str, dest: str | Path, *, chunk_size: int = ..., timeout: float = ...) -> Path: ...


class ProcessControl(Protocol):
    """Stop/wait for processes and restart/stop the computer (native, **mutating**)."""

    def stop_process(self, pid: int, *, force: bool = ...) -> None: ...
    def wait_process(self, pid: int, *, timeout: float | None = ...) -> int | None: ...
    def restart_computer(self, *, delay_seconds: int = ..., force: bool = ...) -> None: ...
    def stop_computer(self, *, delay_seconds: int = ..., force: bool = ...) -> None: ...


class HotfixSource(Protocol):
    """Enumerate installed Windows updates as typed :class:`Hotfix` records (native)."""

    def __call__(self) -> Iterator[Hotfix]: ...


class WindowsImageSource(Protocol):
    """Yield the images of a WIM file or ``.swm`` part as :class:`WindowsImage` records (native, portable)."""

    def __call__(self, path: Path) -> Iterator[WindowsImage]: ...


class WindowsUpdateSource(Protocol):
    """Search Windows Update for :class:`WindowsUpdate` records, bounded by ``timeout`` (native)."""

    def __call__(self, criteria: str, *, timeout: float) -> Iterator[WindowsUpdate]: ...


class ComputerInfoSource(Protocol):
    """Return a :class:`ComputerInfo` summary of the local machine (native, portable)."""

    def __call__(self) -> ComputerInfo: ...


class CurrentIdentitySource(Protocol):
    """Return the :class:`CurrentIdentity` this process runs as, from its token (native, portable)."""

    def __call__(self) -> CurrentIdentity: ...


class ElevationCheck(Protocol):
    """Report whether the current process has administrative (elevated) rights (native)."""

    def __call__(self) -> bool: ...


class Elevator(Protocol):
    """Relaunch the current process elevated, forwarding argv/cwd (native, Windows UAC)."""

    def __call__(
        self,
        argv: Sequence[str] | None = ...,
        *,
        executable: str | None = ...,
        cwd: str | None = ...,
        wait: bool = ...,
    ) -> int | None: ...


class RegistryValueSource(Protocol):
    """Enumerate the values under a registry key as :class:`RegistryValue` records (native)."""

    def __call__(self, key: str) -> Iterator[RegistryValue]: ...


class RegistryKeySource(Protocol):
    """Enumerate the immediate subkeys of a registry key as :class:`RegistryKey` records (native)."""

    def __call__(self, key: str) -> Iterator[RegistryKey]: ...


class ServiceSource(Protocol):
    """Enumerate the services as typed :class:`ServiceInfo` records (native).

    ``strict`` decides what happens to a service the source cannot read: False skips it with a
    logged WARNING, True raises :class:`~pwshpy.domain.errors.NativeCallError` naming it.
    """

    def __call__(self, *, strict: bool = False) -> Iterator[ServiceInfo]: ...


class ServiceController(Protocol):
    """Start/stop/restart Windows services and change their startup type (native, **mutating**)."""

    def start(self, name: str, *, timeout: float = ...) -> ServiceInfo: ...
    def stop(self, name: str, *, timeout: float = ..., wait: bool = ...) -> ServiceInfo: ...
    def restart(self, name: str, *, timeout: float = ...) -> ServiceInfo: ...
    def set_startup(self, name: str, start_type: ServiceStartType) -> ServiceInfo: ...


class RegistryController(Protocol):
    """Set/remove registry values and create/remove registry keys (native, **mutating**)."""

    def set_value(
        self, key: str, name: str, data: str | int | list[str] | None, value_type: RegistryValueType
    ) -> RegistryValue: ...
    def remove_value(self, key: str, name: str) -> None: ...
    def create_key(self, key: str) -> RegistryKey: ...
    def remove_key(self, key: str, *, recursive: bool = ...) -> None: ...


class EventLogSource(Protocol):
    """Stream the entries of a Windows event log as :class:`EventLogEntry` records (native)."""

    def __call__(self, log_name: str) -> Iterator[EventLogEntry]: ...


class EventLogController(Protocol):
    """Clear a Windows event log (native, **mutating**)."""

    def clear(self, log_name: str, *, backup_path: str | None = ...) -> None: ...


class CimSource(Protocol):
    """Stream CIM/WMI instances of a class as :class:`CimInstance` records (native)."""

    def __call__(
        self, class_name: str, *, where: str | None = None, namespace: str = "root/cimv2"
    ) -> Iterator[CimInstance]: ...


class CimMethodSource(Protocol):
    """Call a read-only CIM/WMI method and stream its answers as :class:`CimMethodResult` records.

    Refuses a method outside the read-only allowlist with
    :class:`~pwshpy.domain.errors.CimMethodNotAllowedError` when CALLED, before WMI is contacted;
    the method itself runs only while the returned iterator is consumed.
    """

    def __call__(
        self,
        class_name: str,
        method_name: str,
        *,
        where: str | None = None,
        namespace: str = "root/cimv2",
        arguments: Mapping[str, CimArgumentValue] | None = None,
    ) -> Iterator[CimMethodResult]: ...


class ScheduledTaskSource(Protocol):
    """Stream scheduled tasks as :class:`ScheduledTaskInfo` records (native).

    ``strict`` decides what happens to an item the source cannot read: False skips it with a
    logged WARNING, True raises :class:`~pwshpy.domain.errors.NativeCallError` naming it.
    ``task_name`` looks up that one task in ``folder_path`` instead of walking (at most one
    record; none when it does not exist, under ``strict`` too).
    """

    def __call__(
        self, folder_path: str = "\\", *, strict: bool = False, task_name: str | None = None
    ) -> Iterator[ScheduledTaskInfo]: ...


class ScheduledTaskController(Protocol):
    """Register/unregister, enable/disable and run/stop scheduled tasks (native, **mutating**).

    ``register`` takes an optional principal (None: the interactive caller), triggers
    (empty: run on demand only) and settings (None: every OS default); an adapter refuses a
    shape its OS cannot honour.
    """

    def enable(self, task_path: str) -> ScheduledTaskInfo: ...
    def disable(self, task_path: str) -> ScheduledTaskInfo: ...
    def run(self, task_path: str) -> None: ...
    def stop(self, task_path: str) -> None: ...
    def unregister(self, task_path: str) -> None: ...
    def register(
        self,
        task_path: str,
        *,
        program: str,
        arguments: str = ...,
        description: str = ...,
        principal: TaskPrincipal | None = ...,
        triggers: Sequence[TaskTrigger] = ...,
        settings: TaskSettings | None = ...,
    ) -> ScheduledTaskInfo: ...


class LocalUserSource(Protocol):
    """Enumerate the local Windows user accounts as :class:`LocalUser` records (native)."""

    def __call__(self) -> Iterator[LocalUser]: ...


class LocalGroupSource(Protocol):
    """Enumerate the local Windows groups as :class:`LocalGroup` records (native)."""

    def __call__(self) -> Iterator[LocalGroup]: ...


class LocalAccountController(Protocol):
    """Create/remove local users + groups, manage membership, enable/disable (native, **mutating**)."""

    def new_user(
        self,
        name: str,
        *,
        password: str = ...,
        full_name: str = ...,
        description: str = ...,
        disabled: bool = ...,
        timeout: float = ...,
    ) -> LocalUser: ...
    def remove_user(self, name: str, *, timeout: float = ...) -> None: ...
    def set_user_enabled(self, name: str, *, enabled: bool, timeout: float = ...) -> LocalUser: ...
    def new_group(self, name: str, *, description: str = ..., timeout: float = ...) -> LocalGroup: ...
    def remove_group(self, name: str, *, timeout: float = ...) -> None: ...
    def add_group_member(self, group: str, member: str, *, timeout: float = ...) -> None: ...
    def remove_group_member(self, group: str, member: str, *, timeout: float = ...) -> None: ...


class AclSource(Protocol):
    """Stream the DACL entries of a filesystem path as :class:`AclEntry` records (native)."""

    def __call__(self, path: str) -> Iterator[AclEntry]: ...


class AclController(Protocol):
    """Add/remove DACL entries and set the owner of a filesystem path (native, **mutating**)."""

    def add_ace(self, path: str, trustee: str, rights: int, *, access_type: AceType = ...) -> None: ...
    def remove_ace(self, path: str, trustee: str, *, access_type: AceType | None = ...) -> None: ...
    def set_owner(self, path: str, owner: str) -> None: ...


class KnownFolderSource(Protocol):
    """Resolve a :class:`KnownFolder` to its path on this OS, ``None`` when it is missing (native)."""

    def __call__(self, folder: KnownFolder) -> Path | None: ...


class ShortcutController(Protocol):
    """Write and read Windows shortcuts (``.lnk``) as :class:`ShortcutInfo` records (native, Windows).

    ``create`` refuses an existing file unless ``force``; both take an absolute ``.lnk`` path.
    """

    def create(self, spec: ShortcutSpec, *, force: bool) -> ShortcutInfo: ...
    def read(self, path: str) -> ShortcutInfo: ...


class PowerShellRunner(Protocol):
    """Run a PowerShell script in the hosted engine and marshal the result (.NET)."""

    def __call__(self, script: str, *, timeout: float | None = ...) -> list[Any]: ...


class CmdletRunner(Protocol):
    """Run a single cmdlet with safely bound parameters, returning the full result (.NET)."""

    def __call__(self, name: str, *args: Any, timeout: float | None = ..., **params: Any) -> PSInvocationResult: ...


class CommandIntrospector(Protocol):
    """Introspect a command's parameter metadata as a typed :class:`CommandInfo` (.NET)."""

    def __call__(self, name: str) -> CommandInfo: ...


class GetConfig(Protocol):
    """Load layered configuration with application defaults."""

    def __call__(
        self, *, profile: str | None = ..., start_dir: str | None = ..., dotenv_path: str | None = ...
    ) -> Config: ...


class GetDefaultConfigPath(Protocol):
    """Return the path to the bundled default configuration file."""

    def __call__(self) -> Path: ...


class DeployConfiguration(Protocol):
    """Deploy default configuration to specified target layers."""

    def __call__(
        self,
        *,
        targets: Sequence[DeployTarget],
        force: bool = ...,
        profile: str | None = ...,
        set_permissions: bool | None = ...,
        dir_mode: int | None = ...,
        file_mode: int | None = ...,
        permission_overrides: Mapping[str, object] | None = ...,
    ) -> list[Path]: ...


class DisplayConfig(Protocol):
    """Display the provided configuration in the requested format."""

    def __call__(
        self, config: Config, *, output_format: OutputFormat = ..., section: str | None = ..., profile: str | None = ...
    ) -> None: ...


class InitLogging(Protocol):
    """Initialize lib_log_rich runtime with the provided configuration.

    ``dotenv_path`` is the ``.env`` the configuration was loaded with, or None for the nearest one.
    A refused logging setting raises ``InvalidLoggingConfigError`` only after logging has been
    started with its defaults, so the caller never has to start it a second time.
    """

    def __call__(self, config: Config, *, dotenv_path: str | None = None) -> None: ...


__all__ = [
    "AclController",
    "AclSource",
    "CmdletRunner",
    "CommandIntrospector",
    "ComputerInfoSource",
    "CredentialPrompter",
    "CredentialStore",
    "CurrentIdentitySource",
    "FileDownloader",
    "HotfixSource",
    "WindowsUpdateSource",
    "ProcessControl",
    "ScriptPacker",
    "ScriptUnpacker",
    "DeployConfiguration",
    "FileSystem",
    "ElevationCheck",
    "Elevator",
    "DisplayConfig",
    "GetConfig",
    "GetDefaultConfigPath",
    "ConnectionTester",
    "DiskSource",
    "DnsResolver",
    "EnvironmentSource",
    "EventLogController",
    "InitLogging",
    "KnownFolderSource",
    "LocalAccountController",
    "NetAdapterSource",
    "NetConnectionSource",
    "NetIpAddressSource",
    "NetUdpEndpointSource",
    "PowerShellRunner",
    "ProcessRunner",
    "RecordWriter",
    "RestInvoker",
    "TextStreamWriter",
    "TextWriter",
    "WebRequester",
    "CimSource",
    "CimMethodSource",
    "EventLogSource",
    "LocalGroupSource",
    "LocalUserSource",
    "ProcessSource",
    "RegistryController",
    "RegistryKeySource",
    "RegistryValueSource",
    "ScheduledTaskController",
    "ScheduledTaskSource",
    "ServiceController",
    "ServiceSource",
    "ShortcutController",
    "UptimeSource",
    "WindowsImageSource",
]
