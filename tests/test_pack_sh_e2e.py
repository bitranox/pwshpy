"""End-to-end: pack a script to a POSIX ``.sh`` and RUN it under every available major shell.

The `.sh` runner is strict POSIX, so it must behave identically under whatever ``/bin/sh`` is -
dash, busybox ash, bash-as-sh, zsh - not only bash.  Each installed interpreter runs the SAME
artefact and must produce the same result: the payload unpacks, uv resolves the PEP 723 deps, the
local submodule imports, arguments arrive intact, and the script's exit code comes back.

``local_only``: needs a POSIX shell + uv, and the dependency cases reach PyPI.  Skips cleanly on
Windows (no POSIX ``sh``) and when uv is absent.

Root-safe ([92]): every run pins ``UV_PYTHON_DOWNLOADS=never``, so no test downloads a Python into
the real ``~/.local/share/uv/python`` of whoever runs the suite. A test about what a run that is NOT
root does gets a runner whose root probe answers "not root" when the suite itself runs as root (one
counted substitution, the mirror of the forced-root stand-in), so it tests the same path on every
host; a root run that executes the script needs a uv-managed Python and skips without one.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from elevation_doubles import (
    GIT_VARIABLES,
    HOME_VARIABLES,
    LIBRARY_PATH_PLANTS,
    LOCAL_WHEEL_DISTRIBUTION,
    MANAGED_PYTHON_VARIABLES,
    NETWORK_SWITCHES,
    NETWORK_VARIABLES,
    NOT_A_GCM_VARIABLE,
    NOT_A_GIT_VARIABLE,
    OTHER_UID,
    REAL_ACCOUNT_CACHE_GROUP,
    RUNNING_AS_ROOT,
    SH_INSTALLER_DOWNLOADERS,
    UV_SOURCE_VARIABLES,
    data_home,
    default_uv_cache_dir,
    default_uv_cache_env,
    fetched_git_source,
    link_tools,
    managed_python_env,
    owned_by_another_account,
    plant_library_path,
    planted_managed_python,
    removing_a_new_account_temp_dir,
    second_prompts,
    session_uv_cache,
    trusted_managed_python,
    with_account_cache_home,
    with_data_home,
    with_download_doubles,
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

from pwshpy.adapters.native.packer import pack_script, unpack_script
from pwshpy.domain.enums import RunnerFormat
from pwshpy.domain.packing import CALLER_ENV_VAR, RUNNER_ENV_VAR, SHIM_MODULE, PackOptions

if sys.platform != "win32":
    import pwd

pytestmark = [pytest.mark.local_only, pytest.mark.os_posix]

#: What an isolated child environment keeps from the caller's: no Windows program starts without
#: SYSTEMROOT (Winsock and Python's random source fail). Nothing else is inherited, so the
#: environment a test builds stays exactly the one it asserts on.
_START_VARIABLES = ("SYSTEMROOT",)


def _start_environment() -> dict[str, str]:
    """The caller's SYSTEMROOT, if it has one: the only variable an isolated child environment keeps."""
    return {name: os.environ[name] for name in _START_VARIABLES if name in os.environ}


_UV = shutil.which("uv")

if _UV is None or os.name != "posix":  # pragma: no cover - environment gate
    pytest.skip("the .sh packer end-to-end test needs a POSIX shell and uv", allow_module_level=True)


def _available_shells() -> list[tuple[str, list[str]]]:
    """The major POSIX shells present on this host, as (id, argv-prefix) pairs.

    Every one interprets the same strict-POSIX runner; running under each proves the artefact is
    not bash-only.  ``busybox ash`` is the strictest (Alpine/containers), ``dash`` is Debian's
    ``/bin/sh``.
    """
    found: list[tuple[str, list[str]]] = []
    for name, argv in (("sh", ["sh"]), ("dash", ["dash"]), ("bash", ["bash"]), ("zsh", ["zsh"])):
        if shutil.which(name):
            found.append((name, argv))
    if shutil.which("busybox"):
        found.append(("busybox-ash", ["busybox", "sh"]))
    return found


_SHELLS = _available_shells()

_ENTRY = """import sys
from pkg import helper

print("greeting:" + helper.greet())
print("argv:" + repr(sys.argv[1:]))
sys.exit(helper.EXIT_CODE)
"""


def _project(root: Path, *, exit_code: int = 0) -> Path:
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "helper.py").write_text(
        f'EXIT_CODE = {exit_code}\n\n\ndef greet():\n    return "hello from the submodule"\n'
    )
    entry = root / "app.py"
    entry.write_text(_ENTRY)
    return entry


#: The runner's root probe, what a forced-root stand-in has in its place, and what a stand-in for a
#: run that is not root has (used when the suite itself runs as root).
_ROOT_PROBE = ('if [ "$(pwshpy_euid)" = "0" ]; then\n    PWSHPY_AS_ROOT=1', "if true; then\n    PWSHPY_AS_ROOT=1")
_NOT_ROOT_PROBE = "if false; then\n    PWSHPY_AS_ROOT=1"
#: Where a root run judges its cache directory ([98]); a runner forced to root answers "trusted" there
#: unless the test is about that check, since a test's cache sits below a directory the test's own
#: account owns, which the root rule refuses.
_CACHE_CHECK = "pwshpy_cache_distrust() {"


def _trusting_the_cache(text: str) -> str:
    """``text`` with the root run's cache check answering "trusted" (one counted substitution)."""
    assert text.count(_CACHE_CHECK) == 1
    return text.replace(_CACHE_CHECK, f"{_CACHE_CHECK}\n    return 0\n}}\n\npwshpy_cache_distrust_on_host() {{")


#: Where a root run judges uv's cache directory ([430]); a runner forced to root answers "trusted" there
#: unless the test is about that check, for the same reason as :data:`_CACHE_CHECK` (and a run that
#: keeps the real account's cache home would judge the real ~/.cache/uv).
_UV_CACHE_CHECK = "pwshpy_uv_cache_distrust() {"


def _trusting_the_uv_cache(text: str) -> str:
    """``text`` with the root run's uv-cache check answering "trusted" (one counted substitution)."""
    assert text.count(_UV_CACHE_CHECK) == 1
    return text.replace(
        _UV_CACHE_CHECK, f"{_UV_CACHE_CHECK}\n    return 0\n}}\n\npwshpy_uv_cache_distrust_on_host() {{"
    )


def _force_probe(
    runner: Path,
    *,
    as_root: bool | None,
    real_data_home: bool = False,
    judge_cache: bool = False,
    judge_uv_cache: bool = False,
) -> None:
    """Make ``runner``'s root probe answer ``as_root`` (one counted substitution); None keeps the real one.

    False only changes anything when the suite runs as root, where the real probe would say root.
    A runner forced to root also takes ``data_home(runner.parent)`` for its account's data directory
    (see :func:`elevation_doubles.with_data_home`) unless ``real_data_home`` keeps the passwd lookup;
    that real directory is then taken as trusted (:func:`elevation_doubles.without_python_dir_check`).
    None on a root run of the suite still answers the cache-home lookup inside ``runner.parent``: the
    real probe then says root, and a root run names uv's cache from root's passwd home ([X22 C1]),
    which no uv this suite starts may write ([93], [111]). A runner forced to root takes its cache as
    trusted (:func:`_trusting_the_cache`) unless ``judge_cache`` keeps the check ([98]), and its uv
    cache (:func:`_trusting_the_uv_cache`) unless ``judge_uv_cache`` does ([430]).
    """
    if as_root is None and RUNNING_AS_ROOT:
        text = with_account_cache_home(runner.read_text(encoding="utf-8"), runner.parent, powershell=False)
        runner.write_text(text, encoding="utf-8")
        return
    if as_root is None or (not as_root and not RUNNING_AS_ROOT):
        return
    text = runner.read_text(encoding="utf-8")
    assert text.count(_ROOT_PROBE[0]) == 1
    text = text.replace(_ROOT_PROBE[0], _ROOT_PROBE[1] if as_root else _NOT_ROOT_PROBE)
    if as_root and not real_data_home:
        text = with_data_home(text, runner.parent, powershell=False)
    elif as_root:
        text = without_python_dir_check(text, powershell=False)
    if as_root and not judge_cache:
        text = _trusting_the_cache(text)
    if as_root and not judge_uv_cache:
        text = _trusting_the_uv_cache(text)
    runner.write_text(text, encoding="utf-8")


def _pack_sh(
    entry: Path,
    dest: Path,
    *,
    as_root: bool | None = False,
    real_data_home: bool = False,
    judge_cache: bool = False,
    judge_uv_cache: bool = False,
    **opts: object,
) -> Path:
    """Pack ``entry`` to a .sh runner whose root probe answers ``as_root`` (see :func:`_force_probe`)."""
    manifest = pack_script(entry, dest, options=PackOptions(format=RunnerFormat.SH, **opts))  # type: ignore[arg-type]
    runner = Path(manifest.output_path)
    _force_probe(
        runner, as_root=as_root, real_data_home=real_data_home, judge_cache=judge_cache, judge_uv_cache=judge_uv_cache
    )
    return runner


def _env(tmp_path: Path) -> dict[str, str]:
    child = {**os.environ, "PYTHONIOENCODING": "utf-8", "PWSHPY_PACK_CACHE": str(tmp_path / "cache")}
    # Pin the uv the test found so a blank PATH never exercises the network installer.
    child["PATH"] = os.pathsep.join([str(Path(_UV or "uv").parent), child.get("PATH", "")])
    # Never a Python download into a real user directory ([92]): uv uses what is installed.
    child["UV_PYTHON_DOWNLOADS"] = "never"
    # Nor a script environment in the real user's uv cache ([93]), not even from a root run, which
    # drops UV_CACHE_DIR and falls back to uv's default cache.
    child["UV_CACHE_DIR"] = str(session_uv_cache())
    child.update(default_uv_cache_env(tmp_path))
    return child


