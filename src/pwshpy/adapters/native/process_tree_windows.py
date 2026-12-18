"""Windows side of ``exec(wait_tree=True)``: a Win32 job object around the started program.

Every process a job member creates joins the job too, ``DETACHED_PROCESS`` and
``CREATE_NEW_PROCESS_GROUP`` children included, so "the tree is gone" is exactly
"the job has no active process" (``JobObjectBasicAccountingInformation.ActiveProcesses == 0``).
That is the documented mechanism behind PowerShell's ``Start-Process -Wait``.

The race this module closes: the program must be in the job BEFORE it can start anything,
or a fast child escapes.  ``subprocess`` has no "assign to a job" hook, so the program is
created with ``CREATE_SUSPENDED`` (``subprocess`` passes ``creationflags`` straight to
``CreateProcess``), assigned to the job, and only then resumed.  ``subprocess`` closes the
primary-thread handle ``CreateProcess`` returned, so the suspended thread is found by id
(psutil) and resumed through a fresh ``OpenThread`` handle.  Nested jobs are allowed since
Windows 8, so a caller that already runs inside a job (a CI runner, an SSH session) is fine.

Killing the tree cannot rely on that count: ``TerminateJobObject`` drops ``ActiveProcesses``
and the job's process-id list to zero as soon as it returns, while each member is still being
torn down (milliseconds, on a loaded host hundreds of them), and a member caught inside a call
(a write, a ``CreateProcess``) finishes that call first.  So :meth:`WindowsJobTree.kill` takes
the members from the job BEFORE each termination and waits for them by process handle.

Job limits:

* ``KILL_ON_JOB_CLOSE`` - closing the job handle kills whatever is still in it, so an aborted
  wait (an exception, Ctrl-C in the caller) leaves nothing running.
* ``BREAKAWAY_OK`` - a program that explicitly asks for ``CREATE_BREAKAWAY_FROM_JOB`` still
  gets it; without the flag its ``CreateProcess`` would fail and the program would break.
  Such a process is outside the tree and is not waited for (the documented gap).

``pywin32`` and ``psutil`` are imported lazily, so the module imports on every OS.

Contents:
    * :class:`WindowsJobTree` - the Windows :class:`~.process_tree.ProcessTree` strategy.
"""

from __future__ import annotations

import importlib
import subprocess  # nosec B404 - starts the caller's argv list, shell=False by construction
import time
from collections.abc import Mapping, Sequence
from typing import Any

from ...domain.errors import NativeCallError, PlatformUnsupportedError
from .child_env import child_environment
from .marshal import native_error

_CREATE_SUSPENDED = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_INVALID_PARAMETER = 87  # what OpenProcess answers for a process id that no longer exists
_WAIT_TIMEOUT = 0x00000102
_MAXIMUM_WAIT_OBJECTS = 64  # WaitForMultipleObjects takes at most this many handles per call
_POLL_SECONDS = 0.05
# How long kill() waits for the terminated members to exit. Termination of a whole job normally
# completes in milliseconds; the bound only catches a member stuck in a kernel call.
_KILL_GRACE_SECONDS = 10.0
_INHERIT_HANDLE = False  # the bInheritHandle argument; pywin32 takes it positionally only
_WAIT_ALL = True  # the bWaitAll argument: return once every handle is signalled, not the first
_TERMINATED_EXIT_CODE = 1


def _load(name: str) -> Any:
    try:
        return importlib.import_module(name)
    except ImportError as exc:  # pragma: no cover - only on a portable (non-Windows) install
        raise PlatformUnsupportedError(f"wait_tree on Windows requires {name} (pywin32/psutil).") from exc


def _native(what: str, call: Any, *args: Any) -> Any:
    """Run one fallible native call, mapping any failure into :class:`NativeCallError`."""
    try:
        return call(*args)
    except Exception as exc:
        raise native_error(f"wait_tree: {what} failed: {exc}", exc) from exc


