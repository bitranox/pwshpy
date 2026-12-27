# Library & Pipeline

[Back to the README](../README.md) | **Prev:** [Quick Start](quickstart.md) | **Next:** [Power Tools](power-tools.md)

```python
from pwshpy import ps
```

That one import is the whole library. Most read and admin methods on `ps` are the PowerShell
cmdlet, lowercased with `-` turned into `_`: `Get-Service` is `ps.get_service()`, `Get-WinEvent` is
`ps.get_win_event(...)`. The rest have names of their own (`ps.exec`, `ps.write_records`,
`ps.pack_script`, ...), and [COMMANDS.md](../COMMANDS.md) maps every cmdlet to its method, so
porting a script is close to mechanical.

## Typed records, not text

Read commands return Pydantic records, not strings you have to re-parse:

```python
# filter and project with ordinary Python - no lambda required
def is_python(proc):
    return proc.name == "python"


for proc in ps.get_process().where(is_python).take(5):
    print(proc.pid, proc.name, proc.status.value)

# or skip the pipeline entirely and write a plain loop - exactly as lazy
for conn in ps.get_net_tcp_connection():
    if conn.status.value == "LISTEN":
        print(conn.local_address, conn.local_port)

# projecting a field is a plain comprehension
addresses = [record.address for record in ps.resolve_dns_name("example.com")]
```

Records include `ProcessInfo`, `NetConnection`, `NetAdapter`, `NetIpAddress`, `DiskUsage`,
`SystemUptime`, `DnsRecord`, `ConnectionTest`, `EnvVar`, `FileSystemItem`, `ComputerInfo`,
`CurrentIdentity`, `WindowsImage`, `ProcessResult` (from `ps.exec`), `WebResponse` (from
`ps.invoke_web_request`), `PackedScript` (from `ps.pack_script`, which takes a `PackOptions`), the
portable admin set (`ServiceInfo`, `EventLogEntry`, `ScheduledTaskInfo`, `LocalUser`, `LocalGroup`,
`AclEntry`, `Credential`), the Windows set (`RegistryValue`, `RegistryKey`, `CimInstance`,
`CimMethodResult`, `Hotfix`, `WindowsUpdate` with its `UpdateCategory`, `ShortcutInfo`) and the .NET
set (`PSInvocationResult`, `PSObjectRecord`, `CommandInfo` with its `CommandParameter`). Every record
derives from `PSRecord`. They serialize to JSON directly (`record.to_dict()`), and enum fields carry
canonical values regardless of the host locale. `to_dict()` writes a mapping key holding a byte
that is not valid UTF-8 (in an open property bag such as `CimInstance.properties`, decoded with
`surrogateescape`) as one U+FFFD per such byte, keeping a key that then collides with another as
`<key>~2` (`~3`, ...), so encoding `record.to_dict()` as JSON never fails over a key. A string
value holding such a byte is left as it is; `ps.write_records` and the CLI's JSON output repair
it (below).

Compare an enum field with its member, never with a display string. All are exported from `pwshpy`:
`ProcessStatus` (psutil's lowercase values, `running`), `ConnectionState` (`LISTEN`),
`TransportProtocol`, `AddressFamily`, `ServiceState` (`Running`), `ServiceStartType`, `ServiceKind`,
`EventLevel` (`Error`), `TaskState`, `TaskRunLevel`, `TaskLogonType`, `TaskMultipleInstances`,
`RegistryHive`, `RegistryValueType`, `AceType`, `AclEntryKind` (the category of an `AclEntry`,
`Owner`), `WellKnownSid` (the SID strings, `S-1-5-18`), `IntegrityLevel`,
`ImageArchitecture`, `KnownFolder` (the .NET `SpecialFolder` names, `MyDocuments`) and
`RunnerFormat`. In JSON an enum field is its value, so a `jq` filter on
`--jsonl` output compares `.status == "Running"` for a service and `.status == "running"` for a
process. `ServiceState`, `ServiceStartType`, `EventLevel` and `RegistryValueType` read a native
value they do not name as `UNKNOWN` (`"Unknown"`), never as a real member; `set_service` and
`set_item_property` refuse `UNKNOWN` with `ConfigurationError`, since it names no start type or
value type to write. Two enums are inputs only: `LineEnding` (`LF`, `CRLF`, `CR`; the `newline` of
`write_text` / `write_text_stream`) and `FileItemType` (the `item_type` of `new_item`).

### Process names

`ps.get_process()` names each process as psutil does. On Windows two pseudo-processes are named
differently from `Get-Process`: the kernel's memory compression store is `MemCompression`
(`Get-Process`: `Memory Compression`) and PID 0 is `System Idle Process` (`Get-Process`: `Idle`).
Every other name matches `Get-Process`'s `ProcessName` (psutil's `.exe` is stripped). Match by
`pid` where it matters.

## The pipeline