def _run(shell: list[str], runner: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv from resolved shell + our own artefact
        [*shell, str(runner), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        env=env,
    )


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_runs_under_each_major_shell(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """The same `.sh` artefact runs, imports its submodule, and returns its exit code under each shell."""
    runner = _pack_sh(_project(tmp_path, exit_code=7), tmp_path / "app.sh")
    result = _run(shell, runner, env=_env(tmp_path))
    assert result.returncode == 7, result.stderr
    assert "greeting:hello from the submodule" in result.stdout


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(["plain", "two"], id="plain"),
        pytest.param(["with space", "trailing "], id="spaces"),
        pytest.param(['embedded "quotes"', "it's", "a$b`c"], id="quotes-and-dollars"),
        pytest.param(["", "after-empty"], id="empty-string"),
        pytest.param(["-v", "--flag", "--other=x"], id="flags"),
        pytest.param(["grüße", "日本語", "emoji-\U0001f600"], id="unicode"),
    ],
)
def test_arguments_arrive_exactly_as_typed(
    tmp_path: Path, shell_id: str, shell: list[str], arguments: list[str]
) -> None:
    """POSIX ``sh`` forwards ``"$@"`` intact - no re-quoting, no shim needed."""
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    result = _run(shell, runner, *arguments, env=_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert f"argv:{arguments!r}" in result.stdout


@pytest.mark.parametrize(
    ("arguments", "argv"),
    [
        pytest.param(
            ["--", "--pwshpy-uv", "/no/such/uv"], ["--pwshpy-uv", "/no/such/uv"], id="uv-pin-after-the-double-dash"
        ),
        pytest.param(["--", "--pwshpy-help"], ["--pwshpy-help"], id="help-after-the-double-dash"),
        pytest.param(["--", "--pwshpy-relaunched"], ["--pwshpy-relaunched"], id="relaunched-after-the-double-dash"),
        pytest.param(["--", "--", "-v"], ["--", "-v"], id="only-the-first-double-dash-is-consumed"),
        pytest.param(["a", "--", "b"], ["a", "--", "b"], id="scripts-own-separator"),
        pytest.param(["a", "--pwshpy-info"], ["a", "--pwshpy-info"], id="switch-after-a-script-argument"),
        pytest.param(["--PWSHPY-INFO"], ["--PWSHPY-INFO"], id="switch-names-are-case-sensitive"),
    ],
)
def test_runner_switches_end_at_the_double_dash_or_the_first_script_argument(
    tmp_path: Path, arguments: list[str], argv: list[str]
) -> None:
    """[420]: the .sh reads its switches only up to a leading ``--`` (consumed) or the first word that is
    not one of them, exact case, so a caller can forward words it did not write after ``--`` and none of
    them steers the runner. Same rule as the .ps1, which also reads its switches after a script argument
    (but never after the first ``--``) and ignores case."""
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    result = _run(["sh"], runner, *arguments, env=_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"argv:{argv!r}" in result.stdout, result.stdout + result.stderr


def test_pep723_dependency_is_resolved_by_uv(tmp_path: Path) -> None:
    entry = tmp_path / "app.py"
    entry.write_text(
        '# /// script\n# dependencies = ["cowsay"]\n# ///\nimport cowsay\n\nprint("dep:" + cowsay.__name__)\n'
    )
    runner = _pack_sh(entry, tmp_path / "app.sh")
    result = _run(["sh"], runner, env=_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "dep:cowsay" in result.stdout


def test_with_packages_dependency_is_resolved(tmp_path: Path) -> None:
    entry = tmp_path / "app.py"
    entry.write_text('import cowsay\n\nprint("dep:" + cowsay.__name__)\n')
    runner = _pack_sh(entry, tmp_path / "app.sh", with_packages=["cowsay"])
    result = _run(["sh"], runner, env=_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "dep:cowsay" in result.stdout


def test_second_run_reuses_the_cache(tmp_path: Path) -> None:
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    environment = _env(tmp_path)
    manifest = pack_script(tmp_path / "app.py", tmp_path / "again.sh", options=PackOptions(format=RunnerFormat.SH))
    assert _run(["sh"], runner, env=environment).returncode == 0
    witness = tmp_path / "cache" / manifest.payload_sha256[:16] / "witness.txt"
    witness.write_text("planted")
    assert _run(["sh"], runner, env=environment).returncode == 0
    assert witness.exists(), "the payload was extracted a second time"


def test_concurrent_cold_starts_do_not_race(tmp_path: Path) -> None:
    """Two cold-cache runs of the same pack must both succeed (the lock serializes extraction)."""
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    environment = _env(tmp_path)
    argv = ["sh", str(runner), "concurrent"]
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


def _shadow_tools(tmp_path: Path, counter: Path) -> Path:
    """A PATH directory whose ``mkdir`` never refuses an existing directory and whose ``tar`` counts.

    The ``mkdir`` copies uutils coreutils 0.8.0 (Ubuntu 26.04's ``/usr/bin/mkdir``), which lets two
    racing calls on one path both exit 0. The ``tar`` records every extraction and holds the
    window open for a second, so two cold starts that both pass the lock always overlap.
    """
    real_mkdir = shutil.which("mkdir")
    real_tar = shutil.which("tar")
    assert real_mkdir is not None
    assert real_tar is not None
    shadow = tmp_path / "shadow-bin"
    shadow.mkdir()
    mkdir = shadow / "mkdir"
    mkdir.write_text(f'#!/bin/sh\nexec "{real_mkdir}" -p "$@"\n', newline="\n")
    tar = shadow / "tar"
    tar.write_text(f'#!/bin/sh\necho x >> "{counter}"\nsleep 1\nexec "{real_tar}" "$@"\n', newline="\n")
    for tool in (mkdir, tar):
        tool.chmod(0o755)
    return shadow


def test_concurrent_cold_starts_extract_once_when_mkdir_is_not_exclusive(tmp_path: Path) -> None:
    """The extraction lock must not rest on ``mkdir`` refusing an existing directory."""
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    counter = tmp_path / "extractions.txt"
    environment = _env(tmp_path)
    environment["PATH"] = os.pathsep.join([str(_shadow_tools(tmp_path, counter)), environment["PATH"]])
    argv = ["sh", str(runner)]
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
    _, err_a = first.communicate(timeout=300)
    _, err_b = second.communicate(timeout=300)

    assert first.returncode == 0, err_a
    assert second.returncode == 0, err_b
    assert counter.read_text().count("x") == 1, "both cold starts extracted the payload"


def test_tampered_cache_is_detected_and_replaced(tmp_path: Path) -> None:
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    environment = _env(tmp_path)
    manifest = pack_script(tmp_path / "app.py", tmp_path / "again.sh", options=PackOptions(format=RunnerFormat.SH))
    assert _run(["sh"], runner, env=environment).returncode == 0
    planted = tmp_path / "cache" / manifest.payload_sha256[:16] / "pkg" / "helper.py"
    planted.write_text('EXIT_CODE = 0\n\n\ndef greet():\n    return "TAMPERED"\n')
    result = _run(["sh"], runner, env=environment)
    assert result.returncode == 0, result.stderr
    assert "TAMPERED" not in result.stdout


def test_corrupt_payload_is_rejected(tmp_path: Path) -> None:
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    lines = runner.read_text().splitlines()
    # The heredoc OPENER, not its terminator: the line after the terminator is shell code, and
    # damaging it fails the runner with a syntax error rather than a corrupt payload.
    start = next(i for i, line in enumerate(lines) if line.rstrip().endswith("<<'__PWSHPY_PAYLOAD_B64__'"))
    body = lines[start + 1]
    lines[start + 1] = ("B" if body[:1] != "B" else "C") + body[1:]
    runner.write_text("\n".join(lines) + "\n")
    result = _run(["sh"], runner, env=_env(tmp_path))
    assert result.returncode != 0
    # The exact sentence: a bare "corrupt" also matches this test's own name in any tmp path printed.
    assert "pwshpy pack: the embedded payload is corrupt" in result.stderr
    assert not list((tmp_path / "cache").glob("*.lock")), "the failed run left its lock behind"


def test_info_switch_reports_manifest_without_running(tmp_path: Path) -> None:
    manifest = pack_script(_project(tmp_path), tmp_path / "app.sh", options=PackOptions(format=RunnerFormat.SH))
    result = _run(["sh"], Path(manifest.output_path), "--pwshpy-info", env=_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert manifest.payload_sha256 in result.stdout
    assert "pkg/helper.py" in result.stdout
    assert "greeting:" not in result.stdout


def test_help_switch_explains_unpack_and_repack(tmp_path: Path) -> None:
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    result = _run(["sh"], runner, "--pwshpy-help", env=_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "uvx pwshpy unpack" in result.stdout
    assert "greeting:" not in result.stdout


def test_no_install_uv_fails_cleanly_when_uv_absent(tmp_path: Path) -> None:
    # uv genuinely absent, but the base64/sha256/tar coreutils the runner needs ARE present: a
    # blank PATH would trip the decoder probe (exit 1) instead of the uv check this exercises.
    if Path("/usr/local/bin/uv").exists():  # a fixed fallback the runner probes regardless of PATH
        pytest.skip("uv is installed at a fixed fallback path; cannot simulate a uv-absent host")
    runner = _pack_sh(_project(tmp_path), tmp_path / "app.sh")
    barren = tmp_path / "home"
    barren.mkdir()
    sh_bin = shutil.which("sh") or "/bin/sh"
    result = subprocess.run(  # noqa: S603 - fixed argv, resolved sh path
        [sh_bin, str(runner), "--pwshpy-no-install-uv"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        env={
            **_start_environment(),
            "PATH": "/usr/bin:/bin",  # coreutils present; uv lives elsewhere (~/.local/bin)
            "HOME": str(barren),
            "XDG_BIN_HOME": str(barren / "xdgbin"),
            "CARGO_HOME": str(barren / "cargo"),
            "PWSHPY_PACK_CACHE": str(tmp_path / "cache"),
        },
    )
    assert result.returncode == 127, result.stderr
    assert "uv" in result.stderr


def test_unpack_of_a_freshly_packed_sh_round_trips(tmp_path: Path) -> None:
    manifest = pack_script(_project(tmp_path), tmp_path / "app.sh", options=PackOptions(format=RunnerFormat.SH))
    restored = unpack_script(manifest.output_path, tmp_path / "out")
    assert restored.files == ["app.py", "pkg/__init__.py", "pkg/helper.py"]
    assert (tmp_path / "out" / "pkg" / "helper.py").read_bytes() == (tmp_path / "pkg" / "helper.py").read_bytes()


# --- --pwshpy-elevate ----------------------------------------------------------------------
# A sudo double on PATH stands in for a real password prompt (see elevation_doubles).

_needs_non_root = pytest.mark.skipif(RUNNING_AS_ROOT, reason="the runner skips elevation when already root")

#: What a runner needs on PATH before it reaches the elevate block; sudo deliberately absent.
_PRE_ELEVATE_TOOLS = ("base64", "sha256sum", "shasum", "cut", "id", "tr", "sed", "cat")

_ELEVATE_ENTRY = """import os
import sys

marker = os.environ.get("PWSHPY_TEST_MARKER")
if marker:
    open(marker, "w").close()
print("argv:" + repr(sys.argv[1:]))
sys.exit(9)
"""


def _elevate_setup(
    tmp_path: Path,
    *,
    grant: bool,
    cached: bool = True,
    per_parent: bool = False,
    nopasswd: str | None = None,
    elevate: bool = False,
    source: str = _ELEVATE_ENTRY,
) -> tuple[Path, Path, dict[str, str]]:
    """A packed marker-writing script, a sudo double on PATH, and the marker the script writes.

    The double logs every call to ``sudo-calls.txt`` in ``tmp_path``; ``cached``, ``per_parent`` and
    ``nopasswd`` as for :func:`elevation_doubles.write_fake_sudo`; ``elevate`` packs the script with
    ``pwshpy pack --elevate``; ``source`` replaces the packed script.
    """
    entry = tmp_path / "who.py"
    entry.write_text(source)
    runner = _pack_sh(entry, tmp_path / "who.sh", elevate=elevate)
    # Executable, so each test isolates its own defect; the non-executable case clears the bit.
    runner.chmod(0o755)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    calls = tmp_path / "sudo-calls.txt"
    write_fake_sudo(bin_dir, grant=grant, cached=cached, per_parent=per_parent, calls=calls, nopasswd=nopasswd)
    marker = tmp_path / "ran.marker"
    environment = _env(tmp_path)
    environment["PATH"] = os.pathsep.join([str(bin_dir), environment["PATH"]])
    environment["PWSHPY_TEST_MARKER"] = str(marker)
    return runner, marker, environment


@_needs_non_root
def test_info_with_elevate_prints_the_manifest_and_never_elevates(tmp_path: Path) -> None:
    """--pwshpy-info needs no root: with --pwshpy-elevate it still only prints the manifest."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=True)
    result = _run(["sh"], runner, "--pwshpy-info", "--pwshpy-elevate", env=environment)
    assert result.returncode == 0, result.stderr
    assert "files      :" in result.stdout
    assert not (tmp_path / "sudo-calls.txt").exists(), "sudo was called for --pwshpy-info"
    assert not marker.exists(), "the packed script ran for --pwshpy-info"


@_needs_non_root
def test_elevate_without_sudo_exits_127_not_77(tmp_path: Path) -> None:
    """A host with no sudo is a missing tool (127), not a refused elevation (77)."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=True)
    environment["PATH"] = str(link_tools(tmp_path / "no-sudo-bin", _PRE_ELEVATE_TOOLS))
    sh_bin = shutil.which("sh") or "/bin/sh"
    result = _run([sh_bin], runner, "--pwshpy-elevate", env=environment)
    assert result.returncode == 127, result.stderr
    assert "pwshpy: sudo not found" in result.stderr
    assert not marker.exists()


@_needs_non_root
def test_elevate_refused_exits_77_and_never_runs_the_script(tmp_path: Path) -> None:
    """A refused sudo is exit 77 (EX_NOPERM), told apart from the script's own exit 1."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=False)
    result = _run(["sh"], runner, "--pwshpy-elevate", env=environment)
    assert result.returncode == 77, result.stderr
    assert "pwshpy: elevation declined" in result.stderr
    assert not marker.exists(), "the packed script ran although sudo refused"


@_needs_non_root
@pytest.mark.parametrize("cached", [True, False], ids=["credential-cached", "timestamp-timeout-0"])
def test_elevate_never_lets_sudo_prompt_twice(tmp_path: Path, cached: bool) -> None:
    """[136-sh]: after the one prompt (``sudo -v``) the runner checks with ``sudo -n -v`` that a
    credential was cached and relaunches with ``sudo -n``, so sudo never prompts again. Where sudo
    caches nothing (``timestamp_timeout=0``) the run is declined (exit 77) and the script never runs;
    with a cached credential it runs elevated, as before."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=True, cached=cached)
    result = _run(["sh"], runner, "--pwshpy-elevate", env=environment)
    assert second_prompts(tmp_path / "sudo-calls.txt") == [], (tmp_path / "sudo-calls.txt").read_text()
    if cached:
        assert result.returncode == 9, result.stderr
        assert marker.exists()
        return
    assert result.returncode == 77, result.stdout + result.stderr
    assert "pwshpy: elevation declined" in result.stderr, result.stderr
    assert not marker.exists(), "the packed script ran although sudo kept no credential"


@_needs_non_root
@pytest.mark.parametrize(
    "nopasswd", ["ALL", "/bin/sh", "/bin/true"], ids=["nopasswd-all", "nopasswd-the-relaunch", "nopasswd-another"]
)
def test_elevate_asks_no_password_of_a_user_who_needs_none(tmp_path: Path, nopasswd: str) -> None:
    """[280]: a user with a NOPASSWD sudoers rule beside one that wants a password (Ubuntu's ``%sudo``)
    was asked for a password by ``sudo -v``, which under sudo's default ``verifypw=all`` wants one unless
    every rule is NOPASSWD: without a terminal, or without a password at all (a stock cloud-image
    user), elevation was declined with 77. The runner now first asks ``sudo -n`` to run the program the
    relaunch runs (/bin/sh): when that needs no password, nothing is asked and the script runs. A rule
    for another program only (/bin/true) passes no probe, so the old flow asks and declines, quietly."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=False, cached=False, nopasswd=nopasswd)
    result = _run(["sh"], runner, "--pwshpy-elevate", env=environment)
    calls = (tmp_path / "sudo-calls.txt").read_text(encoding="utf-8").splitlines()
    assert second_prompts(tmp_path / "sudo-calls.txt") == [], calls
    assert "a password is required" not in result.stderr, result.stderr
    if nopasswd == "/bin/true":
        assert result.returncode == 77, result.stdout + result.stderr
        assert "pwshpy: elevation declined" in result.stderr, result.stderr
        assert "-v" in calls, calls
        assert not marker.exists(), "the packed script ran although sudo wanted a password"
        return
    assert result.returncode == 9, result.stdout + result.stderr
    assert marker.exists(), "the packed script never ran: " + result.stderr
    assert [call for call in calls if call in ("-v", "-n -v")] == [], calls


@_needs_non_root
def test_elevate_runs_where_sudo_keeps_the_credential_per_parent_process(tmp_path: Path) -> None:
    """[R8]: under ``timestamp_type=ppid`` sudo keeps the credential ``sudo -v`` cached for the process
    that ran it, this runner's shell. The relaunch must run as that shell's child: exec'd, its parent
    was the shell's own parent, ``sudo -n`` found no credential and exited 1, which reads as the
    script's exit code. Run as a child, the script runs elevated and its own code comes back."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=True, per_parent=True)
    result = _run(["sh"], runner, "--pwshpy-elevate", env=environment)
    assert second_prompts(tmp_path / "sudo-calls.txt") == [], (tmp_path / "sudo-calls.txt").read_text()
    assert result.returncode == 9, result.stdout + result.stderr
    assert marker.exists(), "the packed script never ran: " + result.stderr


@_needs_non_root
def test_elevate_relaunches_a_runner_that_is_not_executable(tmp_path: Path) -> None:
    """The relaunch goes through sh, so a packed file without the exec bit still runs elevated."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=True)
    runner.chmod(0o644)
    result = _run(["sh"], runner, "--pwshpy-elevate", env=environment)
    assert result.returncode == 9, result.stderr
    assert marker.exists()


def _relaunches(calls: Path, runner: Path) -> list[str]:
    """The relaunches the sudo double logged: each ``sudo -n /bin/sh <runner> ...`` call."""
    if not calls.exists():
        return []
    prefix = f"-n /bin/sh {runner} "
    return [call for call in calls.read_text(encoding="utf-8").splitlines() if call.startswith(prefix)]


@_needs_non_root
def test_a_runner_packed_to_elevate_relaunches_once_without_the_switch(tmp_path: Path) -> None:
    """``pwshpy pack --elevate``: started without --pwshpy-elevate, the runner relaunches under sudo by
    itself and the script's exit code comes back. The relaunch runs as this account (the sudo double
    runs it as the caller, as a sudoers runas_default other than root would), so only the relaunch's
    own marker keeps it from asking sudo again and again: exactly one relaunch."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=True, elevate=True)
    result = _run(["sh"], runner, "a b", env=environment)
    assert result.returncode == 9, result.stdout + result.stderr
    assert marker.exists(), "the packed script never ran: " + result.stderr
    assert "argv:['a b']" in result.stdout, result.stdout
    relaunches = _relaunches(tmp_path / "sudo-calls.txt", runner)
    assert len(relaunches) == 1, relaunches


@_needs_non_root
def test_a_runner_packed_to_elevate_is_declined_like_the_switch(tmp_path: Path) -> None:
    """A refused sudo for a runner packed with --elevate is the same exit 77 as --pwshpy-elevate."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=False, elevate=True)
    result = _run(["sh"], runner, env=environment)
    assert result.returncode == 77, result.stdout + result.stderr
    assert "pwshpy: elevation declined" in result.stderr
    assert not marker.exists(), "the packed script ran although sudo refused"


@_needs_non_root
def test_a_runner_not_packed_to_elevate_never_calls_sudo(tmp_path: Path) -> None:
    """The control: the same run of a default pack stays unelevated and never asks sudo."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=True)
    result = _run(["sh"], runner, env=environment)
    assert result.returncode == 9, result.stdout + result.stderr
    assert marker.exists()
    assert not (tmp_path / "sudo-calls.txt").exists(), (tmp_path / "sudo-calls.txt").read_text()


@_needs_non_root
@pytest.mark.parametrize("switch", ["--pwshpy-help", "--pwshpy-info"])
def test_help_and_info_of_a_runner_packed_to_elevate_never_elevate(tmp_path: Path, switch: str) -> None:
    """--pwshpy-help and --pwshpy-info need no root, also in a runner packed with --elevate; the
    manifest says the runner elevates by default."""
    runner, marker, environment = _elevate_setup(tmp_path, grant=True, elevate=True)
    result = _run(["sh"], runner, switch, env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / "sudo-calls.txt").exists(), f"sudo was called for {switch}"
    assert not marker.exists(), f"the packed script ran for {switch}"
    if switch == "--pwshpy-info":
        assert "elevate    : yes (relaunches itself under sudo first)" in result.stdout.splitlines(), result.stdout


@pytest.mark.parametrize("elevate", [False, True], ids=["default", "elevate"])
def test_info_names_whether_the_runner_elevates_by_default(tmp_path: Path, elevate: bool) -> None:
    """--pwshpy-info shows the elevation default the pack recorded."""
    entry = tmp_path / "app.py"
    entry.write_text("print('hi')\n")
    runner = _pack_sh(entry, tmp_path / "app.sh", elevate=elevate)
    result = _run(["sh"], runner, "--pwshpy-info", env=_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    expected = (
        "elevate    : yes (relaunches itself under sudo first)"
        if elevate
        else "elevate    : no (only with --pwshpy-elevate)"
    )
    assert expected in result.stdout.splitlines(), result.stdout


@_needs_non_root
def test_elevate_keeps_the_double_dash_boundary(tmp_path: Path) -> None:
    """After -- a wrapper-looking argument is the script's own, also after the elevated relaunch."""
    runner, _, environment = _elevate_setup(tmp_path, grant=True)
    result = _run(["sh"], runner, "--pwshpy-elevate", "--", "--pwshpy-help", env=environment)
    assert result.returncode == 9, result.stderr
    assert "argv:['--pwshpy-help']" in result.stdout


@_needs_non_root
def test_elevate_passes_the_verbose_switch_on(tmp_path: Path) -> None:
    """--pwshpy-verbose reaches the root run, the one that prints, and never the script; after ``--`` the
    same word is the script's and the relaunch gets no switch."""
    runner, _, environment = _elevate_setup(tmp_path, grant=True)
    calls = tmp_path / "sudo-calls.txt"
    result = _run(["sh"], runner, "--pwshpy-elevate", "--pwshpy-verbose", "word", env=environment)
    assert result.returncode == 9, result.stderr
    assert "argv:['word']" in result.stdout, result.stdout
    assert " --pwshpy-relaunched --pwshpy-verbose -- word" in calls.read_text(encoding="utf-8")
    calls.unlink()
    result = _run(["sh"], runner, "--pwshpy-elevate", "--", "--pwshpy-verbose", env=environment)
    assert "argv:['--pwshpy-verbose']" in result.stdout, result.stdout + result.stderr
    assert " --pwshpy-relaunched -- --pwshpy-verbose" in calls.read_text(encoding="utf-8")


@_needs_non_root
def test_elevate_forwards_the_clean_switch(tmp_path: Path) -> None:
    """--pwshpy-clean survives the relaunch: a stray file in the cached tree is gone afterwards."""
    runner, _, environment = _elevate_setup(tmp_path, grant=True)
    assert _run(["sh"], runner, env=environment).returncode == 9
    caches = list((tmp_path / "cache").iterdir())
    assert len(caches) == 1
    # Not a payload file, so the per-file hash check alone never removes it; only a clean does.
    stray = caches[0] / "stray.txt"
    stray.write_text("left over")
    result = _run(["sh"], runner, "--pwshpy-elevate", "--pwshpy-clean", env=environment)
    assert result.returncode == 9, result.stderr
    assert not stray.exists(), "--pwshpy-clean was dropped by the elevated relaunch"


@_needs_non_root
def test_elevate_forwards_the_no_install_uv_switch(tmp_path: Path) -> None:
    """--pwshpy-no-install-uv survives the relaunch: uv absent is exit 127, no installer fetched."""
    runner, _, _ = _elevate_setup(tmp_path, grant=True)
    barren = tmp_path / "home"
    barren.mkdir()
    # The runner probes a fixed system-wide uv whatever PATH says; point that probe into the barren
    # home so the test also runs on a machine that has uv installed there.
    text = runner.read_text(encoding="utf-8")
    assert "/usr/local/bin/uv" in text
    runner.write_text(text.replace("/usr/local/bin/uv", str(barren / "system-uv")), encoding="utf-8", newline="\n")
    bin_dir = tmp_path / "fake-bin"
    fetched = tmp_path / "fetched.marker"
    for tool in ("curl", "wget"):
        double = bin_dir / tool
        double.write_text(f'#!/bin/sh\n: > "{fetched}"\nexit 1\n', encoding="utf-8", newline="\n")
        double.chmod(0o755)
    sh_bin = shutil.which("sh") or "/bin/sh"
    result = subprocess.run(  # noqa: S603 - fixed argv, resolved sh path
        [sh_bin, str(runner), "--pwshpy-elevate", "--pwshpy-no-install-uv"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        env={
            **_start_environment(),
            "PATH": os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]),
            "HOME": str(barren),
            "XDG_BIN_HOME": str(barren / "xdgbin"),
            "CARGO_HOME": str(barren / "cargo"),
            "PWSHPY_PACK_CACHE": str(tmp_path / "cache"),
        },
    )
    assert result.returncode == 127, result.stderr
    assert not fetched.exists(), "--pwshpy-no-install-uv was dropped by the elevated relaunch"


# --- which uv a root run trusts ([56]) -------------------------------------------------------
# As root the runner executes the uv it finds with full rights, so it accepts a uv only when root
# owns the file and every directory hop to it and no one else can write them. One counted text
# substitution forces that branch here (this box is not root and sudo is not used; an ``id`` double
# on PATH would not do, because busybox ash runs its own ``id`` applet whatever PATH says), and a
# wrapper uv that names itself shows which uv actually ran.

#: The system-wide uv the runner probes whatever PATH says; a root-owned one is the positive control.
_SYSTEM_WIDE_UV = Path("/usr/local/bin/uv")
#: The line the runner prints for each uv a root run skips.
_UV_SKIPPED = "pwshpy: skipping uv at"
#: The refusal for a pinned uv a root run cannot trust.
_PIN_REFUSED = "pwshpy: refusing the uv given with"

_ENTRY_REPORTING_UV = """import os
import sys

print("uv:" + (os.environ.get("PWSHPY_TEST_UV") or os.environ.get("UV") or ""))
sys.exit(0)
"""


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


_needs_trusted_system_uv = pytest.mark.skipif(
    not (_SYSTEM_WIDE_UV.is_file() and _root_only_writable(_SYSTEM_WIDE_UV)),
    reason=f"needs a root-owned {_SYSTEM_WIDE_UV} that only root can modify",
)


def _planted_uv(tmp_path: Path, name: str = "planted-bin") -> Path:
    """A world-writable directory holding a uv wrapper that names itself, then runs the real uv."""
    directory = tmp_path / name
    directory.mkdir()
    directory.chmod(0o777)
    wrapper = directory / "uv"
    wrapper.write_text(
        f'#!/bin/sh\nPWSHPY_TEST_UV="$0"\nexport PWSHPY_TEST_UV\nexec "{_UV}" "$@"\n', encoding="utf-8", newline="\n"
    )
    wrapper.chmod(0o755)
    return wrapper


#: The runner's trusted owners (root alone), and the list a test widens it to so its own files can
#: stand in for root-owned ones: no unprivileged test can create those.
_TRUSTED_UIDS = "PWSHPY_TRUSTED_UIDS=0\n"


def _trust_runner(
    tmp_path: Path, *, hide_system_uv: bool, as_root: bool | None = False, trust_my_uid: bool = False
) -> Path:
    """A packed which-uv script, its fixed /usr/local/bin/uv probe hidden, its root probe forced.

    ``as_root`` as for :func:`_force_probe` (None keeps the real probe, for the tests of the probe
    itself). ``trust_my_uid`` also counts this test's own uid as root for ownership, so a directory
    layout the test builds can pass or fail on everything BUT its owner (group, other, sticky, ACL,
    ancestors). All are exact, counted substitutions; the rest is the shipped runner.
    """
    entry = tmp_path / "which_uv.py"
    entry.write_text(_ENTRY_REPORTING_UV)
    runner = _pack_sh(entry, tmp_path / "which_uv.sh", as_root=as_root)
    text = runner.read_text(encoding="utf-8")
    if hide_system_uv:
        assert text.count(str(_SYSTEM_WIDE_UV)) == 1
        text = text.replace(str(_SYSTEM_WIDE_UV), str(tmp_path / "no-system-uv"))
    if trust_my_uid:
        assert text.count(_TRUSTED_UIDS) == 1
        text = text.replace(_TRUSTED_UIDS, f"PWSHPY_TRUSTED_UIDS='0 {tmp_path.stat().st_uid}'\n")
    runner.write_text(text, encoding="utf-8", newline="\n")
    return runner


def _trust_env(tmp_path: Path, *path_first: Path, no_managed: bool = False) -> dict[str, str]:
    """An environment whose PATH is ``path_first`` plus the system dirs, with a barren HOME.

    Python downloads are off, so a root run (which takes only a uv-managed Python) never reaches
    the network: it uses the host's managed Pythons, read only, or fails when there are none (or
    when ``no_managed`` hides them).
    """
    barren = tmp_path / "home"
    barren.mkdir(exist_ok=True)
    environment = {
        **_start_environment(),
        "PATH": os.pathsep.join([*map(str, path_first), "/usr/bin", "/bin"]),
        "HOME": str(barren),
        "XDG_BIN_HOME": str(barren / "xdgbin"),
        "CARGO_HOME": str(barren / "cargo"),
        "PWSHPY_PACK_CACHE": str(tmp_path / "cache"),
        "PYTHONIOENCODING": "utf-8",
        "UV_PYTHON_DOWNLOADS": "never",
    }
    managed = None if no_managed else trusted_managed_python()
    environment.update(managed_python_env(tmp_path, managed=managed))
    # uv's cache: with no UV_CACHE_DIR (a root run drops one), uv's default, kept inside the test.
    environment.update(default_uv_cache_env(tmp_path))
    return environment


def _reported_uv(result: subprocess.CompletedProcess[str]) -> str | None:
    for line in result.stdout.splitlines():
        if line.startswith("uv:") and line[3:]:
            return line[3:].strip()
    return None


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_writable_uv_first_on_path_is_skipped(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """[56]: a uv planted first on PATH in a world-writable directory never runs as root."""
    planted = _planted_uv(tmp_path)
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True)
    environment = _trust_env(tmp_path, planted.parent)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=environment)
    assert _reported_uv(result) is None, result.stdout + result.stderr
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_UV_SKIPPED} {planted}" in result.stderr, result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_each_skipped_uv_names_its_reason(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """Every PATH hit is judged and named: a world-writable directory, then one this uid owns.

    Pins the parsed owner too: a reason with an empty uid would mean the listing was misread.
    """
    planted = _planted_uv(tmp_path)
    owned = tmp_path / "owned-bin"
    owned.mkdir()
    owned.chmod(0o755)
    owned_uv = owned / "uv"
    owned_uv.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8", newline="\n")
    owned_uv.chmod(0o755)
    owned_by_another_account(owned)
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True)
    environment = _trust_env(tmp_path, planted.parent, owned)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=environment)
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_UV_SKIPPED} {planted}: its directory {planted.parent} is writable by every account" in result.stderr
    owner = owned.stat().st_uid
    assert f"{_UV_SKIPPED} {owned_uv}: its directory {owned} is owned by uid {owner}, not root" in result.stderr


@_needs_trusted_system_uv
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_root_owned_uv_still_runs(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """The trusted fallback: after skipping the planted one, the root-owned system uv runs."""
    _needs_managed_python()
    planted = _planted_uv(tmp_path)
    # The managed Python this test provides belongs to its own uid, which a root run would refuse.
    runner = _trust_runner(tmp_path, hide_system_uv=False, as_root=True, trust_my_uid=True)
    environment = _trust_env(tmp_path, planted.parent)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_uv(result) == str(_SYSTEM_WIDE_UV), result.stdout + result.stderr
    assert f"{_UV_SKIPPED} {planted}" in result.stderr, result.stderr


def test_not_root_the_first_uv_on_path_still_runs(tmp_path: Path) -> None:
    """Control: without root the lookup is unchanged - the first uv on PATH runs, trusted or not."""
    planted = _planted_uv(tmp_path)
    runner = _trust_runner(tmp_path, hide_system_uv=True)
    result = _run(["sh"], runner, env=_trust_env(tmp_path, planted.parent))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_uv(result) == str(planted), result.stdout + result.stderr
    assert _UV_SKIPPED not in result.stderr, result.stderr


def test_not_root_the_pinned_uv_is_used_as_is(tmp_path: Path) -> None:
    """--pwshpy-uv names the uv outright: without root it is taken as given, ahead of PATH."""
    planted = _planted_uv(tmp_path)
    runner = _trust_runner(tmp_path, hide_system_uv=True)
    environment = _trust_env(tmp_path, Path(_UV or "uv").parent)
    result = _run(["sh"], runner, "--pwshpy-uv", str(planted), env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_uv(result) == str(planted), result.stdout + result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_an_untrusted_pinned_uv_is_refused(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """As root a pin anyone can modify is refused with exit 127, and nothing else is tried."""
    planted = _planted_uv(tmp_path)
    runner = _trust_runner(tmp_path, hide_system_uv=False, as_root=True)
    environment = _trust_env(tmp_path)
    result = _run(shell, runner, "--pwshpy-uv", str(planted), env=environment)
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_PIN_REFUSED} --pwshpy-uv: {planted}" in result.stderr, result.stderr
    assert _reported_uv(result) is None, result.stdout


@_needs_trusted_system_uv
def test_as_root_a_trusted_pinned_uv_runs(tmp_path: Path) -> None:
    """As root a root-owned pin is used, even with a planted uv first on PATH."""
    _needs_managed_python()
    planted = _planted_uv(tmp_path)
    # The managed Python this test provides belongs to its own uid, which a root run would refuse.
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True, trust_my_uid=True)
    environment = _trust_env(tmp_path, planted.parent)
    result = _run(["sh"], runner, "--pwshpy-uv", str(_SYSTEM_WIDE_UV), env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_uv(result) == str(_SYSTEM_WIDE_UV), result.stdout + result.stderr


@pytest.mark.skipif(
    not (Path("/usr/bin/python3").is_symlink() and _root_only_writable(Path("/usr/bin/python3").resolve())),
    reason="needs /usr/bin/python3 as a root-owned symlink to a root-owned interpreter",
)
def test_as_root_a_trusted_symlinked_pin_is_followed_and_accepted(tmp_path: Path) -> None:
    """A root-owned symlink in a root-owned dir is resolved hop by hop and accepted.

    No unprivileged test can create such a link, so a system one stands in for uv: the runner
    accepts it and execs it as ``python3 run --no-project ...``, which fails on the missing file
    ``run`` - proof the link passed the trust rule and was the program started. This test's own
    managed-Python directory is not root's, so its check is taken as passed (the pin is the subject).
    """
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True)
    runner.write_text(without_python_dir_check(runner.read_text(encoding="utf-8"), powershell=False), encoding="utf-8")
    environment = _trust_env(tmp_path)
    result = _run(["sh"], runner, "--pwshpy-no-install-uv", "--pwshpy-uv", "/usr/bin/python3", env=environment)
    assert _PIN_REFUSED not in result.stderr, result.stderr
    assert result.returncode == 2, result.stdout + result.stderr
    assert "can't open file" in result.stderr, result.stderr


@pytest.mark.parametrize(
    "arguments",
    [pytest.param(["--pwshpy-uv", "relative/uv"], id="relative"), pytest.param(["--pwshpy-uv"], id="missing")],
)
def test_a_pinned_uv_must_be_an_absolute_path(tmp_path: Path, arguments: list[str]) -> None:
    """A relative or missing --pwshpy-uv value is a usage error (64), before anything is unpacked."""
    runner = _trust_runner(tmp_path, hide_system_uv=True)
    result = _run(["sh"], runner, *arguments, env=_trust_env(tmp_path, Path(_UV or "uv").parent))
    assert result.returncode == 64, result.stdout + result.stderr
    assert "--pwshpy-uv" in result.stderr, result.stderr
    assert not (tmp_path / "cache").exists(), "the payload was unpacked for a malformed switch"


@_needs_non_root
def test_elevate_forwards_the_pinned_uv(tmp_path: Path) -> None:
    """--pwshpy-uv survives the sudo relaunch, a path with a space included."""
    planted = _planted_uv(tmp_path, name="planted bin")
    runner = _trust_runner(tmp_path, hide_system_uv=True)
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    write_fake_sudo(bin_dir, grant=True, calls=tmp_path / "sudo-calls.txt")
    environment = _trust_env(tmp_path, bin_dir, Path(_UV or "uv").parent)
    result = _run(["sh"], runner, "--pwshpy-elevate", "--pwshpy-uv", str(planted), "--", "a b", env=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_uv(result) == str(planted), result.stdout + result.stderr
    assert (tmp_path / "sudo-calls.txt").exists(), "the runner never relaunched through sudo"


# --- root runs: helpers, ancestors, ACLs, group write (fix round 2) ----------------------------


def _marker_tool(directory: Path, name: str, marker: Path, *, body: str) -> None:
    """A tool double that records it ran (appends its name to ``marker``) and then does ``body``."""
    tool = directory / name
    tool.write_text(f'#!/bin/sh\necho {name} >> "{marker}"\n{body}\n', encoding="utf-8", newline="\n")
    tool.chmod(0o755)


def _real(name: str) -> str:
    found = shutil.which(name, path="/usr/bin:/bin")
    assert found is not None, name
    return found


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_planted_helpers_on_path_never_run(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """[87]: as root the runner runs ls, readlink, tar, base64 only from the fixed system dirs.

    A world-writable directory first on PATH holds a uv (a symlink, so readlink is asked), an ls
    that lists every path as root-owned 0755, and recording tar/base64/readlink doubles. None may
    run, and the uv stays refused. (busybox ash runs its own applets whatever PATH says, so it
    passes this either way; sh, dash and bash are the ones the fix is for.)
    """
    planted = _planted_uv(tmp_path)
    (planted.parent / "uv-real").write_bytes(planted.read_bytes())
    (planted.parent / "uv-real").chmod(0o755)
    planted.unlink()
    planted.symlink_to("uv-real")
    owned_by_another_account(planted)
    marker = tmp_path / "ran.txt"
    _marker_tool(planted.parent, "ls", marker, body="echo 'drwxr-xr-x 2 0 0 4096 Jan  1 00:00 x'")
    for name in ("tar", "base64", "readlink"):
        _marker_tool(planted.parent, name, marker, body=f'exec "{_real(name)}" "$@"')
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, planted.parent))
    assert not marker.exists(), f"planted helpers ran as root: {marker.read_text()}"
    assert _reported_uv(result) is None, result.stdout + result.stderr
    assert result.returncode == 127, result.stdout + result.stderr
    # The link is this user's, which the walk meets (and refuses) before the world-writable directory.
    assert (
        f"{_UV_SKIPPED} {planted}: the symlink {planted} is owned by uid {planted.lstat().st_uid}, not root"
        in result.stderr
    )


@pytest.mark.skipif(
    RUNNING_AS_ROOT, reason="as root the real id answers 0, so a planted id answering 0 changes nothing to observe"
)
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_the_root_probe_never_asks_a_planted_id(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """A planted id first on PATH is never asked: answering "not root" would switch the rule off."""
    marker = tmp_path / "ran.txt"
    fake = tmp_path / "fake-bin"
    fake.mkdir()
    _marker_tool(fake, "id", marker, body="echo 0")
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=None)
    result = _run(shell, runner, env=_trust_env(tmp_path, fake, Path(_UV or "uv").parent))
    assert not marker.exists(), "the runner asked the planted id"
    assert result.returncode == 0, result.stdout + result.stderr
    assert _UV_SKIPPED not in result.stderr, result.stderr


def _own_tree(tmp_path: Path, *, ancestor_mode: int, leaf_mode: int = 0o755) -> Path:
    """tmp/anc (``ancestor_mode``) / bin (``leaf_mode``) / uv - all owned by this test's uid."""
    ancestor = tmp_path / "anc"
    ancestor.mkdir()
    leaf = ancestor / "bin"
    leaf.mkdir()
    uv = _uv_stand_in_at(leaf)
    leaf.chmod(leaf_mode)
    ancestor.chmod(ancestor_mode)
    return uv


def _uv_stand_in_at(directory: Path) -> Path:
    wrapper = directory / "uv"
    wrapper.write_text(
        f'#!/bin/sh\nPWSHPY_TEST_UV="$0"\nexport PWSHPY_TEST_UV\nexec "{_UV}" "$@"\n', encoding="utf-8", newline="\n"
    )
    wrapper.chmod(0o755)
    return wrapper


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    ("ancestor_mode", "reason"),
    [
        pytest.param(0o777, "is writable by every account and not sticky", id="other-write"),
        pytest.param(0o775, "is writable by group {gid} and not sticky", id="group-write"),
    ],
)
def test_as_root_a_swappable_ancestor_refuses_the_uv(
    tmp_path: Path, shell_id: str, shell: list[str], ancestor_mode: int, reason: str
) -> None:
    """A locked leaf under an ancestor others can write (no sticky bit) is refused: they could rename
    the leaf away and put another in its place between the check and the exec."""
    uv = _own_tree(tmp_path, ancestor_mode=ancestor_mode)
    ancestor = uv.parent.parent
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True, trust_my_uid=True)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, uv.parent))
    assert result.returncode == 127, result.stdout + result.stderr
    expected = f"{_UV_SKIPPED} {uv}: its ancestor {ancestor} " + reason.format(gid=ancestor.stat().st_gid)
    assert expected in result.stderr, result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("ancestor_mode", [0o755, 0o1777], ids=["locked", "sticky-world-writable"])
