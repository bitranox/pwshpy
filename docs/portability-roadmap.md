# Portability Roadmap: making the Windows-only surface cross-OS

[Back to the README](../README.md) | see also [Backends & Platforms](backends-and-platforms.md)

**Goal:** one script that runs unchanged on Windows and Linux. A large part of pwshpy is already
portable (below); this roadmap tracks moving the Windows-only subsystems onto their *honest* Linux
mechanisms - systemd / D-Bus / journald / stdlib - never a shelled-out `systemctl | parse` fake,
because text-scraping a subprocess is the exact thing pwshpy exists to avoid.

## Ground rules (decided)

- **Native, not subprocess.** Talk to systemd/journald over D-Bus or their libraries, read accounts
  from `pwd`/`grp`. The one accepted exception is account *mutation* (`useradd` et al.), which has no
  stable native API - it goes through `ps.exec` (shell-free argv), documented as such.
- **D-Bus lib:** `jeepney` (pure-Python, zero external deps), a base dependency on Linux only
  (`jeepney; sys_platform == 'linux'`), exactly like `pywin32` is Windows-only.
- **Platform dispatch** lives in composition/`build_ps`: pick the win32 adapter on Windows, the
  systemd/journald/posix adapter on Linux, else an adapter that raises `PlatformUnsupportedError`.
  Same pattern the psutil-portable vs win32-Windows split already uses.
- **Identity is locale-invariant on both.** Windows -> SID; Linux -> uid/gid. Never a localized name.
- **Lossy maps are documented, not hidden.** Where the Windows and Linux models differ, pick a
  canonical mapping and write down the edges (same discipline as `docs/locale-and-identity.md`).
- **Verification:** the pure mapping functions are `os_agnostic` unit tests; the live D-Bus / journald
  / sudo paths are `local_only` + Linux-only and must be run on a real Linux box (or CI's ubuntu lane)
  before they ship. No blind Linux code.

## Already portable today (the shipping core)

Processes, TCP connections, UDP endpoints, network adapters, IP addresses, volumes, uptime, DNS
resolve, TCP reachability, env vars, the whole filesystem subsystem, `exec`, `write_text` /
`write_text_stream` / `write_records`, `get_content_lines`, `download_file`, `invoke_web_request` /
`invoke_rest_method`, `pack_script` / `unpack_script`, `is_elevated`, `require_elevation`,
`get_credential` (the prompt), `get_computer_info`, `get_current_identity`, `get_known_folder` and
`get_windows_image` (it reads the WIM file itself). These are the same bytes on Windows, macOS, and
Linux now.

## Build order

Ranked value / (1 - risk). Read sides need no root and verify in CI, except the live journald read,
which is `local_only`; mutating verbs need a root Linux box (like the Windows mutating tests need a
throwaway Windows VM).

1. **Event log -> journald** (read) - **DONE** (`journald.py`, streaming, verified live on Linux).
2. **Local users/groups -> pwd/grp + shadow-utils** (read + mutating) - **DONE** (`posix_accounts.py`
   read; `posix_account_control.py` mutation via useradd/usermod/groupadd/gpasswd, verified live as root).
3. **Services -> systemd** (read + mutating) - **DONE** (`systemd_services.py`, D-Bus; read + start/stop/restart/enable/disable verified live on a root scratch unit).
4. **Scheduled tasks -> systemd timers** (read + mutating) - **DONE** (`systemd_timers.py`, D-Bus;
   read lists `.timer` units with principal and run info, register writes a oneshot service plus a
   `.timer` for its triggers, run/unregister, enable/disable a `.timer`; verified live on root
   scratch units).
5. **`elevate()` relaunch -> sudo** - **DONE** (sudo relaunch; verified on Linux).
6. **Credential store -> Secret Service** - **DONE** (`secret_service.py`, D-Bus, plain algorithm;
   save/load/delete verified live against gnome-keyring; locked/absent keyring gives a clear error).
7. **ACLs -> POSIX ACLs** (read + mutating) - **DONE** (`posix_acl.py`, kernel ACL xattr + chown;
   `AclEntry` redesigned with `kind`/`permissions`; read cross-checked against `getfacl`, mutate
   verified live).

---

## 1. Event log -> journald  `get_win_event`  [read: DONE]

- **Status:** implemented in `adapters/native/journald.py`, dispatched by platform in `build_ps`,
  verified live on Linux (streams the real System journal newest-first). Needs `systemd-python`.
- **Gotcha (recorded):** `lib_log_rich` registers an empty stub `systemd`/`systemd.journal` in
  `sys.modules` (its optional-journald handling) that has no `Reader` and shadows the real package;
  the adapter's `_load_journal` evicts the stub and imports the real one (lib_log_rich keeps its own
  reference, so it is unaffected).
