# pwshpy

<!-- Badges -->
[![CI](https://github.com/bitranox/pwshpy/actions/workflows/default_cicd_public.yml/badge.svg)](https://github.com/bitranox/pwshpy/actions/workflows/default_cicd_public.yml)
[![CodeQL](https://github.com/bitranox/pwshpy/actions/workflows/codeql.yml/badge.svg)](https://github.com/bitranox/pwshpy/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/bitranox/pwshpy/blob/master/LICENSE)
[![Open in Codespaces](https://img.shields.io/badge/Codespaces-Open-blue?logo=github&logoColor=white&style=flat-square)](https://codespaces.new/bitranox/pwshpy?quickstart=1)
[![PyPI](https://img.shields.io/pypi/v/pwshpy.svg)](https://pypi.org/project/pwshpy/)
[![PyPI - Downloads](https://img.shields.io/pypi/dm/pwshpy.svg)](https://pypi.org/project/pwshpy/)
[![Code Style: Ruff](https://img.shields.io/badge/Code%20Style-Ruff-46A3FF?logo=ruff&labelColor=000)](https://docs.astral.sh/ruff/)
[![codecov](https://codecov.io/gh/bitranox/pwshpy/branch/master/graph/badge.svg?token=9HF64oKYEp)](https://codecov.io/gh/bitranox/pwshpy/branch/master)
[![Maintainability](https://qlty.sh/badges/041ba2c1-37d6-40bb-85a0-ec5a8a0aca0c/maintainability.svg)](https://qlty.sh/gh/bitranox/projects/pwshpy)
[![security: bandit](https://img.shields.io/badge/security-bandit-yellow.svg)](https://github.com/PyCQA/bandit)
[![Ask DeepWiki](https://img.shields.io/badge/Ask-DeepWiki-blue.svg)](https://deepwiki.com/bitranox/pwshpy)

## I hate PowerShell.

Not the way you hate Mondays. The way you hate a houseguest who keeps "helpfully" rearranging your
kitchen while you sleep. The *obvious* code is the *wrong* code, and it fails quietly, in production,
at 3 a.m.:

- Ask for one service and you might get back one object, or a collection containing one object.
- A cmdlet "fails" and your `try/catch` never fires, because you forgot `-ErrorAction Stop`.
- `$events = Get-WinEvent ...` looks harmless and eats all your RAM.
- The *Administrators* group is called *Administratoren* on a German box, so a script that checks
  membership by name is one locale away from a security hole.

[Why pwshpy](https://github.com/bitranox/pwshpy/blob/master/docs/why-pwshpy.md) has the full list of betrayals, and the same task in both
languages side by side.

## pwshpy is the other bet

Stop wrapping the shell. Talk to the OS directly, in Python, and get typed objects back. The obvious
code is now the *correct* code: a failed call raises, records have real fields, and a log with twenty
million events is read one event at a time.

## What you can use it for

- **Write a setup or admin script once.** Services, scheduled tasks, the event log, local accounts,
  file rights and stored credentials work with the same lines on Windows and Linux.
- **Replace a `.ps1` nobody wants to debug.** The [porting table](https://github.com/bitranox/pwshpy/blob/master/COMMANDS.md) names the
  counterpart of each cmdlet.
- **Get JSON instead of formatted text** from the command line, one record per line.
- **Hand a script to someone without Python.** `pwshpy pack tool.py` makes one file that brings
  everything along: a `.ps1` for Windows or a `.sh` for Linux and macOS.
- **Let an AI agent administer a machine** with typed answers and real exit codes.

## What it does

pwshpy is a Python library (`from pwshpy import ps`) and a command line tool with the same functions.
It reads and controls the system through its own interfaces. It never starts `pwsh.exe` and never
parses text.

| System  | What works                                                                                                                                  |
|---------|---------------------------------------------------------------------------------------------------------------------------------------------|
| Windows | everything                                                                                                                                  |
| Linux   | everything except the registry, CIM/WMI, hotfixes, the Windows Update search, `.lnk` shortcuts, clearing an event log, restart and shutdown |
| macOS   | processes, network, disks, files, environment, running programs, downloads, reading local accounts, relaunching with admin rights           |

For AD, Exchange, Azure and every other cmdlet without a native counterpart, the optional `[full]`
extra runs the real PowerShell 7.6 engine inside the Python process.

## Quick start

[Install or update uv](https://github.com/bitranox/pwshpy/blob/master/INSTALL.md#install-or-update-uv) first. It brings the right Python along.

```bash
uv tool install --managed-python --python 3.15 --compile-bytecode --exclude-newer "7 days" --exclude-newer-package "pwshpy=false" --exclude-newer-package "lib-cli-exit-tools=false" --exclude-newer-package "lib-layered-config=false" --exclude-newer-package "lib-log-rich=false" --exclude-newer-package "lib-registry=false" pwshpy
```

The long options keep every package out that is younger than 7 days, except pwshpy's own.
[The installation page](https://github.com/bitranox/pwshpy/blob/master/INSTALL.md#install-pwshpy) explains each one, and shows how to add pwshpy
to a project.

```bash
pwshpy get_volume                       # mounted file systems as a table
pwshpy get_process --jsonl | head -20   # running processes, one JSON record per line
pwshpy test_connection example.com -p 443 --timeout 3
```

The same in Python:

```python
from pwshpy import ps

for proc in ps.get_process().where(lambda p: p.name == "python").take(5):
    print(proc.pid, proc.name, proc.status.value)
```

## Claude Code skill

pwshpy comes with a skill for Claude Code, `using-pwsh`. With it, Claude uses pwshpy when it would
otherwise write or debug PowerShell, and translates existing `.ps1` scripts.

```
# in claude code
/plugin marketplace add bitranox/pwshpy
/plugin install pwshpy@pwshpy
```

## Documentation

| Page                                                                                                    | What is in it                                                                   |
|---------------------------------------------------------------------------------------------------------|---------------------------------------------------------------------------------|
| [Why pwshpy](https://github.com/bitranox/pwshpy/blob/master/docs/why-pwshpy.md)                         | the traps of PowerShell, a before and after, one script for every machine       |
| [Installation](https://github.com/bitranox/pwshpy/blob/master/INSTALL.md)                               | uv, the tool, the extras, use in a project, update, removal                     |
| [Quick Start](https://github.com/bitranox/pwshpy/blob/master/docs/quickstart.md)                        | the first commands, one-line examples for many tasks                            |
| [Command line](https://github.com/bitranox/pwshpy/blob/master/docs/cli-reference.md)                    | every command, its options and the exit codes                                   |
| [Python library](https://github.com/bitranox/pwshpy/blob/master/docs/library-usage.md)                  | records, the lazy pipeline, memory use, timeouts, errors                        |
| [Power Tools](https://github.com/bitranox/pwshpy/blob/master/docs/power-tools.md)                       | admin rights, running programs, file output, credentials, packing scripts, .NET |
| [Porting from PowerShell](https://github.com/bitranox/pwshpy/blob/master/COMMANDS.md)                   | cmdlet by cmdlet                                                                |
| [Backends and platforms](https://github.com/bitranox/pwshpy/blob/master/docs/backends-and-platforms.md) | native and .NET, what works on which system                                     |
| [Configuration](https://github.com/bitranox/pwshpy/blob/master/CONFIG.md)                               | settings, their files and environment variables                                 |
| [Security](https://github.com/bitranox/pwshpy/blob/master/SECURITY.md)                                  | how to report a security hole, the security checks                              |

For contributors: [Contributing](https://github.com/bitranox/pwshpy/blob/master/CONTRIBUTING.md), [Development](https://github.com/bitranox/pwshpy/blob/master/DEVELOPMENT.md),
[Changelog](https://github.com/bitranox/pwshpy/blob/master/CHANGELOG.md), [AI stance](https://github.com/bitranox/pwshpy/blob/master/ai-stance.md),
[AI transparency](https://github.com/bitranox/pwshpy/blob/master/ai-transparency.md).

## Explore the code

[Architecture diagram](https://gitdiagram.com/bitranox/pwshpy) (GitDiagram) and
[questions about the code](https://deepwiki.com/bitranox/pwshpy) (DeepWiki). Both are made by AI of
third parties and may contain errors.

## License

MIT, see [LICENSE](https://github.com/bitranox/pwshpy/blob/master/LICENSE).
