"""native external-process runner: os_agnostic, hermetic tests.

Every case drives the current Python interpreter (``sys.executable``) so it runs
identically on Linux, macOS, and Windows without mocking - proving the real
contract: argv is passed as data (no shell), exit_code is always captured, stderr
is data, stdin/env/timeout/missing-exe all behave.
"""

from __future__ import annotations

import errno
import importlib
import os
import subprocess  # nosec B404 - only the Popen type is used
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import psutil
import pytest
from process_tree_programs import beats, finished, is_stopped, parent_argv, wait_for_beats

from pwshpy.adapters.native import _tree_reaper, child_env
from pwshpy.adapters.native.marshal import native_error
from pwshpy.adapters.native.process_exec import run_process
from pwshpy.adapters.native.process_tree import (
    PipeReader,
    ProcessTree,
    _launch,  # pyright: ignore[reportPrivateUsage]
)
from pwshpy.composition import build_ps
from pwshpy.domain.errors import NativeAccessDeniedError, NativeCallError, OperationTimeoutError
from pwshpy.domain.records import ProcessResult


@pytest.mark.os_agnostic
def test_captures_stdout_and_zero_exit() -> None:
    """A successful run returns a ProcessResult with captured stdout and exit 0."""
    result = run_process([sys.executable, "-c", "print('hello')"])
    assert isinstance(result, ProcessResult)
    assert result.exit_code == 0
    assert result.stdout.strip() == "hello"
    assert result.succeeded is True
    assert result.duration_s >= 0.0


@pytest.mark.os_agnostic
def test_captures_stderr_and_nonzero_exit() -> None:
    """stderr is captured as plain data and a nonzero exit is reported, not raised."""
    result = run_process([sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"])
    assert result.exit_code == 3
    assert "boom" in result.stderr
    assert result.succeeded is False


@pytest.mark.os_agnostic
def test_check_raises_on_nonzero_exit() -> None:
    """.check() raises NativeCallError when the process failed."""
    result = run_process([sys.executable, "-c", "import sys; sys.exit(2)"])
    with pytest.raises(NativeCallError):
        result.check()


@pytest.mark.os_agnostic
def test_check_returns_self_on_success() -> None:
    """.check() returns the result unchanged when the process succeeded."""
    result = run_process([sys.executable, "-c", ""])
    assert result.check() is result


@pytest.mark.os_agnostic
def test_argv_is_data_never_shell_interpreted() -> None:
    """A shell-metacharacter argument reaches the child verbatim (no shell in the middle)."""
    payload = "; echo owned && rm -rf /"
    result = run_process([sys.executable, "-c", "import sys; print(sys.argv[1])", payload])
    assert result.stdout.strip() == payload


@pytest.mark.os_agnostic
def test_input_text_is_piped_to_stdin() -> None:
    """input_text is delivered on the child's stdin."""
    result = run_process(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().upper())"],
        input_text="abc",
    )
    assert result.stdout.strip() == "ABC"


@pytest.mark.os_agnostic
def test_env_replaces_child_environment() -> None:
    """A provided env is the child's full environment (here: os.environ plus one var)."""
    result = run_process(
        [sys.executable, "-c", "import os; print(os.environ.get('PWSHPY_EXEC_PROBE', 'MISSING'))"],
        env={**os.environ, "PWSHPY_EXEC_PROBE": "present"},
    )
    assert result.stdout.strip() == "present"


_REPORTS_SYSTEMROOT = "import os; print(os.environ.get('SYSTEMROOT', '<absent>'))"
#: Each way run_process starts a child: subprocess.run, the capped Popen, the process-tree strategy.
_START_PATHS = pytest.mark.parametrize(
    ("wait_tree", "max_output_bytes"), [(False, None), (False, 1024), (True, None)], ids=["run", "capped", "tree"]
)


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="SYSTEMROOT is what a Windows program needs to start")
@_START_PATHS
def test_a_windows_child_given_an_env_without_systemroot_starts_with_the_callers(
    wait_tree: bool, max_output_bytes: int | None
) -> None:
    """A mapping without SYSTEMROOT still starts a Python child on Windows, which sees the caller's value."""
    result = run_process(
        [sys.executable, "-c", _REPORTS_SYSTEMROOT],
        env={"PWSHPY_EXEC_PROBE": "1"},
        wait_tree=wait_tree,
        max_output_bytes=max_output_bytes,
        timeout=60,
    )
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == os.environ["SYSTEMROOT"]


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the POSIX arm of the SYSTEMROOT rule")
@_START_PATHS
def test_a_posix_child_gets_only_the_given_env_though_the_caller_has_a_systemroot(
    monkeypatch: pytest.MonkeyPatch, wait_tree: bool, max_output_bytes: int | None
) -> None:
    """Off Windows the mapping stays the child's whole environment: a caller's SYSTEMROOT is not added."""
    monkeypatch.setenv("SYSTEMROOT", "/opt/not-windows")
    result = run_process(
        [sys.executable, "-c", _REPORTS_SYSTEMROOT],
        env={"PWSHPY_EXEC_PROBE": "1"},
        wait_tree=wait_tree,
        max_output_bytes=max_output_bytes,
        timeout=60,
    )
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "<absent>"


