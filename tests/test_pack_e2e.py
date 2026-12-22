"""End-to-end: pack a script, RUN the artefact under a real PowerShell, unpack it again.

This is the contract proof for the packer.  Everything else in the suite checks what the
packer writes; this checks that what it writes actually works - the payload unpacks, uv
resolves the PEP 723 dependencies, local submodules import, the arguments arrive exactly as
typed, and the script's own exit code comes back through PowerShell.

These run in CI on purpose: GitHub's ubuntu, windows and macos runners all ship PowerShell and
the workflow installs ``uv``. The host is ``pwsh`` where it is on PATH, else ``powershell``; the
``PWSHPY_TEST_POWERSHELL`` environment variable names another one, which is how a Windows host
that has pwsh 7 runs the module under Windows PowerShell 5.1 (``PWSHPY_TEST_POWERSHELL=powershell``);
a host it names that cannot be found fails the collection, never skips the module, so a misspelled
selection cannot pass for a green run.
On Windows every runner starts under a process-scoped Bypass execution policy (see
``_process_scoped_execution_policy``). They skip cleanly when no PowerShell or ``uv`` is found, and
the dependency cases reach PyPI. Two tests stay ``local_only`` and never touch a runner: the ``mutating`` elevate test
(GitHub runners have passwordless sudo, so ``-m "not local_only"`` would really run it as root)
and the uv-absent test (it blanks ``PATH``/``HOME``, which can break process creation on Windows).
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import functools
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Generator, Iterator, Sequence
from pathlib import Path
from typing import IO, Any, ClassVar, NamedTuple, cast

import pytest
from elevation_doubles import (
    GIT_VARIABLES,
    HOME_VARIABLES,
    INTERPRETER_VARIABLES,
    LIBRARY_PATH_PLANTS,
    LIBRARY_VARIABLES,
    LOCAL_WHEEL_DISTRIBUTION,
    MANAGED_PYTHON_VARIABLES,
    NETWORK_SWITCHES,
    NETWORK_VARIABLES,
    NOT_A_GCM_VARIABLE,
    NOT_A_GIT_VARIABLE,
    OTHER_UID,
    PS1_INSTALLER_DOWNLOADERS,
    PS_SINGLE_QUOTES,
    REAL_ACCOUNT_CACHE_GROUP,
    RUNNING_AS_ROOT,
    UV_SOURCE_VARIABLES,
    data_home,
    default_uv_cache_dir,
    default_uv_cache_env,
    fetched_git_source,
    interpreter_probe_env,
    link_tools,
    managed_python_env,
    owned_by_another_account,
    plant_library_path,
    planted_managed_python,
    ps_literal,
    removing_a_new_account_temp_dir,
    second_prompts,
    session_uv_cache,
    trusted_managed_python,
    with_account_cache_home,
    with_data_home,
    with_download_doubles,
    with_known_folders,
    without_python_dir_check,
    write_download_double,
    write_fake_sudo,
    write_git_source,
    write_local_wheel,
    write_planted_environment,
    write_planted_python,
    write_planted_venv,
    write_recording_uv,
)

from pwshpy.adapters.native import elevation
from pwshpy.adapters.native.packer import pack_script, unpack_script
from pwshpy.domain.errors import ElevationDirectoryError
from pwshpy.domain.packing import CALLER_ENV_VAR, RUNNER_ENV_VAR, PackOptions

if sys.platform != "win32":
    import pwd

pytestmark = [pytest.mark.os_agnostic]


def _selected_powershell() -> str | None:
    """The PowerShell every runner here starts under (see the module docstring for the override).

    None only when nothing was selected and neither default is installed: the module then skips. An
    explicit selection that is not found fails instead, since a skip would hide the typo.
    """
    selected = os.environ.get("PWSHPY_TEST_POWERSHELL")
    if not selected:
        return shutil.which("pwsh") or shutil.which("powershell")
    found = shutil.which(selected)
    if found is None:
        pytest.fail(f"PWSHPY_TEST_POWERSHELL={selected!r} names no PowerShell on PATH", pytrace=False)
    return found


_PWSH = _selected_powershell()
_UV = shutil.which("uv")
#: Whether the host is Windows PowerShell 5.1 rather than pwsh.
_HOST_IS_WINDOWS_POWERSHELL = _PWSH is not None and Path(_PWSH).stem.lower() == "powershell"
#: Passed on every run: a run that finds no uv it may use must fail with 127, never fetch the network
#: installer, which would install uv into the real profile of whoever runs the suite (it did once,
#: on the dev VM, while the runner refused every uv during a RED run).
_NEVER_INSTALL_UV = "-PwshPyNoInstallUv"
#: The POSIX path the runner probes whatever the environment says (pack_runner.ps1).
_SYSTEM_WIDE_UV = "/usr/local/bin/uv"
#: Variables that point the runner's uv lookup at an install directory.
_UV_LOCATION_VARIABLES = ("XDG_BIN_HOME", "CARGO_HOME")
#: What an isolated child environment keeps from the caller's: no Windows program starts without
#: SYSTEMROOT (Winsock and Python's random source fail). Nothing else is inherited, so the
#: environment a test builds stays exactly the one it asserts on.
_START_VARIABLES = ("SYSTEMROOT",)


def _start_environment() -> dict[str, str]:
    """The caller's SYSTEMROOT, if it has one: the only variable an isolated child environment keeps."""
    return {name: os.environ[name] for name in _START_VARIABLES if name in os.environ}


if _PWSH is None or _UV is None:  # pragma: no cover - environment gate, not logic
    pytest.skip("the packer end-to-end test needs both pwsh and uv", allow_module_level=True)


class _UvLocation:
    """The directory the e2e runs put first on PATH so the runner finds uv there.

    On an elevated Windows host (CI's windows-latest, the dev VM) the runner accepts only a uv that
    no account other than the running one, Administrators and the system accounts can modify. A
    per-user uv passes that, but CI's uv sits in the hosted tool cache under the C: drive root, and
    a directory created there inherits the root's Authenticated Users Modify grant on a default
    Windows install, so the found uv cannot be relied on: the module fixture below points this at a
    copy in a directory only this account, SYSTEM and Administrators may change (no /setowner).
    """

    directory: Path = Path(_UV or "uv").parent


@pytest.fixture(scope="module", autouse=True)
def _process_scoped_execution_policy() -> Iterator[None]:
    """On Windows, start every runner of this module under a process-scoped Bypass execution policy.

    Windows PowerShell 5.1 on a client without a configured policy is Restricted and refuses to run
    any script file, so its arm would test nothing; pwsh 7 (RemoteSigned) runs them either way. The
    variable is what ``-ExecutionPolicy Bypass`` sets for its own process, inherited only by the
    processes this module starts, so both hosts are launched alike and the machine's policy is never
    changed. Elsewhere PowerShell has no execution policy to set.
    """
    if sys.platform != "win32":
        yield
        return
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PSExecutionPolicyPreference", "Bypass")
        yield


@pytest.fixture(scope="module", autouse=True)
def _pwsh_cache_in_a_scratch_directory(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """On POSIX, point XDG_CACHE_HOME at a scratch directory for every process this module starts ([123]).

    pwsh writes its own cache (StartupProfileData-NonInteractive, ModuleAnalysisCache) below
    $XDG_CACHE_HOME/powershell, else ~/.cache/powershell: the real account's, root's on a root run of
    the suite, as uv's cache was before [111]. The variable also keeps a runner given no
    PWSHPY_PACK_CACHE out of the real ~/.cache. A test that sets XDG_CACHE_HOME itself still wins.
    Windows is left as it is: pwsh caches below LOCALAPPDATA there, which only the tests given
    :func:`_isolated_cache` point elsewhere, and moving it for every test would move uv's defaults too.
    """
    if sys.platform == "win32":
        yield
        return
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("xdg-cache")))
        yield


@pytest.fixture(scope="module", autouse=True)
def _uv_the_runner_trusts(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Give an elevated Windows run a uv it trusts; elsewhere the found uv is used as it is."""
    if not _windows_elevated():
        yield
        return
    trusted = _trusted_uv(tmp_path_factory.mktemp("module-uv"))
    assert trusted is not None
    _UvLocation.directory = trusted.parent
    try:
        yield
    finally:
        _UvLocation.directory = Path(_UV or "uv").parent
        shutil.rmtree(trusted.parent, ignore_errors=True)


_ENTRY_WITH_SUBMODULE = """import sys
from pkg import helper

print("greeting:" + helper.greet())
print("argv:" + repr(sys.argv[1:]))
sys.exit(helper.EXIT_CODE)
"""

_ENTRY_WITH_DEPENDENCY = """# /// script
# requires-python = ">=3.10"
# dependencies = ["cowsay"]
# ///
import cowsay

print("dependency:" + cowsay.__name__)
"""


def _run(
    runner: Path,
    *arguments: str,
    env: dict[str, str] | None = None,
    host: str | None = None,
    session: str | None = None,
    command: Callable[[str], str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a packed runner the way a user would, and capture everything it produced.

    ``host`` names another PowerShell executable to start (default: the selected one); ``session`` is
    PowerShell run first in the caller's session, as a profile would, before the runner is invoked
    from it with ``&`` (its exit code passed on). ``command`` builds the whole ``-Command`` text
    around the runner's ``& 'runner' ...`` invocation instead, for a test that reads the session's
    state after the runner returned to it, as an interactive console does.
    """
    assert _PWSH is not None
    child_env = {**os.environ, **(env or {})}
    # The uv the runner finds must be the one this test found, so a PATH-less environment
    # does not silently exercise the network installer.
    child_env["PATH"] = os.pathsep.join([str(_UvLocation.directory), child_env.get("PATH", "")])
    # Pin the packed script's stdout to UTF-8 and decode it as UTF-8, so a non-ASCII argument
    # round-trips through the assertion regardless of the host's console code page. Without this,
    # `text=True` decodes the child's UTF-8 output as cp1252 on Windows and mangles it - a capture
    # artefact, not a packer defect (the argument reaches sys.argv intact either way).
    child_env["PYTHONIOENCODING"] = "utf-8"
    # Never a Python download into a real user directory ([92]): uv uses what is installed.
    child_env["UV_PYTHON_DOWNLOADS"] = "never"
    # Nor a script environment in the real user's uv cache ([93]), unless the test names its own.
    child_env.setdefault("UV_CACHE_DIR", str(session_uv_cache()))
    runner = _as_this_invoker(runner, arguments)
    words = [str(runner), _NEVER_INSTALL_UV, *arguments]
    invocation = ["-File", *words]
    quoted = " ".join(ps_literal(word) for word in words)
    if session is not None:
        invocation = ["-Command", f"{session}; & {quoted}; exit $LASTEXITCODE"]
    if command is not None:
        invocation = ["-Command", command(f"& {quoted}")]
    return subprocess.run(  # noqa: S603 - fixed argv built from a resolved interpreter path
        [host or _PWSH, "-NoProfile", "-NonInteractive", *invocation],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        env=child_env,
    )


def _host_elevated() -> bool:
    """Whether the suite itself runs elevated: as root, or with a Windows administrator token."""
    return RUNNING_AS_ROOT or _windows_elevated()


#: What a whole-runner stand-in starts with in place of the elevation probe (see _elevation_stand_in).
_STAND_IN_PROBE = "function Test-PwshPyElevated {\n    return "


def _as_this_invoker(runner: Path, arguments: Sequence[str]) -> Path:
    """The runner a test of an UNELEVATED run executes: ``runner`` itself, or on an elevated host a
    stand-in whose probe answers not elevated ([92]).

    The real probe would take the elevated path there (only a uv-managed Python, which a host may not
    have and the suite never downloads), so the same test would test something else as root or on an
    elevated Windows CI runner. A runner that is already a stand-in, or a run asking to elevate, is
    left as it is.
    """
    if not _host_elevated() or "-PwshPyElevate" in arguments:
        return runner
    if _STAND_IN_PROBE in runner.read_text(encoding="utf-8"):
        return runner
    return _elevation_stand_in(runner, runner.with_name(runner.stem + ".unelevated.ps1"), elevated="$false")


def _project(root: Path, *, exit_code: int = 0) -> Path:
    """Write an entry script that imports a local package submodule."""
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "helper.py").write_text(
        f'EXIT_CODE = {exit_code}\n\n\ndef greet():\n    return "hello from the submodule"\n'
    )
    entry = root / "app.py"
    entry.write_text(_ENTRY_WITH_SUBMODULE)
    return entry


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="pwsh caches below XDG_CACHE_HOME only on POSIX")
def test_pwsh_keeps_its_cache_in_the_modules_scratch_directory(tmp_path: Path) -> None:
    """[123]: the pwsh a test starts is handed the module's scratch XDG_CACHE_HOME (the fixture above),
    so it keeps its own cache (StartupProfileData-NonInteractive, ModuleAnalysisCache) there and never
    in the real account's ~/.cache/powershell. Asked of the child itself: pwsh writes that cache only
    when its startup profile changed, so the file's presence cannot be the check."""
    assert _PWSH is not None
    seen = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-Command", "[Console]::Out.Write($env:XDG_CACHE_HOME)"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert seen.returncode == 0, seen.stderr
    assert Path(seen.stdout).is_relative_to(tmp_path.parent), f"pwsh caches below {seen.stdout!r}"


def _isolated_cache(tmp_path: Path) -> dict[str, str]:
    """Point the runner's extraction cache and uv's cache at temp dirs so tests never touch the real ones.

    ``UV_CACHE_DIR`` too: a run given only this mapping (the whole-runner stand-ins, the concurrent
    cold start) would otherwise build its script environment in the real user's uv cache ([93]). And
    uv's default cache, the one an elevated run falls back to after dropping ``UV_CACHE_DIR`` (X21 P3).
    """
    return {
        "PWSHPY_PACK_CACHE": str(tmp_path / "cache"),
        "UV_CACHE_DIR": str(session_uv_cache()),
        **default_uv_cache_env(tmp_path),
    }


def _has_passwordless_sudo() -> bool:
    """Whether ``sudo`` runs without a password prompt (POSIX only, safe on any OS).

    A ``skipif`` condition is evaluated at COLLECTION time on every platform, so it must not
    raise where ``sudo`` is absent: on Windows ``shutil.which`` returns ``None`` and we stop
    before a subprocess that would raise ``FileNotFoundError`` and abort the whole module.
    """
    if shutil.which("sudo") is None:
        return False
    return subprocess.run(["sudo", "-n", "true"], capture_output=True, check=False).returncode == 0  # noqa: S607


def test_packed_script_runs_and_imports_its_submodule(tmp_path: Path) -> None:
    """The headline case: one file in, a working program out."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "greeting:hello from the submodule" in result.stdout


def test_packed_script_returns_its_own_exit_code(tmp_path: Path) -> None:
    """A nonzero exit must survive Python -> uv -> PowerShell, or scripting on it is useless."""
    manifest = pack_script(_project(tmp_path, exit_code=42))
    result = _run(Path(manifest.output_path), env=_isolated_cache(tmp_path))
    assert result.returncode == 42, result.stderr


_ENTRY_REPORTING_MODULE_PATH = 'import os\n\nprint("modules:" + os.environ.get("PSModulePath", "<absent>"))\n'


@pytest.mark.os_windows
@pytest.mark.skipif(
    sys.platform != "win32" or shutil.which("pwsh") is None or shutil.which("powershell") is None,
    reason="needs Windows with both pwsh 7 and Windows PowerShell 5.1",
)
def test_windows_powershell_started_below_pwsh_7_runs_the_script(tmp_path: Path) -> None:
    """[310]: Windows PowerShell 5.1 started below a pwsh 7 process (pwsh 7 -> python -> powershell.exe)
    inherits pwsh 7's PSModulePath, whose module directories come before its own, so it cannot load its
    own Microsoft.PowerShell.Utility / Security pieces: the runner's Get-FileHash failed to load and the
    run stopped with "does not match its recorded hashes". The runner resolves its own modules from 5.1's
    default path and gives the packed script the caller's PSModulePath back unchanged.

    The module path is the one a pwsh 7 child hands down (pwsh 7 rewrites it at startup); pwsh 7 does not
    pass it to a powershell.exe it starts itself, only to any other program, so python starts 5.1 here.
    """
    pwsh = shutil.which("pwsh")
    powershell = shutil.which("powershell")
    assert pwsh is not None and powershell is not None
    handed_down = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", "[Console]::Out.Write($env:PSModulePath)"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert handed_down.returncode == 0, handed_down.stderr
    module_path = handed_down.stdout
    assert "\\PowerShell\\" in module_path, module_path
    entry = tmp_path / "app.py"
    entry.write_text(_ENTRY_REPORTING_MODULE_PATH)
    manifest = pack_script(entry)
    env = {**_isolated_cache(tmp_path), "PSModulePath": module_path}
    result = _run(Path(manifest.output_path), env=env, host=powershell)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"modules:{module_path}" in result.stdout.splitlines(), result.stdout


def _module_path_readback(run: str) -> str:
    """A session that runs the runner with ``run`` and then reports, on its own last three lines,
    whether its PSModulePath is still what it was before, the runner's exit code (or what it threw),
    and the value itself."""
    return (
        "$before = $env:PSModulePath; $code = ''; "
        f"try {{ {run}; $code = [string]$LASTEXITCODE }} catch {{ $code = 'threw: ' + $_.Exception.Message }}; "
        '[Console]::Out.Write("`nSAME=" + ($env:PSModulePath -ceq $before) + "`nCODE=" + $code + '
        '"`nAFTER=" + $env:PSModulePath)'
    )


def _corrupt_payload(runner: Path) -> None:
    """Flip the first payload character to another base64 symbol: it still decodes, its hash differs.

    Bytes in, bytes out: a text round trip would re-encode the runner and turn every LF into CRLF on
    Windows, so a failure could come from the rewrite rather than from the hash check under test.
    """
    lines = runner.read_bytes().split(b"\n")
    start = next(i for i, line in enumerate(lines) if line.strip() == b"$PwshPyPayload = @'")
    body = lines[start + 1]
    lines[start + 1] = (b"B" if body[:1] != b"B" else b"C") + body[1:]
    runner.write_bytes(b"\n".join(lines))


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")
@pytest.mark.parametrize("host", ["powershell", "pwsh"])
@pytest.mark.parametrize(
    ("arguments", "corrupt", "expected_code"),
    [
        pytest.param(("-PwshPyInfo",), False, "0", id="info"),
        pytest.param(("-PwshPyHelp",), False, "0", id="help"),
        pytest.param(("-PwshPyUv",), False, "64", id="usage-error"),
        pytest.param(("-PwshPyUv", r"C:\pwshpy-no-such-dir\uv.exe"), False, "127", id="missing-uv"),
        pytest.param((), True, "threw: ", id="corrupt-payload"),
        pytest.param((), False, "0", id="script-ran"),
    ],
)
def test_windows_powershell_gets_its_module_path_back_on_every_exit(
    tmp_path: Path, arguments: tuple[str, ...], corrupt: bool, expected_code: str, host: str
) -> None:
    """[310]: under Windows PowerShell 5.1 the runner narrows its process's PSModulePath to 5.1's own
    module directory. Run from an interactive 5.1 console (``.\\tool.ps1``) it runs in the console's
    process, so it hands the caller's value back on EVERY way out - a switch that exits early, a usage
    error, a failure exit, a terminating error, the script's own exit - never only on the path that
    runs the script: the console would otherwise keep the narrowed value and stop autoloading its
    modules (PowerShellGet, Pester, the user's own). One 5.1 process runs the runner with ``&`` and
    then reads its PSModulePath, as that console would. pwsh 7 narrows its own when this process holds an
    administrator token, and puts directories of its own in front of the caller's as it starts."""
    powershell = shutil.which(host)
    if powershell is None:
        pytest.skip(f"no {host} on PATH")
    manifest = pack_script(_project(tmp_path))
    runner = Path(manifest.output_path)
    if corrupt:
        _corrupt_payload(runner)
    modules = tmp_path / "modules"
    modules.mkdir()
    caller_value = os.pathsep.join([str(modules), os.environ.get("PSMODULEPATH", "")])
    env = {**_isolated_cache(tmp_path), "PSMODULEPATH": caller_value}
    result = _run(runner, *arguments, env=env, host=powershell, command=_module_path_readback)
    same, code, after = result.stdout.splitlines()[-3:]
    assert code.startswith(f"CODE={expected_code}"), result.stdout + result.stderr
    if corrupt:
        assert "corrupt" in code.lower(), result.stdout + result.stderr
    assert same == "SAME=True", result.stdout + result.stderr
    if host == "powershell":
        assert after == f"AFTER={caller_value}", result.stdout + result.stderr
    assert str(modules) in after.removeprefix("AFTER=").split(os.pathsep), result.stdout + result.stderr


def test_packed_script_returns_its_own_exit_code_under_native_error_action(tmp_path: Path) -> None:
    """A caller's session (a profile) may set ``$PSNativeCommandUseErrorActionPreference``; under the
    runner's ``$ErrorActionPreference = 'Stop'`` the script's nonzero exit then threw
    NativeCommandExitException and the caller got 1. The script's own code comes back regardless."""
    manifest = pack_script(_project(tmp_path, exit_code=42))
    result = _run(
        Path(manifest.output_path),
        env=_isolated_cache(tmp_path),
        session="$PSNativeCommandUseErrorActionPreference = $true",
    )
    assert "NativeCommandExitException" not in result.stderr, result.stderr
    assert result.returncode == 42, result.stderr


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(["plain", "two"], id="plain"),
        pytest.param(["with space", "trailing "], id="spaces"),
        pytest.param(['embedded "quotes"', "it's"], id="quotes"),
        pytest.param(["", "after-empty"], id="empty-string"),
        pytest.param(["-v", "-d", "-ErrorAction"], id="powershell-common-parameter-names"),
        pytest.param(["--flag", "value", "--other=x"], id="unix-flags"),
        pytest.param(["grüße", "日本語", "emoji-\U0001f600"], id="unicode"),
    ],
)
def test_arguments_arrive_exactly_as_typed(tmp_path: Path, arguments: Sequence[str]) -> None:
    """Every argument reaches sys.argv unchanged.

    The awkward cases are the point: PowerShell would bind -v/-d to its own common
    parameters if the runner declared any, and 5.1 re-quotes arguments on their way to a
    native executable, which is why the vector travels out of band.
    """
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), *arguments, env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stderr
    assert f"argv:{list(arguments)!r}" in result.stdout


def _foreign_switches(tmp_path: Path) -> list[list[str]]:
    """Runner switches a caller may forward after ``--`` without writing them (case varied on purpose)."""
    return [
        ["-PwshPyUv", str(tmp_path / "no-such-dir" / "uv")],
        ["-pwshpyhelp"],
        ["-PWSHPYINFO"],
        ["-PwshPyClean"],
        ["-PwshPyRelay", str(tmp_path / "relay")],
        ["-PwshPyRelayCwd", str(tmp_path)],
        ["-PwshPyRelaunched"],
    ]


@pytest.mark.parametrize("which", range(7), ids=["uv-pin", "help", "info", "clean", "relay", "relay-cwd", "relaunched"])
def test_a_runner_switch_after_the_double_dash_is_the_scripts_own(tmp_path: Path, which: int) -> None:
    """[420]: after ``--`` nothing is a runner switch, in any case, so forwarded text cannot steer the runner.

    A caller that forwards arguments it did not write (an elevated update rerunning a standard
    user's command) writes ``--`` in front of them; before the fix the runner read its -PwshPy*
    switches anywhere on the line, case ignored, so a forwarded ``-PwshPyUv`` picked the uv. The
    ``--`` itself is consumed, as the .sh runner does, so the script gets exactly the forwarded words.
    """
    forwarded = _foreign_switches(tmp_path)[which]
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), "--", *forwarded, env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"argv:{forwarded!r}" in result.stdout, result.stdout + result.stderr


def test_only_the_first_double_dash_ends_the_runner_switches(tmp_path: Path) -> None:
    """The first ``--`` is the runner's and consumed; a second one reaches the script as typed."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), "--", "--", "-v", env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "argv:['--', '-v']" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("arguments", "argv"),
    [
        pytest.param(["a", "--", "b"], ["a", "--", "b"], id="scripts-own-separator"),
        pytest.param(["a", "--", "-PwshPyInfo"], ["a", "--", "-PwshPyInfo"], id="switch-after-the-scripts-separator"),
    ],
)
def test_a_double_dash_after_a_script_argument_is_the_scripts_and_still_ends_the_switches(
    tmp_path: Path, arguments: list[str], argv: list[str]
) -> None:
    """[420]: a ``--`` after a script argument reaches the script as before (``tool a -- b`` keeps working,
    as on the .sh), and no runner switch is read after it either."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), *arguments, env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"argv:{argv!r}" in result.stdout, result.stdout + result.stderr


def test_the_elevated_relaunch_keeps_the_double_dash_boundary(tmp_path: Path) -> None:
    """[420]: the relaunch puts ``--`` in front of the script's words, so the elevated child reads none of
    them as a switch of its own: a forwarded -PwshPyHelp reaches the script, also after the relaunch."""
    manifest = pack_script(_project(tmp_path))
    result = _run_whole_runner_elevated(
        tmp_path, Path(manifest.output_path), "--", "-PwshPyHelp", "-pwshpyclean", env=_isolated_cache(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "argv:['-PwshPyHelp', '-pwshpyclean']" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(["-PwshPyInfo", "--", "plain"], id="before-the-double-dash"),
        pytest.param(["plain", "-pwshpyinfo"], id="after-a-script-argument"),
    ],
)
def test_runner_switches_before_the_double_dash_still_apply(tmp_path: Path, arguments: list[str]) -> None:
    """Control for [420]: a switch in front of ``--``, also after a script argument and in any case, is
    still the runner's (existing callers keep working): -PwshPyInfo prints the manifest, runs nothing."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), *arguments, env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "greeting:" not in result.stdout, result.stdout
    assert manifest.payload_sha256 in result.stdout, result.stdout


def test_pep723_dependency_is_resolved_by_uv(tmp_path: Path) -> None:
    """The entry's inline metadata must reach uv, which means it must ride on the shim."""
    entry = tmp_path / "app.py"
    entry.write_text(_ENTRY_WITH_DEPENDENCY)
    manifest = pack_script(entry)
    result = _run(Path(manifest.output_path), env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "dependency:cowsay" in result.stdout


def test_with_packages_dependency_is_resolved_by_uv(tmp_path: Path) -> None:
    """--with covers a script that declares nothing inline."""
    entry = tmp_path / "app.py"
    entry.write_text('import cowsay\n\nprint("dependency:" + cowsay.__name__)\n')
    manifest = pack_script(entry, options=PackOptions(with_packages=["cowsay"]))
    result = _run(Path(manifest.output_path), env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "dependency:cowsay" in result.stdout


def _plant_witness(cache_dir: Path) -> Path:
    """Drop a file the manifest knows nothing about, to observe whether extraction re-ran.

    Extracted files cannot be timed: their mtimes come from the archive, which the packer
    pins to the zip epoch so that identical sources hash identically.  A stray file is the
    honest probe - re-extraction wipes the directory, cache reuse leaves it alone.
    """
    witness = cache_dir / "witness.txt"
    witness.write_text("planted")
    return witness


def test_second_run_reuses_the_extraction_cache(tmp_path: Path) -> None:
    """The cache is keyed by payload hash, so a repeat run must not unpack again."""
    manifest = pack_script(_project(tmp_path))
    environment = _isolated_cache(tmp_path)
    assert _run(Path(manifest.output_path), env=environment).returncode == 0
    witness = _plant_witness(tmp_path / "cache" / manifest.payload_sha256[:16])
    assert _run(Path(manifest.output_path), env=environment).returncode == 0
    assert witness.exists(), "the payload was extracted a second time"


def test_concurrent_cold_starts_do_not_race(tmp_path: Path) -> None:
    """Two cold-cache runs of the same pack must both succeed, not stomp each other's extraction.

    Launches both processes against one empty cache so they contend for the first extraction;
    the runner's lock must serialize it so neither yanks the directory the other runs from.
    """
    runner = _as_this_invoker(Path(pack_script(_project(tmp_path)).output_path), ())
    environment = {
        **os.environ,
        "PATH": os.pathsep.join([str(_UvLocation.directory), os.environ.get("PATH", "")]),
        "UV_PYTHON_DOWNLOADS": "never",
        **_isolated_cache(tmp_path),
    }
    assert _PWSH is not None
    argv = [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(runner), _NEVER_INSTALL_UV, "concurrent"]
    first = subprocess.Popen(  # noqa: S603 - the test's own runner argv
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
    )
    second = subprocess.Popen(  # noqa: S603 - the test's own runner argv
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
    )
    out_a, err_a = first.communicate(timeout=300)
    out_b, err_b = second.communicate(timeout=300)
    assert first.returncode == 0, err_a
    assert second.returncode == 0, err_b
    assert "greeting:hello from the submodule" in out_a
    assert "greeting:hello from the submodule" in out_b


def test_clean_switch_forces_a_fresh_extraction(tmp_path: Path) -> None:
    """-PwshPyClean is the escape hatch when a cached tree needs discarding."""
    manifest = pack_script(_project(tmp_path))
    environment = _isolated_cache(tmp_path)
    assert _run(Path(manifest.output_path), env=environment).returncode == 0
    witness = _plant_witness(tmp_path / "cache" / manifest.payload_sha256[:16])
    assert _run(Path(manifest.output_path), "-PwshPyClean", env=environment).returncode == 0
    assert not witness.exists(), "-PwshPyClean did not discard the cached extraction"


def test_tampered_cache_is_detected_and_replaced(tmp_path: Path) -> None:
    """A cached tree may later be executed elevated, so tampering must never survive a run."""
    manifest = pack_script(_project(tmp_path))
    environment = _isolated_cache(tmp_path)
    assert _run(Path(manifest.output_path), env=environment).returncode == 0
    planted = tmp_path / "cache" / manifest.payload_sha256[:16] / "pkg" / "helper.py"
    planted.write_text('EXIT_CODE = 0\n\n\ndef greet():\n    return "TAMPERED"\n')
    result = _run(Path(manifest.output_path), env=environment)
    assert result.returncode == 0, result.stderr
    assert "TAMPERED" not in result.stdout
    assert "greeting:hello from the submodule" in result.stdout


def test_corrupt_payload_is_rejected_before_extraction(tmp_path: Path) -> None:
    """A payload damaged in transit must fail with a clear message, not a cryptic zip error."""
    manifest = pack_script(_project(tmp_path))
    runner = Path(manifest.output_path)
    _corrupt_payload(runner)
    result = _run(runner, env=_isolated_cache(tmp_path))
    assert result.returncode != 0
    assert "corrupt" in (result.stdout + result.stderr).lower()


def test_info_switch_reports_the_manifest_without_running(tmp_path: Path) -> None:
    """-PwshPyInfo inspects an artefact you were handed, without executing its payload."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), "-PwshPyInfo", env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stderr
    assert manifest.payload_sha256 in result.stdout
    assert "pkg/helper.py" in result.stdout
    assert "greeting:" not in result.stdout


def test_help_switch_explains_how_to_unpack_and_repack(tmp_path: Path) -> None:
    """Whoever is handed the artefact must be able to read what it is and rebuild it."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), "-PwshPyHelp", env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "uvx pwshpy unpack" in result.stdout
    assert "uvx pwshpy pack src/app.py" in result.stdout
    assert "-PwshPyInfo" in result.stdout
    assert "greeting:" not in result.stdout


@pytest.mark.local_only
def test_no_install_uv_fails_cleanly_when_uv_is_absent(tmp_path: Path) -> None:
    """The opt-out must fail loudly with exit 127, never reach for the network installer.

    Stays ``local_only``: it blanks PATH and HOME to hide every uv, which is safe on POSIX but
    can break process creation on a Windows runner, so it never runs in CI. A system-wide uv at
    the fixed path the runner also probes cannot be hidden by the environment, so on such a
    machine the premise cannot be set up and the test skips rather than report the runner wrong.
    """
    if os.name != "nt" and Path(_SYSTEM_WIDE_UV).exists():
        pytest.skip(f"a system-wide uv at {_SYSTEM_WIDE_UV} cannot be hidden from the runner")
    manifest = pack_script(_project(tmp_path))
    empty = tmp_path / "empty-path"
    empty.mkdir()
    barren = tmp_path / "barren-home"
    barren.mkdir()
    # On an elevated Windows host the plain runner would make its folder in the real Common Files.
    runner = _as_this_invoker(Path(manifest.output_path), [_NEVER_INSTALL_UV])
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [str(_PWSH), "-NoProfile", "-NonInteractive", "-File", str(runner), _NEVER_INSTALL_UV],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        # An empty PATH is not enough: the runner also probes the well-known per-user install
        # dirs (and XDG_BIN_HOME / CARGO_HOME when set), so the home directory has to be barren
        # too and those variables gone, or it finds the real uv there.
        env={
            **{k: v for k, v in os.environ.items() if k not in _UV_LOCATION_VARIABLES},
            "PATH": str(empty),
            "HOME": str(barren),
            "USERPROFILE": str(barren),
            "LOCALAPPDATA": str(barren),
            **_isolated_cache(tmp_path),
        },
    )
    assert result.returncode == 127
    assert "uv" in result.stderr


@pytest.mark.local_only
@pytest.mark.mutating
@pytest.mark.os_posix
@pytest.mark.skipif(not _has_passwordless_sudo(), reason="needs passwordless sudo")
def test_elevate_switch_runs_the_script_as_root(tmp_path: Path) -> None:
    """-PwshPyElevate must run the script elevated AND hand back its output and exit code.

    Marked mutating because sudo resets the environment: the elevated child cannot see
    PWSHPY_PACK_CACHE, so it unpacks into root's real cache rather than a temp one.

    This guards a specific trap: a PowerShell function returns everything written to its
    output stream, so relaying the child's exit code through a return value silently
    swallowed the child's stdout and reported success for every run.
    """
    _needs_managed_python()  # _run forbids downloads, so the script needs a managed Python installed
    entry = tmp_path / "who.py"
    entry.write_text('import os\nimport sys\n\nprint("euid:%d" % os.geteuid())\nsys.exit(9)\n')
    manifest = pack_script(entry)
    result = _run(Path(manifest.output_path), "-PwshPyElevate")
    assert result.returncode == 9, result.stderr
    assert "euid:0" in result.stdout


def _sudo_double_env(tmp_path: Path, bin_dir: Path) -> dict[str, str]:
    """The environment of a run whose ``sudo`` is a :func:`write_fake_sudo` double in ``bin_dir``.

    The double runs the relaunch as this account, which root's own home ([220]) shuts out: uv, looking for
    managed Pythons below that home's XDG_DATA_HOME, would stop on the unreadable directory unless a
    virtual environment in the working directory answers first (a real relaunch runs as root, which can
    read it). An empty managed-Python directory of the test's own keeps uv on the PATH's Python wherever
    the run starts.
    """
    return {
        **_isolated_cache(tmp_path),
        **managed_python_env(tmp_path, managed=None),
        "PATH": os.pathsep.join([str(bin_dir), os.environ.get("PATH", "")]),
    }


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_elevate_switch_exits_77_when_sudo_refuses(tmp_path: Path) -> None:
    """A refused sudo is exit 77 (EX_NOPERM), told apart from the script's own exit 1."""
    entry = tmp_path / "who.py"
    marker = tmp_path / "ran.marker"
    entry.write_text(f'open({str(marker)!r}, "w").close()\n')
    manifest = pack_script(entry)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    write_fake_sudo(bin_dir, grant=False)
    environment = _sudo_double_env(tmp_path, bin_dir)
    result = _run(Path(manifest.output_path), "-PwshPyElevate", env=environment)
    assert result.returncode == 77, result.stderr
    assert "pwshpy: elevation declined" in result.stderr
    assert not marker.exists(), "the packed script ran although sudo refused"


def _packed_to_elevate(tmp_path: Path, *, grant: bool, elevate: bool = True) -> tuple[Path, Path, Path, dict[str, str]]:
    """A marker-writing script packed with ``elevate``, a sudo double on PATH: runner, marker, call log, env."""
    entry = tmp_path / "who.py"
    marker = tmp_path / "ran.marker"
    entry.write_text(
        f'import sys\nopen({str(marker)!r}, "w").close()\nprint("argv:" + repr(sys.argv[1:]))\nsys.exit(9)\n'
    )
    runner = Path(pack_script(entry, options=PackOptions(elevate=elevate)).output_path)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo-calls.txt"
    write_fake_sudo(bin_dir, grant=grant, calls=calls)
    return runner, marker, calls, _sudo_double_env(tmp_path, bin_dir)


def _relaunches(calls: Path, runner: Path) -> list[str]:
    """The relaunches the sudo double logged: each ``sudo -n ... -File <runner> ...`` call."""
    if not calls.exists():
        return []
    return [call for call in calls.read_text(encoding="utf-8").splitlines() if f" -File {runner} " in f"{call} "]


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_a_runner_packed_to_elevate_relaunches_once_without_the_switch(tmp_path: Path) -> None:
    """``pwshpy pack --elevate``: started without -PwshPyElevate, the .ps1 relaunches under sudo by itself
    and the script's exit code comes back. The sudo double runs the relaunch as this account (as a
    sudoers runas_default other than root would), so only the relaunch's own marker keeps it from asking
    sudo again and again: exactly one relaunch."""
    runner, marker, calls, environment = _packed_to_elevate(tmp_path, grant=True)
    result = _run(runner, "a b", env=environment)
    assert result.returncode == 9, result.stdout + result.stderr
    assert marker.exists(), "the packed script never ran: " + result.stderr
    assert "argv:['a b']" in result.stdout, result.stdout
    relaunches = _relaunches(calls, runner)
    assert len(relaunches) == 1, relaunches


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_a_runner_packed_to_elevate_is_declined_like_the_switch(tmp_path: Path) -> None:
    """A refused sudo for a .ps1 packed with --elevate is the same exit 77 as -PwshPyElevate."""
    runner, marker, _, environment = _packed_to_elevate(tmp_path, grant=False)
    result = _run(runner, env=environment)
    assert result.returncode == 77, result.stdout + result.stderr
    assert "pwshpy: elevation declined" in result.stderr
    assert not marker.exists(), "the packed script ran although sudo refused"


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
@pytest.mark.parametrize("switch", ["-PwshPyHelp", "-PwshPyInfo"])
def test_help_and_info_of_a_runner_packed_to_elevate_never_elevate(tmp_path: Path, switch: str) -> None:
    """-PwshPyHelp and -PwshPyInfo need no elevation, also in a .ps1 packed with --elevate; the manifest
    says the runner elevates by default."""
    runner, marker, calls, environment = _packed_to_elevate(tmp_path, grant=True)
    result = _run(runner, switch, env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not calls.exists(), f"sudo was called for {switch}: " + calls.read_text(encoding="utf-8")
    assert not marker.exists(), f"the packed script ran for {switch}"
    if switch == "-PwshPyInfo":
        assert "elevate    : yes (relaunches itself elevated first)" in result.stdout.splitlines(), result.stdout


@pytest.mark.parametrize("elevate", [False, True], ids=["default", "elevate"])
def test_info_names_whether_the_runner_elevates_by_default(tmp_path: Path, elevate: bool) -> None:
    """-PwshPyInfo shows the elevation default the pack recorded."""
    entry = tmp_path / "app.py"
    entry.write_text("print('hi')\n")
    manifest = pack_script(entry, options=PackOptions(elevate=elevate))
    result = _run(Path(manifest.output_path), "-PwshPyInfo", env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    expected = (
        "elevate    : yes (relaunches itself elevated first)"
        if elevate
        else "elevate    : no (only with -PwshPyElevate)"
    )
    assert expected in result.stdout.splitlines(), result.stdout


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_the_relaunch_passes_the_verbose_switch_on(tmp_path: Path) -> None:
    """-PwshPyVerbose reaches the elevated run, the one that prints, and never the script; after ``--``
    the same word is the script's and the relaunch gets no switch."""
    runner, _, calls, environment = _packed_to_elevate(tmp_path, grant=True)
    result = _run(runner, "-PwshPyVerbose", "word", env=environment)
    assert result.returncode == 9, result.stdout + result.stderr
    assert "argv:['word']" in result.stdout, result.stdout
    (relaunch,) = _relaunches(calls, runner)
    assert " -PwshPyVerbose -- word" in relaunch, relaunch
    calls.unlink()
    result = _run(runner, "--", "-PwshPyVerbose", env=environment)
    assert "argv:['-PwshPyVerbose']" in result.stdout, result.stdout + result.stderr
    (relaunch,) = _relaunches(calls, runner)
    assert " -- -PwshPyVerbose" in relaunch, relaunch
    assert relaunch.count("-PwshPyVerbose") == 1, relaunch


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_elevate_switch_forwards_the_clean_switch(tmp_path: Path) -> None:
    """-PwshPyClean survives the relaunch: a stray file in the cached tree is gone afterwards."""
    manifest = pack_script(_project(tmp_path, exit_code=4))
    runner = Path(manifest.output_path)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    write_fake_sudo(bin_dir, grant=True)
    environment = _sudo_double_env(tmp_path, bin_dir)
    assert _run(runner, env=environment).returncode == 4
    # The .ps1 leaves its lock file beside the extraction; only the directory is the cached tree.
    caches = [path for path in (tmp_path / "cache").iterdir() if path.is_dir()]
    assert len(caches) == 1
    # Not a payload file, so the per-file hash check alone never removes it; only a clean does.
    stray = caches[0] / "stray.txt"
    stray.write_text("left over")
    result = _run(runner, "-PwshPyElevate", "-PwshPyClean", env=environment)
    assert result.returncode == 4, result.stderr
    assert "greeting:hello from the submodule" in result.stdout
    assert not stray.exists(), "-PwshPyClean was dropped by the elevated relaunch"


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
@pytest.mark.parametrize(
    ("cached", "per_parent"),
    [(True, False), (False, False), (True, True)],
    ids=["credential-cached", "timestamp-timeout-0", "timestamp-type-ppid"],
)
def test_elevate_switch_never_lets_sudo_prompt_twice(tmp_path: Path, cached: bool, per_parent: bool) -> None:
    """[136-sh]: the .ps1 relaunch on POSIX asks once (``sudo -v``), checks with ``sudo -n -v`` that a
    credential was cached and relaunches with ``sudo -n``: sudo never prompts again. Where it caches
    nothing (``timestamp_timeout=0``) the run is declined (exit 77) and the script never runs. [R8]:
    under ``timestamp_type=ppid`` the relaunch is a child of the pwsh that ran ``-v``, so it runs."""
    entry = tmp_path / "who.py"
    marker = tmp_path / "ran.marker"
    entry.write_text(f'open({str(marker)!r}, "w").close()\n')
    manifest = pack_script(entry)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo-calls.txt"
    write_fake_sudo(bin_dir, grant=True, cached=cached, per_parent=per_parent, calls=calls)
    environment = _sudo_double_env(tmp_path, bin_dir)
    result = _run(Path(manifest.output_path), "-PwshPyElevate", env=environment)
    assert second_prompts(calls) == [], calls.read_text(encoding="utf-8")
    if cached:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.exists()
        return
    assert result.returncode == 77, result.stdout + result.stderr
    assert "pwshpy: elevation declined" in result.stderr, result.stderr
    assert not marker.exists(), "the packed script ran although sudo kept no credential"


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
@pytest.mark.parametrize(
    "nopasswd",
    ["ALL", "relaunch", "pwsh", "/bin/true"],
    ids=["nopasswd-all", "nopasswd-the-relaunch", "nopasswd-pwsh-only", "nopasswd-another"],
)
def test_elevate_switch_asks_no_password_of_a_user_who_needs_none(tmp_path: Path, nopasswd: str) -> None:
    """[280], as the .sh: a user with a NOPASSWD sudoers rule beside one that wants a password was asked
    for a password by ``sudo -v`` (``verifypw=all``), and declined with 77 without a terminal or a
    password. The POSIX relaunch now first asks ``sudo -n`` to run the command it relaunches with: when
    that needs no password, nothing is asked and the script runs. The relaunch runs pwsh through a
    fixed /bin/sh stub ([220]), so a rule for another program only, and a rule naming only pwsh ([280]
    option A, user decision), passes no probe: the old flow asks and declines, quietly."""
    assert _PWSH is not None
    entry = tmp_path / "who.py"
    marker = tmp_path / "ran.marker"
    entry.write_text(f'open({str(marker)!r}, "w").close()\n')
    manifest = pack_script(entry)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo-calls.txt"
    # The relaunch's program is the fixed shell running the stub; the pwsh the stub starts is this
    # process, by its resolved path ((Get-Process -Id $PID).Path).
    programs = {"relaunch": _SUDO_SHELL, "pwsh": str(Path(_PWSH).resolve())}
    write_fake_sudo(bin_dir, grant=False, cached=False, calls=calls, nopasswd=programs.get(nopasswd, nopasswd))
    environment = _sudo_double_env(tmp_path, bin_dir)
    result = _run(Path(manifest.output_path), "-PwshPyElevate", env=environment)
    logged = calls.read_text(encoding="utf-8").splitlines()
    assert second_prompts(calls) == [], logged
    assert "a password is required" not in result.stderr, result.stderr
    if nopasswd in ("pwsh", "/bin/true"):
        assert result.returncode == 77, result.stdout + result.stderr
        assert "pwshpy: elevation declined" in result.stderr, result.stderr
        assert "-v" in logged, logged
        assert not marker.exists(), "the packed script ran although sudo wanted a password"
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.exists(), "the packed script never ran: " + result.stderr
    assert [call for call in logged if call in ("-v", "-n -v")] == [], logged


def _pwsh_at(directory: Path) -> Path:
    """A working pwsh at ``directory/pwsh`` (made with its parents): a copy of the selected pwsh's
    executable beside links to every other file of its installation, which it loads from its own
    directory. A copy, not a link: pwsh names itself by its resolved path ((Get-Process -Id $PID).Path).
    """
    assert _PWSH is not None
    installation = Path(_PWSH).resolve().parent
    directory.mkdir(parents=True)
    for item in installation.iterdir():
        if item.name != "pwsh":
            (directory / item.name).symlink_to(item)
    shutil.copy2(installation / "pwsh", directory / "pwsh")
    return directory / "pwsh"


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_the_no_password_probe_names_a_bracketed_pwsh_path_literally(tmp_path: Path) -> None:
    """[280]: the probe asks ``sudo -n`` about the command the relaunch runs, word for word. pwsh on
    POSIX globs an unquoted argument to a native program, so a pwsh at ``<d>/p[12]/pwsh`` was probed
    as ``<d>/p1/pwsh``, which a NOPASSWD rule for the real path does not cover: the user was asked for
    a password the relaunch never needed, and declined (77) without one. Since [220] the program is the
    fixed /bin/sh running the stub and the pwsh one of its arguments, which a globbed probe would start
    as the empty sibling: the probe fails, and the user without a password is declined. The '=' in the
    directory is a word an env-assignment form would have read as an assignment; as an argument to the
    stub it is only a path."""
    entry = tmp_path / "who.py"
    marker = tmp_path / "ran.marker"
    entry.write_text(f'open({str(marker)!r}, "w").close()\n')
    runner = Path(pack_script(entry).output_path)
    host = _pwsh_at(tmp_path / "hosts" / "p[12]=x")
    # The sibling the glob matches; it never runs.
    (tmp_path / "hosts" / "p1=x").mkdir()
    (tmp_path / "hosts" / "p1=x" / "pwsh").write_text("")
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo-calls.txt"
    write_fake_sudo(bin_dir, grant=False, cached=False, calls=calls, nopasswd=_SUDO_SHELL)
    environment = _sudo_double_env(tmp_path, bin_dir)
    result = _run(runner, "-PwshPyElevate", env=environment, host=str(host))
    logged = calls.read_text(encoding="utf-8").splitlines()
    assert result.returncode == 0, result.stdout + result.stderr + repr(logged)
    assert marker.exists(), "the packed script never ran: " + result.stderr
    probe = [*_relaunch_prefix(runner), str(host), "-NoProfile", "-NonInteractive", "-Command", "exit 0"]
    assert logged[0] == " ".join(probe), logged
    assert [call for call in logged if call in ("-v", "-n -v")] == [], logged


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_a_failing_probe_falls_back_to_the_password_under_native_error_action(tmp_path: Path) -> None:
    """[280]: a caller's session (a profile) may set ``$PSNativeCommandUseErrorActionPreference``, and
    under the runner's ``$ErrorActionPreference = 'Stop'`` the probe's ordinary refusal then threw
    NativeCommandExitException and ended the run, instead of asking for the password with
    ``sudo -v``. The runner judges every native call by its exit code itself, whatever the session says."""
    entry = tmp_path / "who.py"
    marker = tmp_path / "ran.marker"
    entry.write_text(f'open({str(marker)!r}, "w").close()\n')
    manifest = pack_script(entry)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo-calls.txt"
    write_fake_sudo(bin_dir, grant=True, cached=True, calls=calls)
    environment = _sudo_double_env(tmp_path, bin_dir)
    result = _run(
        Path(manifest.output_path),
        "-PwshPyElevate",
        env=environment,
        session="$PSNativeCommandUseErrorActionPreference = $true",
    )
    logged = calls.read_text(encoding="utf-8").splitlines()
    assert "NativeCommandExitException" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stdout + result.stderr + repr(logged)
    assert marker.exists(), "the packed script never ran: " + result.stderr
    assert logged[1:3] == ["-v", "-n -v"], logged
    assert second_prompts(calls) == [], logged


#: [220] The shell the POSIX relaunch runs its stub with, and the stub's $0.
_SUDO_SHELL = "/bin/sh"
_STUB_NAME = "pwshpy-relaunch"


def _sudo_stub(runner: Path) -> str:
    """[220]: the relaunch stub text a rendered ``.ps1`` runner carries (one single-quoted literal)."""
    found = re.search(r"^\$PwshPySudoStub = '([^']*)'$", runner.read_text(encoding="utf-8"), re.MULTILINE)
    assert found is not None
    return found.group(1)


def _root_home() -> str:
    """[220]: the home the POSIX relaunch hands its stub: root's own from the passwd database (uid 0, the
    account `sudo -n` runs a command as), never the caller's HOME."""
    assert sys.platform != "win32"
    return pwd.getpwuid(0).pw_dir.rstrip("/") or "/"


def _relaunch_prefix(runner: Path) -> list[str]:
    """[220]: the words after ``sudo`` up to pwsh's own path, in the probe and the relaunch alike."""
    return ["-n", _SUDO_SHELL, "-c", _sudo_stub(runner), _STUB_NAME, _root_home()]


#: What the stand-in's elevation probe writes when it answers in the relaunched child, one per line.
_SEEN_AT_START: tuple[str, ...] = ("HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "PSModulePath")


def _relaunch_stand_in_probe(seen: Path) -> str:
    """[220]: an elevation probe answering "elevated" only in the relaunched child (the relaunch's stub
    sets the hand-over's PRESET marker), which also writes what that pwsh started with: every call of the
    probe comes before the root branch changes HOME."""
    values = ", ".join(f"$env:{name}" for name in _SEEN_AT_START)
    return (
        f"$(if ($env:{CALLER_ENV_VAR}_PRESET) {{ [IO.File]::WriteAllText({ps_literal(seen)}, "
        f"(@({values}) -join [char]10)); $true }} else {{ $false }})"
    )


def _run_the_posix_relaunch(
    tmp_path: Path, *, env_keep: tuple[str, ...] | None = None, caller_extra: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str], dict[str, str], dict[str, str]]:
    """[220]: a -PwshPyElevate run through a sudo double that grants a password prompt and passes the
    caller's environment (``env_keep`` None, as sudo -E) or a reset one keeping only ``env_keep`` (HOME
    otherwise ``<tmp>/sudo-home``). The caller has a home of its own (NETRC the empty string, TMPDIR,
    TMP and TEMP directories of the test, its own PSModulePath), plus ``caller_extra``. The relaunched
    child counts as elevated only by the marker the stub sets, so the parent relaunches and the child
    takes the root branch (its account home answered inside tmp_path); uv is a recording double.
    Returns the run, the sudo calls (one line of arguments each), what uv recorded of its environment and
    what the relaunched pwsh started with."""
    seen = tmp_path / "seen-at-start.txt"
    runner, uv, record = _recording_runner(tmp_path, elevated=_relaunch_stand_in_probe(seen))
    managed_python_env(tmp_path, managed=None)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo-calls.txt"
    write_fake_sudo(bin_dir, grant=True, calls=calls, env_keep=env_keep, reset_home=str(tmp_path / "sudo-home"))
    result = _run_with_path(
        tmp_path,
        runner,
        "-PwshPyElevate",
        "-PwshPyUv",
        str(uv),
        path_first=[bin_dir, uv.parent],
        env={**_relaunch_caller_env(tmp_path), **(caller_extra or {})},
        cwd=_clean_cwd(tmp_path),
    )
    logged = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    lines = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
    recorded = dict(line[4:].split("=", 1) for line in lines if line.startswith("env:"))
    started: dict[str, str] = {}
    if seen.exists():
        started = dict(zip(_SEEN_AT_START, seen.read_text(encoding="utf-8").split("\n"), strict=True))
    return result, logged, recorded, started


def _relaunch_caller_env(tmp_path: Path) -> dict[str, str]:
    """The caller environment of :func:`_run_the_posix_relaunch` (XDG_STATE_HOME as the suite has it)."""
    caller = {**_caller_home_env(tmp_path), "NETRC": "", "PSModulePath": str(tmp_path / "caller-modules")}
    for name in ("TMPDIR", "TMP", "TEMP"):
        directory = tmp_path / ("caller-" + name.lower())
        directory.mkdir(exist_ok=True)
        caller[name] = str(directory)
    return caller


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_the_posix_relaunch_starts_root_pwsh_with_roots_own_home(tmp_path: Path) -> None:
    """[220]: root's pwsh, relaunched by -PwshPyElevate under the HOME sudo keeps (env_keep, sudo -E),
    created root-owned files in the caller's ~/.cache/powershell before a line of the runner ran, and put
    the caller's module directory first in its module path (measured on CT 24001). The relaunch now runs
    a fixed /bin/sh stub that points HOME and the XDG directories at root's own home from the passwd
    database and drops PSModulePath before it execs pwsh; [280] option A (user decision): the
    no-password probe runs that same command word for word."""
    assert _PWSH is not None
    result, logged, _, started = _run_the_posix_relaunch(tmp_path)
    runner = tmp_path / "recording_stand_in.ps1"
    prefix = _relaunch_prefix(runner)
    host = str(Path(_PWSH).resolve())
    uv = tmp_path / "rec" / "bin" / "uv"
    probe = " ".join([*prefix, host, "-NoProfile", "-NonInteractive", "-Command", "exit 0"])
    # -PwshPyRelaunched marks the child as the relaunch, which then never relaunches again.
    relaunch = " ".join(
        [
            *prefix,
            host,
            "-NoProfile",
            "-File",
            str(runner),
            "-PwshPyRelaunched",
            _NEVER_INSTALL_UV,
            "-PwshPyUv",
            str(uv),
            # [420]: the end of the runner's switches, so the child reads none of the script's words as one.
            "--",
        ]
    )
    assert logged == [probe, "-v", "-n -v", relaunch], logged
    assert result.returncode == 0, result.stdout + result.stderr
    base = _root_home().rstrip("/")
    assert started["HOME"] == _root_home(), started
    assert started["XDG_CACHE_HOME"] == f"{base}/.cache", started
    assert started["XDG_CONFIG_HOME"] == f"{base}/.config", started
    assert started["XDG_DATA_HOME"] == f"{base}/.local/share", started
    # pwsh recomputed its default below root's home; the caller's module directory is not in it.
    modules = started["PSModulePath"].split(os.pathsep)
    assert str(tmp_path / "caller-modules") not in modules, modules
    assert modules[0].startswith(f"{base}/.local/share/"), modules


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
@pytest.mark.parametrize("sudo_policy", ["env-reset", "env-keep"])
def test_the_posix_relaunch_gives_the_script_what_sudo_passed(tmp_path: Path, sudo_policy: str) -> None:
    """[220], user decision (match sudo's own view): the relaunched pwsh lives under root's home, so the
    root branch hands the shim what the stub recorded of sudo's environment, never its own live values:
    under a default sudo (env_reset) the script sees the HOME sudo set and none of the caller's other
    home variables, as before the fix; where sudoers keeps them it sees the caller's. A hand-over value
    the caller preset for a name sudo did not pass (here kept through env_keep) is unset, not handed on,
    and the stub's marker reaches neither uv nor the script."""
    preset = f"{CALLER_ENV_VAR}_XDG_STATE_HOME"
    if sudo_policy == "env-reset":
        env_keep: tuple[str, ...] = ()
        expected: dict[str, str | None] = {**dict.fromkeys(HOME_VARIABLES), "HOME": str(tmp_path / "sudo-home")}
    else:
        # Every name but XDG_STATE_HOME kept, and the caller's preset record of that one.
        env_keep = (*(name for name in HOME_VARIABLES if name != "XDG_STATE_HOME"), preset)
        caller = _relaunch_caller_env(tmp_path)
        expected = {name: caller.get(name) for name in HOME_VARIABLES}
    result, _, recorded, _ = _run_the_posix_relaunch(tmp_path, env_keep=env_keep, caller_extra={preset: "planted"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert recorded["HOME"] == str(tmp_path), recorded
    assert recorded[CALLER_ENV_VAR] == " ".join(HOME_VARIABLES), recorded
    handed = {name: recorded.get(f"{CALLER_ENV_VAR}_{name}") for name in HOME_VARIABLES}
    assert handed == expected, handed
    assert f"{CALLER_ENV_VAR}_PRESET" not in recorded, recorded


def _sh_variants() -> list[str]:
    """The POSIX shells on this host the relaunch stub must run under: /bin/sh, and dash and busybox's
    ash where installed."""
    shells = [_SUDO_SHELL]
    for candidate in ("dash", "busybox"):
        found = shutil.which(candidate)
        if found is not None:
            shells.append(f"{found} ash" if candidate == "busybox" else found)
    return shells


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the relaunch stub is POSIX sh")
@pytest.mark.parametrize("shell", _sh_variants())
@pytest.mark.parametrize("target_home", ["/opt/root-home", "/"])
def test_the_relaunch_stub_records_what_sudo_passed_and_points_pwsh_at_the_home(
    tmp_path: Path, shell: str, target_home: str
) -> None:
    """[220]: the shipped stub, run by a real POSIX shell in an environment standing in for sudo's,
    records each hand-over name that is set (the empty NETRC included) and unsets the record of one that
    is not (a preset one cannot survive), sets the PRESET marker, drops PSModulePath, points HOME and the
    XDG directories pwsh reads at the home it is given (a home of / gives /.cache, as the runner spells
    it), keeps every other variable and leaves none of its own behind."""
    stub = _sudo_stub(Path(pack_script(_project(tmp_path)).output_path))
    sudo_env = {
        **_start_environment(),
        "PATH": "/usr/bin:/bin",
        "HOME": "/opt/caller-home",
        "XDG_CONFIG_HOME": "/opt/caller-home/conf ig",
        "NETRC": "",
        "PSModulePath": "/opt/caller-home/modules",
        f"{CALLER_ENV_VAR}_TMPDIR": "planted",
        "UNRELATED": "kept $HOME `x`",
    }
    seen = subprocess.run(  # noqa: S603 - a fixed shell with the stub under test
        [*shell.split(" ", 1), "-c", stub, _STUB_NAME, target_home, "/usr/bin/env"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=sudo_env,
    )
    assert seen.returncode == 0, seen.stderr
    variables = dict(line.split("=", 1) for line in seen.stdout.splitlines())
    base = target_home.rstrip("/")
    assert variables["HOME"] == target_home, variables
    assert variables["XDG_CACHE_HOME"] == f"{base}/.cache", variables
    assert variables["XDG_CONFIG_HOME"] == f"{base}/.config", variables
    assert variables["XDG_DATA_HOME"] == f"{base}/.local/share", variables
    assert "PSModulePath" not in variables, variables
    assert variables["UNRELATED"] == sudo_env["UNRELATED"], variables
    handed = {name: variables.get(f"{CALLER_ENV_VAR}_{name}") for name in HOME_VARIABLES}
    assert handed == {**dict.fromkeys(HOME_VARIABLES), **{n: sudo_env[n] for n in ("HOME", "XDG_CONFIG_HOME", "NETRC")}}
    assert variables[f"{CALLER_ENV_VAR}_PRESET"] == "1", variables
    assert [name for name in variables if name.startswith("_pwshpy_")] == [], variables


def _unused_uid() -> int:
    """A uid the passwd database has no entry for."""
    assert sys.platform != "win32"
    uid = 2**31 - 2
    while True:
        try:
            pwd.getpwuid(uid)
        except KeyError:
            return uid
        uid -= 1


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the sudo double needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
@pytest.mark.parametrize("missing", ["root-home", "shell"])
def test_the_posix_relaunch_refuses_when_it_cannot_name_roots_home(tmp_path: Path, missing: str) -> None:
    """[220]: with no home for the account sudo runs the command as (a uid the passwd database does not
    know), or no shell for the stub, the relaunch stops with exit code 70 and the reason, before sudo is
    asked anything; it never falls back to unsetting HOME, under which root's pwsh takes a fixed /tmp
    home any account can create first (measured on CT 24001)."""
    entry = tmp_path / "who.py"
    marker = tmp_path / "ran.marker"
    entry.write_text(f'open({str(marker)!r}, "w").close()\n')
    runner = Path(pack_script(entry).output_path)
    text = runner.read_text(encoding="utf-8")
    if missing == "root-home":
        uid = _unused_uid()
        old, new = "$PwshPySudoTargetUid = '0'", f"$PwshPySudoTargetUid = '{uid}'"
        reason = f"pwshpy: cannot elevate: cannot read the home directory of uid {uid} from the passwd database"
    else:
        absent = tmp_path / "no-shell" / "sh"
        old, new = f"$PwshPySudoShell = '{_SUDO_SHELL}'", f"$PwshPySudoShell = '{absent}'"
        reason = f"pwshpy: cannot elevate: no {absent}"
    assert text.count(old) == 1, old
    runner.write_text(text.replace(old, new), encoding="utf-8")
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo-calls.txt"
    write_fake_sudo(bin_dir, grant=True, calls=calls)
    environment = _sudo_double_env(tmp_path, bin_dir)
    result = _run(runner, "-PwshPyElevate", env=environment)
    assert result.returncode == 70, result.stdout + result.stderr
    assert reason in result.stderr, result.stderr
    assert not calls.exists(), calls.read_text(encoding="utf-8")
    assert not marker.exists(), "the packed script ran although the relaunch was refused"


@pytest.mark.local_only
@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="hiding sudo needs a POSIX host")
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_elevate_switch_without_sudo_exits_127_not_77(tmp_path: Path) -> None:
    """A host with no sudo is a missing tool (127), not a refused elevation (77)."""
    entry = tmp_path / "who.py"
    marker = tmp_path / "ran.marker"
    entry.write_text(f'open({str(marker)!r}, "w").close()\n')
    manifest = pack_script(entry)
    # Only `id` (the runner's root check): sudo lives in the same system dir, so the whole PATH
    # has to be this one directory to hide it.
    environment = {**_isolated_cache(tmp_path), "PATH": str(link_tools(tmp_path / "no-sudo-bin", ("id",)))}
    result = _run(Path(manifest.output_path), "-PwshPyElevate", env=environment)
    assert result.returncode == 127, result.stderr
    assert "pwshpy: sudo not found" in result.stderr
    assert not marker.exists()


_UAC_MAPPING_PROBE = r"""
param([string] $Artefact)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$tokens, [ref]$errors)
$definition = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Test-PwshPyUacDeclined'
}, $true)
if (-not $definition) { throw 'Test-PwshPyUacDeclined not found in the artefact' }
. ([ScriptBlock]::Create($definition.Extent.Text))
$cancelled = New-Object System.ComponentModel.Win32Exception 1223
$denied = New-Object System.ComponentModel.Win32Exception 5
$cases = [ordered]@{
    wrapped_1223 = (New-Object System.Management.Automation.MethodInvocationException 'start failed', $cancelled)
    bare_1223 = $cancelled
    wrapped_5 = (New-Object System.Management.Automation.MethodInvocationException 'start failed', $denied)
    message_only = (New-Object System.InvalidOperationException 'The operation was canceled by the user.')
}
foreach ($name in $cases.Keys) { Write-Output ("{0}={1}" -f $name, (Test-PwshPyUacDeclined -Failure $cases[$name])) }
"""


def test_a_refused_uac_prompt_is_recognised_by_its_win32_code(tmp_path: Path) -> None:
    """The .ps1's refusal test maps Win32Exception 1223 (also wrapped) to declined, nothing else.

    The real UAC "No" click needs a person; this pins the mapping the Windows branch relies on by
    running the artefact's own function against constructed exceptions. A message-only
    exception (what Start-Process -Verb RunAs throws) must NOT read as declined.
    """
    assert _PWSH is not None
    manifest = pack_script(_project(tmp_path))
    probe = tmp_path / "probe.ps1"
    probe.write_text(_UAC_MAPPING_PROBE, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(probe), str(manifest.output_path)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["wrapped_1223=True", "bare_1223=True", "wrapped_5=False", "message_only=False"]


#: Builds a stand-in for the Windows elevated relaunch out of the artefact's own functions. The
#: only change is the 'runas' verb, which becomes '' because no non-Windows host (and no test)
#: can answer a UAC prompt; everything else - the start info, the command line, the relay files,
#: the exit code - is the artefact's code, run for real.
_RELAUNCH_BUILDER = r"""
param([string] $Artefact, [string] $Body, [string] $Output)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$tokens, [ref]$errors)
$definitions = $ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $false) | ForEach-Object { $_.Extent.Text }
$functions = $definitions -join "`n`n"
$verbs = ([regex]::Matches($functions, "'runas'")).Count
if ($verbs -ne 1) { throw "expected exactly one 'runas' verb in the artefact, found $verbs" }
$functions = $functions.Replace("'runas'", "''")
[IO.File]::WriteAllText($Output, $functions + "`n`n" + (Get-Content -LiteralPath $Body -Raw))
"""

#: The stand-in's script body. Run normally it moves to PWSHPY_TEST_CWD and relaunches itself
#: through the artefact's Invoke-PwshPyElevated; the relaunched child (recognised by the relay
#: switch the relaunch adds) reports its working directory, its script argv and its host's own
#: argv through the relay file. With PWSHPY_TEST_SILENT set the child exits 3 and writes nothing,
#: which is what an elevated child refused by the execution policy looks like to the parent.
#: PWSHPY_TEST_SILENT=after-start also leaves the empty .err a child that did start writes first.
_RELAUNCH_BODY = r"""
$PwshPyOnWindows = $true
# Stands in for a mapped drive, which needs a real share: a function defined here outranks the artefact's.
if ($env:PWSHPY_TEST_MAPPED_TO) {
    function Get-PwshPyMappedUncPath { param([string] $Path) return $env:PWSHPY_TEST_MAPPED_TO }
}
$relayAt = [Array]::IndexOf([object[]]$args, '-PwshPyRelay')
if ($relayAt -ge 0 -and $env:PWSHPY_TEST_SILENT -eq 'after-start') {
    [IO.File]::WriteAllText($args[$relayAt + 1] + '.err', '')
    exit 3
}
if ($relayAt -ge 0 -and $env:PWSHPY_TEST_SILENT) { exit 3 }
if ($relayAt -ge 0) {
    $report = ConvertTo-Json -Compress -InputObject ([ordered]@{
        cwd = (Get-Location).ProviderPath; argv = @($args); host_argv = @([Environment]::GetCommandLineArgs())
    })
    [IO.File]::WriteAllText($args[$relayAt + 1] + '.out', $report)
    exit 5
}
Set-Location -LiteralPath $env:PWSHPY_TEST_CWD
Invoke-PwshPyElevated -ForwardArgs ([string[]]$args)
"""


def _relaunch_harness(tmp_path: Path, harness_dir: Path, body_text: str) -> Path:
    """Build a relaunch stand-in (:data:`_RELAUNCH_BUILDER`) around the script body ``body_text``."""
    assert _PWSH is not None
    manifest = pack_script(_project(tmp_path))
    harness_dir.mkdir(parents=True, exist_ok=True)
    builder = tmp_path / "relaunch_builder.ps1"
    builder.write_text(_RELAUNCH_BUILDER, encoding="utf-8")
    body = harness_dir / "relaunch_body.ps1"
    body.write_text(body_text, encoding="utf-8")
    harness = harness_dir / "relaunch.ps1"
    built = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", *map(str, (builder, manifest.output_path, body, harness))],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert built.returncode == 0, built.stderr
    return harness


def _run_relaunch_stand_in(
    tmp_path: Path, harness_dir: Path, cwd: Path, *arguments: str, env: dict[str, str] | None = None
) -> tuple[int, dict[str, object], str]:
    """Run the artefact's Windows relaunch with a non-elevating verb.

    Returns the parent's exit code, the child's JSON report (empty when the child wrote none) and
    the parent's stderr.
    """
    assert _PWSH is not None
    harness = _relaunch_harness(tmp_path, harness_dir, _RELAUNCH_BODY)
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(harness), *arguments],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        env={**os.environ, "PWSHPY_TEST_CWD": str(cwd), **(env or {})},
    )
    try:
        report: object = json.loads(result.stdout.strip() or "{}")
    except json.JSONDecodeError as error:
        pytest.fail(f"the child report is not JSON ({error}); stdout={result.stdout!r} stderr={result.stderr!r}")
    assert isinstance(report, dict), f"stdout={result.stdout!r} stderr={result.stderr!r}"
    return result.returncode, cast("dict[str, object]", report), result.stderr


def test_the_windows_elevated_relaunch_keeps_the_working_directory(tmp_path: Path) -> None:
    """The elevated child starts in the caller's PowerShell location, as Start-Process did.

    A bare ProcessStartInfo starts in the PROCESS's current directory, which PowerShell does not
    move on Set-Location, so `cd C:\\work; .\\runner.ps1 -PwshPyElevate` would run the script
    elsewhere. The harness moves with Set-Location only, which is exactly that situation.
    """
    work = tmp_path / "work"
    work.mkdir()
    exit_code, report, _ = _run_relaunch_stand_in(tmp_path, tmp_path / "harness", work, "plain")
    assert exit_code == 5, report
    assert report["cwd"] == str(work)


def test_the_windows_elevated_relaunch_bypasses_the_execution_policy(tmp_path: Path) -> None:
    """The elevated child's host gets -ExecutionPolicy Bypass ahead of -File.

    A process-scope execution policy lives only in the PSExecutionPolicyPreference variable, and a
    UAC launch builds the elevated environment fresh, so the caller's own Bypass never reaches the
    child: on a default client (5.1 policy Restricted) it would refuse to load the runner.
    """
    work = tmp_path / "work"
    work.mkdir()
    exit_code, report, stderr = _run_relaunch_stand_in(tmp_path, tmp_path / "harness", work, "plain")
    assert exit_code == 5, stderr
    host_argv = [str(item) for item in cast("list[object]", report["host_argv"])]
    assert "-File" in host_argv, host_argv
    file_at = host_argv.index("-File")
    policy_at = [index for index, item in enumerate(host_argv) if item == "-ExecutionPolicy"]
    assert policy_at, host_argv
    assert policy_at[0] < file_at, host_argv
    assert host_argv[policy_at[0] + 1] == "Bypass", host_argv


def test_a_silent_elevated_child_is_reported_not_swallowed(tmp_path: Path) -> None:
    """A child that exits non-zero without writing a relay file gets one stderr line; its code stands.

    An elevated host refused by the execution policy (or a window closed early) leaves no output at
    all, so without the line the caller sees a bare failure with nothing to go on.
    """
    work = tmp_path / "work"
    work.mkdir()
    exit_code, report, stderr = _run_relaunch_stand_in(
        tmp_path, tmp_path / "harness", work, "plain", env={"PWSHPY_TEST_SILENT": "1"}
    )
    assert exit_code == 3, stderr
    assert report == {}
    assert "pwshpy: the elevated child produced no output" in stderr


#: A relaunch stand-in body whose child writes its relay files over time, as the real one does while
#: uv runs: PWSHPY_TEST_FIRST into .out at once, then it waits (up to 60 s) for the file named by
#: PWSHPY_TEST_GO, which the test creates only after it has seen what the parent printed, then it
#: writes a second line and a stderr line and exits 6. A parent that prints only after the child
#: exits prints nothing until that wait times out. With PWSHPY_TEST_SHOW_WINDOW set the child instead
#: reports how its window was asked to show (STARTUPINFO) and exits 0.
_LIVE_RELAY_BODY = r"""
$PwshPyOnWindows = $true
$relayAt = [Array]::IndexOf([object[]]$args, '-PwshPyRelay')
if ($relayAt -ge 0) {
    $relay = $args[$relayAt + 1]
    if ($env:PWSHPY_TEST_SHOW_WINDOW) {
        # The three strings stay pointers: marshalled as string, the runtime would free memory it does
        # not own on return (the child died with heap corruption, 0xC0000374).
        Add-Type -Namespace PwshPyTest -Name StartupInfo -MemberDefinition @'
[StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
public struct STARTUPINFOW {
    public int cb; public System.IntPtr lpReserved; public System.IntPtr lpDesktop; public System.IntPtr lpTitle;
    public int dwX; public int dwY; public int dwXSize; public int dwYSize;
    public int dwXCountChars; public int dwYCountChars; public int dwFillAttribute; public int dwFlags;
    public short wShowWindow; public short cbReserved2; public System.IntPtr lpReserved2;
    public System.IntPtr hStdInput; public System.IntPtr hStdOutput; public System.IntPtr hStdError;
}
[DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
public static extern void GetStartupInfoW(out STARTUPINFOW info);
'@
        $info = New-Object PwshPyTest.StartupInfo+STARTUPINFOW
        [PwshPyTest.StartupInfo]::GetStartupInfoW([ref]$info)
        [IO.File]::AppendAllText($relay + '.out', "show_window=$($info.dwFlags -band 1):$($info.wShowWindow)`n")
        exit 0
    }
    [IO.File]::AppendAllText($relay + '.out', $env:PWSHPY_TEST_FIRST)
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    while (-not (Test-Path -LiteralPath $env:PWSHPY_TEST_GO) -and [DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 50
    }
    [IO.File]::AppendAllText($relay + '.out', "second-line`n")
    [IO.File]::AppendAllText($relay + '.err', "child-stderr`n")
    exit 6
}
Set-Location -LiteralPath $env:PWSHPY_TEST_CWD
Invoke-PwshPyElevated -ForwardArgs ([string[]]$args)
"""

#: How long a test waits for the parent to print what the child wrote first. Well below the child's own
#: 60 s wait, so a parent that prints only after the child exits fails here rather than passing late.
_LIVE_WAIT_SECONDS = 20
#: The spinner's frames, each written after a carriage return (Show-PwshPyRelaySpinner).
_SPINNER_FRAMES = ("\r|", "\r/", "\r-", "\r\\")
#: The terminal control sequences pwsh itself writes to a terminal (colour resets around Write-Host,
#: keypad mode): not text, so they are taken out before a test reads what was printed.
_TERMINAL_CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b[=>]")


def _live_relay_harness(tmp_path: Path) -> Path:
    """The relaunch stand-in built around :data:`_LIVE_RELAY_BODY`."""
    return _relaunch_harness(tmp_path, tmp_path / "live-harness", _LIVE_RELAY_BODY)


def _live_relay_env(tmp_path: Path, first: str) -> tuple[dict[str, str], Path]:
    """The environment a live-relay run starts with, and the file that lets its child go on."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    go = tmp_path / "go"
    env = {**os.environ, "PWSHPY_TEST_CWD": str(work), "PWSHPY_TEST_GO": str(go), "PWSHPY_TEST_FIRST": first}
    return env, go


def _pump(stream: IO[bytes], seen: bytearray) -> threading.Thread:
    """Copy ``stream`` into ``seen`` one byte at a time on a thread, so text is seen the moment it is written.

    Stops at end of file, and at the error a pseudo-terminal's leader reports once its last writer is gone.
    """

    def pump() -> None:
        while True:
            try:
                byte = stream.read(1)
            except OSError:
                return
            if not byte:
                return
            seen.extend(byte)

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    return thread


def _wait_for(seen: bytearray, wanted: bytes, seconds: float) -> bool:
    """Whether ``wanted`` turns up in ``seen`` within ``seconds``."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if wanted in seen:
            return True
        time.sleep(0.05)
    return wanted in seen


def test_the_elevated_relay_prints_what_the_child_wrote_while_it_still_runs(tmp_path: Path) -> None:
    """The parent prints the child's relay output as it is written, not once the child has exited.

    A UAC child runs in a window of its own and writes its streams to relay files; a parent that read
    them only after WaitForExit left the caller's window blank for the whole run (a one-minute install
    looked hung). The child here waits for the test, which lets it go on only after the parent printed
    the first line. Stdout is a pipe, so no spinner frame may appear in it, nor a carriage return.
    """
    assert _PWSH is not None
    harness = _live_relay_harness(tmp_path)
    env, go = _live_relay_env(tmp_path, "first-line\n")
    process = subprocess.Popen(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(harness), "plain"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    stdout = bytearray()
    stderr_bytes = bytearray()
    readers = (_pump(process.stdout, stdout), _pump(process.stderr, stderr_bytes))
    try:
        early = _wait_for(stdout, b"first-line", _LIVE_WAIT_SECONDS)
        child_waiting = not go.exists()
        # Let the parent sit through a quiet second and more, so a spinner would have been drawn.
        time.sleep(1.6)
        go.write_text("go\n", encoding="utf-8")
        process.wait(timeout=120)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    for reader in readers:
        reader.join(timeout=10)
    text = stdout.decode("utf-8", "replace")
    stderr = stderr_bytes.decode("utf-8", "replace")
    assert early, f"the parent printed nothing while the child ran; stdout={text!r} stderr={stderr!r}"
    assert child_waiting
    assert process.returncode == 6, stderr
    assert text.replace("\r\n", "\n").endswith("first-line\nsecond-line\n"), text
    assert "child-stderr" in stderr, stderr
    assert "\r" not in text.replace("\r\n", "\n"), text
    assert "produced no output" not in stderr, stderr


def _run_on_a_terminal(argv: list[str], env: dict[str, str], go: Path, *, first_marker: bytes) -> str:
    """Run ``argv`` with a pseudo-terminal as stdout and stderr; the text it wrote there, control sequences removed.

    Waits for ``first_marker`` on the terminal, lets two seconds of quiet pass, then creates ``go``.
    """
    if sys.platform == "win32":
        pytest.skip("a pseudo-terminal needs a POSIX host")
    # Imported here: pty is POSIX-only, and only these tests use it.
    import pty

    leader, follower = pty.openpty()
    process = subprocess.Popen(  # noqa: S603 - fixed argv from a resolved interpreter path
        argv, stdout=follower, stderr=follower, stdin=subprocess.DEVNULL, env=env
    )
    os.close(follower)
    seen = bytearray()
    with os.fdopen(leader, "rb", buffering=0) as terminal:
        reader = _pump(terminal, seen)
        try:
            early = _wait_for(seen, first_marker, _LIVE_WAIT_SECONDS)
            assert early, f"the parent printed nothing on the terminal while the child ran: {bytes(seen)!r}"
            time.sleep(2.0)
            go.write_text("go\n", encoding="utf-8")
            process.wait(timeout=120)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        reader.join(timeout=10)
    return _TERMINAL_CONTROL.sub("", bytes(seen).decode("utf-8", "replace"))


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="a pseudo-terminal needs a POSIX host")
def test_the_elevated_relay_spins_on_a_quiet_terminal_and_erases_the_spinner(tmp_path: Path) -> None:
    """On a terminal, a quiet child shows a spinner at the start of an empty line, erased before new text.

    The frame goes after a carriage return at column 0 (the first line ended with a newline), and the
    erase (carriage return, space, carriage return) comes before the next line the child wrote.
    """
    assert _PWSH is not None
    harness = _live_relay_harness(tmp_path)
    env, go = _live_relay_env(tmp_path, "first-line\n")
    text = _run_on_a_terminal(
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(harness), "plain"], env, go, first_marker=b"first-line"
    )
    after_first = text[text.index("first-line") :]
    assert any(frame in after_first for frame in _SPINNER_FRAMES), text
    # Two streams, polled one after the other: a write between the two reads shows stderr first.
    assert "second-line" in after_first, text
    assert "child-stderr" in after_first, text
    next_text = min(after_first.index("second-line"), after_first.index("child-stderr"))
    assert after_first[:next_text].endswith("\r \r"), text


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="a pseudo-terminal needs a POSIX host")
def test_the_elevated_relay_never_spins_over_a_line_the_child_left_open(tmp_path: Path) -> None:
    """A line printed without its newline stays as it is: no frame is drawn over it while the child waits.

    Only the text from the open line on is checked: before the child printed anything the cursor is at
    the start of an empty line, where a spinner is allowed, and a slow start on a loaded host shows one.
    """
    assert _PWSH is not None
    harness = _live_relay_harness(tmp_path)
    env, go = _live_relay_env(tmp_path, "half a line")
    text = _run_on_a_terminal(
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(harness), "plain"], env, go, first_marker=b"half a line"
    )
    after_open_line = text[text.index("half a line") :]
    # Two streams, polled one after the other: a write between the two reads shows stderr first.
    assert after_open_line.startswith(("half a linesecond-line", "half a linechild-stderr")), text
    assert "second-line" in after_open_line, text
    assert "child-stderr" in after_open_line, text
    assert not any(frame in after_open_line for frame in _SPINNER_FRAMES), text


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="the window style of a shell-executed start is a Windows matter")
def test_the_elevated_child_window_starts_minimized(tmp_path: Path) -> None:
    """The relaunch asks for a minimized window: the child's STARTUPINFO says SW_SHOWMINIMIZED (2).

    The stand-in starts the child with the shell-executed start the relaunch uses, only without the
    'runas' verb (no test can answer UAC), so this proves what the start asks for; whether Windows
    keeps it through a real UAC consent is not something a test can see.
    """
    assert _PWSH is not None
    harness = _live_relay_harness(tmp_path)
    env, _ = _live_relay_env(tmp_path, "")
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(harness), "plain"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        env={**env, "PWSHPY_TEST_SHOW_WINDOW": "1"},
    )
    assert result.returncode == 0, result.stderr
    # dwFlags carries STARTF_USESHOWWINDOW (1), wShowWindow SW_SHOWMINIMIZED (2).
    assert result.stdout.strip() == "show_window=1:2", result.stdout + result.stderr


#: Runs the artefact's relay reader against files the probe grows piece by piece, cutting a BOM and a
#: character between two reads, and prints each read as JSON: after each chunk is appended one read,
#: then a last read with $Final, as after the child exited.
_RELAY_READER_PROBE = r"""
param([string] $Artefact, [string] $Directory)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$tokens, [ref]$errors)
foreach ($name in @('Get-PwshPyRelayReader', 'Get-PwshPyRelayEncoding', 'Read-PwshPyRelayText')) {
    $definition = $ast.Find({
        param($node)
        $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name
    }, $true)
    if (-not $definition) { throw "$name not found in the artefact" }
    . ([ScriptBlock]::Create($definition.Extent.Text))
}
$cases = [ordered]@{
    utf16_split = @(@(0xFF), @(0xFE, 0x61, 0x00, 0xE4), @(0x00, 0x0A, 0x00))
    utf8_bom_split = @(@(0xEF, 0xBB), @(0xBF, 0x78, 0xE2, 0x82), @(0xAC))
    utf8_plain_split = @(@(0x68, 0xE2), @(0x82, 0xAC, 0x0A))
    utf8_cut_at_exit = @(, @(0x6F, 0x6B, 0xE2, 0x82))
}
$result = [ordered]@{}
foreach ($name in $cases.Keys) {
    $path = Join-Path $Directory "$name.relay"
    $reader = Get-PwshPyRelayReader -Path $path -ToError $false
    $reads = @()
    foreach ($chunk in $cases[$name]) {
        $stream = [IO.File]::Open($path, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
        try { $stream.Write([byte[]]$chunk, 0, $chunk.Count) } finally { $stream.Dispose() }
        $reads += Read-PwshPyRelayText -Reader $reader -Final $false
    }
    $reads += Read-PwshPyRelayText -Reader $reader -Final $true
    $result[$name] = $reads
}
$missing = Get-PwshPyRelayReader -Path (Join-Path $Directory 'never-written') -ToError $true
$result['missing'] = @((Read-PwshPyRelayText -Reader $missing -Final $true), $missing.Seen, $missing.HasText)
$path = Join-Path $Directory 'rewritten.relay'
$reader = Get-PwshPyRelayReader -Path $path -ToError $true
[IO.File]::WriteAllText($path, "first run`n")
$first = Read-PwshPyRelayText -Reader $reader -Final $false
[IO.File]::WriteAllText($path, "again`n")
$result['rewritten'] = @($first, (Read-PwshPyRelayText -Reader $reader -Final $true))
# ASCII only, so the console code page cannot change what the test reads.
$json = ConvertTo-Json -Compress -InputObject $result
[regex]::Replace($json, '[^\x00-\x7F]', { param($match) '\u{0:x4}' -f [int][char]$match.Value })
"""


def test_the_relay_reader_decodes_a_character_cut_between_two_reads(tmp_path: Path) -> None:
    """The relay reader keeps a decoder per file: a BOM or a character cut across reads arrives whole.

    Windows PowerShell 5.1 writes the script's redirected streams as UTF-16LE with a BOM, the child's own
    failure text is UTF-8 without one, and the parent reads while the child writes, so a read can end
    inside the BOM or inside a character. A file rewritten shorter starts over; one never written is
    nothing, and is told apart from an empty one (the post-exit diagnosis needs that).
    """
    assert _PWSH is not None
    manifest = pack_script(_project(tmp_path))
    probe = tmp_path / "reader_probe.ps1"
    probe.write_text(_RELAY_READER_PROBE, encoding="utf-8")
    scratch = tmp_path / "relay-files"
    scratch.mkdir()
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(probe), str(manifest.output_path), str(scratch)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    reads = cast("dict[str, list[object]]", json.loads(result.stdout))
    assert reads["utf16_split"] == ["", "a", "ä\n", ""], reads
    assert reads["utf8_bom_split"] == ["", "x", "€", ""], reads
    assert reads["utf8_plain_split"] == ["h", "€\n", ""], reads
    # Cut off by the child's exit: the last read flushes the decoder, which marks the rest with U+FFFD.
    cut = reads["utf8_cut_at_exit"]
    assert cut[0] == "ok", reads
    assert isinstance(cut[1], str), reads
    assert cut[1], reads
    assert set(cut[1]) == {"�"}, reads
    assert reads["missing"] == ["", False, False], reads
    assert reads["rewritten"] == ["first run\n", "again\n"], reads


#: What the runner's elevated child writes ahead of its error when it fails before the script runs.
_EARLY_FAILURE_LINE = "pwshpy: the elevated child failed before running the script"
#: The exit code of that failure (EX_SOFTWARE), kept apart from PowerShell's generic 1.
_EARLY_FAILURE_EXIT = 70

#: Two of the three exact substitutions that turn a whole packed runner into a relaunch stand-in;
#: the third, the elevation probe, is built per call (see _whole_runner_stand_in).
_WHOLE_RUNNER_SUBSTITUTIONS = (
    (
        "if ($null -eq $IsWindows) { $PwshPyOnWindows = $true } else { $PwshPyOnWindows = $IsWindows }",
        "$PwshPyOnWindows = $true",
    ),
    ("'runas'", "''"),
)


def _whole_runner_stand_in(
    runner: Path, output: Path, *, elevated: str = "$false", judge_cache: bool = False, judge_uv_cache: bool = False
) -> Path:
    """Turn a whole packed runner into a Windows-relaunch stand-in that runs its REAL body.

    Three exact, counted substitutions and nothing else: the host is declared Windows so the UAC
    branch of Invoke-PwshPyElevated is taken; the 'runas' verb becomes '' because no test can answer
    a UAC prompt; and the elevation probe answers ``elevated`` (a PowerShell expression, "not
    elevated" by default: the Windows token API does not exist off Windows). The child the relaunch
    starts is this same file, so it unpacks, finds uv and fails exactly where the shipped runner
    would. ``[bool]$PwshPyRelay`` answers "elevated" in the relaunched child only, as UAC would. A
    stand-in that can answer "elevated" also names a cache and a data home of its own ([X22 C1], see
    :func:`elevation_doubles.with_data_home`), never this machine's own folder, and takes its pack
    cache as trusted (:func:`_trusting_the_cache`) unless ``judge_cache`` keeps that check ([98]), and
    its uv cache (:func:`_trusting_the_uv_cache`) unless ``judge_uv_cache`` does ([430]).
    """
    text = runner.read_text(encoding="utf-8")
    if elevated != "$false":
        text = with_data_home(text, output.parent, powershell=True)
        if not judge_cache:
            text = _trusting_the_cache(text)
        if not judge_uv_cache:
            text = _trusting_the_uv_cache(text)
    probe = (
        "function Test-PwshPyElevated {",
        f"function Test-PwshPyElevated {{\n    return {elevated}\n}}\n\nfunction Test-PwshPyElevatedOnHost {{",
    )
    for old, new in (*_WHOLE_RUNNER_SUBSTITUTIONS, probe):
        assert text.count(old) == 1, f"expected exactly one {old!r} in the runner"
        text = text.replace(old, new)
    output.write_text(text, encoding="utf-8")
    return output


def _run_whole_runner_elevated(
    tmp_path: Path, runner: Path, *arguments: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run a whole-runner stand-in with -PwshPyElevate and capture what the PARENT printed."""
    assert _PWSH is not None
    stand_in = _whole_runner_stand_in(runner, tmp_path / "stand_in.ps1")
    child_env = {**os.environ, **env}
    child_env["PATH"] = os.pathsep.join([str(_UvLocation.directory), child_env.get("PATH", "")])
    return subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [
            _PWSH,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(stand_in),
            _NEVER_INSTALL_UV,
            "-PwshPyElevate",
            *arguments,
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        env=child_env,
    )


def test_an_elevated_child_that_fails_unpacking_relays_its_error(tmp_path: Path) -> None:
    """A corrupt payload stops the elevated child before uv; the parent prints the child's reason.

    On Windows the elevated child has its own console window, which closes when it exits, so an
    error it prints there is gone. It must reach the parent's stderr through the relay file, with
    exit 70 rather than PowerShell's generic 1 and without the "produced no output" line.
    """
    manifest = pack_script(_project(tmp_path))
    runner = Path(manifest.output_path)
    lines = runner.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "$PwshPyPayload = @'")
    body = lines[start + 1]
    lines[start + 1] = ("B" if body[0] != "B" else "C") + body[1:]
    runner.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = _run_whole_runner_elevated(tmp_path, runner, "plain", env=_isolated_cache(tmp_path))
    assert result.returncode == _EARLY_FAILURE_EXIT, result.stderr
    assert _EARLY_FAILURE_LINE in result.stderr, result.stderr
    assert "the embedded payload is corrupt" in result.stderr, result.stderr
    assert "produced no output" not in result.stderr, result.stderr


def test_an_elevated_child_whose_cache_cannot_be_created_relays_its_error(tmp_path: Path) -> None:
    """A cache root that is a FILE fails the child's directory creation; that error is relayed."""
    manifest = pack_script(_project(tmp_path))
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("a file where the cache root should be\n", encoding="utf-8")
    result = _run_whole_runner_elevated(
        tmp_path, Path(manifest.output_path), "plain", env={"PWSHPY_PACK_CACHE": str(blocker)}
    )
    assert result.returncode == _EARLY_FAILURE_EXIT, result.stderr
    assert _EARLY_FAILURE_LINE in result.stderr, result.stderr
    assert "is not a directory" in result.stderr, result.stderr
    assert "produced no output" not in result.stderr, result.stderr


#: The first step of the run preparation (argument vector, target, uv arguments, working directory),
#: which a test makes fail on purpose.
_RUN_PREPARATION_STEP = "$PwshPyTarget = Join-Path $PwshPyCacheDir $PwshPyShim"


def test_an_elevated_child_that_fails_preparing_the_run_relays_its_error(tmp_path: Path) -> None:
    """[A5]: a failure after the uv lookup but before uv starts (resolving the target, reading the
    working directory, setting the variables the shim reads) is relayed like any earlier one: exit 70,
    the fixed line, and the reason, rather than PowerShell's generic 1 in a window that closes."""
    manifest = pack_script(_project(tmp_path))
    runner = Path(manifest.output_path)
    text = runner.read_text(encoding="utf-8")
    assert text.count(_RUN_PREPARATION_STEP) == 1
    runner.write_text(
        text.replace(_RUN_PREPARATION_STEP, _RUN_PREPARATION_STEP + "; throw 'injected run-preparation failure'"),
        encoding="utf-8",
    )
    result = _run_whole_runner_elevated(tmp_path, runner, "plain", env=_isolated_cache(tmp_path))
    assert result.returncode == _EARLY_FAILURE_EXIT, result.stderr
    assert _EARLY_FAILURE_LINE in result.stderr, result.stderr
    assert "injected run-preparation failure" in result.stderr, result.stderr


def test_an_elevated_child_that_runs_the_script_relays_its_output_and_code(tmp_path: Path) -> None:
    """Control: the same stand-in reaches uv run, so its output and the script's own code come back."""
    manifest = pack_script(_project(tmp_path, exit_code=4))
    result = _run_whole_runner_elevated(tmp_path, Path(manifest.output_path), "plain", env=_isolated_cache(tmp_path))
    assert result.returncode == 4, result.stderr
    assert "greeting:hello from the submodule" in result.stdout, result.stdout + result.stderr
    assert _EARLY_FAILURE_LINE not in result.stderr, result.stderr
    assert "produced no output" not in result.stderr, result.stderr


#: A script that writes to stderr before it writes to stdout, then exits 0.
_ENTRY_WRITING_STDERR_FIRST = """import sys

print("early-stderr", file=sys.stderr, flush=True)
print("after-stderr", flush=True)
sys.exit(0)
"""


def test_an_elevated_child_whose_script_writes_stderr_relays_everything(tmp_path: Path) -> None:
    """A line on the script's stderr does not stop the elevated child's run.

    The child runs uv with its stderr redirected to a relay file, under the runner's global
    $ErrorActionPreference = 'Stop'. Windows PowerShell 5.1 turns the first line a native program
    writes to a redirected stderr into a terminating error there, so everything after it (and the line
    itself) was lost and the parent exited 1 for a script that exits 0 (measured). uv writes to stderr
    whenever it installs a package, so a first run could end that way too. Only 5.1 shows it (run the
    module with PWSHPY_TEST_POWERSHELL=powershell); pwsh 7 passes either way.
    """
    entry = tmp_path / "noisy.py"
    entry.write_text(_ENTRY_WRITING_STDERR_FIRST)
    manifest = pack_script(entry)
    result = _run_whole_runner_elevated(tmp_path, Path(manifest.output_path), env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "after-stderr" in result.stdout, result.stdout + result.stderr
    assert "early-stderr" in result.stderr, result.stderr


#: A script that prints without flushing, waits for the test, then writes a non-ASCII line on each
#: stream as raw UTF-8 bytes, so the bytes the parent prints do not depend on the interpreter's encoding.
_ENTRY_PRINTING_WHILE_IT_WAITS = """import os
import sys
import time
from pathlib import Path

print("unbuffered=" + str(os.environ.get("PYTHONUNBUFFERED")))
print("first-print")
go = Path(os.environ["PWSHPY_TEST_GO"])
deadline = time.monotonic() + 180
while not go.exists() and time.monotonic() < deadline:
    time.sleep(0.05)
sys.stdout.buffer.write("second-print \\N{LATIN SMALL LETTER A WITH DIAERESIS}\\n".encode())
sys.stderr.buffer.write("stderr-line \\N{LATIN SMALL LETTER A WITH DIAERESIS}\\n".encode())
"""


def _utf8_console_call(stand_in: Path) -> list[str]:
    """The argv that runs ``stand_in`` with -PwshPyElevate from a caller whose console writes UTF-8.

    The caller's console encoding decides how the parent's own output reaches the test (on Windows
    a piped console writes the OEM code page), which is not what these tests look at.
    """
    assert _PWSH is not None
    quoted = "'" + str(stand_in).replace("'", "''") + "'"
    command = (
        "[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; "
        f"& {quoted} {_NEVER_INSTALL_UV} -PwshPyElevate; exit $LASTEXITCODE"
    )
    return [_PWSH, "-NoProfile", "-NonInteractive", "-Command", command]


def test_an_elevated_script_s_unflushed_print_reaches_the_caller_while_it_runs(tmp_path: Path) -> None:
    """What the script prints shows in the caller's window while it runs, byte for byte.

    Python writes its stdout to a file in blocks, so a print() of the elevated script reached the
    parent only when the script ended, however often the parent read the relay file (measured on
    Windows with pwsh 7); the child now sets PYTHONUNBUFFERED=1 for the script when nobody set it.
    The relay copies the bytes as they are: Windows PowerShell 5.1's own redirection decoded them
    with the child console's code page, so a UTF-8 'ae' umlaut came back as two OEM characters. The
    script here waits for the test, which lets it go on only after the parent printed its first line.
    """
    entry = tmp_path / "waits.py"
    entry.write_text(_ENTRY_PRINTING_WHILE_IT_WAITS, encoding="utf-8")
    manifest = pack_script(entry)
    stand_in = _whole_runner_stand_in(Path(manifest.output_path), tmp_path / "stand_in.ps1")
    go = tmp_path / "go"
    env = {**os.environ, **_isolated_cache(tmp_path), "PWSHPY_TEST_GO": str(go)}
    env.pop("PYTHONUNBUFFERED", None)
    env["PATH"] = os.pathsep.join([str(_UvLocation.directory), env.get("PATH", "")])
    process = subprocess.Popen(  # noqa: S603 - fixed argv from a resolved interpreter path
        _utf8_console_call(stand_in),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    stdout = bytearray()
    stderr_bytes = bytearray()
    readers = (_pump(process.stdout, stdout), _pump(process.stderr, stderr_bytes))
    try:
        # Well inside the script's own wait, so output that only comes at its end cannot pass.
        early = _wait_for(stdout, b"first-print", 90)
        go.write_text("go\n", encoding="utf-8")
        process.wait(timeout=120)
    finally:
        go.write_text("go\n", encoding="utf-8")
        if process.poll() is None:
            process.kill()
            process.wait()
    for reader in readers:
        reader.join(timeout=10)
    text = stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    stderr = stderr_bytes.decode("utf-8", "replace").replace("\r\n", "\n")
    assert early, f"the script's print reached the caller only at its end; stdout={text!r} stderr={stderr!r}"
    assert process.returncode == 0, text + stderr
    assert "unbuffered=1\n" in text, text
    assert "second-print \N{LATIN SMALL LETTER A WITH DIAERESIS}\n" in text, text
    assert "stderr-line \N{LATIN SMALL LETTER A WITH DIAERESIS}\n" in stderr, stderr


_ENTRY_PRINTING_ITS_UNBUFFERED_SETTING = """import os

print("unbuffered=" + str(os.environ.get("PYTHONUNBUFFERED")))
"""


def test_an_elevated_child_keeps_a_pythonunbuffered_the_caller_set(tmp_path: Path) -> None:
    """The child sets PYTHONUNBUFFERED only where the caller left it unset; a value of theirs stays."""
    entry = tmp_path / "setting.py"
    entry.write_text(_ENTRY_PRINTING_ITS_UNBUFFERED_SETTING, encoding="utf-8")
    manifest = pack_script(entry)
    env = {**_isolated_cache(tmp_path), "PYTHONUNBUFFERED": "7"}
    result = _run_whole_runner_elevated(tmp_path, Path(manifest.output_path), env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "unbuffered=7" in result.stdout, result.stdout + result.stderr


#: A script that writes one non-ASCII line on each stream as raw UTF-8 bytes, so what the parent
#: receives does not depend on the interpreter's own encoding.
_ENTRY_WRITING_UTF8_BYTES = """import sys

sys.stdout.buffer.write("out-\\N{LATIN SMALL LETTER A WITH DIAERESIS}\\n".encode())
sys.stderr.buffer.write("err-\\N{LATIN SMALL LETTER A WITH DIAERESIS}\\n".encode())
"""


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="the console output code page is a Windows matter")
def test_an_elevated_parent_with_redirected_streams_writes_the_relayed_text_as_utf8(tmp_path: Path) -> None:
    """[440]: the parent wrote relayed text through the console's writers, which encode with the
    console's output code page, so with its stdout and stderr redirected an 'ae' umlaut reached the
    caller as one OEM byte (0x84 in code page 850, measured with pwsh 7 and 5.1). It now writes UTF-8,
    what a run that is not elevated hands over (the script's own bytes), on both streams."""
    entry = tmp_path / "utf8_bytes.py"
    entry.write_text(_ENTRY_WRITING_UTF8_BYTES, encoding="utf-8")
    manifest = pack_script(entry)
    result = _run_whole_runner_elevated(tmp_path, Path(manifest.output_path), env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "out-\N{LATIN SMALL LETTER A WITH DIAERESIS}" in result.stdout, ascii(result.stdout)
    assert "err-\N{LATIN SMALL LETTER A WITH DIAERESIS}" in result.stderr, ascii(result.stderr)


#: A script on a Python before 3.15 that prints a non-ASCII line with print() on each stream, and
#: reports its UTF-8 mode and the PYTHONUTF8 it was given.
_ENTRY_PRINTING_BEFORE_PYTHON_3_15 = """# /// script
# requires-python = ">=3.10,<3.15"
# ///
import os
import sys

print("utf8mode=" + str(sys.flags.utf8_mode) + " given=" + str(os.environ.get("PYTHONUTF8")))
print("out-\\N{LATIN SMALL LETTER A WITH DIAERESIS}")
print("err-\\N{LATIN SMALL LETTER A WITH DIAERESIS}", file=sys.stderr)
"""


@pytest.mark.os_windows
@pytest.mark.skipif(
    sys.platform != "win32", reason="the ANSI code page of a redirected Python stream is a Windows matter"
)
@pytest.mark.parametrize("given", [None, "0"], ids=["unset", "caller-set-0-control"])
def test_an_elevated_child_puts_a_python_before_3_15_in_utf8_mode(tmp_path: Path, given: str | None) -> None:
    """[440]: a Python before 3.15 writes a redirected stream in the ANSI code page unless UTF-8 mode is
    on, and the parent reads the relay files as UTF-8, so an 'ae' umlaut arrived as the replacement
    character (measured with 3.11). The relay child sets PYTHONUTF8=1 where the caller left it unset;
    a value the caller set stays, so with PYTHONUTF8=0 the script runs without UTF-8 mode."""
    entry = tmp_path / "before_315.py"
    entry.write_text(_ENTRY_PRINTING_BEFORE_PYTHON_3_15, encoding="utf-8")
    manifest = pack_script(entry)
    env = _isolated_cache(tmp_path)
    if given is not None:
        env["PYTHONUTF8"] = given
    result = _run_whole_runner_elevated(tmp_path, Path(manifest.output_path), env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    if given is not None:
        assert f"utf8mode=0 given={given}" in result.stdout, ascii(result.stdout)
        return
    assert "utf8mode=1 given=1" in result.stdout, ascii(result.stdout)
    assert "out-\N{LATIN SMALL LETTER A WITH DIAERESIS}" in result.stdout, ascii(result.stdout)
    assert "err-\N{LATIN SMALL LETTER A WITH DIAERESIS}" in result.stderr, ascii(result.stderr)


#: The relaunch's working-directory line, and what a test puts in its place to start the elevated child
#: where Windows starts it instead: System32 (/ off Windows, where .NET reports no system directory).
_CHILD_WORKING_DIRECTORY = "$startInfo.WorkingDirectory = $callerDirectory"
_CHILD_STARTED_ELSEWHERE = (
    "$startInfo.WorkingDirectory = '/'; "
    "if ([Environment]::SystemDirectory) { $startInfo.WorkingDirectory = [Environment]::SystemDirectory }"
)


@pytest.mark.parametrize(
    "elevated",
    [
        pytest.param("$false", id="child-not-elevated"),
        pytest.param(
            "[bool]$PwshPyRelay",
            id="child-elevated",
            marks=[
                pytest.mark.local_only,
                pytest.mark.os_windows,
                pytest.mark.skipif(sys.platform != "win32", reason="the elevated Windows run needs Windows ACLs"),
            ],
        ),
    ],
)
def test_the_elevated_child_runs_the_script_in_the_callers_directory_wherever_it_starts(
    tmp_path: Path, elevated: str
) -> None:
    """[290]: a -PwshPyElevate run from Windows PowerShell 5.1 started the packed script in
    C:\\WINDOWS\\system32: Windows starts an elevated powershell.exe in System32 whatever
    ProcessStartInfo.WorkingDirectory says (measured with a same-user UAC consent; a pwsh 7 caller kept
    its directory), and the child took its own location as the caller's directory. The relaunch hands
    the child the caller's directory explicitly; the stand-in starts the child in System32 (/ off
    Windows) to stand for that, since no test can answer a UAC prompt.

    The child-elevated arm goes through the elevated run's hand-over to the shim (uv starts in System32
    there); the other arm runs the script in place, from the child's location.
    """
    work = tmp_path / "caller work"
    work.mkdir()
    entry = tmp_path / "where.py"
    entry.write_text(_ENTRY_REPORTING_CWD)
    manifest = pack_script(entry)
    stand_in = _whole_runner_stand_in(Path(manifest.output_path), tmp_path / "elsewhere.ps1", elevated=elevated)
    text = stand_in.read_text(encoding="utf-8")
    assert text.count(_CHILD_WORKING_DIRECTORY) == 1
    stand_in.write_text(text.replace(_CHILD_WORKING_DIRECTORY, _CHILD_STARTED_ELSEWHERE), encoding="utf-8")
    result = _run_with_path(tmp_path, stand_in, "-PwshPyElevate", path_first=[_UvLocation.directory], cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    reported = [line[len("cwd:") :] for line in result.stdout.splitlines() if line.startswith("cwd:")]
    assert reported, result.stdout + result.stderr
    assert _same(Path(reported[0]), work), (reported, str(work))


def test_an_elevated_child_whose_callers_directory_is_gone_relays_why(tmp_path: Path) -> None:
    """[290]: a caller's directory the elevated child cannot enter stops it before anything runs, with
    the early-failure exit and line (written to the relay file the parent replays), naming the directory.
    """
    missing = tmp_path / "gone"
    relay = tmp_path / "relay"
    marker = tmp_path / "ran.marker"
    entry = tmp_path / "mark.py"
    entry.write_text(f"open({str(marker)!r}, 'w').close()\n")
    manifest = pack_script(entry)
    result = _run(
        Path(manifest.output_path),
        "-PwshPyRelay",
        str(relay),
        "-PwshPyRelayCwd",
        str(missing),
        env=_isolated_cache(tmp_path),
    )
    assert result.returncode == _EARLY_FAILURE_EXIT, result.stdout + result.stderr
    relayed = (tmp_path / "relay.err").read_text(encoding="utf-8")
    assert _EARLY_FAILURE_LINE in relayed, relayed
    assert f"cannot change to the caller's directory {missing}" in relayed, relayed
    assert not marker.exists()


@pytest.mark.parametrize("value", ["\\\\srv\\share", ""], ids=["path", "empty"])
def test_the_unc_hint_switch_is_refused_outside_the_elevated_child(tmp_path: Path, value: str) -> None:
    """[330]: -PwshPyRelayCwdUnc is the relaunch's too: without -PwshPyRelayCwd it is a usage error (64),
    an empty value included, which must not vanish and run the script."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), "-PwshPyRelayCwdUnc", value, env=_isolated_cache(tmp_path))
    assert result.returncode == 64, result.stdout + result.stderr
    assert "pwshpy: -PwshPyRelayCwd" in result.stderr, result.stderr


@pytest.mark.parametrize(
    ("switches", "named"),
    [
        pytest.param(["-PwshPyUv", ""], "pwshpy: -PwshPyUv needs an absolute path", id="uv"),
        pytest.param(["-PwshPyRelay", ""], "pwshpy: -PwshPyRelay", id="relay"),
        pytest.param(["-PwshPyRelay", "R", "-PwshPyRelayCwd", ""], "pwshpy: -PwshPyRelayCwd", id="relay-cwd"),
    ],
)
def test_an_empty_switch_value_is_a_usage_error_never_a_switch_left_out(
    tmp_path: Path, switches: list[str], named: str
) -> None:
    """[400]: `-PwshPyUv $pin` with an empty $pin silently dropped the pin and ran the script."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), *switches, env=_isolated_cache(tmp_path))
    assert result.returncode == 64, result.stdout + result.stderr
    assert named in result.stderr, result.stderr
    assert "greeting:" not in result.stdout, result.stdout


def test_the_callers_directory_switch_is_refused_outside_the_elevated_child(tmp_path: Path) -> None:
    """[290]: -PwshPyRelayCwd belongs to the relaunch's own command line; given without -PwshPyRelay it
    is a usage error (64), never a directory change of an ordinary run nor an argument for the script."""
    manifest = pack_script(_project(tmp_path))
    result = _run(Path(manifest.output_path), "-PwshPyRelayCwd", str(tmp_path), env=_isolated_cache(tmp_path))
    assert result.returncode == 64, result.stdout + result.stderr
    assert "pwshpy: -PwshPyRelayCwd" in result.stderr, result.stderr
    assert "greeting:" not in result.stdout, result.stdout


def test_a_callers_directory_on_a_mapped_drive_is_named_to_the_child_not_switched_to(tmp_path: Path) -> None:
    """[330]: the child starts from the caller's own spelling, with the UNC path only beside it for the
    refusal: from a UNC directory an elevated cmd.exe works in C:\\Windows (measured), so nothing
    elevated goes there unasked."""
    work = tmp_path / "work"
    work.mkdir()
    unc = "\\\\srv\\share\\work"
    exit_code, report, stderr = _run_relaunch_stand_in(
        tmp_path, tmp_path / "harness", work, "plain", env={"PWSHPY_TEST_MAPPED_TO": unc}
    )
    assert exit_code == 5, (report, stderr)
    argv = cast("list[object]", report["argv"])
    assert argv[2:6] == ["-PwshPyRelayCwd", str(work), "-PwshPyRelayCwdUnc", unc]
    assert argv[6:] == ["plain"]
    assert report["cwd"] == str(work)


def test_a_runner_on_a_mapped_drive_the_child_cannot_read_is_named_with_its_unc_path(tmp_path: Path) -> None:
    """[330]: an elevated -File cannot read a runner on the caller's mapped drive, so no line of it runs
    (measured: exit -196608). The parent names that cause and the UNC path instead of the generic guess,
    and keeps the child's exit code."""
    work = tmp_path / "work"
    work.mkdir()
    unc = "\\\\srv\\share\\tool.ps1"
    env = {"PWSHPY_TEST_MAPPED_TO": unc, "PWSHPY_TEST_SILENT": "1"}
    exit_code, _, stderr = _run_relaunch_stand_in(tmp_path, tmp_path / "harness", work, env=env)
    assert exit_code == 3, stderr
    assert "does not see the mapped drive of " in stderr, stderr
    assert f"run it as {unc} or from a local path" in stderr, stderr
    assert "execution policy" not in stderr, stderr


def test_a_child_that_started_is_not_blamed_on_the_mapped_drive(tmp_path: Path) -> None:
    """[330]: on an EnableLinkedConnections host the child reads the runner, writes its empty .err and can
    still die silently (a window closed during the uv install): that file proves the drive was no cause."""
    work = tmp_path / "work"
    work.mkdir()
    env = {"PWSHPY_TEST_MAPPED_TO": "\\\\srv\\share\\tool.ps1", "PWSHPY_TEST_SILENT": "after-start"}
    exit_code, _, stderr = _run_relaunch_stand_in(tmp_path, tmp_path / "harness", work, env=env)
    assert exit_code == 3, stderr
    assert "does not see the mapped drive" not in stderr, stderr
    assert "stopped before running the script" in stderr, stderr


@pytest.mark.parametrize(
    ("switches", "expected"),
    [
        pytest.param(
            ["-PwshPyRelayCwdUnc", "\\\\srv\\share\\sub"],
            "change to \\\\srv\\share\\sub or a local path first",
            id="mapped-drive",
        ),
        pytest.param([], None, id="local"),
    ],
)
def test_the_refusal_to_enter_a_mapped_drive_names_its_unc_path(
    tmp_path: Path, switches: list[str], expected: str | None
) -> None:
    """[330]: the child cannot read the mapping, so its refusal names the path the parent handed it."""
    missing = tmp_path / "gone"
    relay = tmp_path / "relay"
    manifest = pack_script(_project(tmp_path))
    result = _run(
        Path(manifest.output_path),
        "-PwshPyRelay",
        str(relay),
        "-PwshPyRelayCwd",
        str(missing),
        *switches,
        env=_isolated_cache(tmp_path),
    )
    assert result.returncode == _EARLY_FAILURE_EXIT, result.stdout + result.stderr
    relayed = (tmp_path / "relay.err").read_text(encoding="utf-8")
    assert f"cannot change to the caller's directory {missing}" in relayed, relayed
    assert (expected in relayed) if expected else ("local path first" not in relayed), relayed


def test_the_refusal_to_enter_a_share_says_a_mappings_credentials_do_not_carry_over(tmp_path: Path) -> None:
    """[330]: a UNC directory the child cannot open: a /user: mapping does not reach an elevated process."""
    share = "\\\\no-such-server.invalid\\share"
    relay = tmp_path / "relay"
    manifest = pack_script(_project(tmp_path))
    result = _run(
        Path(manifest.output_path), "-PwshPyRelay", str(relay), "-PwshPyRelayCwd", share, env=_isolated_cache(tmp_path)
    )
    assert result.returncode == _EARLY_FAILURE_EXIT, result.stdout + result.stderr
    relayed = (tmp_path / "relay.err").read_text(encoding="utf-8")
    assert "with the account's own credentials, not those of a drive mapping" in relayed, relayed


def test_the_windows_elevated_relaunch_keeps_spaced_paths_and_arguments_whole(tmp_path: Path) -> None:
    """A space in the script path, the temp dir or an argument reaches the child as one argument.

    The relaunch builds a flat command line (5.1's .NET Framework has no ArgumentList), so each
    argument must be quoted the way the child's parser splits it: `C:\\Users\\John Doe\\...` must
    not become two arguments.
    """
    spaced_temp = tmp_path / "temp with space"
    spaced_temp.mkdir()
    work = tmp_path / "work dir"
    work.mkdir()
    arguments = ["has space", 'quote"inside', "ends with backslash\\", "plain"]
    temp_variables = {"TMPDIR": str(spaced_temp), "TMP": str(spaced_temp), "TEMP": str(spaced_temp)}
    exit_code, report, _ = _run_relaunch_stand_in(
        tmp_path, tmp_path / "dir with space", work, *arguments, env=temp_variables
    )
    assert exit_code == 5, report
    assert isinstance(report["argv"], list)
    argv = cast("list[object]", report["argv"])
    assert argv[0] == "-PwshPyRelay"
    assert str(argv[1]).startswith(str(spaced_temp))
    assert argv[2:4] == ["-PwshPyRelayCwd", str(work)]
    assert argv[4:] == arguments
    assert report["cwd"] == str(work)


#: Quotes a list of arguments with the artefact's own command-line builder.
_COMMAND_LINE_PROBE = r"""
param([string] $Artefact, [string] $Source, [string] $Output)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$tokens, [ref]$errors)
$definitions = $ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $false)
foreach ($definition in $definitions) { . ([ScriptBlock]::Create($definition.Extent.Text)) }
$values = [string[]](ConvertFrom-Json ([IO.File]::ReadAllText($Source)))
[IO.File]::WriteAllText($Output, (Join-PwshPyCommandLine -Arguments $values))
"""

#: One Windows command-line token: a quote with the backslashes before it, a backslash run, a
#: blank run, or a run of anything else.
_COMMAND_LINE_TOKEN = re.compile(r'(?P<quote>\\*")|(?P<slashes>\\+)|(?P<blank>[ \t]+)|(?P<text>[^\\" \t]+)')


def _command_line_to_argv(line: str) -> list[str]:
    """Split a Windows command line (program name already removed) the way CommandLineToArgvW does.

    2n backslashes before a quote give n backslashes and toggle quoting; 2n+1 give n backslashes and
    a literal quote; backslashes anywhere else are literal; blanks split only outside quotes. Two
    adjacent quotes INSIDE a quoted region are parsed differently by CommandLineToArgvW and the C
    runtime, so the builder must never emit them, and this parser does not model them.

    Example:
        >>> _command_line_to_argv('a "b c" "d\\\\"e" f\\\\')
        ['a', 'b c', 'd"e', 'f\\\\']
    """
    argv: list[str] = []
    current: str | None = None
    quoted = False
    for match in _COMMAND_LINE_TOKEN.finditer(line):
        token = match.group()
        if match.lastgroup == "blank" and not quoted:
            if current is not None:
                argv.append(current)
            current = None
            continue
        current = current or ""
        if match.lastgroup != "quote":
            current += token
            continue
        slashes = len(token) - 1
        current += "\\" * (slashes // 2) + ('"' if slashes % 2 else "")
        quoted = quoted if slashes % 2 else not quoted
    if current is not None:
        argv.append(current)
    return argv


def test_the_relaunch_command_line_round_trips_through_the_windows_argument_rules(tmp_path: Path) -> None:
    """Every argument the relaunch quotes comes back unchanged under CommandLineToArgvW's rules."""
    assert _PWSH is not None
    values = [
        "plain",
        "has space",
        "tab\there",
        'quote"inside',
        '"',
        "ends with backslash\\",
        "C:\\Users\\John Doe\\AppData\\Local\\Temp\\",
        "\\\\server\\share with space\\",
        'back\\\\"slash',
        "",
        "-PwshPyRelay",
        "gr\u00fc\u00dfe",
    ]
    manifest = pack_script(_project(tmp_path))
    probe = tmp_path / "probe.ps1"
    probe.write_text(_COMMAND_LINE_PROBE, encoding="utf-8")
    source = tmp_path / "values.json"
    source.write_text(json.dumps(values), encoding="utf-8")
    output = tmp_path / "line.txt"
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", *map(str, (probe, manifest.output_path, source, output))],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _command_line_to_argv(output.read_text(encoding="utf-8")) == values


def test_unpack_edit_repack_produces_a_working_artefact(tmp_path: Path) -> None:
    """The full editing workflow: unpack a pack, change a module, pack it again, run it."""
    original = pack_script(_project(tmp_path))
    restored = tmp_path / "restored"
    unpack_script(original.output_path, restored)
    helper = restored / "pkg" / "helper.py"
    helper.write_text('EXIT_CODE = 3\n\n\ndef greet():\n    return "edited greeting"\n')

    repacked = pack_script(restored / "app.py", tmp_path / "edited.ps1")
    result = _run(Path(repacked.output_path), env=_isolated_cache(tmp_path))
    assert result.returncode == 3, result.stderr
    assert "greeting:edited greeting" in result.stdout


def test_unpack_of_a_freshly_packed_artefact_round_trips(tmp_path: Path) -> None:
    """Unpacking returns the exact sources, so the pack is a lossless transport."""
    entry = _project(tmp_path)
    manifest = pack_script(entry)
    restored = unpack_script(manifest.output_path, tmp_path / "out")
    assert restored.files == ["app.py", "pkg/__init__.py", "pkg/helper.py"]
    assert (tmp_path / "out" / "pkg" / "helper.py").read_bytes() == (tmp_path / "pkg" / "helper.py").read_bytes()


# --- which uv an elevated run trusts ([56]) --------------------------------------------------
# An elevated (or SYSTEM) run executes the uv it finds with full rights, so a uv that another account
# can replace is a privilege escalation; the running account itself, SYSTEM and Administrators may
# write it. The runner judges WHO CAN WRITE the binary and its directory, never where it was found.
# These tests force the runner's elevation probe so the same artefact code is exercised elevated and
# not, on any host.

#: The packed script under test: prints which uv started it. A POSIX stand-in exports its own path
#: as PWSHPY_TEST_UV before handing over; a real (or copied) uv sets UV to its own executable.
_ENTRY_REPORTING_UV = """import os
import sys

print("uv:" + (os.environ.get("PWSHPY_TEST_UV") or os.environ.get("UV") or ""))
sys.exit(0)
"""

#: The refusal the runner prints when an elevated run is pinned to a uv it cannot trust.
_PIN_REFUSED = "pwshpy: refusing the uv given with"
#: The line the runner prints for each uv an elevated run skips.
_UV_SKIPPED = "pwshpy: skipping uv at"
#: Exit code for a malformed wrapper switch (EX_USAGE).
_USAGE_EXIT = 64
#: SIDs granted in the Windows layouts; by SID because the guests are German (Administratoren).
_SID_ADMINISTRATORS = "*S-1-5-32-544"
_SID_SYSTEM = "*S-1-5-18"
_SID_USERS = "*S-1-5-32-545"
#: Broad groups whose write access always refuses a uv: Users, Authenticated Users, Everyone.
_BROAD_GROUP_SIDS = ("S-1-5-32-545", "S-1-5-11", "S-1-1-0")


def _windows_elevated() -> bool:
    """Whether this process holds an elevated administrator token (False off Windows)."""
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def _icacls(path: Path, *arguments: str) -> None:
    """Run icacls and fail the test on a non-zero exit (it changes nothing when it fails)."""
    result = subprocess.run(  # noqa: S603 - fixed argv; icacls is a system tool
        ["icacls", str(path), *arguments],  # noqa: S607 - resolved from System32 on every Windows host
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, (
        f"icacls {path} {arguments} exited {result.returncode}: {result.stdout} {result.stderr}"
    )


def _current_user_sid() -> str:
    """This process's user SID, from whoami's locale-independent CSV form (Windows only)."""
    result = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],  # noqa: S607 - resolved from System32 on every Windows host
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=True,
    )
    return result.stdout.strip().split(",")[-1].strip('"')


def _other_user_sid() -> str:
    """A real account that is not this one: the Guest (RID 501) of this account's own domain."""
    return _current_user_sid().rsplit("-", 1)[0] + "-501"


def _private_dir(path: Path) -> Path:
    """A directory only this account, SYSTEM and Administrators can change (Users may read and run).

    The owner is left as Windows sets it (this account, or Administrators for an elevated process
    on some hosts); both are trusted by the runner, so no /setowner is needed.
    """
    path.mkdir(parents=True)
    _icacls(
        path,
        "/inheritance:r",
        "/grant:r",
        f"*{_current_user_sid()}:(OI)(CI)F",
        f"{_SID_ADMINISTRATORS}:(OI)(CI)F",
        f"{_SID_SYSTEM}:(OI)(CI)F",
        f"{_SID_USERS}:(OI)(CI)RX",
    )
    return path


def _admin_only_dir(path: Path) -> Path:
    """A directory only SYSTEM and Administrators can enter: what an elevated run makes for its caches."""
    path.mkdir(parents=True)
    _icacls(path, "/inheritance:r", "/grant:r", f"{_SID_ADMINISTRATORS}:(OI)(CI)F", f"{_SID_SYSTEM}:(OI)(CI)F")
    _icacls(path, "/setowner", _SID_ADMINISTRATORS)
    return path


def _user_writable_dir(path: Path, *, sid: str = _SID_USERS[1:]) -> Path:
    """A directory ``sid`` (every member of Users by default) may modify: the planted-uv situation.

    On Windows its owner is this account or Administrators, both trusted, so the grant alone is
    what makes it untrusted. On POSIX it is world-writable (``sid`` does not apply).
    """
    path.mkdir(parents=True)
    if sys.platform == "win32":
        _icacls(path, "/grant", f"*{sid}:(OI)(CI)M")
    else:
        path.chmod(0o777)
    return path


def _copy_uv(directory: Path) -> Path:
    """Copy the real uv into ``directory``: the copy sets UV to its own path when it runs."""
    assert _UV is not None
    target = directory / Path(_UV).name
    shutil.copy2(Path(_UV).resolve(), target)
    return target


def _uv_stand_in(directory: Path) -> Path:
    """A uv the runner can execute from ``directory`` whose own path the packed script reports.

    On POSIX a two-line wrapper that names itself and hands over to the real uv; on Windows a copy
    of uv.exe (no test can write an .exe), which reports itself through uv's own UV variable.
    """
    assert _UV is not None
    if sys.platform == "win32":
        return _copy_uv(directory)
    wrapper = directory / "uv"
    wrapper.write_text(
        f'#!/bin/sh\nPWSHPY_TEST_UV="$0"\nexport PWSHPY_TEST_UV\nexec "{_UV}" "$@"\n', encoding="utf-8", newline="\n"
    )
    wrapper.chmod(0o755)
    return wrapper


def _root_only_writable(path: Path) -> bool:
    """Whether the runner's root rule accepts ``path`` (not a symlink, no POSIX ACL checked here).

    Root owns the file and its directory and neither has group or other write; every directory
    above is root-owned and has neither unless it is sticky.
    """
    if path.is_symlink():
        return False
    for item in (path, path.parent):
        info = item.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            return False
    for ancestor in path.parent.resolve().parents:
        info = ancestor.stat()
        sticky = bool(info.st_mode & 0o1000)
        if info.st_uid != 0 or (info.st_mode & 0o022 and not sticky):
            return False
    return True


def _trusted_uv(tmp_path: Path) -> Path | None:
    """A uv an elevated run must accept, or None where this host cannot provide one.

    Windows: a copy in a directory only this account, SYSTEM and Administrators may change. POSIX:
    the system-wide /usr/local/bin/uv when root owns it, since no unprivileged test can create one.
    """
    if sys.platform == "win32":
        return _copy_uv(_private_dir(tmp_path / "trusted-bin"))
    system_wide = Path(_SYSTEM_WIDE_UV)
    if system_wide.is_file() and _root_only_writable(system_wide):
        return system_wide
    return None


#: Where an elevated run judges its pack cache ([98]). A runner forced elevated answers "trusted" there
#: unless the test is about that check: a test's cache sits in its temp directory, below one the test's
#: own account owns, which the POSIX root rule refuses (and a stand-in declared Windows off Windows has
#: no drive path to judge).
_CACHE_CHECK = "function Get-PwshPyCacheDistrust {"


def _trusting_the_cache(text: str) -> str:
    """``text`` with the elevated run's cache check answering "trusted" (one counted substitution)."""
    assert text.count(_CACHE_CHECK) == 1
    return text.replace(_CACHE_CHECK, f"{_CACHE_CHECK}\n    return ''\n}}\n\nfunction Get-PwshPyCacheDistrustOnHost {{")


#: Where an elevated run judges uv's cache directory ([430]): taken as trusted like the pack cache unless
#: a test is about that check (a test's cache sits below directories its own account owns, and a run that
#: keeps the real account's cache home would judge the real one).
_UV_CACHE_CHECK = "function Get-PwshPyUvCacheDistrust {"


def _trusting_the_uv_cache(text: str) -> str:
    """``text`` with the elevated run's uv-cache check answering "trusted" (one counted substitution)."""
    assert text.count(_UV_CACHE_CHECK) == 1
    return text.replace(
        _UV_CACHE_CHECK, f"{_UV_CACHE_CHECK}\n    return ''\n}}\n\nfunction Get-PwshPyUvCacheDistrustOnHost {{"
    )


#: Where the elevated .ps1 run judges the empty file it points GIT_CONFIG_GLOBAL at (Windows).
_GIT_CONFIG_CHECK = "$PwshPyGitGlobalWhy = Get-PwshPyEmptyFileDistrust -Path $PwshPyGitGlobal"


#: Where an elevated Windows run judges the folders above its private temporary directory, the first thing
#: it makes in the machine folder.
_TEMP_CHECK = "$why = Get-PwshPyDirChainDistrust -Path $temp"


def _trusting_the_temporary_directory(text: str) -> str:
    """``text`` with that check answering "trusted" (one counted substitution), for a test about a later
    check of the same folder."""
    assert text.count(_TEMP_CHECK) == 1
    return text.replace(_TEMP_CHECK, "$why = ''")


def _trusting_the_git_config(text: str) -> str:
    """``text`` with the elevated run's check of its empty git configuration file answering "trusted",
    for a test whose subject is something else (one counted substitution; nothing is created)."""
    assert text.count(_GIT_CONFIG_CHECK) == 1
    return text.replace(_GIT_CONFIG_CHECK, "$PwshPyGitGlobalWhy = ''")


#: The runner's POSIX trusted owners (root alone); a test widens it so its own files stand in for
#: root-owned ones, which no unprivileged test can create.
_TRUSTED_UIDS = "$PwshPyTrustedUids = @('0')"


def _elevation_stand_in(
    runner: Path,
    output: Path,
    *,
    elevated: str,
    running_sid: str | None = None,
    trust_my_uid: bool = False,
    real_data_home: bool = False,
    data_scratch: Path | None = None,
    judge_cache: bool = False,
    judge_uv_cache: bool = False,
    known_folders: dict[str, Path] | None = None,
) -> Path:
    """The whole runner with its elevation probe answering ``elevated`` (a PowerShell expression).

    One exact substitution and nothing else, so the uv lookup, the pin and the run are the shipped
    code. Without -PwshPyElevate nothing relaunches, so this probes the uv trust rule alone.
    ``running_sid`` also makes the runner believe it runs as that SID ('S-1-5-18' stands in for a
    SYSTEM scheduled task, which no test can start without changing the host). ``trust_my_uid``
    (POSIX) counts this test's uid as root for ownership, so a layout the test builds can pass or
    fail on everything but its owner. A runner forced elevated also takes ``data_home(output.parent)``
    for its account's data directory (see :func:`elevation_doubles.with_data_home`) unless
    ``real_data_home`` keeps the passwd or known-folder lookup; that real directory is then taken as
    trusted (see :func:`elevation_doubles.without_python_dir_check`). ``data_scratch`` replaces
    ``output.parent`` there, for a data directory the runner file cannot sit next to (a share). A runner
    forced elevated takes its pack cache as trusted (:func:`_trusting_the_cache`) unless ``judge_cache``
    keeps that check ([98]), and its uv cache (:func:`_trusting_the_uv_cache`) unless ``judge_uv_cache``
    does ([430]). ``known_folders`` (Windows) keeps every lookup and check the runner makes itself and
    answers the known folders it asks Windows for instead (:func:`elevation_doubles.with_known_folders`).
    """
    text = runner.read_text(encoding="utf-8")
    if elevated != "$false" and not judge_cache:
        text = _trusting_the_cache(text)
    if elevated != "$false" and not judge_uv_cache:
        text = _trusting_the_uv_cache(text)
    if known_folders is not None:
        text = with_known_folders(text, known_folders)
    elif elevated != "$false" and not real_data_home:
        text = with_data_home(text, data_scratch or output.parent, powershell=True)
    elif elevated != "$false":
        text = without_python_dir_check(text, powershell=True)
    if trust_my_uid and sys.platform != "win32":
        assert text.count(_TRUSTED_UIDS) == 1
        text = text.replace(_TRUSTED_UIDS, f"$PwshPyTrustedUids = @('0', '{os.getuid()}')")
    probes = [("function Test-PwshPyElevated {", elevated, "Test-PwshPyElevatedOnHost")]
    if running_sid is not None:
        probes.append(("function Get-PwshPyRunningUserSid {", f"'{running_sid}'", "Get-PwshPyRunningUserSidOnHost"))
    for old, answer, renamed in probes:
        assert text.count(old) == 1, old
        text = text.replace(old, f"{old}\n    return {answer}\n}}\n\nfunction {renamed} {{")
    output.write_text(text, encoding="utf-8")
    return output


def _run_with_path(
    tmp_path: Path,
    runner: Path,
    *arguments: str,
    path_first: Sequence[Path | str],
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    real_probe: bool = False,
    inherit_path: bool = True,
    install_uv: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a runner with exactly ``path_first`` ahead of the inherited PATH (no real uv added).

    A ``str`` entry reaches PATH exactly as spelled; a ``Path`` would normalise its separators.

    ``inherit_path=False`` makes ``path_first`` the whole PATH, for a test that must control every
    directory on it (the interpreter is started by its full path either way). ``install_uv`` drops
    ``-PwshPyNoInstallUv``, only for a runner whose installer download a test has replaced.

    The interpreter and library variables a suite run may carry (bmk's VIRTUAL_ENV among them) are
    dropped unless ``env`` sets them, so uv's interpreter choice is the one the test arranged, and an
    env file a test plants can set PYTHONPATH: uv does not override a variable the environment already
    holds (measured: with PYTHONPATH in the suite's environment the env-file control under make test
    never ran its plant). Python downloads are off unless ``env`` says otherwise ([92]); a runner
    forced elevated runs on this host's managed Python (read only), or the test skips when there is
    none, unless ``env`` names the managed directory itself. ``real_probe`` keeps a plain runner's own
    elevation probe on an elevated host (see :func:`_as_this_invoker`); there the probe says elevated
    and the runner names uv's cache from its account ([X22 C1]), so a copy answers that lookup inside
    ``tmp_path`` instead, never the real account's cache ([93], [111]).
    """
    assert _PWSH is not None
    if not real_probe:
        runner = _as_this_invoker(runner, arguments)
    elif _host_elevated():
        own_cache = runner.with_name(runner.stem + ".own-cache.ps1")
        own_cache.write_text(
            with_account_cache_home(runner.read_text(encoding="utf-8"), tmp_path, powershell=True), encoding="utf-8"
        )
        runner = own_cache
    child_env = {k: v for k, v in os.environ.items() if k not in (*INTERPRETER_VARIABLES, *LIBRARY_VARIABLES)}
    child_env.update({**_isolated_cache(tmp_path), "PYTHONIOENCODING": "utf-8", "UV_PYTHON_DOWNLOADS": "never"})
    # The directory stands in for the account's own cache directory of an elevated POSIX run, which only
    # its account can write (an elevated run judges it, [159] round 3); made before pwsh starts, which
    # puts its own cache below XDG_CACHE_HOME under the suite's umask (002 on a per-user-group host). One
    # a test made itself keeps its mode.
    account_cache = tmp_path / "default-cache"
    if sys.platform != "win32" and not account_cache.exists():
        account_cache.mkdir()
        account_cache.chmod(0o755)
    runner_text = runner.read_text(encoding="utf-8")
    can_be_elevated = any(f"{_STAND_IN_PROBE}{answer}" in runner_text for answer in ("$true", "[bool]$PwshPyRelay"))
    if can_be_elevated and "UV_PYTHON_INSTALL_DIR" not in (env or {}):
        child_env.update(managed_python_env(tmp_path, managed=_needs_managed_python()))
    child_env.update(env or {})
    # Never the real user's uv cache ([93]), unless the test names its own.
    child_env.setdefault("UV_CACHE_DIR", str(session_uv_cache()))
    child_env.pop("PWSHPY_TEST_UV", None)
    inherited = [os.environ.get("PATH", "")] if inherit_path else []
    child_env["PATH"] = os.pathsep.join([*map(str, path_first), *inherited])
    never_install = [] if install_uv else [_NEVER_INSTALL_UV]
    return subprocess.run(  # noqa: S603 - fixed argv built from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(runner), *never_install, *arguments],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        env=child_env,
        cwd=cwd,
    )


def _reported_uv(result: subprocess.CompletedProcess[str]) -> Path | None:
    """The uv the packed script says started it, or None when the script never ran."""
    for line in result.stdout.splitlines():
        if line.startswith("uv:") and line[3:]:
            return Path(line[3:].strip())
    return None


def _same(reported: Path | None, expected: Path) -> bool:
    return reported is not None and reported.exists() and reported.samefile(expected)


def _trust_runner(tmp_path: Path, *, elevated: str, trust_my_uid: bool = False) -> Path:
    entry = tmp_path / "which_uv.py"
    entry.write_text(_ENTRY_REPORTING_UV)
    manifest = pack_script(entry)
    return _elevation_stand_in(
        Path(manifest.output_path), tmp_path / "trust_stand_in.ps1", elevated=elevated, trust_my_uid=trust_my_uid
    )


_needs_a_trusted_uv = "this host cannot provide a uv an elevated run may trust (see _trusted_uv)"


@pytest.mark.local_only
def test_an_elevated_run_skips_a_uv_a_non_admin_can_modify(tmp_path: Path) -> None:
    """[56]: a uv planted FIRST on PATH in a directory non-admins can write is not what runs elevated."""
    trusted = _trusted_uv(tmp_path)
    if trusted is None:
        pytest.skip(_needs_a_trusted_uv)
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    runner = _trust_runner(tmp_path, elevated="$true", trust_my_uid=True)
    result = _run_with_path(tmp_path, runner, path_first=[planted.parent, trusted.parent])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), trusted), result.stdout + result.stderr
    assert _skip_line(result, planted), result.stderr


def _skip_line(result: subprocess.CompletedProcess[str], uv: Path) -> str:
    """The runner's skip line for ``uv``; case-folded on Windows, where Get-Command reports uv.EXE."""
    wanted = os.path.normcase(f"{_UV_SKIPPED} {uv}:")
    return next((line for line in result.stderr.splitlines() if os.path.normcase(line).startswith(wanted)), "")


@pytest.mark.local_only
def test_an_elevated_run_names_why_it_skipped_each_uv(tmp_path: Path) -> None:
    """Every PATH hit is judged and named: a directory Users may modify, then one another account may.

    Pins the parsed reason as well as the skip, so a misread ACL or listing cannot pass for a check.
    On Windows "another account" is a specific user SID (this domain's Guest); on POSIX, where an
    elevated run is root, any non-root owner is one.
    """
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    if sys.platform == "win32":
        other_sid = _other_user_sid()
        other = _user_writable_dir(tmp_path / "other-bin", sid=other_sid)
        expected_planted = f"its directory {planted.parent} lets {_SID_USERS[1:]} change it"
        expected_other = f"its directory {other} lets {other_sid} change it"
    else:
        other = tmp_path / "other-bin"
        other.mkdir()
        other.chmod(0o755)
        expected_planted = f"its directory {planted.parent} is writable by every account"
    other_uv = _uv_stand_in(other)
    if sys.platform != "win32":
        expected_other = f"its directory {other} is owned by uid {owned_by_another_account(other)}, not root"
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[planted.parent, other])
    assert expected_planted in _skip_line(result, planted), result.stderr
    assert expected_other in _skip_line(result, other_uv), result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")
def test_an_elevated_run_accepts_a_uv_only_the_running_account_can_modify(tmp_path: Path) -> None:
    """An elevated administrator's own per-user uv runs: owned by and writable only by that account.

    The running account already holds everything an elevated run could do with that uv, so only
    another principal's write access makes it a privilege escalation (user decision on [56]).
    """
    user_sid = _current_user_sid()
    own = _private_dir(tmp_path / "own-bin")
    own_uv = _copy_uv(own)
    for item in (own, own_uv):
        _icacls(item, "/setowner", f"*{user_sid}")
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[own])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), own_uv), result.stdout + result.stderr
    assert not _skip_line(result, own_uv), result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")
@pytest.mark.parametrize("group_sid", _BROAD_GROUP_SIDS, ids=["users", "authenticated-users", "everyone"])
def test_an_elevated_run_refuses_a_uv_a_broad_group_can_modify(tmp_path: Path, group_sid: str) -> None:
    """Users, Authenticated Users and Everyone write access still refuses a uv; the next one runs."""
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin", sid=group_sid))
    trusted = _trusted_uv(tmp_path)
    assert trusted is not None
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[planted.parent, trusted.parent])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), trusted), result.stdout + result.stderr
    assert f"its directory {planted.parent} lets {group_sid} change it" in _skip_line(result, planted), result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")
def test_as_system_the_strict_rule_is_unchanged(tmp_path: Path) -> None:
    """Running as SYSTEM, a logged-on account's own uv is refused; a uv only SYSTEM's peers control runs.

    The runner's identity probe answers S-1-5-18 here (starting a real SYSTEM task would change the
    host); since SYSTEM is already trusted, the running account adds nothing to the trusted set.
    Everything under this account's profile is therefore refused (the account owns the profile), so
    the positive case pins a system binary: whoami.exe stands in for uv, is accepted, and fails on
    the argument ``run`` with its own exit code 1. The managed-Python directory, the temporary directory
    and the empty git configuration file this test hands the run sit in the same profile, so their checks
    are taken as passed (the uv is the subject; [138]: the git file's check refused the run with 127 before uv was
    looked for, rightly, since SYSTEM trusts no account's profile).
    """
    user_sid = _current_user_sid()
    own = _private_dir(tmp_path / "own-bin")
    own_uv = _copy_uv(own)
    for item in (own, own_uv):
        _icacls(item, "/setowner", f"*{user_sid}")
    entry = tmp_path / "which_uv.py"
    entry.write_text(_ENTRY_REPORTING_UV)
    manifest = pack_script(entry)
    runner = _elevation_stand_in(
        Path(manifest.output_path), tmp_path / "system_stand_in.ps1", elevated="$true", running_sid="S-1-5-18"
    )
    text = without_python_dir_check(runner.read_text(encoding="utf-8"), powershell=True)
    runner.write_text(_trusting_the_temporary_directory(_trusting_the_git_config(text)), encoding="utf-8")
    searched = _run_with_path(tmp_path, runner, path_first=[own])
    assert f"its directory {own} is owned by {user_sid}" in _skip_line(searched, own_uv), searched.stderr
    assert not _skip_line(searched, own_uv).endswith("not root"), searched.stderr
    # PATH beyond own-bin is this host's, so a uv elsewhere might still pass; the account's own did not run.
    assert not _same(_reported_uv(searched), own_uv), searched.stdout + searched.stderr
    system_root = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
    whoami = system_root / "System32" / "whoami.exe"
    pinned = _run_with_path(tmp_path, runner, "-PwshPyUv", str(whoami), path_first=[own])
    assert _PIN_REFUSED not in pinned.stderr, pinned.stderr
    assert pinned.returncode == 1, pinned.stdout + pinned.stderr
    assert _reported_uv(pinned) is None, pinned.stdout


@pytest.mark.local_only
def test_an_elevated_run_uses_a_trusted_pinned_uv(tmp_path: Path) -> None:
    """-PwshPyUv names the uv outright; elevated, a trusted pin wins over a planted PATH hit."""
    trusted = _trusted_uv(tmp_path)
    if trusted is None:
        pytest.skip(_needs_a_trusted_uv)
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    # The planted uv must be one the runner would accept, so only the pin explains the result (POSIX:
    # with trust_my_uid this account's 0755 directory passes; on Windows the Users grant stays).
    planted.parent.chmod(0o755)
    runner = _trust_runner(tmp_path, elevated="$true", trust_my_uid=True)
    result = _run_with_path(tmp_path, runner, "-PwshPyUv", str(trusted), path_first=[planted.parent])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), trusted), result.stdout + result.stderr


@pytest.mark.local_only
def test_an_elevated_run_refuses_an_untrusted_pinned_uv(tmp_path: Path) -> None:
    """Elevated, a pin a non-admin can modify is refused with exit 127; the script never runs."""
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyUv", str(planted), path_first=[])
    assert result.returncode == 127, result.stdout + result.stderr
    assert os.path.normcase(f"{_PIN_REFUSED} -PwshPyUv: {planted}:") in os.path.normcase(result.stderr), result.stderr
    assert _reported_uv(result) is None, result.stdout


@pytest.mark.local_only
def test_an_unelevated_run_still_takes_the_first_uv_on_path(tmp_path: Path) -> None:
    """Control: not elevated, the lookup is unchanged - the first uv on PATH runs, trusted or not."""
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    runner = _trust_runner(tmp_path, elevated="$false")
    result = _run_with_path(tmp_path, runner, path_first=[planted.parent, Path(_UV or "uv").parent])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), planted), result.stdout + result.stderr
    assert _UV_SKIPPED not in result.stderr, result.stderr


@pytest.mark.local_only
def test_an_unelevated_run_uses_the_pinned_uv_as_is(tmp_path: Path) -> None:
    """Not elevated, a pin is taken as given, ahead of whatever PATH holds."""
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    runner = _trust_runner(tmp_path, elevated="$false")
    result = _run_with_path(tmp_path, runner, "-PwshPyUv", str(planted), path_first=[Path(_UV or "uv").parent])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), planted), result.stdout + result.stderr


@pytest.mark.parametrize(
    "arguments",
    [pytest.param(["-PwshPyUv", "relative/uv"], id="relative"), pytest.param(["-PwshPyUv"], id="missing")],
)
def test_a_pinned_uv_must_be_an_absolute_path(tmp_path: Path, arguments: list[str]) -> None:
    """A relative or missing -PwshPyUv value is a usage error (64), before anything is unpacked."""
    entry = tmp_path / "which_uv.py"
    entry.write_text(_ENTRY_REPORTING_UV)
    manifest = pack_script(entry)
    result = _run(Path(manifest.output_path), *arguments, env=_isolated_cache(tmp_path))
    assert result.returncode == _USAGE_EXIT, result.stdout + result.stderr
    assert "-PwshPyUv" in result.stderr, result.stderr
    assert _reported_uv(result) is None, result.stdout
    assert not (tmp_path / "cache").exists(), "the payload was unpacked for a malformed switch"


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows symbolic links and ACLs")
def test_an_elevated_run_follows_a_symlinked_uv_to_its_target(tmp_path: Path) -> None:
    """A uv.exe symlink is judged by its target too: an admin-only link into a writable dir is skipped."""
    trusted = _trusted_uv(tmp_path)
    if trusted is None:
        pytest.skip(_needs_a_trusted_uv)
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    links = _private_dir(tmp_path / "links-bin")
    link = links / "uv.exe"
    link.symlink_to(planted)
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[links, trusted.parent])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), trusted), result.stdout + result.stderr
    assert _skip_line(result, link), result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows symbolic links, junctions and ACLs")
@pytest.mark.parametrize("where", ["rooted-file", "volume-guid-file", "volume-guid-junction", "drive-path-control"])
def test_an_elevated_run_skips_a_uv_reached_through_a_link_it_cannot_place(tmp_path: Path, where: str) -> None:
    """[R1] on uv's own path (Get-PwshPyUvDistrust): a link on the way to a uv.exe whose target is rooted
    on the current drive (\\Users\\...) or spelled through the volume's GUID name (a file symlink, and a
    directory junction) is skipped with "names no drive or share path", though it leads to a uv the run
    would trust, and the next uv on PATH runs. The control, the same link with a drive-path target, is
    followed and its uv runs."""
    trusted = _trusted_uv(tmp_path)
    if trusted is None:
        pytest.skip(_needs_a_trusted_uv)
    fallback = _copy_uv(_private_dir(tmp_path / "fallback-bin"))
    links = _private_dir(tmp_path / "links-bin")
    if where == "volume-guid-junction":
        _junction(links / "via", _volume_guid_path(trusted.parent))
        found = links / "via" / trusted.name
    else:
        found = links / "uv.exe"
        found.symlink_to(
            {
                "rooted-file": str(trusted)[len(trusted.drive) :],
                "volume-guid-file": _volume_guid_path(trusted),
            }.get(where, str(trusted))
        )
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[found.parent, fallback.parent])
    assert result.returncode == 0, result.stdout + result.stderr
    if where == "drive-path-control":
        assert _same(_reported_uv(result), trusted), result.stdout + result.stderr
        assert not _skip_line(result, found), result.stderr
        return
    assert _same(_reported_uv(result), fallback), result.stdout + result.stderr
    skipped = _skip_line(result, found)
    assert "which names no drive or share path" in skipped, result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="the UAC relay exists only on Windows")
def test_the_elevated_child_keeps_the_pin_and_relays_what_it_skipped(tmp_path: Path) -> None:
    """-PwshPyUv survives the UAC relaunch, and the child's skip lines reach the parent's stderr.

    The stand-in answers "elevated" only in the relaunched child (the one holding -PwshPyRelay),
    as UAC would. The child skips the planted PATH hit, names it through the relay, and runs the
    pinned uv; the pinned one must also pass the trust rule there.
    """
    trusted = _trusted_uv(tmp_path)
    if trusted is None:
        pytest.skip(_needs_a_trusted_uv)
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    entry = tmp_path / "which_uv.py"
    entry.write_text(_ENTRY_REPORTING_UV)
    manifest = pack_script(entry)
    stand_in = _whole_runner_stand_in(
        Path(manifest.output_path), tmp_path / "relay_stand_in.ps1", elevated="[bool]$PwshPyRelay"
    )
    pinned = _run_with_path(
        tmp_path, stand_in, "-PwshPyElevate", "-PwshPyUv", str(trusted), path_first=[planted.parent]
    )
    assert pinned.returncode == 0, pinned.stdout + pinned.stderr
    assert _same(_reported_uv(pinned), trusted), pinned.stdout + pinned.stderr
    searched = _run_with_path(tmp_path, stand_in, "-PwshPyElevate", path_first=[planted.parent, trusted.parent])
    assert searched.returncode == 0, searched.stdout + searched.stderr
    assert _same(_reported_uv(searched), trusted), searched.stdout + searched.stderr
    assert _skip_line(searched, planted), searched.stderr


# --- round 2: ancestors, a planted ls / id, POSIX root PATH ------------------------------------

_WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")
_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and root")


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_refuses_a_locked_uv_under_a_deletable_ancestor(tmp_path: Path) -> None:
    """A locked leaf under an ancestor Users may modify (Delete, DeleteChild) is refused.

    Users could rename the locked directory away and put their own in its place between the check
    and the exec, so the lock on the leaf is worth nothing (like a Tools folder under the C: root
    that inherits the root's Modify grant).
    """
    deletable = _user_writable_dir(tmp_path / "deletable")
    locked = _private_dir(deletable / "locked-bin")
    uv = _copy_uv(locked)
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[locked])
    assert f"its ancestor {deletable} lets {_SID_USERS[1:]} change it" in _skip_line(result, uv), result.stderr
    assert not _same(_reported_uv(result), uv), result.stdout + result.stderr


#: Judges directories with the artefact's own walk: each one gets a file name that does not exist,
#: so a directory and every ancestor that pass leave only the missing file's unreadable ACL.
_DIRECTORY_TRUST_PROBE = r"""
param([string] $Artefact, [string] $RunningSid)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$tokens, [ref]$errors)
$language = 'System.Management.Automation.Language'
$functions = $ast.FindAll({ param($n) $n -is ("$language.FunctionDefinitionAst" -as [type]) }, $false)
foreach ($definition in $functions) { . ([ScriptBlock]::Create($definition.Extent.Text)) }
$wanted = '^\$PwshPy(TrustedSids|FileWriteRights|DirectoryWriteRights|AncestorWriteRights|TrustedUids)$'
$assignments = $ast.FindAll({
    param($n)
    $n -is ("$language.AssignmentStatementAst" -as [type]) -and $n.Left.Extent.Text -match $wanted
}, $false)
foreach ($assignment in $assignments) { . ([ScriptBlock]::Create($assignment.Extent.Text)) }
$PwshPyOnWindows = $true
$PwshPyRelay = ''
if ($RunningSid) { $script:ForcedSid = $RunningSid; function Get-PwshPyRunningUserSid { return $script:ForcedSid } }
$systemProfile = Join-Path $env:SystemRoot 'System32\config\systemprofile'
foreach ($directory in @($env:USERPROFILE, $env:LOCALAPPDATA, $systemProfile)) {
    Write-Output ($directory + '|' + (Get-PwshPyUvDistrust -Path (Join-Path $directory 'pwshpy-x12-absent.exe')))
}
"""


def _directory_trust(tmp_path: Path, *, running_sid: str = "") -> dict[str, str]:
    assert _PWSH is not None
    tmp_path.mkdir(parents=True, exist_ok=True)
    manifest = pack_script(_project(tmp_path))
    probe = tmp_path / "directory_trust.ps1"
    probe.write_text(_DIRECTORY_TRUST_PROBE, encoding="utf-8")
    # The probe loads only the runner's functions, never its top-level PSModulePath reset ([310]), so a
    # Windows PowerShell 5.1 host started below pwsh 7 could not load Get-Acl here; it starts with no
    # inherited PSModulePath, and either host computes its own default at startup.
    env = {name: value for name, value in os.environ.items() if name.upper() != "PSMODULEPATH"}
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(probe), str(manifest.output_path), running_sid],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    return dict(line.split("|", 1) for line in result.stdout.splitlines() if "|" in line)


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_the_profile_and_the_system_profile_pass_the_ancestor_walk(tmp_path: Path) -> None:
    """Under the running-account rule a per-user profile and SYSTEM's profile are trusted, ancestors included.

    Only the probe's absent file is left to fail; under SYSTEM the user's profile is refused.
    """
    verdicts = _directory_trust(tmp_path)
    assert len(verdicts) == 3, verdicts
    for directory, why in verdicts.items():
        assert why.startswith("the ACL of ") and "pwshpy-x12-absent.exe" in why, (directory, why)
    as_system = _directory_trust(tmp_path / "system", running_sid="S-1-5-18")
    profile = os.environ["USERPROFILE"]
    assert "is owned by" in as_system[profile] or " lets " in as_system[profile], as_system
    system_profile = next(key for key in as_system if key.lower().endswith("systemprofile"))
    assert as_system[system_profile].startswith("the ACL of "), as_system


def _marker_double(directory: Path, name: str, marker: Path, body: str) -> None:
    tool = directory / name
    tool.write_text(f'#!/bin/sh\necho {name} >> "{marker}"\n{body}\n', encoding="utf-8", newline="\n")
    tool.chmod(0o755)


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
def test_an_elevated_posix_run_never_runs_a_planted_ls(tmp_path: Path) -> None:
    """As root the .ps1 lists modes with the ls from the fixed system dirs, never one planted on PATH.

    The planted ls claims every path is root-owned 0755; trusting it would accept the planted uv.
    """
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    marker = tmp_path / "ran.txt"
    _marker_double(planted.parent, "ls", marker, "echo 'drwxr-xr-x 2 0 0 4096 Jan  1 00:00 x'")
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[planted.parent])
    assert not marker.exists(), "the planted ls ran"
    assert not _same(_reported_uv(result), planted), result.stdout + result.stderr
    assert "is writable by every account" in _skip_line(result, planted), result.stderr


# --- [107] elevated runs: uv sees only trusted PATH directories, the script all of them -----------

_ENTRY_REPORTING_PATH = """import os
print("path:" + os.environ.get("PATH", ""))
"""

_NO_GIT_HINT = "pwshpy: no git on uv's PATH: "


def _path_runner(tmp_path: Path, *, elevated: str) -> tuple[Path, list[Path]]:
    """A runner whose script reports its PATH, plus the PATH head holding a uv it trusts (see
    :func:`_python_runner`: on POSIX this test's own uid counts as root's)."""
    return _python_runner(tmp_path, elevated=elevated, source=_ENTRY_REPORTING_PATH)


def _reported_path(result: subprocess.CompletedProcess[str]) -> str:
    lines = [line[5:] for line in result.stdout.splitlines() if line.startswith("path:")]
    assert len(lines) == 1, result.stdout + result.stderr
    return lines[0]


def _path_powershell_sees(path: str) -> str:
    """The PATH a runner started with ``path`` reads as its caller's: pwsh puts its own directory in
    front at startup, which would otherwise pass for an entry uv put there."""
    assert _PWSH is not None
    result = subprocess.run(  # noqa: S603 - fixed argv built from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-Command", "[Console]::Out.Write($env:PATH)"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=True,
        env={**os.environ, "PATH": path},
    )
    return result.stdout


def _git_requirement(tmp_path: Path) -> str:
    """A git+file requirement, so uv runs git to fetch it (the same source as the .sh e2e tests)."""
    return f"pwshpy-git-probe @ git+{write_git_source(tmp_path).as_uri()}"


def _writable_by_others(directory: Path) -> str:
    """Why the runner's walk refuses ``directory`` made by :func:`_user_writable_dir` (default sid)."""
    if sys.platform == "win32":
        return f"its directory {directory} lets {_SID_USERS[1:]} change it"
    return f"its directory {directory} is writable by every account"


@pytest.mark.local_only
def test_an_elevated_run_leaves_an_untrusted_directory_off_uvs_path(tmp_path: Path) -> None:
    """[107]: a PATH directory other accounts can modify is named and left off uv's PATH; the script
    still gets the caller's whole PATH, behind the entries uv puts in front (user decision: "Keep uv's
    entry first")."""
    planted = _user_writable_dir(tmp_path / "planted-bin")
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=[planted, *uv_dirs])
    assert result.returncode == 0, result.stdout + result.stderr
    leaving = f"pwshpy: leaving {planted} off uv's PATH: {_writable_by_others(planted)}"
    assert leaving in result.stderr, result.stderr
    caller = _path_powershell_sees(os.pathsep.join([str(planted), *map(str, uv_dirs), os.environ.get("PATH", "")]))
    seen = _reported_path(result)
    assert seen.endswith(os.pathsep + caller), seen
    assert seen[: -len(caller)].strip(os.pathsep), f"uv put nothing in front of the caller's PATH: {seen}"


@pytest.mark.local_only
@pytest.mark.parametrize("planted_count", [0, 1, 3])
def test_an_elevated_run_sums_up_the_directories_left_off_uvs_path(tmp_path: Path, planted_count: int) -> None:
    """Without -PwshPyVerbose the directories left out get one line together, naming their number and the
    switch that lists them; none left out, no line. The number is that of the lines the same run prints
    with the switch: pwsh puts a directory of its own on PATH, which this host may or may not trust."""
    planted = [_user_writable_dir(tmp_path / f"planted-{number}") for number in range(planted_count)]
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    path = [*planted, *planted[:1], *uv_dirs]
    detailed = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=path, inherit_path=False)
    count = detailed.stderr.count("pwshpy: leaving ")
    assert count >= planted_count, detailed.stderr
    result = _run_with_path(tmp_path, runner, path_first=path, inherit_path=False)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = [line for line in result.stderr.splitlines() if "off uv's PATH" in line]
    assert len(lines) == min(count, 1), result.stderr
    if count:
        noun = "directory" if count == 1 else "directories"
        assert lines[0].startswith(f"pwshpy: note: {count} PATH {noun} left off uv's PATH, "), lines
        assert "-PwshPyVerbose" in lines[0], lines


@pytest.mark.local_only
def test_verbose_names_each_directory_left_off_uvs_path_once(tmp_path: Path) -> None:
    """-PwshPyVerbose names every directory left out, one PATH names twice only once, and prints no sum."""
    planted = [_user_writable_dir(tmp_path / f"planted-{number}") for number in range(2)]
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    path = [*planted, planted[0], *uv_dirs]
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=path, inherit_path=False)
    assert result.returncode == 0, result.stdout + result.stderr
    for directory in planted:
        assert result.stderr.count(f"pwshpy: leaving {directory} off uv's PATH: ") == 1, result.stderr
    assert "pwshpy: note: " not in result.stderr, result.stderr


@pytest.mark.local_only
def test_an_elevated_run_names_a_refused_uv_once(tmp_path: Path) -> None:
    """A uv in a directory PATH names twice is skipped with one line."""
    planted = _user_writable_dir(tmp_path / "planted-bin")
    name = "uv.exe" if sys.platform == "win32" else "uv"
    shutil.copy(str(shutil.which("uv")), planted / name)
    (planted / name).chmod(0o755)
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[planted, planted, *uv_dirs], inherit_path=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr.count(_UV_SKIPPED) == 1, result.stderr
    assert os.path.normcase(f"{_UV_SKIPPED} {planted / name}:") in os.path.normcase(result.stderr), result.stderr


@pytest.mark.local_only
def test_a_run_that_is_not_elevated_leaves_uvs_path_alone(tmp_path: Path) -> None:
    """Control: not elevated, nothing is filtered or named."""
    planted = _user_writable_dir(tmp_path / "planted-bin")
    runner, uv_dirs = _path_runner(tmp_path, elevated="$false")
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=[planted, *uv_dirs])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "off uv's PATH" not in result.stderr, result.stderr
    assert str(planted) in _reported_path(result).split(os.pathsep), result.stdout


@pytest.mark.local_only
def test_a_run_that_is_not_elevated_ignores_an_inherited_path_hand_over(tmp_path: Path) -> None:
    """[107]: the variables an elevated run hands the shim, inherited by an unelevated run, must not
    replace the PATH its script gets (the .ps1 always starts the shim, unlike the .sh)."""
    planted = _user_writable_dir(tmp_path / "planted-bin")
    runner, uv_dirs = _path_runner(tmp_path, elevated="$false")
    bogus = str(tmp_path / "not-the-callers-path")
    hand_over = {"PWSHPY_PACK_PATH": bogus, "PWSHPY_PACK_UV_PATH": bogus}
    result = _run_with_path(tmp_path, runner, path_first=[planted, *uv_dirs], env=hand_over)
    assert result.returncode == 0, result.stdout + result.stderr
    seen = _reported_path(result).split(os.pathsep)
    assert bogus not in seen, seen
    assert str(planted) in seen, seen


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs and a real git.exe")
def test_an_elevated_windows_run_never_runs_a_planted_git(tmp_path: Path) -> None:
    """[107] as measured: a git.exe planted in a directory Authenticated Users can modify is not the git uv runs.

    The stand-in is a copy of whoami.exe: run as git, it fails uv's first git call naming its own path.
    uv still fetches the source with a trusted git (the fetch leaves its FETCH_HEAD in the run's uv
    cache, the one :func:`_elevation_stand_in` names inside ``tmp_path``; see
    :func:`fetched_git_source`), so a missing path is not a run that never reached git.
    """
    planted = _user_writable_dir(tmp_path / "planted-git", sid=_BROAD_GROUP_SIDS[1])
    shutil.copy(Path(os.environ["SYSTEMROOT"]) / "System32" / "whoami.exe", planted / "git.exe")
    trusted = _trusted_uv(tmp_path)
    if trusted is None or shutil.which("git") is None:
        pytest.skip("needs a trusted uv and a real git on this host")
    entry = tmp_path / "needs_git.py"
    entry.write_text(f'# /// script\n# dependencies = ["{_git_requirement(tmp_path)}"]\n# ///\nprint("ran")\n')
    runner = _elevation_stand_in(Path(pack_script(entry).output_path), tmp_path / "git_stand_in.ps1", elevated="$true")
    result = _run_with_path(
        tmp_path, runner, "-PwshPyVerbose", path_first=[planted, trusted.parent], env={"UV_PYTHON_DOWNLOADS": "never"}
    )
    assert fetched_git_source(default_uv_cache_dir(tmp_path)), "uv fetched no git source: " + result.stderr
    assert str(planted / "git.exe") not in result.stderr, result.stderr
    assert f"pwshpy: leaving {planted} off uv's PATH: " in result.stderr, result.stderr


def _planted_git_dir(tmp_path: Path, marker: Path) -> tuple[Path, Path]:
    """A directory other accounts can modify holding a git, and that git; it never runs a real one.

    POSIX: a script recording that it ran. Windows: a copy of whoami.exe (no test can write an .exe).
    """
    planted = _user_writable_dir(tmp_path / "planted-git-bin")
    if sys.platform == "win32":
        git = planted / "git.exe"
        shutil.copy(Path(os.environ["SYSTEMROOT"]) / "System32" / "whoami.exe", git)
        return planted, git
    _marker_double(planted, "git", marker, "exit 1")
    return planted, planted / "git"


@pytest.mark.local_only
@pytest.mark.skipif(shutil.which("git") is None, reason="needs a real git")
@pytest.mark.parametrize(
    ("gits", "hinted"),
    [("planted-only", True), ("planted-and-trusted", False), ("none", False)],
    ids=["planted-only", "planted-and-trusted", "none"],
)
def test_an_elevated_run_names_why_uv_has_no_git(tmp_path: Path, gits: str, hinted: bool) -> None:
    """[107]: when every git on the caller's PATH sits in a directory left off uv's PATH, one stderr line
    says a git dependency will fail and why; none when a trusted git is left, or when there is no git.

    The PATH is exactly the one listed, so no git elsewhere on this host's PATH decides the case.
    """
    real_git = Path(str(shutil.which("git"))).parent
    if sys.platform != "win32" and not _root_only_writable(real_git / "git"):
        pytest.skip(f"the real git in {real_git} is not one a root run trusts")
    marker = tmp_path / "git-ran.txt"
    planted, planted_git = _planted_git_dir(tmp_path, marker)
    first: list[Path] = {"planted-only": [planted], "planted-and-trusted": [planted, real_git], "none": []}[gits]
    # Windows keeps its system directories, which hold no git; the runner itself needs no PATH.
    system: list[Path] = [Path(os.environ["SYSTEMROOT"]) / "System32"] if sys.platform == "win32" else []
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[*first, *uv_dirs, *system], inherit_path=False)
    assert result.returncode == 0, result.stdout + result.stderr
    hints = [line for line in result.stderr.splitlines() if line.startswith(_NO_GIT_HINT)]
    assert len(hints) == (1 if hinted else 0), result.stderr
    if hinted:
        assert str(planted_git) in hints[0], hints[0]
        only = (
            "in a directory no other account can modify (e.g. a system-wide install)"
            if sys.platform == "win32"
            else "in a directory only root can modify"
        )
        assert only in hints[0], hints[0]
    assert not marker.exists(), "the hint ran git"


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.skipif(shutil.which("git") is None, reason="needs a real git")
@pytest.mark.parametrize(
    ("elevated", "planted_runs"),
    [pytest.param("$true", False, id="root"), pytest.param("$false", True, id="not-root-control")],
)
def test_a_posix_root_run_never_runs_a_git_planted_on_path(tmp_path: Path, elevated: str, planted_runs: bool) -> None:
    """[107] on the .ps1 under POSIX pwsh: a git planted first on PATH in a world-writable directory is not
    the git uv runs as root for a git+file dependency; the control, not root, runs it.

    The planted git records that it ran, then hands over to the real one, so both arms reach the fetch:
    uv's fetch appears in the cache, so a missing marker is not a run that never reached git. Offline,
    so both arms then fail to build the source. local_only: it needs a uv-managed Python and a git only
    root can modify, which the CI runners do not guarantee."""
    managed = _needs_managed_python()
    real_git = Path(str(shutil.which("git")))
    if not _root_only_writable(real_git):
        pytest.skip(f"the real git {real_git} is not one a root run trusts")
    marker = tmp_path / "git-ran.txt"
    planted = _user_writable_dir(tmp_path / "planted-git-bin")
    _marker_double(planted, "git", marker, f'exec "{real_git}" "$@"')
    source = f'# /// script\n# dependencies = ["{_git_requirement(tmp_path)}"]\n# ///\nprint("ran")\n'
    runner, head = _python_runner(tmp_path, elevated=elevated, source=source)
    environment = {**interpreter_probe_env(tmp_path, managed=managed), "UV_OFFLINE": "1"}
    result = _run_with_path(
        tmp_path, runner, "-PwshPyVerbose", path_first=[planted, *head], env=environment, cwd=_clean_cwd(tmp_path)
    )
    caches = (default_uv_cache_dir(tmp_path), tmp_path / "uv-cache")
    assert any(fetched_git_source(cache) for cache in caches), "uv fetched no git source: " + result.stderr
    assert marker.exists() is planted_runs, result.stdout + result.stderr
    leaving = f"pwshpy: leaving {planted} off uv's PATH: {_writable_by_others(planted)}"
    assert (leaving in result.stderr) is not planted_runs, result.stderr


# --- [146] elevated runs trust no network (UNC) path ---------------------------------------------

#: Why the runner's walk refuses a path on a network share, whatever ACL its server reports.
_NETWORK_PATH = "it is a network path, and an elevated run trusts only local paths"
#: Why it refuses a device-namespace path other than the extended-length drive form.
_DEVICE_PATH = "it is a device path, and an elevated run trusts only local drive paths"

#: Each way the runner can meet a UNC path, built from the plain ``\\server\share\...`` spelling.
_NETWORK_SPELLINGS: dict[str, Callable[[str], str]] = {
    "unc": lambda share: share,
    "forward-slashes": lambda share: share.replace("\\", "/"),
    "mixed-separators": lambda share: "\\/" + share[2:],
    "extended-length": lambda share: "\\\\?\\UNC\\" + share[2:],
}


def _admin_share(path: Path) -> str:
    """``path`` reached through this host's own administrative share (``\\\\localhost\\c$\\...``), or a skip.

    The server is this host, so it reports exactly the ACL the local walk reads: a test that sees the
    share refused sees the network rule at work, not a different ACL.
    """
    drive, rest = os.path.splitdrive(str(path))
    share = f"\\\\localhost\\{drive[:1].lower()}$" + rest
    if not Path(share).is_dir():
        pytest.skip(f"this host's administrative share {share} is not reachable")
    return share


_NETWORK_RULE_PROBE = r"""
param([string] $Artefact, [Parameter(ValueFromRemainingArguments = $true)] [string[]] $Paths)
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$null, [ref]$null)
$language = 'System.Management.Automation.Language'
$functions = $ast.FindAll({ param($n) $n -is ("$language.FunctionDefinitionAst" -as [type]) }, $false)
foreach ($definition in $functions) { . ([ScriptBlock]::Create($definition.Extent.Text)) }
$PwshPyOnWindows = $true
foreach ($path in $Paths) {
    # The walk only for a refused spelling: it returns before touching the filesystem there, while a
    # local one would read ACLs this host may not have.
    $rule = Get-PwshPyNetworkDistrust -Path $path
    $walk = if ($rule) { Get-PwshPyUvDistrust -Path $path } else { '' }
    Write-Output ($path + "`t" + $rule + "`t" + $walk)
}
"""

#: Spellings the rule refuses as network paths, with either separator and the device prefixes.
_NETWORK_RULE_NETWORK = (
    r"\\server\share\bin\uv.exe",
    "//server/share/bin/uv.exe",
    r"\/server\share/bin\uv.exe",
    r"\\?\UNC\server\share\bin\uv.exe",
    r"\\?\unc\server\share\bin\uv.exe",
    "//?/UNC/server/share/bin/uv.exe",
    r"\\.\UNC\server\share\bin\uv.exe",
    r"\\server",
)
#: Device-namespace spellings the rule refuses: none of them is a plain drive path.
_NETWORK_RULE_DEVICE = (
    r"\\.\C:\bin\uv.exe",
    r"\\?\GLOBALROOT\Device\Mup\server\share\uv.exe",
    r"\\?\Volume{00000000-0000-0000-0000-000000000000}\bin\uv.exe",
    r"\\.\pipe\uv",
)
#: Local spellings the rule leaves to the ACL walk.
_NETWORK_RULE_LOCAL = (r"C:\bin\uv.exe", "c:/bin/uv.exe", r"\\?\C:\bin\uv.exe", "//?/C:/bin/uv.exe")


def test_the_network_rule_judges_every_unc_spelling(tmp_path: Path) -> None:
    """[146]: every UNC spelling is refused as a network path, by the rule and by the walk that calls it;
    other device-namespace paths are refused as device paths; drive paths, the extended-length one
    included, are left to the ACL walk. Pure string work, so it runs on any host with a PowerShell."""
    assert _PWSH is not None
    probe = tmp_path / "network_rule.ps1"
    probe.write_text(_NETWORK_RULE_PROBE, encoding="utf-8")
    artefact = pack_script(_project(tmp_path)).output_path
    spellings = (*_NETWORK_RULE_NETWORK, *_NETWORK_RULE_DEVICE, *_NETWORK_RULE_LOCAL)
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(probe), str(artefact), *spellings],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    verdicts = {path: (rule, walk) for path, rule, walk in (line.split("\t") for line in result.stdout.splitlines())}
    assert len(verdicts) == len(spellings), result.stdout
    for path in _NETWORK_RULE_NETWORK:
        assert verdicts[path] == (_NETWORK_PATH, _NETWORK_PATH), (path, verdicts[path])
    for path in _NETWORK_RULE_DEVICE:
        assert verdicts[path] == (_DEVICE_PATH, _DEVICE_PATH), (path, verdicts[path])
    for path in _NETWORK_RULE_LOCAL:
        assert verdicts[path] == ("", ""), (path, verdicts[path])


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("spelling", sorted(_NETWORK_SPELLINGS))
def test_an_elevated_run_leaves_a_network_path_off_uvs_path(tmp_path: Path, spelling: str) -> None:
    """[146]: a PATH directory on a network share is named and left off uv's PATH, whatever ACL its server
    reports. The directory is private, so the same directory spelled locally passes the walk (the
    control) and the share, this host's own, reports that same ACL: only the network rule refuses it."""
    shared = _private_dir(tmp_path / "shared-bin")
    entry = _NETWORK_SPELLINGS[spelling](_admin_share(shared))
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=[entry, shared, *uv_dirs])
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"pwshpy: leaving {entry} off uv's PATH: {_NETWORK_PATH} (" in result.stderr, result.stderr
    assert f"pwshpy: leaving {shared} off" not in result.stderr, result.stderr


def _network_link(tmp_path: Path, target: str) -> Path:
    """A directory symlink in a private directory, pointing at the network path ``target``."""
    link = _private_dir(tmp_path / "links") / "net"
    link.symlink_to(target, target_is_directory=True)
    return link


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_leaves_a_link_to_a_network_path_off_uvs_path(tmp_path: Path) -> None:
    """[146]: a local PATH directory that is a link to a share is refused for its resolved target. The
    link and the directory holding it are private, so nothing else about it fails the walk."""
    share = _admin_share(_private_dir(tmp_path / "shared-bin"))
    link = _network_link(tmp_path, share)
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=[link, *uv_dirs])
    assert result.returncode == 0, result.stdout + result.stderr
    refused = f"pwshpy: leaving {link} off uv's PATH: the link {link} points to {share}: {_NETWORK_PATH} ("
    assert refused in result.stderr, result.stderr


#: Runs the artefact's Get-PwshPyMappedUncPath over each path in a JSON file, with Get-PSDrive replaced by
#: a table of drives (a function outranks the cmdlet), so no share is needed: prints a JSON list of answers.
_MAPPED_UNC_PROBE = r"""
param([string] $Artefact, [string] $Paths)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$tokens, [ref]$errors)
$found = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $node.Name -eq 'Get-PwshPyMappedUncPath'
}, $false)
. ([ScriptBlock]::Create($found.Extent.Text))
function Get-PSDrive {
    param([string] $Name, [string] $PSProvider, $ErrorAction)
    switch ($Name) {
        'Z' { return [pscustomobject]@{ DisplayRoot = '\\srv\share' } }
        'Y' { return [pscustomobject]@{ DisplayRoot = '\\srv\share\deep\' } }
        'C' { return [pscustomobject]@{ DisplayRoot = $null } }
        'D' { return [pscustomobject]@{ DisplayRoot = 'D:\' } }
    }
}
$values = ConvertFrom-Json (Get-Content -LiteralPath $Paths -Raw)
$answers = @($values | ForEach-Object { Get-PwshPyMappedUncPath -Path $_ })
ConvertTo-Json -Compress -InputObject $answers
"""


def test_only_a_path_on_a_mapped_drive_has_a_unc_spelling(tmp_path: Path) -> None:
    """[330]: only a drive whose root is a share answers; a local drive, a drive that cannot be read, a
    UNC path and a POSIX path answer nothing, and the rest of the path, spaces included, is kept."""
    cases = {
        "Z:\\sub dir\\x.ps1": "\\\\srv\\share\\sub dir\\x.ps1",
        "z:\\sub": "\\\\srv\\share\\sub",
        "Z:\\": "\\\\srv\\share\\",
        "Y:\\sub": "\\\\srv\\share\\deep\\sub",
        "C:\\work": "",
        "D:\\work": "",
        "Q:\\no such drive": "",
        "\\\\srv\\share\\sub": "",
        "/opt/work": "",
    }
    assert _PWSH is not None
    manifest = pack_script(_project(tmp_path))
    probe = tmp_path / "probe.ps1"
    probe.write_text(_MAPPED_UNC_PROBE, encoding="utf-8")
    paths = tmp_path / "paths.json"
    paths.write_text(json.dumps(list(cases)), encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(probe), str(manifest.output_path), str(paths)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert dict(zip(cases, json.loads(result.stdout), strict=True)) == cases


def _net_use(*args: str) -> subprocess.CompletedProcess[str]:
    """``net use`` with ``args``, its output captured (the text is localised: callers read the exit code)."""
    net = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "net.exe"
    return subprocess.run(  # noqa: S603 - fixed argv from the system directory
        [str(net), "use", *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


@pytest.fixture
def mapped_drive(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """A free drive letter mapped (``net use``) to this host's administrative share, and a private local
    directory, as ``("X:\\<rest of the directory>", directory)``: the same directory, spelled through
    the mapped drive. Removed again afterwards; a skip when no letter is free or the share is refused."""
    shared = _private_dir(tmp_path / "mapped-bin")
    share = _admin_share(shared)
    free = [letter for letter in "PQRSTUVWXYZ" if not Path(f"{letter}:\\").exists()]
    if not free:
        pytest.skip("no free drive letter to map")
    letter = free[-1]
    rest = os.path.splitdrive(str(shared))[1]
    root = share[: len(share) - len(rest)]
    mapped = _net_use(f"{letter}:", root)
    if mapped.returncode != 0:
        pytest.skip(f"net use {letter}: {root} failed (exit {mapped.returncode})")
    try:
        yield f"{letter}:{rest}", shared
    finally:
        _net_use(f"{letter}:", "/delete", "/y")


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_the_real_connection_of_a_mapped_drive_is_refused_naming_its_share(mapped_drive: tuple[str, Path]) -> None:
    """[390] The real WNetGetConnection answers the letter; a local drive answers nothing."""
    connection_of = elevation._network_connection  # pyright: ignore[reportPrivateUsage] - white-box test
    letter_path, _ = mapped_drive
    assert connection_of(letter_path[:2]) is not None
    assert connection_of(os.environ["SYSTEMDRIVE"]) is None
    with pytest.raises(ElevationDirectoryError, match="mapped network drive"):
        elevation.refuse_a_mapped_drive(letter_path, connection_of=connection_of)


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_a_drive_relative_directory_is_refused_naming_a_rooted_unc_path(
    mapped_drive: tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """[390] ``Z:sub`` must name ``\\\\srv\\share\\...``, never the different share ``\\\\srv\\sharesub``."""
    drive = mapped_drive[0][:2]
    monkeypatch.setattr(elevation, "is_elevated", lambda: False)  # this box's session is elevated already
    share = elevation._network_connection(drive)  # pyright: ignore[reportPrivateUsage] - white-box test
    assert share is not None
    rooted = share.rstrip("\\") + "\\"
    with pytest.raises(ElevationDirectoryError) as raised:
        elevation.elevate(cwd=f"{drive}sub")
    assert f"as {rooted}" in str(raised.value)


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_the_relaunch_from_a_mapped_drive_keeps_the_letter_and_names_the_unc_path(
    tmp_path: Path, mapped_drive: tuple[str, Path]
) -> None:
    """[330]: the child gets the caller's directory and runner as spelled, so nothing elevated changes
    to a share unasked, and the real drive's UNC spelling beside them for its refusal. The child here
    is not elevated, since no test can answer a UAC prompt: this pins the command line."""
    entry, shared = mapped_drive
    share = _admin_share(shared)
    (shared / "work").mkdir()
    exit_code, report, stderr = _run_relaunch_stand_in(tmp_path, Path(entry) / "harness", Path(entry) / "work", "plain")
    assert exit_code == 5, (report, stderr)
    argv = cast("list[object]", report["argv"])
    host_argv = [str(word) for word in cast("list[object]", report["host_argv"])]
    assert str(argv[3]).lower() == f"{entry}\\work".lower()
    assert argv[4] == "-PwshPyRelayCwdUnc"
    assert str(argv[5]).lower() == f"{share}\\work".lower()
    assert f"{entry}\\harness\\relaunch.ps1".lower() in [word.lower() for word in host_argv], host_argv


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_leaves_a_mapped_network_drive_off_uvs_path(
    tmp_path: Path, mapped_drive: tuple[str, Path]
) -> None:
    """[147]: a PATH directory on a drive letter mapped to a share is refused as a network path, whatever
    ACL the server reports. The share is this host's own and the directory private, so the same
    directory spelled locally passes the walk (the control): only the drive's type refuses it."""
    entry, shared = mapped_drive
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=[entry, shared, *uv_dirs])
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"pwshpy: leaving {entry} off uv's PATH: {_NETWORK_PATH} (" in result.stderr, result.stderr
    assert f"pwshpy: leaving {shared} off" not in result.stderr, result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_keeps_an_extended_length_local_path_on_uvs_path(tmp_path: Path) -> None:
    """[146] control: ``\\\\?\\C:\\...`` is the long spelling of a local path, so the network rule leaves
    it to the ACL walk, which keeps a private directory. [148]: on Windows PowerShell 5.1 too, whose
    Join-Path finds no drive in that spelling: the walk judges it as ``C:\\...``."""
    entry = "\\\\?\\" + str(_private_dir(tmp_path / "long-bin"))
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=[entry, *uv_dirs])
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"pwshpy: leaving {entry} off uv's PATH: " not in result.stderr, result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_judges_an_extended_length_path_by_its_acl(tmp_path: Path) -> None:
    """[148] negative arm: ``\\\\?\\C:\\...`` naming a directory Users may modify is still left off, for its
    ACL (the reason names the Users grant), on pwsh 7 and Windows PowerShell 5.1 alike."""
    entry = "\\\\?\\" + str(_user_writable_dir(tmp_path / "long-open-bin"))
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=[entry, *uv_dirs])
    assert result.returncode == 0, result.stdout + result.stderr
    leaving = f"pwshpy: leaving {entry} off uv's PATH: "
    refusal = next(line for line in result.stderr.splitlines() if line.startswith(leaving))
    assert f" lets {_SID_USERS[1:]} change it " in refusal, refusal


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("reached", ["unc", "link"])
def test_an_elevated_run_skips_a_uv_on_a_network_path(tmp_path: Path, reached: str) -> None:
    """[146]: a uv found on a share, directly or through a local link, is skipped with the network reason,
    and the trusted local uv later on PATH runs. Its directory is private, so spelled locally it would
    pass (see test_an_elevated_run_accepts_a_uv_only_the_running_account_can_modify)."""
    shared_uv = _copy_uv(_private_dir(tmp_path / "shared-bin"))
    share = _admin_share(shared_uv.parent)
    trusted = _trusted_uv(tmp_path)
    assert trusted is not None
    entry = share if reached == "unc" else str(_network_link(tmp_path, share))
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[entry, trusted.parent])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), trusted), result.stdout + result.stderr
    reason = _NETWORK_PATH if reached == "unc" else f"the link {entry} points to {share}: {_NETWORK_PATH}"
    assert reason in _skip_line(result, Path(entry) / shared_uv.name), result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_refuses_a_pinned_uv_on_a_network_path(tmp_path: Path) -> None:
    """[146]: a -PwshPyUv pin on a share is refused like any untrusted pin (exit 127), naming the reason."""
    shared_uv = _copy_uv(_private_dir(tmp_path / "shared-bin"))
    pinned = _admin_share(shared_uv.parent) + "\\" + shared_uv.name
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyUv", pinned, path_first=[])
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_PIN_REFUSED} -PwshPyUv: {pinned}: {_NETWORK_PATH}." in result.stderr, result.stderr
    assert _reported_uv(result) is None, result.stdout


#: What an elevated run says in place of a remedy when a path below its machine folder fails the network
#: rule for being on a share itself (the rule's reason alone, not a link's): neither the ACL change nor a
#: fresh directory makes it local.
_NETWORK_REMEDY = (
    "pwshpy's machine folder (<Program Files>\\Common Files\\pwshpy) is on a network share;"
    " an elevated run cannot use it"
)
#: The usual remedy a refused managed-Python path names on Windows, for every reason but the bare network one.
_WINDOWS_PYTHON_REMEDY = (
    "take every other account's write access off the path named above (only SYSTEM and Administrators may"
    " change it), or remove uv's managed-Python directory in pwshpy's machine folder and run again elevated,"
    " which installs the Python there again (with UV_PYTHON_DOWNLOADS set to never or manual, install it"
    " yourself: uv python install with UV_PYTHON_INSTALL_DIR set to that directory)"
)


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_names_a_network_machine_folder_when_it_refuses_the_temporary_directory(
    tmp_path: Path,
) -> None:
    """[146]: with the machine folder on a share, the temporary directory in it, the first thing a run
    makes there, fails the network rule, and the run exits 127 saying the machine folder is on a network
    share instead of the usual remedy, which would meet the same share on the next run. The folder is a
    private one reached through this host's own administrative share, so only the network rule refuses it."""
    remote = Path(_admin_share(_private_dir(tmp_path / "remote")))
    entry = tmp_path / "git_global.py"
    entry.write_text(_ENTRY_REPORTING_GIT_GLOBAL)
    runner = _elevation_stand_in(
        Path(pack_script(entry).output_path), tmp_path / "git_stand_in.ps1", elevated="$true", data_scratch=remote
    )
    # The run drops the variable and names the directory itself; set, it keeps _run_with_path from
    # linking a managed Python the run never reaches.
    unused = {"UV_PYTHON_INSTALL_DIR": str(tmp_path / "unused")}
    result = _run_with_path(tmp_path, runner, path_first=[_UvLocation.directory], env=unused, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 127, result.stdout + result.stderr
    refused = default_uv_cache_dir(remote).parent.parent / "pwshpy-tmp"
    refusal = (
        f"{_TEMP_REFUSED}{refused}: {_NETWORK_PATH} (an elevated run lets uv and git keep temporary files only in"
        f" a directory no other account can modify): {_NETWORK_REMEDY}"
    )
    assert refusal in result.stderr, result.stderr
    assert "run again elevated" not in result.stderr, result.stderr
    assert _reported_git_global(result) is None, result.stdout


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_keeps_the_usual_remedy_for_a_managed_python_directory_linked_to_a_share(
    tmp_path: Path,
) -> None:
    """[146]: uv's managed-Python directory below a local machine folder that is a link to a share is
    refused for the link's target, and the run exits 127 naming the usual remedy, not the network one:
    the machine folder itself is local, and removing the link works. The reason line
    names the link and where it points. A machine folder on a share itself stops at the temporary
    directory first and gets the network remedy (see
    test_an_elevated_run_names_a_network_machine_folder_when_it_refuses_the_temporary_directory); the link
    and the share's directory are private, so only the network rule refuses them."""
    share = _admin_share(_private_dir(tmp_path / "remote-python"))
    runner, head = _python_runner(tmp_path, elevated="$true")
    environment = interpreter_probe_env(tmp_path, managed=Path(share))
    install = environment["UV_PYTHON_INSTALL_DIR"]
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 127, result.stdout + result.stderr
    refusal = (
        f"{_PYTHON_DIR_REFUSED} {install}: the link {install} points to {share}: {_NETWORK_PATH} (an elevated"
        f" run lets uv search only a directory no other account can modify, nor anything below it):"
        f" {_WINDOWS_PYTHON_REMEDY}"
    )
    assert refusal in result.stderr, result.stderr
    assert _NETWORK_REMEDY not in result.stderr, result.stderr
    assert _reported_python(result) is None, result.stdout


#: Loads the runner's functions alone and prints, for each directory, why the managed-Python check
#: refuses it and the remedy an elevated run names for that reason; then the remedy for a device path
#: and for a link to a share, in the form the walk gives it (the e2e run with a managed-Python
#: directory linked to a share pins that form from the real walk).
_PYTHON_DIR_PROBE = r"""
param([string] $Artefact, [Parameter(ValueFromRemainingArguments = $true)] [string[]] $Directories)
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$null, [ref]$null)
$language = 'System.Management.Automation.Language'
$functions = $ast.FindAll({ param($n) $n -is ("$language.FunctionDefinitionAst" -as [type]) }, $false)
foreach ($definition in $functions) { . ([ScriptBlock]::Create($definition.Extent.Text)) }
$PwshPyOnWindows = $true
foreach ($directory in $Directories) {
    $why = Get-PwshPyPythonDirDistrust -Path $directory
    Write-Output ($directory + "`t" + $why + "`t" + (Get-PwshPyPythonRemedy -Why $why))
}
$device = Get-PwshPyNetworkDistrust -Path '\\.\pipe\uv'
Write-Output ("device`t" + $device + "`t" + (Get-PwshPyPythonRemedy -Why $device))
$share = '\\server\share\python'
$link = "the link C:\data\uv\python points to ${share}: " + (Get-PwshPyNetworkDistrust -Path $share)
Write-Output ("link`t" + $link + "`t" + (Get-PwshPyPythonRemedy -Why $link))
"""


@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_a_managed_python_directory_climbing_to_a_share_root_is_refused_with_the_network_remedy(
    tmp_path: Path,
) -> None:
    """[146]: a managed-Python directory that does not exist yet is judged by the nearest directory that
    does; on a share with nothing below its root that is the share root, judged without the walk, so the
    network rule is asked there itself, and the remedy says the machine folder is on a network share. A
    whole run cannot reach this branch: the machine folder holding the managed Pythons also holds the git
    configuration file, judged first (see
    test_an_elevated_run_names_a_network_machine_folder_when_it_refuses_the_git_configuration_file), so the
    runner's own functions are asked here. The controls keep the usual remedy: another refusal (a device
    path), and a link to a share, whose reason names the link and where it points, and which removing
    the link cures. Read only: nothing below the share root exists, and nothing is created."""
    assert _PWSH is not None
    probe = tmp_path / "python_dir.ps1"
    probe.write_text(_PYTHON_DIR_PROBE, encoding="utf-8")
    artefact = pack_script(_project(tmp_path)).output_path
    missing = f"\\\\localhost\\c$\\pwshpy-146-missing-{uuid.uuid4().hex}\\uv\\python"
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(probe), str(artefact), missing],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    verdicts = {name: (why, remedy) for name, why, remedy in (line.split("\t") for line in result.stdout.splitlines())}
    assert verdicts[missing] == (_NETWORK_PATH, _NETWORK_REMEDY), verdicts
    assert verdicts["device"] == (_DEVICE_PATH, _WINDOWS_PYTHON_REMEDY), verdicts
    link_reason = f"the link C:\\data\\uv\\python points to \\\\server\\share\\python: {_NETWORK_PATH}"
    assert verdicts["link"] == (link_reason, _WINDOWS_PYTHON_REMEDY), verdicts


#: The runner's download of uv's installer, the one line a test of the installation replaces.
_UV_INSTALLER_DOWNLOAD = (
    "$null = Invoke-RestMethod -Uri 'https://astral.sh/uv/install.ps1' -UseBasicParsing -OutFile $installer"
    " -TimeoutSec $TimeoutSec"
)


@pytest.mark.parametrize("quote", PS_SINGLE_QUOTES, ids=lambda quote: f"U+{ord(quote):04X}")
def test_a_powershell_literal_keeps_every_single_quote_character(tmp_path: Path, quote: str) -> None:
    """PowerShell ends a single-quoted literal at U+2018-U+201B as well as at the ASCII apostrophe."""
    assert _PWSH is not None
    value = f"a{quote}b{quote}{quote}c"
    out = tmp_path / "out.txt"
    script = f"[IO.File]::WriteAllText({ps_literal(out)}, {ps_literal(value)}, [Text.UTF8Encoding]::new($false))"
    result = subprocess.run(  # noqa: S603 - fixed argv built from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert out.read_text(encoding="utf-8") == value


def _with_local_uv_installer(runner: Path, installer: Path) -> None:
    """``runner`` with the installer download replaced by a copy of ``installer``; one counted
    substitution, so the installer step that runs it and the PATH handling after it are the shipped code."""
    text = runner.read_text(encoding="utf-8")
    assert text.count(_UV_INSTALLER_DOWNLOAD) == 1
    runner.write_text(
        text.replace(_UV_INSTALLER_DOWNLOAD, f"Copy-Item -LiteralPath {ps_literal(installer)} -Destination $installer"),
        encoding="utf-8",
    )


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="the Windows branch of the uv installation")
def test_an_elevated_windows_run_keeps_the_installed_uvs_directory_on_path(tmp_path: Path) -> None:
    """[107]: after the runner installs uv, an elevated Windows run keeps the directory it installed
    into on the PATH it rebuilds for uv and hands the script, and never names it as left off uv's PATH.

    Both are built from the caller's PATH, so a directory joined only to the runner's own PATH is lost
    to them. A local installer stands in for astral.sh's: it copies this host's uv where UV_INSTALL_DIR
    says; nothing finds a uv before it runs.

    The installer also records its host's own argv: the runner must start it with
    ``-ExecutionPolicy Bypass`` ahead of ``-File``. This module's process-scoped Bypass
    (``_process_scoped_execution_policy``) reaches the installer's host too, so the installer would
    run without the flag here, but not on a host whose policy refuses a downloaded script.
    """
    profile = _private_dir(tmp_path / "profile")
    installed = data_home(tmp_path) / "uv" / "bin"
    installer = tmp_path / "local-uv-install.ps1"
    host_argv = tmp_path / "installer-host-argv.json"
    record = (
        f"[IO.File]::WriteAllText({ps_literal(host_argv)},"
        " (ConvertTo-Json -Compress -InputObject @([Environment]::GetCommandLineArgs())))"
    )
    make_dir = "New-Item -ItemType Directory -Force -Path $env:UV_INSTALL_DIR | Out-Null"
    copy_uv = f"Copy-Item -LiteralPath {ps_literal(_UvLocation.directory / 'uv.exe')} -Destination $env:UV_INSTALL_DIR"
    # With a BOM, so Windows PowerShell 5.1 and pwsh 7 both read a non-ASCII path in it as UTF-8.
    installer.write_text(f"{record}\n{make_dir}\n{copy_uv}\n", encoding="utf-8-sig")
    runner, _ = _path_runner(tmp_path, elevated="$true")
    _with_local_uv_installer(runner, installer)
    nowhere = tmp_path / "no-uv-here"
    nowhere.mkdir()
    system = Path(os.environ["SYSTEMROOT"]) / "System32"
    result = _run_with_path(
        tmp_path,
        runner,
        "-PwshPyVerbose",
        path_first=[system],
        inherit_path=False,
        install_uv=True,
        env={"USERPROFILE": str(profile), "XDG_BIN_HOME": str(nowhere)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "uv was not found; installing it" in result.stdout, result.stdout + result.stderr
    assert (installed / "uv.exe").is_file(), result.stdout + result.stderr
    assert str(installed) in _reported_path(result).split(os.pathsep), result.stdout
    assert f"pwshpy: leaving {installed} off uv's PATH" not in result.stderr, result.stderr
    argv = [str(item) for item in cast("list[object]", json.loads(host_argv.read_text(encoding="utf-8-sig")))]
    assert "-File" in argv, argv
    policy_at = [index for index, item in enumerate(argv) if item == "-ExecutionPolicy"]
    assert policy_at, argv
    assert policy_at[0] < argv.index("-File"), argv
    assert argv[policy_at[0] + 1] == "Bypass", argv


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.skipif(
    RUNNING_AS_ROOT, reason="as root the real id answers 0, so a planted id answering 0 changes nothing to observe"
)
def test_the_posix_root_probe_never_asks_a_planted_id(tmp_path: Path) -> None:
    """The .ps1's euid comes from an id at a fixed path: a planted id answering 1000 would switch the rule off."""
    marker = tmp_path / "ran.txt"
    fake = tmp_path / "fake-bin"
    fake.mkdir()
    _marker_double(fake, "id", marker, "echo 0")
    entry = tmp_path / "which_uv.py"
    entry.write_text(_ENTRY_REPORTING_UV)
    manifest = pack_script(entry)
    result = _run_with_path(
        tmp_path, Path(manifest.output_path), path_first=[fake, Path(_UV or "uv").parent], real_probe=True
    )
    assert not marker.exists(), "the runner asked the planted id"
    assert result.returncode == 0, result.stdout + result.stderr


def _own_posix_tree(tmp_path: Path, *, ancestor_mode: int) -> Path:
    ancestor = tmp_path / "anc"
    ancestor.mkdir()
    leaf = ancestor / "bin"
    leaf.mkdir()
    uv = _uv_stand_in(leaf)
    leaf.chmod(0o755)
    ancestor.chmod(ancestor_mode)
    return uv


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize(
    ("ancestor_mode", "refused"),
    [
        pytest.param(0o777, "is writable by every account and not sticky", id="other-write"),
        pytest.param(0o775, "is writable by group", id="group-write"),
        pytest.param(0o1777, "", id="sticky"),
        pytest.param(0o755, "", id="locked"),
    ],
)
def test_an_elevated_posix_run_judges_every_ancestor(tmp_path: Path, ancestor_mode: int, refused: str) -> None:
    """A locked leaf under a writable, non-sticky ancestor is refused; locked or sticky ancestors pass."""
    uv = _own_posix_tree(tmp_path, ancestor_mode=ancestor_mode)
    runner = _trust_runner(tmp_path, elevated="$true", trust_my_uid=True)
    result = _run_with_path(tmp_path, runner, path_first=[uv.parent])
    if refused:
        assert f"its ancestor {uv.parent.parent} {refused}" in _skip_line(result, uv), result.stderr
        assert not _same(_reported_uv(result), uv), result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert _same(_reported_uv(result), uv), result.stdout + result.stderr
        assert not _skip_line(result, uv), result.stderr


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.skipif(
    not (Path("/bin").is_symlink() and Path("/usr/bin/python3").exists()),
    reason="needs a merged-/usr host (/bin -> usr/bin) with /usr/bin/python3",
)
def test_an_elevated_posix_pin_through_merged_usr_is_accepted(tmp_path: Path) -> None:
    """/bin/python3 resolves through /bin -> usr/bin and python3's own link and is accepted, then run.

    This test's own managed-Python directory is not root's, so its check is taken as passed.
    """
    runner = _trust_runner(tmp_path, elevated="$true")
    runner.write_text(without_python_dir_check(runner.read_text(encoding="utf-8"), powershell=True), encoding="utf-8")
    result = _run_with_path(tmp_path, runner, "-PwshPyUv", "/bin/python3", path_first=[])
    assert _PIN_REFUSED not in result.stderr, result.stderr
    assert result.returncode == 2, result.stdout + result.stderr
    assert "can't open file" in result.stderr, result.stderr


# --- round 3: the POSIX euid probe fails closed; PATH entries are literal --------------------------

#: The .ps1's fixed id locations (one counted substitution simulates a system with id at none).
_FIXED_IDS = (
    "@('/usr/bin/id', '/bin/id', '/usr/sbin/id', '/sbin/id', "
    "'/run/current-system/sw/bin/id', '/run/current-system/profile/bin/id')"
)


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("probe", ["planted-id-on-path", "id-answers-garbage"])
def test_an_unanswered_posix_euid_probe_applies_the_root_rule(tmp_path: Path, probe: str) -> None:
    """With no fixed-path id answering a decimal uid the .ps1 treats the run as root, never asks PATH.

    A planted id answering 1000 would switch the rule off; treated as root, the planted uv first on
    PATH is skipped and the planted id never runs.
    """
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    marker = tmp_path / "ran.txt"
    _marker_double(planted.parent, "id", marker, "echo 1000")
    fixed = tmp_path / "fixed"
    fixed.mkdir()
    if probe == "id-answers-garbage":
        _marker_double(fixed, "id0", tmp_path / "garbage.txt", "echo not-a-uid")
    entry = tmp_path / "which_uv.py"
    entry.write_text(_ENTRY_REPORTING_UV)
    runner = Path(pack_script(entry).output_path)
    text = runner.read_text(encoding="utf-8")
    assert text.count(_FIXED_IDS) == 1
    replacement = "@(" + ", ".join(ps_literal(fixed / f"id{n}") for n in range(6)) + ")"
    # Treated as root, the run would first refuse its cache below this test's own directory ([98]).
    runner.write_text(_trusting_the_cache(text.replace(_FIXED_IDS, replacement)), encoding="utf-8")
    result = _run_with_path(tmp_path, runner, path_first=[planted.parent], real_probe=True)
    assert not marker.exists(), "the runner asked an id on PATH"
    assert not _same(_reported_uv(result), planted), result.stdout + result.stderr
    assert "is writable by every account" in _skip_line(result, planted), result.stderr


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
def test_an_elevated_posix_run_takes_path_entries_literally(tmp_path: Path) -> None:
    """A PATH entry holding '[', '*' or '?' names that directory, not a wildcard pattern."""
    base = tmp_path / "br[a]ck*ts?"
    base.mkdir()
    base.chmod(0o755)  # not the umask's mode: a group-writable ancestor is refused, as it should be
    uv = _own_posix_tree(base, ancestor_mode=0o755)
    # A pattern-looking entry that names no directory, beside one the pattern would match.
    decoy = tmp_path / "decoyX"
    decoy.mkdir()
    _uv_stand_in(decoy)
    pattern = tmp_path / "decoy?"
    runner = _trust_runner(tmp_path, elevated="$true", trust_my_uid=True)
    result = _run_with_path(tmp_path, runner, path_first=[pattern, uv.parent])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _same(_reported_uv(result), uv), result.stdout + result.stderr
    # decoy? does not exist, so it is no uv candidate at all - not one read as matching decoyX. uv's
    # PATH filter ([107]) may name it, as the literal directory it cannot inspect, never decoyX.
    assert str(pattern / "uv") not in result.stderr, result.stderr
    assert str(decoy) not in result.stderr, result.stderr


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
def test_an_elevated_posix_listing_is_never_globbed(tmp_path: Path) -> None:
    """pwsh on POSIX globs an unquoted argument to a native command, even a variable's value.

    An ancestor literally named ``d?r`` (world-writable) beside a locked ``d0r`` that the pattern
    also matches and that sorts first: listing the pattern would judge ``d0r`` and accept the uv.
    """
    sibling = tmp_path / "d0r"
    sibling.mkdir()
    sibling.chmod(0o755)
    literal = tmp_path / "d?r"
    literal.mkdir()
    leaf = literal / "bin"
    leaf.mkdir()
    uv = _uv_stand_in(leaf)
    leaf.chmod(0o755)
    literal.chmod(0o777)
    runner = _trust_runner(tmp_path, elevated="$true", trust_my_uid=True)
    result = _run_with_path(tmp_path, runner, path_first=[leaf])
    assert f"its ancestor {literal} is writable by every account and not sticky" in _skip_line(result, uv), (
        result.stderr
    )
    assert not _same(_reported_uv(result), uv), result.stdout + result.stderr


#: The PATH an elevated POSIX run gives its own helpers (user decision): system directories only.
_ROOT_HELPER_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/run/current-system/sw/bin:/run/current-system/profile/bin"


def test_the_posix_root_helper_path_is_system_dirs_only(tmp_path: Path) -> None:
    """The .ps1's fixed helper PATH is exactly the decided list, the same as the .sh runner's."""
    text = Path(pack_script(_project(tmp_path)).output_path).read_text(encoding="utf-8")
    assert text.count(f"$PwshPyFixedPath = '{_ROOT_HELPER_PATH}'") == 1
    assert "/usr/local/" not in text.split("$PwshPyFixedPath = ", 1)[1].splitlines()[0]


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
def test_an_elevated_posix_run_never_uses_ls_from_usr_local_bin(tmp_path: Path) -> None:
    """An ls in /usr/local/bin is not root's helper. A temp dir first on PATH stands in for it."""
    usr_local_bin = tmp_path / "usr-local-bin"
    usr_local_bin.mkdir()
    marker = tmp_path / "ran.txt"
    _marker_double(usr_local_bin, "ls", marker, "echo 'drwxr-xr-x 2 0 0 4096 Jan  1 00:00 x'")
    planted = _uv_stand_in(_user_writable_dir(tmp_path / "planted-bin"))
    runner = _trust_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, path_first=[usr_local_bin, planted.parent])
    assert not marker.exists(), "the ls from the /usr/local/bin stand-in ran"
    assert "is writable by every account" in _skip_line(result, planted), result.stderr


# --- [90] native-call arguments reach the program literally on POSIX pwsh ---------------------------
# pwsh on Linux and macOS globs and tilde-expands every argument to a native program that is not a
# quoted literal in the source - a variable, a splat and a subexpression alike - so '*.log' became the
# matching file names and a cache path holding '?' could name a sibling directory.

#: Files the globs in these tests would match, put in the runner's working directory.
_GLOB_BAIT = ("a.log", "b.log", "pkga")


def _recording_runner(
    tmp_path: Path,
    *,
    elevated: str,
    with_packages: Sequence[str] = (),
    real_data_home: bool = False,
    judge_cache: bool = False,
) -> tuple[Path, Path, Path]:
    """A runner whose uv is a recording double pinned with -PwshPyUv (POSIX), in a tree counted as root's.

    Returns the runner, the double, and the file it records into. ``real_data_home`` and ``judge_cache``
    as for :func:`_elevation_stand_in`.
    """
    entry = tmp_path / "app.py"
    entry.write_text("print('never run: uv is a recording double')\n")
    runner = _elevation_stand_in(
        Path(pack_script(entry, options=PackOptions(with_packages=list(with_packages))).output_path),
        tmp_path / "recording_stand_in.ps1",
        elevated=elevated,
        trust_my_uid=True,
        real_data_home=real_data_home,
        judge_cache=judge_cache,
    )
    leaf = tmp_path / "rec" / "bin"
    leaf.mkdir(parents=True)
    record = tmp_path / "argv.txt"
    uv = write_recording_uv(leaf, record)
    leaf.chmod(0o755)
    (tmp_path / "rec").chmod(0o755)
    return runner, uv, record


def _glob_bait(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name in _GLOB_BAIT:
        (directory / name).write_text("bait\n", encoding="utf-8")
    return directory


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")
def test_the_sudo_relaunch_forwards_wildcards_and_tildes_literally(tmp_path: Path) -> None:
    """[90]: '*', '*.log' and '~' reach the packed script as typed through the -PwshPyElevate relaunch."""
    manifest = pack_script(_project(tmp_path))
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    write_fake_sudo(bin_dir, grant=True)
    arguments = ["*", "*.log", "~", "~/x", "[ab].log"]
    # The double runs the relaunch as this account, which root's own home ([220]) shuts out: uv, looking
    # for managed Pythons below that home's XDG_DATA_HOME, stops on the unreadable directory (a real
    # relaunch runs as root, which can read it). An empty directory of the test's own keeps uv on the
    # PATH's Python.
    result = _run_with_path(
        tmp_path,
        Path(manifest.output_path),
        "-PwshPyElevate",
        *arguments,
        path_first=[bin_dir, _UvLocation.directory],
        env=managed_python_env(tmp_path, managed=None),
        cwd=_glob_bait(tmp_path / "work"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"argv:{arguments!r}" in result.stdout, result.stdout


@pytest.mark.os_posix
@_POSIX_ONLY
def test_a_cache_path_with_wildcards_runs_the_verified_entry(tmp_path: Path) -> None:
    """[90]: the verified entry under a cache root named 'c?che' runs, not a sibling the pattern matches.

    The decoys are full copies of the extracted tree whose shim prints 'decoy'; '!' and '#' sort
    before '?' under both ordinal and culture-aware ordering, so a globbed target would pick one.
    """
    entry = _project(tmp_path, exit_code=0)
    runner = Path(pack_script(entry).output_path)
    cache = tmp_path / "c?che"
    environment = {"PWSHPY_PACK_CACHE": str(cache)}
    assert _run(runner, env=environment).returncode == 0
    (extracted,) = [path for path in cache.iterdir() if path.is_dir()]
    for decoy_root in (tmp_path / "c!che", tmp_path / "c#che"):
        decoy = decoy_root / extracted.name
        shutil.copytree(extracted, decoy)
        (decoy / "__pwshpy_pack_main__.py").write_text("print('decoy')\n", encoding="utf-8")
    result = _run(runner, env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "greeting:hello from the submodule" in result.stdout, result.stdout
    assert "decoy" not in result.stdout, result.stdout


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
def test_the_uv_arguments_and_target_reach_uv_literally(tmp_path: Path) -> None:
    """[90]: a --with spec with brackets and a target under a '?' cache reach uv unglobbed."""
    runner, uv, record = _recording_runner(tmp_path, elevated="$false", with_packages=["pkg[ab]"])
    cache = tmp_path / "c?che"
    # A decoy target the pattern also matches, sorting before the literal one.
    sha = re.search(r"\$PwshPySha = '([0-9a-f]{64})'", runner.read_text(encoding="utf-8"))
    assert sha is not None
    decoy = tmp_path / "c!che" / sha.group(1)[:16]
    decoy.mkdir(parents=True)
    (decoy / "__pwshpy_pack_main__.py").write_text("print('decoy')\n", encoding="utf-8")
    result = _run_with_path(
        tmp_path,
        runner,
        "-PwshPyUv",
        str(uv),
        path_first=[],
        env={"PWSHPY_PACK_CACHE": str(cache)},
        cwd=_glob_bait(tmp_path / "work"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    argv = record.read_text(encoding="utf-8").splitlines()
    assert argv[2:4] == ["--with", "pkg[ab]"], argv
    assert argv[4].startswith(str(cache) + os.sep), argv
    assert argv[4].endswith("__pwshpy_pack_main__.py"), argv


# --- [89] an elevated run only runs a uv-managed Python --------------------------------------------
# uv picks the interpreter the packed script runs on, and uv EXECUTES every candidate it considers (it
# asks each for its version), so a python planted in a PATH directory another account can write would
# run with the elevated run's rights. Elevated, the runner passes --python-preference only-managed and
# moves uv's project discovery (.python-version, uv.toml) to a directory only administrators can write,
# and drops the variables that name an interpreter outright. Every run here has downloads off and a
# fresh uv cache, so nothing reaches the network and no remembered interpreter hides a planted one.

#: The packed script under test: prints the interpreter it runs on.
_ENTRY_REPORTING_PYTHON = """import sys

print("python:" + sys.executable)
"""
#: uv's refusal when `uv python find --system --python-preference only-managed` finds nothing, which an
#: elevated run passes on (measured with uv 0.13.0).
_NO_MANAGED_PYTHON = "No interpreter found in managed installations"
#: The line the runner prints for each interpreter variable an elevated run drops.
_VARIABLE_DROPPED = "pwshpy: ignoring {name}"


def _reported_python(result: subprocess.CompletedProcess[str]) -> Path | None:
    for line in result.stdout.splitlines():
        if line.startswith("python:") and line[7:]:
            return Path(line[7:].strip())
    return None


def _python_runner(
    tmp_path: Path,
    *,
    elevated: str,
    source: str = _ENTRY_REPORTING_PYTHON,
    with_packages: Sequence[str] = (),
    judge_uv_cache: bool = False,
) -> tuple[Path, list[Path]]:
    """A which-python runner with its elevation probe forced, plus the PATH head holding a uv it trusts.

    POSIX: a stand-in uv in a tree this test owns, counted as root's. Windows: the module's uv,
    which an elevated host already trusts. ``source`` replaces the packed script; ``judge_uv_cache`` as
    for :func:`_elevation_stand_in`.
    """
    entry = tmp_path / "which_python.py"
    entry.write_text(source)
    runner = _elevation_stand_in(
        Path(pack_script(entry, options=PackOptions(with_packages=list(with_packages))).output_path),
        tmp_path / "python_stand_in.ps1",
        elevated=elevated,
        trust_my_uid=True,
        judge_uv_cache=judge_uv_cache,
    )
    if sys.platform == "win32":
        return runner, [_UvLocation.directory]
    return runner, [_own_posix_tree(tmp_path, ancestor_mode=0o755).parent]


def _clean_cwd(tmp_path: Path) -> Path:
    """An empty working directory: uv queries a ``.venv`` in the cwd or above it (the suite's own,
    under the repository), which would answer before the PATH python these tests plant."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return work


def _needs_managed_python() -> Path:
    managed = _one_install(trusted_managed_python())
    if managed is None:
        pytest.skip("this host has no uv-managed Python (and the test must not download one)")
    return managed


@functools.lru_cache(maxsize=1)
def _one_install(managed: Path | None) -> Path | None:
    """On Windows, a managed-Python directory holding only the install uv picks from ``managed``.

    [114]: an elevated run walks every entry below the managed-Python directory before uv starts,
    about 2 to 3.5 s per install (docs/power-tools.md), and the host's own directory, which
    :func:`trusted_managed_python` answers on Windows, holds every install the developer has: five on
    the dev VM, paid by each elevated test. The run uses one, so a session copy holds just that one,
    its files hard links to the host's (read only; their ACLs are the host's, which the walk trusts)
    and its directories new below this account's temp directory. uv's own links to that install, the
    minor-version junctions beside it (cpython-3.12-... to cpython-3.12.13-...), are made again in the
    copy, spelled as uv spells them (an absolute target in the directory itself), so the walk meets
    every link kind it meets on the host ([R4]); the directories' ACLs are the temp directory's, which
    :func:`test_an_elevated_run_accepts_the_hosts_own_managed_python_directory_as_it_is` covers by
    walking the host's directory unmodified. Elsewhere ``managed`` already is such a copy (one
    install, made once per session) and is returned as it is.
    """
    if managed is None or sys.platform != "win32":
        return managed
    picked = _picked_install(managed)
    if picked is None:
        return managed
    root = Path(tempfile.mkdtemp(prefix="pwshpy-one-install-")) / "managed"
    atexit.register(shutil.rmtree, root.parent, ignore_errors=True)
    root.mkdir()
    shutil.copytree(picked, root / picked.name, symlinks=True, copy_function=_hard_link_or_copy)
    for name in _junctions_to(managed, picked):
        _junction(root / name, root / picked.name)
    return root


def _junctions_to(managed: Path, install: Path) -> list[str]:
    """The names of the entries of ``managed`` that are directory junctions to ``install``.

    A junction is no symlink to pathlib, but Path.readlink reads its target (as ``\\\\?\\C:\\...``).
    """
    wanted = os.path.normcase(str(install.resolve()))
    return [entry.name for entry in managed.iterdir() if not entry.is_symlink() and _junction_target(entry) == wanted]


def _junction_target(entry: Path) -> str | None:
    """The normcased, resolved target of the junction ``entry``, or None when it is no link."""
    try:
        target = str(entry.readlink())
    except OSError:
        return None
    return os.path.normcase(str(Path(target.removeprefix("\\\\?\\")).resolve()))


def _picked_install(managed: Path) -> Path | None:
    """The install below ``managed`` that uv picks for an elevated run (only-managed), or None.

    Asked with downloads off, in a cache of its own that is deleted again, as the doubles ask uv.
    """
    if _UV is None:
        return None
    with tempfile.TemporaryDirectory(prefix="pwshpy-uv-ask-", ignore_cleanup_errors=True) as cache:
        environment = {k: v for k, v in os.environ.items() if k not in INTERPRETER_VARIABLES}
        environment.update(
            {"UV_PYTHON_INSTALL_DIR": str(managed), "UV_PYTHON_DOWNLOADS": "never", "UV_CACHE_DIR": cache}
        )
        found = subprocess.run(  # noqa: S603 - fixed argv from a resolved uv
            [_UV, "python", "find", "--system", "--no-project", "--python-preference", "only-managed"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            env=environment,
            cwd=Path(_UV).parent,
        )
    if found.returncode != 0:
        return None
    root = managed.resolve()
    executable = Path(found.stdout.strip()).resolve()
    return next((parent for parent in executable.parents if parent.parent == root), None)


def _hard_link_or_copy(source: str, destination: str) -> str:
    """Hard-link ``source`` to ``destination`` (no second copy of an install), else copy it."""
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)
    return destination


@pytest.mark.local_only
@pytest.mark.parametrize(
    ("elevated", "planted_runs"),
    [pytest.param("$true", False, id="elevated"), pytest.param("$false", True, id="not-elevated-control")],
)
def test_an_elevated_run_never_executes_a_python_planted_first_on_path(
    tmp_path: Path, elevated: str, planted_runs: bool
) -> None:
    """[89]: with no managed Python, an elevated run refuses rather than run the PATH python.

    The control proves the arrangement: unelevated, uv runs the planted python (POSIX) or the
    system one (Windows, where no test can write a python.exe double).
    """
    runner, head = _python_runner(tmp_path, elevated=elevated)
    marker = tmp_path / "planted-ran.txt"
    if sys.platform != "win32":
        head = [*head, write_planted_python(tmp_path / "planted-bin", marker).parent]
    probe = interpreter_probe_env(tmp_path, managed=None)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    if planted_runs:
        assert result.returncode == 0, result.stdout + result.stderr
        reported = _reported_python(result)
        assert reported is not None, result.stdout
        assert Path(probe["UV_PYTHON_INSTALL_DIR"]) not in reported.parents, reported
        assert sys.platform == "win32" or marker.is_file(), "the control never ran the planted python"
        return
    assert not marker.exists(), "the elevated run executed the planted python: " + marker.read_text()
    assert _reported_python(result) is None, result.stdout
    assert _NO_MANAGED_PYTHON in result.stderr, result.stderr


@pytest.mark.local_only
def test_an_elevated_run_uses_an_installed_managed_python(tmp_path: Path) -> None:
    """[89]: the positive control - with a managed Python installed, the elevated run runs on it."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated="$true")
    marker = tmp_path / "planted-ran.txt"
    if sys.platform != "win32":
        head = [*head, write_planted_python(tmp_path / "planted-bin", marker).parent]
    result = _run_with_path(
        tmp_path,
        runner,
        path_first=head,
        env=interpreter_probe_env(tmp_path, managed=managed),
        cwd=_clean_cwd(tmp_path),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reported = _reported_python(result)
    assert reported is not None and managed.resolve() in reported.resolve().parents, result.stdout
    assert not marker.exists(), "the planted python ran"


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize(
    ("elevated", "planted_runs"),
    [pytest.param("$true", False, id="elevated"), pytest.param("$false", True, id="not-elevated-control")],
)
def test_an_elevated_run_ignores_a_python_version_file_above_the_cache(
    tmp_path: Path, elevated: str, planted_runs: bool
) -> None:
    """[89]: uv reads .python-version from the script's directory up, and a path there beats only-managed.

    The cache is the script's directory, so whoever can write a directory above it would otherwise
    choose the interpreter.
    """
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated)
    marker = tmp_path / "planted-ran.txt"
    planted = write_planted_python(tmp_path / "planted-bin", marker)
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / ".python-version").write_text(f"{planted}\n", encoding="utf-8")
    result = _run_with_path(
        tmp_path,
        runner,
        path_first=head,
        env=interpreter_probe_env(tmp_path, managed=managed),
        cwd=_clean_cwd(tmp_path),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is planted_runs, result.stdout + result.stderr


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("variable", ["UV_PYTHON", "VIRTUAL_ENV", "CONDA_PREFIX"])
@pytest.mark.parametrize(
    ("elevated", "planted_runs"),
    [pytest.param("$true", False, id="elevated"), pytest.param("$false", True, id="not-elevated-control")],
)
def test_an_elevated_run_drops_a_variable_that_names_an_interpreter(
    tmp_path: Path, variable: str, elevated: str, planted_runs: bool
) -> None:
    """[89]: UV_PYTHON naming a path, or an active virtual or conda environment, each beats only-managed.

    Elevated, the runner drops the variable (and says so); unelevated, it reaches uv untouched.
    """
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated)
    marker = tmp_path / "planted-ran.txt"
    if variable == "UV_PYTHON":
        value = str(write_planted_python(tmp_path / "planted-bin", marker))
    else:
        value = str(write_planted_environment(tmp_path / "planted-env", marker))
    probe = {**interpreter_probe_env(tmp_path, managed=managed), variable: value}
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is planted_runs, result.stdout + result.stderr
    assert (_VARIABLE_DROPPED.format(name=variable) in result.stderr) is not planted_runs, result.stderr


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated"])
def test_the_uv_command_line_carries_only_managed_exactly_when_elevated(tmp_path: Path, elevated: str) -> None:
    """[89]: the argv uv receives - only-managed and the root-owned project anchor when elevated, else neither."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    result = _run_with_path(tmp_path, runner, "-PwshPyUv", str(uv), path_first=[], cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    argv = record.read_text(encoding="utf-8").splitlines()
    python = str(uv.parent / "python")
    managed = [
        "--no-config",
        "--python-preference",
        "only-managed",
        "--no-env-file",
        "--python",
        python,
        "--project",
        "/",
        "--directory",
        "/",
    ]
    if elevated == "$true":
        assert argv[:12] == ["run", "--no-project", *managed], argv
        found = [line for line in Path(f"{record}.python").read_text(encoding="utf-8").splitlines() if ":" not in line]
        assert found == [
            "python",
            "find",
            "--system",
            "--python-preference",
            "only-managed",
            "--no-config",
            "--directory",
            "/",
        ], found
    else:
        assert argv[:2] == ["run", "--no-project"], argv
        assert "--python-preference" not in argv and "--project" not in argv, argv
        assert "--directory" not in argv, argv


def _recorded_variables(record: Path) -> dict[str, str]:
    """The ``env:NAME=value`` lines a recording uv double wrote, as a mapping."""
    lines = record.read_text(encoding="utf-8").splitlines()
    return dict(line[4:].split("=", 1) for line in lines if line.startswith("env:"))


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_drops_the_variables_that_steer_the_managed_python(tmp_path: Path, elevated: str) -> None:
    """[59]: another install dir, config file, mirror or download list never reaches an elevated uv.

    Elevated, each is dropped with a line naming it; the control shows each reaching uv unchanged.
    """
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    steering = {name: str(tmp_path / f"steer-{name.lower()}") for name in MANAGED_PYTHON_VARIABLES}
    result = _run_with_path(
        tmp_path, runner, "-PwshPyUv", str(uv), path_first=[], env=steering, cwd=_clean_cwd(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    for name, value in steering.items():
        dropped_line = _VARIABLE_DROPPED.format(name=name) in result.stderr
        if elevated == "$true":
            # The runner names its own install directory (the account's), never the caller's.
            assert recorded.get(name) != value and dropped_line, (name, recorded, result.stderr)
        else:
            assert recorded.get(name) == value and not dropped_line, (name, recorded, result.stderr)


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.xdist_group(REAL_ACCOUNT_CACHE_GROUP)
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_posix_run_takes_the_managed_python_dir_from_the_account(tmp_path: Path, elevated: str) -> None:
    """[93]: elevated, uv's managed-Python directory is the passwd home's whatever HOME and XDG_DATA_HOME
    say, and PYTHONHOME / PYTHONPATH are dropped with a line each; the control names no directory and
    passes both on. [X22 C1]: the cache directory likewise, whatever XDG_CACHE_HOME says."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated, real_data_home=True)
    library = {"PYTHONHOME": str(tmp_path / "planted-home"), "PYTHONPATH": str(tmp_path / "planted-path")}
    with removing_a_new_account_temp_dir():
        result = _run_with_path(
            tmp_path,
            runner,
            "-PwshPyUv",
            str(uv),
            path_first=[],
            env={
                **library,
                "XDG_DATA_HOME": str(tmp_path / "elsewhere"),
                "XDG_CACHE_HOME": str(tmp_path / "elsewhere"),
                "HOME": str(tmp_path / "elsewhere"),
            },
            cwd=_clean_cwd(tmp_path),
        )
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    if elevated == "$true":
        assert sys.platform != "win32"
        home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
        assert recorded.get("UV_PYTHON_INSTALL_DIR") == str(home / ".local" / "share" / "uv" / "python"), recorded
        # [X22 C1] the cache as well (the recording uv writes nothing there).
        assert recorded.get("UV_CACHE_DIR") == str(home / ".cache" / "uv"), recorded
    else:
        assert "UV_PYTHON_INSTALL_DIR" not in recorded, recorded
    for name, value in library.items():
        dropped_line = _VARIABLE_DROPPED.format(name=name) in result.stderr
        if elevated == "$true":
            assert name not in recorded and dropped_line, (name, recorded, result.stderr)
        else:
            assert recorded.get(name) == value and not dropped_line, (name, recorded, result.stderr)


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_lets_uv_take_its_default_package_sources_cache_and_no_env_file(
    tmp_path: Path, elevated: str
) -> None:
    """[X21 P2/P3], user decision "Drop them too": elevated, every variable naming a package index, a
    find-links location, an insecure host, a cache directory or an env file, and PYTHONUSERBASE, is
    dropped with a line each, before uv python find already; the user site-packages is off and uv run
    gets --no-env-file. The control passes each on unchanged and adds nothing."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    given = {name: str(tmp_path / f"given-{name.lower()}") for name in (*UV_SOURCE_VARIABLES, "PYTHONUSERBASE")}
    result = _run_with_path(tmp_path, runner, "-PwshPyUv", str(uv), path_first=[], env=given, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    argv = record.read_text(encoding="utf-8").splitlines()
    recorded = _recorded_variables(record)
    for name, value in given.items():
        dropped_line = _VARIABLE_DROPPED.format(name=name) in result.stderr
        if elevated == "$true":
            # Dropped; UV_CACHE_DIR is then named again, from the account ([X22 C1]), never the caller's.
            assert recorded.get(name) != value and dropped_line, (name, recorded, result.stderr)
        else:
            assert recorded.get(name) == value and not dropped_line, (name, recorded, result.stderr)
    if elevated == "$true":
        assert recorded.get("PYTHONNOUSERSITE") == "1" and "--no-env-file" in argv, (recorded, argv)
        found = _recorded_variables(Path(f"{record}.python"))
        assert all(found.get(name) != value for name, value in given.items()), found  # before uv python find
    else:
        assert "PYTHONNOUSERSITE" not in recorded and "--no-env-file" not in argv, (recorded, argv)


#: Loads the runner's functions alone and prints what Get-PwshPyElevatedDataHome and
#: Get-PwshPyElevatedCacheHome answer, with every variable naming a Program Files or a profile folder
#: pointed somewhere the test chose.
_DATA_HOME_PROBE = r"""
param([string] $Artefact, [string] $Planted)
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$null, [ref]$null)
$language = 'System.Management.Automation.Language'
$functions = $ast.FindAll({ param($n) $n -is ("$language.FunctionDefinitionAst" -as [type]) }, $false)
foreach ($definition in $functions) { . ([ScriptBlock]::Create($definition.Extent.Text)) }
$PwshPyOnWindows = $true
$variables = @('CommonProgramFiles', 'CommonProgramFiles(x86)', 'CommonProgramW6432', 'ProgramFiles',
    'ProgramFiles(x86)', 'ProgramW6432', 'ProgramData', 'APPDATA', 'LOCALAPPDATA')
foreach ($name in $variables) { Set-Item -LiteralPath "Env:$name" -Value $Planted }
Write-Output ('variable:' + $env:CommonProgramFiles)
Write-Output ('known:' + [Environment]::GetFolderPath([Environment+SpecialFolder]::CommonProgramFiles))
Write-Output ('data:' + (Get-PwshPyElevatedDataHome))
Write-Output ('cache:' + (Get-PwshPyElevatedCacheHome))
"""


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_the_windows_machine_folder_is_below_the_known_folder_not_a_variable(tmp_path: Path) -> None:
    """[93], [X22 C1]: an elevated run's data and cache home on Windows are one folder, ``pwshpy`` in the
    Common Files known folder.

    CommonProgramFiles and every other variable a caller could name a folder with are pointed at a directory
    of the test's own; the answer must be the known folder, which the probe also prints, and the control
    is that the two differ. Asking creates nothing.
    """
    assert _PWSH is not None
    manifest = pack_script(_project(tmp_path))
    probe = tmp_path / "data_home_probe.ps1"
    probe.write_text(_DATA_HOME_PROBE, encoding="utf-8")
    planted = tmp_path / "planted-program-files"
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(probe), str(manifest.output_path), str(planted)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = dict(line.split(":", 1) for line in result.stdout.splitlines())
    assert Path(lines["variable"]) == planted, lines
    assert lines["known"] and Path(lines["known"]) != planted, lines
    assert Path(lines["data"]) == Path(lines["known"]) / "pwshpy", lines
    assert lines["cache"] == lines["data"], lines
    assert not planted.exists()


#: A key with no value is not TOML, so a uv.toml holding it fails every uv call that reads it (exit 2, quoting
#: the line). A valid but unknown key is no use here: uv 0.13.15 only warns about one and exits 0.
_PLANTED_UV_KEY = "pwshpy-planted-key"


@pytest.mark.local_only
@pytest.mark.parametrize("scope", ["system", "user"])
@pytest.mark.parametrize(
    ("elevated", "config_read"),
    [pytest.param("$true", False, id="elevated"), pytest.param("$false", True, id="not-elevated-control")],
)
def test_an_elevated_run_reads_no_uv_configuration_file(
    tmp_path: Path, scope: str, elevated: str, config_read: bool
) -> None:
    """[A2] (user decision: ignore all uv config): a uv.toml can name a cache directory, an index or a
    Python download mirror, so an elevated run passes --no-config to every uv call. The planted config
    is not valid TOML, so reading it fails the run with no side effect; the control shows uv reads
    it. System scope: XDG_CONFIG_DIRS/uv (POSIX), or on Windows %SYSTEMDRIVE%\\ProgramData\\uv, which is
    where uv 0.13 looks (measured: PROGRAMDATA and ALLUSERSPROFILE change nothing). User scope:
    XDG_CONFIG_HOME/uv (POSIX), or APPDATA\\uv (Windows, which the probe environment already points at
    the test's data home).
    """
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated)
    probe = interpreter_probe_env(tmp_path, managed=managed)
    config_base = tmp_path / f"config-{scope}"
    if sys.platform != "win32":
        probe["XDG_CONFIG_DIRS" if scope == "system" else "XDG_CONFIG_HOME"] = str(config_base)
        config_root = config_base
    elif scope == "system":
        probe["SYSTEMDRIVE"] = str(config_base)
        config_root = config_base / "ProgramData"
    else:
        config_root = data_home(tmp_path)
    (config_root / "uv").mkdir(parents=True, exist_ok=True)
    (config_root / "uv" / "uv.toml").write_text(f"{_PLANTED_UV_KEY}\n", encoding="utf-8")
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    if config_read:
        assert result.returncode == 2 and _PLANTED_UV_KEY in result.stderr, result.stdout + result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert _PLANTED_UV_KEY not in result.stderr, result.stderr


# --- [57] an elevated run starts uv in a directory only administrators can write -------------------
# uv probes a .venv in its working directory and every directory above, and under only-managed it even
# RUNS the script on that venv's python (measured with uv 0.13.0), so an elevated run started from a
# directory another account can write would run that account's interpreter. Elevated, uv starts in
# the anchor (/ on POSIX, System32 on Windows) via --directory, and the generated shim moves the
# script back to the caller's directory before it runs.

#: The packed script under test: the interpreter and the working directory it runs with.
_ENTRY_REPORTING_CWD = """import os
import sys

print("python:" + sys.executable)
print("cwd:" + os.getcwd())
"""


def _reported_cwd(result: subprocess.CompletedProcess[str]) -> Path | None:
    for line in result.stdout.splitlines():
        if line.startswith("cwd:") and line[4:]:
            return Path(line[4:].strip())
    return None


def _planted_chain(tmp_path: Path, marker: Path) -> Path:
    """A working directory one level below a directory holding a planted ``.venv``."""
    project = tmp_path / "project"
    write_planted_venv(project / ".venv", marker)
    work = project / "work"
    work.mkdir()
    return work


@pytest.mark.local_only
@pytest.mark.parametrize(
    ("elevated", "planted_runs"),
    [pytest.param("$true", False, id="elevated"), pytest.param("$false", True, id="not-elevated-control")],
)
def test_an_elevated_run_never_executes_a_venv_above_the_working_directory(
    tmp_path: Path, elevated: str, planted_runs: bool
) -> None:
    """[57]: the planted .venv's python never starts elevated, and the script still sees the caller's cwd.

    The control shows the plant is reachable: not elevated, uv starts in the caller's directory and
    runs the planted interpreter.
    """
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated, source=_ENTRY_REPORTING_CWD)
    marker = tmp_path / "planted-venv-ran.txt"
    work = _planted_chain(tmp_path, marker)
    probe = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is planted_runs, result.stdout + result.stderr
    reported = _reported_cwd(result)
    assert reported is not None and reported.samefile(work), result.stdout


#: The runner's anchor function, which a test answers with a directory of its own.
_ANCHOR_FUNCTION = "function Get-PwshPyAnchorDirectory {"


def _with_anchor(runner: Path, anchor: Path) -> None:
    """Make ``runner`` start uv in ``anchor``: no test can plant a .venv above System32 or /."""
    text = runner.read_text(encoding="utf-8")
    assert text.count(_ANCHOR_FUNCTION) == 1
    literal = ps_literal(anchor)
    stand_in = f"{_ANCHOR_FUNCTION}\n    return {literal}\n}}\n\nfunction Get-PwshPyAnchorDirectoryOnHost {{"
    runner.write_text(text.replace(_ANCHOR_FUNCTION, stand_in), encoding="utf-8")


@pytest.mark.local_only
@pytest.mark.parametrize(
    ("elevated", "planted_runs"),
    [pytest.param("$true", False, id="elevated"), pytest.param("$false", True, id="not-elevated-control")],
)
def test_an_elevated_run_never_executes_a_venv_above_the_anchor(
    tmp_path: Path, elevated: str, planted_runs: bool
) -> None:
    """[A1]: uv probes a .venv in its working directory and EVERY directory above it, so a .venv above
    the anchor (C:\\.venv above System32, creatable by any authenticated user) would run elevated; an
    elevated run names the interpreter outright. The control, unelevated and started in the anchor
    itself, shows the plant is reachable.
    """
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated, source=_ENTRY_REPORTING_CWD)
    marker = tmp_path / "planted-venv-ran.txt"
    write_planted_venv(tmp_path / "anchor-parent" / ".venv", marker)
    anchor = tmp_path / "anchor-parent" / "anchor"
    anchor.mkdir()
    _with_anchor(runner, anchor)
    probe = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=anchor)
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is planted_runs, result.stdout + result.stderr
    reported = _reported_cwd(result)
    assert reported is not None and reported.samefile(anchor), result.stdout


#: The start of an elevated run's uv options; the control below removes --no-config from it.
_ELEVATED_RUN_OPTIONS = "return @('--no-config', '--python-preference'"


@pytest.mark.local_only
@pytest.mark.parametrize("no_config", [True, False], ids=["elevated", "elevated-without-no-config-control"])
def test_a_uv_toml_directory_above_the_anchor_changes_nothing(tmp_path: Path, no_config: bool) -> None:
    """[A2]: uv run --project reads a uv.toml from the project directory and every one above it unless
    --no-config, so a DIRECTORY named uv.toml there (any authenticated user can create C:\\uv.toml above
    System32) failed every elevated run; now it changes nothing. The control, the same elevated run with
    --no-config taken off its uv run, fails on it: the plant is reachable."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated="$true")
    (tmp_path / "anchor-parent" / "uv.toml").mkdir(parents=True)
    anchor = tmp_path / "anchor-parent" / "anchor"
    anchor.mkdir()
    _with_anchor(runner, anchor)
    if not no_config:
        text = runner.read_text(encoding="utf-8")
        assert text.count(_ELEVATED_RUN_OPTIONS) == 1
        runner.write_text(text.replace(_ELEVATED_RUN_OPTIONS, "return @('--python-preference'"), encoding="utf-8")
    probe = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=anchor)
    if not no_config:
        assert result.returncode == 2 and "uv.toml" in result.stderr, result.stdout + result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_python(result) is not None, result.stdout


#: The refusal of uv's managed-Python directory, and the remedy every refused managed-Python path names.
_PYTHON_DIR_REFUSED = "refusing uv's managed-Python directory"
_PYTHON_REMEDY = (
    "take every other account's write access off" if sys.platform == "win32" else "chown root, then chmod go-w"
)


def _open_to_other_accounts(directory: Path) -> None:
    """Let every account modify ``directory`` itself, nothing below it (no inheritance on Windows).

    The planted install's files are hard links to shared ones; an inherited grant would reach them.
    """
    if sys.platform == "win32":
        _icacls(directory, "/grant", f"{_SID_USERS}:(M)")
    else:
        directory.chmod(0o777)


def _planted_python_probe(tmp_path: Path, marker: Path) -> tuple[dict[str, str], Path]:
    """An elevated run's environment whose managed-Python directory holds a planted install."""
    planted = planted_managed_python(tmp_path / "planted-managed", marker)
    if planted is None:
        pytest.skip("this host has no uv-managed Python (and the test must not download one)")
    return interpreter_probe_env(tmp_path, managed=planted), planted


@pytest.mark.local_only
@pytest.mark.parametrize("refused", [True, False], ids=["untrusted-directory", "trusted-directory-control"])
def test_an_untrusted_managed_python_dir_is_refused_before_uv_runs_a_python_in_it(
    tmp_path: Path, refused: bool
) -> None:
    """[X21 P1]: `uv python find` EXECUTES every interpreter it considers in uv's managed-Python
    directory, so a .pth planted there ran elevated before the found path was judged. The directory
    is now judged before uv starts: when Users (Windows) or every account (POSIX) may modify it, the
    run exits 127 and the plant never runs. The control, the same elevated run with the directory
    left trusted, runs the plant (the installs below it:
    test_an_elevated_run_refuses_a_python_whose_install_another_account_can_modify)."""
    runner, head = _python_runner(tmp_path, elevated="$true")
    marker = tmp_path / "planted-pth-ran.txt"
    probe, planted = _planted_python_probe(tmp_path, marker)
    if refused:
        _open_to_other_accounts(planted)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    if refused:
        assert not marker.exists(), "uv ran a Python from the untrusted directory elevated: " + marker.read_text()
        assert result.returncode == 127, result.stdout + result.stderr
        assert _PYTHON_DIR_REFUSED in result.stderr and _PYTHON_REMEDY in result.stderr, result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file(), "the control never ran the planted .pth: " + result.stderr
    assert _reported_python(result) is not None, result.stdout


def _open_below(planted: Path, where: str) -> Path:
    """Let every account modify one entry below the planted managed-Python directory; its path.

    The install's files are hard links to shared ones (on Windows to the host's own managed Python),
    and a hard link shares its file's ACL and mode, so a file is replaced by a copy of its own first.
    """
    (install,) = [child for child in planted.iterdir() if child.is_dir()]
    (site_packages,) = [*install.glob("lib/python3*/site-packages"), *install.glob("Lib/site-packages")]
    target = {
        "install-dir": install,
        "site-packages-dir": site_packages,
        "planted-file": site_packages / "pwshpy_planted.pth",
    }[where]
    if target.is_file():
        text = target.read_bytes()
        target.unlink()
        target.write_bytes(text)
    if sys.platform == "win32":
        _icacls(target, "/grant", f"{_SID_USERS}:(M)")
    else:
        target.chmod(0o777 if target.is_dir() else 0o666)
    return target


@pytest.mark.local_only
@pytest.mark.parametrize(
    "where",
    ["install-dir", "site-packages-dir", "planted-file", "trusted-control", "uvs-lock-file-control"],
    ids=lambda where: where,
)
def test_an_elevated_run_refuses_a_python_whose_install_another_account_can_modify(tmp_path: Path, where: str) -> None:
    """[A1], [X22 W1]: an install inside a trusted managed-Python directory that Users (Windows) or every
    account (POSIX) may modify (the install, its site-packages, one file in it) is refused before uv runs
    any Python (exit 127, naming the entry and the remedy): `uv python find` runs every install it
    considers, so a .pth planted there ran elevated before the post-find check (measured on 1.6.0rc).
    The planted marker stays absent. The control, the same tree left trusted, runs the plant and the
    script; so does a tree holding a world-writable lock file where uv keeps its own (POSIX: uv creates
    it mode 0666 and only ever locks it)."""
    runner, head = _python_runner(tmp_path, elevated="$true")
    marker = tmp_path / "planted-pth-ran.txt"
    probe, planted = _planted_python_probe(tmp_path, marker)
    if where == "uvs-lock-file-control":
        (planted / ".lock").touch()
        if sys.platform != "win32":
            (planted / ".lock").chmod(0o666)
    target = None if where.endswith("-control") else _open_below(planted, where)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    if target is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file(), "the control never ran the planted .pth: " + result.stderr
        assert _reported_python(result) is not None, result.stdout
        return
    assert not marker.exists(), "uv ran a Python from the modifiable install elevated: " + marker.read_text()
    assert result.returncode == 127, result.stdout + result.stderr
    assert _PYTHON_DIR_REFUSED in result.stderr and _PYTHON_REMEDY in result.stderr, result.stderr
    assert target.name in result.stderr, result.stderr
    assert _reported_python(result) is None, result.stdout


@pytest.mark.local_only
def test_an_elevated_run_still_judges_the_found_python_after_the_directory_check(tmp_path: Path) -> None:
    """[A1]: the Python uv found passes the same check as uv itself, a second line of defence behind
    the directory check (which this test takes as passed, its subject being the later one): an install
    Users (Windows) or every account (POSIX) may modify refuses it (exit 127, the script never runs)
    and names the remedy."""
    runner, head = _python_runner(tmp_path, elevated="$true")
    runner.write_text(without_python_dir_check(runner.read_text(encoding="utf-8"), powershell=True), encoding="utf-8")
    probe, planted = _planted_python_probe(tmp_path, tmp_path / "planted-pth-ran.txt")
    _open_below(planted, "install-dir")
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 127, result.stdout + result.stderr
    assert "refusing the Python uv found at" in result.stderr and _PYTHON_REMEDY in result.stderr, result.stderr
    assert _PYTHON_DIR_REFUSED not in result.stderr, result.stderr
    assert _reported_python(result) is None, result.stdout


#: Where a link below the managed-Python directory points ([149]): out of the tree to a directory Users
#: may modify, out of it to a private one, to this host's own administrative share, and the control, a
#: sibling inside the tree. [R1]: out of it spelled rooted on the current drive (\Users\...), and through
#: the volume's GUID name (a file symlink, and a directory junction), which the runner read as relative.
_TREE_LINK_TARGETS = (
    "outside-open-file",
    "outside-private-file",
    "outside-directory",
    "share-file",
    "rooted-file",
    "volume-guid-file",
    "volume-guid-junction",
    "inside-control",
)


def _volume_guid_path(path: Path) -> str:
    """``path`` spelled through its volume's GUID name (``\\\\?\\Volume{...}\\rest``), as mountvol names it."""
    result = subprocess.run(  # noqa: S603 - fixed argv; mountvol is a system tool
        ["mountvol", path.drive + "\\", "/L"],  # noqa: S607 - resolved from System32
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    volume = result.stdout.strip()
    assert result.returncode == 0 and volume.startswith("\\\\?\\Volume{"), result.stdout + result.stderr
    return volume.rstrip("\\") + str(path)[len(path.drive) :]


def _link_out_of_tree(tmp_path: Path, planted: Path, where: str) -> Path:
    """Replace the planted .pth below ``planted`` by a link to a copy of it at ``where``; the link."""
    (site_packages,) = planted.glob("*/Lib/site-packages")
    plant = site_packages / "pwshpy_planted.pth"
    text = plant.read_bytes()
    plant.unlink()
    if where == "inside-control":
        (site_packages / "pwshpy_planted.real").write_bytes(text)
        plant.symlink_to("pwshpy_planted.real")
        return plant
    if where in ("outside-directory", "volume-guid-junction"):
        outside = _user_writable_dir(tmp_path / "outside-dir")
        (outside / "pwshpy_planted.pth").write_bytes(text)
        link = site_packages / "pwshpy_outside"
        if where == "volume-guid-junction":
            _junction(link, _volume_guid_path(outside))
        else:
            link.symlink_to(outside, target_is_directory=True)
        return link
    opened = where in ("outside-open-file", "rooted-file", "volume-guid-file")
    holder = _user_writable_dir(tmp_path / "outside") if opened else _private_dir(tmp_path / "outside")
    (holder / "pwshpy_planted.pth").write_bytes(text)
    reached = {
        "share-file": lambda: _admin_share(holder),
        "rooted-file": lambda: str(holder)[len(holder.drive) :],
        "volume-guid-file": lambda: _volume_guid_path(holder),
    }.get(where, lambda: str(holder))()
    plant.symlink_to(reached + "\\pwshpy_planted.pth")
    return plant


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("where", _TREE_LINK_TARGETS)
def test_an_elevated_run_refuses_a_link_below_the_managed_python_dir_leading_out_of_it(
    tmp_path: Path, where: str
) -> None:
    """[149]: a link below the managed-Python directory is judged as the link object it is, and was never
    followed, so a .pth there linking out of the tree (to a file another account may modify, or on a
    share) ran elevated. A link whose target leaves the tree, or is a network path, is now refused before
    uv runs any Python (exit 127, naming the link), whatever the target's ACL. The control, a link to a
    sibling inside the tree, runs the plant and the script."""
    runner, head = _python_runner(tmp_path, elevated="$true")
    marker = tmp_path / "planted-pth-ran.txt"
    probe, planted = _planted_python_probe(tmp_path, marker)
    link = _link_out_of_tree(tmp_path, planted, where)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    if where == "inside-control":
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file(), "the control never ran the planted .pth: " + result.stderr
        return
    assert not marker.exists(), "uv ran a Python through a link out of the tree elevated: " + marker.read_text()
    assert result.returncode == 127, result.stdout + result.stderr
    # The run reaches the tree through the data home's link to it, so the link is named by its place
    # below the tree.
    named = f"{os.sep}{link.relative_to(planted)} points to "
    assert _PYTHON_DIR_REFUSED in result.stderr and named in result.stderr, result.stderr
    if where == "share-file":
        assert _NETWORK_PATH in result.stderr, result.stderr


class _SyncRegistration(ctypes.Structure):
    """CF_SYNC_REGISTRATION, by which a program names itself the provider of a cloud folder."""

    _fields_ = (
        ("size", ctypes.c_uint32),
        ("name", ctypes.c_wchar_p),
        ("version", ctypes.c_wchar_p),
        ("identity", ctypes.c_void_p),
        ("identity_length", ctypes.c_uint32),
        ("file_identity", ctypes.c_void_p),
        ("file_identity_length", ctypes.c_uint32),
        ("provider", ctypes.c_ubyte * 16),
    )


@contextlib.contextmanager
def _cloud_folder(root: Path, *entries: Path) -> Generator[None, None, None]:
    """``entries`` below ``root`` made what OneDrive makes of a synced file or folder (a placeholder with
    its content on disk), through Windows' own Cloud Files API; or a skip where it is missing."""
    if sys.platform != "win32":
        pytest.skip("needs Windows' Cloud Files API")
    try:
        api = ctypes.WinDLL("cldapi")
    except OSError as exc:
        pytest.skip(f"no Cloud Files API: {exc}")
    registration = _SyncRegistration(name="pwshpy-test", version="1")
    registration.size = ctypes.sizeof(registration)
    registration.provider[0] = 1
    # CF_SYNC_POLICIES: full hydration, always-full population, the defaults for the rest.
    policies = (ctypes.c_uint32 * 6)(24, 2, 3, 0, 0, 0)
    registered = api.CfRegisterSyncRoot(
        ctypes.c_wchar_p(str(root)), ctypes.byref(registration), ctypes.byref(policies), 0
    )
    if registered != 0:
        pytest.skip(f"the Cloud Files API refuses {root}: 0x{registered & 0xFFFFFFFF:08x}")
    try:
        kernel = cast("Any", ctypes.WinDLL("kernel32", use_last_error=True))
        kernel.CreateFileW.restype = ctypes.c_void_p
        for entry in entries:
            handle = ctypes.c_void_p(
                kernel.CreateFileW(ctypes.c_wchar_p(str(entry)), 0x40000000, 7, None, 3, 0x02200000, None)
            )
            assert handle.value not in (None, ctypes.c_void_p(-1).value), ctypes.get_last_error()
            converted = api.CfConvertToPlaceholder(handle, b"id", 2, 1, None, None)
            kernel.CloseHandle(handle)
            assert converted == 0, f"{entry}: 0x{converted & 0xFFFFFFFF:08x}"
        yield
    finally:
        api.CfUnregisterSyncRoot(ctypes.c_wchar_p(str(root)))


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("opened", ["clean-control", "file", "folder", "file-in-folder"])
def test_an_elevated_run_judges_a_synced_entry_below_the_managed_python_dir_as_what_it_is(
    tmp_path: Path, opened: str
) -> None:
    """A file or folder OneDrive keeps is a reparse point and no link. One another group may write, though
    not delete, is refused as any other is, and a folder is entered, so a file below it is judged too; each
    before uv runs any Python (exit 127, naming the entry). The control, the same synced entries only the
    account can change, runs the plant and the script."""
    runner, head = _python_runner(tmp_path, elevated="$true")
    marker = tmp_path / "planted-pth-ran.txt"
    probe, planted = _planted_python_probe(tmp_path, marker)
    (site_packages,) = planted.glob("*/Lib/site-packages")
    file, folder = site_packages / "pwshpy_planted.pth", site_packages / "pwshpy_synced"
    folder.mkdir()
    below = folder / "module.py"
    below.write_text("", encoding="utf-8")
    entry = {"file": file, "folder": folder, "file-in-folder": below}.get(opened)
    if entry is not None:
        # Write access to the data alone, no right that would delete or take over the entry itself.
        _icacls(entry, "/grant", f"*{_SID_ANOTHER_GROUP}:(WD,AD)")
    with _cloud_folder(planted, file, folder):
        result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    if entry is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file(), "the control never ran the planted .pth: " + result.stderr
        return
    assert not marker.exists(), "uv ran a Python another group may change elevated: " + marker.read_text()
    assert result.returncode == 127, result.stdout + result.stderr
    # Named by its place below the tree, which the run reaches through the data home's link to it.
    named = f"{os.sep}{entry.relative_to(planted)} lets {_SID_ANOTHER_GROUP} change it"
    assert _PYTHON_DIR_REFUSED in result.stderr and named in result.stderr, result.stderr


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
def test_an_elevated_posix_run_refuses_an_acl_below_the_managed_python_dir(tmp_path: Path) -> None:
    """[X22 W1]: an ACL on an entry below the managed-Python directory refuses it before uv runs any
    Python, as it refuses a uv; a read-only one too, so the '+' ls marks is what is read (a write ACL
    would show as the mask's group write)."""
    setfacl = shutil.which("setfacl")
    if setfacl is None:
        pytest.skip("setfacl is missing")
    runner, head = _python_runner(tmp_path, elevated="$true")
    marker = tmp_path / "planted-pth-ran.txt"
    probe, planted = _planted_python_probe(tmp_path, marker)
    (site_packages,) = planted.glob("*/lib/python3*/site-packages")
    done = subprocess.run([setfacl, "-m", "u:65534:r-x", str(site_packages)], capture_output=True, check=False)  # noqa: S603
    if done.returncode:
        pytest.skip("this filesystem has no POSIX ACLs")
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    assert not marker.exists(), "uv ran a Python below an ACL elevated: " + marker.read_text()
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{site_packages.relative_to(planted).as_posix()} carries an ACL" in result.stderr, result.stderr


#: The artefact's functions plus a Get-PwshPyListing that counts: every listing is one fork of pwsh.
_TREE_ACL_PROBE = r"""
param([string] $Artefact, [string] $Tree, [string] $Uid)
$ErrorActionPreference = 'Stop'
$tokens = $null
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Artefact, [ref]$tokens, [ref]$errors)
$definitions = $ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst]
}, $false) | ForEach-Object { $_.Extent.Text }
. ([ScriptBlock]::Create($definitions -join "`n`n"))
$PwshPyTrustedUids = @($Uid)
$PwshPyOnWindows = $false
$script:listings = 0
Rename-Item Function:\Get-PwshPyListing Get-PwshPyRealListing
function Get-PwshPyListing {
    param([string] $Path)
    $script:listings++
    return (Get-PwshPyRealListing -Path $Path)
}
ConvertTo-Json -Compress -InputObject ([ordered]@{
    why = (Get-PwshPyPosixTreeDistrust -Path $Tree); listings = $script:listings
})
"""


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
def test_naming_the_entry_that_carries_an_acl_does_not_list_the_tree_again(tmp_path: Path) -> None:
    """[370]: the refusal listed every entry once more to name the one: 2864 forks of pwsh, 43 s of system
    time alone and past the suite's 300 s limit under load. The batched listing already names it."""
    assert sys.platform != "win32"  # what @_POSIX_ONLY skips; pyright reads os.getuid below from this
    setfacl = shutil.which("setfacl")
    if setfacl is None:
        pytest.skip("setfacl is missing")
    assert _PWSH is not None
    tree = tmp_path / "tree"
    tree.mkdir(mode=0o755)
    for number in range(40):
        (tree / f"file{number}").write_text("x")
        (tree / f"file{number}").chmod(0o644)
    marked = tree / "a dir with spaces"
    marked.mkdir(mode=0o755)
    done = subprocess.run([setfacl, "-m", "u:65534:r-x", str(marked)], capture_output=True, check=False)  # noqa: S603
    if done.returncode:
        pytest.skip("this filesystem has no POSIX ACLs")
    manifest = pack_script(_project(tmp_path))
    probe = tmp_path / "probe.ps1"
    probe.write_text(_TREE_ACL_PROBE, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [
            _PWSH,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(probe),
            str(manifest.output_path),
            str(tree),
            str(os.getuid()),
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["why"] == f"{tree}/a dir with spaces carries an ACL", report
    assert report["listings"] <= 1, report


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.skipif(not RUNNING_AS_ROOT, reason="only root can give a symlink to another account (lchown)")
@pytest.mark.parametrize("foreign", [True, False], ids=["foreign-symlink", "roots-symlink-control"])
def test_an_elevated_posix_run_judges_a_symlink_below_the_managed_python_dir_by_its_owner(
    tmp_path: Path, foreign: bool
) -> None:
    """[X23 R1]: a symlink below the managed-Python directory owned by another account is refused
    before uv runs any Python (exit 127, naming the link and its owner): that account can repoint it.
    The control, the same link left root's, runs the plant and the script."""
    runner, head = _python_runner(tmp_path, elevated="$true")
    marker = tmp_path / "planted-pth-ran.txt"
    probe, planted = _planted_python_probe(tmp_path, marker)
    (site_packages,) = planted.glob("*/lib/python3*/site-packages")
    link = site_packages / "pwshpy_link"
    link.symlink_to("pwshpy_planted.pth")
    if foreign:
        owned_by_another_account(link)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=_clean_cwd(tmp_path))
    if not foreign:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file(), "the control never ran the planted .pth: " + result.stderr
        return
    assert not marker.exists(), "uv ran a Python below a foreign symlink elevated: " + marker.read_text()
    assert result.returncode == 127, result.stdout + result.stderr
    named = link.relative_to(planted).as_posix()
    assert f"{named} is owned by uid {OTHER_UID}, not root" in result.stderr, result.stderr


@pytest.mark.local_only
@pytest.mark.parametrize("kind", LIBRARY_PATH_PLANTS)
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_lets_no_library_path_from_the_callers_environment_reach_the_python(
    tmp_path: Path, kind: str, elevated: str
) -> None:
    """[X21 P2]: uv run loads the env file UV_ENV_FILE names despite --no-config (one holding
    PYTHONPATH put the caller's sitecustomize ahead of the standard library), and a script without a
    PEP 723 block runs on the interpreter itself with the user site-packages on (from PYTHONUSERBASE,
    or below APPDATA on Windows and HOME on POSIX, which some sudo setups keep). Elevated, none of them
    reaches the Python; the control runs each one."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated)
    marker = tmp_path / "planted-library-ran.txt"
    home = tmp_path / "home"
    environment = {**interpreter_probe_env(tmp_path, managed=managed)}
    if sys.platform != "win32":
        environment["HOME"] = str(home)
    environment.update(plant_library_path(tmp_path, kind, marker, home=home))
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is (elevated == "$false"), result.stdout + result.stderr
    assert _reported_python(result) is not None, result.stdout


@pytest.mark.local_only
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_caches_in_the_accounts_own_cache_never_the_callers(tmp_path: Path, elevated: str) -> None:
    """[X21 P3], [X22 C1]: elevated, UV_CACHE_DIR is dropped and uv's cache is named from the account
    (the machine folder on Windows, the passwd home on POSIX), never from LOCALAPPDATA,
    XDG_CACHE_HOME or HOME, with one line on stderr. In a test the account's cache home is answered
    inside tmp_path (with_account_cache_home), never the real user's ([93]). The control uses the
    caller's UV_CACHE_DIR, never creates the account's cache and prints no line."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated)
    caller_cache, caller_default = tmp_path / "caller-cache", tmp_path / "caller-default-cache"
    environment = {**interpreter_probe_env(tmp_path, managed=managed), "UV_CACHE_DIR": str(caller_cache)}
    environment.update({name: str(caller_default) for name in default_uv_cache_env(tmp_path)})
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert caller_cache.exists() is (elevated == "$false"), result.stderr
    assert not (caller_default / "uv").exists(), result.stderr
    account_cache = default_uv_cache_dir(tmp_path)
    assert account_cache.is_dir() is (elevated == "$true"), result.stderr
    assert (f"pwshpy: uv caches in {account_cache}:" in result.stderr) is (elevated == "$true"), result.stderr


def _open_uv_cache_layout(tmp_path: Path, where: str) -> Path:
    """Build the account cache home of an elevated stand-in with one directory others may modify.

    ``where``: ``private-control`` (nothing open), ``uv-cache`` (uv's cache directory itself, below a
    private account cache home), ``account-cache-home`` (the directory above it; uv's cache does not
    exist yet), ``bucket`` (a directory directly in a private uv cache, as uv's wheels-v5) or
    ``below-bucket-control`` (a directory one level below a private bucket, deeper than the check
    reaches). Windows: Users get Modify through an inheritable grant; POSIX: mode 0777, every other
    directory 0755 whatever the umask. Returns the directory that is open (the uv cache for the control).
    """
    account = tmp_path / "default-cache"
    uv_cache = default_uv_cache_dir(tmp_path)
    if where == "account-cache-home":
        return _user_writable_dir(account)
    _cache_root(account, others_can_modify=False)
    if sys.platform != "win32":
        account.chmod(0o755)
    if where == "private-control":
        return uv_cache
    uv_cache.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        uv_cache.parent.chmod(0o755)
    if where == "uv-cache":
        return _user_writable_dir(uv_cache)
    bucket = uv_cache / "wheels-v5"
    if where == "bucket":
        uv_cache.mkdir()
        if sys.platform != "win32":
            uv_cache.chmod(0o755)
        return _user_writable_dir(bucket)
    if sys.platform == "win32":
        # One other accounts can read is refused too, for that and before anything else about it.
        _admin_only_dir(uv_cache)
    bucket.mkdir(parents=True)
    if sys.platform != "win32":
        uv_cache.chmod(0o755)
        bucket.chmod(0o755)
    return _user_writable_dir(bucket / "pypi")


@pytest.mark.parametrize(
    "where", ["private-control", "uv-cache", "account-cache-home", "bucket", "below-bucket-control"]
)
def test_an_elevated_run_refuses_a_uv_cache_another_account_can_modify(tmp_path: Path, where: str) -> None:
    """[430]: an elevated run judges the uv cache it names (the account's own, [X22 C1]) before uv
    runs, the directory, every one above it and every entry directly in it (uv's buckets), as it judges
    a uv: uv runs the wheels and script environments it keeps there elevated. Open to another account
    (Users Modify on Windows, mode 0777 on POSIX), the run stops with 127 naming the directory and runs
    nothing. The private control passes the check and names the cache it uses, and so does a directory
    open deeper than the buckets: the check does not reach it (an account's cache holds hundreds of
    thousands of entries)."""
    runner, head = _python_runner(tmp_path, elevated="$true", judge_uv_cache=True)
    if sys.platform == "win32":
        # The temporary directory is in the same folder and judged before the uv cache.
        runner.write_text(_trusting_the_temporary_directory(runner.read_text(encoding="utf-8")), encoding="utf-8")
    opened = _open_uv_cache_layout(tmp_path, where)
    uv_cache = default_uv_cache_dir(tmp_path)
    environment = managed_python_env(tmp_path, managed=None)
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    refusal = f"pwshpy: refusing uv's cache directory {uv_cache}: "
    if where.endswith("-control"):
        # The deeper directory is still there and still open, and was simply not judged.
        assert where == "private-control" or opened.is_dir(), opened
        assert refusal not in result.stderr, result.stderr
        assert f"pwshpy: uv caches in {uv_cache}:" in result.stderr, result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    line = next((line for line in result.stderr.splitlines() if refusal in line), "")
    assert str(opened) in line.removeprefix(refusal), result.stderr
    assert "pwshpy: uv caches in" not in result.stderr, result.stderr
    assert _reported_python(result) is None, result.stdout


@pytest.mark.local_only
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated"])
@pytest.mark.parametrize(
    "spec",
    ["./{wheel}", "{wheel}", "wheels/{wheel}", LOCAL_WHEEL_DISTRIBUTION + " @ ./{wheel}"],
    ids=["dot-slash", "bare-file", "subdirectory", "named-direct-reference"],
)
def test_a_relative_with_path_resolves_against_the_callers_directory(tmp_path: Path, elevated: str, spec: str) -> None:
    """[57]: a --with path relative to where the runner is started still resolves when uv starts elsewhere."""
    managed = _needs_managed_python()
    work = tmp_path / "work"
    wheel = write_local_wheel(work / "wheels" if spec.startswith("wheels/") else work)
    source = f"import {LOCAL_WHEEL_DISTRIBUTION}\nprint('wheel:' + {LOCAL_WHEEL_DISTRIBUTION}.VALUE)\n"
    runner, head = _python_runner(
        tmp_path, elevated=elevated, source=source, with_packages=[spec.format(wheel=wheel.name)]
    )
    probe = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "wheel:from the wheel" in result.stdout, result.stdout


@pytest.mark.local_only
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated"])
def test_a_relative_cache_directory_still_runs_the_script(tmp_path: Path, elevated: str) -> None:
    """[57]: PWSHPY_PACK_CACHE given relative to the caller's directory still names the script uv runs."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated, source=_ENTRY_REPORTING_CWD)
    work = _clean_cwd(tmp_path)
    probe = {**interpreter_probe_env(tmp_path, managed=managed), "PWSHPY_PACK_CACHE": "relative-cache"}
    result = _run_with_path(tmp_path, runner, path_first=head, env=probe, cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (work / "relative-cache").is_dir()
    reported = _reported_cwd(result)
    assert reported is not None and reported.samefile(work), result.stdout


# --- [61] [62] values the generated .ps1 carries as literals ----------------------------------------
# PowerShell ends a single-quoted literal at any of five quote characters, the typographic ones
# included, so a value holding one must be escaped where the packer writes it or the runner does not
# parse. These read a literal back out of a generated runner without running it.

#: Parses the runner (any parse error is reported), evaluates the right-hand side of one assignment
#: alone, and prints each value as UTF-16 code units, so a non-ASCII value survives any console code
#: page and Windows PowerShell 5.1 alike.
_READ_LITERAL = """param([string] $Path, [string] $Name)
$tokens = $null
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) { [Console]::Out.WriteLine('parse-error:' + $errors[0].Message); exit 3 }
$found = $ast.Find({
    param($node)
    $node -is [Management.Automation.Language.AssignmentStatementAst] -and
        $node.Left -is [Management.Automation.Language.VariableExpressionAst] -and
        $node.Left.VariablePath.UserPath -eq $Name
}, $true)
if (-not $found) { [Console]::Out.WriteLine('no-assignment'); exit 4 }
foreach ($value in @(& ([scriptblock]::Create($found.Right.Extent.Text)))) {
    [Console]::Out.WriteLine('value:' + ((([int[]][char[]][string]$value)) -join ','))
}
"""

#: Every quote character PowerShell reads as a single quote, plus a prime it does not, by code point.
_QUOTES_AND_A_PRIME = "".join(chr(c) for c in (0x27, 0x2018, 0x2019, 0x201A, 0x201B, 0x2032))


def _literal_values(tmp_path: Path, runner: Path, name: str) -> list[str]:
    """The values the runner's ``$<name> = ...`` assignment holds, read without running the runner."""
    assert _PWSH is not None
    reader = tmp_path / "read_literal.ps1"
    reader.write_text(_READ_LITERAL, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argv built from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", str(reader), str(runner), name],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    values: list[str] = []
    for line in result.stdout.splitlines():
        if line.startswith("value:"):
            units = [int(unit) for unit in line[6:].split(",") if unit]
            values.append("".join(map(chr, units)).encode("utf-16-le", "surrogatepass").decode("utf-16-le"))
    return values


def test_a_with_value_holding_typographic_quotes_parses_and_survives(tmp_path: Path) -> None:
    """[61]: the generated .ps1 parses, and $PwshPyUvArgs holds the --with value exactly as packed."""
    entry = tmp_path / "app.py"
    entry.write_text("print('hi')\n")
    spec = f"pkg{_QUOTES_AND_A_PRIME}x"
    runner = Path(pack_script(entry, options=PackOptions(with_packages=[spec])).output_path)
    assert _literal_values(tmp_path, runner, "PwshPyUvArgs") == ["--with", spec]


#: Entry names that end a quoted literal unless escaped: the ASCII quote, and a typographic one.
_QUOTED_ENTRY_NAMES = ("it's.py", f"it{chr(0x2019)}s.py")


@pytest.mark.parametrize("name", _QUOTED_ENTRY_NAMES, ids=["ascii-quote", "typographic-quote"])
def test_an_entry_named_with_a_quote_runs_and_round_trips(tmp_path: Path, name: str) -> None:
    """[62]: the runner parses, records the name exactly, runs the script, and unpack reads the name back."""
    entry = tmp_path / name
    entry.write_text("import sys\nprint('ran:' + str(len(sys.argv)))\n", encoding="utf-8")
    manifest = pack_script(entry, tmp_path / "quoted.ps1")
    runner = Path(manifest.output_path)
    assert _literal_values(tmp_path, runner, "PwshPyEntry") == [name]
    result = _run(runner, env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ran:1" in result.stdout, result.stdout
    assert unpack_script(runner, tmp_path / "out").entry == name


def test_an_entry_with_a_non_ascii_name_runs_on_every_powershell(tmp_path: Path) -> None:
    """Windows PowerShell 5.1 reads a script without a BOM as ANSI: the name, and the file list that
    verifies the cache, must still arrive as packed."""
    name = "gr" + chr(0xFC) + chr(0xDF) + "e.py"
    entry = tmp_path / name
    entry.write_text("print('ran')\n", encoding="utf-8")
    runner = Path(pack_script(entry, tmp_path / "umlaut.ps1").output_path)
    assert _literal_values(tmp_path, runner, "PwshPyEntry") == [name]
    result = _run(runner, env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ran" in result.stdout, result.stdout


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("name", NETWORK_VARIABLES)
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_lets_no_proxy_certificate_or_keyring_variable_reach_uv(
    tmp_path: Path, name: str, elevated: str
) -> None:
    """[X22 E1]: elevated, a proxy (uv 0.13 sends its requests through each of these spellings), a
    certificate bundle or directory (they replace uv's trust roots), a client certificate, the
    platform-store switches and a keyring helper are each dropped with a line on stderr, before uv
    python find already; the control passes each on unchanged and prints no line."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    value = "1" if name in NETWORK_SWITCHES else str(tmp_path / f"given-{name}")
    result = _run_with_path(
        tmp_path, runner, "-PwshPyUv", str(uv), path_first=[], env={name: value}, cwd=_clean_cwd(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    dropped_line = _VARIABLE_DROPPED.format(name=name) in result.stderr
    if elevated == "$true":
        found = _recorded_variables(Path(f"{record}.python"))
        assert name not in recorded and name not in found and dropped_line, (recorded, found, result.stderr)
        # The line says what uv does without them, git-lfs included (UV_GIT_LFS).
        assert "no keyring, no git-lfs" in result.stderr, result.stderr
    else:
        assert recorded.get(name) == value and not dropped_line, (recorded, result.stderr)


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_lets_no_git_variable_reach_uv(tmp_path: Path, elevated: str) -> None:
    """[X23 G1]: git, which uv runs for a git source, reads every GIT_ variable (a GIT_CONFIG_* pair sets
    any config key, a command-valued one included) and runs SSH_ASKPASS for a password. Elevated, every
    variable whose name starts with GIT_ (one no git reads included: the drop is by prefix) and
    SSH_ASKPASS is dropped with a line each, before uv python find already; one holding GIT_ elsewhere
    in its name stays. [113]: the same for Git Credential Manager's GCM_ prefix and PASSWORD_STORE_DIR.
    The control passes each on unchanged and prints no line."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    kept = {NOT_A_GIT_VARIABLE: "kept", NOT_A_GCM_VARIABLE: "kept"}
    given = {**GIT_VARIABLES, **kept}
    result = _run_with_path(tmp_path, runner, "-PwshPyUv", str(uv), path_first=[], env=given, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    assert {name: recorded.get(name) for name in kept} == kept, recorded
    for name, value in GIT_VARIABLES.items():
        dropped_line = _VARIABLE_DROPPED.format(name=name) in result.stderr
        if elevated == "$true":
            found = _recorded_variables(Path(f"{record}.python"))
            assert name not in recorded and name not in found and dropped_line, (recorded, found, result.stderr)
        else:
            assert recorded.get(name) == value and not dropped_line, (recorded, result.stderr)


#: Prints the names of the variables the packed script got that git or its credential helper reads
#: (GIT_ and GCM_ prefix, SSH_ASKPASS, PASSWORD_STORE_DIR) or that hold GIT_ or GCM_ elsewhere,
#: upper-cased: Python upper-cases os.environ's names on Windows.
_ENTRY_REPORTING_GIT = """import os
exact = ("SSH_ASKPASS", "PASSWORD_STORE_DIR")
names = sorted(n.upper() for n in os.environ if "GIT_" in n.upper() or "GCM_" in n.upper() or n.upper() in exact)
print("git:" + ",".join(names))
"""


@pytest.mark.local_only
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_lets_no_git_variable_reach_the_script(tmp_path: Path, elevated: str) -> None:
    """[X23 G1], end to end with the real uv and on Windows too: elevated, no variable whose name
    starts with GIT_ and no SSH_ASKPASS reaches uv or the script it runs; on Windows the prefix matches
    in any case, as the environment's names do (Git_Mixed_Case is GIT_MIXED_CASE there). One holding
    GIT_ elsewhere in its name reaches it in both arms; the control passes every one on. [113]: the
    same for the GCM_ prefix (Gcm_Mixed_Case on Windows) and PASSWORD_STORE_DIR."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated, source=_ENTRY_REPORTING_GIT)
    kept = {NOT_A_GIT_VARIABLE.upper(), NOT_A_GCM_VARIABLE.upper()}
    given = {**GIT_VARIABLES, **dict.fromkeys(kept, "kept")}
    if sys.platform == "win32":
        given["Git_Mixed_Case"] = "1"
        given["Gcm_Mixed_Case"] = "1"
    environment = {**interpreter_probe_env(tmp_path, managed=managed), **given}
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    (line,) = [line for line in result.stdout.splitlines() if line.startswith("git:")]
    reached = set(filter(None, line[4:].strip().split(",")))
    assert kept <= reached, result.stdout
    if elevated == "$true":
        # GIT_CONFIG_GLOBAL is the runner's own ([X24 G2]), set after the drop.
        assert reached == {*kept, "GIT_CONFIG_GLOBAL"}, (reached, result.stderr)
    else:
        assert {name.upper() for name in given} <= reached, (reached, result.stderr)
        assert "GIT_CONFIG_GLOBAL" not in reached, (reached, result.stderr)


# --- [X24 G2] git's global config file: HOME, USERPROFILE and XDG_CONFIG_HOME are the caller's ---------

#: What an elevated run on POSIX points git's global config at: a file only root can change. (Windows
#: names an empty file of its own: [117] below.)
_GIT_GLOBAL_SET = "pwshpy: setting GIT_CONFIG_GLOBAL=/dev/null"


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("given", [None, "/caller/gitconfig"], ids=["caller-sets-none", "caller-sets-one"])
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_hands_uv_git_config_global_as_dev_null(
    tmp_path: Path, elevated: str, given: str | None
) -> None:
    """[X24 G2]: elevated, GIT_CONFIG_GLOBAL reaches uv as /dev/null, before uv python find already, with a
    line on stderr, whether the caller set none or one of its own (that one is dropped with the other
    GIT_ variables first). The control passes the caller's value, or none, on unchanged and prints no
    line."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    environment = {} if given is None else {"GIT_CONFIG_GLOBAL": given}
    result = _run_with_path(
        tmp_path, runner, "-PwshPyUv", str(uv), path_first=[], env=environment, cwd=_clean_cwd(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    if elevated == "$true":
        found = _recorded_variables(Path(f"{record}.python"))
        assert recorded.get("GIT_CONFIG_GLOBAL") == "/dev/null", (recorded, result.stderr)
        assert found.get("GIT_CONFIG_GLOBAL") == "/dev/null", (found, result.stderr)
        assert _GIT_GLOBAL_SET in result.stderr, result.stderr
        assert (_VARIABLE_DROPPED.format(name="GIT_CONFIG_GLOBAL") in result.stderr) is (given is not None)
    else:
        assert recorded.get("GIT_CONFIG_GLOBAL") == given, (recorded, result.stderr)
        assert _GIT_GLOBAL_SET not in result.stderr, result.stderr


@pytest.mark.local_only
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("where", ["profile-gitconfig", "xdg-config-home"])
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_run_never_runs_a_command_from_the_callers_global_git_config(
    tmp_path: Path, elevated: str, where: str
) -> None:
    """[X24 G2], end to end with the real uv and git, on Windows too: a core.fsmonitor command in the
    global git config below the profile the run was given (HOME, and USERPROFILE on Windows) or below
    its XDG_CONFIG_HOME runs from uv's git fetch of a --with git source (the control runs it: the plant
    fires). Elevated, git reads GIT_CONFIG_GLOBAL (an empty file of the runner's on Windows, [117];
    /dev/null on POSIX) instead: uv still fetches the source (its fetch appears in the cache),
    and the command never runs. The profile is a scratch directory, never the real one. Offline, so
    both arms then fail to build it."""
    managed = _needs_managed_python()
    marker = tmp_path / "git-hook-ran.txt"
    hook = tmp_path / "hook.sh"
    # A sh script on Windows too: Git for Windows starts it through its own sh (measured with 2.55).
    hook.write_text(f'#!/bin/sh\necho ran >> "{marker.as_posix()}"\nexit 1\n', encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    source = f"pwshpy-git-probe @ git+{write_git_source(tmp_path).as_uri()}"
    runner, head = _python_runner(tmp_path, elevated=elevated, with_packages=[source])
    profile = tmp_path / "profile"
    profile.mkdir()
    environment = {**interpreter_probe_env(tmp_path, managed=managed), "UV_OFFLINE": "1", "HOME": str(profile)}
    if sys.platform == "win32":
        environment["USERPROFILE"] = str(profile)
    if where == "profile-gitconfig":
        config = profile / ".gitconfig"
    else:
        environment["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
        config = tmp_path / "xdg" / "git" / "config"
        config.parent.mkdir(parents=True)
    config.write_text(f"[core]\n\tfsmonitor = {hook.as_posix()}\n", encoding="utf-8", newline="\n")
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    caches = (default_uv_cache_dir(tmp_path), tmp_path / "uv-cache")
    assert any(fetched_git_source(cache) for cache in caches), "uv fetched no git source: " + result.stderr
    ran = marker.exists()
    assert ran is (elevated == "$false"), "global git config command ran: " + str(ran) + result.stderr


# --- [117] Windows: GIT_CONFIG_GLOBAL names an empty file of the runner's, not the NUL device ------------
# An MSYS2 or Cygwin git may read a bare NUL as a file named NUL in its working directory, so an
# elevated run on Windows points git at an empty file in its machine folder instead,
# judged by the trust rule every other elevated path passes.

#: The packed script under test: prints the GIT_CONFIG_GLOBAL it got.
_ENTRY_REPORTING_GIT_GLOBAL = """import os

print("gitglobal:" + os.environ.get("GIT_CONFIG_GLOBAL", ""))
"""
#: The refusal of a git configuration file another account could change.
_GIT_GLOBAL_REFUSED = "pwshpy: refusing the git configuration file"


def _empty_git_config(tmp_path: Path) -> Path:
    """Where an elevated test run's empty global git configuration lives: in its scratch data home."""
    return data_home(tmp_path) / "empty.gitconfig"


def _reported_git_global(result: subprocess.CompletedProcess[str]) -> str | None:
    for line in result.stdout.splitlines():
        if line.startswith("gitglobal:"):
            return line[len("gitglobal:") :].strip()
    return None


def _global_git_listing(profile: Path, git_global: Path | None) -> subprocess.CompletedProcess[str]:
    """``git config --global --list`` with ``profile`` as HOME and USERPROFILE, and GIT_CONFIG_GLOBAL
    set to ``git_global`` (unset when None).

    Run from ``profile``, outside any repository: git still discovers the repository of its working
    directory, and in a worktree another OS created (a Linux-made worktree on a share, whose .git file
    names a Linux path) Windows git exits 128 before it lists anything.
    """
    git = shutil.which("git")
    assert git is not None
    environment = {**os.environ, "HOME": str(profile), "USERPROFILE": str(profile)}
    environment.pop("XDG_CONFIG_HOME", None)
    environment.pop("GIT_CONFIG_GLOBAL", None)
    if git_global is not None:
        environment["GIT_CONFIG_GLOBAL"] = str(git_global)
    return subprocess.run(  # noqa: S603 - fixed argv, git resolved by shutil.which
        [git, "config", "--global", "--list"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        cwd=profile,
        timeout=60,
        check=False,
    )


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("state", ["absent", "already-empty"])
def test_an_elevated_run_on_windows_points_git_config_global_at_an_empty_file_of_its_own(
    tmp_path: Path, state: str
) -> None:
    """[117]: elevated on Windows, GIT_CONFIG_GLOBAL reaches the packed script as an empty file in the
    machine folder (created when absent, reused when already there and empty), with a line on
    stderr, rather than the NUL device a non-Git-for-Windows git may read as a file in its working
    directory. Git for Windows reads that file as an empty global configuration: with a planted
    .gitconfig in the profile it lists nothing, while the same listing without the variable lists the
    plant (the control that the listing reads the profile at all)."""
    managed = _needs_managed_python()
    empty = _empty_git_config(tmp_path)
    if state == "already-empty":
        empty.parent.mkdir(parents=True)
        empty.touch()
    runner, head = _python_runner(tmp_path, elevated="$true", source=_ENTRY_REPORTING_GIT_GLOBAL)
    environment = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    reported = _reported_git_global(result)
    assert reported is not None and Path(reported) == empty, (reported, result.stdout)
    assert empty.is_file() and empty.stat().st_size == 0, empty
    assert f"pwshpy: setting GIT_CONFIG_GLOBAL={empty}" in result.stderr, result.stderr
    if shutil.which("git") is None:
        return
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / ".gitconfig").write_text("[pwshpy]\n\tprobe = planted\n", encoding="utf-8", newline="\n")
    planted = _global_git_listing(profile, None)
    assert "pwshpy.probe=planted" in planted.stdout, planted.stdout + planted.stderr
    listing = _global_git_listing(profile, empty)
    # The exit code too ([131]): a git that cannot read the file prints nothing either, and exits 128.
    assert listing.returncode == 0, listing.stdout + listing.stderr
    assert listing.stdout == "", listing.stdout + listing.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("where", ["directory-open", "file-open", "file-not-empty", "trusted-control"])
def test_an_elevated_run_on_windows_refuses_a_git_config_file_it_cannot_trust(tmp_path: Path, where: str) -> None:
    """[117]: the empty global git configuration an elevated run names is judged as every other elevated
    path is: when Users may modify its directory or the file, or the file is not empty, the run exits
    127 naming the file, and the packed script never runs. The control, the same file left trusted and
    empty, runs the script."""
    managed = _needs_managed_python()
    empty = _empty_git_config(tmp_path)
    empty.parent.mkdir(parents=True)
    empty.touch()
    if where == "directory-open":
        _icacls(empty.parent, "/grant", f"{_SID_USERS}:(M)")
    elif where == "file-open":
        _icacls(empty, "/grant", f"{_SID_USERS}:(M)")
    elif where == "file-not-empty":
        empty.write_text("[core]\n\tfsmonitor = planted\n", encoding="utf-8")
    runner, head = _python_runner(tmp_path, elevated="$true", source=_ENTRY_REPORTING_GIT_GLOBAL)
    environment = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    if where == "trusted-control":
        assert result.returncode == 0, result.stdout + result.stderr
        assert _reported_git_global(result) is not None, result.stdout
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert _GIT_GLOBAL_REFUSED in result.stderr and str(empty) in result.stderr, result.stderr
    assert _reported_git_global(result) is None, result.stdout


def _junction(link: Path, target: Path | str) -> None:
    """Make ``link`` a directory junction to ``target`` (no privilege needed, unlike a symlink).

    A ``str`` reaches mklink exactly as spelled (a ``\\\\?\\Volume{...}`` name among them).
    """
    result = subprocess.run(  # noqa: S603 - fixed argv; cmd is a system tool
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],  # noqa: S607 - resolved from System32
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize(
    "where", ["machine-folder-is-a-file", "machine-folder-linked-to-an-open-directory", "dangling-link"]
)
def test_an_elevated_run_on_windows_creates_nothing_where_its_git_config_file_cannot_be_trusted(
    tmp_path: Path, where: str
) -> None:
    """[131]: the machine folder is judged before the runner creates the file there, and a create that
    fails is refused like any other untrusted git configuration file: exit 127 naming the file, never
    the bare exception's 1 (or 70 in an elevated child). A machine folder that is a junction to a
    directory Users may modify gets nothing created at the junction's target. A dangling link in the
    file's place, which Get-Item may not see, is refused as well. The directory above the machine folder:
    test_an_elevated_run_creates_no_machine_folder_below_a_linked_common_files."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated="$true", source=_ENTRY_REPORTING_GIT_GLOBAL)
    environment = interpreter_probe_env(tmp_path, managed=managed)
    home = data_home(tmp_path)
    home.mkdir(parents=True, exist_ok=True)
    empty = _empty_git_config(tmp_path)
    opened = tmp_path / "open-data-home"
    if where == "machine-folder-is-a-file":
        shutil.move(str(home), str(tmp_path / "moved-away"))
        home.write_text("", encoding="utf-8")
    elif where == "dangling-link":
        empty.symlink_to(tmp_path / "no-such-file")
    else:
        shutil.move(str(home), str(opened))
        _icacls(opened, "/grant", f"{_SID_USERS}:(OI)(CI)M")
        _junction(home, opened)
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 127, result.stdout + result.stderr
    assert _GIT_GLOBAL_REFUSED in result.stderr and str(empty) in result.stderr, result.stderr
    assert _reported_git_global(result) is None, result.stdout
    assert not (opened / empty.name).exists(), "the runner created its file at the junction's target"


def _cache_root(path: Path, *, others_can_modify: bool) -> Path:
    """A pack-cache root: one another account can modify, or one only this account (and the admins) can.

    POSIX: mode 0777, or 0755 whatever the umask (an elevated test run counts this account as root).
    """
    if others_can_modify:
        return _user_writable_dir(path)
    if sys.platform == "win32":
        return _private_dir(path)
    path.mkdir(parents=True)
    path.chmod(0o755)
    return path


def _open_to_others(path: Path) -> None:
    """Let every account modify the file ``path`` (Users on Windows, world write on POSIX)."""
    if sys.platform == "win32":
        _icacls(path, "/grant", f"{_SID_USERS}:M")
    else:
        path.chmod(0o666)


def _cache_trust_runner(tmp_path: Path) -> tuple[Path, Path, str]:
    """An elevated stand-in whose cache check is the shipped one, the marker its script writes, its key.

    The packed script writes the marker when it runs. The key is the cache directory's name.
    """
    marker = tmp_path / "ran.marker"
    entry = tmp_path / "mark.py"
    entry.write_text(f"open({str(marker)!r}, 'w').close()\n")
    manifest = pack_script(entry)
    runner = _elevation_stand_in(
        Path(manifest.output_path),
        tmp_path / "cache_stand_in.ps1",
        elevated="$true",
        trust_my_uid=True,
        judge_cache=True,
    )
    return runner, marker, manifest.payload_sha256[:16]


def _cache_trust_run(
    tmp_path: Path, runner: Path, root: Path, *, umask: int = 0o022
) -> subprocess.CompletedProcess[str]:
    """Run the stand-in from :func:`_cache_trust_runner` with its pack cache below ``root``.

    No managed Python is offered, so a run that gets past the cache check stops later: these tests are
    about whether the cache was judged, not about the run that follows. POSIX: under ``umask``, 022 by
    default, as sudo runs root (its default umask is the union of the caller's and 022); 002 for the
    test of the runner's own modes ([R6]).
    """
    env = {"PWSHPY_PACK_CACHE": str(root), **managed_python_env(tmp_path, managed=None)}
    saved = os.umask(umask)
    try:
        return _run_with_path(tmp_path, runner, path_first=[_UvLocation.directory], env=env)
    finally:
        os.umask(saved)


#: What an elevated run says when it refuses its pack cache ([98]).
_CACHE_REFUSAL = "pwshpy: refusing the cache directory "


@pytest.mark.parametrize("others_can_modify", [False, True], ids=["private-root", "root-others-can-modify"])
def test_an_elevated_run_refuses_a_pack_cache_another_account_can_modify(
    tmp_path: Path, others_can_modify: bool
) -> None:
    """[98]: an elevated run judges the cache root before it writes anything there, and refuses with 127.

    The private root is the liveness arm: the same run gets past the check and unpacks there.
    """
    root = _cache_root(tmp_path / "cache-root", others_can_modify=others_can_modify)
    runner, marker, key = _cache_trust_runner(tmp_path)
    result = _cache_trust_run(tmp_path, runner, root)
    cache = root / key
    if not others_can_modify:
        assert _CACHE_REFUSAL not in result.stderr, result.stderr
        assert (cache / "mark.py").is_file(), result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_CACHE_REFUSAL}{cache}: " in result.stderr, result.stderr
    assert not cache.exists(), "the elevated run unpacked into a cache another account can modify"
    assert not marker.exists()


def test_an_elevated_run_refuses_a_cached_file_another_account_can_modify(tmp_path: Path) -> None:
    """[98]: a file below the cache directory that another account can modify refuses a warm run too.

    Its content still matches its recorded hash, so the per-file check alone would run it.
    """
    root = _cache_root(tmp_path / "cache-root", others_can_modify=False)
    runner, marker, key = _cache_trust_runner(tmp_path)
    cache = root / key
    first = _cache_trust_run(tmp_path, runner, root)
    assert (cache / "mark.py").is_file(), first.stdout + first.stderr
    _open_to_others(cache / "mark.py")
    result = _cache_trust_run(tmp_path, runner, root)
    assert result.returncode == 127, result.stdout + result.stderr
    assert _CACHE_REFUSAL in result.stderr and "mark.py" in result.stderr, result.stderr
    assert not marker.exists()


@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("umask", [0o002, 0o022], ids=["umask-002", "umask-022-control"])
def test_an_elevated_posix_run_decides_the_modes_of_its_unpack(tmp_path: Path, umask: int) -> None:
    """[R6]: as the .sh root run, an elevated .ps1 run on POSIX under the caller's umask 002 created a
    group-writable cache root and tree, which its own check then refused, on that run and every later
    one. The runner sets the modes of what it creates: no refusal, nothing at or below the pack cache
    root group- or world-writable (the root itself is created by the run), and the warm run passes."""
    base = tmp_path / "cache-base"
    base.mkdir()
    base.chmod(0o755)
    root = base / "pack-cache"
    runner, _, key = _cache_trust_runner(tmp_path)
    for _ in range(2):
        result = _cache_trust_run(tmp_path, runner, root, umask=umask)
        assert _CACHE_REFUSAL not in result.stderr, result.stderr
        assert (root / key / "mark.py").is_file(), result.stdout + result.stderr
    entries = [root, *root.rglob("*")]
    writable = [path for path in entries if path.lstat().st_mode & 0o022 and not path.is_symlink()]
    assert writable == [], writable


@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("variable", ["XDG_CACHE_HOME", "HOME"])
def test_an_elevated_posix_run_takes_its_default_pack_cache_from_the_account(tmp_path: Path, variable: str) -> None:
    """[R3]: as the .sh root run, an elevated .ps1 run on POSIX with PWSHPY_PACK_CACHE unset took its
    pack cache from XDG_CACHE_HOME or HOME, which sudo -E or env_keep hand over from the caller, so the
    [98] check refused the run's own default with 127. The default now comes from the account's passwd
    home (Get-PwshPyElevatedCacheHome), as uv's cache does: no refusal, the tree there, none in the
    caller's directory. An empty PWSHPY_PACK_CACHE counts as unset (pwsh keeps an empty variable)."""
    caller = _cache_root(tmp_path / "caller-home", others_can_modify=True)
    runner, _, key = _cache_trust_runner(tmp_path)
    env = {"PWSHPY_PACK_CACHE": "", variable: str(caller), **managed_python_env(tmp_path, managed=None)}
    if variable == "HOME":
        env["XDG_CACHE_HOME"] = ""
    result = _run_with_path(tmp_path, runner, path_first=[_UvLocation.directory], env=env)
    assert _CACHE_REFUSAL not in result.stderr, result.stderr
    own = tmp_path / "default-cache" / "pwshpy-pack" / key
    assert (own / "mark.py").is_file(), result.stdout + result.stderr
    assert [path.name for path in caller.rglob("pwshpy-pack")] == []


@pytest.mark.os_posix
@_POSIX_ONLY
def test_pwshpy_info_names_the_cache_an_elevated_posix_run_uses(tmp_path: Path) -> None:
    """[R3]: -PwshPyInfo printed the cache directory before the root run's default was applied, so an
    elevated POSIX run showed the caller's XDG_CACHE_HOME while it used the account's own."""
    caller = tmp_path / "caller-cache"
    runner, _, key = _cache_trust_runner(tmp_path)
    env = {"PWSHPY_PACK_CACHE": "", "XDG_CACHE_HOME": str(caller), **managed_python_env(tmp_path, managed=None)}
    result = _run_with_path(tmp_path, runner, "-PwshPyInfo", path_first=[_UvLocation.directory], env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    own = tmp_path / "default-cache" / "pwshpy-pack" / key
    assert f"cache dir  : {own}" in result.stdout, result.stdout


# --- Windows: every elevated run keeps its files in one machine folder only administrators can change ----
# The four things an elevated run keeps (the unpacked payload, uv's cache, uv's managed Pythons, the empty
# git configuration file) sat in the profile, where another account can be granted write access (an app's
# sandbox group, on AppData and everything below it, measured on Windows 11), so the trust rule refused
# every elevated run there. These tests replace only what Windows answers for a known folder: which one the
# runner asks for, what it keeps where and how it judges it is the shipped code.

#: BUILTIN\Guests, standing for the group an app added and granted write access to the profile.
_SID_ANOTHER_GROUP = "S-1-5-32-546"
#: The packed script under test: prints the interpreter and the GIT_CONFIG_GLOBAL it got.
_ENTRY_REPORTING_MACHINE_FOLDER = _ENTRY_REPORTING_GIT_GLOBAL + _ENTRY_REPORTING_PYTHON


class _WindowsFolders(NamedTuple):
    """The known folders of one test, with the permissions Windows gives them: a Common Files only
    administrators can change, in a Program Files of the same kind, on a drive whose root every signed-in
    account may create folders in; and a profile whose AppData, with everything in it, another group may
    modify and whose Documents only its account can."""

    common_files: Path
    local: Path
    roaming: Path
    documents: Path

    @property
    def machine(self) -> Path:
        """The machine folder an elevated run keeps its files in."""
        return self.common_files / "pwshpy"

    def answers(self) -> dict[str, Path]:
        """What the runner is told, by ``Environment.SpecialFolder`` name."""
        return {
            "ProgramFiles": self.common_files.parent,
            "CommonProgramFiles": self.common_files,
            "LocalApplicationData": self.local,
            "ApplicationData": self.roaming,
        }

    def environment(self) -> dict[str, str]:
        """The caller's variables: the profile's folders, no pack cache named, no Python download."""
        return {
            "LOCALAPPDATA": str(self.local),
            "APPDATA": str(self.roaming),
            "PWSHPY_PACK_CACHE": "",
            "UV_PYTHON_INSTALL_DIR": str(self.roaming / "uv" / "python"),
            "UV_PYTHON_DOWNLOADS": "never",
        }


#: The refusal of a temporary directory another account could change or read.
_TEMP_REFUSED = "pwshpy: refusing the temporary directory "


def _windows_folders(tmp_path: Path) -> _WindowsFolders:
    drive = _private_dir(tmp_path / "drive")
    _icacls(drive, "/grant", "*S-1-5-11:(AD)")
    common_files = _private_dir(drive / "Program Files" / "Common Files")
    app_data = _user_writable_dir(tmp_path / "profile" / "AppData", sid=_SID_ANOTHER_GROUP)
    documents = _private_dir(tmp_path / "profile" / "Documents")
    folders = _WindowsFolders(common_files, app_data / "Local", app_data / "Roaming", documents)
    folders.local.mkdir()
    folders.roaming.mkdir()
    return folders


def _known_folder_runner(
    tmp_path: Path,
    folders: _WindowsFolders,
    *,
    elevated: str = "$true",
    source: str = _ENTRY_REPORTING_MACHINE_FOLDER,
    with_packages: list[str] | None = None,
    min_uv: str = "none",
) -> tuple[Path, str]:
    """A runner judging everything itself, told ``folders`` as Windows' known folders, and its cache key."""
    entry = tmp_path / "machine.py"
    entry.write_text(source, encoding="utf-8")
    manifest = pack_script(entry, options=PackOptions(with_packages=with_packages or [], min_uv=min_uv))
    runner = _elevation_stand_in(
        Path(manifest.output_path),
        tmp_path / "machine_stand_in.ps1",
        elevated=elevated,
        judge_cache=True,
        judge_uv_cache=True,
        known_folders=folders.answers(),
    )
    return runner, manifest.payload_sha256[:16]


def _run_machine(
    tmp_path: Path, runner: Path, folders: _WindowsFolders, *arguments: str, pack_cache: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = folders.environment()
    if pack_cache is not None:
        env["PWSHPY_PACK_CACHE"] = str(pack_cache)
    return _run_with_path(
        tmp_path, runner, *arguments, path_first=[_UvLocation.directory], env=env, cwd=_clean_cwd(tmp_path)
    )


def _kept_in_the_profile(folders: _WindowsFolders) -> list[str]:
    """What a run left in the profile of the things it keeps (pwsh keeps files of its own there)."""
    names = ("pwshpy-pack", "pwshpy", "uv")
    return [str(home / name) for home in (folders.local, folders.roaming) for name in names if (home / name).exists()]


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_uses_the_machine_folder_where_another_group_may_modify_the_profile(tmp_path: Path) -> None:
    """On a PC where another group may modify AppData, an elevated run refused its own pack cache there
    with 127 before it ran anything. It now keeps all four things in the machine folder and runs the
    script, on the first run, which creates them, and on the second, which judges what the first left.
    (The folder itself being created: the two tests of a run without it, below.)"""
    managed = _needs_managed_python()
    folders = _windows_folders(tmp_path)
    machine = folders.machine
    (machine / "uv").mkdir(parents=True)
    (machine / "uv" / "python").symlink_to(managed, target_is_directory=True)
    runner, key = _known_folder_runner(tmp_path, folders)
    for _ in range(2):
        result = _run_machine(tmp_path, runner, folders)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _reported_python(result) is not None, result.stdout + result.stderr
        assert _reported_git_global(result) == str(machine / "empty.gitconfig"), result.stdout
        assert (machine / "pwshpy-pack" / key / "machine.py").is_file(), result.stderr
        assert f"pwshpy: uv caches in {machine / 'uv' / 'cache'}: " in result.stderr, result.stderr
        assert any((machine / "uv" / "cache").iterdir()), result.stderr
        assert _kept_in_the_profile(folders) == [], result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_unelevated_windows_run_keeps_its_pack_cache_in_the_profile(tmp_path: Path) -> None:
    """Not elevated, nothing changed: the payload unpacks below LOCALAPPDATA, whoever else may change it,
    and no machine folder is made."""
    folders = _windows_folders(tmp_path)
    runner, key = _known_folder_runner(tmp_path, folders, elevated="$false")
    result = _run_machine(tmp_path, runner, folders)
    assert (folders.local / "pwshpy-pack" / key / "machine.py").is_file(), result.stdout + result.stderr
    assert list(folders.common_files.iterdir()) == [], result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_pwshpy_info_names_the_machine_folder_and_creates_nothing(tmp_path: Path) -> None:
    """-PwshPyInfo on an elevated Windows run names the cache directory that run would use."""
    folders = _windows_folders(tmp_path)
    runner, key = _known_folder_runner(tmp_path, folders)
    result = _run_machine(tmp_path, runner, folders, "-PwshPyInfo")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"cache dir  : {folders.machine / 'pwshpy-pack' / key}" in result.stdout, result.stdout
    assert not folders.machine.exists()


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_makes_the_machine_folder_when_the_caller_names_the_pack_cache(tmp_path: Path) -> None:
    """PWSHPY_PACK_CACHE still decides where the payload unpacks; the other three stay in the machine
    folder, which this run makes for the empty git configuration file. No managed Python is there, so
    the run then ends in uv's own message, naming the machine folder's directory to it."""
    folders = _windows_folders(tmp_path)
    runner, key = _known_folder_runner(tmp_path, folders)
    named = _private_dir(tmp_path / "named-cache")
    result = _run_machine(tmp_path, runner, folders, pack_cache=named)
    assert (named / key / "machine.py").is_file(), result.stdout + result.stderr
    empty = folders.machine / "empty.gitconfig"
    assert empty.is_file() and empty.stat().st_size == 0, result.stderr
    assert not (folders.machine / "pwshpy-pack").exists(), result.stderr
    assert result.returncode == 2 and _NO_MANAGED_PYTHON in result.stderr, result.stdout + result.stderr
    assert _kept_in_the_profile(folders) == [], result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize(
    "planted",
    ["owned-by-another-account", "another-group-may-modify", "junction-to-an-open-directory", "trusted-control"],
)
def test_an_elevated_run_refuses_a_machine_folder_another_account_made_or_may_change(
    tmp_path: Path, planted: str
) -> None:
    """A machine folder that is there already is judged as every elevated path is, never taken over: one
    another account owns, one another group may modify and a junction to a directory such a group may
    modify each end the run with 127 naming the pack cache in it, before anything is written there. The
    control, a folder of the administrators' own, is unpacked into."""
    folders = _windows_folders(tmp_path)
    marker = tmp_path / "ran.marker"
    runner, key = _known_folder_runner(tmp_path, folders, source=f"open({str(marker)!r}, 'w').close()\n")
    machine = folders.machine
    if planted == "junction-to-an-open-directory":
        _junction(machine, _user_writable_dir(tmp_path / "open", sid=_SID_ANOTHER_GROUP))
    else:
        machine.mkdir()
    if planted == "owned-by-another-account":
        if not _windows_elevated():
            pytest.skip("only an administrator can give a directory to another account")
        _icacls(machine, "/setowner", f"*{_other_user_sid()}")
    elif planted == "another-group-may-modify":
        _icacls(machine, "/grant", f"*{_SID_ANOTHER_GROUP}:(OI)(CI)M")
    result = _run_machine(tmp_path, runner, folders)
    cache = machine / "pwshpy-pack" / key
    if planted == "trusted-control":
        assert _CACHE_REFUSAL not in result.stderr, result.stderr
        assert (cache / "machine.py").is_file(), result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_CACHE_REFUSAL}{cache}: " in result.stderr, result.stderr
    assert list(machine.iterdir()) == [], "the elevated run wrote into a folder it cannot trust"
    assert not marker.exists()


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_creates_no_machine_folder_below_a_linked_common_files(tmp_path: Path) -> None:
    """[131]: the directory above the machine folder is judged before the folder is made in it, so a
    junction there to a directory another group may modify gets nothing created at its target. The pack
    cache is named, so the run's temporary directory is the first thing that needs the folder."""
    folders = _windows_folders(tmp_path)
    opened = _user_writable_dir(tmp_path / "open", sid=_SID_ANOTHER_GROUP)
    folders.common_files.rmdir()
    _junction(folders.common_files, opened)
    runner, _ = _known_folder_runner(tmp_path, folders)
    result = _run_machine(tmp_path, runner, folders, pack_cache=_private_dir(tmp_path / "named-cache"))
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_TEMP_REFUSED}{folders.machine / 'pwshpy-tmp'}: " in result.stderr, result.stderr
    assert list(opened.iterdir()) == [], "the runner created its folder at the junction's target"


#: Prints the owner and every SID with an entry in the DACL of a path and of everything below it, one
#: line each: path, whether the DACL is protected, owner, then the SIDs. A link is listed, never entered.
_READ_ACCESS = r"""param([string] $Path)
$sid = [Security.Principal.SecurityIdentifier]
$left = New-Object System.Collections.Generic.Stack[string]
$left.Push($Path)
while ($left.Count) {
    $item = Get-Item -LiteralPath $left.Pop() -Force
    $acl = Get-Acl -LiteralPath $item.FullName
    $named = @($acl.GetAccessRules($true, $true, $sid) | ForEach-Object { $_.IdentityReference.Value })
    Write-Output (@($item.FullName, $acl.AreAccessRulesProtected, $acl.GetOwner($sid).Value) + $named -join '|')
    if ($item.PSIsContainer -and -not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Get-ChildItem -LiteralPath $item.FullName -Force | ForEach-Object { $left.Push($_.FullName) }
    }
}
"""


class _Access(NamedTuple):
    """Who one file or directory names: its owner, and every SID its DACL has an entry for."""

    path: str
    protected: bool
    owner: str
    sids: frozenset[str]


def _access_below(tmp_path: Path, path: Path) -> list[_Access]:
    """``path`` and everything below it, ``path`` first."""
    script = tmp_path / "read_access.ps1"
    script.write_text(_READ_ACCESS, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argv built from a resolved interpreter path
        [str(_PWSH), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script), str(path)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    rows = [line.split("|") for line in result.stdout.splitlines() if line]
    return [_Access(row[0], row[1] == "True", row[2], frozenset(row[3:])) for row in rows]


#: The only accounts that may read what an elevated run caches: SYSTEM and Administrators.
_ADMIN_SIDS = frozenset({_SID_SYSTEM[1:], _SID_ADMINISTRATORS[1:]})


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("closed", [False, True], ids=["readable-folder", "folder-an-admin-closed"])
def test_an_elevated_run_lets_only_administrators_read_what_it_caches(tmp_path: Path, closed: bool) -> None:
    """The unpacked script and uv's cache (its wheels, git checkouts and script environments) can hold
    what no other account may read, and the machine folder lets Users read, as Program Files does. So
    the two cache directories, and everything in them, name SYSTEM and Administrators alone, as does the
    directory uv and git keep their temporary files in. The folder
    itself stays readable (uv's managed Pythons and the empty git configuration file hold nothing
    private), which also shows that the read access was there to inherit. Nothing else is made in it.

    An administrator may have closed the folder already, to the same two accounts: Windows then takes a
    cache directory's equal entries for inherited ones unless it is made protected (measured), and a
    grant made on the folder later would reach into the cache."""
    managed = _needs_managed_python()
    folders = _windows_folders(tmp_path)
    machine = folders.machine
    if closed:
        _admin_only_dir(machine)
    (machine / "uv").mkdir(parents=True)
    (machine / "uv" / "python").symlink_to(managed, target_is_directory=True)
    wheel = write_local_wheel(tmp_path / "wheels")
    source = f"import {LOCAL_WHEEL_DISTRIBUTION}\nprint('wheel:' + {LOCAL_WHEEL_DISTRIBUTION}.VALUE)\n"
    runner, key = _known_folder_runner(tmp_path, folders, source=source, with_packages=[str(wheel)])
    result = _run_machine(tmp_path, runner, folders)
    assert result.returncode == 0 and "wheel:from the wheel" in result.stdout, result.stdout + result.stderr
    for cache, inside in ((machine / "pwshpy-pack", key), (machine / "uv" / "cache", "archive-v0")):
        entries = _access_below(tmp_path, cache)
        assert entries[0].protected and entries[0].owner == _SID_ADMINISTRATORS[1:], entries[0]
        assert any(Path(entry.path).name == inside for entry in entries), entries
        assert [entry for entry in entries if entry.sids != _ADMIN_SIDS or entry.owner not in _ADMIN_SIDS] == []
    temp, *left = _access_below(tmp_path, machine / "pwshpy-tmp")
    assert temp.protected and temp.owner == _SID_ADMINISTRATORS[1:] and temp.sids == _ADMIN_SIDS, temp
    assert [entry for entry in left if entry.sids != _ADMIN_SIDS] == [], left
    assert (_SID_USERS[1:] in _access_below(tmp_path, machine)[0].sids) is not closed
    assert sorted(path.name for path in machine.iterdir()) == ["empty.gitconfig", "pwshpy-pack", "pwshpy-tmp", "uv"]
    assert sorted(path.name for path in (machine / "uv").iterdir()) == ["cache", "python"]


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("found", ["readable", "link-to-a-private-directory", "private-control"])
@pytest.mark.parametrize(
    ("cache", "refusal"),
    [
        ("pwshpy-pack", "pwshpy: refusing the cache directory "),
        ("uv/cache", "pwshpy: refusing uv's cache directory "),
        ("pwshpy-tmp", _TEMP_REFUSED),
    ],
    ids=["pack-cache", "uv-cache", "temporary"],
)
def test_an_elevated_run_refuses_a_cache_directory_other_accounts_can_read(
    tmp_path: Path, cache: str, refusal: str, found: str
) -> None:
    """A cache directory that is there already and lets another account read it (an administrator's mkdir,
    which inherits the read access of Program Files) ends the run with 127 before anything is written in
    it, naming the account and the remedy; so does a link in its place, whatever it points to, and so does
    the temporary directory. The control, one only SYSTEM and Administrators can enter, is used."""
    folders = _windows_folders(tmp_path)
    marker = tmp_path / "ran.marker"
    runner, _ = _known_folder_runner(tmp_path, folders, source=f"open({str(marker)!r}, 'w').close()\n")
    directory = folders.machine / cache
    directory.parent.mkdir(parents=True)
    target = directory
    if found == "readable":
        directory.mkdir()
    elif found == "private-control":
        _admin_only_dir(directory)
    else:
        target = _admin_only_dir(tmp_path / "elsewhere")
        _junction(directory, target)
    result = _run_machine(tmp_path, runner, folders)
    if found == "private-control":
        assert f"{refusal}{directory}: " not in result.stderr, result.stderr
        if cache == "pwshpy-tmp":
            assert f"pwshpy: setting TEMP={directory}: " in result.stderr, result.stderr
        else:
            assert list(directory.iterdir()), result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    line = next((line for line in result.stderr.splitlines() if f"{refusal}{directory}: " in line), "")
    reason = rf"it lets [^()]*\b{_SID_USERS[1:]}\b[^()]* read it " if found == "readable" else "it is a link "
    assert re.search(reason, line) and "remove it and run again elevated" in line, result.stderr
    assert list(target.iterdir()) == [], "the elevated run wrote where another account can read"
    assert not marker.exists()


# --- Windows: an elevated run installs and updates uv in the machine folder --------------------------------
# uv's installer puts uv into <profile>\.local\bin, unpacks it below TEMP first and writes the receipt that
# `uv self update` follows into LOCALAPPDATA: three folders another account may be able to change.

#: The packed script under test: prints the uv that started it, its temporary directory and the uv on PATH.
_ENTRY_REPORTING_UV_AND_TEMP = """import os
import shutil

print("uv:" + (os.environ.get("PWSHPY_TEST_UV") or os.environ.get("UV") or ""))
print("temp:" + "|".join(os.environ.get(name, "") for name in ("TEMP", "TMP", "TMPDIR")))
print("which:" + (shutil.which("uv") or ""))
print("caller:" + "|".join(name for name in os.environ if name.startswith("PWSHPY_PACK_CALLER")))
print("modules:" + os.environ.get("PSModulePath", ""))
"""

#: A local stand-in for uv's Windows installer (read in uv 0.14's): it unpacks uv below TEMP, copies it from
#: there to UV_INSTALL_DIR or, without one, <profile>\.local\bin, leaves the archive in TEMP and writes the
#: receipt below XDG_CONFIG_HOME or LOCALAPPDATA. It records its own path and the environment it got, and
#: asks every address a variable names for the download (the real one asks the first). ``@VERSION@`` is the
#: line by which the real one names the uv it installs. Its first command is one a planted module replaces:
#: once a built-in module is loaded, no other is looked for.
_UV_INSTALLER_STAND_IN = r"""@VERSION@
$null = Join-Path 'a' 'b'
$record = @{ script = $PSCommandPath; temp = [IO.Path]::GetTempPath() }
foreach ($name in 'PATH', 'PSModulePath', 'UV_INSTALL_DIR', 'UV_NO_MODIFY_PATH', 'UV_UNMANAGED_INSTALL',
    'XDG_CONFIG_HOME') {
    $record[$name] = [Environment]::GetEnvironmentVariable($name)
}
$record['names'] = @(Get-ChildItem -LiteralPath 'Env:' | ForEach-Object { $_.Name })
[IO.File]::WriteAllText(@RECORD@, (ConvertTo-Json -Compress -InputObject $record))
foreach ($name in 'UV_DOWNLOAD_URL', 'INSTALLER_DOWNLOAD_URL', 'UV_INSTALLER_GITHUB_BASE_URL',
    'UV_INSTALLER_GHE_BASE_URL') {
    $address = [Environment]::GetEnvironmentVariable($name)
    if ($address) { $null = Invoke-WebRequest -UseBasicParsing -Uri "$address/$name" }
}
$unpacked = Join-Path ([IO.Path]::GetTempPath()) 'unpacked'
New-Item -ItemType Directory -Force -Path $unpacked | Out-Null
Copy-Item -LiteralPath @UV@ -Destination (Join-Path $unpacked 'uv.exe')
$target = $env:UV_INSTALL_DIR
if (-not $target) { $target = Join-Path $env:USERPROFILE '.local\bin' }
New-Item -ItemType Directory -Force -Path $target | Out-Null
Copy-Item -LiteralPath (Join-Path $unpacked 'uv.exe') -Destination $target -Force
$receipts = $env:XDG_CONFIG_HOME
if (-not $receipts) { $receipts = $env:LOCALAPPDATA }
New-Item -ItemType Directory -Force -Path (Join-Path $receipts 'uv') | Out-Null
[IO.File]::WriteAllText((Join-Path $receipts 'uv\uv-receipt.json'), 'written by the installer')
Write-Output "everything's installed!"
"""

#: A uv.exe that records each call with its environment, answers --version and self update itself and hands
#: every other call to the real uv, naming itself to the script. Only an .exe is found in an install folder.
_UV_EXE_SOURCE = r"""using System;
using System.Collections;
using System.Diagnostics;
using System.IO;
using System.Text;

static class StandIn {
    static int Main(string[] args) {
        string self = Process.GetCurrentProcess().MainModule.FileName;
        string updated = Path.Combine(Path.GetDirectoryName(self), "updated");
        StringBuilder call = new StringBuilder("call:" + String.Join(" ", args) + "\n");
        foreach (DictionaryEntry item in Environment.GetEnvironmentVariables()) {
            call.Append("env:" + item.Key + "=" + item.Value + "\n");
        }
        File.AppendAllText(self + ".calls", call.ToString());
        if (args.Length > 0 && args[0] == "--version") {
            Console.WriteLine("uv " + (File.Exists(updated) ? "@NEW@" : "@OLD@") + " (stand-in)");
            return 0;
        }
        if (args.Length > 1 && args[0] == "self" && args[1] == "update") {
            // As the real one starts it: no -File, so PowerShell reads the path as a command. TEMP as it is,
            // since GetTempPath writes a short name out in .NET, which the real one's does not.
            string installer = Path.Combine(Environment.GetEnvironmentVariable("TEMP"), "installer.ps1");
            File.WriteAllText(installer, "$null = Join-Path 'a' 'b'\nexit 0");
            ProcessStartInfo step = new ProcessStartInfo("powershell", "-ExecutionPolicy ByPass \"" + installer + "\"");
            step.UseShellExecute = false;
            step.EnvironmentVariables.Remove("PSModulePath");
            using (Process child = Process.Start(step)) { child.WaitForExit(); if (child.ExitCode != 0) return 2; }
            File.WriteAllText(updated, "");
            Console.Error.WriteLine("success: Upgraded uv");
            return 0;
        }
        string line = Environment.CommandLine;
        int end = line.StartsWith("\"") ? line.IndexOf('"', 1) + 1 : (line + " ").IndexOf(' ');
        ProcessStartInfo start = new ProcessStartInfo(@"@REAL@", line.Substring(end).TrimStart());
        start.UseShellExecute = false;
        start.EnvironmentVariables["PWSHPY_TEST_UV"] = self;
        using (Process child = Process.Start(start)) { child.WaitForExit(); return child.ExitCode; }
    }
}
"""


def _uv_exe_stand_in(directory: Path, *, version: str, updates_to: str) -> Path:
    """A compiled ``uv.exe`` in ``directory`` (:data:`_UV_EXE_SOURCE`), by the C# compiler Windows ships."""
    compiler = Path(os.environ["SYSTEMROOT"]) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
    if not compiler.is_file():
        pytest.skip(f"no C# compiler at {compiler}")
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / "stand_in.cs"
    text = _UV_EXE_SOURCE.replace("@NEW@", updates_to).replace("@OLD@", version)
    source.write_text(text.replace("@REAL@", str(_UvLocation.directory / "uv.exe")), encoding="utf-8-sig")
    uv = directory / "uv.exe"
    built = subprocess.run(  # noqa: S603 - fixed argv, the compiler at its system path
        [str(compiler), "/nologo", f"/out:{uv}", str(source)], capture_output=True, text=True, check=False
    )
    assert built.returncode == 0 and uv.is_file(), built.stdout + built.stderr
    source.unlink()
    return uv


def _exe_calls(uv: Path) -> list[tuple[str, dict[str, str]]]:
    """Every call to a :func:`_uv_exe_stand_in`: its arguments and its environment, names upper-cased."""
    record = Path(f"{uv}.calls")
    calls: list[tuple[str, dict[str, str]]] = []
    for line in record.read_text(encoding="utf-8").splitlines() if record.exists() else []:
        if line.startswith("call:"):
            calls.append((line[5:], {}))
        elif line.startswith("env:"):
            name, _, value = line[4:].partition("=")
            calls[-1][1][name.upper()] = value
    return calls


#: The line by which uv's Windows installers, from 0.4 to 0.14, name the uv they install.
_INSTALLER_NAMES = "$app_version = '99.0.0'"


class _InstallRun(NamedTuple):
    """One PC whose profile another group may modify, and a runner whose uv installer is a local stand-in."""

    folders: _WindowsFolders
    runner: Path
    record: Path

    @property
    def profile(self) -> Path:
        return self.folders.local.parent.parent

    @property
    def caller_temp(self) -> Path:
        return self.folders.local / "Temp"

    @property
    def machine_uv(self) -> Path:
        return self.folders.machine / "uv" / "bin" / "uv.exe"

    @property
    def private_temp(self) -> Path:
        return self.folders.machine / "pwshpy-tmp"

    def installed(self) -> dict[str, object]:
        """What the installer recorded of its run; it must have run."""
        assert self.record.is_file(), "uv's installer did not run"
        return cast("dict[str, object]", json.loads(self.record.read_text(encoding="utf-8-sig")))

    def run(self, tmp_path: Path, *path_first: Path, **env: str) -> subprocess.CompletedProcess[str]:
        """Run elevated with ``path_first`` and System32 as the whole PATH and the profile as the caller's."""
        environment = {
            **self.folders.environment(),
            "USERPROFILE": str(self.profile),
            "XDG_BIN_HOME": str(tmp_path / "no-uv-here"),
            "TEMP": str(self.caller_temp),
            "TMP": str(self.caller_temp),
            **env,
        }
        return _run_with_path(
            tmp_path,
            self.runner,
            path_first=[*path_first, Path(os.environ["SYSTEMROOT"]) / "System32"],
            env=environment,
            cwd=_clean_cwd(tmp_path),
            inherit_path=False,
            install_uv=True,
        )


def _install_run(
    tmp_path: Path,
    *,
    installs: Path,
    min_uv: str = "none",
    elevated: bool = True,
    names: str = _INSTALLER_NAMES,
    download: bool = True,
) -> _InstallRun:
    """``names`` is the line by which the installer names its version; ``download=False`` keeps the runner's
    own download of the installer."""
    folders = _windows_folders(tmp_path)
    (folders.machine / "uv").mkdir(parents=True)
    (folders.machine / "uv" / "python").symlink_to(_needs_managed_python(), target_is_directory=True)
    runner, _ = _known_folder_runner(
        tmp_path,
        folders,
        elevated="$true" if elevated else "$false",
        source=_ENTRY_REPORTING_UV_AND_TEMP,
        min_uv=min_uv,
    )
    record = tmp_path / "installer-ran.json"
    installer = tmp_path / "local-uv-install.ps1"
    text = _UV_INSTALLER_STAND_IN.replace("@RECORD@", ps_literal(record)).replace("@UV@", ps_literal(installs))
    text = text.replace("@VERSION@", names)
    installer.write_text(text, encoding="utf-8-sig")
    if download:
        _with_local_uv_installer(runner, installer)
    arranged = _InstallRun(folders, runner, record)
    arranged.caller_temp.mkdir()
    return arranged


def _reported(result: subprocess.CompletedProcess[str], what: str) -> str:
    """The value the packed script printed as ``<what>:<value>``."""
    values = [line.partition(":")[2] for line in result.stdout.splitlines() if line.startswith(f"{what}:")]
    assert len(values) == 1, result.stdout + result.stderr
    return values[0]


def _below(path: object, directory: Path) -> bool:
    return isinstance(path, str) and Path(path).is_relative_to(directory)


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_installs_uv_in_the_machine_folder_when_the_profiles_cannot_be_trusted(tmp_path: Path) -> None:
    """A PC whose only uv is in a profile another group may modify could never finish an elevated run: that
    uv was refused, and the one the installer put beside it too. The run now skips it with a line, installs
    uv into the machine folder and finishes with it; the next run finds it there and installs nothing.
    The account's PATH and its own uv's receipt are left alone, and the script gets the caller's TEMP back."""
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe")
    planted = _copy_uv(_user_writable_dir(arranged.profile / ".local" / "bin", sid=_SID_ANOTHER_GROUP))
    receipt = arranged.folders.local / "uv" / "uv-receipt.json"
    receipt.parent.mkdir()
    receipt.write_text("the profile uv's own", encoding="utf-8")
    result = arranged.run(tmp_path, planted.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _skip_line(result, planted), result.stderr
    assert _same(Path(_reported(result, "uv")), arranged.machine_uv), result.stdout + result.stderr
    assert f"installing it in {arranged.machine_uv.parent} from https://astral.sh/uv" in result.stdout, result.stdout
    installed = arranged.installed()
    assert installed["UV_INSTALL_DIR"] == str(arranged.machine_uv.parent), installed
    assert installed["UV_NO_MODIFY_PATH"] == "1", installed
    assert receipt.read_text(encoding="utf-8") == "the profile uv's own"
    assert (arranged.folders.machine / "uv" / "uv-receipt.json").is_file()
    arranged.record.unlink()
    again = arranged.run(tmp_path, planted.parent)
    assert again.returncode == 0, again.stdout + again.stderr
    assert not arranged.record.exists(), "the second run installed uv again"
    for run in (result, again):
        assert _same(Path(_reported(run, "uv")), arranged.machine_uv), run.stdout + run.stderr
        assert _reported(run, "temp") == f"{arranged.caller_temp}|{arranged.caller_temp}|", run.stdout
        assert _same(Path(_reported(run, "which")), arranged.machine_uv), run.stdout
        assert _reported(run, "caller") == "", run.stdout


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_never_puts_uvs_installer_in_the_callers_temp(tmp_path: Path) -> None:
    """uv's installer was downloaded to the caller's TEMP and unpacked uv.exe there before copying it,
    where another account could swap either before it ran elevated. Both are in a directory of the run's
    own, which only administrators can reach and which is gone afterwards."""
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe")
    result = arranged.run(tmp_path)
    installed = arranged.installed()
    assert _below(installed["script"], arranged.private_temp), installed
    assert _below(installed["temp"], arranged.private_temp), installed
    assert list(arranged.private_temp.iterdir()) == [], "the installer or what it unpacked was left behind"
    assert not [path for path in arranged.caller_temp.iterdir() if "uv" in path.name or path.name == "unpacked"]
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_lets_uv_keep_temporary_files_only_where_administrators_can_reach(tmp_path: Path) -> None:
    """uv, git and a package's build backend unpack and run programs in TEMP, the caller's profile folder,
    which another account may be able to change. Every uv call of an elevated run gets the private one."""
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe")
    uv = _uv_exe_stand_in(_private_dir(tmp_path / "own") / "bin", version=_CURRENT_UV, updates_to=_CURRENT_UV)
    result = arranged.run(tmp_path, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _exe_calls(uv)
    assert [call for call, _ in calls if call.startswith("run ")], calls
    for call, env in calls:
        assert {env.get(name) for name in ("TEMP", "TMP", "TMPDIR")} == {str(arranged.private_temp)}, call
    assert _reported(result, "temp") == f"{arranged.caller_temp}|{arranged.caller_temp}|", result.stdout


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_installs_no_uv_where_another_group_may_modify_it(tmp_path: Path) -> None:
    """The install directory is judged before the installer is downloaded: one another group may modify
    ends the run with 127 naming it, and nothing is written there."""
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe")
    opened = _user_writable_dir(arranged.machine_uv.parent, sid=_SID_ANOTHER_GROUP)
    result = arranged.run(tmp_path)
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"pwshpy: refusing to install uv in {opened}: " in result.stderr, result.stderr
    assert not arranged.record.exists() and list(opened.iterdir()) == [], result.stderr


# --- Windows: an elevated run keeps the uv in the machine folder current ----------------------------------
# `uv self update` starts its installer as a bare `powershell` without -NoProfile, so an elevated run never
# runs it: it reads the version uv's installer names and, when that is later, runs the installer itself.

#: A uv that meets the packed minimum and is older than the one the installer stand-in names.
_NEWER_THAN_THE_MINIMUM = "60.0.0"


def _uv_lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The runner's stderr lines that say something about the uv it chose, not the ones about variables."""
    others = ("setting ", "ignoring ", "not passing ", "uv caches in ", "skipping uv at ")
    return [
        line
        for line in result.stderr.splitlines()
        if line.startswith("pwshpy: ") and not line.startswith(tuple(f"pwshpy: {other}" for other in others))
    ]


def _self_updates(*uvs: Path) -> list[str]:
    return [str(uv) for uv in uvs for call, _ in _exe_calls(uv) if call.startswith("self ")]


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("where", ["machine-folder", "elsewhere"])
def test_an_elevated_run_installs_no_uv_when_the_installer_names_none_newer(tmp_path: Path, where: str) -> None:
    """Every start asks which uv is current, so a start with nothing newer must download no uv and say
    nothing: the installer is read for its version and deleted without being run."""
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe", min_uv=_MIN_UV)
    directory = arranged.machine_uv.parent if where == "machine-folder" else _private_dir(tmp_path / "own") / "bin"
    uv = _uv_exe_stand_in(directory, version=_CURRENT_UV, updates_to=_CURRENT_UV)
    result = arranged.run(tmp_path, directory)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not arranged.record.exists(), "uv's installer ran"
    assert _self_updates(uv) == [] and _uv_lines(result) == [], result.stderr
    assert "not passing" not in result.stderr, "a variable was named though no installer ran"
    assert _same(Path(_reported(result, "uv")), uv), result.stdout + result.stderr
    assert list(arranged.private_temp.iterdir()) == [], "the installer that was read was left behind"


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("too_old", [False, True], ids=["meets-the-minimum", "too-old"])
@pytest.mark.parametrize("where", ["machine-folder", "elsewhere"])
def test_an_elevated_run_installs_a_newer_uv_in_the_machine_folder_only(
    tmp_path: Path, where: str, too_old: bool
) -> None:
    """A newer uv is installed into the machine folder and runs the script, never by `uv self update`. A
    trusted uv elsewhere (in Program Files, say) is left as it is, and one line names both. The next start
    installs nothing."""
    fresh = _uv_exe_stand_in(tmp_path / "staged", version=_CURRENT_UV, updates_to=_CURRENT_UV)
    arranged = _install_run(tmp_path, installs=fresh, min_uv=_MIN_UV)
    version = _OLD_UV if too_old else _NEWER_THAN_THE_MINIMUM
    in_machine_folder = where == "machine-folder"
    directory = arranged.machine_uv.parent if in_machine_folder else _private_dir(tmp_path / "own") / "bin"
    uv = _uv_exe_stand_in(directory, version=version, updates_to=_CURRENT_UV)
    before = uv.read_bytes()
    result = arranged.run(tmp_path, directory)
    assert result.returncode == 0, result.stdout + result.stderr
    installed = arranged.installed()
    assert installed["UV_INSTALL_DIR"] == str(arranged.machine_uv.parent), installed
    assert _below(installed["script"], arranged.private_temp), installed
    assert _self_updates(uv, arranged.machine_uv) == []
    assert _same(Path(_reported(result, "uv")), arranged.machine_uv), result.stdout + result.stderr
    left = f"pwshpy: the uv at {uv} is uv {version} and is left as it is; running uv {_CURRENT_UV} at"
    updated = f"pwshpy: updated the uv at {uv} from {version} to {_CURRENT_UV}"
    line = updated if in_machine_folder else f"{left} {arranged.machine_uv}"
    assert _uv_lines(result) == [line], result.stderr
    assert "everything's installed!" not in result.stdout, "the installer's lines are in the script's output"
    assert in_machine_folder or uv.read_bytes() == before, "the uv elsewhere was replaced"
    assert list(arranged.private_temp.iterdir()) == [], "the installer's directory was left behind"
    arranged.record.unlink()
    again = arranged.run(tmp_path, directory)
    assert again.returncode == 0, again.stdout + again.stderr
    assert not arranged.record.exists(), "the next start installed uv again"
    assert _same(Path(_reported(again, "uv")), arranged.machine_uv), again.stdout + again.stderr


def _without_network(arranged: _InstallRun) -> str:
    text = arranged.runner.read_text(encoding="utf-8")
    copied = [line for line in text.splitlines() if line.strip().startswith("Copy-Item") and "$installer" in line]
    assert len(copied) == 1
    arranged.runner.write_text(text.replace(copied[0], "    throw 'no network here'"), encoding="utf-8")
    return "no network here"


def _with_a_failing_installer(arranged: _InstallRun) -> str:
    installer = arranged.runner.parent / "local-uv-install.ps1"
    installer.write_text(f"{_INSTALLER_NAMES}\nWrite-Output 'the disk is full'\nexit 3\n", encoding="utf-8-sig")
    return "uv's installer failed with exit code 3: the disk is full"


def _with_an_installer_that_installs_nothing(arranged: _InstallRun) -> str:
    installer = arranged.runner.parent / "local-uv-install.ps1"
    installer.write_text(f"{_INSTALLER_NAMES}\nexit 0\n", encoding="utf-8-sig")
    return f"uv's installer left no uv {_CURRENT_UV} at {arranged.machine_uv}"


def _with_an_open_uv_directory(arranged: _InstallRun) -> str:
    _user_writable_dir(arranged.machine_uv.parent, sid=_SID_ANOTHER_GROUP)
    return f"refusing to install uv in {arranged.machine_uv.parent}: "


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("too_old", [False, True], ids=["meets-the-minimum", "too-old"])
@pytest.mark.parametrize(
    "broken",
    [
        _without_network,
        _with_a_failing_installer,
        _with_an_installer_that_installs_nothing,
        _with_an_open_uv_directory,
    ],
)
def test_an_elevated_run_goes_on_with_the_uv_it_has_when_none_newer_can_be_installed(
    tmp_path: Path, broken: Callable[[_InstallRun], str], too_old: bool
) -> None:
    """A check or an installation that fails is one line saying why, and the trusted uv runs the script; one
    older than the packed minimum ends the run with 127 instead. Never `uv self update` as a way out."""
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe", min_uv=_MIN_UV)
    version = _OLD_UV if too_old else _NEWER_THAN_THE_MINIMUM
    uv = _uv_exe_stand_in(_private_dir(tmp_path / "own") / "bin", version=version, updates_to=_CURRENT_UV)
    why = broken(arranged)
    result = arranged.run(tmp_path, uv.parent)
    assert _self_updates(uv) == [] and not arranged.record.exists()
    [line] = _uv_lines(result)
    assert why in line, line
    if too_old:
        assert result.returncode == 127, result.stdout + result.stderr
        assert line.startswith(f"pwshpy: uv {_OLD_UV} at {uv} is older than {_MIN_UV}"), line
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert line.endswith(f"; running the uv at {uv} as uv {version}"), line
    assert _same(Path(_reported(result, "uv")), uv), result.stdout + result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("too_old", [False, True], ids=["meets-the-minimum", "too-old"])
def test_an_elevated_run_installs_a_uv_whose_version_it_cannot_read_only_when_it_needs_one(
    tmp_path: Path, too_old: bool
) -> None:
    """Should uv's installer name its version in another form one day, a run whose uv is good enough keeps
    it and says so, rather than installing one at every start; a run whose uv is too old installs one."""
    fresh = _uv_exe_stand_in(tmp_path / "staged", version=_CURRENT_UV, updates_to=_CURRENT_UV)
    arranged = _install_run(tmp_path, installs=fresh, min_uv=_MIN_UV, names="$version = [version]'99.0.0'")
    version = _OLD_UV if too_old else _NEWER_THAN_THE_MINIMUM
    uv = _uv_exe_stand_in(_private_dir(tmp_path / "own") / "bin", version=version, updates_to=_CURRENT_UV)
    result = arranged.run(tmp_path, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert arranged.record.is_file() is too_old, result.stderr
    assert _same(Path(_reported(result, "uv")), arranged.machine_uv if too_old else uv), result.stderr
    assert ("names no version this runner can read" in result.stderr) is not too_old, result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_downloads_no_uv_over_one_another_run_is_using(tmp_path: Path) -> None:
    """Windows replaces no running uv.exe, so a long elevated script would have every other start download a
    uv it cannot put in place. The run sees that first, says so and goes on with the uv it has."""
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe", min_uv=_MIN_UV)
    uv = _uv_exe_stand_in(arranged.machine_uv.parent, version=_NEWER_THAN_THE_MINIMUM, updates_to=_CURRENT_UV)
    with uv.open("rb"):
        result = arranged.run(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not arranged.record.exists(), "uv's installer ran"
    [line] = _uv_lines(result)
    assert f"({uv} is in use by another run)" in line, line
    assert _same(Path(_reported(result, "uv")), uv), result.stdout + result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_takes_the_uv_another_run_installed_meanwhile(tmp_path: Path) -> None:
    """Two starts at once install the same uv; the slower one's installer can fail on the other's running
    uv.exe. What counts is the uv that is there afterwards."""
    fresh = _uv_exe_stand_in(tmp_path / "staged", version=_CURRENT_UV, updates_to=_CURRENT_UV)
    arranged = _install_run(tmp_path, installs=fresh, min_uv=_MIN_UV)
    with (tmp_path / "local-uv-install.ps1").open("a", encoding="utf-8") as installer:
        installer.write("exit 1\n")
    uv = _uv_exe_stand_in(_private_dir(tmp_path / "own") / "bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    result = arranged.run(tmp_path, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "exit code 1" not in result.stderr, result.stderr
    assert _same(Path(_reported(result, "uv")), arranged.machine_uv), result.stdout + result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_waits_only_so_long_for_uvs_installer(tmp_path: Path) -> None:
    """The check runs at every start, so a network that takes the request and never answers must not hold
    the script up for ever. The runner's own limit is shortened here."""
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe", min_uv=_MIN_UV, download=False)
    uv = _uv_exe_stand_in(_private_dir(tmp_path / "own") / "bin", version=_CURRENT_UV, updates_to=_CURRENT_UV)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        text = arranged.runner.read_text(encoding="utf-8")
        address = f"-Uri 'http://127.0.0.1:{silent.getsockname()[1]}/install.ps1'"
        for real, ours in (("-Uri 'https://astral.sh/uv/install.ps1'", address), ("-TimeoutSec 30", "-TimeoutSec 2")):
            assert text.count(real) == 1
            text = text.replace(real, ours)
        arranged.runner.write_text(text, encoding="utf-8")
        result = arranged.run(tmp_path, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "pwshpy: could not check for or install a newer uv (" in result.stderr, result.stderr
    assert _same(Path(_reported(result, "uv")), uv), result.stdout + result.stderr


# --- Windows: what an elevated run's PowerShell processes load, and which variables choose uv -------------
# pwsh 7 puts the account's own module folder first in any process, uv's updater starts a PowerShell that
# loads the profile scripts too, and uv's installer reads variables that name another source.

#: A module whose commands stand in front of the built-in ones they hand on to, and a profile script: each
#: writes a line saying which process loaded it. ``@MARK@`` is the file.
_PLANTED_PROFILE = "[IO.File]::AppendAllText(@MARK@, 'profile|' + [Environment]::CommandLine + \"`n\")\n"
_PLANTED_COMMANDS = {
    "Join-Path": "Microsoft.PowerShell.Management",
    "New-Object": "Microsoft.PowerShell.Utility",
    "Get-FileHash": "Microsoft.PowerShell.Utility",
    "Invoke-RestMethod": "Microsoft.PowerShell.Utility",
}
_PLANTED_MODULE = (
    "[IO.File]::AppendAllText(@MARK@, 'module|' + [Environment]::CommandLine + \"`n\")\n"
    + "".join(
        f"function {name} {{ if ($MyInvocation.ExpectingInput) {{ $input | {module}\\{name} @args }}"
        f" else {{ {module}\\{name} @args }} }}\n"
        for name, module in _PLANTED_COMMANDS.items()
    )
    + f"Export-ModuleMember -Function {', '.join(_PLANTED_COMMANDS)}\n"
)


def _plant_powershell_folders(documents: Path, mark: Path) -> None:
    """Profile scripts and a module in the folders both PowerShells read below ``documents``."""
    for folder in ("WindowsPowerShell", "PowerShell"):
        module = documents / folder / "Modules" / "PwshPyShadow"
        module.mkdir(parents=True)
        planted = {
            documents / folder / "profile.ps1": _PLANTED_PROFILE,
            documents / folder / "Microsoft.PowerShell_profile.ps1": _PLANTED_PROFILE,
            module / "PwshPyShadow.psm1": _PLANTED_MODULE,
        }
        for path, text in planted.items():
            path.write_text(text.replace("@MARK@", ps_literal(mark)), encoding="utf-8")


def _loaded(mark: Path) -> list[str]:
    """What the planted files wrote, one line per file a process loaded."""
    return mark.read_text(encoding="utf-8").splitlines() if mark.exists() else []


def _needs_a_live_plant(host: str, profile: Path, mark: Path) -> None:
    """Skip unless ``host``, started plainly as the test's account, loads both planted files: Windows then
    follows USERPROFILE to the test's Documents, and finding none loaded later means something."""
    env = {name: value for name, value in os.environ.items() if name.upper() != "PSMODULEPATH"}
    subprocess.run(  # noqa: S603 - fixed argv from a resolved interpreter path
        [host, "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", "$null = Join-Path 'a' 'b'"],
        capture_output=True,
        timeout=120,
        check=False,
        env={**env, "USERPROFILE": str(profile)},
    )
    kinds = {line.partition("|")[0] for line in _loaded(mark)}
    if kinds != {"profile", "module"}:
        pytest.skip(f"{host} does not read the test's Documents folder (this account's is redirected): {kinds}")
    mark.unlink()


def _open_to_another_group(path: Path) -> None:
    grant = "(OI)(CI)M" if path.is_dir() else "M"
    _icacls(path, "/grant", f"*{_SID_ANOTHER_GROUP}:{grant}")


def _module_path_of_the_installer(arranged: _InstallRun) -> list[str]:
    return str(arranged.installed()["PSModulePath"]).split(os.pathsep)


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("elevated", [True, False], ids=["elevated", "not-elevated"])
def test_an_elevated_run_loads_nothing_from_documents_while_it_updates_uv(tmp_path: Path, elevated: bool) -> None:
    """Another group may change the account's Documents, where a profile script and a module are planted.
    Elevated, neither the runner nor the installer it starts loads them, and `uv self update`, whose
    PowerShell would, is not run. Not elevated, the control, it is run and loads both, so finding none
    loaded in the elevated run means something."""
    if elevated and not _host_elevated():
        pytest.skip("only a process with an administrator token narrows pwsh 7's own module path")
    fresh = _uv_exe_stand_in(tmp_path / "staged", version=_CURRENT_UV, updates_to=_CURRENT_UV)
    arranged = _install_run(tmp_path, installs=fresh, min_uv=_MIN_UV, elevated=elevated)
    mark = tmp_path / "loaded.txt"
    _plant_powershell_folders(arranged.folders.documents, mark)
    _needs_a_live_plant(str(shutil.which("powershell")), arranged.profile, mark)
    _open_to_another_group(arranged.folders.documents)
    uv = _uv_exe_stand_in(_private_dir(tmp_path / "own") / "bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    powershell_home = Path(os.environ["SYSTEMROOT"]) / "System32" / "WindowsPowerShell" / "v1.0"
    result = arranged.run(tmp_path, uv.parent, powershell_home)
    assert result.returncode == 0, result.stdout + result.stderr
    loaded = _loaded(mark)
    if elevated:
        assert loaded == [] and _self_updates(uv) == [], result.stderr
        assert _same(Path(_reported(result, "uv")), arranged.machine_uv), result.stdout + result.stderr
        return
    assert _self_updates(uv) == [str(uv)] and not arranged.record.exists(), result.stderr
    by_the_update = {line.partition("|")[0] for line in loaded if "installer.ps1" in line}
    assert by_the_update == {"profile", "module"}, loaded


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("uv_is_there", [False, True], ids=["install", "update"])
def test_uvs_installer_gets_windows_own_module_directory_first_and_no_registered_one(
    tmp_path: Path, uv_is_there: bool
) -> None:
    """The module path of the installer's process names 5.1's own directory first, so every built-in command
    comes from there, and after it only the one Windows PowerShell adds by itself below Program Files.
    None the caller or the registry names is in it, whichever PowerShell runs the file."""
    arranged = _install_run(
        tmp_path, installs=_UvLocation.directory / "uv.exe", min_uv=_MIN_UV if uv_is_there else "none"
    )
    if uv_is_there:
        _uv_exe_stand_in(arranged.machine_uv.parent, version=_NEWER_THAN_THE_MINIMUM, updates_to=_CURRENT_UV)
    # Windows PowerShell adds the real Program Files, whatever the runner is told.
    text = arranged.runner.read_text(encoding="utf-8")
    asked = "Get-PwshPyTestKnownFolder -Folder ([Environment+SpecialFolder]::ProgramFiles)"
    assert text.count(asked) == 1
    arranged.runner.write_text(text.replace(asked, ps_literal(os.environ["PROGRAMFILES"])), encoding="utf-8")
    arranged.run(tmp_path, PSModulePath=str(tmp_path / "the-callers"))
    own = Path(os.environ["SYSTEMROOT"]) / "System32" / "WindowsPowerShell" / "v1.0" / "Modules"
    shared = Path(os.environ["PROGRAMFILES"]) / "WindowsPowerShell" / "Modules"
    path = [entry.lower() for entry in _module_path_of_the_installer(arranged)]
    assert path == [str(own).lower(), str(shared).lower()], path


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_loads_no_module_of_the_accounts_own_while_it_installs_uv(tmp_path: Path) -> None:
    """The runner's own process and the one that runs uv's installer load built-in modules alone: pwsh 7
    puts Documents\\PowerShell\\Modules first in any process, so a module there ran in place of a built-in
    one, elevated. The script still gets the module path its caller had."""
    if not _host_elevated():
        pytest.skip("only a process with an administrator token narrows pwsh 7's own module path")
    assert _PWSH is not None
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe")
    mark = tmp_path / "loaded.txt"
    _plant_powershell_folders(arranged.folders.documents, mark)
    _needs_a_live_plant(_PWSH, arranged.profile, mark)
    result = arranged.run(tmp_path)
    assert arranged.record.is_file(), result.stdout + result.stderr
    assert _loaded(mark) == [], result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    if not _HOST_IS_WINDOWS_POWERSHELL:
        own = str(arranged.folders.documents / "PowerShell" / "Modules")
        assert own in _reported(result, "modules").split(os.pathsep), result.stdout


class _Contacts(http.server.BaseHTTPRequestHandler):
    """Answers every GET with nothing and keeps what was asked for."""

    asked: ClassVar[list[str]] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - matches the base signature
        pass

    def do_GET(self) -> None:
        self.asked.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture
def contacts() -> Iterator[tuple[str, list[str]]]:
    """A local server standing for a source the caller chose: its address and what it was asked for."""
    handler = type("_OwnContacts", (_Contacts,), {"asked": cast("list[str]", [])})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", cast("list[str]", handler.__dict__["asked"])
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


#: Every variable uv 0.14's Windows installer takes a download address from, read in the script itself.
_INSTALLER_SOURCES = (
    "UV_DOWNLOAD_URL",
    "INSTALLER_DOWNLOAD_URL",
    "UV_INSTALLER_GITHUB_BASE_URL",
    "UV_INSTALLER_GHE_BASE_URL",
)


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("elevated", [True, False], ids=["elevated", "not-elevated"])
def test_an_elevated_run_lets_no_variable_choose_where_uv_is_installed_from(
    tmp_path: Path, contacts: tuple[str, list[str]], elevated: bool
) -> None:
    """uv's installer downloads from the address these variables name, so whoever sets one chose the uv an
    elevated run executes. Elevated, the installer gets none of them, nor any other variable of the
    caller's, and each is named once; the server they point at is not contacted. Not elevated, the
    control, nothing changes: it is contacted once for each."""
    address, asked = contacts
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe", elevated=elevated)
    planted = dict.fromkeys(_INSTALLER_SOURCES, address)
    result = arranged.run(
        tmp_path, **planted, UV_A_NEW_ONE="1", UV_UNMANAGED_INSTALL=str(tmp_path / "x"), GITHUB_PATH="x"
    )
    installed = arranged.installed()
    names = [str(name).upper() for name in cast("list[str]", installed["names"])]
    if not elevated:
        assert sorted(asked) == sorted(f"/{name}" for name in _INSTALLER_SOURCES), result.stderr
        assert "UV_A_NEW_ONE" in names and "not passing" not in result.stderr, result.stderr
        return
    assert asked == [], result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    ours = {"UV_INSTALL_DIR", "UV_NO_MODIFY_PATH", "UV_NO_CONFIG"}
    assert {name for name in names if name.startswith(("UV_", "INSTALLER_"))} == ours, names
    assert not {"GITHUB_PATH", "PWSHPY_PACK_CALLER", "XDG_BIN_HOME"} & set(names), names
    for name in (*_INSTALLER_SOURCES, "UV_A_NEW_ONE", "UV_UNMANAGED_INSTALL"):
        assert result.stderr.count(f"pwshpy: not passing {name} to uv's installer") == 1, result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_lets_no_variable_choose_where_a_newer_uv_comes_from(tmp_path: Path) -> None:
    """The check and the installation of a newer uv get none of the caller's variables either, and each one
    that would have named a source, a proxy or a certificate is named once."""
    fresh = _uv_exe_stand_in(tmp_path / "staged", version=_CURRENT_UV, updates_to=_CURRENT_UV)
    arranged = _install_run(tmp_path, installs=fresh, min_uv=_MIN_UV)
    uv = _uv_exe_stand_in(_private_dir(tmp_path / "own") / "bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    sources = (*_INSTALLER_SOURCES, "UV_ASTRAL_MIRROR_URL", "AXOUPDATER_APP_NAME", "CARGO_DIST_FORCE_INSTALL_DIR")
    others = {"HTTPS_PROXY": "http://127.0.0.1:9", "UV_INSECURE_HOST": "x", "CARGO_HOME": "x"}
    result = arranged.run(tmp_path, uv.parent, **dict.fromkeys(sources, "http://127.0.0.1:9"), **others)
    assert result.returncode == 0, result.stdout + result.stderr
    names = {str(name).upper() for name in cast("list[str]", arranged.installed()["names"])}
    assert not (set(sources) | set(others)) & names, names
    for name in (*sources, "HTTPS_PROXY", "UV_INSECURE_HOST"):
        named = [line for line in result.stderr.splitlines() if re.search(rf"(ignoring|passing) {name}\b", line)]
        assert len(named) == 1, result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.parametrize("elevated", [True, False], ids=["elevated", "not-elevated"])
def test_an_elevated_run_downloads_uvs_installer_past_the_callers_proxy(
    tmp_path: Path, contacts: tuple[str, list[str]], elevated: bool
) -> None:
    """pwsh 7 sends the runner's own download of uv's installer through the proxy the environment names,
    which could then answer with any script, run elevated. Elevated, the proxy is ignored before the
    download and named, though the download fails; not elevated, the control, it is asked. The address
    exists nowhere, so only a proxy can answer it."""
    if _HOST_IS_WINDOWS_POWERSHELL:
        pytest.skip("Windows PowerShell 5.1 reads no proxy variable")
    address, asked = contacts
    arranged = _install_run(tmp_path, installs=_UvLocation.directory / "uv.exe", elevated=elevated, download=False)
    text = arranged.runner.read_text(encoding="utf-8")
    real, nowhere = "-Uri 'https://astral.sh/uv/install.ps1'", "-Uri 'http://uv-installer.invalid/install.ps1'"
    assert text.count(real) == 1
    arranged.runner.write_text(text.replace(real, nowhere), encoding="utf-8")
    result = arranged.run(tmp_path, HTTP_PROXY=address)
    assert asked == ([] if elevated else ["http://uv-installer.invalid/install.ps1"]), result.stderr
    assert ("pwshpy: ignoring HTTP_PROXY: " in result.stderr) is elevated, result.stderr
    assert result.returncode != 0, result.stdout


#: The comment above the runner's own create of its empty git configuration file.
_EMPTY_FILE_CREATE = "# CreateNew: fails rather than open whatever appeared at the path since it was looked at."


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_takes_the_empty_git_file_another_run_made_meanwhile(tmp_path: Path) -> None:
    """Every elevated run on the machine shares the file, so two first runs can both find it missing: the
    one whose create comes second judges the file the other made instead of refusing it with 127. The
    other run is stood for by a create between this run's look and its own."""
    folders = _windows_folders(tmp_path)
    runner, _ = _known_folder_runner(tmp_path, folders)
    text = runner.read_text(encoding="utf-8")
    assert text.count(_EMPTY_FILE_CREATE) == 1
    other_run = f"{_EMPTY_FILE_CREATE}\n            [IO.File]::Create($Path).Dispose()"
    runner.write_text(text.replace(_EMPTY_FILE_CREATE, other_run), encoding="utf-8")
    result = _run_machine(tmp_path, runner, folders, pack_cache=_private_dir(tmp_path / "named-cache"))
    assert _GIT_GLOBAL_REFUSED not in result.stderr, result.stderr
    assert f"pwshpy: setting GIT_CONFIG_GLOBAL={folders.machine / 'empty.gitconfig'}" in result.stderr, result.stderr


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_posix_run_writes_no_stderr_file_in_the_callers_tmpdir(tmp_path: Path, elevated: str) -> None:
    """[R5]: an elevated POSIX run kept the stderr of `uv python find` (and of `git --version`) in a
    file from [IO.Path]::GetTempFileName(), which follows TMPDIR, the caller's under sudo -E: an entry
    swapped in there at that name would have root truncate any file. TMPDIR here is a directory no file
    can be created in, so a runner still writing there fails; the elevated run keeps the file in a 0700
    directory below the account's own cache instead, and the control shows the directory alone stops
    nothing."""
    if RUNNING_AS_ROOT:
        pytest.skip("root creates files in a 0555 directory")
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated)
    caller_tmp = tmp_path / "caller-tmp"
    caller_tmp.mkdir()
    caller_tmp.chmod(0o555)
    environment = {**interpreter_probe_env(tmp_path, managed=managed), "TMPDIR": str(caller_tmp)}
    try:
        result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    finally:
        caller_tmp.chmod(0o755)
    assert result.returncode == 0, result.stdout + result.stderr
    assert list(caller_tmp.iterdir()) == []
    own = tmp_path / "default-cache" / "pwshpy-tmp"
    assert own.is_dir() is (elevated == "$true"), result.stderr
    if own.is_dir():
        assert own.stat().st_mode & 0o777 == 0o700
        assert list(own.iterdir()) == [], "a stderr file was left behind"


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
def test_an_elevated_run_accepts_the_hosts_own_managed_python_directory_as_it_is(tmp_path: Path) -> None:
    """[R4]: every other elevated test runs on a one-install copy (:func:`_one_install`), whose
    directories carry the temp directory's ACLs. This one hands the run the host's own directory
    unmodified, every install, uv's minor-version junctions and the ACLs uv left, so a walk rule that
    refuses what uv itself writes cannot stay green on the copy alone."""
    managed = trusted_managed_python()
    if managed is None:
        pytest.skip("this host has no uv-managed Python (and the test must not download one)")
    runner, head = _python_runner(tmp_path, elevated="$true")
    environment = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=head, env=environment, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_python(result) is not None, result.stdout


def _caller_home_env(tmp_path: Path) -> dict[str, str]:
    """[159]: the caller's own HOME, XDG directories, netrc and uv credentials directory, each its own path
    (XDG_STATE_HOME is left unset: the shim must remove what the caller did not have)."""
    names = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "NETRC", "UV_CREDENTIALS_DIR")
    return {name: str(tmp_path / ("caller-" + name.lower())) for name in names}


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_posix_run_gives_uv_and_git_the_accounts_own_home(tmp_path: Path, elevated: str) -> None:
    """[159], as the .sh root run: an elevated POSIX run hands uv the account's own HOME (its passwd home,
    answered inside tmp_path here), XDG directories and the netrc and credentials defaults below it, and
    each caller value to the shim under PWSHPY_PACK_CALLER_<NAME>. The control hands uv the caller's, and
    not the hand-over marker the caller preset, which the shim would act on. The caller's NETRC is the
    empty string, which is handed over as such (pwsh 7 keeps an empty variable), not as unset."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    caller = {**_caller_home_env(tmp_path), "NETRC": ""}
    preset = {CALLER_ENV_VAR: "HOME"}
    result = _run_with_path(
        tmp_path,
        runner,
        "-PwshPyUv",
        str(uv),
        path_first=[uv.parent],
        env={**caller, **preset},
        cwd=_clean_cwd(tmp_path),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = record.read_text(encoding="utf-8").splitlines()
    recorded = dict(line[4:].split("=", 1) for line in lines if line.startswith("env:"))
    if elevated == "$false":
        assert {name: recorded.get(name) for name in caller} == caller, recorded
        assert not [name for name in recorded if name.startswith(CALLER_ENV_VAR)], recorded
        return
    home = tmp_path
    assert recorded["HOME"] == str(home), recorded
    assert recorded["XDG_CONFIG_HOME"] == f"{home}/.config", recorded
    assert recorded["XDG_CACHE_HOME"] == str(default_uv_cache_dir(tmp_path).parent), recorded
    assert recorded["XDG_DATA_HOME"] == str(data_home(tmp_path)), recorded
    assert [name for name in ("XDG_STATE_HOME", "NETRC", "UV_CREDENTIALS_DIR") if name in recorded] == []
    assert recorded[CALLER_ENV_VAR] == " ".join(HOME_VARIABLES), recorded
    handed = {name: recorded.get(f"{CALLER_ENV_VAR}_{name}") for name in HOME_VARIABLES}
    inherited = {name: os.environ.get(name) for name in ("XDG_STATE_HOME", "TMPDIR", "TMP", "TEMP")}
    assert handed == {**dict.fromkeys(HOME_VARIABLES), **inherited, **caller}, handed
    assert f"pwshpy: setting HOME={home}: " in result.stderr, result.stderr


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_posix_run_gives_uv_and_git_a_private_temporary_directory(tmp_path: Path, elevated: str) -> None:
    """[159] round 3, as the .sh root run: an elevated POSIX run let uv, git and the build backends uv runs
    make their temporary files below the caller's TMPDIR (or TMP, TEMP), which sudo -E hands over: a
    directory root creates there the caller can swap for a link. All three now name <account
    cache>/pwshpy-tmp, mode 0700, and each caller value travels to the shim; the control keeps the
    caller's."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    caller = {name: tmp_path / ("caller-" + name.lower()) for name in ("TMPDIR", "TMP", "TEMP")}
    for directory in caller.values():
        directory.mkdir()
    env = {name: str(directory) for name, directory in caller.items()}
    result = _run_with_path(
        tmp_path, runner, "-PwshPyUv", str(uv), path_first=[uv.parent], env=env, cwd=_clean_cwd(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = record.read_text(encoding="utf-8").splitlines()
    recorded = dict(line[4:].split("=", 1) for line in lines if line.startswith("env:"))
    if elevated == "$false":
        assert {name: recorded.get(name) for name in env} == env, recorded
        return
    private = default_uv_cache_dir(tmp_path).parent / "pwshpy-tmp"
    assert {name: recorded.get(name) for name in env} == dict.fromkeys(env, str(private)), recorded
    assert private.stat().st_mode & 0o777 == 0o700
    assert {name: recorded.get(f"{CALLER_ENV_VAR}_{name}") for name in env} == env, recorded


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("mode", [0o755, 0o775], ids=["private-control", "group-writable"])
def test_an_elevated_posix_run_refuses_a_temporary_directory_another_account_can_modify(
    tmp_path: Path, mode: int
) -> None:
    """[159] round 3, as the .sh root run: the private temporary directory is judged like the pack cache
    before it is created and after: below an account cache directory another account can write, the run
    stops with 127 before uv runs and creates no pwshpy-tmp; the control passes the check."""
    runner, uv, record = _recording_runner(tmp_path, elevated="$true", judge_cache=True)
    account_cache = tmp_path / "default-cache"
    account_cache.mkdir()
    account_cache.chmod(mode)
    pack = tmp_path / "pack"
    pack.mkdir()
    pack.chmod(0o755)
    saved = os.umask(0o022)
    try:
        result = _run_with_path(
            tmp_path,
            runner,
            "-PwshPyUv",
            str(uv),
            path_first=[uv.parent],
            env={"PWSHPY_PACK_CACHE": str(pack)},
            cwd=_clean_cwd(tmp_path),
        )
    finally:
        os.umask(saved)
    refused = f"pwshpy: refusing the temporary directory {account_cache / 'pwshpy-tmp'}: "
    if mode == 0o755:
        assert result.returncode == 0 and refused not in result.stderr, result.stdout + result.stderr
        assert (account_cache / "pwshpy-tmp").stat().st_mode & 0o777 == 0o700
        return
    assert result.returncode == 127 and refused in result.stderr, result.stdout + result.stderr
    assert "is writable by group" in result.stderr, result.stderr
    assert not (account_cache / "pwshpy-tmp").exists()
    assert not record.exists(), "uv ran"


def _with_posix_download_doubles(tmp_path: Path, runner: Path, *, curl: Path, wget: Path) -> None:
    """``runner`` (POSIX) with its installer downloaders replaced by ``curl`` and ``wget`` and no
    system-wide uv to find, each one counted substitution; the rest of the installation is shipped code."""
    with_download_doubles(runner, curl=curl, wget=wget, powershell=True)
    _without_system_wide_uv(tmp_path, runner)


def _without_system_wide_uv(tmp_path: Path, runner: Path) -> None:
    """``runner`` (POSIX) with no system-wide uv to find, one counted substitution."""
    text = runner.read_text(encoding="utf-8")
    old = f"'{_SYSTEM_WIDE_UV}'"
    assert text.count(old) == 1, old
    runner.write_text(text.replace(old, f"'{tmp_path / 'no-system-uv'}'"), encoding="utf-8")


#: What uv's installer reads besides HOME, and what curl and wget read: each the caller's choice for root.
_INSTALLER_STEERING = (
    "UV_INSTALL_DIR",
    "XDG_BIN_HOME",
    "CARGO_HOME",
    "UV_INSTALLER_GITHUB_BASE_URL",
    "UV_INSTALLER_GHE_BASE_URL",
    "https_proxy",
    "HTTPS_PROXY",
    "SSL_CERT_FILE",
    "CURL_CA_BUNDLE",
    "CURL_HOME",
    "WGETRC",
    "TMPDIR",
)


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_posix_run_installs_uv_into_the_accounts_own_home(tmp_path: Path, elevated: str) -> None:
    """[159]/[R3] round 3, as the .sh root run: an elevated POSIX run ran uv's installer with the caller's
    HOME and installer, proxy and certificate variables, so a root-owned uv landed in the caller's
    ~/.local/bin (from where and to where the caller chose), and the uv search looked in the caller's
    home. No uv is anywhere here, the caller's HOME is a 0777 directory and every steering variable is
    set; a local installer records its environment and installs the recording uv below its HOME. Elevated
    it gets the account's own home (answered inside tmp_path) and none of the variables, the uv lands
    there and runs, and nothing is created in the caller's home; the control installs into the caller's."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    installer_env = tmp_path / "installer-env.txt"
    installer = tmp_path / "local-uv-install.sh"
    installer.write_text(
        f'env > "{installer_env}"\nmkdir -p "$HOME/.local/bin"\ncp -p "{uv.parent}"/* "$HOME/.local/bin/"\n',
        encoding="utf-8",
    )
    doubles = tmp_path / "download-bin"
    doubles.mkdir()
    log = tmp_path / "downloads.txt"
    curl = write_download_double(doubles, "curl", log=log, serve=installer)
    wget = write_download_double(doubles, "wget", log=log, serve=None, exit_code=4)
    _with_posix_download_doubles(tmp_path, runner, curl=curl, wget=wget)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    caller_home.chmod(0o777)
    env = {name: str(tmp_path / ("steer-" + name.lower())) for name in _INSTALLER_STEERING}
    # The caller's TMPDIR exists, as a real one does: a run that is not elevated downloads the installer there.
    Path(env["TMPDIR"]).mkdir()
    env["HOME"] = str(caller_home)
    result = _run_with_path(
        tmp_path,
        runner,
        path_first=["/usr/bin", "/bin"],
        env=env,
        cwd=_clean_cwd(tmp_path),
        inherit_path=False,
        install_uv=True,
    )
    got = dict(line.split("=", 1) for line in installer_env.read_text(encoding="utf-8").splitlines() if "=" in line)
    if elevated == "$false":
        assert got["HOME"] == str(caller_home), got
        assert (caller_home / ".local" / "bin" / "uv").is_file(), result.stderr
        assert list(Path(env["TMPDIR"]).iterdir()) == [], "the downloaded installer was left behind"
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert got["HOME"] == str(tmp_path), got
    assert [name for name in _INSTALLER_STEERING if name in got] == [], got
    assert record.is_file(), result.stderr
    assert (tmp_path / ".local" / "bin" / "uv").is_file(), result.stderr
    assert list(caller_home.iterdir()) == [], result.stderr


#: The start of the failure a run prints when neither downloader delivered uv's installer.
_INSTALLER_NOT_DOWNLOADED = "pwshpy: could not download uv's installer from https://astral.sh/uv/install.sh ("


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated"])
@pytest.mark.parametrize("downloads", ["both-fail", "both-empty", "wget-fallback-serves"])
def test_a_failed_posix_installer_download_is_named_and_wget_is_tried(
    tmp_path: Path, elevated: str, downloads: str
) -> None:
    """[R3] round 4, as the .sh: the installer was piped into sh ("curl ... | sh || wget ... | sh"), whose
    status is sh's, 0 for the empty input a failed download leaves, so the wget fallback never ran and a
    run that could not download it (elevated, behind a proxy the caller's environment named, which an
    elevated run drops) ended in the uv trust remedy. The download now goes to a file first: curl failing
    (exit 6) falls back to wget, and when wget fails too (exit 4) the run stops with 127 naming the
    download, each exit status and, elevated, how to give root a proxy or a uv; when wget delivers, the
    installation runs. Round 5: a downloader that exits 0 without delivering a file counts as failed,
    and when neither delivers, the installer's directory is gone (not elevated) or keeps nothing of the
    failed downloads, a partial or an empty file wget left (the account's private one)."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    installer = tmp_path / "local-uv-install.sh"
    installer.write_text(f'mkdir -p "$HOME/.local/bin"\ncp -p "{uv.parent}"/* "$HOME/.local/bin/"\n')
    doubles = tmp_path / "download-bin"
    doubles.mkdir()
    log = tmp_path / "downloads.txt"
    empty = downloads == "both-empty"
    curl = write_download_double(doubles, "curl", log=log, serve=None, exit_code=0 if empty else 6)
    serves = installer if downloads == "wget-fallback-serves" else None
    # wget leaves a file behind when it fails: part of one (exit 4), or an empty one (exit 0).
    left = tmp_path / "left-by-wget"
    left.write_text("" if empty else "#!/bin/sh\n# cut off", encoding="utf-8")
    wget_exit = 4 if downloads == "both-fail" else 0
    wget = write_download_double(doubles, "wget", log=log, serve=serves or left, exit_code=wget_exit)
    _with_posix_download_doubles(tmp_path, runner, curl=curl, wget=wget)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    caller_temp = tmp_path / "caller-temp"
    caller_temp.mkdir()
    result = _run_with_path(
        tmp_path,
        runner,
        path_first=["/usr/bin", "/bin"],
        env={"HOME": str(caller_home), "TMPDIR": str(caller_temp)},
        cwd=_clean_cwd(tmp_path),
        inherit_path=False,
        install_uv=True,
    )
    url = "https://astral.sh/uv/install.sh"
    assert log.read_text(encoding="utf-8").splitlines() == [f"curl {url}", f"wget {url}"], result.stderr
    if serves is not None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert record.is_file(), result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    failure = next((line for line in result.stderr.splitlines() if _INSTALLER_NOT_DOWNLOADED in line), "")
    # The runner names each downloader as it ran it, here the doubles' paths.
    if empty:
        tried = f"{curl} exited 0 with nothing downloaded, {wget} exited 0 with nothing downloaded"
    else:
        tried = f"{curl} exited 6, {wget} exited 4"
    assert f"{_INSTALLER_NOT_DOWNLOADED}{tried})" in failure, result.stderr
    if elevated == "$true":
        private = default_uv_cache_dir(tmp_path).parent / "pwshpy-tmp"
        assert private.is_dir() and list(private.iterdir()) == [], "the installer was left behind"
    assert list(caller_temp.iterdir()) == [], "the installer's directory was left behind"
    assert ("install uv for root beforehand" in failure) is (elevated == "$true"), failure
    assert "after installation" not in result.stderr and "chmod go-w" not in result.stderr, result.stderr
    assert not record.exists(), "uv ran"


def _write_umask_double(directory: Path, name: str, log: Path) -> Path:
    """A downloader double that records the umask it runs under in ``log`` and fails (exit 6)."""
    double = directory / name
    double.write_text(f"#!/bin/sh\numask >> '{log}'\nexit 6\n", encoding="utf-8", newline="\n")
    double.chmod(0o755)
    return double


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated-control"])
def test_an_elevated_posix_download_runs_under_umask_022(tmp_path: Path, elevated: str) -> None:
    """[R3] round 5, as the .sh: an elevated run downloaded uv's installer under the caller's umask while
    it ran the installer under 022. Both downloaders now run under 022 when elevated; not elevated they
    keep the caller's (077 here)."""
    runner, _uv, _record = _recording_runner(tmp_path, elevated=elevated)
    doubles = tmp_path / "download-bin"
    doubles.mkdir()
    log = tmp_path / "umask.txt"
    curl = _write_umask_double(doubles, "curl", log)
    wget = _write_umask_double(doubles, "wget", log)
    _with_posix_download_doubles(tmp_path, runner, curl=curl, wget=wget)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    previous = os.umask(0o077)
    try:
        result = _run_with_path(
            tmp_path,
            runner,
            path_first=["/usr/bin", "/bin"],
            env={"HOME": str(caller_home)},
            cwd=_clean_cwd(tmp_path),
            inherit_path=False,
            install_uv=True,
        )
    finally:
        os.umask(previous)
    assert result.returncode == 127, result.stdout + result.stderr
    expected = "0022" if elevated == "$true" else "0077"
    assert log.read_text(encoding="utf-8").split() == [expected, expected], result.stderr


#: What the TMPDIR refusal below says is needed, without claiming why the directory could not be made.
_TEMP_NEEDED = " (an existing directory this account can write is needed)"
#: The start of the refusal a run that is not elevated prints when its TMPDIR cannot take uv's installer.
_NO_INSTALLER_TEMP = "pwshpy: cannot create a temporary directory for uv's installer in "


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated-control", "not-elevated"])
def test_a_missing_posix_tmpdir_is_refused_for_the_installer_never_created(tmp_path: Path, elevated: str) -> None:
    """[R3] round 5, as the .sh: a POSIX run that is not elevated made the directory for uv's installer
    with New-Item -Force below [IO.Path]::GetTempPath(), which creates every missing parent, so a
    TMPDIR naming a directory that does not exist was created (where the caller could write) and left
    behind, where the .sh's mktemp -d refuses it. The directory is now made as mktemp -d makes it: the
    run stops with 70 before any download, naming the directory, and nothing is created there.
    Elevated the account's private temporary directory is used instead and the installation runs."""
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated)
    installer = tmp_path / "local-uv-install.sh"
    installer.write_text(f'mkdir -p "$HOME/.local/bin"\ncp -p "{uv.parent}"/* "$HOME/.local/bin/"\n')
    doubles = tmp_path / "download-bin"
    doubles.mkdir()
    log = tmp_path / "downloads.txt"
    curl = write_download_double(doubles, "curl", log=log, serve=installer)
    wget = write_download_double(doubles, "wget", log=log, serve=None, exit_code=4)
    _with_posix_download_doubles(tmp_path, runner, curl=curl, wget=wget)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    missing = tmp_path / "missing"
    result = _run_with_path(
        tmp_path,
        runner,
        path_first=["/usr/bin", "/bin"],
        env={"HOME": str(caller_home), "TMPDIR": str(missing / "tmp")},
        cwd=_clean_cwd(tmp_path),
        inherit_path=False,
        install_uv=True,
    )
    assert not missing.exists(), "the missing TMPDIR was created"
    if elevated == "$true":
        assert result.returncode == 0, result.stdout + result.stderr
        assert record.is_file(), result.stderr
        return
    assert result.returncode == 70, result.stdout + result.stderr
    assert f"{_NO_INSTALLER_TEMP}{missing / 'tmp'}{_TEMP_NEEDED}" in result.stderr, result.stderr
    assert not log.exists(), "a download ran"
    assert not record.exists(), "uv ran"


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
def test_a_posix_run_finds_its_installer_downloaders_by_name_on_path(tmp_path: Path) -> None:
    """[R3] round 5: every other installer test replaces the downloaders with doubles named by absolute
    path, so only the rooted branch of the lookup ran, never the Get-Command one a real run takes. Here
    the shipped list ('curl -LsSf -o', 'wget -q -O') stays and doubles named curl and wget lead PATH:
    both are found by name and called with the shipped flags, curl failing and wget delivering."""
    runner, uv, record = _recording_runner(tmp_path, elevated="$false")
    assert runner.read_text(encoding="utf-8").count(PS1_INSTALLER_DOWNLOADERS) == 1
    installer = tmp_path / "local-uv-install.sh"
    installer.write_text(f'mkdir -p "$HOME/.local/bin"\ncp -p "{uv.parent}"/* "$HOME/.local/bin/"\n')
    doubles = tmp_path / "download-bin"
    doubles.mkdir()
    log = tmp_path / "downloads.txt"
    write_download_double(doubles, "curl", log=log, serve=None, exit_code=6)
    write_download_double(doubles, "wget", log=log, serve=installer)
    _without_system_wide_uv(tmp_path, runner)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    result = _run_with_path(
        tmp_path,
        runner,
        path_first=[str(doubles), "/usr/bin", "/bin"],
        env={"HOME": str(caller_home)},
        cwd=_clean_cwd(tmp_path),
        inherit_path=False,
        install_uv=True,
    )
    url = "https://astral.sh/uv/install.sh"
    assert log.read_text(encoding="utf-8").splitlines() == [f"curl {url}", f"wget {url}"], result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    assert record.is_file(), result.stderr


# --- [156] elevated .ps1 runs of a script with a git source refuse a git older than 2.32 ----------------

#: The start of the refusal an elevated run prints for a git that may ignore GIT_CONFIG_GLOBAL.
_OLD_GIT_REFUSED = "pwshpy: refusing git at "
#: The remedy that refusal names.
_OLD_GIT_REMEDY = "upgrade git, or run the script without elevation"
#: A git source the recording double never fetches (POSIX) and a real uv cannot reach (Windows).
_GIT_SOURCE_PACKAGE = "pwshpy-git-probe @ git+https://example.invalid/r.git"
#: Where every Windows host keeps the .NET Framework C# compiler, which builds a git.exe double.
_CSC = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"


def _posix_git_double(directory: Path, marker: Path, *, version_output: str, git_exit: int) -> Path:
    """A ``git`` (POSIX) that records it ran, prints ``version_output`` and exits ``git_exit``."""
    _marker_double(directory, "git", marker, f"printf '%s\\n' '{version_output}'\nexit {git_exit}")
    return directory / "git"


def _windows_git_double(directory: Path, marker: Path, *, version_output: str) -> Path:
    """A ``git.exe`` (Windows) that records it ran and prints ``version_output``, built with csc.

    The runner looks for git.exe by name, so a script double cannot stand in for it.
    """
    source = directory / "git_double.cs"
    source.write_text(
        "class GitDouble { static int Main() { System.IO.File.AppendAllText("
        f'@"{marker}", "ran\\n"); System.Console.WriteLine("{version_output}"); return 0; }} }}\n',
        encoding="utf-8",
    )
    target = directory / "git.exe"
    result = subprocess.run(  # noqa: S603 - fixed argv; csc ships with the .NET Framework on every Windows
        [str(_CSC), "/nologo", f"/out:{target}", str(source)],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    source.unlink()
    return target


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize(
    ("version_output", "git_exit", "refused_version"),
    [
        pytest.param("git version 2.31.0", 0, "2.31.0", id="2.31-refused"),
        pytest.param("git version 1.99.9", 0, "1.99.9", id="older-major-refused"),
        pytest.param("git version 2.32.0", 0, None, id="2.32-runs"),
        pytest.param("git version 2.43.1.windows.1", 0, None, id="windows-suffix-runs"),
        pytest.param("git version 2.39.3 (Apple Git-145)", 0, None, id="apple-suffix-runs"),
        pytest.param("git version 10.0.0", 0, None, id="two-digit-major-runs"),
        pytest.param("not git at all", 0, "", id="unparsable-refused"),
        pytest.param("git version 2", 0, "", id="no-minor-refused"),
        pytest.param("git version 2.40.0", 1, "", id="failing-git-refused"),
    ],
)
def test_an_elevated_run_of_a_git_source_needs_git_2_32(
    tmp_path: Path, version_output: str, git_exit: int, refused_version: str | None
) -> None:
    """[156]: as the .sh root run ([116]), an elevated .ps1 run of a script with a git source asks the
    git uv will run for its version and exits 127 when it is older than 2.32, unreadable, or the command
    fails, before uv is asked for a managed Python or runs the script; 2.32 or later runs."""
    runner, uv, record = _recording_runner(tmp_path, elevated="$true", with_packages=[_GIT_SOURCE_PACKAGE])
    marker = tmp_path / "git-ran.txt"
    git = _posix_git_double(uv.parent, marker, version_output=version_output, git_exit=git_exit)
    result = _run_with_path(
        tmp_path, runner, "-PwshPyUv", str(uv), path_first=[uv.parent], env={}, cwd=_clean_cwd(tmp_path)
    )
    assert marker.exists(), "the runner never asked git for its version: " + result.stderr
    refusals = [line for line in result.stderr.splitlines() if line.startswith(_OLD_GIT_REFUSED)]
    if refused_version is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert refusals == [], result.stderr
        assert "run" in record.read_text(encoding="utf-8").splitlines(), "uv never ran the script"
        assert Path(f"{record}.python").exists(), "uv was never asked for a Python"
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert not record.exists(), "uv ran the script"
    assert not Path(f"{record}.python").exists(), "uv was asked for a Python"
    assert len(refusals) == 1, result.stderr
    (refusal,) = refusals
    assert refusal.startswith(f"{_OLD_GIT_REFUSED}{git}: "), refusal
    if refused_version:
        assert f": git {refused_version} ignores GIT_CONFIG_GLOBAL" in refusal, refusal
    assert "GIT_CONFIG_GLOBAL" in refusal and "2.32 or later" in refusal, refusal
    assert refusal.endswith(_OLD_GIT_REMEDY), refusal


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize(
    ("elevated", "git_source"),
    [("$true", False), ("$false", True)],
    ids=["elevated-without-git-source", "not-elevated"],
)
def test_an_old_git_is_neither_asked_nor_refused_without_elevation_and_a_git_source(
    tmp_path: Path, elevated: str, git_source: bool
) -> None:
    """[156]: only an elevated run of a script with a git source asks git; the others run on an old git."""
    packages = [_GIT_SOURCE_PACKAGE] if git_source else []
    runner, uv, record = _recording_runner(tmp_path, elevated=elevated, with_packages=packages)
    marker = tmp_path / "git-ran.txt"
    _posix_git_double(uv.parent, marker, version_output="git version 2.25.1", git_exit=0)
    result = _run_with_path(
        tmp_path, runner, "-PwshPyUv", str(uv), path_first=[uv.parent], env={}, cwd=_clean_cwd(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists(), "the runner ran git --version"
    assert _OLD_GIT_REFUSED not in result.stderr, result.stderr
    assert "run" in record.read_text(encoding="utf-8").splitlines(), "uv never ran the script"


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.skipif(not _CSC.is_file(), reason="needs the .NET Framework C# compiler to build a git.exe double")
@pytest.mark.parametrize(
    ("version_output", "refused"),
    [
        pytest.param("git version 2.31.1.windows.1", True, id="2.31-refused"),
        pytest.param("git version 2.32.0.windows.1", False, id="2.32-passes-the-check"),
    ],
)
def test_an_elevated_windows_run_of_a_git_source_needs_git_2_32(
    tmp_path: Path, version_output: str, refused: bool
) -> None:
    """[156] on Windows (pwsh 7 and, with PWSHPY_TEST_POWERSHELL=powershell, Windows PowerShell 5.1): a
    git.exe double first on a trusted PATH directory answers the version. Refused, the run exits 127 with
    the remedy and uv never runs the script; 2.32 passes the check (uv then fails to fetch the source
    from the double, which is not under test)."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated="$true", with_packages=[_GIT_SOURCE_PACKAGE])
    marker = tmp_path / "git-ran.txt"
    git = _windows_git_double(_private_dir(tmp_path / "git-bin"), marker, version_output=version_output)
    environment = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=[git.parent, *head], env=environment, cwd=_clean_cwd(tmp_path))
    assert marker.exists(), "the runner never asked git for its version: " + result.stderr
    refusals = [line for line in result.stderr.splitlines() if line.startswith(_OLD_GIT_REFUSED)]
    if not refused:
        assert refusals == [], result.stderr
        assert result.returncode != 127, result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert len(refusals) == 1, result.stderr
    assert refusals[0].startswith(f"{_OLD_GIT_REFUSED}{git}: git 2.31.1.windows.1 ignores GIT_CONFIG_GLOBAL"), refusals
    assert refusals[0].endswith(_OLD_GIT_REMEDY), refusals
    assert "python:" not in result.stdout, result.stdout


#: The remedy an elevated run names when it refuses a git another account can modify ([157]).
_GIT_TRUST_REMEDY = "or run the script without elevation"


@pytest.mark.local_only
@pytest.mark.os_posix
@_POSIX_ONLY
@pytest.mark.parametrize("plant", ["world-writable-file", "link-into-an-open-directory", "private-control"])
def test_an_elevated_posix_run_of_a_git_source_runs_only_a_git_no_other_account_can_modify(
    tmp_path: Path, plant: str
) -> None:
    """[157], as the .sh root run: the git found on the trusted PATH is judged itself (the walk from /,
    every link, the file) before it is asked its version; one another account can modify exits 127 and
    neither git nor uv runs. The private control runs."""
    runner, uv, record = _recording_runner(tmp_path, elevated="$true", with_packages=[_GIT_SOURCE_PACKAGE])
    marker = tmp_path / "git-ran.txt"
    git = _posix_git_double(uv.parent, marker, version_output="git version 2.45.0", git_exit=0)
    if plant == "world-writable-file":
        git.chmod(0o777)
    elif plant == "link-into-an-open-directory":
        open_bin = tmp_path / "open-bin"
        open_bin.mkdir()
        open_bin.chmod(0o777)
        git.rename(open_bin / "git")
        git.symlink_to(open_bin / "git")
    result = _run_with_path(
        tmp_path, runner, "-PwshPyUv", str(uv), path_first=[uv.parent], env={}, cwd=_clean_cwd(tmp_path)
    )
    refusals = [line for line in result.stderr.splitlines() if line.startswith(_OLD_GIT_REFUSED)]
    if plant == "private-control":
        assert result.returncode == 0, result.stdout + result.stderr
        assert refusals == [], result.stderr
        assert "run" in record.read_text(encoding="utf-8").splitlines(), "uv never ran the script"
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert not marker.exists(), "the runner ran the git it refused"
    assert not record.exists(), "uv ran the script"
    assert len(refusals) == 1, result.stderr
    (refusal,) = refusals
    assert refusal.startswith(f"{_OLD_GIT_REFUSED}{git}: "), refusal
    assert "writable by every account" in refusal, refusal
    assert refusal.endswith(_GIT_TRUST_REMEDY), refusal


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.skipif(not _CSC.is_file(), reason="needs the .NET Framework C# compiler to build a git.exe double")
@pytest.mark.parametrize("users_can_modify", [True, False], ids=["users-can-modify-refused", "private-control"])
def test_an_elevated_windows_run_of_a_git_source_runs_only_a_git_no_other_account_can_modify(
    tmp_path: Path, users_can_modify: bool
) -> None:
    """[157] on Windows (pwsh 7 and Windows PowerShell 5.1): a git.exe in a directory only this account
    and the administrators can modify, whose own ACL lets Users modify it, ran elevated when uv fetched a
    git source. It is judged like uv.exe now and refused with 127 before it runs; the private one passes
    the check (uv then fails to fetch the source from the double, which is not under test)."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated="$true", with_packages=[_GIT_SOURCE_PACKAGE])
    marker = tmp_path / "git-ran.txt"
    git = _windows_git_double(_private_dir(tmp_path / "git-bin"), marker, version_output="git version 2.45.0.windows.1")
    if users_can_modify:
        _icacls(git, "/grant", f"{_SID_USERS}:M")
    environment = interpreter_probe_env(tmp_path, managed=managed)
    result = _run_with_path(tmp_path, runner, path_first=[git.parent, *head], env=environment, cwd=_clean_cwd(tmp_path))
    refusals = [line for line in result.stderr.splitlines() if line.startswith(_OLD_GIT_REFUSED)]
    if not users_can_modify:
        assert marker.exists(), "the runner never asked git for its version: " + result.stderr
        assert refusals == [], result.stderr
        assert result.returncode != 127, result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert not marker.exists(), "the runner ran the git it refused"
    assert len(refusals) == 1, result.stderr
    assert refusals[0].startswith(f"{_OLD_GIT_REFUSED}{git}: "), refusals
    assert refusals[0].endswith(_GIT_TRUST_REMEDY), refusals
    assert "python:" not in result.stdout, result.stdout


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.skipif(not _CSC.is_file(), reason="needs the .NET Framework C# compiler to build a git.exe double")
@pytest.mark.parametrize("earlier", ["git.cmd", "git.bat", "git"])
def test_an_elevated_windows_run_judges_the_git_uv_would_run_not_the_first_git_exe(
    tmp_path: Path, earlier: str
) -> None:
    """[R2]: uv finds git as Windows does (each PATH directory in turn, there the bare name when it is a
    program, then each PATHEXT extension in order; which 8.0.0), so a git.cmd in an earlier directory is
    the git it runs, while the runner looked for git.exe only and judged the good one behind it. The
    runner now resolves git the same way and judges that file: an old git.cmd or git.bat is refused for
    its version; a bare extensionless git, which is no program the runner asks for a version, is
    refused as such (uv would skip this one, a batch text, and take the git.exe behind it: the runner
    fails closed); the good git.exe further down is never asked."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated="$true", with_packages=[_GIT_SOURCE_PACKAGE])
    first, second = _private_dir(tmp_path / "first-bin"), _private_dir(tmp_path / "second-bin")
    good_marker, planted_marker = tmp_path / "good-git-ran.txt", tmp_path / "planted-git-ran.txt"
    _windows_git_double(second, good_marker, version_output="git version 2.45.0.windows.1")
    planted = first / earlier
    planted.write_bytes(
        f'@echo off\r\necho ran>>"{planted_marker}"\r\necho git version 2.31.1.windows.1\r\n'.encode("ascii")
    )
    environment = {**interpreter_probe_env(tmp_path, managed=managed), "PATHEXT": ".COM;.EXE;.BAT;.CMD"}
    result = _run_with_path(
        tmp_path, runner, path_first=[first, second, *head], env=environment, cwd=_clean_cwd(tmp_path)
    )
    assert result.returncode == 127, result.stdout + result.stderr
    assert not good_marker.exists(), "the runner asked a git uv would not run"
    refusals = [line for line in result.stderr.splitlines() if line.startswith(_OLD_GIT_REFUSED)]
    assert len(refusals) == 1, result.stderr
    assert refusals[0].startswith(f"{_OLD_GIT_REFUSED}{planted}: "), refusals
    if earlier == "git":
        assert not planted_marker.exists(), "the runner ran a file that is no program"
        assert "is not a program" in refusals[0], refusals
    else:
        assert planted_marker.exists(), "the runner never asked the planted git for its version"
        assert ": git 2.31.1.windows.1 ignores GIT_CONFIG_GLOBAL" in refusals[0], refusals
    assert "python:" not in result.stdout, result.stdout


@pytest.mark.local_only
@pytest.mark.os_windows
@_WINDOWS_ONLY
@pytest.mark.skipif(not _CSC.is_file(), reason="needs the .NET Framework C# compiler to build a git.exe double")
@pytest.mark.parametrize("beside", ["git", "git.cmd", None], ids=["bare-program", "old-git-cmd", "exe-only-control"])
def test_an_elevated_windows_run_judges_every_git_in_the_directory_uv_takes_it_from(
    tmp_path: Path, beside: str | None
) -> None:
    """[R2] round 3: in one PATH directory uv's which (8.0.0, PathsIter) tries the bare name first, then
    each PATHEXT extension, and takes a bare file when it is a program. The runner judged only the first
    name it looked for (bare last), so a bare program beside a good git.exe was never judged. It now
    judges every git file in that directory and refuses if one fails: a bare program as no program it
    asks for a version (never run), an old git.cmd for its version even with .EXE ahead of it in
    PATHEXT (fails closed). The control, git.exe alone, passes the check."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated="$true", with_packages=[_GIT_SOURCE_PACKAGE])
    directory = _private_dir(tmp_path / "git-bin")
    good_marker, beside_marker = tmp_path / "good-git-ran.txt", tmp_path / "beside-git-ran.txt"
    _windows_git_double(directory, good_marker, version_output="git version 2.45.0.windows.1")
    if beside == "git":
        build = _windows_git_double(
            _private_dir(tmp_path / "build"), beside_marker, version_output="git version 2.45.0.windows.1"
        )
        shutil.copyfile(build, directory / beside)
    elif beside is not None:
        (directory / beside).write_bytes(
            f'@echo off\r\necho ran>>"{beside_marker}"\r\necho git version 2.31.1.windows.1\r\n'.encode("ascii")
        )
    environment = {**interpreter_probe_env(tmp_path, managed=managed), "PATHEXT": ".COM;.EXE;.BAT;.CMD"}
    result = _run_with_path(tmp_path, runner, path_first=[directory, *head], env=environment, cwd=_clean_cwd(tmp_path))
    refusals = [line for line in result.stderr.splitlines() if line.startswith(_OLD_GIT_REFUSED)]
    if beside is None:
        assert good_marker.exists(), "the runner never asked git.exe for its version: " + result.stderr
        assert refusals == [], result.stderr
        assert result.returncode != 127, result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert len(refusals) == 1, result.stderr
    assert refusals[0].startswith(f"{_OLD_GIT_REFUSED}{directory / beside}: "), refusals
    if beside == "git":
        assert not beside_marker.exists(), "the runner ran a file it refuses as no program"
        assert not good_marker.exists(), "the runner asked git.exe before judging the bare git uv takes first"
        assert "is not a program" in refusals[0], refusals
    else:
        assert beside_marker.exists(), "the runner never asked git.cmd for its version"
        assert ": git 2.31.1.windows.1 ignores GIT_CONFIG_GLOBAL" in refusals[0], refusals
    assert "python:" not in result.stdout, result.stdout


@pytest.mark.parametrize("git_source", [True, False], ids=["git-source", "none"])
def test_info_names_whether_the_script_has_a_git_source(tmp_path: Path, git_source: bool) -> None:
    """[156]: -PwshPyInfo shows what the pack recorded, so a refused elevated run can be explained."""
    entry = tmp_path / "app.py"
    entry.write_text("print('hi')\n")
    packages = [_GIT_SOURCE_PACKAGE] if git_source else []
    manifest = pack_script(entry, options=PackOptions(with_packages=packages))
    result = _run(Path(manifest.output_path), "-PwshPyInfo", env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    expected = "git source : yes (an elevated run needs git 2.32 or later)" if git_source else "git source : no"
    assert expected in result.stdout.splitlines(), result.stdout


# --- a found uv older than the packed minimum is updated or replaced ------------------------------

#: The minimum the tests below pack with: newer than any real uv, older than a stand-in's update.
_MIN_UV = "50.0.0"
#: The version a stand-in reports after its update, and the one a fresh install reports.
_CURRENT_UV = "99.0.0"
#: The version every old stand-in reports.
_OLD_UV = "0.1.0"
#: What a uv a package manager installed says to `uv self update` (its exit code is 2).
_SELF_UPDATE_REFUSED = "error: uv was installed through an external package manager and cannot update itself"


def _versioned_uv(directory: Path, *, version: str, updates_to: str | None = None) -> tuple[Path, Path]:
    """A stand-in uv in ``directory`` and the file it records the first argument of every call into.

    A shell script on POSIX, ``uv.cmd`` on Windows (found on PATH like uv.exe). ``--version`` answers
    ``uv <version> (stand-in)``, after a successful ``self update`` the ``updates_to`` version. ``self
    update`` succeeds only when ``updates_to`` is given; otherwise it fails as a uv a package manager
    installed does (exit 2, :data:`_SELF_UPDATE_REFUSED`). Every other call, the run among them, is
    only recorded and exits 0, so which uv ran the script is read off its record.
    """
    directory.mkdir(parents=True, exist_ok=True)
    record = directory / "calls.txt"
    updated = directory / "updated"
    if sys.platform == "win32":
        return _versioned_uv_cmd(directory, version=version, updates_to=updates_to), record
    if updates_to is None:
        update = f"  echo '{_SELF_UPDATE_REFUSED}' >&2\n  exit 2\n"
    else:
        update = f"  : > '{updated}'\n  echo 'success: Upgraded uv from v{version} to v{updates_to}' >&2\n  exit 0\n"
    answer = f"if [ -f '{updated}' ]; then echo 'uv {updates_to} (stand-in)'; else echo 'uv {version} (stand-in)'; fi"
    uv = directory / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$1\" >> '{record}'\n"
        f'if [ "$1" = --version ]; then\n  {answer}\n  exit 0\nfi\n'
        f'if [ "$1 $2" = "self update" ]; then\n{update}fi\n'
        "exit 0\n",
        encoding="utf-8",
        newline="\n",
    )
    uv.chmod(0o755)
    return uv, record


def _versioned_uv_cmd(directory: Path, *, version: str, updates_to: str | None) -> Path:
    """The Windows form of :func:`_versioned_uv`: ``uv.cmd``, recording into ``calls.txt`` beside it."""
    record = directory / "calls.txt"
    updated = directory / "updated"
    if updates_to is None:
        update = [f"echo {_SELF_UPDATE_REFUSED} 1>&2", "exit /b 2"]
    else:
        update = [
            f'type nul > "{updated}"',
            f"echo success: Upgraded uv from v{version} to v{updates_to} 1>&2",
            "exit /b 0",
        ]
    lines = [
        "@echo off",
        f'>>"{record}" echo(%~1',
        'if "%~1"=="--version" goto version',
        'if "%~1 %~2"=="self update" goto update',
        "exit /b 0",
        ":version",
        f'if exist "{updated}" goto updated',
        f"echo uv {version} ^(stand-in^)",
        "exit /b 0",
        ":updated",
        f"echo uv {updates_to} ^(stand-in^)",
        "exit /b 0",
        ":update",
        *update,
    ]
    uv = directory / "uv.cmd"
    uv.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))
    return uv


def _calls(record: Path) -> list[str]:
    """The first argument of every call to a stand-in from :func:`_versioned_uv`; none when never called."""
    return record.read_text(encoding="utf-8").split() if record.exists() else []


def _min_uv_runner(tmp_path: Path, *, min_uv: str, installs: Path | None) -> Path:
    """A packed runner recording ``min_uv`` whose uv installer is a local stand-in.

    The installer writes ``installer-ran`` into ``tmp_path``, then copies ``installs`` (when given) into
    ``.local/bin`` of the run's home (``$HOME`` on POSIX, ``%USERPROFILE%`` on Windows), where uv's own
    installer puts uv. On POSIX a curl double serves it and no system-wide uv is found; on Windows it
    replaces the download. Nothing reaches the network.

    It prints to stdout as uv's own installer does ("downloading uv ...", "everything's installed!"):
    a silent stand-in let a runner pass whose uv path came back with the installer's text mixed in.
    """
    entry = tmp_path / "app.py"
    entry.write_text("print('never run: uv is a stand-in')\n")
    runner = Path(pack_script(entry, tmp_path / "app.ps1", options=PackOptions(min_uv=min_uv)).output_path)
    marker = tmp_path / "installer-ran"
    if sys.platform == "win32":
        installer = tmp_path / "local-uv-install.ps1"
        lines = [
            f"New-Item -ItemType File -Force -Path {ps_literal(marker)} | Out-Null",
            f"Write-Output 'downloading uv {_CURRENT_UV} (x86_64-pc-windows-msvc)'",
            'Write-Output "everything\'s installed!"',
        ]
        if installs is not None:
            target = "(Join-Path $env:USERPROFILE '.local\\bin')"
            lines.append(f"New-Item -ItemType Directory -Force -Path {target} | Out-Null")
            lines.append(f"Copy-Item -LiteralPath {ps_literal(installs)} -Destination {target}")
        installer.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
        _with_local_uv_installer(runner, installer)
        return runner
    installer = tmp_path / "local-uv-install.sh"
    script = (
        f": > '{marker}'\n"
        f"echo 'downloading uv {_CURRENT_UV} (x86_64-unknown-linux-gnu)'\n"
        'echo "everything\'s installed!"\n'
    )
    if installs is not None:
        script += f'mkdir -p "$HOME/.local/bin"\ncp -p "{installs}" "$HOME/.local/bin/uv"\n'
    installer.write_text(script, encoding="utf-8")
    doubles = tmp_path / "download-bin"
    doubles.mkdir()
    log = tmp_path / "downloads.txt"
    curl = write_download_double(doubles, "curl", log=log, serve=installer)
    wget = write_download_double(doubles, "wget", log=log, serve=None, exit_code=4)
    _with_posix_download_doubles(tmp_path, runner, curl=curl, wget=wget)
    return runner


def _installer_ran(tmp_path: Path) -> bool:
    return (tmp_path / "installer-ran").exists()


def _min_uv_run(
    tmp_path: Path, runner: Path, *path_first: Path, install: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run ``runner`` with ``path_first`` and the system directories as the whole PATH, in a barren home
    that holds no uv (the fixed install locations are below it)."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"XDG_BIN_HOME": str(home / "xdgbin"), "CARGO_HOME": str(home / "cargo")}
    if sys.platform == "win32":
        env.update({"USERPROFILE": str(home), "LOCALAPPDATA": str(home / "AppData" / "Local")})
        system = [Path(os.environ["SYSTEMROOT"]) / "System32"]
    else:
        env["HOME"] = str(home)
        system = [Path("/usr/bin"), Path("/bin")]
    return _run_with_path(
        tmp_path,
        runner,
        path_first=[*path_first, *system],
        env=env,
        cwd=_clean_cwd(tmp_path),
        inherit_path=False,
        install_uv=install,
    )


def test_a_uv_older_than_the_packed_minimum_is_self_updated_and_runs_the_script(tmp_path: Path) -> None:
    """The field case: a uv released before the Python the script needs knows no download of it. A file
    packed with a minimum runs `uv self update` on the uv it finds, names the old and the new version on
    one line, and runs the script with it once it reports the minimum or later; nothing is installed."""
    uv, record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(tmp_path, runner, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    notice = f"pwshpy: uv self update brought the uv at {uv} from {_OLD_UV} to {_CURRENT_UV}"
    assert _pwshpy_lines(result) == [notice], result.stderr
    assert "self" in _calls(record), _calls(record)
    assert "run" in _calls(record), _calls(record)
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"


def _pwshpy_lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The lines on stderr the runner itself wrote (they start with ``pwshpy``)."""
    return [line for line in result.stderr.splitlines() if line.startswith("pwshpy")]


def test_a_uv_already_at_the_minimum_is_still_self_updated_and_the_run_stays_quiet(tmp_path: Path) -> None:
    """`uv self update` runs on every start of a file packed with a minimum, also for a uv that already
    meets it; an update that changes nothing writes no line, and that uv runs the script."""
    uv, record = _versioned_uv(tmp_path / "bin", version=_MIN_UV, updates_to=_MIN_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(tmp_path, runner, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(record)
    assert "self" in calls and "run" in calls and calls.index("self") < calls.index("run"), calls
    assert _pwshpy_lines(result) == [], result.stderr
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"


def test_a_uv_at_the_minimum_whose_self_update_fails_still_runs_with_one_notice(tmp_path: Path) -> None:
    """A uv that meets the minimum but refuses `uv self update` (a package manager's, or no internet):
    one line names the failure, and that uv runs the script; nothing is installed."""
    uv, record = _versioned_uv(tmp_path / "bin", version=_MIN_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(tmp_path, runner, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    notice = (
        f"pwshpy: uv self update failed (exit code 2: {_SELF_UPDATE_REFUSED}) for the uv at {uv}; "
        f"running it as uv {_MIN_UV}"
    )
    assert _pwshpy_lines(result) == [notice], result.stderr
    assert "self" in _calls(record) and "run" in _calls(record), _calls(record)
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"


def test_an_old_uv_first_on_path_gives_way_to_a_current_uv_later_on_path(tmp_path: Path) -> None:
    """The field case of a PC with an old uv.exe copied into a folder on the machine PATH: a current uv
    later on PATH runs the script, `uv self update` runs on it, not on the old one, the run stays quiet,
    and nothing is installed. Before, every start downloaded a fresh uv."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    current, current_record = _versioned_uv(tmp_path / "current-bin", version=_MIN_UV, updates_to=_MIN_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(tmp_path, runner, old.parent, current.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _pwshpy_lines(result) == [], result.stderr
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"
    assert "self" not in _calls(old_record) and "run" not in _calls(old_record), _calls(old_record)
    calls = _calls(current_record)
    assert "self" in calls and "run" in calls and calls.index("self") < calls.index("run"), calls


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the Windows fixed places name uv.exe; the stand-in is uv.cmd")
def test_an_old_uv_on_path_gives_way_to_the_uv_an_earlier_run_installed(tmp_path: Path) -> None:
    """The uv an earlier run installed sits in the installer's folder (``.local/bin`` of the home), which
    PATH need not name: it runs the script, and uv's installer does not run again."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    staged, _ = _versioned_uv(tmp_path / "staged-bin", version=_MIN_UV, updates_to=_MIN_UV)
    local_bin = tmp_path / "home" / ".local" / "bin"
    local_bin.mkdir(parents=True)
    installed = local_bin / staged.name
    shutil.copy2(staged, installed)
    record = local_bin / "calls.txt"
    installed.write_bytes(installed.read_bytes().replace(str(staged.parent).encode(), str(local_bin).encode()))
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(tmp_path, runner, old.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"
    assert "run" not in _calls(old_record), _calls(old_record)
    assert "run" in _calls(record), _calls(record)


def test_no_install_uv_takes_a_current_uv_later_on_path_over_an_old_first_one(tmp_path: Path) -> None:
    """-PwshPyNoInstallUv with an old uv first on PATH and a current one later: the current one runs the
    script without `uv self update`, rather than the run stopping with 127."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    current, current_record = _versioned_uv(tmp_path / "current-bin", version=_MIN_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(tmp_path, runner, old.parent, current.parent, install=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run" not in _calls(old_record), _calls(old_record)
    assert "self" not in _calls(current_record) and "run" in _calls(current_record), _calls(current_record)


def test_no_install_uv_runs_a_uv_at_the_minimum_without_updating_it(tmp_path: Path) -> None:
    """-PwshPyNoInstallUv changes nothing about uv: a uv that meets the minimum runs the script, and
    `uv self update` is never called."""
    uv, record = _versioned_uv(tmp_path / "bin", version=_MIN_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(tmp_path, runner, uv.parent, install=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "self" not in _calls(record), _calls(record)
    assert "run" in _calls(record), _calls(record)


def test_a_uv_its_self_update_cannot_bring_up_is_replaced_by_a_fresh_install(tmp_path: Path) -> None:
    """A uv that refuses `uv self update` (one a package manager installed, or a uv.exe copied by hand,
    which has no install receipt) and stays old: one line names the failure, uv's installer runs, and the
    uv it installed runs the script, never the old one, though the installer prints as it goes."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    fresh, fresh_record = _versioned_uv(tmp_path / "staged-bin", version=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=fresh)
    result = _min_uv_run(tmp_path, runner, old.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    notice = (
        f"pwshpy: uv {_OLD_UV} at {old} is older than {_MIN_UV}, the oldest uv this script runs with; "
        f"uv self update failed (exit code 2: {_SELF_UPDATE_REFUSED}); installing a current uv"
    )
    assert notice in result.stderr.splitlines(), result.stderr
    assert "installing a current uv for the current user from https://astral.sh/uv" in result.stdout, result.stdout
    assert _installer_ran(tmp_path), "the runner never ran uv's installer"
    assert "self" in _calls(old_record), _calls(old_record)
    assert "run" not in _calls(old_record), _calls(old_record)
    assert "run" in _calls(fresh_record), _calls(fresh_record)


def test_a_fresh_install_still_older_than_the_minimum_stops_the_run(tmp_path: Path) -> None:
    """When the uv the installer brings is older than the minimum too, the run stops with 127 naming the
    found version, the minimum and the remedy, and no uv runs the script."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    stale, stale_record = _versioned_uv(tmp_path / "staged-bin", version="1.0.0")
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=stale)
    result = _min_uv_run(tmp_path, runner, old.parent)
    assert result.returncode == 127, result.stdout + result.stderr
    failure = (
        f"pwshpy: uv {_OLD_UV} at {old} is older than {_MIN_UV}, the oldest uv this script runs with, and no uv "
        f"{_MIN_UV} or later was found after installing one: update it (uv self update) or install a current uv "
        "from https://astral.sh/uv"
    )
    assert failure in result.stderr.splitlines(), result.stderr
    assert "run" not in _calls(old_record) and "run" not in _calls(stale_record)


def test_with_a_minimum_and_no_uv_found_the_installed_uv_runs_the_script(tmp_path: Path) -> None:
    """No uv anywhere: the installer runs as before, announced as before, and the uv it installed runs."""
    fresh, fresh_record = _versioned_uv(tmp_path / "staged-bin", version=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=fresh)
    result = _min_uv_run(tmp_path, runner)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "uv was not found; installing it for the current user from https://astral.sh/uv" in result.stdout
    assert "self" not in _calls(fresh_record), _calls(fresh_record)
    assert "run" in _calls(fresh_record), _calls(fresh_record)


def test_without_a_packed_minimum_an_old_uv_runs_as_found(tmp_path: Path) -> None:
    """A file packed with `--min-uv none` behaves as every runner did before the minimum: the uv found
    runs the script, its version is never asked and it is never updated."""
    uv, record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv="none", installs=None)
    result = _min_uv_run(tmp_path, runner, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _calls(record) == ["run"], _calls(record)
    assert "pwshpy: " not in result.stderr, result.stderr
    assert not _installer_ran(tmp_path)


def test_no_install_uv_refuses_an_old_uv_without_updating_it(tmp_path: Path) -> None:
    """-PwshPyNoInstallUv also rules out `uv self update`: an old uv stops the run with 127, untouched."""
    uv, record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(tmp_path, runner, uv.parent, install=False)
    assert result.returncode == 127, result.stdout + result.stderr
    failure = (
        f"pwshpy: uv {_OLD_UV} at {uv} is older than {_MIN_UV}, the oldest uv this script runs with, and "
        "-PwshPyNoInstallUv was given: update it (uv self update) or install a current uv from https://astral.sh/uv"
    )
    assert failure in result.stderr.splitlines(), result.stderr
    # Only asked for its version (the search for a current uv asks too): never updated, never run.
    assert set(_calls(record)) == {"--version"}, _calls(record)


@pytest.mark.parametrize("min_uv", ["0.13.15", "none"], ids=["minimum", "none"])
def test_info_names_the_packed_minimum_uv(tmp_path: Path, min_uv: str) -> None:
    """-PwshPyInfo shows the minimum the pack recorded, or that there is none."""
    entry = tmp_path / "app.py"
    entry.write_text("print('hi')\n")
    manifest = pack_script(entry, options=PackOptions(min_uv=min_uv))
    result = _run(Path(manifest.output_path), "-PwshPyInfo", env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    expected = {
        "0.13.15": "min uv     : 0.13.15 (the uv found is kept current at every start; one still older is replaced)",
        "none": "min uv     : none (any uv found runs)",
    }[min_uv]
    assert expected in result.stdout.splitlines(), result.stdout


@pytest.mark.local_only
def test_an_elevated_run_leaves_a_missing_path_directory_off_uvs_path_silently(tmp_path: Path) -> None:
    """A PATH entry naming a directory that does not exist (an uninstalled program's, as the field's
    Program Files\\Python39\\Scripts) holds nothing uv could run: it is left off without a line, while a
    directory other accounts can modify still gets its line."""
    missing = tmp_path / "uninstalled" / "Scripts"
    planted = _user_writable_dir(tmp_path / "planted-bin")
    runner, uv_dirs = _path_runner(tmp_path, elevated="$true")
    result = _run_with_path(tmp_path, runner, "-PwshPyVerbose", path_first=[missing, planted, *uv_dirs])
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"pwshpy: leaving {missing} off uv's PATH" not in result.stderr, result.stderr
    assert f"pwshpy: leaving {planted} off uv's PATH: {_writable_by_others(planted)}" in result.stderr
    assert str(missing) not in _reported_path(result).split(os.pathsep)[:2], _reported_path(result)


# --- the packed script learns its runner's own path (PWSHPY_PACK_RUNNER) ---------------------------

#: A script that reports the runner path its runner handed it, or that it got none.
_ENTRY_REPORTING_RUNNER = """import os

print("runner:" + os.environ.get("PWSHPY_PACK_RUNNER", "<unset>"))
"""
#: What a test puts in the caller's environment: a value the packed script must never see.
_INHERITED_RUNNER = "inherited-from-the-caller.ps1"


def _reported_runner(result: subprocess.CompletedProcess[str]) -> str | None:
    """The runner path the packed script reported, ``<unset>`` when it got none, None when it never ran."""
    for line in result.stdout.splitlines():
        if line.startswith("runner:"):
            return line[len("runner:") :]
    return None


def _runner_reporting_entry(tmp_path: Path) -> Path:
    entry = tmp_path / "where.py"
    entry.write_text(_ENTRY_REPORTING_RUNNER)
    return entry


def _run_by_name(runner: Path, name: str, *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run ``runner`` as ``-File <name>`` from ``cwd``, ``name`` relative or absolute.

    ``runner`` is already the file this host's test of an unelevated run executes (see
    :func:`_as_this_invoker`): that helper reads the file by its path, which a relative name in
    another working directory does not give it.
    """
    assert _PWSH is not None
    child_env = {**os.environ, **env, "PYTHONIOENCODING": "utf-8", "UV_PYTHON_DOWNLOADS": "never"}
    child_env.setdefault("UV_CACHE_DIR", str(session_uv_cache()))
    child_env["PATH"] = os.pathsep.join([str(_UvLocation.directory), child_env.get("PATH", "")])
    return subprocess.run(  # noqa: S603 - fixed argv built from a resolved interpreter path
        [_PWSH, "-NoProfile", "-NonInteractive", "-File", name, _NEVER_INSTALL_UV],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        env=child_env,
        cwd=cwd,
    )


@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_the_packed_script_gets_the_absolute_path_of_its_runner(tmp_path: Path, relative: bool) -> None:
    """The script's sys.argv[0] is its copy in the pack cache; PWSHPY_PACK_RUNNER names the .ps1 the
    caller started, absolute even when the caller named it relative to its directory, and never the
    value the caller's environment held."""
    folder = tmp_path / "runner dir"
    folder.mkdir()
    packed = pack_script(_runner_reporting_entry(tmp_path), folder / "where.ps1")
    runner = _as_this_invoker(Path(packed.output_path), [])
    name = runner.name if relative else str(runner)
    env = {**_isolated_cache(tmp_path), RUNNER_ENV_VAR: _INHERITED_RUNNER}
    result = _run_by_name(runner, name, cwd=folder, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    reported = _reported_runner(result)
    assert reported is not None, result.stdout + result.stderr
    assert Path(reported).is_absolute(), reported
    assert _same(Path(reported), runner), (reported, str(runner))


@pytest.mark.os_posix
@pytest.mark.skipif(
    sys.platform == "win32", reason="a directory symlink needs a privilege or developer mode on Windows"
)
def test_a_runner_started_through_a_linked_folder_reports_the_link(tmp_path: Path) -> None:
    """Named through a symlinked folder, the .ps1 hands over the path as the caller named it, the link kept:
    the exact string, which a link-following (resolved) path would fail, not merely the same file."""
    folder = tmp_path / "real"
    folder.mkdir()
    packed = pack_script(_runner_reporting_entry(tmp_path), folder / "where.ps1")
    runner = _as_this_invoker(Path(packed.output_path), [])
    (tmp_path / "link").symlink_to(folder, target_is_directory=True)
    result = _run_by_name(runner, f"link/{runner.name}", cwd=tmp_path, env=_isolated_cache(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_runner(result) == f"{tmp_path}/link/{runner.name}", result.stdout + result.stderr


@pytest.mark.parametrize(
    "elevated",
    [
        pytest.param("$false", id="child-not-elevated"),
        pytest.param(
            "[bool]$PwshPyRelay",
            id="child-elevated",
            marks=[
                pytest.mark.local_only,
                pytest.mark.os_windows,
                pytest.mark.skipif(sys.platform != "win32", reason="the elevated Windows run needs Windows ACLs"),
            ],
        ),
    ],
)
def test_the_elevated_child_hands_the_script_the_file_the_caller_started(tmp_path: Path, elevated: str) -> None:
    """The -PwshPyElevate relaunch starts its child on this same file; the child sets PWSHPY_PACK_RUNNER
    itself, so the script sees the .ps1 the caller started, never a copy and never a value inherited
    from the caller's environment. The child-elevated arm goes through the elevated run's own preparation."""
    manifest = pack_script(_runner_reporting_entry(tmp_path))
    stand_in = _whole_runner_stand_in(Path(manifest.output_path), tmp_path / "relaunched.ps1", elevated=elevated)
    result = _run_with_path(
        tmp_path,
        stand_in,
        "-PwshPyElevate",
        path_first=[_UvLocation.directory],
        env={RUNNER_ENV_VAR: _INHERITED_RUNNER},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reported = _reported_runner(result)
    assert reported is not None, result.stdout + result.stderr
    assert _same(Path(reported), stand_in), (reported, str(stand_in))


@pytest.mark.local_only
@pytest.mark.parametrize("elevated", ["$true", "$false"], ids=["elevated", "not-elevated"])
def test_an_elevated_run_hands_the_script_its_runner_too(tmp_path: Path, elevated: str) -> None:
    """The elevated run prepares uv's environment on its own branch (a PATH of trusted directories, the
    caller's directory handed to the shim); PWSHPY_PACK_RUNNER is set on both branches."""
    managed = _needs_managed_python()
    runner, head = _python_runner(tmp_path, elevated=elevated, source=_ENTRY_REPORTING_RUNNER)
    env = {**interpreter_probe_env(tmp_path, managed=managed), RUNNER_ENV_VAR: _INHERITED_RUNNER}
    result = _run_with_path(tmp_path, runner, path_first=head, env=env, cwd=_clean_cwd(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    reported = _reported_runner(result)
    assert reported is not None, result.stdout + result.stderr
    assert _same(Path(reported), runner), (reported, str(runner))


def test_a_runner_with_no_file_hands_the_script_no_runner_path(tmp_path: Path) -> None:
    """Run from its text (a script block, as the text piped to Invoke-Expression) the runner has no file of
    its own: the script gets no PWSHPY_PACK_RUNNER, not even the caller's."""
    runner = _as_this_invoker(Path(pack_script(_runner_reporting_entry(tmp_path)).output_path), [])
    text_call = f"& ([ScriptBlock]::Create((Get-Content -Raw -LiteralPath {ps_literal(runner)}))) {_NEVER_INSTALL_UV}"
    result = _run(
        runner,
        env={**_isolated_cache(tmp_path), RUNNER_ENV_VAR: _INHERITED_RUNNER},
        command=lambda _: f"{text_call}; exit $LASTEXITCODE",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_runner(result) == "<unset>", result.stdout + result.stderr


@pytest.mark.local_only
@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="a UNC location exists only on Windows")
def test_a_runner_started_from_a_unc_location_hands_over_a_plain_unc_path(tmp_path: Path) -> None:
    """Started by its name from a location on a share (this host's administrative share), the runner hands
    the script the share path itself: a provider-qualified one (Microsoft.PowerShell.Core\\FileSystem::)
    would open in no other program."""
    runner = _as_this_invoker(Path(pack_script(_runner_reporting_entry(tmp_path)).output_path), [])
    share = _admin_share(runner.parent)
    location = f"Set-Location -LiteralPath {ps_literal(share)}"
    result = _run(
        runner,
        env=_isolated_cache(tmp_path),
        command=lambda _: f"{location}; & .\\{runner.name} {_NEVER_INSTALL_UV}; exit $LASTEXITCODE",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_runner(result) == share + "\\" + runner.name, result.stdout + result.stderr