- **Mechanism:** `systemd.journal.Reader` (python-systemd) - a cursor you seek + iterate, so it fits
  the memory-bounded streaming discipline exactly (no read-all). Filter with `add_match(...)`.
- **Field map -> `EventLogEntry`:** `__REALTIME_TIMESTAMP` -> `time_created` (normalized to aware
  UTC); `PRIORITY` -> `level` (an entry with no `PRIORITY` counts as 6, info); `SYSLOG_IDENTIFIER`,
  else `_SYSTEMD_UNIT`, else `_COMM` -> `provider_name`; `_HOSTNAME` -> `machine_name`; `_UID` ->
  `user_id`; `MESSAGE` -> `message`; `log_name` is the name the caller passed. journald has no stable
  numeric id (its identity is the string cursor), so `record_id` and `event_id` are 0. `_PID` and
  other journal fields are not carried.
- **`PRIORITY` -> `EventLevel`:** 0-2 (emerg/alert/crit) -> CRITICAL; 3 (err) -> ERROR; 4 (warning)
  -> WARNING; 5-6 (notice/info) -> INFORMATION; 7 (debug) -> VERBOSE; any other value -> UNKNOWN.
- **Log-name arg:** `"System"`, `"*"` or an empty string reads the whole journal. Any other name is a
  unit filter, `add_match(_SYSTEMD_UNIT=...)`, with `.service` appended when the name has no dot:
  `get_win_event("sshd")` matches `sshd.service`, `get_win_event("nginx.service")` matches as given.
- **Dep:** `systemd-python`, from the optional `[journald]` extra; reading the journal through
  `jeepney` is not viable. Linux-only. **Privilege:** the whole system journal is readable by root and members of `systemd-journal`, `adm` or `wheel` (per journalctl(1)); anyone else reads only their own journal files.

## 2. Local users/groups -> pwd/grp + shadow-utils  `get_local_user` / `get_local_group` + verbs  [DONE]

- **Status:** read in `adapters/native/posix_accounts.py`, mutation in
  `adapters/native/posix_account_control.py`, both dispatched by platform in `build_ps`. Read verified
  live (58 users / 103 groups, root at uid 0); the mutating verbs verified live on a root scratch
  user + group (`tests/test_posix_account_controller.py`).
- **Read mechanism (stdlib, no dep):** `pwd.getpwall()` / `grp.getgrall()`.
- **`LocalUser` map:** `pw_name` -> `name`; `pw_uid` -> `sid` (the canonical id, the Linux "SID");
  the first comma-separated field of `pw_gecos` -> `full_name`; `description` is empty. `enabled`
  is inferred from the login shell alone (not `/usr/sbin/nologin`, `/sbin/nologin`, `/bin/false`,
  `/usr/bin/false`, `/dev/null` or empty), since the password lock lives in root-only `/etc/shadow`.
  `pw_dir` and `pw_shell` are not carried.
- **`LocalGroup` map:** `gr_name` -> `name`; `gr_gid` -> `sid`; `description` is empty. Members
  (`gr_mem`) are not carried.
- **Carry the uid/gid as the canonical id field** (mirrors carrying the SID on Windows) so scripts
  match on the number, not a name.
