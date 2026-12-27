# Quick Start

[Back to the README](../README.md) | **Prev:** [Why pwshpy](why-pwshpy.md) | **Next:** [Library & Pipeline](library-usage.md)

[Install pwshpy](../INSTALL.md) first.

Using Claude Code? pwshpy also ships a `using-pwsh` skill - install it with
`/plugin marketplace add bitranox/pwshpy` then `/plugin install pwshpy@pwshpy`. Full details in
[The included Claude Code skill](#the-included-claude-code-skill) below.

## The CLI in 30 seconds

```bash
pwshpy --version
pwshpy get_process --jsonl | head -20          # stream running processes as JSON lines
pwshpy get_volume                                # human table of mounted filesystems
pwshpy get_net_tcp_connection --json | jq '.[] | select(.status == "LISTEN")'
pwshpy resolve_dns_name example.com --jsonl
pwshpy test_connection example.com -p 443 --timeout 3
pwshpy info                                      # resolved package metadata
```

Every native record command shares three output modes:

- `--jsonl` : one JSON record per line; **stays lazy end to end** (`... --jsonl | head` stops early).
- `--json` : a single JSON array (also streamed; an error after records were streamed leaves the
  array unterminated, so check the exit code).
- *(default)* : a human-readable rich table (soft-capped at 1000 rows; use `--jsonl` past that).

## The library in 30 seconds

```python
from pwshpy import ps

for proc in ps.get_process().where(lambda p: p.name == "python").take(5):
    print(proc.pid, proc.name, proc.status.value)
```

`from pwshpy import ps` gives you the whole surface. Read on:

- **[Library & Pipeline](library-usage.md)** : typed records, the lazy pipeline, and the memory model.
- **[Power Tools](power-tools.md)** : self-elevation, `exec`, predictable file I/O, the credential vault, .NET cmdlet binding.
- **[CLI Reference](cli-reference.md)** : the full command surface and configuration commands.
- **[Porting from PowerShell](../COMMANDS.md)** : the cmdlet-by-cmdlet translation table.

## More of the surface, in one line each

Each of these is one call in Python and one command on the CLI. [COMMANDS.md](../COMMANDS.md) has the
full cmdlet-by-cmdlet table.

```bash
# Get-WindowsImage without DISM, on any OS: the images inside a .wim (or a split .swm part)
pwshpy get_windows_image install.wim --jsonl
pwshpy get_windows_image install.wim --index 6

# Invoke-CimMethod, read-only methods only: BitLocker status, TPM readiness (any other is refused)
pwshpy invoke_cim_method Win32_EncryptableVolume GetConversionStatus \
    --namespace root/cimv2/Security/MicrosoftVolumeEncryption --jsonl
pwshpy invoke_cim_method Win32_Tpm IsReady --namespace root/cimv2/Security/MicrosoftTpm --jsonl

# a Windows Update search that cannot hang: read-only, killed after --timeout (then exit 110)
pwshpy get_windows_update --timeout 600 --jsonl

# a scheduled task with a principal, a run level and triggers (Task Scheduler or systemd timers)
pwshpy register_scheduled_task '\NightlyBackup' --program 'C:\Tools\backup.exe' \
    --run-as local_system --run-level highest --daily 2026-11-01T03:00:00+01:00 --at-boot

# New-ScheduledTaskSettingsSet: start on battery, stop after 72 hours, ignore a start while it runs
pwshpy register_scheduled_task '\Repair' --program 'C:\Tools\repair.exe' \
    --run-as local_system --run-level highest --allow-start-if-on-batteries \
    --execution-time-limit 72:00:00 --multiple-instances ignorenew

# Stop-Service -NoWait: issue the stop and return at once (typically StopPending)
pwshpy stop_service --no-wait wuauserv

# Start-Process -Wait: wait for the installer AND every process it started, kill the tree on timeout
pwshpy exec --wait-tree --timeout 3600 -- setup.exe /quiet

# whoami /user, read from the process token (never from USERNAME)
pwshpy get_current_identity --jsonl

# "not listed" must mean "does not exist": fail on a task it cannot read instead of skipping it
pwshpy get_scheduled_task --strict --jsonl

# [Environment]::GetFolderPath on any OS: the real Desktop, even when it was redirected to OneDrive
pwshpy get_known_folder Desktop

# a desktop shortcut whose arguments keep their quoting (Windows); the argv goes after --
pwshpy new_shortcut 'C:\Users\alice\Desktop\Tool.lnk' --target 'C:\Tools\uv.exe' \
    -- tool run --exclude-newer "7 days" mytool
```

The same in Python:

```python
from datetime import datetime, timedelta, timezone

from pwshpy import BootTrigger, DailyTrigger, KnownFolder, OperationTimeoutError, TaskPrincipal, TaskSettings, ps

images = ps.get_windows_image("install.wim").to_list()  # typed WindowsImage records
ps.stop_service("wuauserv", wait=False)  # returns the state right after the stop
try:
    ps.exec(["setup.exe", "/quiet"], wait_tree=True, timeout=3600).check()
except OperationTimeoutError as exc:  # the whole tree was killed
    print(f"setup still running after {exc.timeout}s")
ps.register_scheduled_task(
    "\\NightlyBackup",
    program="C:\\Tools\\backup.exe",
    principal=TaskPrincipal.system(),  # SYSTEM, elevated
    triggers=[DailyTrigger(at=datetime(2026, 11, 1, 3, tzinfo=timezone(timedelta(hours=1)))), BootTrigger()],
    settings=TaskSettings(allow_start_if_on_batteries=True, execution_time_limit=timedelta(hours=4)),
)
desktop = ps.get_known_folder(KnownFolder.DESKTOP)  # a Path, or None when there is no such folder
if desktop is not None:  # Windows: the arguments are an argv list, stored with their quoting intact
    ps.new_shortcut(desktop / "Tool.lnk", target="C:\\Tools\\uv.exe", arguments=["tool", "run", "mytool"])
```

A script can branch on the exit code without parsing stderr, for example **77** for a declined
elevation, **110** for a timeout and **13** (5 on Windows) for missing rights. The full table is in the
[CLI Reference](cli-reference.md#exit-codes).

## The included Claude Code skill

pwshpy ships a `using-pwsh` Claude Code skill so an AI agent reaches for pwshpy instead of writing,
issuing, or debugging PowerShell. The repo is its own plugin marketplace - install the skill into any
project:

```bash
/plugin marketplace add bitranox/pwshpy      # add this repo as a marketplace
/plugin install pwshpy@pwshpy                 # install the plugin (the using-pwsh skill)
```

Then an agent asked to run a PowerShell command, port a `.ps1`, or list OS objects will use pwshpy -
typed records, clean JSON, real exit codes and exceptions - and fall back to `ps.cmdlet("Verb-Noun",
**params)` (the `[full]` extra) for any cmdlet without a native wrapper. The same skill is also
mirrored in the central [bitranox-skills](https://github.com/bitranox/bitranox-skills) marketplace as
`coding-python-pwshpy` (`/plugin marketplace add bitranox/bitranox-skills`).

## Any entry point works

```bash
pwshpy info
python -m pwshpy info    # in an environment that has pwshpy
```

To run it once without installing it, use the `uvx` line on the
[installation page](https://github.com/bitranox/pwshpy/blob/master/INSTALL.md#try-it-without-installing).
