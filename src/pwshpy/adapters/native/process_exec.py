"""native external-process runner - ``subprocess`` done right, as a typed record.

Calling an external ``.exe`` from PowerShell is a minefield: argument quoting with
spaces/special characters gets re-parsed (hence the ``--%`` stop-parsing hack),
stderr text can be misread as an error, and ``$LASTEXITCODE`` is not even set when
the native command runs in a pipeline.  :func:`run_process` sidesteps all of it: it
takes an **argv list** (no shell, no quoting), always captures a real ``exit_code``,
and returns ``stderr`` as plain data in a :class:`~pwshpy.domain.records.ProcessResult`.

Portable (stdlib ``subprocess``); works on every OS.  ``wait_tree=True`` waits for the
whole process tree (:mod:`~pwshpy.adapters.native.process_tree`).  ``max_output_bytes`` keeps
the first N bytes of each output stream; ``subprocess.run`` cannot cap, so a capped run drains
its pipes with the tree runner's :class:`~pwshpy.adapters.native.process_tree.PipeReader`.

Contents:
    * :func:`run_process` - run an external program and return a typed ProcessResult.
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 - this module's purpose is a controlled, shell-free process runner
import sys
import time
from collections.abc import Mapping, Sequence

from ...domain.errors import NativeCallError, OperationTimeoutError
from ...domain.records import ProcessResult
from .marshal import native_error
from .process_tree import ChildLaunch, PipeReader, run_process_tree, start_feeder

#: The variables no Windows program starts without: lacking SYSTEMROOT, Winsock fails to load
#: (WinError 10106) and Python stops at 'failed to get random numbers', before the first line runs.
#: Each module that starts a child keeps its own copy: the tree reaper runs stdlib-only under -I and
#: cannot import pwshpy, and bmk's envcheck follows only same-module helpers, so a shared helper
#: would read as untraceable at every call. tests/test_process_exec.py runs all three copies.
_WINDOWS_START_VARIABLES = ("SYSTEMROOT",)


def run_process(  # noqa: PLR0913 - mirrors the ProcessRunner port: independent, all-optional exec parameters
    argv: Sequence[str],
    *,
    cwd: str | None = None,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
    wait_tree: bool = False,
    max_output_bytes: int | None = None,
) -> ProcessResult:
    """Run an external program from an argv list and return a typed result.

    Args:
        argv: The program and its arguments as a list - passed verbatim, never
            through a shell, so there is no quoting/escaping to get wrong.
        cwd: Working directory for the child (defaults to the current directory).
        timeout: Optional seconds before the child is killed and the call raises.
        env: Optional full environment mapping for the child (replaces, not merges); on
            Windows the caller's ``SYSTEMROOT`` is added when the mapping has none, since no
            program starts without it.
        input_text: Optional text piped to the child's stdin.
        wait_tree: When ``True``, return only after the program AND every process it
            started have exited (like ``Start-Process -Wait``), and let ``timeout``
            cover that whole wait and kill the whole tree.  ``False`` (the default)
            waits for the started program only.  Coverage per OS is in
            :mod:`~pwshpy.adapters.native.process_tree`.
        max_output_bytes: The most bytes kept of each of stdout and stderr; the rest is read
            and discarded, so the child never blocks on a full pipe. None (the default) keeps
            everything.

    Returns:
        A :class:`~pwshpy.domain.records.ProcessResult` with argv, exit_code,
        captured stdout/stderr (UTF-8 text), wall-clock ``duration_s``, and ``truncated``
        (whether either stream was cut at ``max_output_bytes``).

    Raises:
        OperationTimeoutError: If ``timeout`` elapses (the child - with ``wait_tree``
            its whole process tree - is killed; a
            :class:`~pwshpy.domain.errors.NativeCallError` subclass).
        NativeCallError: If the executable is not found or cannot be started.

    Example:
        >>> import sys
        >>> run_process([sys.executable, "-c", "print('hi')"]).stdout.strip()
        'hi'
    """
    args = list(argv)
    if not args:
        raise NativeCallError("run_process requires a non-empty argv list.")
    launch = ChildLaunch(args=args, cwd=cwd, env=env, input_text=input_text)
    if wait_tree:
        return run_process_tree(launch, timeout=timeout, max_output_bytes=max_output_bytes)
    started = time.perf_counter()
    if max_output_bytes is not None:
        # subprocess.run cannot cap its capture, so a capped run drains the pipes itself.
        popen = _start(launch)
        start_feeder(popen.stdin, input_text)
        return _collect_capped(popen, args, timeout=timeout, limit=max_output_bytes, started=started)
    try:
        completed = subprocess.run(  # noqa: S603  # nosec B603 - argv list, shell=False by construction
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            env=child_environment(env),
            input=input_text,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise native_error(f"Executable not found: {args[0]!r} ({exc})", exc) from exc
    except OSError as exc:
        raise native_error(f"Failed to run {args[0]!r}: {exc}", exc) from exc
    except subprocess.TimeoutExpired as exc:
        # exc.timeout is the value subprocess enforced, so the attribute cannot drift from the message.
        raise _timeout_error(args, float(exc.timeout)) from exc
    duration = time.perf_counter() - started
    return ProcessResult(
        argv=args,
        exit_code=completed.returncode,
        stdout=completed.stdout or "",
        stderr=completed.stderr or "",
        duration_s=duration,
    )


def _timeout_error(args: list[str], timeout: float) -> OperationTimeoutError:
    """The timeout error both paths raise, in the words the ``subprocess.run`` path has always used."""
    return OperationTimeoutError(f"Command {args!r} exceeded its {timeout}s timeout and was killed.", timeout=timeout)


def _start(launch: ChildLaunch) -> subprocess.Popen[bytes]:
    """Start ``launch`` on fresh output pipes, mapping a failed start as the ``subprocess.run`` path does.

    stdin is a pipe only when there is input, as ``subprocess.run(input=None)`` leaves it inherited.
    """
    args = list(launch.args)
    try:
        return subprocess.Popen(  # noqa: S603  # nosec B603 - argv list, shell=False by construction
            args,
            stdin=subprocess.PIPE if launch.input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=launch.cwd,
            env=child_environment(launch.env),
        )
    except FileNotFoundError as exc:
        raise native_error(f"Executable not found: {args[0]!r} ({exc})", exc) from exc
    except OSError as exc:
        raise native_error(f"Failed to run {args[0]!r}: {exc}", exc) from exc


def child_environment(env: Mapping[str, str] | None) -> dict[str, str] | None:
    """``env`` as the child's whole environment, plus the caller's SYSTEMROOT on Windows when it has none.

    None stays None: the child inherits the caller's environment.

    Example:
        >>> child_environment(None) is None
        True
        >>> sys.platform == "win32" or child_environment({"A": "1"}) == {"A": "1"}
        True
    """
    if env is None:
        return None
    given = dict(env)
    carried = {name: os.environ[name] for name in _WINDOWS_START_VARIABLES if _lacks_on_windows(given, name)}
    return {**carried, **given}


def _lacks_on_windows(env: Mapping[str, str], name: str) -> bool:
    """Whether a Windows child would start without ``name`` though the caller has it (names compare case-blind)."""
    return sys.platform == "win32" and name in os.environ and all(key.upper() != name for key in env)


def _remaining(deadline: float | None) -> float | None:
    """Seconds left until ``deadline`` (monotonic), never negative; None for no deadline."""
    return None if deadline is None else max(deadline - time.monotonic(), 0.0)


def _settled(popen: subprocess.Popen[bytes], readers: tuple[PipeReader, PipeReader], deadline: float | None) -> bool:
    """Whether both pipes reached EOF and the child exited by ``deadline``.

    The pipes first, as ``communicate`` reads them: a grandchild still holding one keeps the
    run open after the child itself has exited, until the deadline.
    """
    if not all(reader.finish(deadline) for reader in readers):
        return False
    try:
        popen.wait(_remaining(deadline))
    except subprocess.TimeoutExpired:
        return False
    return True


def _collect_capped(
    popen: subprocess.Popen[bytes], args: list[str], *, timeout: float | None, limit: int, started: float
) -> ProcessResult:
    """Collect a started child's result with each output stream kept to its first ``limit`` bytes.

    Mirrors ``subprocess.run(capture_output=True, timeout=...)`` after its Popen: ``timeout``
    covers reading the pipes to EOF and the child's exit, and on expiry the child (not its
    descendants, as there) is killed and reaped before the timeout error is raised.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    stdout = PipeReader(popen.stdout, limit=limit)
    stderr = PipeReader(popen.stderr, limit=limit)
    if not _settled(popen, (stdout, stderr), deadline):
        popen.kill()
        popen.wait()
        raise _timeout_error(args, float(timeout) if timeout is not None else 0.0)
    return ProcessResult(
        argv=args,
        exit_code=popen.wait(),
        stdout=stdout.text(None),
        stderr=stderr.text(None),
        duration_s=time.perf_counter() - started,
        truncated=stdout.truncated or stderr.truncated,
    )


__all__ = ["run_process"]
