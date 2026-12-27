# Installing pwshpy

pwshpy runs on Windows, Linux and macOS with Python 3.10 or newer. Back to the [README](README.md).

## Install or update uv

uv installs pwshpy and the Python it needs. Install it first:

```bash
# Linux and macOS
curl -LsSf https://astral.sh/uv/install.sh | sh
```

```powershell
# Windows
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

You already have uv? Update it:

```bash
uv self update
```

If that answers "Self-update is only available for uv binaries installed via the standalone
installation scripts", a package manager installed uv. Update it there, for example with
`brew upgrade uv` or `winget upgrade astral-sh.uv`.

## Install pwshpy

You do not need to install Python yourself, uv brings Python 3.15 along:

```bash
uv tool install --managed-python --python 3.15 --compile-bytecode --exclude-newer "7 days" --exclude-newer-package "pwshpy=false" --exclude-newer-package "lib-cli-exit-tools=false" --exclude-newer-package "lib-layered-config=false" --exclude-newer-package "lib-log-rich=false" --exclude-newer-package "lib-registry=false" pwshpy
```

This installs pwshpy in an environment of its own and adds one command, `pwshpy`. The options are
there for a reason:

- `--managed-python --python 3.15` takes uv's own Python 3.15, whatever Python the machine has.
- `--exclude-newer "7 days"` is a cooldown. uv skips every release younger than 7 days, for all
  packages pwshpy needs. That leaves time to find and remove a hijacked release before it reaches
  you.
- `--exclude-newer-package "NAME=false"` exempts pwshpy and the packages of the same author from the
  cooldown. A new pwshpy can need a library release of the same day. Without the exemptions, uv
  installs an older pwshpy without telling you.
- `--compile-bytecode` compiles the Python files during the installation. pwshpy can relaunch itself
  with admin rights. Without this option, root leaves files in your installation that you cannot
  delete, and the next update or removal can fail with "Permission denied".

If the shell does not find `pwshpy` afterwards, run this and open a new terminal:

```bash
uv tool update-shell
```

Check the installation:

```bash
pwshpy --version
```

### Try it without installing

```bash
uvx --managed-python --python 3.15 --exclude-newer "7 days" --exclude-newer-package "pwshpy=false" --exclude-newer-package "lib-cli-exit-tools=false" --exclude-newer-package "lib-layered-config=false" --exclude-newer-package "lib-log-rich=false" --exclude-newer-package "lib-registry=false" pwshpy@latest --help
```

## Extras

Two features need more packages. Put the extra in brackets behind the name.

**`[full]`: PowerShell cmdlets inside Python.** For the .NET commands (`run`, `cmdlet`,
`get_command`, `get_ad_user` and the other module shortcuts):

```bash
uv tool install --managed-python --python 3.15 --compile-bytecode --exclude-newer "7 days" --exclude-newer-package "pwshpy=false" --exclude-newer-package "lib-cli-exit-tools=false" --exclude-newer-package "lib-layered-config=false" --exclude-newer-package "lib-log-rich=false" --exclude-newer-package "lib-registry=false" "pwshpy[full]"
```

The machine also needs the .NET 10 runtime and PowerShell 7.6. If PowerShell is not found, set
`PWSHPY_POWERSHELL_HOME` to its directory. Without the extra, these commands fail with
`FeatureUnavailableError`.

**`[journald]`: the event log on Linux.** For `get_win_event`:

```bash
uv tool install --managed-python --python 3.15 --compile-bytecode --exclude-newer "7 days" --exclude-newer-package "pwshpy=false" --exclude-newer-package "lib-cli-exit-tools=false" --exclude-newer-package "lib-layered-config=false" --exclude-newer-package "lib-log-rich=false" --exclude-newer-package "lib-registry=false" "pwshpy[journald]"
```

It is compiled during the installation, so the machine needs a C compiler, `pkg-config` and the
systemd header files (`libsystemd-dev` on Debian and Ubuntu). Without the extra, `get_win_event` on
Linux fails with `PlatformUnsupportedError`.

For both, write `"pwshpy[full,journald]"`.

## Use it in your own project

Give your project the same cooldown first. Add this to its `pyproject.toml`:

```toml
[tool.uv]
exclude-newer = "7 days"

[tool.uv.exclude-newer-package]
pwshpy = false
lib-cli-exit-tools = false
lib-layered-config = false
lib-log-rich = false
lib-registry = false
```

Then add pwshpy, and commit the `uv.lock` that uv writes:

```bash
uv add pwshpy
```

The lock names the exact version and the hash of every package, so each later install takes the same
files. pwshpy itself only names the lowest versions it works with. Without a cooldown or a lock, an
install takes the newest release of every package at that moment.

## Run it from the source code

```bash
git clone https://github.com/bitranox/pwshpy.git
cd pwshpy
uv sync --locked
uv run pwshpy --help
```

This uses the exact versions from the `uv.lock` of this repository.

## Update

```bash
uv tool upgrade pwshpy
```

The Python version, the extras and the cooldown you installed with are kept.

If it says "Nothing to upgrade" although there is a newer release, or fails with "Permission denied",
run the [install line](#install-pwshpy) again. It replaces the installation. When files in it belong
to root, take them back first (Linux and macOS):

```bash
sudo chown -R "$(id -un)" "$(uv tool dir)/pwshpy"
```

## Uninstall

```bash
uv tool uninstall pwshpy
```

Configuration files stay in place. `pwshpy config` shows where each setting comes from, so look them
up before you uninstall.