- **Mutation (shell-free argv, the documented exception - no stable native account API):**
  `useradd` (+ `chpasswd` for the password) / `userdel` / `usermod -L/-U` for enable-disable,
  `groupadd`/`groupdel`, `gpasswd --add/--delete` for membership. Needs root. The returned record is
  read back from `pwd`/`grp`, with `enabled` set to the value the verb applied (the real lock state
  is in root-only `/etc/shadow`). A POSIX group has no description, so `new_local_group`'s is ignored.

## 3. Services -> systemd  `get_service` + start/stop/restart/set  [DONE]

- **Status:** implemented in `adapters/native/systemd_services.py` (read `iter_services` +
  `SystemdServiceController`), dispatched by platform in `build_ps`. Verified live: the read path on
  Linux, the mutating verbs on a root scratch unit (`tests/test_systemd_controller.py`: start->Running,
  stop->Stopped, enable->Automatic, disable->Disabled over real D-Bus).
- **D-Bus:** object `/org/freedesktop/systemd1`, interface `org.freedesktop.systemd1.Manager`.
- **Read** (`iter_services`): two passes, as for timers. First the loaded services from `ListUnits()`
  (filter to `.service`, skipping LoadState `not-found` / `masked` unless the unit still runs), with
  `GetUnitFileState(name)` for
  the start type; then the service unit files `ListUnits` did not report (`ListUnitFilesByPatterns`, or
  `ListUnitFiles` on systemd < 230), because a stopped, disabled service is unloaded and `ListUnits`
  omits it - Get-Service lists a stopped service. Each is read through `LoadUnit`, its start type from
  the file listing; masked files, aliases, templates and a file `LoadUnit` reads as `not-found` are
  skipped, vendor units under `/usr/lib` are listed. **Mutate:** `StartUnit(name,"replace")` / `StopUnit` / `RestartUnit`;
  `EnableUnitFiles([name],false,false)` / `DisableUnitFiles([name],false)`; then `Reload()`. Each verb
  polls `ActiveState` until the unit settles, then returns its `ServiceInfo`.
- **`ActiveState` -> `ServiceState`:** active->RUNNING, inactive/failed/maintenance->STOPPED,
  activating->START_PENDING, deactivating->STOP_PENDING, reloading/refreshing->CONTINUE_PENDING; a
  state systemd adds later reads as UNKNOWN.
- **`UnitFileState` -> `ServiceStartType`:** enabled/enabled-runtime->AUTOMATIC,
  disabled/masked/masked-runtime->DISABLED, static/indirect/generated/transient/linked/linked-runtime->
  MANUAL (documented fuzz); any other state (alias, bad, one systemd adds later) reads as UNKNOWN, and
  a unit with no unit file (an empty `UnitFileState`) has no start type (`None`).
- **`ServiceInfo` gaps:** `service_type` is Windows-shaped and left `None` on Linux (Optional);
  `can_pause_continue` is `False`. **Scope:** system units (system bus); user units later.
- **Gotcha (recorded):** a stopped unit *unloads*, so `GetUnit` then errors "not loaded". The
  settle poll reads `inactive` from that, while the post-mutation `ServiceInfo` resolves the unit with
  `LoadUnit` so its description survives the unload. And jeepney's `Properties.Get` returns the
  D-Bus variant as a `(signature, value)` tuple that must be unwrapped, and names an error reply's
  message-type `error` (lowercase) - both cost a live-test round to catch.
- **Privilege:** start/stop/enable need polkit/root (like Windows needs admin).

## 4. Scheduled tasks -> systemd timers  `get_scheduled_task` + verbs  [DONE]

- **Status:** implemented in `adapters/native/systemd_timers.py`, dispatched by platform in
  `build_ps`, verified live (read unprivileged; the mutating verbs on root scratch units in
  `tests/test_systemd_task_controller.py`).
