"""``exec(wait_tree=True)``: run a program and wait until every process it started has exited.

PowerShell's ``Start-Process -Wait`` waits for the whole process tree; ``subprocess.run``
waits for the started program only, so an installer that hands its work to a child
(``setup.exe`` -> ``SetupHost``) reads as finished while the work still runs.  This module
is the tree-waiting runner behind :func:`~pwshpy.adapters.native.process_exec.run_process`
with ``wait_tree=True``.  The OS mechanism is a :class:`ProcessTree` strategy:

* Windows - :class:`~.process_tree_windows.WindowsJobTree`: a job object; covers every
  descendant except one that explicitly breaks away from the job.
* Linux - :class:`~.process_tree_posix.PosixReaperTree` with a child-subreaper helper;
  covers every descendant, double-forked ``setsid`` daemons included.
* macOS (other POSIX) - the same helper waiting for the program's process group; covers
  descendants that stay in the group, NOT one that calls ``setsid``/daemonizes.

Work handed to a service manager (systemd, launchd, the Windows service control manager,
Task Scheduler, an out-of-process COM server) never was a descendant, so no strategy waits
for it.

Output: stdout/stderr are captured exactly as on the default path (UTF-8, invalid bytes
replaced, universal newlines), including whatever descendants write to the inherited
pipes until the tree is gone.  A process outside the tree (the gaps above) can still hold
the pipes open; after the tree has exited the readers get :data:`_DRAIN_GRACE_SECONDS`
to finish, then the result is returned with the output read so far and the readers are
abandoned (daemon threads that end when that process closes the pipes). With
``max_output_bytes`` each stream keeps its first N bytes and the rest is read and discarded,
so the tree never blocks on a full pipe.

Contents:
    * :class:`ProcessTree` - the per-OS strategy protocol.
    * :class:`ChildLaunch` - what to start: argv, working directory, environment, stdin text.
    * :func:`run_process_tree` - the tree-waiting runner.
    * :func:`decode_output`, :func:`encode_input` - the text conversions ``subprocess`` uses.
    * :class:`PipeReader` / :func:`start_feeder` - drain one output pipe (optionally capped) and
      feed stdin on daemon threads; shared with the capped path of
      :func:`~pwshpy.adapters.native.process_exec.run_process`.
"""

from __future__ import annotations

import codecs
import os
import subprocess  # nosec B404 - the strategies start argv lists, shell=False by construction
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import IO, Protocol

from ...domain.errors import NativeCallError, OperationTimeoutError
from ...domain.records import ProcessResult
from .marshal import native_error

# How long the output readers may take after the tree has exited.  With nothing outside
# the tree holding the pipes, EOF arrives as soon as the pipes are drained; the grace only
# bounds the wait when a process that escaped the tree still holds them.
_DRAIN_GRACE_SECONDS = 2.0
_READ_CHUNK = 65536


@dataclass(frozen=True, kw_only=True)
class ChildLaunch:
    """What to start and how: the argv list, its working directory, environment and stdin text.

    One value for the four settings that only describe the child, so the runners that take them
    (this module's tree runner and the capped path of ``run_process``) keep short signatures.
    Keyword-only because ``cwd`` and ``input_text`` are both ``str | None``: a positional swap
    would type-check and start the program in its stdin text.

    Example:
        >>> ChildLaunch(args=["prog"]).input_text is None
        True
    """

    args: Sequence[str]
    cwd: str | None = None
    env: Mapping[str, str] | None = None
    input_text: str | None = None


class ProcessTree(Protocol):
    """One OS mechanism for "start a program, then wait for everything it started"."""

    def launch(
        self, args: Sequence[str], *, cwd: str | None, env: Mapping[str, str] | None, with_stdin: bool
    ) -> subprocess.Popen[bytes]:
        """Start the program on fresh stdout/stderr pipes (and a stdin pipe if asked)."""
        ...

    def wait(self, deadline: float | None) -> bool:
        """Block until the whole tree has exited; ``False`` if ``deadline`` (monotonic) passed."""
        ...

    def kill(self) -> None:
        """Kill every process still in the tree."""
        ...

    def exit_code(self, args: Sequence[str]) -> int:
        """Return the started program's exit code once the tree is gone."""
        ...

    def close(self) -> None:
        """Release the strategy's OS resources."""
        ...


