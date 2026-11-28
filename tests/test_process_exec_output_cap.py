"""``max_output_bytes`` on run_process / ps.exec, proven with real child processes.

Each test starts ``sys.executable -c ...`` children that print more than the cap, some far more
than a pipe buffer holds, so a reader that stopped reading at the cap would leave the child
blocked on a full pipe and the run would end in its timeout instead of its exit.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from pwshpy.adapters.cli.root import cli
from pwshpy.adapters.native.process_exec import run_process
from pwshpy.adapters.native.process_tree import ChildLaunch
from pwshpy.composition import AppServices, build_ps
from pwshpy.domain.errors import ConfigurationError, NativeCallError, OperationTimeoutError
from pwshpy.domain.records import ProcessResult

#: Far more than any OS pipe buffer (64 KiB on Linux, 4-16 KiB elsewhere), per stream.
_FLOOD_BYTES = 4 * 1024 * 1024
_WAIT_TREE = [False, True]


def _writer(out: int, err: int, *, code: int = 0) -> list[str]:
    """argv of a child that writes ``out`` bytes of ``a`` to stdout, ``err`` of ``b`` to stderr, exits ``code``."""
    script = (
        "import sys\n"
        f"sys.stdout.buffer.write(b'a' * {out}); sys.stdout.flush()\n"
        f"sys.stderr.buffer.write(b'b' * {err}); sys.stderr.flush()\n"
        f"sys.exit({code})\n"
    )
    return [sys.executable, "-c", script]


@pytest.mark.os_agnostic
@pytest.mark.parametrize("wait_tree", _WAIT_TREE)
def test_each_stream_keeps_its_first_max_output_bytes(wait_tree: bool) -> None:
    """stdout and stderr are each cut to the first N bytes; the exit code is the child's own."""
    result = run_process(_writer(100, 80, code=7), max_output_bytes=10, wait_tree=wait_tree, timeout=60)
    assert (result.stdout, result.stderr, result.exit_code, result.truncated) == ("a" * 10, "b" * 10, 7, True)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("wait_tree", _WAIT_TREE)
def test_a_flood_far_past_the_pipe_buffer_does_not_block_the_child(wait_tree: bool) -> None:
    """Megabytes on both pipes: the rest is read and discarded, so the child exits rather than timing out."""
    result = run_process(_writer(_FLOOD_BYTES, _FLOOD_BYTES), max_output_bytes=1000, wait_tree=wait_tree, timeout=60)
    assert result.exit_code == 0
    assert (len(result.stdout), len(result.stderr), result.truncated) == (1000, 1000, True)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("wait_tree", _WAIT_TREE)
def test_output_of_exactly_the_cap_is_not_truncated(wait_tree: bool) -> None:
    """A stream of N bytes under a cap of N is whole, and truncated stays False."""
    result = run_process(_writer(10, 10), max_output_bytes=10, wait_tree=wait_tree, timeout=60)
    assert (result.stdout, result.stderr, result.truncated) == ("a" * 10, "b" * 10, False)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("wait_tree", _WAIT_TREE)
def test_one_truncated_stream_marks_the_result(wait_tree: bool) -> None:
    """truncated is True when either stream was cut, here stderr only."""
    result = run_process(_writer(3, 30), max_output_bytes=10, wait_tree=wait_tree, timeout=60)
    assert (result.stdout, result.stderr, result.truncated) == ("aaa", "b" * 10, True)


@pytest.mark.os_agnostic
def test_a_cut_inside_a_utf8_character_drops_the_partial_character() -> None:
    """The cap counts bytes; a character split by it is left out, never decoded as U+FFFD."""
    argv = [sys.executable, "-c", "import sys; sys.stdout.buffer.write('\u00e9'.encode() * 10)"]
    result = run_process(argv, max_output_bytes=5, timeout=60)
    assert (result.stdout, result.truncated) == ("\u00e9\u00e9", True)


#: Text that exercises the decoding rules: CRLF and lone CR (universal newlines), a byte that is no
#: UTF-8, a non-ASCII character; plus stdin, an env variable and the working directory.
_PARITY_SCRIPT = (
    "import os, sys\n"
    "sys.stdout.buffer.write(b'x\\r\\ny\\rz\\xff ' + '\\u00fc'.encode())\n"
    "sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
    "sys.stdout.buffer.write(os.environ.get('PWSHPY_CAP_PROBE', 'MISSING').encode())\n"
    "sys.stdout.buffer.write(os.getcwd().encode())\n"
    "sys.stderr.write('warn')\n"
    "sys.exit(4)\n"
)


@pytest.mark.os_agnostic
def test_a_cap_never_reached_gives_exactly_the_uncapped_result(tmp_path: Path) -> None:
    """Under a cap the output never reaches, stdout, stderr, exit code, input, env and cwd match the uncapped run."""
    kwargs: dict[str, Any] = {
        "cwd": str(tmp_path),
        "env": {**os.environ, "PWSHPY_CAP_PROBE": "present"},
        "input_text": "in\nput",
        "timeout": 60,
    }
    plain = run_process([sys.executable, "-c", _PARITY_SCRIPT], **kwargs)
    capped = run_process([sys.executable, "-c", _PARITY_SCRIPT], max_output_bytes=1_000_000, **kwargs)
    assert (capped.stdout, capped.stderr, capped.exit_code) == (plain.stdout, plain.stderr, plain.exit_code)
    assert (plain.truncated, capped.truncated) == (False, False)
    assert "present" in capped.stdout and "in" in capped.stdout and plain.exit_code == 4