A read command that lists things returns a lazy `Pipeline`. One that answers about a single thing
returns the value itself: `get_item`, `get_content`, `test_path`, `get_uptime`, `get_computer_info`,
`get_current_identity`, `get_known_folder`, `get_shortcut`, `get_credential`, `load_credential`,
`test_connection`, `is_elevated` and `get_command`. [All methods](#all-methods) lists every method
with its signature and what it returns.

| Operator                             | Kind      | What it does                                                                          |
|--------------------------------------|-----------|---------------------------------------------------------------------------------------|
| `.where(pred)`                       | streaming | keep matching records                                                                 |
| `.select(fn)`                        | streaming | project each record                                                                   |
| `.take(n)`                           | streaming | first `n` records                                                                     |
| `.first(pred=None, *, default=None)` | terminal  | first match, else `default`; **stops early**                                          |
| `.sort_by(key, *, reverse=False)`    | buffering | a new, sorted `Pipeline` that chains on; **reads and buffers every item at the call** |
| `.to_list()`                         | terminal  | the whole thing as a list; **pulls the entire source**                                |

## Memory model (read this once)

Nothing is read from the source until a terminal operator, a `for` loop or `sort_by()` pulls it, so an
error in reading it is raised then too. (`get_content_lines` opens its file at the call, so a missing
file raises there.) The operators split by memory cost:

- **Streaming, O(1) extra memory:** `where` / `select` / `take` pull one item at a time; `first`
  pulls until the first match and then stops. `ps.get_win_event("System").where(is_error).take(10)`
  stops at the tenth match and holds one event at a time however large the log; when fewer than ten
  match, it reads the log to its end.
- **Iterating terminal, O(1):** `for x in pipeline` consumes one item at a time.
- **Materializing, O(n):** `to_list()` pulls the entire source into a list, and `sort_by()` reads and
  sorts every item when it is called, not when its new pipeline is iterated (it still chains, so
  `.sort_by(key).take(5)` is valid, but the sort has read everything by then). On an unbounded
  source (millions of event-log rows, a giant directory tree) these hold everything in memory at
  once.

Rule of thumb: keep it lazy. Narrow with `.where(...)`, cap with `.take(N)` or `.first()`, and only
then `.to_list()` or `.sort_by()`. On the CLI prefer `--jsonl` (streams) over the human table (which
materializes, soft-capped at 1000 rows). Calling `.to_list()` on a full unbounded source is the one
way to blow memory - and it is always your explicit choice, never a hidden default.

Everything with an unbounded source has a streaming path: `ps.get_content_lines(path)` (vs the
whole-file `ps.get_content`), `ps.write_text_stream` / `ps.write_records` (write record-by-record),
and `ps.download_file(url, dest)` (copies to disk in chunks, never buffering the body). See
[Power Tools](power-tools.md) for those.

`ps.write_records` writes a field holding a byte that is not valid UTF-8 with U+FFFD for each such
byte, so the file stays valid UTF-8 JSON, and logs one WARNING per affected record (logger
`pwshpy.adapters.native.fileio`) naming the record type, its 1-based position and the field paths.

## Scheduled tasks: principal, run level and triggers

`ps.register_scheduled_task(task_path, *, program, arguments="", description="", principal=None,
triggers=(), settings=None)` creates (or replaces) a task that runs `program` with `arguments`. It is Task
Scheduler on Windows and a systemd `.service` plus, when there are triggers, a `.timer` on Linux.
Registering needs admin on Windows and root on Linux. The inputs are frozen Pydantic models,
exported from `pwshpy`, that refuse unknown keys:

- `TaskPrincipal(user_id=None, logon_type=None, run_level=TaskRunLevel.LIMITED)` - who the task
  runs as. `user_id` is a SID (`"S-1-5-18"`, or a `WellKnownSid` member) or a decimal uid
  (`"1000"`), never an account name: names are localized (`Administrators` / `Administratoren`),
  so a name is refused rather than resolved (see [Locale & Identity](locale-and-identity.md)).
  `TaskPrincipal.system()` is SYSTEM at `TaskRunLevel.HIGHEST`. `logon_type` (`TaskLogonType`) is
  Windows-only; left at None it follows `user_id`: a service account SID (SYSTEM, LOCAL SERVICE,
  NETWORK SERVICE) logs on as `ServiceAccount`, any other SID as `S4U` (runs whether or not the
  user is logged on, with no stored password), and no `user_id` as `InteractiveToken`.
- `triggers` - a sequence of `OnceTrigger(at=...)`, `DailyTrigger(at=..., every_days=1)`
  (1 to 365), `BootTrigger(delay=timedelta(0))` and `LogonTrigger(user_id=None)`; a task fires on
  any of them (`TaskTrigger` is the union type of the four). Every `at` must be timezone-aware; a
  naive datetime is refused. `delay` counts whole seconds; a fraction is dropped. An empty sequence means the task runs only on demand (`ps.start_scheduled_task`).
- `settings` - a `TaskSettings` for batteries, the time limit, overlapping runs, hard terminate and
  starts on demand; None (the default) keeps every OS default. See [Task settings](#task-settings).

A daily trigger is written with a fixed UTC offset on both OSes: Linux converts `at` to UTC, and
Windows stores it in the trigger's `StartBoundary` with the offset the `datetime` carries. On Linux
it therefore fires at the same UTC time of day all year, so a `03:00+01:00` trigger fires at `04:00`
local time once a `+01:00` zone switches to summer time. On Windows a fixed offset implies the
same; that follows from `StartBoundary`'s format and was not observed across a DST change on a
Windows host.

```python
from datetime import datetime, timedelta, timezone

from pwshpy import BootTrigger, DailyTrigger, TaskPrincipal, ps

cet = timezone(timedelta(hours=1))

# Windows: SYSTEM, elevated, every night at 03:00 +01:00 and five minutes after each boot
ps.register_scheduled_task(
    "\\NightlyBackup",
    program="C:\\Tools\\backup.exe",
    arguments="/full",
    principal=TaskPrincipal.system(),
    triggers=[DailyTrigger(at=datetime(2026, 11, 1, 3, 0, tzinfo=cet)), BootTrigger(delay=timedelta(minutes=5))],
)

# Linux: uid 1000, every night at 03:00 +01:00 (written as 02:00 UTC)
ps.register_scheduled_task(
    "nightly-backup",
    program="/usr/local/bin/backup",
    arguments="--full",
    description="Nightly backup",
    principal=TaskPrincipal(user_id="1000"),
    triggers=[DailyTrigger(at=datetime(2026, 11, 1, 3, 0, tzinfo=cet))],
)
```

The Linux call writes these two units under `/etc/systemd/system`, enables the timer and starts it:

```ini
# nightly-backup.service
[Unit]
Description=Nightly backup
X-PwshPy=<pwshpy version>

[Service]
Type=oneshot
User=1000
ExecStart="/usr/local/bin/backup" --full

# nightly-backup.timer
[Unit]
Description=Nightly backup
X-PwshPy=<pwshpy version>

[Timer]
OnCalendar=*-*-* 02:00:00 UTC
AccuracySec=1s
Unit=nightly-backup.service

[Install]
WantedBy=timers.target
```

How each input maps, and what each OS refuses before touching the scheduler:

| Input                                  | Windows (Task Scheduler)                                                          | Linux (systemd)                                                                                |
|----------------------------------------|-----------------------------------------------------------------------------------|------------------------------------------------------------------------------------------------|
| `task_path`                            | `\Folder\Name` (`\Name` at the root); the folder must exist, it is not created    | the unit base name; any folder and a `.timer` / `.service` suffix are dropped                  |
| no principal                           | the interactive caller (`InteractiveToken`: runs while that user is logged on)    | root (a system unit with no `User=`)                                                           |
| SYSTEM (`S-1-5-18`)                    | SYSTEM, `ServiceAccount`                                                          | root                                                                                           |
| decimal uid                            | `PlatformUnsupportedError`                                                        | `User=<uid>`                                                                                   |
| any other SID                          | that account (`S4U` unless `logon_type` says otherwise)                           | `PlatformUnsupportedError`                                                                     |
| well-known group SID                   | `ConfigurationError` (Everyone, Authenticated Users, `S-1-5-32-*`)                | `PlatformUnsupportedError` (a SID)                                                             |
| `logon_type`                           | `ServiceAccount` exactly for `S-1-5-18/19/20`; a mismatch is `ConfigurationError` | `PlatformUnsupportedError` (systemd has no logon types)                                        |
| `run_level=HIGHEST`                    | the elevated (unfiltered) token                                                   | root only; a non-root uid is `PlatformUnsupportedError`                                        |
| `OnceTrigger`                          | a time trigger at `at`                                                            | `OnCalendar=YYYY-MM-DD HH:MM:SS UTC`                                                           |
| `DailyTrigger`, `every_days=1`         | a daily trigger starting at `at`                                                  | `OnCalendar=*-*-* HH:MM:SS UTC`; runs from today, an `at` date in the future is not honoured   |
| `DailyTrigger`, `every_days>1`         | a daily trigger every N days                                                      | `PlatformUnsupportedError` (no every-N-days calendar)                                          |
| `BootTrigger`                          | a boot trigger with `delay`                                                       | `OnBootSec=<seconds>s`; the timer is enabled but not started, so it waits for the next boot    |
| `LogonTrigger`                         | a logon trigger for `user_id` (a SID; None = any user, a group SID refused)       | `PlatformUnsupportedError` (a user unit fires when the user manager starts, not at each logon) |
| boot and calendar triggers in one task | allowed                                                                           | `PlatformUnsupportedError`; register them as two tasks                                         |
| no triggers                            | on demand only                                                                    | a `.service` only, on demand                                                                   |

On Linux every timer pwshpy writes carries `AccuracySec=1s` (systemd's default window would let it
fire up to a minute late). `program`, `arguments` and `description` go into the unit file, so a line
break, NUL or any other control character (a tab, an escape, DEL; systemd allows none in a command
line) in any of them is a `ConfigurationError` and `%` is escaped. An empty `description` is
written as `Description=pwshpy task`. The `ExecStart=` line is
`program`, written as one double-quoted word (so a path with a space stays one path), followed by
`arguments`, which systemd reads with its own rules, not a shell's: it splits and unquotes them
itself and expands `$VAR` / `${VAR}` from the unit's environment (write `$$` for a literal dollar).
A `program` starting with `@`, `-`, `:`, `+`, `!` or `|` is a `ConfigurationError`: systemd reads
that character as an `ExecStart=` prefix even inside quotes, `+` would run it with full privileges,
ignoring `User=`, and `|` through a shell. So is an empty `program` or one that is a lone `;`
(systemd's command-line separator).

The task name must be a name systemd accepts for a unit, at most 247 characters (255 with
`.service`), or the call raises `ConfigurationError` before anything is written or sent.
`ps.register_scheduled_task` and `ps.unregister_scheduled_task`, which write and delete unit files,
take ASCII letters, digits, `:`, `-`, `_` and `.` only, so no `@` (a template or instance unit) and
no backslash. `ps.start_scheduled_task`, `ps.stop_scheduled_task`, `ps.enable_scheduled_task` and
`ps.disable_scheduled_task` write no unit file (the last two only add or remove the
`timers.target.wants` link) and also take an instance name such as `zfs-scrub-monthly@rpool`, as
`ps.get_scheduled_task()` lists it: a non-empty part before the first `@`, then an instance of the
same characters plus `@`; either part may hold systemd's `\xNN` escapes
(`zfs-scrub-monthly@my\x2dpool`, as `systemd-escape` writes `my-pool`), which are part of the name. A
bare template (`scrub@`, nothing after the `@`) is refused. A task path that starts with a backslash is
the Windows form `\Folder\Name`: every backslash and `/` ends a folder, so `\Tasks\backup` names
`backup` and `\Maintenance\xfer_logs` names `xfer_logs`. In any other task path a folder ends at `/` or
at a backslash that does not start such an escape. Every unit
pwshpy writes carries `X-PwshPy=<version>` in `[Unit]`, which systemd ignores, and pwshpy only
replaces or deletes a unit that carries it: registering raises `NativeCallError` when
`/etc/systemd/system` holds a unit of that name without the key, or systemd already has one from
anywhere else (a vendor unit under `/lib`, a runtime or masked one), and unregistering stops,
disables and deletes only the marked files: it raises `NativeCallError` ("not written by pwshpy")
when a file of that name without the key is there, and ("no such task") when there is no file at
all. To take over a task whose units lack the key, remove its `.service` / `.timer` files under
`/etc/systemd/system` by hand (`systemctl disable --now` the timer first), or add `X-PwshPy=` to
their `[Unit]` section.
`ps.enable_scheduled_task` on a boot timer also only enables it, because systemd runs a started boot
timer at once when its offset has already passed. On Linux `ps.enable_scheduled_task` and
`ps.disable_scheduled_task` need a timer with an `[Install]` section: for a task registered without
triggers, which has no `.timer`, they raise `NativeCallError`.

`register_scheduled_task` returns the task read back as a `ScheduledTaskInfo`, the same record
`ps.get_scheduled_task()` yields. Its principal and run-information fields (its `settings` are
described under [Task settings](#task-settings)):

| Field              | Windows                                                                               | Linux                                                                                                 |
|--------------------|---------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------|
| `user_id`          | the principal's SID; `""` for a group principal or an account that no longer resolves | the service's `User=` as a decimal uid, `"0"` for root; `""` when it cannot be read or resolved       |
| `run_level`        | `Limited` / `Highest`; None when unreadable                                           | always None (no split token)                                                                          |
| `last_run_time`    | aware UTC; None when the task never ran                                               | the later of the timer's last trigger and the service's last start, on demand included; None if never |
| `last_task_result` | the exit code or HRESULT, unsigned 32-bit; None when it never ran or is running now   | the exit status, `128 + signal` when killed; None when it never ran or is running now                 |
| `next_run_time`    | aware UTC; None when nothing is scheduled                                             | the timer's next wall-clock elapse; None for an on-demand task or a boot-only timer                   |

`last_task_result` 0 means the last run succeeded. On Linux a registered calendar or boot task
reads `Ready`, a disabled one `Disabled`, and an on-demand task `Ready` (`Running` while it runs).

### Task settings

`settings=TaskSettings(...)` decides how a task behaves around batteries, a run that takes too long,
a start while a run is still active, and starts on demand. The field names follow PowerShell's
`New-ScheduledTaskSettingsSet`. `TaskSettings` is a frozen Pydantic model exported from `pwshpy`
that refuses unknown keys, and every field defaults to None. A None field writes nothing on either
OS, so the OS default applies: `settings=None` and `TaskSettings()` register the same task.

| Field                         | What it decides                                                                                                       |
|-------------------------------|-----------------------------------------------------------------------------------------------------------------------|
| `allow_start_if_on_batteries` | whether a run may start while the machine is on battery                                                               |
| `stop_if_going_on_batteries`  | whether a running task is stopped when the machine switches to battery                                                |
| `execution_time_limit`        | how long a run may last before it is stopped (a `timedelta` of whole seconds; `timedelta(0)` means no limit)          |
| `multiple_instances`          | what a start does while a run is active (`TaskMultipleInstances`: `PARALLEL`, `QUEUE`, `IGNORE_NEW`, `STOP_EXISTING`) |
| `allow_hard_terminate`        | whether a run that ignores a stop request may be killed                                                               |
| `allow_demand_start`          | whether `ps.start_scheduled_task` may start the task besides its triggers (False is `-DisallowDemandStart`)           |

A long unattended job that runs as SYSTEM, has no trigger and is started on demand:

```python
from datetime import timedelta

from pwshpy import TaskMultipleInstances, TaskPrincipal, TaskSettings, ps

task = ps.register_scheduled_task(
    "\\Repair",
    program="C:\\Tools\\repair.exe",
    principal=TaskPrincipal.system(),  # SYSTEM, elevated
    settings=TaskSettings(
        allow_start_if_on_batteries=True,  # a laptop on battery still starts it
        stop_if_going_on_batteries=False,  # pulling the charger does not stop it
        execution_time_limit=timedelta(hours=72),  # stopped after 72 hours; timedelta(0) = no limit
        multiple_instances=TaskMultipleInstances.IGNORE_NEW,  # a start while it runs does nothing
        allow_hard_terminate=True,  # a run that ignores the stop request is killed
        allow_demand_start=True,  # ps.start_scheduled_task may start it
    ),
)
ps.start_scheduled_task("\\Repair")
print(task.settings)  # the settings as the scheduler reads them back
```

Linux accepts the same `TaskSettings` for a task without a daily trigger. It writes only
`TimeoutStartSec=259200` into the `.service`, because systemd already behaves the way the other
five fields ask.

How each field is written, and the Windows default it replaces (read from a fresh task, measured;
`register_scheduled_task` writes `AllowDemandStart` in any case, see below):

| Field                         | Windows (Task Scheduler)                                               | Windows default | Linux (systemd `.service`)                                                                                                   |
|-------------------------------|------------------------------------------------------------------------|-----------------|------------------------------------------------------------------------------------------------------------------------------|
| `allow_start_if_on_batteries` | `DisallowStartIfOnBatteries` = not the value                           | False           | False: `ConditionACPower=true` in `[Unit]`; True: nothing                                                                    |
| `stop_if_going_on_batteries`  | `StopIfGoingOnBatteries`                                               | True            | False: nothing; True: `PlatformUnsupportedError`                                                                             |
| `execution_time_limit`        | `ExecutionTimeLimit` as `PT<n>S` (0: `PT0S`, no limit)                 | 72 hours        | `TimeoutStartSec=<n>` in `[Service]` (0: `infinity`)                                                                         |
| `multiple_instances`          | `MultipleInstances` (Parallel 0, Queue 1, IgnoreNew 2, StopExisting 3) | IgnoreNew       | IgnoreNew without a `DailyTrigger`: nothing; IgnoreNew with a `DailyTrigger`, or any other value: `PlatformUnsupportedError` |
| `allow_hard_terminate`        | `AllowHardTerminate`                                                   | True            | False: `SendSIGKILL=no` in `[Service]`; True: nothing                                                                        |
| `allow_demand_start`          | `AllowDemandStart`                                                     | True            | False: `RefuseManualStart=yes` in `[Unit]`; True: nothing                                                                    |

On Windows `register_scheduled_task` always writes `Enabled=True` and `AllowDemandStart=True`, with
or without `settings` (`AllowDemandStart` is False only when `allow_demand_start=False`); both are
also Task Scheduler's defaults. `Enabled` is no `TaskSettings` field: it reads back as the record's
`enabled`.

`execution_time_limit` counts whole seconds. A negative value, a fraction of a second or more than
2147483647 seconds (about 68 years) raises `pydantic.ValidationError` before anything is written.
The cap comes from Task Scheduler, which refuses 2^31 to 2^32-1 seconds (0x80041318) and wraps a
larger value modulo 2^32 (`PT4294967296S` is stored as `PT0S`, no limit), so a bigger value would
silently mean something else; the same cap holds on Linux to keep one rule. Windows normalises what
it stores: `PT259200S` reads back as `PT72H` and 90 seconds as `PT1M30S`. pwshpy hands back a
`timedelta` either way, and the JSON and JSONL output (`--json`, `--jsonl`, `model_dump_json()`)
spells it in ISO 8601 form: 72 hours is `P3D` and no limit `PT0S`. Task Scheduler's own tools show
`PT72H` for the same value.

On Linux:

- `allow_start_if_on_batteries=False` writes `ConditionACPower=true`. systemd checks it when a run
  starts and skips the run while the machine is on battery (from the systemd.unit(5)
  documentation, not measured here). A machine that reports no power supply at all counts as on
  AC power, so the run starts there (measured in a container).
- `stop_if_going_on_batteries=True` is refused: systemd checks `ConditionACPower=` only at the start
  and never stops a running unit when the power source changes.
- `multiple_instances`: a start requested while the oneshot service runs joins the running start
  job, so one run happens, which is IgnoreNew. systemd cannot run instances in parallel, queue them
  or stop the running one, so `PARALLEL`, `QUEUE` and `STOP_EXISTING` are refused. IgnoreNew with a
  `DailyTrigger` is refused too: when a run outlasts its day, the timer fires one catch-up run as
  soon as it ends instead of skipping the missed day. Leave `multiple_instances` unset for a daily
  task on Linux.
- `execution_time_limit` becomes `TimeoutStartSec=`, because a oneshot service's start job lasts
  the whole run: a run over the limit is ended with SIGTERM and `Result=timeout` (measured).
- `allow_hard_terminate=False` writes `SendSIGKILL=no`. A process that ignores SIGTERM then survives
  the stop, and while it lives every new start of the unit is refused with
  `Result=resources` until it exits (measured). Use it only for a program that honours SIGTERM.

Every refusal is a `PlatformUnsupportedError` raised before any unit is written.

`allow_demand_start=False` leaves only the triggers to start the task. `ps.start_scheduled_task`
then raises `NativeCallError` and runs nothing, on both OSes: on Windows it wraps Task Scheduler's
`SCHED_E_START_ON_DEMAND` (0x80041328), on Linux systemd's refusal ("Operation refused, unit ...
may be requested by dependency only"); on Linux the timer still starts the task, and
`ps.stop_scheduled_task` still works. pwshpy does not refuse `allow_demand_start=False` without a
trigger, but such a task can never run.

The record's `settings` holds the effective values, OS defaults included; a field that cannot be
read is None. The two OSes read back differently:

| Field                        | Windows           | Linux                                                                                       |
|------------------------------|-------------------|---------------------------------------------------------------------------------------------|
| `multiple_instances`         | the stored policy | always None: a repeating timer's catch-up run after an overrun is none of the four policies |
| `stop_if_going_on_batteries` | the stored value  | always False (systemd never stops a run on battery), also when the service cannot be loaded |
| `execution_time_limit`       | the stored value  | read only for a `Type=oneshot` service (what pwshpy writes); None for any other type        |
| a task that cannot be read   | every field None  | `stop_if_going_on_batteries` False and every other field None                               |

A record's read-back `settings` can be passed to another `register_scheduled_task` call, and they
are validated again there: a value outside the `TaskSettings` rules (a fractional or over-cap
limit read from a hand-written unit or task) raises `ValidationError`, and Windows defaults passed
to a Linux register (`stop_if_going_on_batteries=True`, `multiple_instances=IgnoreNew` with a
daily trigger) raise `PlatformUnsupportedError`.

With `allow_start_if_on_batteries=False`, a start while the host runs on battery succeeds and runs
nothing: Windows does not start the run, and on Linux systemd skips the unit on its
`ConditionACPower` (cited from systemd.unit(5)).

### Listing tasks: skipped versus strict

`ps.get_scheduled_task(folder_path="\\", *, task_name=None, strict=False)` streams the tasks under
a folder (Windows) or every systemd timer (Linux). Something the caller cannot read - on Windows a folder
whose tasks or subfolders it may not list, or a protected or corrupt task; on Linux a refused
unit-file listing or a timer unit systemd will not load or read - is skipped by default, so a non-elevated
caller still gets everything it can read, and each skip logs a WARNING through the `logging`
module naming what was skipped and why. With `strict=True` the same item raises `NativeCallError`
naming the folder, task or unit. Pass it whenever an absent record must mean an absent task, such as
checking that a cleanup really deleted one:

```python
from pwshpy import NativeCallError, ps

try:
    leftover = ps.get_scheduled_task(strict=True).first(lambda t: t.task_name == "Old")
except NativeCallError as exc:
    print(f"cannot tell whether the task is gone: {exc}")
else:
    print("still there" if leftover else "deleted")
```

The pipeline is lazy, so the error is raised when iteration reaches the unreadable item: records
before it have already been yielded. On Windows a `folder_path` that does not exist raises
`NativeCallError` with and without `strict`, unless you pass a `task_name` (below). Systemd timers that are not-found or masked (and stopped),
aliases and templates are no tasks in either mode, while a running one is still listed; a single field that cannot be read (a run time, a principal)
falls back to its documented default and the task stays listed.

To ask about one task, pass its name: `ps.get_scheduled_task("\\Maintenance\\", task_name="Old")`
lists nothing and looks up only that task in `folder_path` (a trailing backslash, the form a record's
`task_path` carries, is accepted), so an unreadable task elsewhere cannot affect the answer. A task
or folder that does not exist gives an empty pipeline, with `strict=True` too; any other failure
follows the `strict` rule above. `task_name` is the task's own name: an empty name or one with a
folder part raises `ConfigurationError` (during iteration). Windows matches the name without regard
to case and the record carries the spelling you passed, so compare it case-insensitively with a
listed one. On Linux the lookup finds the timer task, else an on-demand task pwshpy registered: a
`.service` with no `.timer` counts only when its unit file carries the `X-PwshPy` marker, so a
system daemon such as `ssh` is no task, and the listing, which shows timers only, leaves such a task
out. A `.timer` or `.service` suffix on the name is optional.

## Listing services: skipped versus strict

`ps.get_service(*, strict=False)` streams the services. On Linux something systemd does not answer -
a refused unit-file listing (then no stopped, unloaded service can be listed) or a service unit it
will not load or whose load state it will not read - is skipped by default with a WARNING through
the `logging` module naming the unit and the error, so a non-root caller still gets every service it
can read. With `strict=True` the same item raises `NativeCallError` naming it, when iteration
reaches it. Pass it when an absent record must mean an absent service:

```python
from pwshpy import NativeCallError, ps

try:
    leftover = ps.get_service(strict=True).first(lambda s: s.name == "legacy-agent.service")
except NativeCallError as exc:
    print(f"cannot tell whether the service is gone: {exc}")
else:
    print("still there" if leftover else "removed")
```

On Windows the listing drops no service (`EnumServicesStatusEx` returns them all in one call), so
`strict` changes nothing there: a service whose configuration cannot be queried is still listed with
`start_type` None and no `required_services`. On both OSes a single field that cannot be read keeps
its default and the service stays listed; services systemd reports as not-found or masked (and
stopped), aliases, templates and stale unit files are no services in either mode.

## Windows images: `get_windows_image`

`ps.get_windows_image(path, *, index=None)` lists the images inside a `.wim` (or a split `.swm` part),
like `Get-WindowsImage -ImagePath`. It reads the file's header and XML resource itself, so it works
on any OS with no DISM and no mounting:

```python
from pwshpy import ImageArchitecture, ps

for image in ps.get_windows_image("install.wim"):
    print(image.index, image.name, image.architecture.value, image.version)

pro = ps.get_windows_image("install.wim", index=6).first()  # like -Index 6; stops reading after it
x64 = ps.get_windows_image("install.wim").where(lambda i: i.architecture is ImageArchitecture.X64).to_list()
```

Each record is a `WindowsImage`: `index`, `name`, `description`, `edition_id`, `installation_type`,
`architecture`, `version` (`MAJOR.MINOR.BUILD.SPBUILD`), `build`, `sp_build`, `languages`,
`default_language` and `size_bytes`. Nothing is opened until the pipeline is consumed, so an
unreadable file, a file that is not a WIM, a compressed XML resource (resource flag 0x04, refused
rather than guessed at) and an `index` the file does not hold all raise `NativeCallError` then. An
`index` below 1 raises `ValueError` at the call.

## Known folders and desktop shortcuts

`ps.get_known_folder(folder)` returns a well-known folder as a `Path`, the one pwsh's
`[Environment]::GetFolderPath` names on the same machine, on every OS. On Windows it asks the shell,
so a Desktop redirected to OneDrive is found where `Path.home() / "Desktop"` would miss it. A folder
that is missing or not readable is `None`, never a guessed path.
`folder` is a `KnownFolder` member or its exact value: `DESKTOP` (`"Desktop"`), `DOCUMENTS`
(`"MyDocuments"`), `LOCAL_APP_DATA`, `ROAMING_APP_DATA`, `PROGRAM_DATA` and `PROGRAMS`, which exists
on Windows only (`PlatformUnsupportedError` elsewhere). The per-OS rules are in
[Backends & Platforms](backends-and-platforms.md#known-folders).

`ps.new_shortcut(path, *, target, ...)` writes a Windows shortcut (`.lnk`) and returns it as Windows
stored it; `ps.get_shortcut(path)` reads one. Together they let a tool install a desktop shortcut to
itself, for example one that starts it through `uv`:

```python
import shutil

from pwshpy import KnownFolder, ps

uv = shutil.which("uv")  # an absolute path: a bare "uv" target is refused
desktop = ps.get_known_folder(KnownFolder.DESKTOP)
if uv is None or desktop is None:
    raise SystemExit("no uv on PATH, or this account has no Desktop folder")

info = ps.new_shortcut(
    desktop / "My Tool.lnk",
    target=uv,
    arguments=["tool", "run", "--exclude-newer", "7 days", "mytool"],  # an argv list, never one string
    working_directory=str(desktop),
    description="Start My Tool",
    force=True,  # replace a shortcut an earlier install left behind
)
print(info.arguments)  # tool run --exclude-newer "7 days" mytool
```

The returned `ShortcutInfo` carries `path`, `target`, `arguments`, `working_directory`, `icon`,
`icon_index`, `description` and `run_as_administrator`. `arguments` is the one command-line string Windows stores, joined
with `subprocess.list2cmdline`, so the target's C runtime splits it back into the same argv; `target`
reads back with environment references expanded (`%SystemRoot%\notepad.exe` as
`C:\Windows\notepad.exe`), and an unset field is `""`. The write goes through `IShellLinkW`, so
non-ASCII text survives in every field and in the file name. A relative `path` resolves against the
working directory; no directory is created.

`run_as_administrator=True` makes the shortcut start its target elevated, with one UAC prompt and
one window (the "Run as administrator" box in the shortcut's Advanced properties). It is a bool
only; `get_shortcut` reports it for any shortcut, including one a pwsh script marked by patching
the file.

What each refusal raises, all before anything is written unless noted:

- `PlatformUnsupportedError`: not Windows.
- `ConfigurationError`: `target` is not an absolute Windows path and does not start with an
  environment reference (`%SystemRoot%\notepad.exe`); `arguments` is a bare `str`; a value Windows
  would silently cut, wrap or rename (`target` or the absolute `path` over 259 characters, the joined
  arguments over 32767, `description`, `working_directory` or `icon` over 260); NUL, CR or LF in any
  value; an `icon_index` that is not a signed 32-bit integer; a `path` not ending in `.lnk`; or a `run_as_administrator` that is not a bool.
- `NativeCallError`: `path` exists and `force` is False, or the shell failed (a missing directory, a
  target whose environment reference expands past 259 characters, which Windows refuses with E_FAIL
  0x80004005 while writing nothing; the expansion depends on the host, so pwshpy cannot check it
  first). `get_shortcut` raises it for a missing file, an empty file or one that is no shortcut.

## Read-only CIM methods: `invoke_cim_method`

Some WMI values exist only as method results: BitLocker's conversion and lock status and key
protectors, the TPM's readiness and lockout parameters. `ps.invoke_cim_method` is the native
`Invoke-CimMethod` for those, with the shape of `get_cim_instance`:

```python
from pwshpy import ps

BL = "root/cimv2/Security/MicrosoftVolumeEncryption"
for r in ps.invoke_cim_method("Win32_EncryptableVolume", "GetConversionStatus", namespace=BL):
    print(r.instance_path, r.return_value, r.out_parameters)
ready = ps.invoke_cim_method("Win32_Tpm", "IsReady", namespace="root/cimv2/Security/MicrosoftTpm").first()
```

It calls the method on each instance `where` selects and yields one `CimMethodResult` per call:
`class_name`, `method_name`, `instance_path` (the instance's relative WMI path), `return_value` and
`out_parameters`. A static method (`StdRegProv.GetStringValue`) runs once, on the class, and its
`instance_path` is the class name; it takes no `where`. Unsigned integers are reported unsigned (WMI
hands a `uint32` such as `0xFFFFFFFF` over as `-1`).

**Read-only by construction.** WMI marks no method as read-only, and a `Get`/`Is` name is only a
convention, so pwshpy keeps a fixed allowlist (`pwshpy.domain.cim_methods.READ_ONLY_CIM_METHODS`)
and refuses every other method with `CimMethodNotAllowedError` when `invoke_cim_method` is called,
before WMI is contacted. There is no switch to bypass it; a new method is added to the list in a
reviewed change, once a real call shows it changes nothing. Names match in any case, and the
namespace may use `/` or `\`.

| Namespace                                       | Class                     | Methods                                                                                                                                       |
|-------------------------------------------------|---------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------|
| `root/cimv2/Security/MicrosoftVolumeEncryption` | `Win32_EncryptableVolume` | `GetConversionStatus`, `GetLockStatus`, `GetKeyProtectors`, `GetKeyProtectorType`, `GetProtectionStatus`, `GetEncryptionMethod`, `GetVersion` |
| `root/cimv2/Security/MicrosoftTpm`              | `Win32_Tpm`               | `IsReady`, `IsOwned`, `IsActivated`, `IsEnabled`, `IsEndorsementKeyPairPresent`, `GetDictionaryAttackParameters`, `GetCapLockoutInfo`         |
| `root/cimv2`                                    | `Win32_Process`           | `GetOwner`, `GetOwnerSid`                                                                                                                     |
| `root/default`                                  | `StdRegProv` (static)     | `GetStringValue`, `GetDWORDValue`, `EnumKey`, `EnumValues`                                                                                    |

Readers that return secret material change nothing but are left out on purpose: the BitLocker
recovery password (`GetKeyProtectorNumericalPassword`), external keys and key packages, and
`Win32_Tpm.GetOwnerAuth`.

**A non-zero `ReturnValue` is data, not an exception.** It is the method's own answer for that
one instance, as `Invoke-CimMethod` reports it: `GetKeyProtectorType` on a volume without BitLocker
answers `0x80310008` (FVE_E_NOT_ACTIVATED), a locked volume answers its own code, and the other
volumes still answer. Check `return_value == 0` before reading `out_parameters`. What raises is a
call WMI could not make at all: a namespace, class or method that cannot be read, a refused call
(`NativeAccessDeniedError`; BitLocker needs an elevated process), or an argument that does not fit
(`NativeCallError`).

**Arguments** are passed by name in `arguments` (any case) as `str`, `int` or `bool`, and each is
checked against the parameter's CIM type: a decimal `str` fits an integer (range-checked), `"true"` or
`"false"` a boolean. An error message names the argument, never its value, because some values
identify secrets (a key protector ID). A protector ID belongs to one volume, so select that volume:

```python
for vol in ps.get_cim_instance("Win32_EncryptableVolume", namespace=BL):
    one = "DeviceID = '{}'".format(vol.properties["DeviceID"].replace("\\", "\\\\"))  # WQL doubles a backslash
    found = ps.invoke_cim_method("Win32_EncryptableVolume", "GetKeyProtectors", namespace=BL, where=one).first()
    if found is None or found.return_value != 0:
        continue
    for pid in found.out_parameters.get("VolumeKeyProtectorID") or []:
        kind = ps.invoke_cim_method(
            "Win32_EncryptableVolume",
            "GetKeyProtectorType",
            namespace=BL,
            where=one,
            arguments={"VolumeKeyProtectorID": pid},
        ).first()
```

## Deadlines and long waits

Calls that can wait take a `timeout` in seconds. For `exec` and `get_windows_update` it must be above 0
and at most 2147483 (about 24 days); any other value raises `ValueError`. What running out of it raises
depends on the call:

- `OperationTimeoutError` (its `.timeout` holds the limit; CLI exit 110): `exec`, `start_service`,
  `stop_service`, `restart_service`, `get_windows_update`, `wait_process`, `resolve_dns_name`,
  `download_file`, `invoke_web_request` and `invoke_rest_method` (whose `timeout`, default 30 s,
  bounds each connect and each read, not the whole transfer), and on Linux the local-account verbs
  (`new_local_user`, `remove_local_user`, `enable_local_user`, `disable_local_user`,
  `new_local_group`, `remove_local_group`, `add_local_group_member` and
  `remove_local_group_member`), whose shadow-utils commands it bounds together, 30 s by default:
  each command gets what is left, and the one running when it passes is killed (Windows accepts
  their `timeout` and does not use it: the calls are synchronous). When `new_local_user` already
  created the account and a later step fails or times out, `disabled=True` still locks it within a
  fixed 5 s grace, and the error names what was done (created, password set or not, locked or not).
- `PowerShellError`: the hosted .NET calls `ps.run`, `ps.cmdlet` and the wrappers over it
  (`get_ad_user`, `get_ad_group`, `get_ad_computer`, `get_mailbox`, `get_az_vm`,
  `get_az_resource_group`); the pipeline is stopped. Their `timeout` defaults to `None`, no limit.
- Nothing: `test_connection` returns a `ConnectionTest` with `reachable=False` and the reason in
  `error`.

`exec`, `wait_process` and `resolve_dns_name` wait without a limit when `timeout` is `None` (their
default), and `ps.elevate(wait=True)` takes no `timeout`: it waits for the elevated child without a
limit. `OperationTimeoutError` subclasses `NativeCallError`, so catch it first to tell "ran out of
time" from "refused" or "could not start":

```python
from pwshpy import NativeCallError, OperationTimeoutError, ps

try:
    ps.stop_service("wuauserv", timeout=60)
except OperationTimeoutError as exc:
    print(f"still stopping after {exc.timeout}s")  # the stop WAS issued; the service is on its way
except NativeCallError as exc:
    print(f"refused: {exc}")
```

- **Services:** `start_service`, `stop_service` and `restart_service` wait until the service settles
  (default 30 s) and raise `OperationTimeoutError` after the control was issued, on Windows and
  Linux alike. On Windows `restart_service` gives the stop and the start a full `timeout` each, so it
  can take twice as long, and a stop that times out leaves the start unsent. On Linux a start or restart whose unit settles in systemd's `failed` state raises
  `NativeCallError` naming the unit's `Result` (`exit-code`, `signal`, `timeout`, ...); a
  `Type=oneshot` unit that ran and ended inactive has succeeded and reads `Stopped`. `stop_service(name, wait=False)` issues the stop and returns the state right after
  it, typically `StopPending`, for a service that takes long to stop. On Windows a start that meets
  `StopPending`, or a stop (also with `wait=False`) that meets `StartPending`, first waits for the
  service to settle within the same `timeout`; if it does not, `OperationTimeoutError` is raised
  without the control having been sent.
- **Programs:** `exec(argv, timeout=...)` kills the program when the time is up; the output it wrote
  so far is not returned. `exec(argv, wait_tree=True)` waits, like `Start-Process -Wait`, until the
  program and every process it started have exited, and `timeout` then covers and kills the whole
  tree. What counts as the tree on each OS is in
  [Power Tools](power-tools.md#waiting-for-the-whole-process-tree-wait_treetrue-like-start-process--wait).
  On macOS (and any POSIX system other than Linux) `wait_tree=True` starts the program in a new
  session, so it has no controlling terminal.
- **Processes and names:** `wait_process(pid, timeout=...)` raises it when the process is still
  running at the deadline (the process is left running), and `resolve_dns_name(name, timeout=...)`
  when the lookup has not answered (the lookup is abandoned and ends when the OS resolver returns).
- **Windows Update:** `get_windows_update(criteria=..., timeout=300.0)` runs the search in a child
  process that is killed when the time is up. The search starts on the first iteration and
  returns its whole result before the first record, so `.take(n)` does not shorten it.

The Windows Update search child is started with the `spawn` method, which re-imports the script that
called it. A script that uses `get_windows_update` must therefore keep its top level under a
`__main__` guard; without one the child fails at bootstrap and the call raises `NativeCallError`
("worker exited without a result"):

```python
from pwshpy import ps


def main() -> None:
    for update in ps.get_windows_update(timeout=600):
        print(update.kb_article_ids, update.title)


if __name__ == "__main__":
    main()
```

On the CLI an `OperationTimeoutError` exits 110 (see [CLI Reference](cli-reference.md#exit-codes)).
The other timeouts exit 1: `pwshpy run`, `pwshpy cmdlet` and the module shortcuts (`get_ad_user`,
...) with `--timeout` raise `PowerShellError`.

## Errors

A failure of either backend raises a subclass of `PwshPyError`, all exported from `pwshpy`. A wrong
argument can raise a standard exception instead: `ValueError` for a value out of range (a `timeout`, an
image `index` below 1, a folder name `get_known_folder` does not know), `pydantic.ValidationError` (a
`ValueError` too) for a `TaskPrincipal`, trigger or `TaskSettings` that breaks its rules, and `TypeError`
for a `json_body` that cannot be written as JSON.

- `NativeCallError` - a wrapped native/OS failure, a `strict=True` listing that cannot read an item,
  or `ProcessResult.check()` on a nonzero exit. `.hresult` holds the failure's unsigned 32-bit
  HRESULT when the native error carried one (a pywin32 COM or Win32 error, or a Windows `OSError`
  mapped as `HRESULT_FROM_WIN32`), else `None`; `.dbus_error_name` holds the error name of a
  D-Bus error reply (systemd, Secret Service), such as `org.freedesktop.systemd1.NoSuchUnit`, else
  `None`. Branch on these, never on the localized message.
  - `NativeAccessDeniedError` - a call refused for lack of rights (`E_ACCESSDENIED`, `EACCES`,
    `EPERM`, psutil `AccessDenied`, a systemd D-Bus `AccessDenied` or the
    `InteractiveAuthorizationRequired` a non-root caller gets for `stop_service` where polkit is
    installed, and a Secret Service D-Bus `AccessDenied` or `InteractiveAuthorizationRequired`). It
    is also a `PermissionError`, so `except PermissionError` (and `except OSError`) catches it;
    `errno` holds the POSIX code when the failure carried one. A refusal pwshpy reads only from a
    message or an exit status is a plain `NativeCallError`: a non-zero exit of a shadow-utils
    command.
  - `OperationTimeoutError` - a call ran out of its `timeout` (`.timeout` holds the limit).
  - `ResponseTooLargeError` - an `invoke_web_request` / `invoke_rest_method` body was longer than
    the `max_bytes` the caller passed (`.limit` holds it); at most `max_bytes + 1` bytes were read
    and nothing was kept, an error answer returned under `skip_http_error_check=True` included.
  - On an HTTP error status: `invoke_web_request` and `invoke_rest_method` raise
    `NativeCallError` for any status urllib does not follow (a refused 3xx such as a redirect
    loop, 304, 4xx, 5xx), as `Invoke-WebRequest` does, naming the status and the first 200
    characters of the body; pass `skip_http_error_check=True` (pwsh's `-SkipHttpErrorCheck`) to get
    such an answer back (`invoke_rest_method` parses its body; an empty or whitespace-only body,
    such as a 304's, gives None, where `Invoke-RestMethod` returns the body text). `download_file`
    always raises for one. A redirect to a scheme other than `http`/`https` raises before anything
    connects to it, whatever `skip_http_error_check` says.
  - `ElevationDeclinedError` - the UAC prompt or sudo's password was refused by `ps.elevate()`,
    or sudo granted root but cached no credential for the command (sudoers `timestamp_timeout=0`):
    on POSIX `ps.elevate()` asks once with `sudo -v`, checks with `sudo -n -v` and runs the command
    under `sudo -n`, so sudo never prompts a second time. A user sudo lets run the current Python
    without a password (a `NOPASSWD` rule) is asked nothing: `ps.elevate()` first asks `sudo -n` to
    run that interpreter and, when it may, runs the command under `sudo -n` straight away (an
    explicit `executable=` other than the current interpreter is not probed).
- `ElevationDirectoryError` - on Windows, before any prompt: `ps.elevate()` was called from, or given, a
  directory on a `net use` drive, or it would relaunch a script on such a drive while
  `EnableLinkedConnections` is not set. The message names the UNC path.
- `ElevationRequiredError` - `ps.require_elevation()` in a process that is not elevated.
- `PowerShellError` - `ps.run` met a PowerShell error, a hosted call failed or ran out of its
  `timeout`, or `ps.get_command` found no such command.
- `FeatureUnavailableError` - a .NET call without the `[full]` extra, the PowerShell 7.6 assemblies
  or the .NET 10 runtime.
- `PlatformUnsupportedError` - a Windows-only call off Windows, a service, scheduled-task, event-log,
  ACL or credential-store call on macOS, a scheduled-task input the running OS has no analog for,
  `KnownFolder.PROGRAMS` on Linux or macOS, or `ps.get_win_event` on Linux without the `[journald]` extra (see the
  [install page](https://github.com/bitranox/pwshpy/blob/master/INSTALL.md)).
- `ConfigurationError` - invalid configuration, scheduled-task inputs that contradict each other,
  a shortcut value a `.lnk` cannot store exactly, an enum argument naming no member (or `UNKNOWN`
  for a write: `set_service`, `set_item_property`), a `newline` that is not a `LineEnding`, a
  `max_bytes` / `max_output_bytes` that is not a whole number `>= 1`, or a `delay_seconds` of
  `restart_computer` / `stop_computer` outside 0 to 315360000; each is raised before
  anything is written, sent or started.
- `PackError` - a script could not be packed or unpacked.
- `CimMethodNotAllowedError` - `ps.invoke_cim_method` was asked for a method outside the read-only
  allowlist; raised by the call itself, before WMI is contacted.

On the native side there is no terminating-vs-non-terminating distinction and no `-ErrorAction Stop` to
remember. `ps.cmdlet` and the wrappers over it are the exception: they return a cmdlet's
non-terminating errors in the result's `.errors` (`.had_errors` tells), where `ps.run` raises.

Four listings skip an item they cannot read and log a WARNING naming it: `get_service` (a unit),
`get_scheduled_task` (a folder or task), `get_volume` (a volume whose usage cannot be read) and
`get_child_item(recurse=True)` (the contents of a folder below the path you named). Pass `strict=True`
to raise a `NativeCallError` instead, for example when "not listed" must mean "does not exist". (On
Windows a drive with no medium in it is left out of `get_volume` without a warning, in both modes.) The
path you name in `get_child_item` always raises when it cannot be listed.

Catch a subclass before its parent (`NativeAccessDeniedError`, `OperationTimeoutError`, `ResponseTooLargeError` and `ElevationDeclinedError` before `NativeCallError`):

```python
from pwshpy import NativeAccessDeniedError, NativeCallError, ps

try:
    entries = ps.get_acl("/opt/locked/file").to_list()
except NativeAccessDeniedError:
    print("not allowed to read it; ask again elevated")
except NativeCallError as exc:
    print(f"failed: {exc} (HRESULT {exc.hresult})")
```

## All methods

Every method of `ps`. The parameters after `*` are keyword-only, and `Pipeline[X]` is a lazy pipeline of
`X` records. `help(ps.get_service)` prints the types and the errors of a method, and
`ServiceInfo.model_fields` the fields of a record.

### Processes, programs and the computer

| Method                                                                                                     | Returns                   | Notes                                                                                                                                                                 |
|------------------------------------------------------------------------------------------------------------|---------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `get_process()`                                                                                            | `Pipeline[ProcessInfo]`   | every OS                                                                                                                                                              |
| `stop_process(pid, *, force=False)`                                                                        | None                      | asks the process to end (`SIGTERM`), kills it with `force=True`; Windows terminates it either way. Returns once the signal is sent                                    |
| `wait_process(pid, *, timeout=None)`                                                                       | `int` or None             | the exit code; None when the process is already gone or its code cannot be read                                                                                       |
| `exec(argv, *, cwd=None, timeout=None, env=None, input_text=None, wait_tree=False, max_output_bytes=None)` | `ProcessResult`           | runs an argv list, never a shell line. `.check()` on the result raises on a nonzero exit; output beyond `max_output_bytes` per stream is dropped and `.truncated` set |
| `get_uptime()`                                                                                             | `SystemUptime`            | every OS                                                                                                                                                              |
| `get_computer_info()`                                                                                      | `ComputerInfo`            | every OS                                                                                                                                                              |
| `get_current_identity()`                                                                                   | `CurrentIdentity`         | the account of this process, from its token                                                                                                                           |
| `environment()`                                                                                            | `Pipeline[EnvVar]`        | the variables of this process                                                                                                                                         |
| `restart_computer(*, delay_seconds=0, force=True)`                                                         | None                      | Windows only; `force` closes programs with unsaved work                                                                                                               |
| `stop_computer(*, delay_seconds=0, force=True)`                                                            | None                      | Windows only; `force` as above                                                                                                                                        |
| `get_hotfix()`                                                                                             | `Pipeline[Hotfix]`        | Windows only                                                                                                                                                          |
| `get_windows_update(*, criteria="IsInstalled=0 and Type='Software'", timeout=300.0)`                       | `Pipeline[WindowsUpdate]` | Windows only; searches, never installs                                                                                                                                |

### Files and folders

| Method                                                                                                                                                    | Returns                    | Notes                                                                                         |
|-----------------------------------------------------------------------------------------------------------------------------------------------------------|----------------------------|-----------------------------------------------------------------------------------------------|
| `get_child_item(path, *, recurse=False, strict=False)`                                                                                                    | `Pipeline[FileSystemItem]` | `recurse=True` walks the tree without following links to folders                              |
| `get_item(path)`                                                                                                                                          | `FileSystemItem`           | raises `NativeCallError` for a missing path                                                   |
| `test_path(path)`                                                                                                                                         | `bool`                     | a path that cannot be checked is False, with a WARNING                                        |
| `get_content(path, *, encoding="utf-8")`                                                                                                                  | `str`                      | the whole file                                                                                |
| `get_content_lines(path, *, encoding="utf-8")`                                                                                                            | `Pipeline[str]`            | line by line, each with its line end                                                          |
| `new_item(path, *, item_type=FileItemType.FILE)`                                                                                                          | `FileSystemItem`           | `item_type` is a `FileItemType`; missing parent folders are created, an existing item is kept |
| `copy_item(source, destination, *, recurse=False)`                                                                                                        | None                       | a folder needs `recurse=True` and is merged into an existing `destination`                    |
| `move_item(source, destination)`                                                                                                                          | None                       | moves or renames                                                                              |
| `remove_item(path, *, recurse=False)`                                                                                                                     | None                       | a folder that is not empty needs `recurse=True`                                               |
| `write_text(path, text, *, encoding="utf-8", newline=LineEnding.LF, bom=False)`                                                                           | `Path`                     | `newline` is a `LineEnding`; returns the path                                                 |
| `write_text_stream(path, chunks, *, encoding="utf-8", newline=LineEnding.LF, bom=False)`                                                                  | `Path`                     | the same, chunk by chunk                                                                      |
| `write_records(path, records, *, jsonl=True)`                                                                                                             | `Path`                     | JSON Lines, or one JSON array with `jsonl=False`                                              |
| `get_volume(*, strict=False)`                                                                                                                             | `Pipeline[DiskUsage]`      | the mounted filesystems                                                                       |
| `get_known_folder(folder)`                                                                                                                                | `Path` or None             | `folder` is a `KnownFolder` or its value                                                      |
| `get_windows_image(path, *, index=None)`                                                                                                                  | `Pipeline[WindowsImage]`   | every OS                                                                                      |
| `new_shortcut(path, *, target, arguments=(), working_directory=None, icon=None, icon_index=0, description=None, run_as_administrator=False, force=False)` | `ShortcutInfo`             | Windows only                                                                                  |
| `get_shortcut(path)`                                                                                                                                      | `ShortcutInfo`             | Windows only                                                                                  |

### Permissions

| Method                                                             | Returns              | Notes                                                                                                                                                                                             |
|--------------------------------------------------------------------|----------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `get_acl(path)`                                                    | `Pipeline[AclEntry]` | Windows and Linux                                                                                                                                                                                 |
| `add_acl_ace(path, trustee, rights, *, access_type=AceType.ALLOW)` | None                 | `rights` is a Win32 access mask on Windows and `rwx` bits (4, 2, 1) on Linux. `trustee` is a SID or account name on Windows, `user:NAME` or `group:NAME` on Linux, where only allow entries exist |
| `remove_acl_ace(path, trustee, *, access_type=None)`               | None                 | `access_type=None` removes all entries of the trustee                                                                                                                                             |
| `set_owner(path, owner)`                                           | None                 | Windows and Linux; the group stays as it is on Linux                                                                                                                                              |

### Network

| Method                                                                                                                              | Returns                   | Notes                                                               |
|-------------------------------------------------------------------------------------------------------------------------------------|---------------------------|---------------------------------------------------------------------|
| `get_net_tcp_connection()`                                                                                                          | `Pipeline[NetConnection]` | every OS                                                            |
| `get_net_udp_endpoint()`                                                                                                            | `Pipeline[NetConnection]` | every OS                                                            |
| `get_net_adapter()`                                                                                                                 | `Pipeline[NetAdapter]`    | every OS                                                            |
| `get_net_ip_address()`                                                                                                              | `Pipeline[NetIpAddress]`  | every OS                                                            |
| `resolve_dns_name(name, *, timeout=None)`                                                                                           | `Pipeline[DnsRecord]`     | one record per address                                              |
| `test_connection(host, *, port=443, timeout=5.0)`                                                                                   | `ConnectionTest`          | a TCP connect; does not raise when the host is unreachable          |
| `invoke_web_request(url, *, method="GET", headers=None, body=None, timeout=30.0, skip_http_error_check=False, max_bytes=None)`      | `WebResponse`             | `http` and `https` only                                             |
| `invoke_rest_method(url, *, method="GET", headers=None, json_body=None, timeout=30.0, skip_http_error_check=False, max_bytes=None)` | the parsed JSON           | None for an empty body                                              |
| `download_file(url, dest, *, chunk_size=65536, timeout=30.0)`                                                                       | `Path`                    | returns the path; a transfer that breaks off leaves no partial file |

### Services, scheduled tasks and the event log

| Method                                                                                                                     | Returns                       | Notes                                                                                                                        |
|----------------------------------------------------------------------------------------------------------------------------|-------------------------------|------------------------------------------------------------------------------------------------------------------------------|
| `get_service(*, strict=False)`                                                                                             | `Pipeline[ServiceInfo]`       | Windows and Linux (systemd), like the rest of this group unless noted                                                        |
| `start_service(name, *, timeout=30.0)`                                                                                     | `ServiceInfo`                 | returns the state after the start                                                                                            |
| `stop_service(name, *, timeout=30.0, wait=True)`                                                                           | `ServiceInfo`                 | returns the state after the stop                                                                                             |
| `restart_service(name, *, timeout=30.0)`                                                                                   | `ServiceInfo`                 | returns the state after the restart                                                                                          |
| `set_service(name, start_type)`                                                                                            | `ServiceInfo`                 | `start_type` is a `ServiceStartType`; Linux takes `AUTOMATIC` and `DISABLED` only                                            |
| `get_scheduled_task(folder_path="\\", *, task_name=None, strict=False)`                                                    | `Pipeline[ScheduledTaskInfo]` | `folder_path` counts on Windows only                                                                                         |
| `register_scheduled_task(task_path, *, program, arguments="", description="", principal=None, triggers=(), settings=None)` | `ScheduledTaskInfo`           | creates or replaces the task                                                                                                 |
| `unregister_scheduled_task(task_path)`                                                                                     | None                          | deletes the task                                                                                                             |
| `enable_scheduled_task(task_path)`                                                                                         | `ScheduledTaskInfo`           | returns the new state                                                                                                        |
| `disable_scheduled_task(task_path)`                                                                                        | `ScheduledTaskInfo`           | returns the new state                                                                                                        |
| `start_scheduled_task(task_path)`                                                                                          | None                          | starts it now, without waiting for its end                                                                                   |
| `stop_scheduled_task(task_path)`                                                                                           | None                          | stops the running task                                                                                                       |
| `get_win_event(log_name)`                                                                                                  | `Pipeline[EventLogEntry]`     | newest first. A channel on Windows; on Linux a unit (`sshd`), or `System` for the whole journal, with the `[journald]` extra |
| `clear_event_log(log_name, *, backup_path=None)`                                                                           | None                          | Windows only; `backup_path` saves the log first                                                                              |

### Local accounts

The two `get_` methods work on every OS, the others on Windows and Linux.

| Method                                                                                             | Returns                | Notes                                                         |
|----------------------------------------------------------------------------------------------------|------------------------|---------------------------------------------------------------|
| `get_local_user()`                                                                                 | `Pipeline[LocalUser]`  |                                                               |
| `new_local_user(name, *, password="", full_name="", description="", disabled=False, timeout=30.0)` | `LocalUser`            | on Linux `description` is used only when `full_name` is empty |
| `remove_local_user(name, *, timeout=30.0)`                                                         | None                   |                                                               |
| `enable_local_user(name, *, timeout=30.0)`                                                         | `LocalUser`            | returns the new state                                         |
| `disable_local_user(name, *, timeout=30.0)`                                                        | `LocalUser`            | returns the new state                                         |
| `get_local_group()`                                                                                | `Pipeline[LocalGroup]` |                                                               |
| `new_local_group(name, *, description="", timeout=30.0)`                                           | `LocalGroup`           | Linux has no group description and ignores `description`      |
| `remove_local_group(name, *, timeout=30.0)`                                                        | None                   |                                                               |
| `add_local_group_member(group, member, *, timeout=30.0)`                                           | None                   |                                                               |
| `remove_local_group_member(group, member, *, timeout=30.0)`                                        | None                   |                                                               |

### Registry and CIM (Windows only)

| Method                                                                                              | Returns                     | Notes                                                                          |
|-----------------------------------------------------------------------------------------------------|-----------------------------|--------------------------------------------------------------------------------|
| `get_item_property(key)`                                                                            | `Pipeline[RegistryValue]`   | the values of a key such as `HKLM/SOFTWARE/Example`; `/` and `\` both separate |
| `registry_keys(key)`                                                                                | `Pipeline[RegistryKey]`     | the direct subkeys                                                             |
| `set_item_property(key, name, data, value_type)`                                                    | `RegistryValue`             | `value_type` is a `RegistryValueType`                                          |
| `remove_item_property(key, name)`                                                                   | None                        | deletes one value                                                              |
| `new_registry_key(key)`                                                                             | `RegistryKey`               | creates missing parent keys too                                                |
| `remove_registry_key(key, *, recursive=False)`                                                      | None                        | a key with subkeys needs `recursive=True`                                      |
| `get_cim_instance(class_name, *, where=None, namespace="root/cimv2")`                               | `Pipeline[CimInstance]`     | `where` is a WQL condition                                                     |
| `invoke_cim_method(class_name, method_name, *, where=None, namespace="root/cimv2", arguments=None)` | `Pipeline[CimMethodResult]` | read-only methods only                                                         |

### Credentials and elevation

| Method                                                             | Returns              | Notes                                                                                     |
|--------------------------------------------------------------------|----------------------|-------------------------------------------------------------------------------------------|
| `get_credential(username=None, *, prompt="Password: ", target="")` | `Credential`         | asks on the terminal; `.secret.get_secret_value()` gives the password                     |
| `save_credential(target, username, secret)`                        | `Credential`         | Windows Credential Manager, or the Secret Service keyring on Linux; overwrites            |
| `load_credential(target)`                                          | `Credential` or None | None when nothing is stored under `target`                                                |
| `delete_credential(target)`                                        | None                 | nothing stored raises `NativeCallError` on Windows and is no error on Linux               |
| `is_elevated()`                                                    | `bool`               | administrator on Windows, root elsewhere                                                  |
| `require_elevation()`                                              | None                 | raises `ElevationRequiredError` when not elevated                                         |
| `elevate(argv=None, *, executable=None, cwd=None, wait=True)`      | `int` or None        | 0 when already elevated, else the exit code of the elevated child; None with `wait=False` |

### Packing a script

| Method                                                    | Returns        | Notes                                                                                                                                      |
|-----------------------------------------------------------|----------------|--------------------------------------------------------------------------------------------------------------------------------------------|
| `pack_script(entry, dest=None, *, options=PackOptions())` | `PackedScript` | `options` is a `PackOptions(include=(), with_packages=(), root=None, force=False, format=RunnerFormat.AUTO, elevate=False, min_uv="auto")` |
| `unpack_script(source, dest, *, force=False)`             | `PackedScript` | restores the sources; `force=True` overwrites existing files                                                                               |

### Hosted PowerShell

These run in the hosted .NET engine. Install it with the `[full]` extra, see the
[install page](https://github.com/bitranox/pwshpy/blob/master/INSTALL.md).

| Method                                             | Returns              | Notes                                                                  |
|----------------------------------------------------|----------------------|------------------------------------------------------------------------|
| `run(script, *, timeout=None)`                     | `list`               | the output objects of a script; a PowerShell error raises              |
| `cmdlet(name, *args, timeout=None, **params)`      | `PSInvocationResult` | one cmdlet with bound parameters: `ps.cmdlet("Get-Item", Path="/opt")` |
| `get_command(name)`                                | `CommandInfo`        | a command's parameters                                                 |
| `get_ad_user(*, timeout=None, **params)`           | `PSInvocationResult` | `Get-ADUser`; needs the ActiveDirectory module                         |
| `get_ad_group(*, timeout=None, **params)`          | `PSInvocationResult` | `Get-ADGroup`; needs the ActiveDirectory module                        |
| `get_ad_computer(*, timeout=None, **params)`       | `PSInvocationResult` | `Get-ADComputer`; needs the ActiveDirectory module                     |
| `get_mailbox(*, timeout=None, **params)`           | `PSInvocationResult` | `Get-Mailbox`; needs the Exchange module                               |
| `get_az_vm(*, timeout=None, **params)`             | `PSInvocationResult` | `Get-AzVM`; needs the Az.Compute module                                |
| `get_az_resource_group(*, timeout=None, **params)` | `PSInvocationResult` | `Get-AzResourceGroup`; needs the Az.Resources module                   |

## Building your own facade

`ps` is `build_ps()`, built once at import: `build_ps()` returns a fresh `Ps` facade wired with the
same native adapters. The CLI's own helpers are exported too: `get_config()` returns the layered
configuration the CLI reads (see [CONFIG.md](../CONFIG.md)), and `print_info()` prints the package
metadata `pwshpy info` shows.