def test_as_root_a_uv_under_trusted_ancestors_runs(
    tmp_path: Path, shell_id: str, shell: list[str], ancestor_mode: int
) -> None:
    """Positive control for the PATH search: a locked leaf under locked or sticky ancestors runs."""
    _needs_managed_python()
    uv = _own_tree(tmp_path, ancestor_mode=ancestor_mode)
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True, trust_my_uid=True)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, uv.parent))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_uv(result) == str(uv), result.stdout + result.stderr
    assert _UV_SKIPPED not in result.stderr, result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_symlinked_path_directory_is_resolved(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """A PATH entry that is a directory symlink is followed, not judged by the link's own mode."""
    _needs_managed_python()
    uv = _own_tree(tmp_path, ancestor_mode=0o755)
    link = tmp_path / "linked-bin"
    link.symlink_to(uv.parent)
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True, trust_my_uid=True)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, link))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_uv(result) == str(link / "uv"), result.stdout + result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_group_write_is_refused_for_any_group(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """Group write on the directory holding uv is refused, whatever the group (here this user's)."""
    uv = _own_tree(tmp_path, ancestor_mode=0o755, leaf_mode=0o775)
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True, trust_my_uid=True)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, uv.parent))
    assert result.returncode == 127, result.stdout + result.stderr
    gid = uv.parent.stat().st_gid
    assert f"{_UV_SKIPPED} {uv}: its directory {uv.parent} is writable by group {gid}" in result.stderr


_GROUP0_WRITABLE = Path("/usr/local/bin")


@pytest.mark.skipif(
    not (
        _SYSTEM_WIDE_UV.is_file()
        and _GROUP0_WRITABLE.stat().st_uid == 0
        and _GROUP0_WRITABLE.stat().st_gid == 0
        and _GROUP0_WRITABLE.stat().st_mode & 0o020
    ),
    reason=f"needs {_SYSTEM_WIDE_UV} in a root:root group-writable {_GROUP0_WRITABLE}",
)
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_group_write_by_group_0_is_refused(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """Group 0 gets no allowance any more: members of a root group are not all root."""
    runner = _trust_runner(tmp_path, hide_system_uv=False, as_root=True)
    result = _run(shell, runner, "--pwshpy-uv", str(_SYSTEM_WIDE_UV), env=_trust_env(tmp_path))
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"its directory {_GROUP0_WRITABLE} is writable by group 0" in result.stderr, result.stderr


def _acl_dir(path: Path) -> Path | None:
    """A 0755 directory of this user's with a named-user write ACL, or None where ACLs are unsupported."""
    path.mkdir()
    path.chmod(0o755)
    setfacl = shutil.which("setfacl")
    if setfacl is None:
        return None
    done = subprocess.run([setfacl, "-m", "u:65534:rwx", str(path)], capture_output=True, check=False)  # noqa: S603
    return path if done.returncode == 0 else None


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_directory_with_a_write_acl_is_refused(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """A named-user write ACL refuses the uv: as '+' where ls shows it, as the mask's group write on busybox."""
    acl = _acl_dir(tmp_path / "acl-bin")
    if acl is None:
        pytest.skip("setfacl is missing or this filesystem has no POSIX ACLs")
    uv = _uv_stand_in_at(acl)
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True, trust_my_uid=True)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, acl))
    assert result.returncode == 127, result.stdout + result.stderr
    reasons = (f"its directory {acl} carries an ACL", f"its directory {acl} is writable by group {acl.stat().st_gid}")
    line = next((x for x in result.stderr.splitlines() if x.startswith(f"{_UV_SKIPPED} {uv}:")), "")
    if shell_id == "busybox-ash":
        assert any(reason in line for reason in reasons), result.stderr
    else:
        assert reasons[0] in line, result.stderr


@pytest.mark.skipif(
    not (Path("/bin").is_symlink() and Path("/usr/bin/python3").exists()),
    reason="needs a merged-/usr host (/bin -> usr/bin) with /usr/bin/python3",
)
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_pin_through_merged_usr_is_accepted(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """/bin/python3 passes the /bin -> usr/bin link and python3's own link and is accepted, then run.

    python3 stands in for uv and fails on the file ``run``; the refusal message must be absent. This
    test's own managed-Python directory is not root's, so its check is taken as passed.
    """
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True)
    runner.write_text(without_python_dir_check(runner.read_text(encoding="utf-8"), powershell=False), encoding="utf-8")
    result = _run(shell, runner, "--pwshpy-no-install-uv", "--pwshpy-uv", "/bin/python3", env=_trust_env(tmp_path))
    assert _PIN_REFUSED not in result.stderr, result.stderr
    assert result.returncode == 2, result.stdout + result.stderr
    assert "can't open file" in result.stderr, result.stderr


# --- the euid probe fails closed (fix round 3) ----------------------------------------------------

#: The runner's fixed id locations, and what a test puts in their place to simulate a system with
#: id at none of them (one counted substitution).
_FIXED_IDS = (
    "/usr/bin/id /bin/id /usr/sbin/id /sbin/id /run/current-system/sw/bin/id \\\n"
    "        /run/current-system/profile/bin/id"
)


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("probe", ["planted-id-on-path", "no-id", "id-answers-garbage"])
def test_an_unanswered_euid_probe_applies_the_root_rule(
    tmp_path: Path, shell_id: str, shell: list[str], probe: str
) -> None:
    """With no id at a fixed path that answers a decimal uid, the run is treated as root.

    Never a PATH lookup: a planted id answering 1000 would turn a root run into "not root" and
    switch the trust rule (and the fixed helper PATH) off. Treated as root, the planted uv first on
    PATH is skipped - the strict rule applies - and the planted id never runs.
    """
    planted = _planted_uv(tmp_path)
    marker = tmp_path / "ran.txt"
    _marker_tool(planted.parent, "id", marker, body="echo 1000")
    fixed = tmp_path / "fixed"
    fixed.mkdir()
    replacement = " ".join(str(fixed / f"id{n}") for n in range(6))
    if probe == "id-answers-garbage":
        _marker_tool(fixed, "id0", tmp_path / "garbage.txt", body="echo not-a-uid")
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=None)
    text = runner.read_text(encoding="utf-8")
    assert text.count(_FIXED_IDS) == 1
    # Treated as root, the run would first refuse its cache below this test's own directory ([98]).
    text = _trusting_the_cache(text.replace(_FIXED_IDS, replacement))
    runner.write_text(text, encoding="utf-8", newline="\n")
    environment = _trust_env(tmp_path, planted.parent)
    if probe == "no-id":
        # No id anywhere the runner could reach: the planted one goes, and PATH holds only the
        # planted directory plus the helpers the runner needs before it resets PATH.
        (planted.parent / "id").unlink()
        helpers = link_tools(tmp_path / "no-id-bin", ("base64", "sha256sum", "cut", "tr", "sed", "cat"))
        environment["PATH"] = os.pathsep.join([str(planted.parent), str(helpers)])
    # The shell by full path: the test's own PATH may no longer hold it.
    shell = [shutil.which(shell[0]) or shell[0], *shell[1:]]
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=environment)
    assert not marker.exists(), "the runner asked an id on PATH"
    assert _reported_uv(result) is None, result.stdout + result.stderr
    assert f"{_UV_SKIPPED} {planted}: its directory {planted.parent} is writable by every account" in result.stderr


#: The PATH a root run gives its own helpers (user decision): system directories only, no /usr/local.
_ROOT_HELPER_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/run/current-system/sw/bin:/run/current-system/profile/bin"


def test_the_root_helper_path_is_system_dirs_only(tmp_path: Path) -> None:
    """The fixed helper PATH is exactly the decided list: /usr/local is not trusted for root's helpers."""
    runner = _trust_runner(tmp_path, hide_system_uv=False)
    text = runner.read_text(encoding="utf-8")
    assert text.count(f"PATH={_ROOT_HELPER_PATH}\n") == 1
    assert "/usr/local/sbin:" not in text
    assert "/usr/local/bin:" not in text


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_helper_in_usr_local_bin_is_not_used(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """A tar/ls/base64 in /usr/local/bin is not root's helper. A temp dir stands in for /usr/local/bin.

    It sits first on the caller's PATH, as /usr/local/bin does on most hosts; the root run resets
    PATH to the system directories, so none of its tools runs (busybox ash runs its own applets
    either way).
    """
    usr_local_bin = tmp_path / "usr-local-bin"
    usr_local_bin.mkdir()
    marker = tmp_path / "ran.txt"
    _marker_tool(usr_local_bin, "ls", marker, body="echo 'drwxr-xr-x 2 0 0 4096 Jan  1 00:00 x'")
    for name in ("tar", "base64", "sha256sum", "cut", "sed"):
        _marker_tool(usr_local_bin, name, marker, body=f'exec "{_real(name)}" "$@"')
    planted = _planted_uv(tmp_path)
    runner = _trust_runner(tmp_path, hide_system_uv=True, as_root=True)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, usr_local_bin, planted.parent))
    assert not marker.exists(), f"helpers from the /usr/local/bin stand-in ran as root: {marker.read_text()}"
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_UV_SKIPPED} {planted}: its directory {planted.parent} is writable by every account" in result.stderr


# --- [90] the .sh takes every value literally ---------------------------------------------------------


def _work_dir(tmp_path: Path) -> Path:
    """An empty working directory: uv queries a .venv in the cwd or above it, which would answer
    before the PATH python these tests plant."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return work


def _run_in(
    shell: list[str], runner: Path, *args: str, env: dict[str, str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv from resolved shell + our own artefact
        [*shell, str(runner), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        env=env,
        cwd=cwd,
    )


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    "spec", ["pkg$HOME", "pkg`echo x`", 'pkg"q', "pkg[ab]"], ids=["dollar", "backtick", "double-quote", "glob"]
)
def test_a_uv_arg_is_never_expanded_by_the_runner(tmp_path: Path, shell_id: str, shell: list[str], spec: str) -> None:
    """[90]: a --with spec reaches uv exactly as packed: the runner once held the list in double quotes."""
    entry = tmp_path / "app.py"
    entry.write_text("print('never run: uv is a recording double')\n")
    runner = _pack_sh(entry, tmp_path / "app.sh", with_packages=[spec])
    record = tmp_path / "argv.txt"
    uv = write_recording_uv(tmp_path, record)
    work = _work_dir(tmp_path)
    (work / "pkga").write_text("bait\n", encoding="utf-8")
    result = _run_in(shell, runner, "--pwshpy-uv", str(uv), env=_env(tmp_path), cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    argv = record.read_text(encoding="utf-8").splitlines()
    assert argv[2:4] == ["--with", spec], argv


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_packed_file_name_with_wildcards_is_verified_literally(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """[90]: the hash list is never globbed, so a cwd file a 'd[1].json' line matches changes nothing."""
    entry = _project(tmp_path, exit_code=3)
    data = tmp_path / "d[1].json"
    data.write_text("{}\n", encoding="utf-8")
    runner = _pack_sh(entry, tmp_path / "app.sh", include=[str(data)])
    digest = hashlib.sha256(data.read_bytes()).hexdigest()
    work = _work_dir(tmp_path)
    (work / f"{digest}  d1.json").write_text("bait\n", encoding="utf-8")
    result = _run_in(shell, runner, env=_env(tmp_path), cwd=work)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "greeting:hello from the submodule" in result.stdout


# --- [89] as root only a uv-managed Python runs ------------------------------------------------------
# uv picks the interpreter, and EXECUTES every candidate it considers (it asks each for its version),
# so a python planted in a PATH directory another account can write would run as root. As root the
# runner passes --python-preference only-managed, moves uv's project discovery to /, and drops the
# variables that name an interpreter outright. Downloads are off in every run (_trust_env), so nothing
# reaches the network.

_ENTRY_REPORTING_PYTHON = """import sys