#: The two copies of the rule: the shared one, and the stdlib-only tree reaper's own.
_CHILD_ENVIRONMENT_RULES = pytest.mark.parametrize(
    "rule",
    [child_env.child_environment, _tree_reaper.child_environment],
    ids=["child_env", "tree_reaper"],
)


@pytest.mark.os_agnostic
@_CHILD_ENVIRONMENT_RULES
def test_on_windows_systemroot_is_added_only_to_a_mapping_without_it_in_any_case(
    monkeypatch: pytest.MonkeyPatch, rule: Any
) -> None:
    """The caller's SYSTEMROOT joins a mapping that lacks it; one naming it in any case keeps its own value."""
    caller = os.environ.get("SYSTEMROOT", "C:\\Windows")
    monkeypatch.setenv("SYSTEMROOT", caller)
    monkeypatch.setattr(sys, "platform", "win32")
    assert rule(None) is None
    assert rule({"A": "1"}) == {"SYSTEMROOT": caller, "A": "1"}
    assert rule({"SystemRoot": "D:\\Win"}) == {"SystemRoot": "D:\\Win"}


@pytest.mark.os_agnostic
def test_timeout_raises_operation_timeout_error() -> None:
    """[130]: a run that outlives its timeout is killed and raises the typed timeout, still a NativeCallError."""
    with pytest.raises(OperationTimeoutError) as caught:
        build_ps().exec([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.5)
    assert isinstance(caught.value, NativeCallError)  # existing `except NativeCallError` callers keep working
    assert caught.value.timeout == 0.5
    assert "exceeded its 0.5s timeout" in str(caught.value)  # message kept


@pytest.mark.os_agnostic
def test_missing_executable_raises() -> None:
    """A nonexistent executable raises NativeCallError, never the timeout type (the item's whole point)."""
    with pytest.raises(NativeCallError) as caught:
        run_process(["pwshpy-definitely-not-a-real-binary-xyz"])
    assert not isinstance(caught.value, OperationTimeoutError)


@pytest.mark.os_agnostic
def test_empty_argv_raises() -> None:
    """An empty argv list is rejected up front."""
    with pytest.raises(NativeCallError):
        run_process([])


# --- [52] wait_tree: wait for every process the started program spawned -------------------------

_GRANDCHILD_SECONDS = 3.0
#: For a test whose program must return while the grandchild still runs: long enough that a slow start
#: of the program on a loaded host is not taken for waiting.
_OUTLIVING_SECONDS = 15.0
#: The timeouts tried in turn until the grandchild was running when its tree was killed.
_KILL_TIMEOUTS = (3.0, 15.0, 45.0)
_ON_MACOS = sys.platform == "darwin"
_MACOS_GAP = "macOS has no subreaper: a setsid/daemonized grandchild leaves the process group (documented gap)"


def _timed_exec(argv: list[str], *, wait_tree: bool = False) -> tuple[ProcessResult, float]:
    started = time.monotonic()
    result = run_process(argv, wait_tree=wait_tree, timeout=120)
    return result, time.monotonic() - started


@pytest.mark.os_agnostic
def test_wait_tree_waits_for_a_background_grandchild(tmp_path: Path) -> None:
    """wait_tree=True returns only after the grandchild the program started has finished."""
    base = tmp_path / "bg"
    result, elapsed = _timed_exec(parent_argv("background", base, _GRANDCHILD_SECONDS), wait_tree=True)
    assert finished(base), f"returned after {elapsed:.2f}s while the grandchild still ran"
    assert elapsed >= _GRANDCHILD_SECONDS
    assert result.exit_code == 0
    assert "parent done" in result.stdout


@pytest.mark.os_agnostic
@pytest.mark.skipif(_ON_MACOS, reason=_MACOS_GAP)
def test_wait_tree_waits_for_a_daemonized_grandchild(tmp_path: Path) -> None:
    """A grandchild that double-forks + setsid (POSIX) or is DETACHED (Windows) is still waited for."""
    base = tmp_path / "daemon"
    result, elapsed = _timed_exec(parent_argv("daemon", base, _GRANDCHILD_SECONDS), wait_tree=True)
    assert finished(base), f"returned after {elapsed:.2f}s while the daemonized grandchild still ran"
    assert elapsed >= _GRANDCHILD_SECONDS
    assert result.exit_code == 0


@pytest.mark.os_macos
@pytest.mark.skipif(not _ON_MACOS, reason="pins the macOS-only gap")
def test_wait_tree_on_macos_does_not_cover_a_daemonized_grandchild(tmp_path: Path) -> None:
    """The documented macOS gap: a setsid grandchild leaves the process group and is not waited for."""
    base = tmp_path / "daemon"
    result, elapsed = _timed_exec(parent_argv("daemon", base, _OUTLIVING_SECONDS), wait_tree=True)
    assert result.exit_code == 0
    assert elapsed < _OUTLIVING_SECONDS
    assert not finished(base)


@pytest.mark.os_agnostic
def test_without_wait_tree_returns_before_the_grandchild(tmp_path: Path) -> None:
    """The default (wait_tree=False) keeps today's behaviour: only the started program is waited for."""
    base = tmp_path / "default"
    result, elapsed = _timed_exec(parent_argv("background", base, _OUTLIVING_SECONDS))
    assert result.exit_code == 0
    assert elapsed < _OUTLIVING_SECONDS
    assert not finished(base)


def _assert_timeout_kills_the_tree(tmp_path: Path, mode: str) -> None:
    # A grandchild killed before its first beat proves nothing about the kill, so a loaded host gets
    # another try with a longer timeout; a tree the kill missed would still beat and fail below.
    for timeout in _KILL_TIMEOUTS:
        base = tmp_path / f"{mode}-{timeout:g}"
        lifetime = timeout + 60.0
        started = time.monotonic()
        with pytest.raises(OperationTimeoutError) as caught:
            run_process(parent_argv(mode, base, lifetime), wait_tree=True, timeout=timeout)
        elapsed = time.monotonic() - started
        assert caught.value.timeout == timeout
        assert elapsed < lifetime  # the grandchild was not waited out
        assert is_stopped(base), "the grandchild kept running after the timeout"
        assert not finished(base)
        if beats(base):
            return
    pytest.fail(f"the grandchild never started within {_KILL_TIMEOUTS[-1]:g} s")


@pytest.mark.os_agnostic
def test_wait_tree_timeout_kills_the_whole_tree(tmp_path: Path) -> None:
    """On timeout the tree is killed (nothing left running) and OperationTimeoutError is raised."""
    _assert_timeout_kills_the_tree(tmp_path, "background")


@pytest.mark.os_agnostic
@pytest.mark.skipif(_ON_MACOS, reason=_MACOS_GAP)
def test_wait_tree_timeout_kills_a_daemonized_grandchild(tmp_path: Path) -> None:
    """The kill on timeout reaches a grandchild that left the process group / console too."""
    _assert_timeout_kills_the_tree(tmp_path, "daemon")


@pytest.mark.os_agnostic
def test_wait_tree_captures_output_of_a_grandchild_that_inherits_stdout(tmp_path: Path) -> None:
    """A grandchild that keeps the inherited stdout contributes its output to the result."""
    result = run_process(parent_argv("inherit", tmp_path / "inherit", 1.0), wait_tree=True, timeout=60)
    assert "parent done" in result.stdout
    assert "grandchild out" in result.stdout


@pytest.mark.os_agnostic
def test_wait_tree_reports_the_started_programs_exit_code_under_env(tmp_path: Path) -> None:
    """The exit code is the started program's own; env reaches it like the default path."""
    result = run_process(
        parent_argv("background", tmp_path / "rc", 0.5),
        wait_tree=True,
        env={**os.environ, "PARENT_EXIT": "3"},
    )
    assert result.exit_code == 3
    assert finished(tmp_path / "rc")


@pytest.mark.os_agnostic
def test_wait_tree_pipes_input_text_and_honours_cwd(tmp_path: Path) -> None:
    """input_text reaches stdin and cwd is the child's working directory under wait_tree."""
    result = run_process(
        [sys.executable, "-c", "import os, sys; print(sys.stdin.read().upper(), os.getcwd())"],
        wait_tree=True,
        input_text="abc",
        cwd=str(tmp_path),
    )
    assert result.stdout.split()[0] == "ABC"
    assert Path(result.stdout.split(maxsplit=1)[1].strip()).samefile(tmp_path)


@pytest.mark.os_agnostic
def test_wait_tree_missing_executable_raises_native_call_error() -> None:
    """A missing program is a NativeCallError naming it, never the timeout type."""
    with pytest.raises(NativeCallError, match="Executable not found") as caught:
        run_process(["pwshpy-definitely-not-a-real-binary-xyz"], wait_tree=True)
    assert not isinstance(caught.value, OperationTimeoutError)


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the wait_tree helper runs on POSIX only")
@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root may execute a mode-644 file")
def test_wait_tree_types_a_refused_start_like_the_default_path(tmp_path: Path) -> None:
    """A program the caller may not execute is a NativeAccessDeniedError with or without wait_tree.

    The helper starts the program in its own process, so the errno has to cross the status pipe;
    without it the parent could only build a plain NativeCallError from the text.
    """
    program = tmp_path / "not-executable"
    program.write_bytes(b"#!/bin/sh\nexit 0\n")
    program.chmod(0o644)
    with pytest.raises(NativeAccessDeniedError) as default_path:
        build_ps().exec([str(program)])
    with pytest.raises(NativeAccessDeniedError) as tree_path:
        build_ps().exec([str(program)], wait_tree=True, timeout=60)
    assert tree_path.value.errno == default_path.value.errno == errno.EACCES
    assert str(tree_path.value).startswith(f"Failed to run {str(program)!r}: PermissionError: ")


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal semantics")
def test_wait_tree_reports_a_signal_death_like_the_default_path() -> None:
    """A program killed by a signal reports -N, exactly as subprocess (and wait_tree=False) does."""
    argv = [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
    assert run_process(argv, wait_tree=True).exit_code == run_process(argv).exit_code == -9


#: What Popen itself says about a non-str argv element, env value or cwd (the helper adds no wording).
_POPEN_REFUSES_AN_INT = "Failed to run 'echo': TypeError: expected str, bytes or os.PathLike object, not int"


@pytest.mark.os_posix
@pytest.mark.skipif(sys.platform == "win32", reason="the wait_tree helper runs on POSIX only")
@pytest.mark.parametrize(
    ("argv", "env"),
    [(["echo", 5], None), (["echo"], {"A": 1})],
    ids=["int-argv-element", "int-env-value"],
)
def test_wait_tree_reports_popens_own_refusal_of_a_non_str_element(argv: list[Any], env: dict[str, Any] | None) -> None:
    """A non-str argv element or env value reaches the caller as Popen's own TypeError text."""
    with pytest.raises(NativeCallError) as caught:
        build_ps().exec(argv, env=env, wait_tree=True, timeout=60)
    assert str(caught.value) == _POPEN_REFUSES_AN_INT


def _platform_tree() -> ProcessTree:
    if sys.platform == "win32":
        from pwshpy.adapters.native.process_tree_windows import WindowsJobTree

        return WindowsJobTree()
    from pwshpy.adapters.native.process_tree_posix import PosixReaperTree

    return PosixReaperTree()


@pytest.mark.os_agnostic
def test_an_aborted_tree_wait_kills_the_tree(tmp_path: Path) -> None:
    """Closing the tree without a finished wait (an exception, Ctrl-C) kills it, as subprocess.run does."""
    base = tmp_path / "abort"
    tree = _platform_tree()
    try:
        tree.launch(parent_argv("background", base, 60.0), cwd=None, env=None, with_stdin=False)
        wait_for_beats(base)
    finally:
        tree.close()
    assert is_stopped(base), "the grandchild kept running after the aborted wait"


@pytest.mark.os_agnostic
def test_tree_output_reader_returns_what_it_has_when_the_pipe_stays_open() -> None:
    """A pipe held open by a process outside the tree cannot block the result past the drain deadline."""
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"partial\r\n")
        reader = PipeReader(os.fdopen(read_fd, "rb"))
        started = time.monotonic()
        assert reader.text(time.monotonic() + 0.5) == "partial\n"
        assert time.monotonic() - started < 5.0
    finally:
        os.close(write_fd)


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 job objects")
def test_a_launch_that_finds_no_thread_to_resume_raises_and_reaps(monkeypatch: pytest.MonkeyPatch) -> None:
    """[B2]: the program is created suspended; with no thread to resume it would never run and the wait
    would never end, so launch raises NativeCallError and the suspended process is killed and reaped."""
    # Imported here: the module needs pywin32, which only a Windows install has.
    from pwshpy.adapters.native.process_tree_windows import WindowsJobTree

    launched: list[int] = []

    def _no_threads(process: psutil.Process) -> list[object]:
        launched.append(process.pid)
        return []

    # psutil is the third-party edge: no real process can be made to report no thread.
    monkeypatch.setattr(psutil.Process, "threads", _no_threads)
    tree = WindowsJobTree()
    try:
        with pytest.raises(NativeCallError, match="no thread"):
            tree.launch([sys.executable, "-c", "pass"], cwd=None, env=None, with_stdin=False)
        # Asked of the job, not by pid: Windows hands a freed pid to the next process at once, so
        # psutil.pid_exists read True under parallel workers. It is asked before close(), whose
        # KILL_ON_JOB_CLOSE would end a process launch failed to kill and hide the defect.
        assert tree.wait(time.monotonic() + 5.0), "the suspended process is still alive in the job"
    finally:
        tree.close()
    assert launched


_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _open_tree(base: Path) -> list[Any]:
    """Open a waitable handle to every live process whose command line names ``base``, oldest first.

    Found by command line, not through the job, so the test does not ask the code under test
    which processes belong to the tree.
    """
    win32api: Any = importlib.import_module("win32api")  # pywin32 exists only on Windows
    pywintypes: Any = importlib.import_module("pywintypes")
    found = [process for process in psutil.process_iter(["cmdline", "create_time"]) if _names(process, str(base))]
    oldest_first = sorted(found, key=lambda p: p.info.get("create_time") or 0.0)
    opened = (_open_process(win32api, pywintypes, process.pid) for process in oldest_first)
    return [handle for handle in opened if handle is not None]


def _names(process: psutil.Process, text: str) -> bool:
    """Tell whether ``text`` occurs in an argument of the process's command line."""
    cmdline: list[str] = process.info.get("cmdline") or []
    return any(text in part for part in cmdline)


def _open_process(win32api: Any, pywintypes: Any, pid: int) -> Any | None:
    try:
        return win32api.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    except pywintypes.error:
        return None  # exited since the listing


def _still_running(handles: Sequence[Any]) -> list[Any]:
    """Return the handles whose process has not exited yet."""
    win32event: Any = importlib.import_module("win32event")
    return [handle for handle in handles if win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_TIMEOUT]


def _release(handles: Sequence[Any], popen: subprocess.Popen[bytes]) -> None:
    for handle in handles:
        handle.Close()
    for stream in (popen.stdout, popen.stderr):
        if stream is not None:
            stream.close()


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 job objects")
def test_kill_returns_only_once_every_member_has_exited(tmp_path: Path) -> None:
    """TerminateJobObject empties the job's count and process list at once while the members run on
    for milliseconds: kill() returns only once every process of the tree has exited, so a timeout's
    "its process tree was killed" holds when it is raised."""
    from pwshpy.adapters.native.process_tree_windows import WindowsJobTree

    base = tmp_path / "member"
    tree = WindowsJobTree()
    popen = tree.launch(parent_argv("background", base, 60.0), cwd=None, env=None, with_stdin=False)
    members: list[Any] = []
    running: list[Any] = []
    try:
        wait_for_beats(base)
        members = _open_tree(base)
        assert members, "no process of the tree was found"
        tree.kill()
        running = _still_running(members)
    finally:
        tree.close()
        _release(members, popen)
    assert not running, f"{len(running)} of {len(members)} processes of the tree still ran after kill()"


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 job objects")
def test_kill_waits_for_a_member_the_job_lists_only_after_the_termination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A member terminated inside CreateProcess can add its child to the job after the termination:
    kill() asks the job again and waits for that child too, until a round lists no member."""
    from pwshpy.adapters.native.process_tree_windows import WindowsJobTree

    win32job: Any = importlib.import_module("win32job")  # pywin32 exists only on Windows
    win32process: Any = importlib.import_module("win32process")
    base = tmp_path / "late"
    tree = WindowsJobTree()
    popen = tree.launch(parent_argv("background", base, 60.0), cwd=None, env=None, with_stdin=False)
    members: list[Any] = []
    running: list[Any] = []
    rounds: list[list[int]] = []
    late_pid = -1
    try:
        wait_for_beats(base)
        members = _open_tree(base)
        late_pid = int(win32process.GetProcessId(members[-1]))  # the grandchild, the newest process
        real_query = win32job.QueryInformationJobObject

        # pywin32 is the third-party edge: a child born inside the termination cannot be staged on
        # purpose, so the job's process list hides the grandchild in the first round and names it
        # alone in the second, as the list of a job it joined after the termination would.
        def _query(job: Any, info_class: int) -> Any:
            info = real_query(job, info_class)
            if info_class != win32job.JobObjectBasicProcessIdList:
                return info
            staged = {0: [pid for pid in info if pid != late_pid], 1: [late_pid]}
            answer = staged.get(len(rounds), list(info))
            rounds.append(answer)
            return tuple(answer)

        monkeypatch.setattr(win32job, "QueryInformationJobObject", _query)
        tree.kill()
        running = _still_running(members)
    finally:
        monkeypatch.undo()
        tree.close()
        _release(members, popen)
    assert len(rounds) >= 3 and rounds[1] == [late_pid] and rounds[-1] == [], rounds
    assert not running, f"{len(running)} of {len(members)} processes of the tree still ran after kill()"


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="Win32 job objects")
def test_kill_refuses_to_report_a_member_that_does_not_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A member that outlives the kill grace is reported, not left running behind a "killed" tree."""
    from pwshpy.adapters.native.process_tree_windows import WindowsJobTree

    win32event: Any = importlib.import_module("win32event")  # pywin32 exists only on Windows
    waited_ms: list[int] = []

    # pywin32 is the third-party edge: no real process can be made to outlive TerminateJobObject.
    def _never_exits(handles: Sequence[Any], wait_all: bool, milliseconds: int) -> int:
        waited_ms.append(milliseconds)
        return int(win32event.WAIT_TIMEOUT)

    def _still_alive(handle: Any, milliseconds: int) -> int:
        return int(win32event.WAIT_TIMEOUT)

    tree = WindowsJobTree()
    popen = tree.launch([sys.executable, "-c", "import time; time.sleep(60)"], cwd=None, env=None, with_stdin=False)
    try:
        monkeypatch.setattr(win32event, "WaitForMultipleObjects", _never_exits)
        monkeypatch.setattr(win32event, "WaitForSingleObject", _still_alive)
        with pytest.raises(
            NativeCallError, match=r"process\(es\) of the job still running 10s after TerminateJobObject"
        ):
            tree.kill()
    finally:
        monkeypatch.undo()
        tree.close()
        _release([], popen)
    assert len(waited_ms) == 1
    assert 9000 <= waited_ms[0] <= 10000


class _FailingLaunchTree:
    """A ProcessTree whose launch fails the way a strategy reports a refused start."""

    def __init__(self, error: NativeCallError) -> None:
        self.error = error

    def launch(
        self, args: Sequence[str], *, cwd: str | None, env: Mapping[str, str] | None, with_stdin: bool
    ) -> subprocess.Popen[bytes]:
        raise self.error

    def wait(self, deadline: float | None) -> bool:
        return True

    def kill(self) -> None:
        return None

    def exit_code(self, args: Sequence[str]) -> int:
        return 0

    def close(self) -> None:
        return None


@pytest.mark.os_agnostic
def test_a_strategys_denied_launch_error_is_raised_as_is() -> None:
    """A denied helper start is a PermissionError too; _launch must not re-wrap it as "Failed to run"."""
    denied = native_error("Failed to start the wait_tree helper: denied", PermissionError(errno.EACCES, "denied"))
    assert isinstance(denied, NativeAccessDeniedError)
    tree: ProcessTree = _FailingLaunchTree(denied)
    with pytest.raises(NativeAccessDeniedError) as caught:
        _launch(tree, ["prog"], cwd=None, env=None, with_stdin=False)
    assert caught.value is denied
