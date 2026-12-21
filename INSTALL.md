# Installation Guide

> The CLI stack uses `rich-click`, which bundles `rich` styling on top of click-style ergonomics.

This guide collects every supported method to install `pwshpy`, including
isolated environments and system package managers. Pick the option that matches your workflow.

pwshpy needs Python 3.10 or newer. `uv` fetches a matching Python itself when the machine has none.


## We recommend `uv` to install the package

### `uv` = Ultra-fast Python package manager

> lightning-fast replacement for `pip`, `venv`, `pip-tools`, and `poetry`
written in Rust, compatible with PEP 621 (`pyproject.toml`)

### `uvx` = On-demand tool runner

> runs tools temporarily in isolated environments without installing them globally


## Install uv (if not already installed)

```bash
# macOS/Linux
curl -LsSf https://astral.sh/uv/install.sh | sh
# Windows (PowerShell)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

## One-shot run via uvx (no install needed)

```bash
uvx pwshpy@latest --help
```

## Persistent install as CLI tool

```bash
# install the CLI tool (isolated environment, added to PATH)
uv tool install pwshpy

# upgrade to latest
uv tool upgrade pwshpy
```

## Install as project dependency

```bash
uv venv && source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1
uv pip install pwshpy
```

## Optional extras

Two features need extra dependencies. Add the extra in brackets to any install method above:

```bash
uv tool install "pwshpy[full]"        # or: uv pip install "pwshpy[full]", pip install "pwshpy[full]"
uv tool install "pwshpy[journald]"
```

- `[full]` adds `pythonnet` and `clr-loader` for the .NET commands (`run`, `cmdlet`, `get_command`,
  `get_ad_user` and the other module shortcuts), which host PowerShell 7.6 in-process. The machine
  also needs the .NET 10 runtime and PowerShell 7.6 installed (or `PWSHPY_POWERSHELL_HOME` set to
  the PowerShell directory). Without the extra, a .NET call fails with `FeatureUnavailableError`.
- `[journald]` adds `systemd-python` for `get_win_event` on Linux. It builds a C extension, so it
  needs `libsystemd-dev` (or your distribution's equivalent) and a C compiler. Without it,
  `get_win_event` on Linux fails with `PlatformUnsupportedError`.

## Verify installation

After any install method, confirm the CLI is available:

```bash
pwshpy --version
```

---

## Installation via pip

```bash
# optional, install in a venv (recommended)
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
# install from PyPI
pip install pwshpy
# optional install from GitHub
pip install "git+https://github.com/bitranox/pwshpy"
# optional development install from local
pip install -e ".[dev]"
# optional install from local runtime only:
pip install .
```

## Per-User Installation (No Virtualenv)

```bash
# install from PyPI
pip install --user pwshpy
# optional install from GitHub
pip install --user "git+https://github.com/bitranox/pwshpy"
# optional install from local
pip install --user .
```

> Note: This respects PEP 668. Avoid using it on system Python builds marked as
> "externally managed". Ensure `~/.local/bin` (POSIX) is on your PATH so the CLI is available.

## pipx (Isolated CLI-Friendly Environment)

```bash
# install pipx via pip
python -m pip install pipx
# optional install pipx via apt
sudo apt install pipx
# install via pipx from PyPI
pipx install pwshpy
# optional install via pipx from GitHub
pipx install "git+https://github.com/bitranox/pwshpy"
# optional install from local
pipx install .
pipx upgrade pwshpy
# install from a Git tag (replace vX.Y.Z with a release tag)
pipx install "git+https://github.com/bitranox/pwshpy@vX.Y.Z"
```

## From Build Artifacts

```bash
python -m build
pip install dist/pwshpy-*.whl
pip install dist/pwshpy-*.tar.gz   # sdist
```

## Poetry or PDM Managed Environments

```bash
# Poetry
poetry add pwshpy     # as dependency
poetry install                          # for local dev

# PDM
pdm add pwshpy
pdm install
```

## Install Directly from Git

```bash
pip install "git+https://github.com/bitranox/pwshpy"
```

## System Package Managers (Optional Distribution Channels)

- Use [fpm](https://fpm.readthedocs.io/) to repackage the Python wheel into `.deb` or `.rpm` for distribution via `apt` or `yum`/`dnf`.

All methods register the `pwshpy` command on your PATH.

## Why we recommend uv: supply-chain protection

This repository commits a `uv.lock`. It pins every package the project needs, transitive
dependencies included, to an exact version and to the hashes of that version's files. The
`exclude-newer` setting under `[tool.uv]` in `pyproject.toml` adds a cooldown: uv leaves any
third-party release younger than that out of the lock. The project's own packages, listed under
`exclude-newer-package`, are exempt. An install from the lock (`uv sync --locked`, or a CI run started
by hand) therefore never takes a hijacked third-party release that is pulled again within the
cooldown, and a file whose hash does not match is refused. The nightly CI run is the exception: it
resolves afresh with a shorter cooldown of 2 days, to find a breaking dependency release early.

That protection stays in this repository. The installable package declares only lower bounds
(`>=`) for its dependencies, so a plain `pip install` takes the newest release of every transitive
dependency at the moment you run it. If one of them was hijacked an hour earlier, you get the
hijacked version. `pipx install` and `uv tool install` without options do the same.

To install the command line tool with a cooldown of your own, let uv skip any third-party release
younger than 7 days, transitive ones included. pwshpy and its own libraries are exempt here: a new
pwshpy can need a library release of the same day, and without the exemptions uv installs an older
pwshpy without saying so.

```bash
uv tool install --exclude-newer "7 days" \
    --exclude-newer-package pwshpy=false \
    --exclude-newer-package lib-cli-exit-tools=false \
    --exclude-newer-package lib-layered-config=false \
    --exclude-newer-package lib-log-rich=false \
    --exclude-newer-package lib-registry=false \
    pwshpy
```

To run the exact tree of this repository's lock instead:

```bash
git clone https://github.com/bitranox/pwshpy.git && cd pwshpy && uv sync --locked && uv run pwshpy --help
```

If you depend on pwshpy in your own project, give that project the same cooldown (7 days here, as
an example) and commit the `uv.lock` that `uv add pwshpy` writes:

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