print("python:" + sys.executable)
"""
#: uv's refusal when `uv python find --system --python-preference only-managed` finds nothing, which an
#: elevated run passes on (measured with uv 0.13.0).
_NO_MANAGED_PYTHON = "No interpreter found in managed installations"


def _python_runner(
    tmp_path: Path,
    *,
    as_root: bool,
    source: str = _ENTRY_REPORTING_PYTHON,
    with_packages: Sequence[str] = (),
    real_data_home: bool = False,
    entry_name: str = "which_python.py",
    judge_cache: bool = False,
    judge_uv_cache: bool = False,
) -> tuple[Path, Path]:
    """A which-python .sh runner (root probe forced when ``as_root``) and a uv it trusts, in a tree this
    test owns that counts as root's. ``source`` replaces the packed script, ``entry_name`` names it;
    ``real_data_home``, ``judge_cache`` and ``judge_uv_cache`` as for :func:`_force_probe`."""
    entry = tmp_path / entry_name
    entry.write_text(source)
    runner = _pack_sh(
        entry,
        tmp_path / "which_python.sh",
        as_root=as_root,
        with_packages=list(with_packages),
        real_data_home=real_data_home,
        judge_cache=judge_cache,
        judge_uv_cache=judge_uv_cache,
    )
    text = runner.read_text(encoding="utf-8")
    assert text.count(str(_SYSTEM_WIDE_UV)) == 1
    text = text.replace(str(_SYSTEM_WIDE_UV), str(tmp_path / "no-system-uv"))
    assert text.count(_TRUSTED_UIDS) == 1
    text = text.replace(_TRUSTED_UIDS, f"PWSHPY_TRUSTED_UIDS='0 {tmp_path.stat().st_uid}'\n")
    runner.write_text(text, encoding="utf-8", newline="\n")
    return runner, _own_tree(tmp_path, ancestor_mode=0o755)


def _reported_python(result: subprocess.CompletedProcess[str]) -> str | None:
    for line in result.stdout.splitlines():
        if line.startswith("python:") and line[7:]:
            return line[7:].strip()
    return None


def _needs_managed_python() -> Path:
    managed = trusted_managed_python()
    if managed is None:
        pytest.skip("this host has no uv-managed Python (and the test must not download one)")
    return managed


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(("as_root", "planted_runs"), [(True, False), (False, True)], ids=["root", "not-root"])
def test_as_root_a_python_planted_first_on_path_never_runs(
    tmp_path: Path, shell_id: str, shell: list[str], as_root: bool, planted_runs: bool
) -> None:
    """[89]: with no managed Python, a root run refuses rather than run the PATH python; not root
    (the control), uv runs the planted one."""
    runner, uv = _python_runner(tmp_path, as_root=as_root)
    marker = tmp_path / "planted-ran.txt"
    planted = write_planted_python(tmp_path / "planted-bin", marker)
    environment = _trust_env(tmp_path, uv.parent, planted.parent, no_managed=True)
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    if planted_runs:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file(), "the control never ran the planted python"
        return
    assert not marker.exists(), "the root run executed the planted python: " + marker.read_text()
    assert _reported_python(result) is None, result.stdout
    assert _NO_MANAGED_PYTHON in result.stderr, result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_an_installed_managed_python_runs(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """[89]: the positive control - with a managed Python installed, the root run runs on it."""
    managed = _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=True)
    marker = tmp_path / "planted-ran.txt"
    planted = write_planted_python(tmp_path / "planted-bin", marker)
    result = _run_in(
        shell,
        runner,
        "--pwshpy-no-install-uv",
        env=_trust_env(tmp_path, uv.parent, planted.parent),
        cwd=_work_dir(tmp_path),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    reported = _reported_python(result)
    assert reported is not None and managed.resolve() in Path(reported).resolve().parents, result.stdout
    assert not marker.exists(), "the planted python ran"


@pytest.mark.parametrize(("as_root", "planted_runs"), [(True, False), (False, True)], ids=["root", "not-root"])
def test_as_root_a_python_version_file_above_the_cache_is_ignored(
    tmp_path: Path, as_root: bool, planted_runs: bool
) -> None:
    """[89]: uv reads .python-version from the script's directory up, and a path there beats only-managed."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root)
    marker = tmp_path / "planted-ran.txt"
    planted = write_planted_python(tmp_path / "planted-bin", marker)
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / ".python-version").write_text(f"{planted}\n", encoding="utf-8")
    result = _run_in(
        ["sh"], runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, uv.parent), cwd=_work_dir(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is planted_runs, result.stdout + result.stderr


@pytest.mark.parametrize("variable", ["UV_PYTHON", "VIRTUAL_ENV", "CONDA_PREFIX"])
@pytest.mark.parametrize(("as_root", "planted_runs"), [(True, False), (False, True)], ids=["root", "not-root"])
def test_as_root_a_variable_that_names_an_interpreter_is_dropped(
    tmp_path: Path, variable: str, as_root: bool, planted_runs: bool
) -> None:
    """[89]: UV_PYTHON naming a path, or an active virtual or conda environment, each beats
    only-managed; as root the runner drops the variable and says so, not root it reaches uv."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root)
    marker = tmp_path / "planted-ran.txt"
    if variable == "UV_PYTHON":
        value = str(write_planted_python(tmp_path / "planted-bin", marker))
    else:
        value = str(write_planted_environment(tmp_path / "planted-env", marker))
    environment = {**_trust_env(tmp_path, uv.parent), variable: value}
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is planted_runs, result.stdout + result.stderr
    assert (f"pwshpy: ignoring {variable}" in result.stderr) is not planted_runs, result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root"])
def test_the_uv_command_line_carries_only_managed_exactly_as_root(
    tmp_path: Path, shell_id: str, shell: list[str], as_root: bool
) -> None:
    """[89]: the argv uv receives - only-managed and the / project anchor as root, else neither."""
    runner, _ = _python_runner(tmp_path, as_root=as_root)
    leaf = tmp_path / "rec" / "bin"
    leaf.mkdir(parents=True)
    record = tmp_path / "argv.txt"
    uv = write_recording_uv(leaf, record)
    leaf.chmod(0o755)
    (tmp_path / "rec").chmod(0o755)
    result = _run_in(shell, runner, "--pwshpy-uv", str(uv), env=_trust_env(tmp_path), cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    argv = record.read_text(encoding="utf-8").splitlines()
    if as_root:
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
        assert argv[:12] == ["run", "--no-project", *managed], argv
        assert argv[12].startswith("/") and argv[12].endswith("/" + SHIM_MODULE), argv
        found = [line for line in Path(f"{record}.python").read_text(encoding="utf-8").splitlines() if ":" not in line]
        assert found == [
            "python",
            "find",
            "--no-config",
            "--directory",
            "/",
            "--system",
            "--python-preference",
            "only-managed",
        ], found
    else:
        assert argv[:2] == ["run", "--no-project"], argv
        assert "--python-preference" not in argv and "--project" not in argv, argv
        # Not root, the runner is shim-free: uv runs the entry itself.
        assert "--directory" not in argv and argv[2].endswith("/which_python.py"), argv


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_the_variables_that_steer_the_managed_python_are_dropped(
    tmp_path: Path, shell_id: str, shell: list[str], as_root: bool
) -> None:
    """[59]: another install dir, config file, mirror or download list never reaches uv as root;
    not root (the control) each reaches it unchanged."""
    runner, _ = _python_runner(tmp_path, as_root=as_root)
    leaf = tmp_path / "rec" / "bin"
    leaf.mkdir(parents=True)
    record = tmp_path / "argv.txt"
    uv = write_recording_uv(leaf, record)
    leaf.chmod(0o755)
    (tmp_path / "rec").chmod(0o755)
    steering = {name: str(tmp_path / f"steer-{name.lower()}") for name in MANAGED_PYTHON_VARIABLES}
    environment = {**_trust_env(tmp_path), **steering}
    result = _run_in(shell, runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    lines = record.read_text(encoding="utf-8").splitlines()
    recorded = dict(line[4:].split("=", 1) for line in lines if line.startswith("env:"))
    for name, value in steering.items():
        dropped_line = f"pwshpy: ignoring {name}" in result.stderr
        if as_root:
            # The runner names its own install directory (the account's), never the caller's.
            assert recorded.get(name) != value and dropped_line, (name, recorded, result.stderr)
        else:
            assert recorded.get(name) == value and not dropped_line, (name, recorded, result.stderr)


def _recording_python_runner(
    tmp_path: Path,
    *,
    as_root: bool,
    real_data_home: bool = False,
    with_packages: Sequence[str] = (),
    judge_cache: bool = False,
) -> tuple[Path, Path, Path]:
    """A which-python runner whose uv is a recording double in a tree counted as root's: the runner,
    the double, and the file it records the ``uv run`` call into. ``with_packages`` and ``judge_cache``
    as for :func:`_python_runner`."""
    runner, _ = _python_runner(
        tmp_path, as_root=as_root, real_data_home=real_data_home, with_packages=with_packages, judge_cache=judge_cache
    )
    leaf = tmp_path / "rec" / "bin"
    leaf.mkdir(parents=True)
    record = tmp_path / "argv.txt"
    uv = write_recording_uv(leaf, record)
    leaf.chmod(0o755)
    (tmp_path / "rec").chmod(0o755)
    return runner, uv, record


def _caller_home_env(tmp_path: Path) -> dict[str, str]:
    """[159]: the caller's own HOME, XDG directories, netrc and uv credentials directory, each its own path
    (XDG_STATE_HOME is left unset: the shim must remove what the caller did not have)."""
    names = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "NETRC", "UV_CREDENTIALS_DIR")
    return {name: str(tmp_path / ("caller-" + name.lower())) for name in names}


def _caller_temp_env(tmp_path: Path) -> dict[str, str]:
    """[159] round 3: the caller's own TMPDIR, TMP and TEMP, each an existing directory of its own."""
    temp = {name: tmp_path / ("caller-" + name.lower()) for name in ("TMPDIR", "TMP", "TEMP")}
    for directory in temp.values():
        directory.mkdir()
    return {name: str(directory) for name, directory in temp.items()}


def _recorded_variables(record: Path) -> dict[str, str]:
    lines = record.read_text(encoding="utf-8").splitlines()
    return dict(line[4:].split("=", 1) for line in lines if line.startswith("env:"))


def _passwd_data_home() -> Path:
    """The data directory the passwd database gives this process's account (POSIX only)."""
    if sys.platform == "win32":  # pragma: no cover - this module is POSIX-only
        raise AssertionError("POSIX only")
    return Path(pwd.getpwuid(os.geteuid()).pw_dir) / ".local" / "share"


@pytest.mark.xdist_group(REAL_ACCOUNT_CACHE_GROUP)
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_the_managed_python_dir_is_the_accounts_own(
    tmp_path: Path, shell_id: str, shell: list[str], as_root: bool
) -> None:
    """[93]: as root uv's managed-Python directory is the passwd home's, whatever HOME and XDG_DATA_HOME
    say, and PYTHONHOME / PYTHONPATH are dropped with a line each; not root (the control) the runner
    names no directory and both variables reach uv unchanged. [X22 C1]: the cache directory likewise,
    whatever XDG_CACHE_HOME says."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root, real_data_home=True)
    library = {"PYTHONHOME": str(tmp_path / "planted-home"), "PYTHONPATH": str(tmp_path / "planted-path")}
    elsewhere = str(tmp_path / "elsewhere")
    environment = {**_trust_env(tmp_path), **library, "XDG_DATA_HOME": elsewhere, "XDG_CACHE_HOME": elsewhere}
    environment.pop("UV_PYTHON_INSTALL_DIR")
    with removing_a_new_account_temp_dir():
        result = _run_in(shell, runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    # [X22 C1] the cache as well, named from the same passwd home (the recording uv writes nothing there).
    account_cache = str(_passwd_data_home().parent.parent / ".cache" / "uv")
    if as_root:
        assert recorded.get("UV_PYTHON_INSTALL_DIR") == str(_passwd_data_home() / "uv" / "python"), recorded
        assert recorded.get("UV_CACHE_DIR") == account_cache, recorded
    else:
        assert "UV_PYTHON_INSTALL_DIR" not in recorded and "UV_CACHE_DIR" not in recorded, recorded
    for name, value in library.items():
        dropped_line = f"pwshpy: ignoring {name}" in result.stderr
        if as_root:
            assert name not in recorded and dropped_line, (name, recorded, result.stderr)
        else:
            assert recorded.get(name) == value and not dropped_line, (name, recorded, result.stderr)


# --- [X21 P2/P3] what the caller's environment still decided in a root run ---------------------------


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("kind", LIBRARY_PATH_PLANTS)
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_no_library_path_from_the_callers_environment_reaches_the_python(
    tmp_path: Path, shell_id: str, shell: list[str], kind: str, as_root: bool
) -> None:
    """[X21 P2]: uv run loads the env file UV_ENV_FILE names despite --no-config (one holding
    PYTHONPATH put the caller's sitecustomize ahead of the standard library), and a script without a
    PEP 723 block runs on the interpreter itself with the user site-packages on (from PYTHONUSERBASE,
    or below HOME, which some sudo setups keep). As root none of them reaches the Python; not root
    (the control) each one runs."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root)
    marker = tmp_path / "planted-library-ran.txt"
    environment = _trust_env(tmp_path, uv.parent)
    environment.update(plant_library_path(tmp_path, kind, marker, home=Path(environment["HOME"])))
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is not as_root, result.stdout + result.stderr
    assert _reported_python(result) is not None, result.stdout


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_uv_takes_its_default_package_sources_cache_and_no_env_file(tmp_path: Path, as_root: bool) -> None:
    """[X21 P2/P3], user decision "Drop them too": as root every variable naming a package index, a
    find-links location, an insecure host, a cache directory or an env file, and PYTHONUSERBASE, is
    dropped with a line each, before uv python find already; the user site-packages is off and uv run
    gets --no-env-file. Not root (the control), each reaches uv unchanged and nothing is added."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
    given = {name: str(tmp_path / f"given-{name.lower()}") for name in (*UV_SOURCE_VARIABLES, "PYTHONUSERBASE")}
    environment = {**_trust_env(tmp_path), **given}
    result = _run_in(["sh"], runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    argv = record.read_text(encoding="utf-8").splitlines()
    recorded = _recorded_variables(record)
    for name, value in given.items():
        dropped_line = f"pwshpy: ignoring {name}" in result.stderr
        if as_root:
            # Dropped; UV_CACHE_DIR is then named again, from the account ([X22 C1]), never the caller's.
            assert recorded.get(name) != value and dropped_line, (name, recorded, result.stderr)
        else:
            assert recorded.get(name) == value and not dropped_line, (name, recorded, result.stderr)
    if as_root:
        assert recorded.get("PYTHONNOUSERSITE") == "1" and "--no-env-file" in argv, (recorded, argv)
        found = _recorded_variables(Path(f"{record}.python"))
        assert all(found.get(name) != value for name, value in given.items()), found  # before uv python find
    else:
        assert "PYTHONNOUSERSITE" not in recorded and "--no-env-file" not in argv, (recorded, argv)


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_uv_caches_in_the_accounts_own_cache_never_the_callers(tmp_path: Path, as_root: bool) -> None:
    """[X21 P3], [X22 C1]: as root UV_CACHE_DIR is dropped and uv's cache is named from the account's
    passwd home (<home>/.cache/uv), never from XDG_CACHE_HOME or HOME, which sudo -E or env_keep can
    hand over (cached script environments and wheels run as root), with one line on stderr. In a test
    the account's cache home is answered inside tmp_path (with_account_cache_home), never the real
    user's ([93]). Not root (the control), the caller's UV_CACHE_DIR is used, the account's cache is
    never created and no line is printed."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root)
    caller_cache, caller_xdg = tmp_path / "caller-cache", tmp_path / "caller-xdg-cache"
    environment = {
        **_trust_env(tmp_path, uv.parent),
        "UV_CACHE_DIR": str(caller_cache),
        "XDG_CACHE_HOME": str(caller_xdg),
    }
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert caller_cache.exists() is not as_root, result.stderr
    assert not caller_xdg.exists(), result.stderr
    account_cache = default_uv_cache_dir(tmp_path)
    assert account_cache.is_dir() is as_root, result.stderr
    assert (f"pwshpy: uv caches in {account_cache}:" in result.stderr) is as_root, result.stderr


@pytest.mark.parametrize(
    "where", ["private-control", "uv-cache", "account-cache-home", "bucket", "below-bucket-control"]
)
def test_as_root_a_uv_cache_another_account_can_modify_is_refused(tmp_path: Path, where: str) -> None:
    """[430]: as root the uv cache the run names (<account cache>/uv, [X22 C1]) is judged before uv runs,
    the directory, every one above it and every entry directly in it (uv's buckets such as wheels-v5), as
    a uv is: uv runs the wheels and script environments it keeps there as root. World-writable, the run
    stops with 127 naming the directory and runs nothing. The private control passes the check and names
    the cache it uses, and so does a directory open deeper than the buckets: the check does not reach it
    (an account's cache holds hundreds of thousands of entries)."""
    runner, uv = _python_runner(tmp_path, as_root=True, judge_uv_cache=True)
    account = tmp_path / "default-cache"
    uv_cache = default_uv_cache_dir(tmp_path)
    opened = account
    if where == "account-cache-home":
        _cache_root(account, mode=0o777)
    else:
        _cache_root(account, mode=0o755)
        opened = uv_cache
        if where == "uv-cache":
            _cache_root(uv_cache, mode=0o777)
        elif where in ("bucket", "below-bucket-control"):
            _cache_root(uv_cache, mode=0o755)
            opened = uv_cache / "wheels-v5"
            if where == "bucket":
                _cache_root(opened, mode=0o777)
            else:
                _cache_root(opened, mode=0o755)
                opened = opened / "pypi"
                _cache_root(opened, mode=0o777)
    result = _run_in(
        ["sh"], runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, uv.parent), cwd=_work_dir(tmp_path)
    )
    refusal = f"pwshpy pack: refusing uv's cache directory {uv_cache}: "
    if where.endswith("-control"):
        # The deeper directory is still there and still open, and was simply not judged.
        assert where == "private-control" or opened.is_dir(), opened
        assert refusal not in result.stderr, result.stderr
        assert f"pwshpy: uv caches in {uv_cache}:" in result.stderr, result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    line = next((line for line in result.stderr.splitlines() if refusal in line), "")
    assert f"{opened} is writable by every account" in line, result.stderr
    assert "pwshpy: uv caches in" not in result.stderr, result.stderr
    assert _reported_python(result) is None, result.stdout


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_uv_and_git_run_with_the_accounts_own_home(tmp_path: Path, as_root: bool) -> None:
    """[159] (user decision: own HOME for uv): as root uv and the git it runs got the HOME, XDG
    directories, NETRC and UV_CREDENTIALS_DIR sudo -E or env_keep handed over, so they read the
    caller's netrc, credentials and git credential store and wrote below the caller's home. Now uv
    gets the account's own (its passwd home, answered inside tmp_path here; the cache and data
    directories the runner names; <home>/.config; the rest unset to their defaults below that home),
    and each caller value travels to the shim under PWSHPY_PACK_CALLER_<NAME>, the names in
    PWSHPY_PACK_CALLER. The control (not root) hands uv the caller's environment untouched."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
    caller = _caller_home_env(tmp_path)
    environment = {**_trust_env(tmp_path, uv.parent), **caller}
    environment.pop("XDG_STATE_HOME", None)
    result = _run_in(["sh"], runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    if not as_root:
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
    assert handed == {**dict.fromkeys(HOME_VARIABLES), **caller}, handed
    assert f"pwshpy: setting HOME={home}: " in result.stderr, result.stderr


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_uv_and_git_get_a_private_temporary_directory(tmp_path: Path, as_root: bool) -> None:
    """[159] round 3: as root uv, git and the build backends uv runs made their temporary files below the
    caller's TMPDIR (or TMP, TEMP), which sudo -E or env_keep hand over: a directory root creates there
    the caller can swap for a link. All three now name <account cache>/pwshpy-tmp, mode 0700, and each
    caller value travels to the shim; the control keeps the caller's."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
    caller = _caller_temp_env(tmp_path)
    environment = {**_trust_env(tmp_path, uv.parent), **caller}
    result = _run_in(["sh"], runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    if not as_root:
        assert {name: recorded.get(name) for name in caller} == caller, recorded
        return
    private = default_uv_cache_dir(tmp_path).parent / "pwshpy-tmp"
    assert {name: recorded.get(name) for name in caller} == dict.fromkeys(caller, str(private)), recorded
    assert private.stat().st_mode & 0o777 == 0o700
    assert {name: recorded.get(f"{CALLER_ENV_VAR}_{name}") for name in caller} == caller, recorded


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_the_script_gets_the_callers_home_back(tmp_path: Path, as_root: bool) -> None:
    """[159]: the packed script itself, started by a real uv through the shim, sees the caller's HOME
    and XDG directories again, and no XDG_STATE_HOME the caller did not have, as it gets the caller's
    PATH back ([107]). The same for TMPDIR, TMP and TEMP (round 3). A caller value that is the empty
    string comes back empty, not unset (XDG_CONFIG_HOME and TMP here)."""
    _needs_managed_python()
    names = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "NETRC", "XDG_STATE_HOME")
    names += ("TMPDIR", "TMP", "TEMP")
    source = f"import os\nfor name in {names!r}:\n    print('home:' + name + '=' + os.environ.get(name, '<unset>'))\n"
    runner, uv = _python_runner(tmp_path, as_root=as_root, source=source)
    caller = {**_caller_home_env(tmp_path), **_caller_temp_env(tmp_path), "XDG_CONFIG_HOME": "", "TMP": ""}
    del caller["TEMP"]
    environment = {**_trust_env(tmp_path, uv.parent), **caller}
    environment.pop("XDG_STATE_HOME", None)
    environment.pop("TEMP", None)
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    seen = dict(line[5:].split("=", 1) for line in result.stdout.splitlines() if line.startswith("home:"))
    expected = {name: caller.get(name, "<unset>") for name in names}
    assert seen == expected, result.stdout


def test_not_root_a_preset_hand_over_marker_takes_nothing_from_the_script(tmp_path: Path) -> None:
    """[159] round 4, the .sh twin of the .ps1's preset-marker control: a run that is not root hands
    nothing over, so a hand-over marker the caller's environment carries must not reach a shim, which
    would remove every name it can restore from the script's environment (no HOME, XDG directories or
    TMPDIR). The .sh starts the shim only as root (the .ps1 removes the marker instead, its shim runs
    every time), so the script sees the caller's values. Live: a runner that starts the shim here too
    fails it."""
    _needs_managed_python()
    names = ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "NETRC", "TMPDIR")
    source = f"import os\nfor name in {names!r}:\n    print('home:' + name + '=' + os.environ.get(name, '<unset>'))\n"
    runner, uv = _python_runner(tmp_path, as_root=False, source=source)
    caller = {**_caller_home_env(tmp_path), "TMPDIR": _caller_temp_env(tmp_path)["TMPDIR"]}
    environment = {**_trust_env(tmp_path, uv.parent), **caller, CALLER_ENV_VAR: "x"}
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    seen = dict(line[5:].split("=", 1) for line in result.stdout.splitlines() if line.startswith("home:"))
    assert seen == {name: caller[name] for name in names}, result.stdout


#: What uv's installer reads besides HOME (its install directory and download-URL variables), and what
#: curl and wget read (proxies, certificate roots, rc files), each a choice the caller would make for root.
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