def _create_job(win32job: Any) -> Any:
    job = _native("CreateJobObject", win32job.CreateJobObject, None, "")
    try:
        info = _native(
            "QueryInformationJobObject",
            win32job.QueryInformationJobObject,
            job,
            win32job.JobObjectExtendedLimitInformation,
        )
        info["BasicLimitInformation"]["LimitFlags"] |= (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        _native(
            "SetInformationJobObject",
            win32job.SetInformationJobObject,
            job,
            win32job.JobObjectExtendedLimitInformation,
            info,
        )
    except NativeCallError:
        job.Close()
        raise
    return job


class WindowsJobTree:
    """Run one program inside a fresh job object and wait until the job is empty (Windows).

    Example:
        >>> callable(WindowsJobTree.launch)
        True
    """

    def __init__(self) -> None:
        self._win32job = _load("win32job")
        self._win32api = _load("win32api")
        self._win32event = _load("win32event")
        self._job: Any = _create_job(self._win32job)
        self._popen: subprocess.Popen[bytes] | None = None

    def launch(
        self, args: Sequence[str], *, cwd: str | None, env: Mapping[str, str] | None, with_stdin: bool
    ) -> subprocess.Popen[bytes]:
        """Create the program suspended, put it in the job, then let it run."""
        popen = subprocess.Popen(  # noqa: S603  # nosec B603 - argv list, shell=False by construction
            list(args),
            cwd=cwd,
            env=child_environment(env),
            stdin=subprocess.PIPE if with_stdin else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_CREATE_SUSPENDED,
        )
        self._popen = popen
        try:
            self._assign(popen.pid)
            self._resume(popen.pid)
        except NativeCallError:
            popen.kill()  # never leave a suspended or half-assigned process behind
            popen.wait()
            raise
        return popen

    def _assign(self, pid: int) -> None:
        access = _PROCESS_SET_QUOTA | _PROCESS_TERMINATE
        handle = _native("OpenProcess", self._win32api.OpenProcess, access, _INHERIT_HANDLE, pid)
        try:
            _native("AssignProcessToJobObject", self._win32job.AssignProcessToJobObject, self._job, handle)
        finally:
            handle.Close()

    def _resume(self, pid: int) -> None:
        psutil = _load("psutil")
        win32process = _load("win32process")
        threads = _native("thread enumeration", lambda: psutil.Process(pid).threads())
        if not threads:
            # Created suspended, the program runs only once its thread is resumed: with none found it
            # would never run and the job would never empty, so wait() would block for ever. launch()
            # kills and reaps the process on this error.
            raise NativeCallError(f"wait_tree: no thread of the suspended process {pid} was found to resume")
        for thread in threads:
            handle = _native(
                "OpenThread", self._win32api.OpenThread, _THREAD_SUSPEND_RESUME, _INHERIT_HANDLE, thread.id
            )
            try:
                _native("ResumeThread", win32process.ResumeThread, handle)
            finally:
                handle.Close()

    def _active_processes(self) -> int:
        info = _native(
            "QueryInformationJobObject",
            self._win32job.QueryInformationJobObject,
            self._job,
            self._win32job.JobObjectBasicAccountingInformation,
        )
        return int(info["ActiveProcesses"])

    def wait(self, deadline: float | None) -> bool:
        """Poll until the job has no active process; ``False`` if ``deadline`` passed first."""
        while self._active_processes() > 0:
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_SECONDS)
        return True

    def kill(self) -> None:
        """Terminate every process in the job, return once each one has exited, then reap the program.

        Raises:
            NativeCallError: A member still ran ``_KILL_GRACE_SECONDS`` after
                ``TerminateJobObject``, so the tree cannot be reported as killed; or a member could
                not be opened to wait for it.
        """
        end = time.monotonic() + _KILL_GRACE_SECONDS
        # The members are taken before each termination because the job lists none afterwards,
        # though they still run for a while (see the module docstring). Rounds, not one pass: a
        # member terminated inside CreateProcess can add its child to the job before it exits, and
        # that child, born after the termination, would run on; the next round lists, terminates
        # and waits for it. The rounds end with a list that names no member.
        while True:
            members = self._open_members()
            try:
                _native("TerminateJobObject", self._win32job.TerminateJobObject, self._job, _TERMINATED_EXIT_CODE)
                if not members:
                    break
                still_running = self._await_exit(members, end)
            finally:
                for handle in members:
                    handle.Close()
            if still_running:
                raise NativeCallError(
                    f"wait_tree: {still_running} process(es) of the job still running "
                    f"{_KILL_GRACE_SECONDS:g}s after TerminateJobObject."
                )
        if self._popen is not None:
            self._popen.wait()

    def _open_members(self) -> list[Any]:
        """Return a waitable handle to every process the job lists now (the program's tree)."""
        pids = _native(
            "QueryInformationJobObject",
            self._win32job.QueryInformationJobObject,
            self._job,
            self._win32job.JobObjectBasicProcessIdList,
        )
        handles: list[Any] = []
        try:
            for pid in pids:
                handle = self._open_member(int(pid))
                if handle is not None:
                    handles.append(handle)
        except NativeCallError:
            for handle in handles:
                handle.Close()
            raise
        return handles

    def _open_member(self, pid: int) -> Any | None:
        """Return a waitable handle to job member ``pid``, or None when it is already gone."""
        access = _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION
        try:
            handle = self._win32api.OpenProcess(access, _INHERIT_HANDLE, pid)
        except Exception as exc:
            if getattr(exc, "winerror", None) == _ERROR_INVALID_PARAMETER:
                return None  # exited between the job's list and the open: nothing left to wait for
            raise native_error(f"wait_tree: OpenProcess of job member {pid} failed: {exc}", exc) from exc
        try:
            member = _native("IsProcessInJob", self._win32job.IsProcessInJob, handle, self._job)
        except NativeCallError:
            handle.Close()
            raise
        if member:
            return handle
        handle.Close()  # the member exited and its id was reused by an unrelated process
        return None

    def _await_exit(self, handles: Sequence[Any], end: float) -> int:
        """Wait until every process in ``handles`` has exited or ``end`` passed; return how many still run."""
        win32event = self._win32event
        for start in range(0, len(handles), _MAXIMUM_WAIT_OBJECTS):
            chunk = list(handles[start : start + _MAXIMUM_WAIT_OBJECTS])
            remaining_ms = max(int((end - time.monotonic()) * 1000), 0)
            result = _native(
                "WaitForMultipleObjects", win32event.WaitForMultipleObjects, chunk, _WAIT_ALL, remaining_ms
            )
            if result == _WAIT_TIMEOUT:
                return sum(1 for handle in handles if win32event.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT)
        return 0

    def exit_code(self, args: Sequence[str]) -> int:
        """Return the program's own exit code (the tree is already gone)."""
        if self._popen is None:
            raise NativeCallError(f"wait_tree: {args[0]!r} was never launched.")
        return self._popen.wait()

    def close(self) -> None:
        """Close the job handle; KILL_ON_JOB_CLOSE ends anything an aborted wait left behind."""
        self._job.Close()


__all__ = ["WindowsJobTree"]