@pytest.mark.os_agnostic
@pytest.mark.parametrize("wait_tree", _WAIT_TREE)
def test_a_capped_run_that_outlives_its_timeout_raises_the_same_timeout(wait_tree: bool) -> None:
    """The timeout kills the child and raises OperationTimeoutError with its limit, as without the cap."""
    argv = [sys.executable, "-c", "import sys, time; sys.stdout.write('x' * 100); sys.stdout.flush(); time.sleep(30)"]
    with pytest.raises(OperationTimeoutError) as caught:
        run_process(argv, max_output_bytes=10, wait_tree=wait_tree, timeout=0.5)
    assert caught.value.timeout == 0.5
    assert "exceeded its 0.5s timeout" in str(caught.value)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("cap", [None, 10])
def test_a_pipe_held_open_past_the_timeout_times_out_with_and_without_the_cap(cap: int | None) -> None:
    """subprocess.run reads until EOF within the timeout; a grandchild holding stdout makes both paths time out."""
    script = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(4)'])\n"
        "print('parent done')\n"
    )
    with pytest.raises(OperationTimeoutError):
        run_process([sys.executable, "-c", script], max_output_bytes=cap, timeout=1.0)


@pytest.mark.os_agnostic
def test_a_capped_missing_executable_raises_native_call_error() -> None:
    """A program that cannot start fails the same typed way with a cap."""
    with pytest.raises(NativeCallError, match="Executable not found") as caught:
        run_process(["pwshpy-definitely-not-a-real-binary-xyz"], max_output_bytes=10)
    assert not isinstance(caught.value, OperationTimeoutError)


@pytest.mark.os_agnostic
def test_the_facade_threads_max_output_bytes() -> None:
    """ps.exec passes the cap down: the output is cut and the result says so."""
    result = build_ps().exec(_writer(50, 0), max_output_bytes=3, timeout=60)
    assert (result.stdout, result.truncated) == ("aaa", True)


@pytest.mark.os_agnostic
@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_the_facade_refuses_a_cap_below_one_byte(limit: Any) -> None:
    """A cap that is no whole number >= 1 is refused before the program starts.

    The program does not exist: a cap that slipped through would surface as NativeCallError.
    """
    with pytest.raises(ConfigurationError, match="max_output_bytes"):
        build_ps().exec(["pwshpy-definitely-not-a-real-binary-xyz"], max_output_bytes=limit)


@pytest.mark.os_agnostic
def test_an_uncapped_result_is_not_truncated_and_serializes_the_flag() -> None:
    """truncated defaults to False and travels in the record's JSON form."""
    record = ProcessResult(argv=["x"], exit_code=0)
    assert record.truncated is False
    assert record.to_dict()["truncated"] is False


@pytest.mark.os_agnostic
def test_the_cli_exec_cap_shows_in_its_json(
    cli_runner: CliRunner, production_factory: Callable[[], AppServices]
) -> None:
    """exec --max-output-bytes cuts the output, and --json carries truncated."""
    result = cli_runner.invoke(
        cli, ["exec", "--max-output-bytes", "4", "--json", "--", *_writer(40, 0)], obj=production_factory
    )
    assert result.exit_code == 0, result.output
    row = json.loads(next(line for line in result.stdout.splitlines() if line.strip().startswith("[")))
    assert (row[0]["stdout"], row[0]["truncated"]) == ("aaaa", True)


@pytest.mark.os_agnostic
def test_the_cli_refuses_a_max_output_bytes_below_one_as_a_usage_error(
    cli_runner: CliRunner, production_factory: Callable[[], AppServices]
) -> None:
    """--max-output-bytes 0 is a usage error (exit 2), like an out-of-range --timeout, and starts nothing."""
    result = cli_runner.invoke(
        cli,
        ["exec", "--max-output-bytes", "0", "--", "pwshpy-definitely-not-a-real-binary-xyz"],
        obj=production_factory,
    )
    assert result.exit_code == 2, result.output
    assert "--max-output-bytes" in result.output


@pytest.mark.os_agnostic
def test_a_child_launch_takes_its_settings_by_name_and_is_frozen() -> None:
    """cwd, env and input_text share types with neighbours, so they are named, and a launch never changes."""
    with pytest.raises(TypeError):
        ChildLaunch(["prog"], "/tmp")  # type: ignore[misc]  # pyright: ignore[reportCallIssue] - proves the refusal
    launch = ChildLaunch(args=["prog"], cwd="/tmp")
    with pytest.raises(dataclasses.FrozenInstanceError):
        launch.cwd = "/elsewhere"  # type: ignore[misc]  # pyright: ignore[reportAttributeAccessIssue] - proves the refusal