def decode_output(data: bytes, *, cut: bool = False) -> str:
    """Decode captured output the way ``subprocess`` text mode does (UTF-8, universal newlines).

    ``cut`` says the bytes were cut at a size cap rather than ending where the program stopped
    writing: a UTF-8 sequence the cut split is then left out, not decoded as U+FFFD, since the
    program wrote a whole character there.

    Example:
        >>> decode_output(b"a\\r\\nb\\rc\\xff")
        'a\\nb\\nc\\ufffd'
        >>> decode_output("\u00e9".encode() + b"\\xc3", cut=True) == "\u00e9"
        True
    """
    # The incremental decoder is needed only to hold back a cut character; whole output takes the
    # plain decode, which costs a third as much on the short output most programs write.
    if cut:
        text = codecs.getincrementaldecoder("utf-8")(errors="replace").decode(data, final=False)
    else:
        text = data.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def encode_input(text: str) -> bytes:
    """Encode stdin text the way ``subprocess`` text mode does (``\\n`` becomes ``os.linesep``).

    Example:
        >>> encode_input("x") == b"x"
        True
    """
    return text.replace("\n", os.linesep).encode("utf-8", errors="replace")


class PipeReader:
    """Read one pipe to EOF on a daemon thread, keeping every chunk read so far (or the first ``limit`` bytes).

    With a ``limit`` the reader keeps reading after it is reached and discards the rest: a reader
    that stopped would leave the program blocked on a full pipe until its timeout, or forever.

    Args:
        stream: The pipe to read; None reads nothing.
        limit: The most bytes kept; None keeps everything.

    Example:
        >>> import io
        >>> reader = PipeReader(io.BytesIO(b"abcdef"), limit=4)
        >>> reader.text(None), reader.truncated
        ('abcd', True)
    """

    def __init__(self, stream: IO[bytes] | None, *, limit: int | None = None) -> None:
        self._chunks: list[bytes] = []
        self._limit = limit
        self._kept = 0
        self._truncated = False
        self._thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        self._thread.start()

    @property
    def truncated(self) -> bool:
        """Whether bytes past ``limit`` arrived and were discarded."""
        return self._truncated

    def _pump(self, stream: IO[bytes] | None) -> None:
        if stream is None:
            return
        read = getattr(stream, "read1", stream.read)
        try:
            while chunk := read(_READ_CHUNK):
                self._keep(chunk)
            stream.close()
        except (OSError, ValueError):
            return  # the pipe broke or was closed under us; keep what was read

    def _keep(self, chunk: bytes) -> None:
        if self._limit is None:
            self._chunks.append(chunk)
            return
        room = self._limit - self._kept
        if len(chunk) > room:
            self._truncated = True
            chunk = chunk[:room]
        if chunk:
            self._chunks.append(chunk)
            self._kept += len(chunk)

    def finish(self, deadline: float | None) -> bool:
        """Wait for EOF until ``deadline`` (monotonic; None waits as long as it takes); True once reached."""
        self._thread.join(None if deadline is None else max(deadline - time.monotonic(), 0.0))
        return not self._thread.is_alive()

    def text(self, drain_deadline: float | None) -> str:
        """Return the output read so far, after letting the reader reach EOF until ``drain_deadline``."""
        self.finish(drain_deadline)
        # A snapshot, not a needless copy: after a timed-out join the pump thread may still be
        # appending, and joining the live list would race it.
        return decode_output(b"".join(list(self._chunks)), cut=self._truncated)


def _feed(stream: IO[bytes] | None, data: bytes) -> None:
    if stream is None:
        return
    try:
        stream.write(data)
        stream.close()
    except OSError:
        pass  # the program exited or closed stdin without reading it all, as subprocess tolerates


