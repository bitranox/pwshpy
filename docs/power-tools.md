# Power Tools

[Back to the README](../README.md) | **Prev:** [Library & Pipeline](library-usage.md) | **Next:** [CLI Reference](cli-reference.md)

Focused helpers that fix long-standing PowerShell / Windows pain points. Each returns typed data,
raises real Python exceptions, and works from the same `ps` facade.

## Self-elevation (no `Start-Process -Verb RunAs` boilerplate)

Checking for admin and relaunching elevated is normally a `WindowsPrincipal` / `IsInRole` /
`Start-Process -Verb RunAs` ritual that loses your working directory and arguments. pwshpy makes it
one call, and the elevated child keeps your cwd and argv:

```python
ps.is_elevated()  # bool - cross-platform (Windows token / POSIX euid 0)
ps.require_elevation()  # raises ElevationRequiredError if not admin (an honest #Requires)
ps.elevate()  # relaunch THIS process elevated (UAC / sudo), preserving cwd + argv
```

The full signature is `ps.elevate(argv=None, *, executable=None, cwd=None, wait=True)`. With no
arguments it relaunches this invocation (a console-script or frozen executable, `python -m package`
or `python script.py`); `argv` replaces the arguments, `executable` the program (given alone, it
gets the current `sys.argv`), and `cwd` the working directory. It returns `0` at once when the
process is already elevated (nothing is launched), the elevated child's exit code when `wait` is
true, and `None` right after the launch when `wait=False`.

On Linux and macOS a user sudo lets run the relaunch's own program without a password (a
`NOPASSWD` sudoers rule) is asked nothing: `sudo -n` is first asked to run that program (the current
Python for `ps.elevate()`, `/bin/sh` for a `.sh` runner, and for a `.ps1` the relaunch's whole
command, `/bin/sh` with the stub that gives root's pwsh root's own home and then the running `pwsh`,
see below), silently, and when it may,
the command runs as `sudo -n <command>` at once. Probing the very program keeps a rule for some other
program only from passing the check and then refusing the command; for a `.ps1` that includes a rule
naming only `pwsh`, whose user is asked for the password. An explicit `executable=` and a frozen
build are never probed (only a Python can be run to do nothing), so they start at `sudo -v` below, and
a `NOPASSWD` user can be asked. sudo's default
`verifypw=all` is why the check comes first: `sudo -v` wants a password unless every sudoers rule of
the user is `NOPASSWD`, so beside Ubuntu's `%sudo` rule it asks for one the command does not need.
Otherwise the password is asked by `sudo -v` first, and only then is the command run, as
`sudo -n <command>`. sudo exits 1 when it refuses, which is also an ordinary exit code, so asking
separately is what lets a refusal be told apart from the command's own result. The `-n` means sudo is
never asked to prompt a second time: after the prompt, `sudo -n -v` checks that sudo cached the
credential, and a setup that caches nothing (`timestamp_timeout=0` in sudoers) is declined like a
refused prompt (`ElevationDeclinedError`, exit 77 from `pwshpy --elevate`) instead of asking again.

On Windows `ps.elevate()` and `pwshpy --elevate` refuse a directory on a `net use` drive before any prompt
(`ElevationDirectoryError`, exit 70 from the CLI), naming the drive's UNC path. Windows would run the elevated
child from that path, with or without `EnableLinkedConnections`, and from a UNC directory an elevated `cmd.exe`
works in `C:\Windows` instead and a bare program name can run an executable on the share as administrator.
Change to a local path, or to the UNC path if you mean it: a process already there, or an explicit UNC `cwd=`,
is not refused. A remembered drive that is currently disconnected is not refused, because Windows then answers
with no share to name; it gets the prompt.

A script on a `net use` drive, started from a local directory, is refused the same way when
`EnableLinkedConnections` is not set: the elevated process has no such drive letter, so it would ask for consent
and then fail to open the script. With that policy set and the machine rebooted since, the letter is there and the
script runs; set but not yet rebooted, it gets the prompt and then returns exit 2. A program on the drive is not
refused in either case: Windows hands the elevated process its UNC path, so a console-script `.exe`
or a `python.exe` running a local script there runs from the share, and the prompt names a network drive as its source. Only the script
of this process's own start is judged: an `argv` that differs from `sys.argv` and a `python -m` start are not.

A refused prompt raises `ElevationDeclinedError`, a `NativeCallError` subclass, so a caller can carry on
unelevated after a refusal and still treat any other failure as one. On Windows that is a declined UAC
prompt; on Linux and macOS it is any `sudo -v` that does not grant root - a wrong password, an
interrupted prompt, or a user sudo does not allow:

```python
from pwshpy import ElevationDeclinedError, ps

try:
    code = ps.elevate()  # the elevated copy's exit code once it ends
except ElevationDeclinedError:
    code = None  # the person said no: run unelevated and say so
```

```bash
pwshpy is-elevated              # prints "elevated"/"not elevated"; exit 0 if admin, 1 if not
pwshpy is-elevated -q && pwshpy clear_event_log Application   # gate a privileged step
pwshpy --elevate clear_event_log Application                  # relaunch elevated if needed
```

`clear_event_log` empties the log for good; `--backup PATH` exports it to a file first. It is
Windows-only.

When the prompt is refused, `pwshpy --elevate` exits 77 (`EX_NOPERM` from `sysexits.h`) and writes a
line starting `pwshpy: elevation declined` to stderr, so a caller can tell a refusal from the
relaunched command's own failure. The packed runners below do the same for `--pwshpy-elevate` and
`-PwshPyElevate`, with the same no-password check and the same single prompt: `sudo -v`, then
`sudo -n -v`, then the relaunch under `sudo -n`, so a `timestamp_timeout=0` setup exits 77 rather than prompting twice (on a POSIX
host without `sudo` they exit 127 instead, a missing tool rather than a refusal). A command that itself exits 77 still looks the same by exit code alone; the stderr line
is what tells them apart. The `.sh` runner starts that relaunch as a child of its shell rather than
replacing itself with it, so sudo's `timestamp_type=ppid` finds the credential the prompt cached; a
signal sent to the runner's process alone therefore does not reach sudo and the relaunched
script, while one sent to the whole process group (Ctrl-C in a terminal, `timeout`, a systemd stop)
still does.

On Linux and macOS the `.ps1` runner's `-PwshPyElevate` relaunch starts root's `pwsh` with root's own
home, as `sudo -n /bin/sh -c <stub> pwshpy-relaunch <home> <pwsh> -NoProfile -File <runner> ...`: the
home is the one the passwd database records for root, and the stub is fixed text in the runner (the
home reaches it as an argument, never as code). Inside sudo's environment the stub records the home
variables sudo passed (`HOME`, the XDG directories, `NETRC`, `UV_CREDENTIALS_DIR`, `TMPDIR`, `TMP`,
`TEMP`) in the hand-over (`PWSHPY_PACK_CALLER_<NAME>`, and unsets the record of each one sudo did not
pass), points `HOME`, `XDG_CACHE_HOME`, `XDG_CONFIG_HOME` and `XDG_DATA_HOME` at root's home, unsets
`PSModulePath` so pwsh computes its default below that home, and starts pwsh. So root's pwsh neither
creates root-owned files in the caller's `~/.cache/powershell` nor has the caller's PowerShell module
directory in its module path, not even where sudoers keeps `HOME` and `PSModulePath` (`env_keep`, or
`env_reset` turned off). The packed script still sees
the home variables sudo passes: root's `HOME` under a default sudo, the caller's where sudoers keeps
`HOME` or turns `env_reset` off; `PSModulePath` is root pwsh's own default.
When the passwd database names no home for root, or there is no `/bin/sh`, the run stops with exit
code 70 and a line starting `pwshpy: cannot elevate:`, before sudo is asked anything; it never unsets
`HOME` instead, under which pwsh takes a fixed directory below `/tmp` for its home that any account
can create first. A `pwsh` you start with `sudo` yourself, outside the runner, still does both under
the `HOME` sudo keeps.

## Who am I: the token, not `USERNAME`

`$env:USERNAME` / `$env:USERDOMAIN` describe the logon environment, not the token: inside a SYSTEM
scheduled task they name the computer account (`DOMAIN\HOST$`) while the process runs as
`S-1-5-18`. `ps.get_current_identity()` reads the process token instead, like `whoami /user`:

```python
me = ps.get_current_identity()
me.sid  # "S-1-5-18" under SYSTEM; the effective uid ("0" for root) on POSIX
me.is_system  # SID S-1-5-18 / euid 0
me.elevated, me.integrity_level  # token elevation + IntegrityLevel (None on POSIX)
me.account  # "DOMAIN\\name" - display only, localized for built-in accounts
```

Match on `sid` (or `WellKnownSid.LOCAL_SYSTEM`), never on the name. CLI: `pwshpy get_current_identity
--jsonl`.

## `ps.exec` - run a program without the quoting / `$LASTEXITCODE` traps

An argv list (no shell, no quoting hell), an exit code that is **always** set, and stderr as plain
data, never mistaken for a terminating error:

```python
r = ps.exec(["git", "status", "--short"], cwd="/repo")
r.exit_code  # always populated
r.stdout, r.stderr  # captured text
r.check()  # raises NativeCallError on a nonzero exit (opt-in "stop on error")
```

The result also carries `argv` and `duration_s`. `input_text=` is written to the program's stdin.
`env=` is the program's whole environment, not an addition to yours (on Windows only `SYSTEMROOT` is
added when you leave it out): pass `{**os.environ, "NAME": "value"}` to add a variable.

`timeout=` takes seconds in `(0, 2147483]` (the longest wait every OS can honour); anything else,
NaN included, raises `ValueError` before the program starts. A run that outlives `timeout=` is
killed and raises `OperationTimeoutError` (its `.timeout` holds the limit), a subclass of the `NativeCallError` a missing or unstartable program raises: catch
`OperationTimeoutError` first to tell the two apart. The output the program wrote before it was
killed is not returned; the error carries the message and `.timeout` only. A program that runs and
exits nonzero is no error: the result holds its `exit_code` until you call `.check()`.