- **Model:** a scheduled task = a `.timer` unit (the schedule) triggering a `.service` unit (the work).
- **Read** (`iter_timers`): two passes. First the loaded timers from `ListUnits()` (filter to `.timer`,
  skipping LoadState `not-found` / `masked` unless the unit still runs); then the timer unit files
  `ListUnits` did not report
  (`ListUnitFilesByPatterns`, or `ListUnitFiles` on systemd < 230), because a disabled or
  not-yet-started timer is unloaded and `ListUnits` omits it - Get-ScheduledTask lists a disabled task.
  Masked files, aliases and templates are skipped; vendor timers under `/usr/lib` are listed. State from
  ActiveState + enablement from the UnitFileState (`static` counts as enabled: it cannot be disabled
  and it runs); description from the unit. Marshals to the same `ScheduledTaskInfo`.
- **Unit lookup:** units are resolved with `LoadUnit`, never `GetUnit`, which answers only for loaded
  units (a fresh boot timer, a disabled timer and a finished oneshot are unloaded, and `GetUnit` would
  read every field as a default). `LoadUnit` also answers for a name with no unit file, with an object
  whose LoadState is `not-found`; that reads as unknown, not as systemd's defaults (`User` `""` = root).
- **Run info:** `last_run_time` is the later of the timer's `LastTriggerUSec` and the triggered service's
  `ExecMainStartTimestamp`, so an on-demand `run` counts as a run (as Windows' LastRunTime does), while a
  `Persistent=` trigger that survived a reboot still shows; `next_run_time` is `NextElapseUSecRealtime`.
- **Mutate:** `register` writes an oneshot `.service` under `/etc/systemd/system` (on demand, matching
  the Windows on-demand `Register-ScheduledTask`) and, with triggers, a `.timer`; then `Reload`,
  `EnableUnitFiles`, `Reload` again (as `systemctl enable` does, so no unit is left "changed on disk"),
  and `StartUnit` only for a calendar timer. `enable` follows the same order (`EnableUnitFiles`, `Reload`,
  then `StartUnit` unless the timer is boot-relative); `run`/`stop` = `StartUnit`/`StopUnit` of the
  service; `disable` = `StopUnit` + `DisableUnitFiles` of the `.timer`; `unregister` stops + removes the
  files pwshpy wrote, recognised by `X-PwshPy=` in `[Unit]` (never a vendor unit under /lib, nor an
  unmarked file in /etc), and `register` refuses a name another unit already holds.
- **Read-back fields:** `user_id` is the triggered service's `User=` as a decimal uid (`"0"` for root, `""`
  when it cannot be read or resolved); `last_task_result` is the service's exit status, `128 + signal`
  when killed, None while it runs or if it never ran; `run_level` is always None.
- **Principal map (lossy, documented):** no principal or SYSTEM -> root (no `User=`), where Windows
  runs a principal-less task as the interactive caller; a decimal uid -> `User=<uid>`. Any other SID,
  any `logon_type`, and `run_level=HIGHEST` for a non-root uid -> `PlatformUnsupportedError` (no
  Linux meaning).
- **Trigger map:** once -> `OnCalendar=YYYY-MM-DD HH:MM:SS UTC`; daily with `every_days=1` ->
  `OnCalendar=*-*-* HH:MM:SS UTC` (a calendar spec has no start date, so it runs from today even
  when `at` lies ahead); boot -> `OnBootSec=<seconds>s`; every timer gets `AccuracySec=1s`.
  `every_days` above 1, a logon trigger (a user unit fires when the user manager starts, not at each
  logon), and boot mixed with calendar triggers in one task -> `PlatformUnsupportedError`.