def start_feeder(stream: IO[bytes] | None, input_text: str | None) -> None:
    """Write ``input_text`` (if any) to the program's stdin on a daemon thread, then close it.

    A thread, so a program that writes before it reads cannot deadlock against a blocked write.
    """
    if input_text is None:
        return
    threading.Thread(target=_feed, args=(stream, encode_input(input_text)), daemon=True).start()


def _new_tree() -> ProcessTree:
    if sys.platform == "win32":
        from .process_tree_windows import WindowsJobTree  # pywin32 exists only on Windows

        return WindowsJobTree()
    from .process_tree_posix import PosixReaperTree  # keeps the two OS halves apart

    return PosixReaperTree()


def _launch(
    tree: ProcessTree, args: Sequence[str], *, cwd: str | None, env: Mapping[str, str] | None, with_stdin: bool
) -> subprocess.Popen[bytes]:
    try:
        return tree.launch(args, cwd=cwd, env=env, with_stdin=with_stdin)
    except NativeCallError:
        # The strategy's own typed failure (the POSIX helper, a Windows job call) already says what
        # failed; a denied one is a PermissionError too and would otherwise be re-wrapped below.
        raise
    except FileNotFoundError as exc:
        raise native_error(f"Executable not found: {args[0]!r} ({exc})", exc) from exc
    except OSError as exc:
        raise native_error(f"Failed to run {args[0]!r}: {exc}", exc) from exc


def run_process_tree(
    launch: ChildLaunch, *, timeout: float | None = None, max_output_bytes: int | None = None
) -> ProcessResult:
    """Run ``launch.args`` and return once it AND every process it started have exited.

    Args:
        launch: The program to start: a non-empty argv list passed verbatim (no shell), its
            working directory, its full environment (replaces, not merges; on Windows the caller's
            ``SYSTEMROOT`` is added when it has none) and its stdin text.
        timeout: Seconds for the whole wait, tree included; on expiry the tree is killed.
        max_output_bytes: The most bytes kept of each of stdout and stderr (the rest is read
            and discarded); None keeps everything.

    Returns:
        The program's :class:`~pwshpy.domain.records.ProcessResult`; ``duration_s`` covers
        the whole tree, ``truncated`` says whether either stream was cut.

    Raises:
        OperationTimeoutError: ``timeout`` elapsed; every process in the tree was killed.
        NativeCallError: The program could not be started, or the OS mechanism failed.

    Example:
        >>> import sys
        >>> run_process_tree(ChildLaunch(args=[sys.executable, "-c", "print('hi')"])).stdout.strip()
        'hi'
    """
    started = time.perf_counter()
    deadline = None if timeout is None else time.monotonic() + timeout
    args = launch.args
    tree = _new_tree()
    try:
        popen = _launch(tree, args, cwd=launch.cwd, env=launch.env, with_stdin=launch.input_text is not None)
        start_feeder(popen.stdin, launch.input_text)
        stdout = PipeReader(popen.stdout, limit=max_output_bytes)
        stderr = PipeReader(popen.stderr, limit=max_output_bytes)
        if not tree.wait(deadline):
            tree.kill()
            raise OperationTimeoutError(
                f"Command {list(args)!r} exceeded its {timeout}s timeout; its process tree was killed.",
                timeout=float(timeout if timeout is not None else 0.0),
            )
        exit_code = tree.exit_code(args)
        drain_deadline = time.monotonic() + _DRAIN_GRACE_SECONDS
        return ProcessResult(
            argv=list(args),
            exit_code=exit_code,
            stdout=stdout.text(drain_deadline),
            stderr=stderr.text(drain_deadline),
            duration_s=time.perf_counter() - started,
            truncated=stdout.truncated or stderr.truncated,
        )
    finally:
        tree.close()


__all__ = [
    "ChildLaunch",
    "PipeReader",
    "ProcessTree",
    "decode_output",
    "encode_input",
    "run_process_tree",
    "start_feeder",
]