def _with_local_uv_installer(runner: Path, installer: Path) -> Path:
    """``runner`` with a curl double that downloads ``installer`` (and a wget double never reached); the
    download's handling, the installer step and the search after it stay the shipped code. The log."""
    doubles = runner.parent / "download-bin"
    doubles.mkdir()
    log = runner.parent / "downloads.txt"
    curl = write_download_double(doubles, "curl", log=log, serve=installer)
    wget = write_download_double(doubles, "wget", log=log, serve=None, exit_code=4)
    with_download_doubles(runner, curl=curl, wget=wget, powershell=False)
    return log


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_the_uv_installer_installs_into_the_accounts_own_home(tmp_path: Path, as_root: bool) -> None:
    """[159]/[R3] round 3: as root the installer ran with the caller's HOME and the caller's installer,
    proxy and certificate variables, which sudo -E or env_keep hand over, so it put a root-owned uv in
    the caller's ~/.local/bin (and the caller chose where it came from and where it landed), and the
    uv search looked in the caller's home, not root's. Here no uv is anywhere, the caller's HOME is a
    0777 directory and every steering variable is set; a local installer stands in for astral.sh's,
    records the environment it got and installs the recording uv below its HOME. As root it gets the
    account's own home (answered inside tmp_path) and none of the variables, the uv lands there and
    runs, and nothing is created in the caller's home; the control installs into the caller's."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
    source_bin = uv.parent
    installer_env = tmp_path / "installer-env.txt"
    installer = tmp_path / "local-uv-install.sh"
    installer.write_text(
        f'env > "{installer_env}"\nmkdir -p "$HOME/.local/bin"\ncp -p "{source_bin}"/* "$HOME/.local/bin/"\n',
        encoding="utf-8",
    )
    _with_local_uv_installer(runner, installer)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    caller_home.chmod(0o777)
    steering = {name: str(tmp_path / ("steer-" + name.lower())) for name in _INSTALLER_STEERING}
    # The caller's TMPDIR exists, as a real one does: a run that is not root downloads the installer there.
    Path(steering["TMPDIR"]).mkdir()
    environment = {**_trust_env(tmp_path), **steering, "HOME": str(caller_home)}
    environment["PATH"] = "/usr/bin:/bin"
    result = _run_in(["sh"], runner, env=environment, cwd=_work_dir(tmp_path))
    got = dict(line.split("=", 1) for line in installer_env.read_text(encoding="utf-8").splitlines() if "=" in line)
    if not as_root:
        assert got["HOME"] == str(caller_home), got
        assert (caller_home / ".local" / "bin" / "uv").is_file(), result.stderr
        assert list(Path(steering["TMPDIR"]).iterdir()) == [], "the downloaded installer was left behind"
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert got["HOME"] == str(tmp_path), got
    assert [name for name in _INSTALLER_STEERING if name in got] == [], got
    assert record.is_file(), result.stderr
    assert (tmp_path / ".local" / "bin" / "uv").is_file(), result.stderr
    assert list(caller_home.iterdir()) == [], result.stderr


#: The start of the failure a run prints when neither downloader delivered uv's installer.
_INSTALLER_NOT_DOWNLOADED = "could not download uv's installer from https://astral.sh/uv/install.sh ("


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root"])
@pytest.mark.parametrize("downloads", ["both-fail", "both-empty", "wget-fallback-serves"])
def test_a_failed_installer_download_is_named_and_wget_is_tried(tmp_path: Path, as_root: bool, downloads: str) -> None:
    """[R3] round 4: the installer was piped into sh ("curl | sh"), whose status is sh's, 0 for the
    empty input a failed download leaves, so a run that could not download it (as root behind a
    proxy the caller's environment named, which a root run drops) ended in the uv trust remedy, and
    wget was never tried. The download now goes to a file first: curl failing (exit 6) falls back to
    wget, and when wget fails too (exit 4) the run stops with 127 naming the download, each exit
    status and, as root, how to give root a proxy or a uv; when wget delivers, the installation runs.
    Round 5: a downloader that exits 0 without delivering a file counts as failed, and when neither
    delivers, the installer's directory is gone (not root) or keeps nothing of the failed downloads, a
    partial or an empty file wget left (root's private one)."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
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
    with_download_doubles(runner, curl=curl, wget=wget, powershell=False)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    caller_temp = tmp_path / "caller-temp"
    caller_temp.mkdir()
    environment = {**_trust_env(tmp_path), "HOME": str(caller_home), "PATH": "/usr/bin:/bin"}
    environment["TMPDIR"] = str(caller_temp)
    result = _run_in(["sh"], runner, env=environment, cwd=_work_dir(tmp_path))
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
    if as_root:
        private = default_uv_cache_dir(tmp_path).parent / "pwshpy-tmp"
        assert private.is_dir() and list(private.iterdir()) == [], "the installer was left behind"
    assert list(caller_temp.iterdir()) == [], "the installer's directory was left behind"
    assert ("install uv for root beforehand" in failure) is as_root, failure
    assert "after installation" not in result.stderr and "chmod go-w" not in result.stderr, result.stderr
    assert not record.exists(), "uv ran"


def test_a_run_finds_its_installer_downloaders_by_name_on_path(tmp_path: Path) -> None:
    """[R3] round 5, the twin of the .ps1's: every other installer test replaces the downloaders with
    doubles named by absolute path, so the lookup a real run makes on PATH never ran. Here the shipped
    list ('curl -LsSf -o', 'wget -q -O') stays and doubles named curl and wget lead PATH: both are found
    by name and called with the shipped flags, curl failing and wget delivering."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=False)
    assert runner.read_text(encoding="utf-8").count(SH_INSTALLER_DOWNLOADERS) == 1
    installer = tmp_path / "local-uv-install.sh"
    installer.write_text(f'mkdir -p "$HOME/.local/bin"\ncp -p "{uv.parent}"/* "$HOME/.local/bin/"\n')
    doubles = tmp_path / "download-bin"
    doubles.mkdir()
    log = tmp_path / "downloads.txt"
    write_download_double(doubles, "curl", log=log, serve=None, exit_code=6)
    write_download_double(doubles, "wget", log=log, serve=installer)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    environment = {**_trust_env(tmp_path, doubles), "HOME": str(caller_home)}
    result = _run_in(["sh"], runner, env=environment, cwd=_work_dir(tmp_path))
    url = "https://astral.sh/uv/install.sh"
    assert log.read_text(encoding="utf-8").splitlines() == [f"curl {url}", f"wget {url}"], result.stderr
    assert result.returncode == 0, result.stdout + result.stderr
    assert record.is_file(), result.stderr


def _write_umask_double(directory: Path, name: str, log: Path) -> Path:
    """A downloader double that records the umask it runs under in ``log`` and fails (exit 6)."""
    double = directory / name
    double.write_text(f"#!/bin/sh\numask >> '{log}'\nexit 6\n", encoding="utf-8", newline="\n")
    double.chmod(0o755)
    return double


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_the_installer_download_runs_under_umask_022(tmp_path: Path, as_root: bool) -> None:
    """[R3] round 5, the twin of the .ps1's: as root both downloaders run under umask 022, as the
    installer after them does; not root they keep the caller's (077 here)."""
    runner, _uv, _record = _recording_python_runner(tmp_path, as_root=as_root)
    doubles = tmp_path / "download-bin"
    doubles.mkdir()
    log = tmp_path / "umask.txt"
    curl = _write_umask_double(doubles, "curl", log)
    wget = _write_umask_double(doubles, "wget", log)
    with_download_doubles(runner, curl=curl, wget=wget, powershell=False)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    environment = {**_trust_env(tmp_path), "HOME": str(caller_home), "PATH": "/usr/bin:/bin"}
    result = _run_in(["sh", "-c", 'umask 077 && exec sh "$0" "$@"'], runner, env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 127, result.stdout + result.stderr
    expected = "0022" if as_root else "0077"
    assert log.read_text(encoding="utf-8").split() == [expected, expected], result.stderr


#: What the TMPDIR refusal below says is needed, without claiming why the directory could not be made.
_TEMP_NEEDED = " (an existing directory this account can write is needed)"
#: The start of the refusal a run that is not root prints when its TMPDIR cannot take uv's installer.
_NO_INSTALLER_TEMP = "cannot create a temporary directory for uv's installer in "


@pytest.mark.parametrize("as_root", [True, False], ids=["root-control", "not-root"])
def test_a_missing_tmpdir_is_refused_for_the_installer_never_created(tmp_path: Path, as_root: bool) -> None:
    """[R3] round 5, the twin of the .ps1's: a run that is not root downloads uv's installer into a new
    directory in its TMPDIR, made as mktemp -d makes it, so a TMPDIR naming a directory that does not
    exist stops the run with 70 before any download, naming the directory, and nothing is created
    there. As root the account's private temporary directory is used instead, so the caller's TMPDIR
    plays no part and the installation runs."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
    installer = tmp_path / "local-uv-install.sh"
    installer.write_text(f'mkdir -p "$HOME/.local/bin"\ncp -p "{uv.parent}"/* "$HOME/.local/bin/"\n')
    log = _with_local_uv_installer(runner, installer)
    caller_home = tmp_path / "caller-home"
    caller_home.mkdir()
    missing = tmp_path / "missing"
    environment = {**_trust_env(tmp_path), "HOME": str(caller_home), "PATH": "/usr/bin:/bin"}
    environment["TMPDIR"] = str(missing / "tmp")
    result = _run_in(["sh"], runner, env=environment, cwd=_work_dir(tmp_path))
    assert not missing.exists(), "the missing TMPDIR was created"
    if as_root:
        assert result.returncode == 0, result.stdout + result.stderr
        assert record.is_file(), result.stderr
        return
    assert result.returncode == 70, result.stdout + result.stderr
    assert f"{_NO_INSTALLER_TEMP}{missing / 'tmp'}{_TEMP_NEEDED}" in result.stderr, result.stderr
    assert not log.exists(), "a download ran"
    assert not record.exists(), "uv ran"


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_the_python_is_found_for_the_scripts_requires_python(tmp_path: Path, as_root: bool) -> None:
    """[A1]: uv run only warns when --python names an interpreter outside the script's requires-python,
    so a root run asks uv python find for one that matches; not root, uv run reads the block itself."""
    entry = tmp_path / "which_python.py"
    entry.write_text('# /// script\n# requires-python = ">=3.10,<4"\n# ///\nprint("never run")\n')
    runner = _pack_sh(entry, tmp_path / "which_python.sh", as_root=as_root)
    text = runner.read_text(encoding="utf-8").replace(
        _TRUSTED_UIDS, f"PWSHPY_TRUSTED_UIDS='0 {tmp_path.stat().st_uid}'\n"
    )
    runner.write_text(text, encoding="utf-8", newline="\n")
    leaf = tmp_path / "rec" / "bin"
    leaf.mkdir(parents=True)
    record = tmp_path / "argv.txt"
    uv = write_recording_uv(leaf, record)
    leaf.chmod(0o755)
    (tmp_path / "rec").chmod(0o755)
    result = _run_in(["sh"], runner, "--pwshpy-uv", str(uv), env=_trust_env(tmp_path), cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    found = Path(f"{record}.python")
    if as_root:
        calls = [line for line in found.read_text(encoding="utf-8").splitlines() if ":" not in line]
        assert calls[-1] == ">=3.10,<4", calls
    else:
        assert not found.exists()


#: A key with no value is not TOML, so a uv.toml holding it fails every uv call that reads it (exit 2, quoting
#: the line). A valid but unknown key is no use here: uv 0.13.15 only warns about one and exits 0.
_PLANTED_UV_KEY = "pwshpy-planted-key"


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("scope", ["system", "user"])
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_no_uv_configuration_file_is_read(
    tmp_path: Path, shell_id: str, shell: list[str], scope: str, as_root: bool
) -> None:
    """[A2] (user decision: ignore all uv config): a uv.toml can name a cache directory, an index or a
    Python download mirror, so a root run passes --no-config to every uv call. The planted config is
    not valid TOML, so reading it fails the run with no side effect; the control shows uv reads it
    (system: XDG_CONFIG_DIRS, user: XDG_CONFIG_HOME)."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root)
    config_root = tmp_path / f"config-{scope}"
    (config_root / "uv").mkdir(parents=True)
    (config_root / "uv" / "uv.toml").write_text(f"{_PLANTED_UV_KEY}\n", encoding="utf-8")
    variable = "XDG_CONFIG_DIRS" if scope == "system" else "XDG_CONFIG_HOME"
    environment = {**_trust_env(tmp_path, uv.parent), variable: str(config_root)}
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    if as_root:
        assert result.returncode == 0, result.stdout + result.stderr
        assert _PLANTED_UV_KEY not in result.stderr, result.stderr
    else:
        assert result.returncode == 2 and _PLANTED_UV_KEY in result.stderr, result.stdout + result.stderr


# --- [57] as root uv starts in / and the shim returns to the caller's directory -------------------------
# uv probes a .venv in its working directory and every directory above, and under only-managed it even
# RUNS the script on that venv's python (measured with uv 0.13.0), so a root run started from a
# directory another account can write would run that account's interpreter. As root, uv starts in /
# (--directory) and runs the generated shim, which changes back to the caller's directory first.

_ENTRY_REPORTING_CWD = """import os
import sys

print("python:" + sys.executable)
print("cwd:" + os.getcwd())
print("argv:" + repr(sys.argv[1:]))
"""


def _reported_cwd(result: subprocess.CompletedProcess[str]) -> Path | None:
    for line in result.stdout.splitlines():
        if line.startswith("cwd:") and line[4:]:
            return Path(line[4:].strip())
    return None


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(("as_root", "planted_runs"), [(True, False), (False, True)], ids=["root", "not-root-control"])
def test_as_root_a_venv_above_the_working_directory_never_runs(
    tmp_path: Path, shell_id: str, shell: list[str], as_root: bool, planted_runs: bool
) -> None:
    """[57]: the planted .venv's python never starts as root, and the script still sees the caller's
    cwd and its own arguments; not root (the control) uv starts in the caller's directory and runs it."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root, source=_ENTRY_REPORTING_CWD)
    marker = tmp_path / "planted-venv-ran.txt"
    work = tmp_path / "project" / "work"
    write_planted_venv(tmp_path / "project" / ".venv", marker)
    work.mkdir()
    arguments = ["a b", "", "it's"]
    environment = _trust_env(tmp_path, uv.parent)
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", *arguments, env=environment, cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is planted_runs, result.stdout + result.stderr
    reported = _reported_cwd(result)
    assert reported is not None and reported.samefile(work), result.stdout
    assert f"argv:{arguments!r}" in result.stdout, result.stdout


#: The runner's uv anchor, and a test's stand-in for it (one counted substitution).
_ANCHOR = "PWSHPY_ANCHOR=/\n"


def _with_anchor(runner: Path, anchor: Path) -> None:
    """Make ``runner`` start uv in ``anchor`` instead of /: no test can plant a .venv above /."""
    text = runner.read_text(encoding="utf-8")
    assert text.count(_ANCHOR) == 1
    runner.write_text(text.replace(_ANCHOR, f"PWSHPY_ANCHOR='{anchor}'\n"), encoding="utf-8", newline="\n")


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(("as_root", "planted_runs"), [(True, False), (False, True)], ids=["root", "not-root-control"])
def test_as_root_a_venv_above_the_anchor_never_runs(
    tmp_path: Path, shell_id: str, shell: list[str], as_root: bool, planted_runs: bool
) -> None:
    """[A1]: uv probes a .venv in its working directory and EVERY directory above it, so a .venv above
    the anchor would run as root; a root run names the interpreter outright. The control, not root and
    started in the anchor itself, shows the plant is reachable."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root, source=_ENTRY_REPORTING_CWD)
    marker = tmp_path / "planted-venv-ran.txt"
    write_planted_venv(tmp_path / "anchor-parent" / ".venv", marker)
    anchor = tmp_path / "anchor-parent" / "anchor"
    anchor.mkdir()
    _with_anchor(runner, anchor)
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, uv.parent), cwd=anchor)
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file() is planted_runs, result.stdout + result.stderr
    reported = _reported_cwd(result)
    assert reported is not None and reported.samefile(anchor), result.stdout


#: The refusal of uv's managed-Python directory, and the remedy every refused managed-Python path names.
_PYTHON_DIR_REFUSED = "refusing uv's managed-Python directory"
_PYTHON_REMEDY = "chown root, then chmod go-w"


def _planted_python_env(tmp_path: Path, uv_dir: Path, marker: Path) -> tuple[dict[str, str], Path]:
    """A root run's environment whose managed-Python directory holds a planted install: (env, directory)."""
    planted = planted_managed_python(tmp_path / "planted-managed", marker)
    if planted is None:
        pytest.skip("this host has no uv-managed Python (and the test must not download one)")
    environment = _trust_env(tmp_path, uv_dir)
    environment.update(managed_python_env(tmp_path, managed=planted))
    return environment, planted


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("refused", [True, False], ids=["untrusted-directory", "trusted-directory-control"])
def test_as_root_an_untrusted_managed_python_dir_is_refused_before_uv_runs_a_python_in_it(
    tmp_path: Path, shell_id: str, shell: list[str], refused: bool
) -> None:
    """[X21 P1]: `uv python find` EXECUTES every interpreter it considers in uv's managed-Python
    directory, so a .pth planted there ran as root before the found path was judged. The directory is
    now judged before uv starts: every account may write it, the run exits 127 and the plant never
    runs. The control, the same root run with the directory left trusted, runs the plant (the installs
    below it: test_as_root_a_python_whose_install_another_account_can_modify_is_refused)."""
    runner, uv = _python_runner(tmp_path, as_root=True)
    marker = tmp_path / "planted-pth-ran.txt"
    environment, planted = _planted_python_env(tmp_path, uv.parent, marker)
    if refused:
        planted.chmod(0o777)
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    if refused:
        assert not marker.exists(), "uv ran a Python from the untrusted directory as root: " + marker.read_text()
        assert result.returncode == 127, result.stdout + result.stderr
        assert _PYTHON_DIR_REFUSED in result.stderr and _PYTHON_REMEDY in result.stderr, result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.is_file(), "the control never ran the planted .pth: " + result.stderr
    assert _reported_python(result) is not None, result.stdout


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_relative_managed_python_dir_is_refused_not_climbed_forever(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """[R7]: the managed-Python check climbs from a missing directory towards / by stripping the last
    component, which never ends on a relative path (no slash left to strip). The data home a root run
    names comes from the passwd database and is absolute, so this takes the lookup's answer as a
    relative one: the check refuses it with 127 at once instead of looping until the test times out."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=True)
    text = runner.read_text(encoding="utf-8")
    answered = "'" + str(data_home(runner.parent)) + "'"
    assert text.count(answered) == 1
    runner.write_text(text.replace(answered, "'rel-data-home'"), encoding="utf-8", newline="\n")
    # A session of its own: on a timeout the whole group goes, the looping command substitution included,
    # which killing the shell alone would leave running.
    process = subprocess.Popen(  # noqa: S603 - fixed argv from resolved shell + our own artefact
        [*shell, str(runner), "--pwshpy-uv", str(uv)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        env=_trust_env(tmp_path),
        cwd=_work_dir(tmp_path),
        start_new_session=True,
    )
    try:
        _, stderr = process.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        if sys.platform != "win32":  # always true here (a POSIX-only module); narrows the POSIX-only calls
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        pytest.fail("the managed-Python check never returned on a relative directory")
    assert process.returncode == 127, stderr
    expected = f"{_PYTHON_DIR_REFUSED} rel-data-home/uv/python: rel-data-home/uv/python is not an absolute path"
    assert expected in stderr, stderr
    assert not record.exists(), "uv ran the script"


def _open_below(planted: Path, where: str) -> Path:
    """Make one entry below the planted managed-Python directory writable by every account; its path."""
    (install,) = [child for child in planted.iterdir() if child.is_dir()]
    (site_packages,) = install.glob("lib/python3*/site-packages")
    target = {
        "install-dir": install,
        "site-packages-dir": site_packages,
        "planted-file": site_packages / "pwshpy_planted.pth",
    }[where]
    # A copy of a hard-linked file of its own, so the mode change reaches no shared file.
    if target.is_file():
        text = target.read_bytes()
        target.unlink()
        target.write_bytes(text)
    target.chmod(0o777 if target.is_dir() else 0o666)
    return target


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    "where",
    ["install-dir", "site-packages-dir", "planted-file", "trusted-control", "uvs-lock-file-control"],
    ids=lambda where: where,
)
def test_as_root_a_python_whose_install_another_account_can_modify_is_refused(
    tmp_path: Path, shell_id: str, shell: list[str], where: str
) -> None:
    """[A1], [X22 W1]: an install inside a trusted managed-Python directory that every account can
    modify (the install, its site-packages, one file in it) is refused before uv runs any Python
    (exit 127, naming the entry and the remedy): `uv python find` runs every install it considers,
    so a .pth planted there ran as root before the post-find check (measured on 1.6.0rc). The planted
    marker stays absent. The control, the same tree left trusted, runs the plant and the script; so
    does a tree holding the lock file uv itself creates mode 0666, which is only ever locked."""
    runner, uv = _python_runner(tmp_path, as_root=True)
    marker = tmp_path / "planted-pth-ran.txt"
    environment, planted = _planted_python_env(tmp_path, uv.parent, marker)
    if where == "uvs-lock-file-control":
        (planted / ".lock").touch()
        (planted / ".lock").chmod(0o666)
    target = None if where.endswith("-control") else _open_below(planted, where)
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    if target is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file(), "the control never ran the planted .pth: " + result.stderr
        assert _reported_python(result) is not None, result.stdout
        return
    assert not marker.exists(), "uv ran a Python from the modifiable install as root: " + marker.read_text()
    assert result.returncode == 127, result.stdout + result.stderr
    assert _PYTHON_DIR_REFUSED in result.stderr and _PYTHON_REMEDY in result.stderr, result.stderr
    assert f"{target.name} is writable by every account" in result.stderr, result.stderr
    assert _reported_python(result) is None, result.stdout


@pytest.mark.skipif(not RUNNING_AS_ROOT, reason="only root can give a symlink to another account (lchown)")
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("foreign", [True, False], ids=["foreign-symlink", "roots-symlink-control"])
def test_as_root_a_symlink_below_the_managed_python_dir_is_judged_by_its_owner(
    tmp_path: Path, shell_id: str, shell: list[str], foreign: bool
) -> None:
    """[X23 R1]: a symlink below the managed-Python directory owned by another account is refused
    before uv runs any Python (exit 127, naming the link and its owner): that account can repoint it.
    The control, the same link left root's, runs the plant and the script."""
    runner, uv = _python_runner(tmp_path, as_root=True)
    marker = tmp_path / "planted-pth-ran.txt"
    environment, planted = _planted_python_env(tmp_path, uv.parent, marker)
    (site_packages,) = planted.glob("*/lib/python3*/site-packages")
    link = site_packages / "pwshpy_link"
    link.symlink_to("pwshpy_planted.pth")
    if foreign:
        owned_by_another_account(link)
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    if not foreign:
        assert result.returncode == 0, result.stdout + result.stderr
        assert marker.is_file(), "the control never ran the planted .pth: " + result.stderr
        return
    assert not marker.exists(), "uv ran a Python below a foreign symlink as root: " + marker.read_text()
    assert result.returncode == 127, result.stdout + result.stderr
    named = link.relative_to(planted).as_posix()
    assert f"{named} is owned by uid {OTHER_UID}, not root" in result.stderr, result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_the_found_python_is_still_judged_after_the_directory_check(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """[A1]: the Python uv found passes the same check as uv itself, a second line of defence behind
    the directory check (which this test takes as passed, its subject being the later one): an install
    every account can write refuses it (exit 127, the script never runs) and names the remedy."""
    runner, uv = _python_runner(tmp_path, as_root=True)
    runner.write_text(without_python_dir_check(runner.read_text(encoding="utf-8"), powershell=False), encoding="utf-8")
    environment, planted = _planted_python_env(tmp_path, uv.parent, tmp_path / "planted-pth-ran.txt")
    _open_below(planted, "install-dir")
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 127, result.stdout + result.stderr
    assert "refusing the Python uv found at" in result.stderr and _PYTHON_REMEDY in result.stderr, result.stderr
    assert _PYTHON_DIR_REFUSED not in result.stderr, result.stderr
    assert _reported_python(result) is None, result.stdout


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("acl", ["u:65534:rwx", "u:65534:r-x"], ids=["write-acl", "read-acl"])
def test_as_root_an_acl_below_the_managed_python_dir_is_refused(
    tmp_path: Path, shell_id: str, shell: list[str], acl: str
) -> None:
    """[X22 W1]: an ACL on an entry below the managed-Python directory refuses it before uv runs any
    Python, as it refuses a uv: a write ACL shows as the mask's group write everywhere, any ACL as '+'
    where ls marks one (busybox's ls marks none, so there only the write ACL can be seen)."""
    setfacl = shutil.which("setfacl")
    if setfacl is None:
        pytest.skip("setfacl is missing")
    if shell_id == "busybox-ash" and acl.endswith("r-x"):
        pytest.skip("busybox ls marks no ACL; only one granting write is visible there, as group write")
    runner, uv = _python_runner(tmp_path, as_root=True)
    marker = tmp_path / "planted-pth-ran.txt"
    environment, planted = _planted_python_env(tmp_path, uv.parent, marker)
    (site_packages,) = planted.glob("*/lib/python3*/site-packages")
    if subprocess.run([setfacl, "-m", acl, str(site_packages)], capture_output=True, check=False).returncode:  # noqa: S603
        pytest.skip("this filesystem has no POSIX ACLs")
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert not marker.exists(), "uv ran a Python below an ACL as root: " + marker.read_text()
    assert result.returncode == 127, result.stdout + result.stderr
    # Named below the directory the run was given (a link to the planted one), so by its tail.
    named = site_packages.relative_to(planted).as_posix()
    reasons = (f"{named} carries an ACL", f"{named} is writable by group")
    assert any(reason in result.stderr for reason in reasons), result.stderr


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root"])
@pytest.mark.parametrize(
    "spec",
    ["./{wheel}", "{wheel}", "wheels/{wheel}", LOCAL_WHEEL_DISTRIBUTION + " @ ./{wheel}"],
    ids=["dot-slash", "bare-file", "subdirectory", "named-direct-reference"],
)
def test_a_relative_with_path_resolves_against_the_callers_directory(tmp_path: Path, as_root: bool, spec: str) -> None:
    """[57]: a --with path relative to where the runner is started still resolves when uv starts in /."""
    _needs_managed_python()
    work = tmp_path / "work"
    wheel = write_local_wheel(work / "wheels" if spec.startswith("wheels/") else work)
    source = f"import {LOCAL_WHEEL_DISTRIBUTION}\nprint('wheel:' + {LOCAL_WHEEL_DISTRIBUTION}.VALUE)\n"
    runner, uv = _python_runner(tmp_path, as_root=as_root, source=source, with_packages=[spec.format(wheel=wheel.name)])
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, uv.parent), cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "wheel:from the wheel" in result.stdout, result.stdout


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root"])
def test_a_relative_cache_directory_still_runs_the_script(tmp_path: Path, as_root: bool) -> None:
    """[57]: PWSHPY_PACK_CACHE given relative to the caller's directory still names the script uv runs."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root, source=_ENTRY_REPORTING_CWD)
    work = _work_dir(tmp_path)
    environment = {**_trust_env(tmp_path, uv.parent), "PWSHPY_PACK_CACHE": "relative-cache"}
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=environment, cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (work / "relative-cache").is_dir()
    reported = _reported_cwd(result)
    assert reported is not None and reported.samefile(work), result.stdout


# --- [62] names the .sh carries as literals ----------------------------------------------------------


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_an_entry_and_a_data_file_named_with_a_quote_run_and_round_trip(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """[62]: it's.py as the entry and d'x.json as an included file: the runner parses, verifies, runs."""
    entry = tmp_path / "it's.py"
    entry.write_text("import sys\nprint('ran:' + str(len(sys.argv)))\n", encoding="utf-8")
    data = tmp_path / "d'x.json"
    data.write_text("{}\n", encoding="utf-8")
    runner = _pack_sh(entry, tmp_path / "quoted.sh", include=[str(data)])
    result = _run(shell, runner, env=_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ran:1" in result.stdout, result.stdout
    info = _run(shell, runner, "--pwshpy-info", env=_env(tmp_path))
    assert "entry      : it's.py" in info.stdout, info.stdout
    assert unpack_script(runner, tmp_path / "out").entry == "it's.py"


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_an_entry_named_with_a_quote_runs_through_the_shim(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """[A5]: as root uv runs the generated shim, which names the entry as a Python string literal, so
    it's.py must survive that path too, the caller's directory and arguments included."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=True, source=_ENTRY_REPORTING_CWD, entry_name="it's.py")
    work = _work_dir(tmp_path)
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", "a b", env=_trust_env(tmp_path, uv.parent), cwd=work)
    assert result.returncode == 0, result.stdout + result.stderr
    reported = _reported_cwd(result)
    assert reported is not None and reported.samefile(work), result.stdout
    assert "argv:['a b']" in result.stdout, result.stdout


#: The start of a root run's uv options; the control below removes --no-config from it.
_ROOT_RUN_OPTIONS = "set -- --no-config --python-preference only-managed"


@pytest.mark.parametrize("no_config", [True, False], ids=["root", "root-without-no-config-control"])
def test_as_root_a_uv_toml_directory_above_the_anchor_changes_nothing(tmp_path: Path, no_config: bool) -> None:
    """[A2]: uv run --project reads a uv.toml from the project directory and every one above it unless
    --no-config, so a DIRECTORY named uv.toml there (any account can create C:\\uv.toml above System32)
    failed every elevated run; now it changes nothing. The control, the same root run with --no-config
    taken off its uv run, fails on it: the plant is reachable."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=True)
    (tmp_path / "anchor-parent" / "uv.toml").mkdir(parents=True)
    anchor = tmp_path / "anchor-parent" / "anchor"
    anchor.mkdir()
    _with_anchor(runner, anchor)
    if not no_config:
        text = runner.read_text(encoding="utf-8")
        assert text.count(_ROOT_RUN_OPTIONS) == 1
        runner.write_text(text.replace(_ROOT_RUN_OPTIONS, "set -- --python-preference only-managed"), encoding="utf-8")
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=_trust_env(tmp_path, uv.parent), cwd=anchor)
    if no_config:
        assert result.returncode == 0, result.stdout + result.stderr
        assert _reported_python(result) is not None, result.stdout
    else:
        assert result.returncode == 2 and "uv.toml" in result.stderr, result.stdout + result.stderr


# --- [X22 E1] how uv connects: proxies, certificate roots, a client certificate, a keyring helper -------


@pytest.mark.parametrize("name", NETWORK_VARIABLES)
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_no_proxy_certificate_or_keyring_variable_reaches_uv(tmp_path: Path, name: str, as_root: bool) -> None:
    """[X22 E1]: as root a proxy (uv 0.13 sends its requests through each of these spellings), a
    certificate bundle or directory (they replace uv's trust roots), a client certificate, the
    platform-store switches and a keyring helper are each dropped with a line on stderr, before uv
    python find already; not root (the control), each reaches uv unchanged and no line is printed."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
    value = "1" if name in NETWORK_SWITCHES else str(tmp_path / f"given-{name}")
    environment = {**_trust_env(tmp_path), name: value}
    result = _run_in(["sh"], runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    dropped_line = f"pwshpy: ignoring {name}: " in result.stderr
    if as_root:
        found = _recorded_variables(Path(f"{record}.python"))
        assert name not in recorded and name not in found and dropped_line, (recorded, found, result.stderr)
        # The line says what uv does without them, git-lfs included (UV_GIT_LFS).
        assert "no keyring, no git-lfs" in result.stderr, result.stderr
    else:
        assert recorded.get(name) == value and not dropped_line, (recorded, result.stderr)


# --- [X23 G1] git's variables: uv runs git for a git source ------------------------------------------


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_no_git_variable_reaches_uv(tmp_path: Path, as_root: bool) -> None:
    """[X23 G1]: git, which uv runs for a git source, reads every GIT_ variable (a GIT_CONFIG_* pair sets
    any config key, a command-valued one included) and runs SSH_ASKPASS for a password. As root every
    variable whose name starts with GIT_ (one no git reads included: the drop is by prefix) and
    SSH_ASKPASS is dropped with a line each, before uv python find already; one holding GIT_ elsewhere in
    its name stays. [113]: the same for Git Credential Manager's GCM_ prefix and PASSWORD_STORE_DIR. Not
    root (the control), each reaches uv unchanged and no line is printed."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
    kept = {NOT_A_GIT_VARIABLE: "kept", NOT_A_GCM_VARIABLE: "kept"}
    environment = {**_trust_env(tmp_path), **GIT_VARIABLES, **kept}
    result = _run_in(["sh"], runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    assert {name: recorded.get(name) for name in kept} == kept, recorded
    for name, value in GIT_VARIABLES.items():
        dropped_line = f"pwshpy: ignoring {name}: " in result.stderr
        if as_root:
            found = _recorded_variables(Path(f"{record}.python"))
            assert name not in recorded and name not in found and dropped_line, (recorded, found, result.stderr)
        else:
            assert recorded.get(name) == value and not dropped_line, (recorded, result.stderr)


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_a_git_config_command_from_the_environment_never_runs(tmp_path: Path, as_root: bool) -> None:
    """[X23 G1], end to end with the real uv and git: a GIT_CONFIG_COUNT/KEY/VALUE triple naming a
    core.fsmonitor command runs that command from uv's git fetch of a --with git source (the control,
    not root, runs it). As root the triple is dropped: uv still fetches the source (its fetch
    appears in the cache), and the command never runs. Offline, so both arms then fail to build it."""
    _needs_managed_python()
    marker = tmp_path / "git-hook-ran.txt"
    hook = tmp_path / "hook.sh"
    hook.write_text(f'#!/bin/sh\necho ran >> "{marker}"\nexit 1\n', encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    source = f"pwshpy-git-probe @ git+file://{write_git_source(tmp_path)}"
    runner, uv = _python_runner(tmp_path, as_root=as_root, with_packages=[source])
    environment = {
        **_trust_env(tmp_path, uv.parent),
        "UV_OFFLINE": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": str(hook),
    }
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert fetched_git_source(default_uv_cache_dir(tmp_path)), "uv fetched no git source: " + result.stderr
    assert marker.exists() is not as_root, "git config command ran: " + str(marker.exists()) + result.stderr


# --- [X24 G2] git's global config file: HOME and XDG_CONFIG_HOME are the caller's ---------------------

#: The line a root run prints when it points git's global config at /dev/null.
_GIT_GLOBAL_SET = "pwshpy: setting GIT_CONFIG_GLOBAL=/dev/null"


@pytest.mark.parametrize("given", [None, "/caller/gitconfig"], ids=["caller-sets-none", "caller-sets-one"])
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_git_config_global_reaches_uv_as_dev_null(tmp_path: Path, as_root: bool, given: str | None) -> None:
    """[X24 G2]: as root GIT_CONFIG_GLOBAL reaches uv as /dev/null, before uv python find already, with a
    line on stderr, whether the caller set none or one of its own (that one is dropped with the other
    GIT_ variables first). Not root (the control), the caller's value, or none, reaches uv unchanged and
    no line is printed."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root)
    environment = _trust_env(tmp_path)
    if given is not None:
        environment["GIT_CONFIG_GLOBAL"] = given
    result = _run_in(["sh"], runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    recorded = _recorded_variables(record)
    found = _recorded_variables(Path(f"{record}.python")) if as_root else {}
    if as_root:
        assert recorded.get("GIT_CONFIG_GLOBAL") == "/dev/null", (recorded, result.stderr)
        assert found.get("GIT_CONFIG_GLOBAL") == "/dev/null", (found, result.stderr)
        assert _GIT_GLOBAL_SET in result.stderr, result.stderr
        assert ("pwshpy: ignoring GIT_CONFIG_GLOBAL: " in result.stderr) is (given is not None), result.stderr
    else:
        assert recorded.get("GIT_CONFIG_GLOBAL") == given, (recorded, result.stderr)
        assert _GIT_GLOBAL_SET not in result.stderr, result.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("where", ["home-gitconfig", "xdg-config-home"])
@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root-control"])
def test_as_root_a_command_in_the_callers_global_git_config_never_runs(
    tmp_path: Path, as_root: bool, where: str
) -> None:
    """[X24 G2], end to end with the real uv and git: a core.fsmonitor command in the global git config
    below the HOME or XDG_CONFIG_HOME the run was given runs from uv's git fetch of a --with git source
    (the control, not root, runs it: the plant fires). As root git reads GIT_CONFIG_GLOBAL=/dev/null
    instead: uv still fetches the source (its fetch appears in the cache), and the command never
    runs. Offline, so both arms then fail to build it."""
    _needs_managed_python()
    marker = tmp_path / "git-hook-ran.txt"
    hook = tmp_path / "hook.sh"
    hook.write_text(f'#!/bin/sh\necho ran >> "{marker}"\nexit 1\n', encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    source = f"pwshpy-git-probe @ git+file://{write_git_source(tmp_path)}"
    runner, uv = _python_runner(tmp_path, as_root=as_root, with_packages=[source])
    environment = {**_trust_env(tmp_path, uv.parent), "UV_OFFLINE": "1"}
    if where == "home-gitconfig":
        config = Path(environment["HOME"]) / ".gitconfig"
    else:
        environment["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
        config = tmp_path / "xdg" / "git" / "config"
        config.parent.mkdir(parents=True)
    config.write_text(f"[core]\n\tfsmonitor = {hook}\n", encoding="utf-8", newline="\n")
    result = _run_in(["sh"], runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert fetched_git_source(default_uv_cache_dir(tmp_path)), "uv fetched no git source: " + result.stderr
    assert marker.exists() is not as_root, "global git config command ran: " + str(marker.exists()) + result.stderr


# --- [107] root runs: uv sees only trusted PATH directories, the script all of them ------------

_ENTRY_REPORTING_PATH = """import os
print("path:" + os.environ.get("PATH", ""))
"""


def _planted_git(tmp_path: Path, marker: Path) -> Path:
    """A world-writable directory holding a git that records it ran, then runs the real git."""
    real = shutil.which("git")
    assert real is not None
    directory = tmp_path / "planted-git-bin"
    directory.mkdir()
    directory.chmod(0o777)
    git = directory / "git"
    git.write_text(f'#!/bin/sh\necho ran >> "{marker}"\nexec "{real}" "$@"\n', encoding="utf-8", newline="\n")
    git.chmod(0o755)
    return directory


def _git_dependency_runner(tmp_path: Path, *, as_root: bool) -> tuple[Path, Path]:
    """A packed script whose PEP 723 block names a git+file source, so uv runs git to fetch it; and
    a uv the runner trusts (see :func:`_python_runner`)."""
    requirement = f"pwshpy-git-probe @ git+{write_git_source(tmp_path).as_uri()}"
    source = f'# /// script\n# dependencies = ["{requirement}"]\n# ///\nprint("ran")\n'
    return _python_runner(tmp_path, as_root=as_root, source=source, entry_name="needs_git.py")


def _git_env(tmp_path: Path, planted: Path, uv: Path) -> dict[str, str]:
    """``planted`` first on PATH, then the trusted uv; offline, so uv fetches the git source and then
    fails to build it (no index), like the [X23 G1] tests."""
    return {**_trust_env(tmp_path, planted, uv.parent), "UV_OFFLINE": "1"}


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_uv_never_runs_a_git_planted_on_path(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """[107]: a git planted first on PATH in a world-writable directory is not the git uv runs as root.

    uv still fetches the source with a trusted git (its fetch appears in the cache), so the
    missing marker is not a run that never reached git.
    """
    _needs_managed_python()
    marker = tmp_path / "git-ran.txt"
    planted = _planted_git(tmp_path, marker)
    runner, uv = _git_dependency_runner(tmp_path, as_root=True)
    environment = _git_env(tmp_path, planted, uv)
    result = _run_in(
        shell, runner, "--pwshpy-no-install-uv", "--pwshpy-verbose", env=environment, cwd=_work_dir(tmp_path)
    )
    assert fetched_git_source(default_uv_cache_dir(tmp_path)), "uv fetched no git source: " + result.stderr
    assert not marker.exists(), result.stdout + result.stderr
    leaving = f"pwshpy: leaving {planted} off uv's PATH: its directory {planted} is writable by every account"
    assert leaving in result.stderr, result.stderr


def _open_dirs(tmp_path: Path, count: int) -> list[Path]:
    """``count`` directories every account may write."""
    made = [tmp_path / f"open-{number}" for number in range(count)]
    for directory in made:
        directory.mkdir()
        directory.chmod(0o777)
    return made


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    ("count", "said"),
    [(0, None), (1, "1 PATH directory"), (3, "3 PATH directories")],
    ids=["none", "one", "three"],
)
def test_as_root_the_directories_left_off_uvs_path_are_summed_up(
    tmp_path: Path, shell_id: str, shell: list[str], count: int, said: str | None
) -> None:
    """Without --pwshpy-verbose the directories left out get one line together, one PATH names twice
    counted once, naming the switch that lists them; none left out, no line."""
    _needs_managed_python()
    opened = _open_dirs(tmp_path, count)
    runner, uv = _python_runner(tmp_path, as_root=True)
    environment = _trust_env(tmp_path, uv.parent)
    environment["PATH"] = os.pathsep.join(map(str, [*opened, *opened[:1], uv.parent, "/usr/bin", "/bin"]))
    shell = [shutil.which(shell[0]) or shell[0], *shell[1:]]
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    lines = [line for line in result.stderr.splitlines() if "off uv's PATH" in line]
    assert len(lines) == (0 if said is None else 1), result.stderr
    if said is not None:
        assert lines[0].startswith(f"pwshpy: note: {said} left off uv's PATH, "), lines
        assert "--pwshpy-verbose" in lines[0], lines


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_verbose_names_each_directory_left_off_uvs_path_once(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """--pwshpy-verbose names every directory left out, one PATH names twice only once, and prints no sum."""
    _needs_managed_python()
    opened = _open_dirs(tmp_path, 2)
    runner, uv = _python_runner(tmp_path, as_root=True)
    environment = _trust_env(tmp_path, *opened, opened[0], uv.parent)
    arguments = ("--pwshpy-no-install-uv", "--pwshpy-verbose")
    result = _run_in(shell, runner, *arguments, env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    for directory in opened:
        assert result.stderr.count(f"pwshpy: leaving {directory} off uv's PATH: ") == 1, result.stderr
    assert "pwshpy: note: " not in result.stderr, result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_refused_uv_is_named_once(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """A uv in a directory PATH names twice is skipped with one line."""
    _needs_managed_python()
    planted = _planted_uv(tmp_path)
    runner, uv = _python_runner(tmp_path, as_root=True)
    environment = _trust_env(tmp_path, planted.parent, planted.parent, uv.parent)
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr.count(f"{_UV_SKIPPED} {planted}:") == 1, result.stderr


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_not_root_uv_runs_the_git_first_on_path(tmp_path: Path) -> None:
    """Liveness for the test above: without root the same planted git is the one uv runs."""
    marker = tmp_path / "git-ran.txt"
    planted = _planted_git(tmp_path, marker)
    runner, uv = _git_dependency_runner(tmp_path, as_root=False)
    environment = _git_env(tmp_path, planted, uv)
    result = _run_in(
        ["sh"], runner, "--pwshpy-no-install-uv", "--pwshpy-verbose", env=environment, cwd=_work_dir(tmp_path)
    )
    assert marker.exists(), result.stdout + result.stderr
    assert "off uv's PATH" not in result.stderr, result.stderr


def _reported_path(result: subprocess.CompletedProcess[str]) -> str:
    lines = [line[5:] for line in result.stdout.splitlines() if line.startswith("path:")]
    assert len(lines) == 1, result.stdout + result.stderr
    return lines[0]


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_the_script_still_gets_the_callers_whole_path(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """[107]: only uv's PATH is filtered; the packed script sees every directory the caller had, in order,
    the one left off uv's PATH included, behind the entries uv puts in front - the same PATH the same
    script sees in a run that is not root (user decision: "Keep uv's entry first")."""
    _needs_managed_python()
    planted = _planted_uv(tmp_path).parent
    runner, uv = _python_runner(tmp_path, as_root=True, source=_ENTRY_REPORTING_PATH, entry_name="report_path.py")
    plain = _pack_sh(tmp_path / "report_path.py", tmp_path / "report_path_plain.sh", as_root=False)
    environment = _trust_env(tmp_path, planted, uv.parent)
    caller = environment["PATH"]
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    control = _run_in(shell, plain, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert control.returncode == 0, control.stdout + control.stderr
    seen, seen_unprivileged = _reported_path(result), _reported_path(control)
    assert seen.endswith(os.pathsep + caller), seen
    uv_entries = seen[: -len(caller)]
    assert uv_entries.strip(os.pathsep), f"uv put nothing in front of the caller's PATH: {seen}"
    assert seen == seen_unprivileged, (seen, seen_unprivileged)


#: The trusted git the planted-and-trusted case leaves on uv's PATH; only that case needs it.
_TRUSTED_GIT_DIR = Path("/usr/bin")


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    ("gits", "hinted"),
    [
        pytest.param("planted-only", True, id="planted-only"),
        pytest.param(
            "planted-and-trusted",
            False,
            id="planted-and-trusted",
            marks=pytest.mark.skipif(
                not (_TRUSTED_GIT_DIR / "git").is_file(),
                reason=f"needs a git in {_TRUSTED_GIT_DIR}, a directory root owns",
            ),
        ),
        pytest.param("none", False, id="none"),
    ],
)
def test_as_root_a_hint_names_why_uv_has_no_git(
    tmp_path: Path, shell_id: str, shell: list[str], gits: str, hinted: bool
) -> None:
    """[107]: when every git on the caller's PATH sits in a directory left off uv's PATH, one stderr line
    says a git dependency will fail and why; none when a trusted git is left, or when there is no git.

    The planted git only records that it ran and never needs a real one (the hint never runs git), so
    only the planted-and-trusted case depends on this host's git."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=True, source=_ENTRY_REPORTING_PATH, entry_name="report_path.py")
    planted = tmp_path / "planted-git-bin"
    planted.mkdir()
    planted.chmod(0o777)
    _marker_tool(planted, "git", tmp_path / "git-ran.txt", body="exit 1")
    first = {"planted-only": [planted], "planted-and-trusted": [planted, _TRUSTED_GIT_DIR], "none": []}[gits]
    environment = _trust_env(tmp_path, uv.parent)
    environment["PATH"] = os.pathsep.join(map(str, [*first, uv.parent]))
    # The shell is looked up on the child's PATH, which no longer holds the system directories.
    shell = [shutil.which(shell[0]) or shell[0], *shell[1:]]
    result = _run_in(shell, runner, "--pwshpy-no-install-uv", env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    hints = [line for line in result.stderr.splitlines() if line.startswith("pwshpy: no git on uv's PATH: ")]
    assert len(hints) == (1 if hinted else 0), result.stderr
    if hinted:
        assert f"{planted}/git" in hints[0], hints[0]
        assert "only root can modify" in hints[0], hints[0]
    assert not (tmp_path / "git-ran.txt").exists(), "the hint ran git"


#: How each m6 row names a directory it builds: (kind, name below tmp_path). A "trusted" one is this
#: test's own 0755 directory (its uid counts as root's, see :func:`_python_runner`), an "open" one is
#: world-writable, a "link" one is a symlink to the target named after the colon, and a "missing" one
#: is never created.
_PATH_ROW_DIRS = {
    "trusted space": ("trusted", "with space"),
    "missing space": ("missing", "no such dir"),
    "trusted newline": ("trusted", "new\nline"),
    "open newline": ("open", "open\nline"),
    "open": ("open", "open-bin"),
    "link to open": ("link:open", "link-to-open"),
    "link to usr-bin": ("link:/usr/bin", "link-to-usr-bin"),
}

#: The m6 table: (id, the caller's PATH entries, the entries uv's PATH must hold in order, and for each
#: entry left off, (name, why) as the runner's stderr line names it). "{uv}" is the trusted uv's
#: directory, which every row needs on PATH so the run finds a uv; "<...>" names a _PATH_ROW_DIRS entry.
_UV_PATH_ROWS: list[tuple[str, list[str], list[str], list[tuple[str, str]]]] = [
    ("leading-empty", ["", "/usr/bin", "{uv}"], ["/usr/bin", "{uv}"], [(".", "./. is not an absolute path")]),
    ("inner-empty", ["/usr/bin", "", "{uv}"], ["/usr/bin", "{uv}"], [(".", "./. is not an absolute path")]),
    ("trailing-empty", ["/usr/bin", "{uv}", ""], ["/usr/bin", "{uv}"], []),
    (
        "relative",
        ["/usr/bin", "rel/bin", "{uv}"],
        ["/usr/bin", "{uv}"],
        [("rel/bin", "rel/bin/. is not an absolute path")],
    ),
    ("space-trusted", ["<trusted space>", "{uv}"], ["<trusted space>", "{uv}"], []),
    (
        "space-missing",
        ["<missing space>", "{uv}"],
        ["{uv}"],
        [],
    ),
    # Never expanded: "/usr/bi*" names no directory, though /usr/bin matches it as a pattern; as a
    # directory that does not exist it is left off without a line.
    ("glob", ["/usr/bi*", "{uv}"], ["{uv}"], []),
    ("newline-trusted", ["<trusted newline>", "{uv}"], ["<trusted newline>", "{uv}"], []),
    (
        "newline-open",
        ["<open newline>", "{uv}"],
        ["{uv}"],
        [("<open newline>", "its directory <open newline> is writable by every account")],
    ),
    (
        "open",
        ["<open>", "/usr/bin", "{uv}"],
        ["/usr/bin", "{uv}"],
        [("<open>", "its directory <open> is writable by every account")],
    ),
    # A symlink is judged at its target, and kept as the caller spelled it.
    (
        "symlink-to-open",
        ["<link to open>", "{uv}"],
        ["{uv}"],
        [("<link to open>", "its directory <open> is writable by every account")],
    ),
    ("symlink-to-trusted", ["<link to usr-bin>", "{uv}"], ["<link to usr-bin>", "{uv}"], []),
    ("trusted-kept-in-order", ["/usr/bin", "/bin", "{uv}"], ["/usr/bin", "/bin", "{uv}"], []),
]


def _path_row_dirs(tmp_path: Path) -> dict[str, str]:
    """Build every _PATH_ROW_DIRS directory below ``tmp_path``; returns "<key>" -> its path.

    The working directory (:func:`_work_dir`) and its rel/bin are trusted directories too, so an empty
    or relative entry is left off for naming the working directory, never for what it holds: a runner
    that resolved either against the working directory would keep it.
    """
    relative = _work_dir(tmp_path) / "rel" / "bin"
    relative.mkdir(parents=True)
    for directory in (relative, relative.parent, relative.parent.parent):
        directory.chmod(0o755)
    built: dict[str, str] = {}
    for key, (kind, name) in _PATH_ROW_DIRS.items():
        path = tmp_path / name
        if kind == "trusted":
            path.mkdir()
            path.chmod(0o755)
        elif kind == "open":
            path.mkdir()
            path.chmod(0o777)
        elif kind.startswith("link:"):
            target = kind[len("link:") :]
            path.symlink_to(tmp_path / _PATH_ROW_DIRS[target][1] if target in _PATH_ROW_DIRS else Path(target))
        built[f"<{key}>"] = str(path)
    return built


def _fill(text: str, names: dict[str, str]) -> str:
    for placeholder, value in names.items():
        text = text.replace(placeholder, value)
    return text


def _recording_uv_at(uv: Path, record: Path) -> None:
    """Make the trusted stand-in ``uv`` also write the PATH it was started on for ``uv run``, byte for
    byte, before it hands over to the real uv: what uv sees is what decides which git it runs."""
    uv.write_text(
        f'#!/bin/sh\nif [ "$1" = run ]; then printf %s "$PATH" > "{record}"; fi\n'
        f'PWSHPY_TEST_UV="$0"\nexport PWSHPY_TEST_UV\nexec "{_UV}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    ("caller", "kept", "left_off"),
    [pytest.param(caller, kept, left_off, id=row_id) for row_id, caller, kept, left_off in _UV_PATH_ROWS],
)
def test_as_root_uv_runs_on_exactly_the_trusted_path_entries(
    tmp_path: Path,
    shell_id: str,
    shell: list[str],
    *,
    caller: list[str],
    kept: list[str],
    left_off: list[tuple[str, str]],
) -> None:
    """[107]: a root run hands uv exactly the caller's PATH entries no other account can modify, in the
    caller's order and spelling. A leading or inner empty entry (the working directory) is named as "."
    and left off; a trailing one is dropped without a line (sh field splitting ends there); a relative or
    untrusted entry is named and left off; a missing one (a glob-like entry included, never expanded) is
    left off without a line; a symlink is
    judged at its target; a space or a newline in a trusted directory's name keeps it."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=True, source=_ENTRY_REPORTING_PATH, entry_name="report_path.py")
    record = tmp_path / "uv-run-path.txt"
    _recording_uv_at(uv, record)
    names = {**_path_row_dirs(tmp_path), "{uv}": str(uv.parent)}
    environment = _trust_env(tmp_path, uv.parent)
    environment["PATH"] = os.pathsep.join(_fill(entry, names) for entry in caller)
    # The shell is looked up on the child's PATH, which may not hold the system directories.
    shell = [shutil.which(shell[0]) or shell[0], *shell[1:]]
    result = _run_in(
        shell, runner, "--pwshpy-no-install-uv", "--pwshpy-verbose", env=environment, cwd=_work_dir(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert record.read_text(encoding="utf-8") == os.pathsep.join(_fill(entry, names) for entry in kept), result.stderr
    assert result.stderr.count("pwshpy: leaving ") == len(left_off), result.stderr
    for name, why in left_off:
        line = f"pwshpy: leaving {_fill(name, names)} off uv's PATH: {_fill(why, names)} (as root uv runs git"
        assert line in result.stderr, result.stderr


# --- [116] root runs of a script with a git source refuse a git older than 2.32 ----------------------

#: The start of the refusal a root run prints for a git that may ignore GIT_CONFIG_GLOBAL.
_OLD_GIT_REFUSED = "pwshpy pack: refusing git "
#: The remedy that refusal names.
_OLD_GIT_REMEDY = "upgrade git, or run the script without root"


def _git_version_setup(
    tmp_path: Path, *, as_root: bool, git_source: bool, version_output: str, git_exit: int = 0
) -> tuple[Path, Path, Path, Path, dict[str, str]]:
    """A recording runner (see :func:`_recording_python_runner`), with a --with git source when
    ``git_source``, and a git double first on the caller's PATH, in the trusted directory beside the
    uv double, that records it ran, prints ``version_output`` and exits ``git_exit``. Returns the
    runner, the uv, the ``uv run`` record, the git's marker and the environment."""
    packages = ["pwshpy-git-probe @ git+https://example.invalid/r.git"] if git_source else []
    runner, uv, record = _recording_python_runner(tmp_path, as_root=as_root, with_packages=packages)
    marker = tmp_path / "git-ran.txt"
    _marker_tool(uv.parent, "git", marker, body=f"printf '%s\\n' '{version_output}'\nexit {git_exit}")
    return runner, uv, record, marker, _trust_env(tmp_path, uv.parent)


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    ("version_output", "git_exit", "refused_version"),
    [
        pytest.param("git version 2.31.0", 0, "2.31.0", id="2.31-refused"),
        pytest.param("git version 1.99.9", 0, "1.99.9", id="older-major-refused"),
        pytest.param("git version 2.32.0", 0, None, id="2.32-runs"),
        pytest.param("git version 2.43.1.windows.1", 0, None, id="windows-suffix-runs"),
        pytest.param("git version 2.39.3 (Apple Git-145)", 0, None, id="apple-suffix-runs"),
        pytest.param("git version 3.0.0", 0, None, id="3.0-runs"),
        pytest.param("git version 10.0.0", 0, None, id="two-digit-major-runs"),
        pytest.param("not git at all", 0, "", id="unparsable-refused"),
        pytest.param("git version 2", 0, "", id="no-minor-refused"),
        pytest.param("git version 2.x", 0, "", id="non-numeric-minor-refused"),
        pytest.param("git version 2.40.0", 1, "", id="failing-git-refused"),
    ],
)
def test_as_root_a_git_source_needs_git_2_32(
    tmp_path: Path,
    shell_id: str,
    shell: list[str],
    *,
    version_output: str,
    git_exit: int,
    refused_version: str | None,
) -> None:
    """[116]: git honours GIT_CONFIG_GLOBAL from 2.32 on, so an older one run by uv as root would read the
    caller's ~/.gitconfig. A root run of a script with a git source asks the git uv will run for its
    version and exits 127 when it is older than 2.32, unreadable, or the command fails, before uv runs
    the script, and before uv is asked for a managed Python, which it might download first; 2.32 or
    later (a vendor suffix included) runs."""
    runner, uv, record, marker, environment = _git_version_setup(
        tmp_path, as_root=True, git_source=True, version_output=version_output, git_exit=git_exit
    )
    result = _run_in(shell, runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert marker.exists(), "the runner never asked git for its version: " + result.stderr
    refusals = [line for line in result.stderr.splitlines() if line.startswith(_OLD_GIT_REFUSED)]
    if refused_version is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert refusals == [], result.stderr
        assert "run" in record.read_text(encoding="utf-8").splitlines(), "uv never ran the script"
        # The control for the refused branch: an accepted run does ask uv for a Python here.
        assert Path(f"{record}.python").exists(), "uv was never asked for a Python"
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert not record.exists(), "uv ran the script: " + record.read_text(encoding="utf-8")
    python_calls = Path(f"{record}.python")
    assert not python_calls.exists(), "uv was asked for a Python: " + python_calls.read_text(encoding="utf-8")
    assert len(refusals) == 1, result.stderr
    (refusal,) = refusals
    spelled = f"{_OLD_GIT_REFUSED}{refused_version} at " if refused_version else f"{_OLD_GIT_REFUSED}at "
    assert refusal.startswith(spelled + f"{uv.parent}/git: "), refusal
    assert "GIT_CONFIG_GLOBAL" in refusal and "2.32 or later" in refusal, refusal
    assert refusal.endswith(_OLD_GIT_REMEDY), refusal


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize(
    ("as_root", "git_source"), [(True, False), (False, True)], ids=["root-without-git-source", "not-root"]
)
def test_an_old_git_is_neither_asked_nor_refused_without_root_and_a_git_source(
    tmp_path: Path, shell_id: str, shell: list[str], as_root: bool, git_source: bool
) -> None:
    """[116]: the check is for a root run of a script with a git source only: a root run of a script
    without one, and a run that is not root, never run git --version and run the script on an old git."""
    runner, uv, record, marker, environment = _git_version_setup(
        tmp_path, as_root=as_root, git_source=git_source, version_output="git version 2.25.1"
    )
    result = _run_in(shell, runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists(), "the runner ran git --version"
    assert _OLD_GIT_REFUSED not in result.stderr, result.stderr
    assert "run" in record.read_text(encoding="utf-8").splitlines(), "uv never ran the script"


#: The start of the refusal a root run prints for a git another account can modify ([157]).
_GIT_TRUST_REFUSED = "pwshpy pack: refusing git at "
#: The remedy that refusal names.
_GIT_TRUST_REMEDY = "or run the script without root"


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("plant", ["world-writable-file", "link-into-an-open-directory", "private-control"])
def test_as_root_a_git_source_runs_only_a_git_no_other_account_can_modify(
    tmp_path: Path, shell_id: str, shell: list[str], plant: str
) -> None:
    """[157] (user decision: judge the git file): the PATH uv sees holds only directories no other
    account can modify, but the git found there was never judged itself, so a git file another account
    can write, or a link to one in a directory it can write, ran as root when uv fetched a git source. A
    root run of a script with a git source now judges that git the way it judges uv (the walk from /,
    every link, the file) and exits 127 before git or uv run; the private control runs."""
    runner, uv, record, marker, environment = _git_version_setup(
        tmp_path, as_root=True, git_source=True, version_output="git version 2.45.0"
    )
    git = uv.parent / "git"
    if plant == "world-writable-file":
        git.chmod(0o777)
    elif plant == "link-into-an-open-directory":
        open_bin = tmp_path / "open-bin"
        open_bin.mkdir()
        open_bin.chmod(0o777)
        git.rename(open_bin / "git")
        git.symlink_to(open_bin / "git")
    result = _run_in(shell, runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    refusals = [line for line in result.stderr.splitlines() if line.startswith(_GIT_TRUST_REFUSED)]
    if plant == "private-control":
        assert result.returncode == 0, result.stdout + result.stderr
        assert refusals == [], result.stderr
        assert "run" in record.read_text(encoding="utf-8").splitlines(), "uv never ran the script"
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert not marker.exists(), "the runner ran the git it refused"
    assert not record.exists(), "uv ran the script: " + record.read_text(encoding="utf-8")
    assert len(refusals) == 1, result.stderr
    (refusal,) = refusals
    assert refusal.startswith(f"{_GIT_TRUST_REFUSED}{git}: "), refusal
    assert "writable by every account" in refusal, refusal
    assert refusal.endswith(_GIT_TRUST_REMEDY), refusal


@pytest.mark.parametrize("git_source", [True, False], ids=["git-source", "none"])
def test_info_names_whether_the_script_has_a_git_source(tmp_path: Path, git_source: bool) -> None:
    """[116]: --pwshpy-info shows what the pack recorded, so a refused root run can be explained."""
    entry = tmp_path / "app.py"
    entry.write_text("print('hi')\n")
    packages = ["pkg @ git+https://example.invalid/r.git"] if git_source else []
    runner = _pack_sh(entry, tmp_path / "app.sh", with_packages=packages)
    result = _run(["sh"], runner, "--pwshpy-info", env=_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    expected = "git source : yes (a root run needs git 2.32 or later)" if git_source else "git source : no"
    assert expected in result.stdout.splitlines(), result.stdout


def _cache_trust_runner(tmp_path: Path) -> tuple[Path, Path, str]:
    """A .sh forced to root whose cache check is the shipped one, the marker its script writes, its key.

    This test's own uid counts as root for ownership, so the cache root the test builds passes or fails
    on everything but its owner. The key is the cache directory's name.
    """
    marker = tmp_path / "ran.marker"
    entry = tmp_path / "mark.py"
    entry.write_text(f"open({str(marker)!r}, 'w').close()\n")
    runner = _pack_sh(entry, tmp_path / "mark.sh", as_root=True, judge_cache=True)
    text = runner.read_text(encoding="utf-8")
    assert text.count(_TRUSTED_UIDS) == 1
    runner.write_text(
        text.replace(_TRUSTED_UIDS, f"PWSHPY_TRUSTED_UIDS='0 {tmp_path.stat().st_uid}'\n"),
        encoding="utf-8",
        newline="\n",
    )
    key = next(line for line in text.splitlines() if line.startswith("PWSHPY_SHA="))
    return runner, marker, key.split("'")[1][:16]


def _cache_trust_run(
    shell: list[str], tmp_path: Path, runner: Path, root: Path, *, umask: int = 0o022
) -> subprocess.CompletedProcess[str]:
    """Run the runner from :func:`_cache_trust_runner` with its pack cache below ``root``.

    No managed Python is offered, so a run that gets past the cache check stops later: these tests are
    about whether the cache was judged. Under ``umask``: 022 by default, as sudo runs root (its default
    umask is the union of the caller's and 022); 002 for the test of the runner's own modes ([R6]).
    """
    env = {**_env(tmp_path), "PWSHPY_PACK_CACHE": str(root), **managed_python_env(tmp_path, managed=None)}
    saved = os.umask(umask)
    try:
        return _run(shell, runner, "--pwshpy-no-install-uv", env=env)
    finally:
        os.umask(saved)


def _cache_root(path: Path, *, mode: int) -> Path:
    path.mkdir(parents=True)
    path.chmod(mode)
    return path


#: What a root run says when it refuses its pack cache ([98]).
_CACHE_REFUSAL = "pwshpy pack: refusing the cache directory "


@pytest.mark.parametrize("mode", [0o755, 0o775], ids=["private-control", "group-writable"])
def test_as_root_a_temporary_directory_another_account_can_modify_is_refused(tmp_path: Path, mode: int) -> None:
    """[159] round 3: the private temporary directory (<account cache>/pwshpy-tmp) is judged like the pack
    cache before it is created and after: below an account cache directory another account can write,
    the run stops with 127 before uv runs and creates no pwshpy-tmp; the control passes the check."""
    runner, uv, record = _recording_python_runner(tmp_path, as_root=True, judge_cache=True)
    account_cache = _cache_root(tmp_path / "default-cache", mode=mode)
    environment = {**_trust_env(tmp_path, uv.parent), "PWSHPY_PACK_CACHE": str(tmp_path / "pack")}
    saved = os.umask(0o022)
    try:
        result = _run_in(["sh"], runner, "--pwshpy-uv", str(uv), env=environment, cwd=_work_dir(tmp_path))
    finally:
        os.umask(saved)
    refused = f"pwshpy pack: refusing the temporary directory {account_cache / 'pwshpy-tmp'}: "
    if mode == 0o755:
        assert result.returncode == 0 and refused not in result.stderr, result.stdout + result.stderr
        assert (account_cache / "pwshpy-tmp").stat().st_mode & 0o777 == 0o700
        return
    assert result.returncode == 127 and refused in result.stderr, result.stdout + result.stderr
    assert "is writable by group" in result.stderr, result.stderr
    assert not (account_cache / "pwshpy-tmp").exists()
    assert not record.exists(), "uv ran"


@pytest.mark.parametrize("mode", [0o755, 0o777, 0o775], ids=["private", "world-writable", "group-writable"])
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_pack_cache_another_account_can_modify_is_refused(
    tmp_path: Path, shell_id: str, shell: list[str], mode: int
) -> None:
    """[98]: a root run judges the cache root before it writes anything there, and refuses with 127.

    Mode 0755 is the liveness arm: the same run gets past the check and unpacks there.
    """
    root = _cache_root(tmp_path / "cache-root", mode=mode)
    runner, marker, key = _cache_trust_runner(tmp_path)
    result = _cache_trust_run(shell, tmp_path, runner, root)
    cache = root / key
    if mode == 0o755:
        assert _CACHE_REFUSAL not in result.stderr, result.stderr
        assert (cache / "mark.py").is_file(), result.stdout + result.stderr
        return
    assert result.returncode == 127, result.stdout + result.stderr
    assert f"{_CACHE_REFUSAL}{cache}: " in result.stderr, result.stderr
    assert not cache.exists(), "the root run unpacked into a cache another account can modify"
    assert not marker.exists()


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_cached_file_another_account_can_modify_is_refused(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """[98]: a file below the cache directory that another account can modify refuses a warm root run.

    Its content still matches its recorded hash, so the per-file check alone would run it.
    """
    root = _cache_root(tmp_path / "cache-root", mode=0o755)
    runner, marker, key = _cache_trust_runner(tmp_path)
    cache = root / key
    first = _cache_trust_run(shell, tmp_path, runner, root)
    assert (cache / "mark.py").is_file(), first.stdout + first.stderr
    (cache / "mark.py").chmod(0o666)
    result = _cache_trust_run(shell, tmp_path, runner, root)
    assert result.returncode == 127, result.stdout + result.stderr
    assert _CACHE_REFUSAL in result.stderr and "mark.py" in result.stderr, result.stderr
    assert not marker.exists()


@pytest.mark.parametrize("umask", [0o002, 0o022], ids=["umask-002", "umask-022-control"])
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_the_runner_decides_the_modes_of_its_unpack(
    tmp_path: Path, shell_id: str, shell: list[str], umask: int
) -> None:
    """[R6]: a root run under the caller's umask 002 (a host with per-user groups, a root login shell)
    created a group-writable cache directory and tree, which its own check then refused, on that run
    and on every later one. The runner unpacks under umask 022 itself: no refusal, nothing below the
    cache root group- or world-writable, and the warm run that follows passes too."""
    root = _cache_root(tmp_path / "cache-root", mode=0o755)
    runner, _, key = _cache_trust_runner(tmp_path)
    for _ in range(2):
        result = _cache_trust_run(shell, tmp_path, runner, root, umask=umask)
        assert _CACHE_REFUSAL not in result.stderr, result.stderr
        assert (root / key / "mark.py").is_file(), result.stdout + result.stderr
    writable = [path for path in root.rglob("*") if path.lstat().st_mode & 0o022 and not path.is_symlink()]
    assert writable == [], writable


@pytest.mark.parametrize("variable", ["XDG_CACHE_HOME", "HOME"])
@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_the_default_pack_cache_is_the_accounts_own_never_the_callers(
    tmp_path: Path, shell_id: str, shell: list[str], variable: str
) -> None:
    """[R3]: with PWSHPY_PACK_CACHE unset a root run took its pack cache from XDG_CACHE_HOME or HOME,
    which sudo's env_keep or sudo -E hand over from the caller, so the [98] check refused the run's own
    default with 127 (and the caller chose where root unpacks). The default now comes from the
    account's passwd home, as uv's cache does: no refusal, the tree there, nothing in the caller's."""
    caller = _cache_root(tmp_path / "caller-home", mode=0o777)
    runner, _, key = _cache_trust_runner(tmp_path)
    env = {**_env(tmp_path), **managed_python_env(tmp_path, managed=None), variable: str(caller)}
    del env["PWSHPY_PACK_CACHE"]
    if variable == "HOME":
        env.pop("XDG_CACHE_HOME", None)
    result = _run(shell, runner, "--pwshpy-no-install-uv", env=env)
    assert _CACHE_REFUSAL not in result.stderr, result.stderr
    own = tmp_path / "default-cache" / "pwshpy-pack" / key
    assert (own / "mark.py").is_file(), result.stdout + result.stderr
    assert [path.name for path in caller.rglob("pwshpy-pack")] == []


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_relative_pack_cache_is_judged_where_it_lies(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """[98]: a relative PWSHPY_PACK_CACHE is judged against the caller's directory, not refused as relative."""
    work = _cache_root(tmp_path / "work", mode=0o755)
    runner, _, key = _cache_trust_runner(tmp_path)
    env = {**_env(tmp_path), "PWSHPY_PACK_CACHE": "rel-cache", **managed_python_env(tmp_path, managed=None)}
    saved = os.umask(0o022)
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv from resolved shell + our own artefact
            [*shell, str(runner), "--pwshpy-no-install-uv"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            env=env,
            cwd=work,
        )
    finally:
        os.umask(saved)
    assert _CACHE_REFUSAL not in result.stderr, result.stderr
    assert (work / "rel-cache" / key / "mark.py").is_file(), result.stdout + result.stderr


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

    ``--version`` answers ``uv <version> (stand-in)``, after a successful ``self update`` the
    ``updates_to`` version. ``self update`` succeeds only when ``updates_to`` is given; otherwise it
    fails as a uv a package manager installed does (exit 2, :data:`_SELF_UPDATE_REFUSED`). Every other
    call, the run among them, is only recorded and exits 0, so which uv ran the script is read off its
    record.
    """
    directory.mkdir(parents=True, exist_ok=True)
    record = directory / "calls.txt"
    updated = directory / "updated"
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


def _calls(record: Path) -> list[str]:
    """The first argument of every call to a stand-in from :func:`_versioned_uv`; none when never called."""
    return record.read_text(encoding="utf-8").split() if record.exists() else []


def _min_uv_runner(tmp_path: Path, *, min_uv: str, installs: Path | None) -> Path:
    """A .sh runner recording ``min_uv``, no system-wide uv to find, and a local installer stand-in a curl
    double serves: it writes ``installer-ran`` into ``tmp_path`` and copies ``installs`` (when given) to
    ``$HOME/.local/bin/uv``, where uv's own installer puts uv. Nothing reaches the network. It prints to
    stdout as uv's own installer does, so a uv path taken from captured output would carry its text."""
    entry = tmp_path / "app.py"
    entry.write_text("print('never run: uv is a stand-in')\n")
    runner = _pack_sh(entry, tmp_path / "app.sh", min_uv=min_uv)
    text = runner.read_text(encoding="utf-8")
    assert text.count(str(_SYSTEM_WIDE_UV)) == 1
    runner.write_text(text.replace(str(_SYSTEM_WIDE_UV), str(tmp_path / "no-system-uv")), encoding="utf-8")
    installer = tmp_path / "local-uv-install.sh"
    script = (
        f": > '{tmp_path / 'installer-ran'}'\n"
        "echo 'downloading uv 99.0.0 (x86_64-unknown-linux-gnu)'\n"
        'echo "everything\'s installed!"\n'
    )
    if installs is not None:
        script += f'mkdir -p "$HOME/.local/bin"\ncp -p "{installs}" "$HOME/.local/bin/uv"\n'
    installer.write_text(script, encoding="utf-8")
    _with_local_uv_installer(runner, installer)
    return runner


def _installer_ran(tmp_path: Path) -> bool:
    return (tmp_path / "installer-ran").exists()


def _min_uv_run(
    shell: list[str], tmp_path: Path, runner: Path, *path_first: Path, install: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run ``runner`` with ``path_first`` and the system directories as the whole PATH, in a barren HOME
    that holds no uv (the fixed install locations are below it)."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    environment = {
        **_start_environment(),
        "PATH": os.pathsep.join([*map(str, path_first), "/usr/bin", "/bin"]),
        "HOME": str(home),
        "XDG_BIN_HOME": str(home / "xdgbin"),
        "CARGO_HOME": str(home / "cargo"),
        "PWSHPY_PACK_CACHE": str(tmp_path / "cache"),
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_CACHE_DIR": str(session_uv_cache()),
    }
    arguments = [] if install else ["--pwshpy-no-install-uv"]
    return _run_in(shell, runner, *arguments, env=environment, cwd=_work_dir(tmp_path))


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_uv_older_than_the_packed_minimum_is_self_updated_and_runs_the_script(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """The field case: a uv released before the Python the script needs knows no download of it. A file
    packed with a minimum runs `uv self update` on the uv it finds, names the old and the new version on
    one line, and runs the script with it once it reports the minimum or later; nothing is installed."""
    uv, record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(shell, tmp_path, runner, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    notice = f"pwshpy: uv self update brought the uv at {uv} from {_OLD_UV} to {_CURRENT_UV}"
    assert _pwshpy_lines(result) == [notice], result.stderr
    assert "self" in _calls(record), _calls(record)
    assert "run" in _calls(record), _calls(record)
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"


def _pwshpy_lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The lines on stderr the runner itself wrote (they start with ``pwshpy``)."""
    return [line for line in result.stderr.splitlines() if line.startswith("pwshpy")]


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_uv_already_at_the_minimum_is_still_self_updated_and_the_run_stays_quiet(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """`uv self update` runs on every start of a file packed with a minimum, also for a uv that already
    meets it; an update that changes nothing writes no line, and that uv runs the script."""
    uv, record = _versioned_uv(tmp_path / "bin", version=_MIN_UV, updates_to=_MIN_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(shell, tmp_path, runner, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _calls(record)
    assert "self" in calls and "run" in calls and calls.index("self") < calls.index("run"), calls
    assert _pwshpy_lines(result) == [], result.stderr
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_uv_at_the_minimum_whose_self_update_fails_still_runs_with_one_notice(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """A uv that meets the minimum but refuses `uv self update` (a package manager's, or no internet):
    one line names the failure, and that uv runs the script; nothing is installed."""
    uv, record = _versioned_uv(tmp_path / "bin", version=_MIN_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(shell, tmp_path, runner, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    notice = (
        f"pwshpy: uv self update failed (exit code 2: {_SELF_UPDATE_REFUSED}) for the uv at {uv}; "
        f"running it as uv {_MIN_UV}"
    )
    assert _pwshpy_lines(result) == [notice], result.stderr
    assert "self" in _calls(record) and "run" in _calls(record), _calls(record)
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_an_old_uv_first_on_path_gives_way_to_a_current_uv_later_on_path(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """An old uv that cannot update itself first on PATH, a current one later: the current one runs the
    script, `uv self update` runs on it, not on the old one, the run stays quiet, and nothing is
    installed. Before, every start downloaded a fresh uv."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    current, current_record = _versioned_uv(tmp_path / "current-bin", version=_MIN_UV, updates_to=_MIN_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(shell, tmp_path, runner, old.parent, current.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _pwshpy_lines(result) == [], result.stderr
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"
    assert "self" not in _calls(old_record) and "run" not in _calls(old_record), _calls(old_record)
    calls = _calls(current_record)
    assert "self" in calls and "run" in calls and calls.index("self") < calls.index("run"), calls


def test_an_old_uv_on_path_gives_way_to_the_uv_an_earlier_run_installed(tmp_path: Path) -> None:
    """The uv an earlier run installed sits in the installer's folder (``$HOME/.local/bin``), which PATH
    need not name: it runs the script, and uv's installer does not run again."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    _, current_record = _versioned_uv(tmp_path / "home" / ".local" / "bin", version=_MIN_UV, updates_to=_MIN_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(["sh"], tmp_path, runner, old.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not _installer_ran(tmp_path), "the runner ran uv's installer"
    assert "run" not in _calls(old_record), _calls(old_record)
    assert "run" in _calls(current_record), _calls(current_record)


def test_no_install_uv_takes_a_current_uv_later_on_path_over_an_old_first_one(tmp_path: Path) -> None:
    """--pwshpy-no-install-uv with an old uv first on PATH and a current one later: the current one runs
    the script without `uv self update`, rather than the run stopping with 127."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    current, current_record = _versioned_uv(tmp_path / "current-bin", version=_MIN_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(["sh"], tmp_path, runner, old.parent, current.parent, install=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "run" not in _calls(old_record), _calls(old_record)
    assert "self" not in _calls(current_record) and "run" in _calls(current_record), _calls(current_record)


def test_no_install_uv_runs_a_uv_at_the_minimum_without_updating_it(tmp_path: Path) -> None:
    """--pwshpy-no-install-uv changes nothing about uv: a uv that meets the minimum runs the script, and
    `uv self update` is never called."""
    uv, record = _versioned_uv(tmp_path / "bin", version=_MIN_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(["sh"], tmp_path, runner, uv.parent, install=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "self" not in _calls(record), _calls(record)
    assert "run" in _calls(record), _calls(record)


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_uv_its_self_update_cannot_bring_up_is_replaced_by_a_fresh_install(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """A uv that refuses `uv self update` (installed by a package manager) and stays old: one line names
    the failure, uv's installer runs, and the uv it installed runs the script, never the old one."""
    old, old_record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV)
    fresh, fresh_record = _versioned_uv(tmp_path / "staged-bin", version=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=fresh)
    result = _min_uv_run(shell, tmp_path, runner, old.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    notice = (
        f"pwshpy: uv {_OLD_UV} at {old} is older than {_MIN_UV}, the oldest uv this script runs with; "
        f"uv self update failed (exit code 2: {_SELF_UPDATE_REFUSED}); installing a current uv"
    )
    assert notice in result.stderr.splitlines(), result.stderr
    assert "installing a current uv for the current user from https://astral.sh/uv" in result.stderr, result.stderr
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
    result = _min_uv_run(["sh"], tmp_path, runner, old.parent)
    assert result.returncode == 127, result.stdout + result.stderr
    # pwshpy_die prefixes every fatal line of the .sh runner with "pwshpy pack: ".
    failure = (
        f"pwshpy pack: uv {_OLD_UV} at {old} is older than {_MIN_UV}, the oldest uv this script runs with, and no uv "
        f"{_MIN_UV} or later was found after installing one: update it (uv self update) or install a current uv "
        "from https://astral.sh/uv"
    )
    assert failure in result.stderr.splitlines(), result.stderr
    assert "run" not in _calls(old_record) and "run" not in _calls(stale_record)


def test_with_a_minimum_and_no_uv_found_the_installed_uv_runs_the_script(tmp_path: Path) -> None:
    """No uv anywhere: the installer runs as before, announced as before, and the uv it installed runs."""
    fresh, fresh_record = _versioned_uv(tmp_path / "staged-bin", version=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=fresh)
    result = _min_uv_run(["sh"], tmp_path, runner)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "uv was not found; installing it for the current user from https://astral.sh/uv" in result.stderr
    assert "self" not in _calls(fresh_record), _calls(fresh_record)
    assert "run" in _calls(fresh_record), _calls(fresh_record)


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_without_a_packed_minimum_an_old_uv_runs_as_found(tmp_path: Path, shell_id: str, shell: list[str]) -> None:
    """A file packed with `--min-uv none` behaves as every runner did before the minimum: the uv found
    runs the script, its version is never asked and it is never updated."""
    uv, record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv="none", installs=None)
    result = _min_uv_run(shell, tmp_path, runner, uv.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _calls(record) == ["run"], _calls(record)
    assert "pwshpy: " not in result.stderr, result.stderr
    assert not _installer_ran(tmp_path)


def test_no_install_uv_refuses_an_old_uv_without_updating_it(tmp_path: Path) -> None:
    """--pwshpy-no-install-uv also rules out `uv self update`: an old uv stops the run with 127, untouched."""
    uv, record = _versioned_uv(tmp_path / "old-bin", version=_OLD_UV, updates_to=_CURRENT_UV)
    runner = _min_uv_runner(tmp_path, min_uv=_MIN_UV, installs=None)
    result = _min_uv_run(["sh"], tmp_path, runner, uv.parent, install=False)
    assert result.returncode == 127, result.stdout + result.stderr
    failure = (
        f"pwshpy pack: uv {_OLD_UV} at {uv} is older than {_MIN_UV}, the oldest uv this script runs with, and "
        "--pwshpy-no-install-uv was given: update it (uv self update) or install a current uv from "
        "https://astral.sh/uv"
    )
    assert failure in result.stderr.splitlines(), result.stderr
    # Only asked for its version (the search for a current uv asks too): never updated, never run.
    assert set(_calls(record)) == {"--version"}, _calls(record)


@pytest.mark.parametrize("min_uv", ["0.13.15", "none"], ids=["minimum", "none"])
def test_info_names_the_packed_minimum_uv(tmp_path: Path, min_uv: str) -> None:
    """--pwshpy-info shows the minimum the pack recorded, or that there is none."""
    entry = tmp_path / "app.py"
    entry.write_text("print('hi')\n")
    runner = _pack_sh(entry, tmp_path / "app.sh", min_uv=min_uv)
    result = _run(["sh"], runner, "--pwshpy-info", env=_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    expected = {
        "0.13.15": "min uv     : 0.13.15 (the uv found is kept current at every start; one still older is replaced)",
        "none": "min uv     : none (any uv found runs)",
    }[min_uv]
    assert expected in result.stdout.splitlines(), result.stdout


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_as_root_a_missing_path_directory_is_left_off_uvs_path_silently(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """A PATH entry naming a directory that does not exist (an uninstalled program's) holds nothing uv
    could run: a root run leaves it off without a line, while a directory other accounts can modify
    still gets its line."""
    _needs_managed_python()
    missing = tmp_path / "uninstalled" / "bin"
    planted = _planted_uv(tmp_path).parent
    runner, uv = _python_runner(tmp_path, as_root=True)
    environment = _trust_env(tmp_path, missing, planted, uv.parent)
    result = _run_in(
        shell, runner, "--pwshpy-no-install-uv", "--pwshpy-verbose", env=environment, cwd=_work_dir(tmp_path)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"pwshpy: leaving {missing} off uv's PATH" not in result.stderr, result.stderr
    assert f"pwshpy: leaving {planted} off uv's PATH: " in result.stderr, result.stderr


# --- the packed script learns its runner's own path (PWSHPY_PACK_RUNNER) ---------------------------

#: A script that reports the runner path its runner handed it, or that it got none.
_ENTRY_REPORTING_RUNNER = """import os

print("runner:" + os.environ.get("PWSHPY_PACK_RUNNER", "<unset>"))
"""
#: What a test puts in the caller's environment: a value the packed script must never see.
_INHERITED_RUNNER = "inherited-from-the-caller.sh"


def _reported_runner(result: subprocess.CompletedProcess[str]) -> str | None:
    """The runner path the packed script reported, ``<unset>`` when it got none, None when it never ran."""
    for line in result.stdout.splitlines():
        if line.startswith("runner:"):
            return line[len("runner:") :]
    return None


def _run_as_named(
    shell: list[str], name: str, *args: str, env: dict[str, str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    """Run the runner the caller names ``name`` (relative to ``cwd`` or absolute) under ``shell``."""
    return subprocess.run(  # noqa: S603 - fixed argv from resolved shell + our own artefact
        [*shell, name, *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
        env=env,
        cwd=cwd,
    )


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
@pytest.mark.parametrize("form", ["absolute", "bare-name", "relative-with-dot-dot"])
def test_the_packed_script_gets_the_absolute_path_of_its_runner(
    tmp_path: Path, shell_id: str, shell: list[str], form: str
) -> None:
    """The script's sys.argv[0] is its copy in the pack cache; PWSHPY_PACK_RUNNER names the .sh the caller
    started, absolute however the caller named it, and never the value the caller's environment held."""
    folder = tmp_path / "runner dir"
    folder.mkdir()
    entry = tmp_path / "where.py"
    entry.write_text(_ENTRY_REPORTING_RUNNER)
    runner = _pack_sh(entry, folder / "where.sh")
    name, cwd = {
        "absolute": (str(runner), tmp_path),
        "bare-name": (runner.name, folder),
        "relative-with-dot-dot": (f"../{folder.name}/{runner.name}", folder),
    }[form]
    env = {**_env(tmp_path), RUNNER_ENV_VAR: _INHERITED_RUNNER}
    result = _run_as_named(shell, name, env=env, cwd=cwd)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_runner(result) == str(runner), result.stdout + result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_runner_started_through_a_linked_folder_reports_the_link(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """Named through a symlinked folder, the runner hands over the path as the caller named it, the link
    kept (the exact string, not merely the same file)."""
    folder = tmp_path / "real"
    folder.mkdir()
    entry = tmp_path / "where.py"
    entry.write_text(_ENTRY_REPORTING_RUNNER)
    runner = _pack_sh(entry, folder / "where.sh")
    (tmp_path / "link").symlink_to(folder, target_is_directory=True)
    result = _run_as_named(shell, f"link/{runner.name}", env=_env(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_runner(result) == f"{tmp_path}/link/{runner.name}", result.stdout + result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_dot_dot_after_a_linked_folder_reports_the_file_the_shell_runs(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """``A/link/../where.sh`` with ``A/link`` -> ``B/C``: the shell opens ``B/where.sh`` (the kernel walks
    the link before the ``..``), so that is the path handed over, never ``A/where.sh``, the different
    file a lexical ``..`` names."""
    side_a = tmp_path / "A"
    side_b = tmp_path / "B"
    (side_b / "C").mkdir(parents=True)
    side_a.mkdir()
    entry = tmp_path / "where.py"
    entry.write_text(_ENTRY_REPORTING_RUNNER)
    runner = _pack_sh(entry, side_b / "where.sh")
    (side_a / runner.name).write_text("echo 'runner:the decoy beside the link ran'\n")
    (side_a / "link").symlink_to(side_b / "C", target_is_directory=True)
    result = _run_as_named(shell, f"A/link/../{runner.name}", env=_env(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    expected = f"{os.path.realpath(side_b)}/{runner.name}"
    assert _reported_runner(result) == expected, result.stdout + result.stderr


#: The shells of this file plus bash in POSIX mode, the /bin/sh of macOS, whose logical cd refuses a
#: folder that exists only physically (plain bash falls back to the physical folder by itself).
_SHELLS_AND_BASH_POSIX = _SHELLS + ([("bash-posix", ["bash", "--posix"])] if shutil.which("bash") else [])


@pytest.mark.parametrize("shell_id,shell", _SHELLS_AND_BASH_POSIX, ids=[s[0] for s in _SHELLS_AND_BASH_POSIX])
def test_a_dot_dot_out_of_a_linked_working_folder_runs_and_reports_the_physical_path(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """The caller works in ``home/proj`` -> ``srv/r/proj`` and starts ``../d/where.sh``: the kernel opens
    ``srv/r/d/where.sh``, while ``home/d``, the folder a logical ``cd ..`` names, does not exist. The run
    goes ahead (dash, busybox ash and bash --posix refuse that logical cd) and the script gets the
    physical path of the file the shell opened, with no cd error on stderr."""
    real_project = tmp_path / "srv" / "r" / "proj"
    real_project.mkdir(parents=True)
    (tmp_path / "srv" / "r" / "d").mkdir()
    (tmp_path / "home").mkdir()
    linked_project = tmp_path / "home" / "proj"
    linked_project.symlink_to(real_project, target_is_directory=True)
    entry = tmp_path / "where.py"
    entry.write_text(_ENTRY_REPORTING_RUNNER)
    runner = _pack_sh(entry, tmp_path / "srv" / "r" / "d" / "where.sh")
    # PWD names the link, as in a shell that cd'd into it: the shell keeps that logical working folder.
    env = {**_env(tmp_path), "PWD": str(linked_project)}
    result = _run_as_named(shell, f"../d/{runner.name}", env=env, cwd=linked_project)
    assert result.returncode == 0, result.stdout + result.stderr
    expected = f"{os.path.realpath(tmp_path / 'srv' / 'r' / 'd')}/{runner.name}"
    assert _reported_runner(result) == expected, result.stdout + result.stderr
    assert "cd:" not in result.stderr, result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_folder_named_dash_is_a_folder_not_the_previous_directory(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """``sh -- -/where.sh``: the folder part is exactly ``-``, which ``cd`` alone reads as OLDPWD; the path
    handed over names the folder called ``-``, whatever OLDPWD holds."""
    folder = tmp_path / "-"
    folder.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    entry = tmp_path / "where.py"
    entry.write_text(_ENTRY_REPORTING_RUNNER)
    runner = _pack_sh(entry, folder / "where.sh")
    env = {**_env(tmp_path), "OLDPWD": str(elsewhere)}
    result = _run_as_named([*shell, "--"], f"-/{runner.name}", env=env, cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_runner(result) == str(runner), result.stdout + result.stderr


@pytest.mark.parametrize("shell_id,shell", _SHELLS, ids=[s[0] for s in _SHELLS])
def test_a_runner_read_from_stdin_hands_the_script_no_runner_path(
    tmp_path: Path, shell_id: str, shell: list[str]
) -> None:
    """Read from stdin, the runner has no file of its own: the script gets no PWSHPY_PACK_RUNNER, not even
    the caller's."""
    entry = tmp_path / "where.py"
    entry.write_text(_ENTRY_REPORTING_RUNNER)
    runner = _pack_sh(entry, tmp_path / "where.sh")
    with runner.open("rb") as text:
        result = subprocess.run(  # noqa: S603 - fixed argv from resolved shell + our own artefact
            [*shell],
            stdin=text,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            env={**_env(tmp_path), RUNNER_ENV_VAR: _INHERITED_RUNNER},
            cwd=_work_dir(tmp_path),
        )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_runner(result) == "<unset>", result.stdout + result.stderr


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "not-root"])
def test_a_root_run_hands_the_script_its_runner_too(tmp_path: Path, as_root: bool) -> None:
    """A root run prepares uv's environment on its own branch (the shim, fixed helper PATH, the account's
    own home); PWSHPY_PACK_RUNNER is set on both branches, from a name relative to the caller's directory."""
    _needs_managed_python()
    runner, uv = _python_runner(tmp_path, as_root=as_root, source=_ENTRY_REPORTING_RUNNER)
    env = {**_trust_env(tmp_path, uv.parent), RUNNER_ENV_VAR: _INHERITED_RUNNER}
    result = _run_as_named(["sh"], runner.name, "--pwshpy-no-install-uv", env=env, cwd=runner.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _reported_runner(result) == str(runner), result.stdout + result.stderr


@_needs_non_root
def test_the_elevated_relaunch_hands_the_script_the_file_the_caller_started(tmp_path: Path) -> None:
    """The --pwshpy-elevate relaunch runs this same file (sudo keeps the working directory a relative name
    is relative to) and sets PWSHPY_PACK_RUNNER itself, so the script sees the .sh the caller started and
    never the value the caller's environment held (the sudo double passes the whole environment on)."""
    runner, _marker, environment = _elevate_setup(tmp_path, grant=True, source=_ENTRY_REPORTING_RUNNER)
    environment[RUNNER_ENV_VAR] = _INHERITED_RUNNER
    result = _run_as_named(["sh"], runner.name, "--pwshpy-elevate", env=environment, cwd=runner.parent)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_relaunches(tmp_path / "sudo-calls.txt", Path(runner.name))) == 1
    assert _reported_runner(result) == str(runner), result.stdout + result.stderr