- **Settings map:** `stop_if_going_on_batteries=True`, any `multiple_instances` but IgnoreNew, and
  IgnoreNew with a daily trigger -> `PlatformUnsupportedError`; the full table is in
  [Library & Pipeline](library-usage.md#task-settings).
- **The gotcha (recorded):** an on-demand oneshot **cannot be "disabled"** on systemd - a mask symlink
  cannot shadow the unit file we wrote in `/etc` (`/etc` outranks `/run`, and a persistent mask
  path-collides). So enable/disable are timer-only and raise a clear error for an on-demand task;
  "runnable/not" is not a systemd concept for a static unit.
- **The boot-timer gotcha (recorded):** systemd fires an `OnBootSec=` whose offset is already past
  the moment the timer starts, so `register` and `enable` only enable a timer with a boot-relative
  part (it starts at the next boot via timers.target); starting it would run the job at once.
- **`TaskState` map:** active timer -> READY, and an inactive timer that is enabled (or static) ->
  READY too (an enabled but not yet started boot timer); activating -> QUEUED; an inactive timer
  that is not enabled, a deactivating or a failed one -> DISABLED; any other state -> UNKNOWN; an
  on-demand service is RUNNING while executing else READY.
- **Privilege:** system units need root (like the Windows verbs need admin); user timers are future work.

## 5. `elevate()` relaunch -> sudo  [DONE]

- **Status:** implemented in `adapters/native/elevation.py` (`_sudo_relaunch`), dispatched inside
  `elevate` by platform; verified on Linux (root -> no-op returns 0; the sudo argv build is unit-tested).
- `is_elevated()` / `require_elevation()` were **already portable** (euid 0). Only the *relaunch* was
  Windows-only (UAC).
- **Linux relaunch (as built):** `sudo` only, no `pkexec`, and no `exec`: the elevated program runs
  as a child process with the same argv and cwd, and `elevate()` returns its exit code (or None with
  `wait=False`). When the relaunched program is the current interpreter, a silent `sudo -n` probe
  first checks whether sudo runs it without a password (a `NOPASSWD` rule); if so nothing is asked.
  Otherwise `sudo -v` asks for the password and `sudo -n -v` checks that sudo cached the credential.
  A refused or interrupted prompt, or a sudo that cached nothing (`timestamp_timeout=0`), raises
  `ElevationDeclinedError`. The child then runs as `sudo -n <executable> <argv>`, so sudo never
  prompts a second time. **Testable logic:** building the argv is `os_agnostic`; the prompt needs a
  Linux TTY.

## 6. Credential store -> Secret Service  `save`/`load`/`delete_credential`  [DONE]

- **Status:** implemented in `adapters/native/secret_service.py`, dispatched by platform in
  `build_ps`, verified live against gnome-keyring (save/load/delete round-trip; locked and absent
  keyrings give a clear error, not a crash).
- **Mechanism:** freedesktop.org Secret Service over D-Bus (gnome-keyring / kwallet) on the **session
  bus**, driven directly with **jeepney** (no `secretstorage`, no `cryptography`). An item's secret,
  label and attributes map onto the `Credential` / `SecretStr` model; items are scoped by the
  attributes `{application: pwshpy, target: <target>}` and carry `username` as an attribute.
- **Plain algorithm, no crypto:** the session (`OpenSession("plain", ...)`) sends the secret
  unencrypted over the per-user unix socket - same trust boundary as the process - so no DH key
  exchange and no `cryptography` dependency. gnome-keyring accepts it.
- **Headless / locked caveat (handled):** no keyring daemon, no session bus, or a locked default
  collection that would need an interactive unlock prompt -> a clear `NativeCallError`, never a
  silently dropped secret. (A `keyctl` kernel-keyring fallback could come later.)
- `get_credential` (the prompt) is already portable.

## 7. ACLs -> POSIX ACLs  `get_acl` + verbs  [DONE]

- **Status:** implemented in `adapters/native/posix_acl.py`, dispatched by platform in `build_ps`.
  Read cross-checked entry-for-entry against `getfacl`; add/remove ACE + set_owner verified live on
  a temp file (hermetic, so the tests also run in CI's ubuntu lane, skipping if the fs lacks ACLs).
- **Mechanism (stdlib, no dep):** the kernel's binary `system.posix_acl_access` extended attribute
  via `os.getxattr` / `os.setxattr`, plus the mode bits via `os.stat` and `os.chown` for the owner -
  the same structures `getfacl`/`setfacl` use, parsed/packed directly (no `pylibacl`, no subprocess).
- **The redesign (no lie):** `AclEntry` gained `kind` (:class:`AclEntryKind`: TRUSTEE on Windows;
  OWNER / USER / OWNING_GROUP / GROUP / MASK / OTHER on POSIX) and `permissions` (the POSIX `rwx`
  string; empty on Windows, where the raw `rights` mask is authoritative because Windows rights do
  not reduce to `rwx`). POSIX ACLs are allow-only, so `access_type` is always ALLOW there.
- **Mutation semantics:** `trustee` is `user:NAME` / `group:NAME` (bare = user), `rights` uses the
  low 3 bits as `rwx`, a deny ACE is rejected, and the mask is recomputed on every change (dropped
  when the last named entry is removed). A file with no extended ACL reads back its three base
  entries synthesized from the mode.
- **Privilege:** editing a file's ACL needs to own it (or CAP_FOWNER); `set_owner` to another user
  needs root - like the Windows verbs need admin / SeRestorePrivilege.
- **macOS:** not supported. `os.getxattr` exists on Linux only, so the facade refuses `get_acl` and
  the three verbs with `PlatformUnsupportedError` before any adapter call.

---

## Not portable - stay Windows-only

All but the last have no honest Linux analog.

- **Registry** (`get_item_property`, `registry_keys`, the mutating verbs) - Linux config is files,
  not a hive. No port.
- **CIM / WMI** (`get_cim_instance`, `invoke_cim_method`) - no WMI on Linux. The classes people actually query (CPU, memory,
  disks, net) are already covered by the portable `get_process` / `get_volume` / `get_net_*` commands.
  A general port would be a per-class scavenger hunt across `/proc`, `/sys`, and D-Bus system services;
  not worth faking.
- **Hotfixes** (`get_hotfix`) - `dpkg -l` / `rpm -qa` is "installed packages", not "OS patches". Weak
  analog; if wanted, expose a separate `get_package` rather than pretend it is Get-Hotfix.
- **Windows Update search** (`get_windows_update`) - it asks the Windows Update agent which Microsoft
  updates apply, with KB ids, MSRC severity and update categories. A Linux package manager's list of
  upgradable packages is a different source with different identity, so it would be the same weak
  analog as `get_hotfix`. Raises `PlatformUnsupportedError` off Windows.
- **Clearing an event log** (`clear_event_log`) - reading is portable (`get_win_event` reads
  journald), but journald has no per-log clear: `journalctl --vacuum-*` trims archived journal files
  of the whole journal by age or size. No port.
- **Shortcuts** (`get_shortcut`, `new_shortcut`) - a `.lnk` is a Windows shell file format. A
  freedesktop `.desktop` launcher is a different format with different fields (no icon index, an
  `Exec` line with its own quoting rules), so writing one under the same verb would be a different
  feature behind a familiar name. Both verbs raise `PlatformUnsupportedError` off Windows. (Known
  folders are portable: `get_known_folder` follows .NET's own Linux and macOS rules.)
- **Restart and shutdown** (`restart_computer`, `stop_computer`) - they run Windows' `shutdown`. Off
  Windows both raise `PlatformUnsupportedError`; use `sudo shutdown` there.

## Testing model

| Layer                                                            | Marker                                 | Where it runs                           |
|------------------------------------------------------------------|----------------------------------------|-----------------------------------------|
| Pure mapping (priority->level, ActiveState->state, uid handling) | `os_agnostic`                          | anywhere, including the Windows dev box |
| Live read (pwd-grp / ListUnits)                                  | `os_linux`                             | a Linux box or CI ubuntu                |
| Live read of the journal                                         | `os_linux` + `local_only`              | a Linux box with the `[journald]` extra |
| Mutating (start/stop, useradd, register timer)                   | `mutating` + `local_only` + `os_linux` | a throwaway root Linux box              |

Isolate the D-Bus / journald / sudo I/O behind the pure mapping functions so the untested-on-Windows
surface is as small as possible.