`max_output_bytes=N` keeps only the first `N` bytes of each of stdout and stderr; the rest is read
and discarded, so the program never blocks on a full pipe, and `r.truncated` is True when either
stream was cut (a UTF-8 character split by the cap is dropped). The default `None` captures
everything. A value that is not a whole number `>= 1` (`0`, a bool, a float) raises
`ConfigurationError` before the program starts:

```python
r = ps.exec(["journalctl", "-b"], max_output_bytes=1_000_000)
r.truncated  # True when stdout or stderr was longer than 1 MB
```

CLI: `pwshpy exec --max-output-bytes N -- PROG ARGS`; the cut shows only in `--json` (the record's
`truncated` field), and `--max-output-bytes 0` is a usage error (exit 2).

CLI: `pwshpy exec -- git status` (put the program after `--` so its flags are not parsed by pwshpy);
`--cwd DIR` runs it in another directory. pwshpy exits with the program's own exit code.
Piped or redirected, the program's stdout and stderr are written as UTF-8 bytes whatever the console
code page (see [CLI Reference](cli-reference.md#portable-record-commands)).
A run that hits `--timeout` exits 110 (ETIMEDOUT) with an `OperationTimeoutError` line on stderr; a
program that cannot start exits 1. A `--timeout` outside `(0, 2147483]` is a usage error (exit 2), and
`nan` exits 22 (87 on Windows), the code for a `ValueError`.

### Waiting for the whole process tree (`wait_tree=True`, like `Start-Process -Wait`)

By default `ps.exec` waits for the program it started, like `subprocess.run`. An installer or
launcher that hands its work to a child (`setup.exe` starting `SetupHost`, a script that starts a
background job) then reads as finished while the work still runs. PowerShell's
`Start-Process -Wait` waits for the whole tree; `wait_tree=True` does the same:

```python
r = ps.exec(["setup.exe", "/quiet"], wait_tree=True, timeout=3600)
```

`ps.exec` then returns only after the program AND every process it started have exited, and
`timeout=` covers that whole wait: on expiry every process in the tree is killed and
`OperationTimeoutError` is raised. A process outside the tree (the "Not waited for" column below) is
not killed. On Windows a process of the tree that still runs 10 s after the kill raises a plain
`NativeCallError` instead. `exit_code` is still the started program's own. The CLI flag is
`pwshpy exec --wait-tree -- setup.exe /quiet`.

What counts as "the tree" depends on what the OS can track:

| OS | Mechanism | Waited for | Not waited for |
|---|---|---|---|
| Windows | A Win32 job object; the program is created suspended and joins the job before it can start anything | Every descendant, `DETACHED_PROCESS` / `CREATE_NEW_PROCESS_GROUP` children included | A child created with `CREATE_BREAKAWAY_FROM_JOB` (allowed, so such a program keeps working) |
| Linux | A helper process that is a child subreaper (`PR_SET_CHILD_SUBREAPER`) and reaps until it has no children | Every descendant, double-forked `setsid` daemons included | Nothing that descends from the program |
| macOS | A helper process that starts the program in a new session and waits until that process group is empty | Descendants that stay in the program's process group (ordinary children, `&` jobs, `nohup`) | A descendant that calls `setsid` or daemonizes: it leaves the group (macOS has no subreaper) |

On every OS, work handed to a service manager (systemd, launchd, the Windows service control
manager, Task Scheduler, an out-of-process COM server) is not a descendant of the program and is
not waited for.

On POSIX the helper is a small stdlib-only script that pwshpy runs with the current interpreter
(`sys.executable -I`); it exists because becoming a subreaper and reaping every child would change
process-wide state of the program that imports pwshpy. With `wait_tree=True` on macOS the program
runs in a new session, so it has no controlling terminal.

Output: stdout and stderr are captured as on the default path, including whatever descendants
write to the pipes they inherited, until the tree is gone. A process outside the tree (the
"Not waited for" column) may still hold those pipes; the result is then returned about two
seconds after the tree exited, with the output read up to that point.

## Windows Update search that cannot hang forever

`IUpdateSearcher.Search` is a synchronous COM call that can sit for 25+ minutes (measured against
an empty update datastore), and nothing inside the process can interrupt it. `ps.get_windows_update`
runs the search in a child process and kills it once `timeout` seconds pass:

```python
from pwshpy import OperationTimeoutError, ps

if __name__ == "__main__":  # required: the search child re-imports this script
    try:
        pending = ps.get_windows_update(timeout=600).to_list()  # IsInstalled=0 and Type='Software'
    except OperationTimeoutError as exc:
        print(f"gave up after {exc.timeout}s")
```

Read-only: only `Search` is called, never Download or Install. `criteria=` takes any WUA search
string and is passed to `IUpdateSearcher.Search` verbatim (`"IsInstalled=1"` lists what is
installed; a malformed string is the agent's error, raised as `NativeCallError` with its HRESULT
on `.hresult`).
The timeout must be in `(0, 2147483]` seconds (`ValueError` otherwise, at the call); the default is
300. The search starts when the pipeline is first iterated, and it is not streamed: the agent returns the whole
result before the first record is yielded, so `.take(n)` or `.first()` does not make it shorter.
A timed-out search raises `OperationTimeoutError` (its `.timeout` holds the limit), a subclass of the
`NativeCallError` a Windows Update agent failure raises (its HRESULT is in the message and in
`.hresult`; an `E_ACCESSDENIED` search raises the subclass `NativeAccessDeniedError`): catch
`OperationTimeoutError` first to tell the two apart.

The child is started with the `spawn` method on every OS, which re-imports the calling script in
the child. A script that calls `get_windows_update` at module level without an
`if __name__ == "__main__":` guard therefore fails in the child at bootstrap, reported at once as
`NativeCallError` ("worker exited without a result"); put the call under the guard (the `pwshpy`
CLI already does).

CLI: `pwshpy get_windows_update --timeout 600 --jsonl` (`--criteria` takes the search string);
a timeout prints one `timed out` line on stderr and exits **110** (ETIMEDOUT).

### Selecting updates by category

Each `WindowsUpdate` record carries its categories twice: `categories` holds the display names,
which the Windows Update agent may localize, and `category_details` holds one `UpdateCategory` per
category, in the same order, with the locale-independent identity:

- `category_id`: the category GUID (`ICategory.CategoryID`), always lower case.
- `type`: the agent's untranslated kind, e.g. `UpdateClassification` or `Product`.
- `name`: the display name (the same text as the matching `categories` entry).

Select by `category_id`, never by `name`, so a script behaves the same on every Windows language.
The classifications most scripts filter on:

| Classification     | `category_id`                          |
|--------------------|----------------------------------------|
| Security Updates   | `0fa1201d-4330-4fa8-8ae9-b877473b6441` |
| Critical Updates   | `e6cf1350-c01b-414d-a61f-263d14d133b4` |
| Definition Updates | `e0789628-ce08-4437-be74-2495b842f43b` |
| Update Rollups     | `28bc880e-0592-4cbf-8f95-c79b17911d5f` |
| Updates            | `cd5ffd1e-e932-4e3a-bf74-18bf0b1bbd83` |

They are Microsoft's
[WSUS Classification GUIDs](https://learn.microsoft.com/en-us/previous-versions/windows/desktop/ff357803(v=vs.85)),
which Microsoft publishes in upper case; pwshpy lower-cases every `category_id`, so compare against
the lower-case form.

```python
from pwshpy import ps

SECURITY_UPDATES = "0fa1201d-4330-4fa8-8ae9-b877473b6441"

if __name__ == "__main__":
    security = (
        ps.get_windows_update(timeout=600)
        .where(lambda u: any(c.category_id == SECURITY_UPDATES for c in u.category_details))
        .to_list()
    )
```

The agent can also filter for you: a `criteria=` of
`"IsInstalled=0 and CategoryIDs contains '0fa1201d-4330-4fa8-8ae9-b877473b6441'"` returns only the
security updates not yet installed (the GUID matches in either case there).

## Predictable, memory-bounded file I/O

No more UTF-16LE-with-a-BOM surprises from `Out-File`; the bytes are identical on every OS and
Python version. And every write path streams, so a huge source never buffers:

```python
ps.write_text("report.txt", text)  # UTF-8, no BOM, LF by default
ps.write_text_stream("out.txt", chunks)  # same defaults, streamed chunk-by-chunk
ps.write_records("procs.jsonl", ps.get_process())  # typed records -> UTF-8 JSONL, one at a time

for line in ps.get_content_lines("huge.log"):  # reads one line at a time (vs whole-file get_content)
    ...
ps.download_file("https://host/big.iso", "big.iso")  # copies to disk in chunks; never buffers the body
```

Those are defaults, not fixed: `write_text` and `write_text_stream` take `encoding="utf-8"`,
`newline=LineEnding.LF` (every CRLF, CR and LF in the text becomes it; pass `LineEnding.CRLF` or
`"\r\n"` for CRLF, `LineEnding.CR` or `"\r"` for CR; any other value raises `ConfigurationError`
before the file is opened) and
`bom=False` (True prepends the encoding's byte-order mark). `write_records` writes one JSON object
per line by default; `jsonl=False` writes a single JSON array instead, still UTF-8 without a BOM.
`download_file` takes `timeout=30.0`, the seconds allowed for the connection and for each read, not for
the whole download (`--timeout` on the CLI), and `chunk_size=65536`, the bytes copied per read. An
existing file is overwritten.

`get_content_lines` keeps each line's line end (`"\n"` after Python's universal-newline
translation), where `Get-Content` strips it, so use `line.rstrip("\n")` when you want the bare
text.

CLI: `pwshpy write_text PATH` (reads stdin), `pwshpy get_content PATH` (streams; `--encoding` names the
file's encoding, default UTF-8; UTF-8 bytes when piped, see [CLI Reference](cli-reference.md#portable-record-commands)), `pwshpy download_file URL
DEST`. `write_text` reads a piped stdin as UTF-8 on every OS, whatever the console code page, which
is what pwsh 7 and pwshpy itself send into a pipe; a leading UTF-8 BOM in the input is dropped. Pass
`--input-encoding cp1252` (or any text encoding name) for a piped source that writes another
encoding. Bytes that are not valid in that encoding stop the command with an error naming
`--input-encoding`, and PATH then holds part of the text before them. A terminal stdin keeps its own
encoding, with or without the option. `--encoding` names the encoding of the file written, `--bom`
writes a byte-order mark and `--crlf` writes CRLF line ends instead of LF.

## Credential vault - typed, secret-safe, unattended-friendly

`get_credential` is the typed `Get-Credential`. The store is portable: the Windows Credential
Manager on Windows (the unattended-safe alternative to a DPAPI file that will not decrypt under
another account) and the freedesktop Secret Service (the desktop keyring, over the session D-Bus) on
Linux. macOS has no Secret Service, so the store calls raise `PlatformUnsupportedError` there. On
Linux, no session bus, no keyring daemon, no default collection or a locked keyring (there is no
headless unlock prompt) raises `NativeCallError`. Deleting a target with nothing stored under it is
a `NativeCallError` on Windows and not an error on Linux. The secret is a `SecretStr` - masked in
repr / JSON / logs:

```python
cred = ps.get_credential("svc")  # non-echoing prompt; without a name it asks for that too
ps.save_credential("prod-db", "svc", cred.secret.get_secret_value())
later = ps.load_credential("prod-db")  # None if absent; secret stays masked
```

`get_credential` also takes `prompt=` (the text shown, `"Password: "`) and `target=`, a label kept on
the returned record; it stores nothing.

CLI: `pwshpy save_credential TARGET USER` (secret from a hidden prompt, never an argv flag),
`pwshpy load_credential TARGET` (secret shown masked), `pwshpy delete_credential TARGET`.

## Ship a script as one file - `ps.pack_script`

Handing a Python tool to another admin normally means "install Python, clone this, make a venv,
pip install, then run it". Packing turns all of that into one file they can just run - a `.ps1` for
Windows or a `.sh` for POSIX: it unpacks itself into a per-user cache, installs `uv` if the machine
has none, runs the script, and exits with the script's own exit code. Nothing needs to be installed
first, not even Python.

The cache is the directory `pwshpy-pack` in `%LOCALAPPDATA%` on Windows, and in `$XDG_CACHE_HOME`, or
`~/.cache` where that is not set, on Linux and macOS; an elevated run has its own (see below). The
environment variable `PWSHPY_PACK_CACHE` names another directory to use in its place. Each packed file
unpacks into a folder of its own there, named after the first 16 hex digits of its payload hash;
`-PwshPyInfo` / `--pwshpy-info` prints the full path.

```python
from pwshpy import ps, PackOptions, RunnerFormat

ps.pack_script("tool.py")  # -> tool.ps1, next to the entry (auto: PowerShell by default)
ps.pack_script("tool.py", "tool.sh")  # -> a POSIX shell runner (auto-detected from the .sh suffix)
ps.pack_script("tool.py", "dist/tool.ps1", options=PackOptions(with_packages=["rich"], force=True))
ps.pack_script("tool.py", "run", options=PackOptions(format=RunnerFormat.SH))  # force .sh regardless of name
ps.pack_script("setup.py", "setup.ps1", options=PackOptions(elevate=True))  # relaunches itself elevated
ps.unpack_script("dist/tool.ps1", "src/")  # edit it and pack again - reads .ps1 OR .sh
```

The how-to-pack choices live on one `PackOptions` value object (`include`, `with_packages`,
`root`, `force`, `format`, `elevate`, `min_uv`), so the call stays `pack_script(entry, dest, options=...)`
rather than a long keyword list. `format` is `RunnerFormat.AUTO` by default (pick from the `-o` extension - `.sh`
gives a shell runner, anything else a `.ps1`); `RunnerFormat.PS1` / `RunnerFormat.SH` force it.

```bash
pwshpy pack tool.py -o dist/tool.ps1        # embed the entry + the local modules it imports
pwshpy pack tool.py -o dist/tool.sh         # a POSIX shell runner instead (auto-detected)
pwshpy pack tool.py -o run --format sh      # force the shell runner for a name without a suffix
pwshpy pack tool.py --include data.json     # for what import analysis cannot see
pwshpy pack tool.py --with rich --force     # add a dependency; overwrite an existing tool.ps1
pwshpy pack app/tool.py --root .            # resolve local imports from here, not from app/
pwshpy pack setup.py --elevate              # a runner that relaunches itself elevated (UAC / sudo)
pwshpy pack tool.py --min-uv 0.13.15        # the oldest uv the runner runs the script with
pwshpy pack tool.py --min-uv none           # any uv the runner finds runs the script
pwshpy unpack dist/tool.sh -o src/          # restore the sources (format sniffed automatically)
```

`pack` and `unpack` refuse to overwrite an existing file without `--force` (exit 1), `unpack` writes
to the current directory without `-o`, and both print the manifest, as JSON with `--json` or `--jsonl`.
A packed file outside the root (the entry's own directory unless `--root` names another) is refused.

**The two runners are the same feature, one per world.** A `.ps1` runs on Windows PowerShell 5.1 and
pwsh 7; a `.sh` runs under **any POSIX `/bin/sh`, not only bash** - dash, busybox ash, macOS `sh`,
bash-as-sh, and regardless of your login shell (zsh, fish, ...) - because the runner is strict POSIX.
Both embed the same sources and the same PEP 723 metadata, so which one you ship is purely which
machine you are shipping to.

**Pack and unpack are cross-OS - the format is about the TARGET, not the host you pack on.** The
whole pipeline is Python (`zipfile`/`tarfile` + base64), so you can build a `.sh` on Windows and a
`.ps1` on Linux, and `unpack` reads either format on either OS (it sniffs zip vs tar - it is never
told the format). Only *running* the artefact needs the matching interpreter on the recipient's box.

The entry and every local module it imports (transitively, including relative imports) are embedded.
The standard library rides along with the interpreter uv provisions, and third-party dependencies
come from the entry's [PEP 723](https://peps.python.org/pep-0723/) block or `--with` - **never**
guessed from an import name, because an import name usually is not a package name (`yaml` is PyYAML,
`cv2` is opencv-python). Imports that are neither stdlib nor local are listed in the manifest, and a
script that imports third-party modules while declaring nothing at all gets a warning.

```python
# /// script
# requires-python = ">=3.12"
# dependencies = ["rich", "httpx"]
# ///
```

With that block, uv resolves the dependencies **and** fetches a matching interpreter on the target
machine, so "no Python installed" is not a problem either.

**The uv found is updated at every start.** uv knows the Python releases that existed when it was
built, so a uv older than the Python the script needs stops with `No download found for request:
cpython-...`. `pack` therefore records a minimum uv version in the runner: by default the version of
the uv that packing machine runs (the `UV` variable uv sets for the programs it runs, else the first
`uv` on `PATH`), set it with `--min-uv X.Y.Z` (`PackOptions(min_uv="0.13.15")`; one or two numbers
are padded with zeros), or record none with `--min-uv none`. When `pack` finds no uv to ask, it
records none and says so on stderr. The runner compares the uv it found with that minimum number by
number, reading the leading `X.Y.Z` of `uv --version` (a build suffix such as `+3` or `-rc.1` does
not count). When the uv it found first is older than the minimum, the runner first looks for one
that is not, further on `PATH` and in the folders uv's installer uses (in an elevated run also
passing the trust rule below, and on Windows in the machine folder it installs uv into), and takes
that one without a line, so an old uv early on `PATH` that cannot update itself (a `uv.exe` copied by
hand into a machine-wide folder) does not make every start install uv again. The runner then runs
`uv self update` once on the uv it took, at every start, and compares again: a uv that already meets
the minimum still gets uv's fixes. That costs a network round trip per start; an
update that changes nothing writes nothing, one that does writes `pwshpy: uv self update brought the
uv at <path> from <old> to <new>`, and a failed one (a uv a package manager installed refuses it, a
machine without internet fails it) writes `pwshpy: uv self update failed (...) for the uv at <path>;
running it as uv <version>` when that uv still meets the minimum. A uv that is then older, or whose
version it cannot read, gets one `pwshpy: uv <version> at <path> is older than <min>, the oldest uv
this script runs with; ...` line, and the runner runs uv's installer, as when no uv is found, and
runs the script with the first uv of the minimum or later the search then finds (in an elevated run
also passing the trust rule below); without one the run stops with exit code 127, naming the version
found, the minimum and the remedy. A uv the installer has just put there is not updated again.
`-PwshPyNoInstallUv` / `--pwshpy-no-install-uv` changes nothing about uv: no update, a uv at or
above the minimum runs (also one found further on, as above), an older one stops the run with 127.
Elevated on Windows the runner keeps uv current in another way, without `uv self update`, described
below. A `-PwshPyUv` / `--pwshpy-uv` path is used as given; a runner with no minimum never asks uv's version
and never updates it. The line that announces an installation goes to stdout from the `.ps1` and to
stderr from the `.sh`, so a caller that captures a `.ps1`'s stdout gets it in front of the script's
output.

On the recipient's side the artefact takes a few switches of its own; everything else is forwarded
to your script untouched. The `.ps1` spells them `-PwshPy...`; the `.sh` spells the same switches
`--pwshpy-...`:

| `.ps1` switch        | `.sh` switch             | Effect                                                                                                                                                                        |
|----------------------|--------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `-PwshPyInfo`        | `--pwshpy-info`          | print the manifest (entry, payload hash, uv args, `git source`, `elevate`, `min uv`, cache dir, file list; both runners print the same eight fields) without running anything |
| `-PwshPyClean`       | `--pwshpy-clean`         | discard the cached extraction and unpack again                                                                                                                                |
| `-PwshPyNoInstallUv` | `--pwshpy-no-install-uv` | fail with exit 127 instead of installing uv; never runs `uv self update` (an older uv fails too)                                                                              |
| `-PwshPyElevate`     | `--pwshpy-elevate`       | relaunch elevated first (UAC on Windows, `sudo` on POSIX); exit 77 if refused; implied by `pwshpy pack --elevate`                                                             |
| `-PwshPyUv PATH`     | `--pwshpy-uv PATH`       | run the uv at this absolute path, no search and no install; exit 64 if relative or empty, 127 if there is none                                                                |
| `-PwshPyVerbose`     | `--pwshpy-verbose`       | name each `PATH` directory an elevated run leaves off uv's `PATH`, with the reason, instead of only their number                                                              |
| `-PwshPyHelp`        | `--pwshpy-help`          | show the artefact's own help                                                                                                                                                  |
| `--`                 | `--`                     | end of the artefact's switches: every word after it goes to your script (see below)                                                                                           |

Details worth knowing:

- **The `.ps1` runs on Windows PowerShell 5.1 and pwsh 7** (any OS); **the `.sh` runs under any
  POSIX `/bin/sh`** - dash, busybox ash, macOS `sh`, bash - not only bash, and independent of your
  login shell.
- **Arguments arrive exactly as typed**, including empty strings, embedded quotes, and unicode. On
  the `.sh` that is free - POSIX `sh` forwards `"$@"` untouched, so it needs no argument shim (a root
  run goes through the generated shim only to return to your directory, see below). On the `.ps1`
  the argument vector travels out of band (because 5.1 re-quotes arguments on their way to a native
  executable), which also protects `-v` / `-d` from binding to `-Verbose` / `-Debug`. One caveat is
  outside pwshpy's reach: `pwsh -File tool.ps1 --path=C:\dir` is split by PowerShell's own
  `-Name:Value` parsing before the script sees it - use `--path C:\dir`, or call `.\tool.ps1` from a
  PowerShell prompt, where it arrives intact.
- **`--` ends the artefact's switches.** Forwarding words you did not write yourself (another
  user's command, a value read from a file, an updater rerunning a command), put `--` in front of
  them: nothing after it is read as a switch, so a forwarded `-PwshPyUv` cannot pick the `uv` and a
  forwarded `-PwshPyClean` or `-PwshPyRelay` (a switch only the elevated relaunch sets) cannot steer
  the run. A `--` that comes before every
  script argument is the artefact's and is not passed on (`-- --` hands the script a leading `--`);
  one after a script argument reaches the script, so `tool a -- b` arrives whole. The `.ps1` reads
  its switches anywhere up to that `--` and in any case; the `.sh` reads them only up to the first
  word that is not one of them, exact case. An elevated relaunch puts its own `--` before your words,
  so the elevated child reads them the same way. PowerShell drops a bare `--` after `&` before the
  script sees it (Windows PowerShell 5.1 and pwsh 7 alike), so from a prompt or a script quote it,
  `& .\tool.ps1 '--' @words`; `pwsh -File tool.ps1 -- ...` passes it on as typed.
- **The script finds its own runner in `PWSHPY_PACK_RUNNER`.** Its `sys.argv[0]` (and `__file__`)
  is its copy in the cache, so a script that starts its runner again (elevated, after an
  update, in a scheduled task) reads the runner's path from this variable: absolute, as the runner
  was started (`.` and `..` resolved, a linked folder kept), on both runners, elevated or not. On
  the `.sh` a `..` that follows a linked folder (`A/link/../tool.sh`) takes that folder's physical
  path, because the shell opens the file the link leads to, and so does a folder whose logical path
  does not exist (`sh ../d/tool.sh` from a linked working folder `~/proj` -> `/srv/r/proj`, where
  `~/d` does not exist), so the path always names the file that runs. The elevated relaunch runs
  the same file and sets it again, so the script sees the file the caller started, never a copy,
  and a value that came with the caller's environment (one packed script started by another) is
  replaced. A runner that cannot name its file removes it: the `.ps1` text piped to
  `Invoke-Expression`, the `.sh` read from stdin or started by a bare name the shell found on PATH
  (`bash tool.sh` with `tool.sh` only on PATH), where `$0` names no file, or when its folder cannot
  be resolved; the run itself goes ahead either way. The `.ps1`
  hands over a plain filesystem path, a UNC path when started from a share; a mapped drive letter
  stays a drive letter. The variable is inherited by every program the script starts.
- **Nothing the `.ps1` hands a program is globbed, on any OS.** pwsh on Linux and macOS expands
  wildcards and a leading `~` in every argument to a native program that is not a quoted literal
  in the source, a variable's value included, so the runner writes each call (`sudo` for
  `-PwshPyElevate`, `uv run`) out as single-quoted literals: a `'*.log'` argument reaches the
  script through the sudo relaunch as `*.log`, a `--with 'pkg[extra]'` reaches uv as given, and a
  cache path holding `?` runs the verified entry, never a sibling directory the pattern matches.
  The `.sh` quotes every expansion (`"$@"`), keeps its list of `--with` arguments in one
  single-quoted word (a `$` or a backtick in a dependency spec is not expanded), and never globs
  its list of packed file names.
- **The `.ps1`'s `-PwshPyElevate` child on Windows is a fresh process.** UAC builds its environment
  from your profile, so variables set only in the calling shell (`PWSHPY_PACK_CACHE` among them) do
  not reach it. It is started with the PowerShell that runs the runner (`powershell.exe` under
  Windows PowerShell 5.1, `pwsh.exe` under pwsh 7) as `-NoProfile -ExecutionPolicy Bypass -File
  runner.ps1 ...`, so the `-Name:Value` caveat above applies to the elevated run even when you
  called the runner from a PowerShell prompt. It runs the script in your current directory, which the
  runner hands it on its command line. An elevated process does not see the drive letters your
  unelevated logon mapped (unless `EnableLinkedConnections` is set), and the runner does not switch
  to the share for you. From a directory on such a drive (`Z:\...`) the child stops with exit code 70
  and `cannot change to the caller's directory`, naming the drive's UNC path; a runner on such a drive
  cannot start at all, and the parent names its UNC path. Change to a local path, or to the UNC path
  if you mean it: from a UNC directory an elevated `cmd.exe` (`shell=True`, `os.system`, a `.bat`)
  works in `C:\Windows` instead, with only a line on stderr, and a program started by bare name can
  be an executable on the share, running as administrator. The child reaches a share with your
  account's own credentials, so a drive mapped with `net use /user:...` does not carry over: a UNC
  directory your account cannot open stops with exit code 70, and a runner there cannot start either.
  Its own console window starts minimized and closes when it exits, so everything it has to say comes back through the parent,
  printed while the child runs (the parent reads the child's relay files ten times a second): the script's stdout and stderr
  on the parent's stdout and stderr, and an error it hits before the script starts (a corrupt
  payload, a cache it cannot write, an error the `uv` installer throws) as a `pwshpy: the elevated child failed before running the
  script: <error>` line on stderr with exit code 70. A `uv` that is still missing or refused after
  that exits 127, as in a direct run, and a script that itself exits 70 gives the same code: the
  stderr line is what tells them apart. A run without that relaunch exits 1 on a corrupt payload
  or a cache it cannot write. Only a child stopped before it can run a line of the runner (a
  Group Policy execution policy, a closed window) leaves nothing to relay; then the parent prints a
  `pwshpy: the elevated child produced no output` line and exits with the child's code. While nothing
  new arrives for about a second, a parent writing to a console shows an ASCII spinner (`|`, `/`, `-`,
  `\`) at the start of an empty line and erases it before the next text; it never draws over a line
  the script left open, and output redirected to a file or a pipe never gets one. Stopped with Ctrl+C,
  the parent says the elevated child keeps running in its own window. The child copies the script's
  stdout and stderr to the parent byte for byte, so UTF-8 text comes back unchanged under Windows
  PowerShell 5.1 and pwsh 7 alike, and sets `PYTHONUNBUFFERED=1` for the script unless you set that
  variable yourself: Python writes its output to a file in blocks, so without it a `print()` would
  show only when the script ended. It also sets `PYTHONUTF8=1` unless you set that variable: a Python
  before 3.15 writes a redirected stream in the ANSI code page otherwise, and the parent reads the
  relay as UTF-8. With its own stdout or stderr redirected (a pipe, a file), the parent writes the
  relayed text there as UTF-8, as a run that is not elevated hands over the script's own bytes; on a
  console it writes through the console. It never changes the console's code page.
- **An elevated run only runs a uv no other account can modify.** Run with an administrator token,
  as SYSTEM (a scheduled task) or as root, the runner executes uv with those rights, so a `uv` that
  another account can replace would hand that account the machine. What decides is who can write the
  binary and the directories above it, not where it was found: every `uv` on `PATH` (in order) and
  every fixed install location is judged, and the trusted accounts are the running one, SYSTEM,
  Administrators, LOCAL SERVICE, NETWORK SERVICE and TrustedInstaller (by SID, the running one taken
  from the process token, so a German `Administratoren` reads the same). The file and the directory
  holding it must be owned by a trusted account and grant no other account write, append, delete,
  change permissions or take ownership (on the directory also adding or removing entries). Every
  directory above, up to the root, must be owned by a trusted account and grant no other account
  delete, delete-child, change permissions or take ownership, the rights that would let it rename
  the directory below away and put its own in place; adding entries is harmless there (`C:\` grants
  Authenticated Users create-folder). Users, Authenticated Users, Everyone or another user holding
  such a right refuses the `uv`. So an elevated administrator's own per-user or winget `uv` keeps
  working, a locked `C:\Tools\bin` under a `C:\Tools` that inherits Authenticated Users Modify is
  refused, and under SYSTEM the running account adds nothing: a `uv` planted in a machine-`PATH`
  directory that non-administrators can write is refused. On POSIX the running account is root: root
  owns the file, its directory and every directory above; the file and its directory allow no group
  or other write at all (group 0 included); a directory above may be group or world writable only
  with the sticky bit (`/tmp`), which stops anyone but an entry's owner from renaming it; and an ACL
  is refused wherever it shows (`+` from GNU `ls`; on macOS, where `@` takes that column, `ls -le`
  is asked; busybox shows neither, but on Linux an ACL that grants write shows as group write
  through its mask). Every symlink on the way (the `uv` itself, a `PATH` entry, `/bin -> usr/bin` on
  a merged-`/usr` system) is resolved where it is met, its owner judged and the directories it leads
  through judged like the rest. On Windows an elevated run never trusts a network (UNC) path, for a
  `uv` or for a `PATH` directory: `\\server\share\...` in any separator, its `\\?\UNC\` and
  `\\.\UNC\` long forms and a link whose target is one are refused with `it is a network path, and
  an elevated run trusts only local paths`, whatever ACL the server reports, because whoever runs
  the server decides what the share holds. A drive letter is judged by its drive type: one mapped to
  a share (`net use`, a logon script; `[IO.DriveInfo]` reports `Network`) is refused the same way,
  and so is a drive whose type cannot be read. Any
  other device-namespace path (`\\.\...`, or `\\?\...` other than the long form of a drive path,
  `\\?\C:\...`) is refused with `it is a device path, and an elevated run trusts only local drive
  paths`: the object manager resolves such a name (`\\?\GLOBALROOT\Device\Mup\...` reaches the
  network redirector), and neither a `uv` nor a `PATH` directory lives there. As root on POSIX the
  runner also runs its own helpers (`ls`, `id`, `tar`, `base64`, `sha256sum`, the installer's `curl`
  and `sh`, ...) only from the system directories
  `/usr/bin:/bin:/usr/sbin:/sbin:/run/current-system/sw/bin:/run/current-system/profile/bin` (not
  `/usr/local`, which local installs populate), never from the `PATH` it was given, and asks the
  euid of an `id` in those same directories, never one on `PATH`; when none answers with a uid, the
  run is treated as root (it fails closed: such a system's non-root caller loses only the per-user
  `uv` lookup, a root run never loses the rule). The caller's `PATH` is still searched for `uv`
  (each hit judged) and handed back to the packed script; after it a root run looks in the running
  account's own `~/.local/bin`, `~/.cargo/bin` and `/usr/local/bin` (the home from the passwd
  database, never the caller's `HOME`, `XDG_BIN_HOME` or `CARGO_HOME`), and when it finds no uv it
  runs uv's installer with only that home and the fixed `PATH` above in its environment, under umask
  022, so the caller's installer, proxy and certificate variables choose neither what is downloaded
  nor where it lands. On Linux and macOS every run downloads the installer to a file first (with `curl`, then `wget`
  when `curl` fails; as root into the account's private temporary directory, otherwise into a new
  directory in `TMPDIR`, default `/tmp`, which must already exist and be writable by the caller: a
  missing one is never created, the run stops with exit code 70 and `cannot create a temporary
  directory for uv's installer in <TMPDIR>`) and runs it only when the download succeeded: when
  neither downloads it, the run stops with exit code 127 and `could not download uv's installer from
  https://astral.sh/uv/install.sh (<each downloader> exited <code>)`, a downloader that exits 0
  without delivering a file counted as failed (`exited 0 with nothing downloaded`). On Windows the
  runner downloads `https://astral.sh/uv/install.ps1` itself (`Invoke-RestMethod`) into `TEMP`, an
  elevated run into its own private one (see below); a failed download ends the run with PowerShell's
  own error and exit code 1, or 70 from the child of `-PwshPyElevate`. An elevated run that only looks
  for a newer uv than the one it has goes on without it (see below).
  Behind a proxy, a root run therefore needs uv installed for root beforehand, or the proxy set in
  root's own `~/.curlrc` (curl) or `/etc/wgetrc` or `~/.wgetrc` (wget); the caller's
  `https_proxy`, `SSL_CERT_FILE`, `SSL_CERT_DIR` and `CURL_CA_BUNDLE` do not apply, the system's CA
  store does. A refused `uv` is skipped with a `pwshpy:
  skipping uv at <path>: <reason>` line on stderr, once per run, and the next one is tried; an elevated `.ps1`
  child relays those lines to the parent. A `-PwshPyUv` / `--pwshpy-uv` path is used as given when
  not elevated; elevated it must pass the same check or the run stops with `pwshpy: refusing the uv
  given with ...` and exit 127, without searching further. Not elevated, nothing changes: the first
  `uv` on `PATH` runs. Accepted residual risk: a process already running as the same account could
  swap that account's `uv`, before the elevated run starts or between its check and its exec; no
  other account can.
- **An elevated run gives uv only the `PATH` directories no other account can modify.** uv runs
  `git` for a git dependency (a PEP 723 git source or a `--with` value), and a build backend may run
  other tools, by searching `PATH`, so a `git` planted in a `PATH` directory another account can
  write would run with the elevated rights. Elevated (an administrator token, SYSTEM, or root,
  decided exactly as for the `uv` check above), the runner judges each directory of the caller's
  `PATH` by the same rule as a `uv` (on POSIX root alone; on Windows the trusted accounts listed
  above) and starts uv on the ones that pass, in their order. The directories left out get one
  `pwshpy: note: <n> PATH directories left off uv's PATH, ...` line together on stderr; it is not an
  error. With `-PwshPyVerbose` / `--pwshpy-verbose` each is named instead, once, with a `pwshpy:
  leaving <dir> off uv's PATH: <reason> (...)` line. An absolute entry naming nothing that exists (an
  uninstalled program's directory) holds nothing uv could run and is left off without being counted
  or named. A relative entry names the working directory and is left out like
  any untrusted one. In a `.sh` run a leading or inner
  empty entry is named and left out the same way; a trailing one is dropped by the shell's field
  splitting without a line, and is left off all the same. The `.ps1` drops every empty entry
  silently (a trailing `;` is common on Windows). A root run judges the `PATH` while its own helpers
  still come from the fixed system directories. When the caller's `PATH` holds a `git` but every one
  is in a directory left off, one more line names the cause, since uv would otherwise fail with only
  its bare "git not found": `pwshpy: no git on uv's PATH: <git> and any other git on the caller's
  PATH are in directories another account can modify; a git dependency fails as root until git is
  installed in a directory only root can modify` (on Windows: `fails elevated until git is installed
  in a directory no other account can modify (e.g. a system-wide install)`). That lookup only
  searches `PATH`; it never runs a `git`. A git dependency in an elevated run therefore needs a
  `git` in a directory no other account can modify, such as a system-wide install (on POSIX one only
  root can modify). The packed script still sees the caller's whole `PATH`: the shim puts it back
  before the script starts, behind the entry uv put in front of the `PATH` it was given (the script
  environment's `bin` (`Scripts` on Windows), or the interpreter's directory for a script with no
  dependencies), so the script sees the same `PATH` as an unelevated run. One exception: when no
  directory of the caller's `PATH` passes, uv's `PATH` is empty, and Windows PowerShell 5.1 deletes
  an environment variable set to an empty string. Under 5.1 the shim therefore cannot tell which
  entry uv put in front and gives the script the caller's `PATH` without uv's entry. pwsh 7 and a
  `.sh` run keep the empty variable, so the script keeps uv's entry there too. Either way nothing is
  added beyond the caller's own `PATH`. The two variables that carry it over (`PWSHPY_PACK_PATH`,
  `PWSHPY_PACK_UV_PATH`) are removed before the script starts. Not elevated, nothing changes: uv and
  the script get the caller's `PATH` as it is.
- **Elevated on Windows, everything a run keeps is in one machine folder.** `<Program Files>\Common
  Files\pwshpy`, taken from the Common Files known folder (never the `CommonProgramFiles` variable,
  which the caller can set), holds the unpacked payload (`pwshpy-pack\<key>`), uv's cache
  (`uv\cache`), uv's managed Pythons (`uv\python`), the uv the run installs when it finds none it
  trusts (`uv\bin`), temporary files (`pwshpy-tmp`) and the empty git configuration file
  (`empty.gitconfig`). It is shared by every elevated run on the PC, whichever administrator (or
  SYSTEM) starts it, as a root run on POSIX uses root's own home. A standard user can create nothing
  in Program Files, so the folder cannot be planted before the first elevated run, which creates it;
  it inherits the permissions there, so only SYSTEM and Administrators may change it. The next item
  says who may read what. The running account's profile is not used, because another account may be
  able to change it: an app can grant a group of its own write access to `AppData` and grant it
  again whenever it is taken away, and the check below then refuses every elevated run. The
  machine folder has to pass that check too: one another account owns or may
  change is refused with exit code 127, never taken over or repaired. A run that is not elevated
  keeps using the profile (`%LOCALAPPDATA%\pwshpy-pack`, uv's own defaults), so a PC where both
  happen has a second managed Python and uv cache. An administrator can delete the folder to free
  the space; the next elevated run creates it again. It is in `Common Files` because the check also
  judges the folder that holds the one it creates in: for `Program Files` that is the drive's root,
  where every signed-in account may create folders. `PWSHPY_PACK_CACHE` still decides where the
  payload unpacks.
- **Elevated on Windows, uv is installed there too.** A uv in the profile that passes
  the check above still runs. One that does not is skipped with its `pwshpy: skipping uv at` line,
  and when no other is found the run installs uv into `<Program Files>\Common Files\pwshpy\uv\bin`
  instead of `%USERPROFILE%\.local\bin`, where the same account could change it again. uv's
  installer is told so by `UV_INSTALL_DIR`, and by `UV_NO_MODIFY_PATH` to leave your `PATH` as it
  is; every later elevated run finds that uv by itself, and puts its folder in front of the `PATH`
  the script gets. The install receipt is in the `uv` folder beside it, so the one of a uv in your
  profile stays valid. The installer gets none of your variables that could name another source for
  uv: each one starting with `UV_`, `INSTALLER_`, `AXOUPDATER_` or `CARGO_DIST_` is left out for it with
  a `pwshpy: not passing <NAME> to uv's installer` line (the script's own run still gets those that are
  not on the list below), and no proxy variable is used. Behind a proxy only those variables name, uv
  must therefore be installed beforehand.
- **Elevated on Windows, uv is kept current without `uv self update`.** That command starts a Windows
  PowerShell that runs the profile scripts and loads the modules of the account's `Documents` folder,
  which another account may be able to change, and nothing outside uv can stop it. So an elevated run
  of a file packed with a minimum never runs it. At every start it downloads uv's installer script
  (about 20 KB, given up after 30 s) and reads the version it names. When that is not later than the
  uv the run has, the script is deleted unrun and nothing is written. When it is, the runner runs the
  installer for the machine folder and uses that uv. A trusted uv elsewhere, in `Program Files` for
  example, is left as it is: `pwshpy: the uv at <path> is uv <old> and is left as it is; running uv
  <new> at <path>` names both at every start until that one is as new (one older than the packed
  minimum gives way without a line once the newer uv is there, as above). When the check or the
  installation fails, or another run is using the `uv.exe` to replace, `pwshpy: could not check for
  or install a newer uv (<why>); running the uv at <path> as uv <version>` says so and the script
  runs; when that uv is older than the packed minimum, the run ends with exit code 127 instead.
- **Elevated on Windows, no PowerShell module of the account's own is loaded.** The runner's own
  process loads built-in modules only, from its first line on. uv's installer runs in Windows
  PowerShell 5.1 without profile scripts, takes every built-in command from Windows' own module folder
  and gets no module folder you or the registry name. What happens before the runner's first line it
  cannot decide: `-PwshPyElevate` starts it with `-NoProfile`, and so should you (`pwsh -NoProfile -File
  tool.ps1`), because a PowerShell you start elevated without it has run the profile scripts of its
  `Documents` folder by then.
- **Elevated on Windows, temporary files are private.** uv's installer unpacks the new `uv.exe` in
  `TEMP` before it copies it, and uv, git and a package's build backend may run programs from there,
  while the profile's `Temp` is a folder another account may be able to change. So `TEMP`, `TMP` and
  `TMPDIR` name `<Program Files>\Common Files\pwshpy\pwshpy-tmp` for all of them (`pwshpy: setting
  TEMP=<dir>` on stderr), as a root run on POSIX has a private one below root's home. The script gets
  your own values back. The `.out`, `.err` and `.note` files `-PwshPyElevate` prints the elevated
  output from stay in your `Temp`: the elevated run only writes them and reads nothing from there.
- **What an elevated run caches on Windows, only SYSTEM and Administrators can read.** An unpacked
  script, a private wheel or a git checkout may hold what no other account should see, and every
  user can read what inherits the permissions of `Program Files`. So the run creates `pwshpy-pack`,
  `uv\cache` and `pwshpy-tmp` closed to every other account from the first moment: owned by
  Administrators, with a permission list that inherits nothing and names those two alone. One that
  is there already and names another account (an administrator's own `mkdir`, for example), or is a
  link, is refused with exit code 127 before anything is written in it. It is not repaired, because
  its content may have been read already and an entry below it may carry a grant of its own: remove
  it and run again elevated. Standard users can read the rest, uv, its install receipt and managed
  Pythons and the empty git configuration file, which hold nothing private. A program the script
  starts *without* the administrator rights counts as another account here: it can run the managed
  Python, but not `sys.executable` of a script with dependencies (that `python.exe` is in uv's
  cache), and it cannot open the script's own files. Give it a copy of what it needs in a folder it
  can read. A directory `PWSHPY_PACK_CACHE` names is yours: the run checks who can change it, not
  who can read it.
- **An elevated run only runs a Python uv manages, named to uv outright.** uv picks the interpreter
  the script runs on, and it executes every interpreter it considers to ask its version, so a
  `python` planted in a `PATH` directory another account can write would run with the elevated
  rights; and `uv run` probes a `.venv` in its working directory and EVERY directory above it, and
  under `--python-preference only-managed` even runs the script on that venv's `python` (measured
  with uv 0.13). Elevated (an administrator token, SYSTEM, or root, decided exactly as for the `uv`
  check above), the runner therefore resolves the interpreter itself before the run: `uv python find
  --system --python-preference only-managed`, which probes no `.venv` at all, with the packed
  script's `requires-python` as the request (read from its PEP 723 block when packing; `uv run`
  would only warn about an interpreter outside it). uv's managed Pythons are the ones in the
  directory the runner names to uv itself (`UV_PYTHON_INSTALL_DIR`):
  `<Program Files>\Common Files\pwshpy\uv\python` on Windows, in the machine folder above, and
  `<home>/.local/share/uv/python` on POSIX, the home the passwd database records for the euid (asked
  of `getent`, `id -P` or `/etc/passwd` in the fixed helper directories; no answer stops the run
  with exit code 70, a `.ps1` started as root itself with 1),
  whatever `APPDATA`, `HOME` or `XDG_DATA_HOME` say. A machine with none gets
  one on the first elevated run: the runner calls `uv python install --no-bin` (plus `--no-registry`
  on Windows), which downloads a CPython build (about 36 MiB, unpacked to about 100 MB, hence a slow
  first run and a failure without network access), unless `UV_PYTHON_DOWNLOADS` is `never` or
  `manual`, in which case the run stops with uv's own `No interpreter found in managed
  installations` and its exit code 2; `uv python install` as the elevated account provides one ahead
  of time (on Windows with `UV_PYTHON_INSTALL_DIR` set to that directory, which uv does not use by
  itself). `uv python find` executes every interpreter it considers in that directory to ask its
  version, so a `.pth` file planted in an install's `site-packages` would run with the elevated
  rights before any check of the path uv answers. The runner therefore judges the directory before
  uv starts, as it judges a `uv`: the directory itself and every directory above it (one that does
  not exist yet by the nearest one that does, where `uv python install` creates it), and then every
  file and directory below it, each install with its standard library and `site-packages` included.
  On POSIX root must own each entry, neither its group nor anyone else may write it, and it may
  carry no ACL; a symlink is judged by its owner (its target inside the directory where it lies),
  and a regular file named `.lock` is exempt from the write check (uv creates its lock file mode
  0666 and only ever locks it). On Windows no entry may let an account other than the trusted ones
  change it, with the rights of its kind; a link (symlink or junction) is judged as the link and
  never followed, so its target must lie inside the directory, where it is judged in turn: a link
  whose target leaves the directory (as spelled, or where the directory really lies when it is
  reached through a link), or is a network path, is refused whatever the target's ACL, with `the
  link <link> points to <target>, outside <dir>`. uv's own minor-version junctions point inside.
  One another account can modify stops the run with `pwshpy: refusing uv's managed-Python
  directory <dir>: <reason>` (the reason names the entry) and exit code 127, and uv never runs. The
  `.sh` starts this line and the other `refusing` lines below with `pwshpy pack:` instead of `pwshpy:`.
  Measured, read only: on a Linux host its two listings took about 0.8 s for 85,640 entries (15
  installs); on a Windows host about 2 to 2.5 s per install under PowerShell 7 and 3 to 3.5 s under
  Windows PowerShell 5.1 (9.9 to 11.3 s and 13.8 to 17.9 s over three runs for five installs, 18,771
  entries), paid by every elevated `.ps1` run there. Paths longer than 260 characters are read in
  their extended-length form, which Windows PowerShell 5.1 needs. The path uv then finds must pass
  the same check (see above, the directories above it included), or the run stops with `pwshpy:
  refusing the Python uv found at <path>: <reason>` and exit code 127. Both refusals name the remedy: on POSIX
  make the path named in the reason root's alone (`chown root`, then `chmod go-w`, with `-R` for a
  directory), on Windows take every other account's write access off it; or remove uv's
  managed-Python directory and install the Python again: on Windows the next elevated run does, on
  POSIX `uv python install` as root. On Windows a refusal whose reason is the network rule's alone
  names no remedy but says `pwshpy's machine folder (<Program Files>\Common Files\pwshpy) is on a
  network share; an elevated run cannot use it`: neither an ACL change nor a fresh install makes a
  share local (such a folder already stops the run at the git configuration file, see below). A link
  to a share met below a local machine folder is refused too, its reason naming the link and where
  it points, but it keeps the usual remedy, since removing the link works. The run is
  then `uv run --no-config --python-preference only-managed --no-env-file --python <that path>`,
  started in `/` on POSIX or `System32` on Windows (`--directory`, `--project`), so the
  `.python-version` uv would read from the script's directory upwards (the cache, which
  `PWSHPY_PACK_CACHE` can put anywhere) and every `.venv` above the caller's directory or above
  `System32` (any authenticated user can create `C:\.venv`) are never consulted. `--no-config`, on
  every uv call an elevated run makes for the script (`uv run`, `uv python find`, `uv python install`;
  not a root run's `uv self update`), means they read no
  `uv.toml` at all: not the system-wide one (`%SYSTEMDRIVE%\ProgramData\uv\uv.toml` on
  Windows, `/etc/uv/uv.toml` or one under `XDG_CONFIG_DIRS` on POSIX), not the user's, and not one
  above the starting directory, since any of them could name a cache directory, a package index or a
  Python download mirror. With the variables that name the same dropped too (listed below) and
  `--no-env-file` on `uv run` (no `.env` file, whatever `UV_NO_ENV_FILE` says), an elevated run uses
  uv's defaults plus the runner's own flags and directories: the default package
  index, no find-links location or insecure host, and a cache directory of its own,
  which the runner names to uv (`UV_CACHE_DIR`, with a `pwshpy: uv caches in <dir>` line on stderr)
  the way it names the managed-Python directory, so not uv's default, which would follow
  `XDG_CACHE_HOME` or `HOME` (POSIX; `sudo -E` or `env_keep` can hand both over) or `LOCALAPPDATA`
  (Windows): `<Program Files>\Common Files\pwshpy\uv\cache` on Windows, in the machine folder,
  and `<home>/.cache/uv` on POSIX, the home the passwd database records. uv runs the wheels
  and script environments it keeps there elevated, so that directory and every directory above it
  (the nearest that exists, before the first run) pass the same check as the directory holding uv,
  and so does every entry directly in it (uv's buckets, such as `archive-v0`, `wheels-v5` and
  `environments-v2`, a regular file named `.lock` aside on POSIX); one another account can modify
  stops the run with `pwshpy: refusing uv's cache directory <dir>: <reason>` (the `.sh`:
  `pwshpy pack: refusing ...`) and exit code 127. Nothing deeper is judged: an account's uv cache
  holds hundreds of thousands of entries, and with the cache, the directories above it and its
  buckets clean, only an account that may already change their permissions (the owner, an
  administrator, root) can give another account rights deeper down. A custom install
  directory, download mirror, package index or cache directory cannot be configured for it. A
  directory named `C:\uv.toml` therefore does not stop an elevated `.ps1` run. The packed script
  still runs in your directory: uv runs the generated shim, which changes back to it first, or stops
  with `pwshpy pack: cannot return to the working directory <dir>` and exit code 70 when the
  elevated account cannot enter it (a root-squashed NFS export). What you gave relative to your
  directory is made absolute before uv starts elsewhere: a relative `PWSHPY_PACK_CACHE`, and a
  `--with` value that names one relative path: `./x.whl`, `../x`, `dist/x.whl`, a bare distribution
  file name (`x.whl`, `x.tar.gz`) and `name @ ./x` (any form holding a directory separator). Not
  rewritten, so in an elevated run they still resolve against uv's starting directory: a
  comma-separated list (only its first entry is prefixed), `name @ dir` with a bare directory name,
  and a `file:` URL. Give such a value as an absolute path, one `--with` per entry. Dropped from the
  environment, each with a `pwshpy: ignoring <NAME>` line on stderr: `UV_PYTHON`, `VIRTUAL_ENV`,
  `CONDA_PREFIX`, `UV_MANAGED_PYTHON` and `UV_NO_MANAGED_PYTHON` (they name an interpreter),
  `UV_PYTHON_INSTALL_DIR`, `UV_CONFIG_FILE`, `UV_PYTHON_INSTALL_MIRROR`,
  `UV_PYTHON_DOWNLOADS_JSON_URL`, `UV_ASTRAL_MIRROR_URL`, `UV_PYPY_INSTALL_MIRROR`,
  `UV_GRAALPY_INSTALL_MIRROR` and `UV_PYODIDE_INSTALL_MIRROR` (they move where uv's managed Pythons
  live or come from; uv 0.13 downloads CPython through `UV_ASTRAL_MIRROR_URL` too); `PYTHONHOME`,
  `PYTHONPATH` and `PYTHONUSERBASE`, which the interpreter itself reads (another standard library,
  the caller's directories ahead of it, the caller's own site-packages), so the packed script does
  not see them either; and `UV_INDEX_URL`, `UV_DEFAULT_INDEX`, `UV_INDEX`, `UV_EXTRA_INDEX_URL`,
  `UV_FIND_LINKS`, `UV_INSECURE_HOST`, `UV_INSECURE_NO_ZIP_VALIDATION`, `UV_CACHE_DIR`,
  `UV_PYTHON_CACHE_DIR` and `UV_ENV_FILE` (where uv takes packages, how it checks a wheel's archive,
  its caches and an env file from; an env file can set `PYTHONPATH` again, and `uv run` loads the one
  `UV_ENV_FILE` names despite `--no-config`); and `HTTPS_PROXY`,
  `HTTP_PROXY` and `ALL_PROXY` with their lower-case forms, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
  `SSL_CLIENT_CERT`, `UV_NATIVE_TLS`, `UV_SYSTEM_CERTS`, `UV_KEYRING_PROVIDER` and `UV_GIT_LFS`
  (how uv connects: a proxy, which uv 0.13 sends its requests through in each of these spellings,
  the certificate roots it trusts, which `SSL_CERT_FILE` and `SSL_CERT_DIR` replace, the client
  certificate it presents, a keyring helper it would run from `PATH`, and git-lfs, which it would
  run for a git source), so the packed script does not see these
  either; and every variable whose name starts with `GIT_` (on Windows in any case, as the
  environment's names are) and `SSH_ASKPASS`, because uv runs git for a git source (a PEP 723
  dependency or a `--with` value) and git reads them: a `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_<n>` /
  `GIT_CONFIG_VALUE_<n>` triple sets any git config key (measured with uv 0.13 and git 2.53: a
  `core.fsmonitor` command named that way ran from uv's git fetch), others name a command to run
  (`GIT_SSH_COMMAND`, `GIT_PROXY_COMMAND`, `GIT_ASKPASS`) or a CA to trust (`GIT_SSL_CAINFO`), and git
  runs `SSH_ASKPASS` for a password when `GIT_ASKPASS` and `core.askPass` are unset (measured on an
  HTTP 401 from uv's git fetch). The credential helper git runs when a server asks for a password
  reads variables of its own, so every variable whose name starts with `GCM_` (Git Credential
  Manager, Git for Windows' default helper: `GCM_GPG_PATH` names the `gpg` it runs,
  `GCM_PLAINTEXT_STORE_PATH` and `GCM_DPAPI_STORE_PATH` the directory it reads credentials from,
  `GCM_CREDENTIAL_STORE` the store) and `PASSWORD_STORE_DIR` (where its `gpg` store reads
  credentials) are dropped too. The drop goes by the prefix, so a variable a later git or Git
  Credential Manager release adds is dropped too. git's global configuration file is not read
  either: after the drop the runner sets `GIT_CONFIG_GLOBAL`, with a line on stderr, so neither the
  `.gitconfig` below the `HOME` (or, on Windows, `USERPROFILE`, which a UAC relaunch keeps as the
  caller's) nor `git/config` below `XDG_CONFIG_HOME` that the run was given applies (a
  `core.fsmonitor` command planted there would run from uv's git fetch). On POSIX it is
  `/dev/null`. On Windows it is an empty file the runner creates in the machine folder:
  `<Program Files>\Common Files\pwshpy\empty.gitconfig`, which Git for Windows 2.55 reads as an
  empty configuration (measured); not the `NUL` device, which an MSYS2 or Cygwin git may read as a
  file named `NUL` in its working directory. The file and every directory above it pass the same
  trust rule as a `uv`; when another account could change them, or the file is not empty, the run
  stops with `pwshpy: refusing the git configuration file <path>: <reason>` and exit code 127,
  naming the remedy (take the other account's write access off, or remove the file so the next
  elevated run creates it). When the reason is the network rule's alone, the refusal says that the
  machine folder is on a network share instead, as for uv's managed Pythons, because the next run
  would create the file on the same share. The packed script inherits the variable, so a git it runs
  reads no global configuration file either: no `user.name`/`user.email` and no `credential.helper`
  from the
  elevated account's own `.gitconfig`. A script that needs them
  passes them itself (`git -c user.name=... -c user.email=...`) or points `GIT_CONFIG_GLOBAL` at a
  file it trusts before it runs git. git honours `GIT_CONFIG_GLOBAL` from 2.32 on; an older git
  ignores it and still reads those files. So a root `.sh` run of a script with a git source asks the
  git uv will run (the first on uv's filtered `PATH`) for its version before any uv call (so a
  refused run downloads no managed Python), and stops with
  `pwshpy pack: refusing git <version> at <path>: it ignores GIT_CONFIG_GLOBAL, ...` and exit code
  127 when it is older than 2.32, or with `pwshpy pack: refusing git at <path>: git --version names
  no version this runner can read, ...` when `git --version` fails or prints no `git version
  <major>.<minor>` it can read; the remedy it names is to upgrade git or to run the script without
  root. With no git on uv's `PATH` nothing is asked (uv then fails on its own); for a script without
  a git source the runner never runs git, and a run that is not root checks nothing. Whether the script has
  a git source is decided at pack time, and `--pwshpy-info` shows it
  (`git source : yes (a root run needs git 2.32 or later)`, or `no`):
  a `git+` (in any case) in a `--with` value, or, outside a TOML comment in the PEP 723 block,
  `git+` anywhere, a key named `git` anywhere (a `[tool.uv.sources]` entry such as
  `pkg = { git = "..." }` or a `[tool.uv.sources.pkg]` table), a `\u`, `\U` or `\x` escape, or a
  backslash followed only by whitespace to the end of a line (in a multi-line basic string it joins
  the next line on, so `pkg @ gi\` at the end of one line and `t+https://...` on the next spell
  `pkg @ git+https://...`); either of the last two could spell the first two. The rule over-detects
  on purpose, since a false positive only refuses a root run on a git older than 2.32: a `git+` in
  any other string, a `git` key in another tool's table and a line-ending backslash in a literal
  (`'''`) string, which joins nothing, count too. It reads only the script's own declarations, so a git requirement inside a local
  wheel or path dependency is not seen. An elevated `.ps1` run (an administrator token, SYSTEM, or
  root) of a script with a git source checks the git version the same way, with the same rule and
  pack-time flag (`-PwshPyInfo` shows `git source : yes (an elevated run needs git 2.32 or later)`):
  it stops with `pwshpy: refusing git at <path>: git <version> ignores GIT_CONFIG_GLOBAL, ...` (or
  `git --version names no version this runner can read, ...`) and exit code 127, naming the remedy
  to upgrade git or to run the script without elevation; Git for Windows' `2.x.y.windows.n` counts
  by its major and minor numbers. Before that git is asked its version, both runners judge the git
  file itself the way they judge a `uv` (every directory from the root down, every link on the way,
  the file): uv's `PATH` holds only directories no other account can modify, but a git file in one
  of them that another account owns or can write, or a link to one in a directory it can write,
  would run as root when uv fetches the source. Such a git stops the run with `pwshpy pack: refusing
  git at <path>: <reason> ...` (`.sh`) or `pwshpy: refusing git at <path>: <reason> ...` (`.ps1`)
  and exit code 127, before it runs. On Windows the gits judged are the ones uv chooses from: uv
  (through the `which` crate) looks in each `PATH` directory in turn for a bare `git`, taken only
  when it is a program, then for `git` with each `PATHEXT` extension appended, in `PATHEXT` order.
  So a `git.cmd` in an earlier directory is the git it runs, not a `git.exe` further down. Which file
  in a directory uv takes depends on what each file is, so the runner judges every one it finds in
  the first directory holding a git, and one that fails stops the run. A git found that way that is
  not a `.exe`, `.com`, `.cmd` or `.bat` is refused (`it is not a program an elevated run asks for
  its version`), a bare `git` included. A root run (the
  `.sh` as root, the `.ps1` elevated on Linux or macOS) also hands uv and the git it runs the running
  account's own home, never the caller's: `HOME` is the home the passwd database records,
  `XDG_CONFIG_HOME`, `XDG_CACHE_HOME` and `XDG_DATA_HOME` are below it, and `XDG_STATE_HOME`,
  `NETRC` and `UV_CREDENTIALS_DIR` are unset so their defaults follow that home (`pwshpy: setting
  HOME=<home>` on stderr), and `TMPDIR`, `TMP` and `TEMP` all name `<home>/.cache/pwshpy-tmp`, a
  directory only that account can enter, judged like the pack cache before and after
  it is created (`pwshpy: setting TMPDIR=<dir>` on stderr; a directory another account can modify
  stops the run with `pwshpy: refusing the temporary directory` and exit code 127), so no temporary file or
  directory uv, git or a build backend makes as root sits where the caller could swap it for a link.
  With the ones `sudo -E` or `env_keep` can hand over,
  uv would read the caller's netrc and credentials file and create root-owned directories below the
  caller's home, and a credential helper the administrators configured would read and rewrite the
  caller's `~/.git-credentials` as root. The packed script gets the caller's values back
  from the shim, and a variable the caller had not set is unset again, as it gets the caller's
  `PATH` back. The shim gives back these variables and no others, whatever the hand-over
  (`PWSHPY_PACK_CALLER`) names. A `.ps1` run that hands nothing over removes a hand-over marker the
  caller preset, since its shim runs every time; the `.sh` starts the shim only as root, so a
  marker preset for any other run reaches no shim and changes nothing. An elevated `.ps1` run on
  Windows keeps the caller's profile variables. The
  system file (`/etc/gitconfig`, or the one below Git
  for Windows' install directory) is the administrators' and still applies. The runner cannot tell
  who set a variable, so an elevated run in a network that reaches the internet only through a proxy
  downloads nothing: the proxy can be named neither in the environment (root's own included) nor in
  a `uv.toml` (none is read), and the certificate of a TLS-inspecting proxy is not trusted. What
  still works there: with uv installed for that account beforehand (or the proxy set in its own
  `~/.curlrc` or `wgetrc` for uv's installer, see above), a script with no dependencies (no PEP 723
  `dependencies`, no `--with`) on a
  managed Python already in the managed-Python directory the run uses, installed beforehand as that
  account with the proxy set (`uv python install` with `UV_PYTHON_INSTALL_DIR` naming that
  directory); an unelevated run, which keeps every variable; and, by the same reasoning (not
  measured), a proxy that needs no setting on the machine, such as a transparent one. The user's own
  site-packages is switched off (`PYTHONNOUSERSITE=1`, which the packed script inherits): without
  `PYTHONUSERBASE` it comes from `HOME` (POSIX, which some `sudo` setups keep) or `APPDATA`
  (Windows), so a `.pth` the caller put there would otherwise run with the elevated rights. Not
  elevated, nothing changes: uv starts in your directory with your environment and configuration,
  and the `.sh` runs the entry itself. The `-PwshPyUv` / `--pwshpy-uv` pin is unaffected: it chooses
  the `uv`, not the Python.
- **Any file name packs.** The entry name and every packed file name land in the runner as quoted
  literals, so `it's.py`, a typographic quote, `$`, a backtick or a space in a name, or in a `--with`
  value, reaches the runner and uv as given. Refused at pack time, with the reason: a name holding a
  line break (both runners keep one name per line), and `#>` in the entry name of a `.ps1` (it would
  end the runner's help block, which has no escape). The `.ps1` is written as UTF-8 with a byte-order
  mark, without which Windows PowerShell 5.1 reads it in the ANSI code page and mangles every
  non-ASCII name and value.
- **Self-elevation keeps working.** A packed script calling `ps.elevate()` re-execs the extracted
  entry with the environment uv already built, so it elevates exactly as it would unpacked.
- **The cache is verified before every run** against per-file hashes embedded in the artefact, and
  re-extracted on any mismatch, so a file changed since an earlier run is replaced before uv starts.
  That check reads each file once; it does not stop an account that can write the cache directory
  from changing a file between the check and uv reading it. So an elevated run (an administrator
  token, SYSTEM, or root) also judges the cache directory the way it judges uv's managed-Python
  directory: the directory itself, every directory above it and every entry below it, before it
  removes or writes anything there (before the first unpack, the nearest directory that exists), and
  the tree again after an unpack. A cache another account can modify, wherever `PWSHPY_PACK_CACHE`
  put it, stops the run with `pwshpy: refusing the cache directory <dir>: <reason>`
  and exit code 127; a relative `PWSHPY_PACK_CACHE` is judged against the caller's directory. With
  `PWSHPY_PACK_CACHE` unset, a root run on Linux or macOS (the `.sh` as root, the `.ps1` elevated)
  unpacks below the running account's own cache directory, `<home>/.cache/pwshpy-pack` with the home
  the passwd database records, never below `XDG_CACHE_HOME` or `HOME`, which `sudo -E` or `env_keep`
  can hand over from the caller; an elevated run on Windows unpacks below the machine folder,
  `<Program Files>\Common Files\pwshpy\pwshpy-pack`, never below `LOCALAPPDATA`. A root run decides the modes of
  what it unpacks itself (directories 0755, nothing group- or world-writable), so a caller's umask
  002 does not get its own unpack refused. Both runners serialize a cold-cache extraction with an
  atomic lock, the file `<cache dir>.lock` (held open by the `.ps1`, created under `noclobber` by the
  `.sh`), so two concurrent first runs never race. A run that finds it held waits about 60 s (`.ps1`)
  or 10 minutes (`.sh`), then stops with `timed out` and `waiting to unpack` in its error and exit code
  1 (70 from the child of `-PwshPyElevate`). A `.sh` run that was killed while it unpacked (`kill -9`, a
  power cut) leaves its lock file behind, and the next first run waits for it in vain: delete
  `<cache dir>.lock` when no run is active.
- **Packing is deterministic**: the payload archive is built with fixed mtime/mode/order, so packing the same
  sources again gives the same payload hash, a stable cache key, and two builds are comparable. The
  `.sh` payload is an uncompressed tar; the `.ps1` payload is a compressed zip, whose bytes also depend
  on the zlib of the Python that packs. The runner around the payload also depends on the pwshpy version,
  `--with`, `--elevate` and the minimum uv version, by default that of the packing machine's uv.

## .NET - safe cmdlet binding and parameter discovery

`ps.cmdlet` binds every parameter as data (never string-interpolated into a script), captures all
six streams, and `ps.get_command` tells you what parameters a cmdlet takes:

```python
result = ps.cmdlet("Get-ChildItem", Path="C:/logs", Recurse=True)  # safe bound params
result.output  # the objects; .errors, .warnings, .verbose, .debug, .information hold text lines

info = ps.get_command("Get-Item")  # typed introspection
[p.name for p in info.parameters if p.mandatory]  # discover mandatory params
```

AD / Exchange / Azure and any other module cmdlet run this way too; a few common ones have typed
shortcuts: `ps.get_ad_user(Filter="*")`, `ps.get_ad_group`, `ps.get_ad_computer`, `ps.get_mailbox`,
`ps.get_az_vm` and `ps.get_az_resource_group`. `ps.run(script)` runs a whole script and returns its
output objects. All but `get_command` take `timeout=` (`--timeout` on the CLI) in seconds, by default
without a limit.

CLI: `pwshpy run "..."`, `pwshpy cmdlet Get-ChildItem -p Path=C:/logs -p Filter=*.log`,
`pwshpy get_command Get-Item`. The CLI's `-p` binds strings only, so a switch such as `-Recurse` needs
`run` there. `pwshpy cmdlet` and the shortcuts print the output only, so an error the cmdlet wrote to
its error stream shows only with `--streams`. All of these need the .NET
packages (install pwshpy with the `[full]` extra, see [the install page](../INSTALL.md)), the .NET 10
runtime and PowerShell 7.6, and a module cmdlet also its module.

## Whole classes of gotchas, gone by design (with tests that keep it that way)

- **No execution-policy wall.** pwshpy is Python: once it is
  [installed](https://github.com/bitranox/pwshpy/blob/master/INSTALL.md), `pwshpy get_service` just
  runs. No `Set-ExecutionPolicy` / `-ExecutionPolicy Bypass` dance (the native backend never
  touches PowerShell at all).
- **No single-item collapse.** `.to_list()` is always a real list - length 0, 1, or N - so `len()`
  is always right and a one-row result is not silently a scalar.
- **No `$null` / operand-order trap.** Filtering is ordinary Python (`if record.field is None:`),
  never "the filtered subset when you meant a bool".
- **Principals by SID, not localized name.** `Administrators` is `Administratoren` on German Windows
  and `Administrateurs` on French; pwshpy carries the SID as the canonical field and the localized
  name as display only, so identity does not break across locales. See
  [locale-and-identity.md](locale-and-identity.md).
- **Errors are exceptions.** A failed operation raises a `PwshPyError`, an argument out of range a
  `ValueError`. No terminating-vs-non-terminating, no `-ErrorAction Stop`. One exception: `ps.cmdlet`
  and the module shortcuts hand you the cmdlet's error stream in `.errors` (`.had_errors` says there is
  one) instead of raising; `ps.run` raises. A terminating error or a timeout raises `PowerShellError`
  from all of them.

Most native read commands are pinned by an oracle test that compares their records to the real cmdlet
(`Get-Service`, `Get-WinEvent`, ...) on locale-invariant fields, so these properties stay true.
