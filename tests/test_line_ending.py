"""The ``LineEnding`` enum of write_text / write_text_stream, proven on real files under tmp_path.

``newline`` used to be a bare ``str`` the adapter spliced in verbatim, so ``""`` silently glued
every line together and ``"XYZ"`` wrote ``XYZ`` as a line end. It is now one of three members,
taken as the member or its value string, and anything else is refused before a file is opened.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from click.testing import CliRunner

import pwshpy
from pwshpy.adapters.cli.root import cli
from pwshpy.composition import AppServices, build_ps
from pwshpy.domain.enums import LineEnding
from pwshpy.domain.errors import ConfigurationError

_VERBS = ["write_text", "write_text_stream"]


def _write(verb: str, path: Path, text: str, **kwargs: Any) -> Path:
    """Write ``text`` through ``ps.<verb>``; the stream verb gets it as two chunks."""
    ps = build_ps()
    if verb == "write_text":
        return ps.write_text(path, text, **kwargs)
    middle = len(text) // 2
    return ps.write_text_stream(path, [text[:middle], text[middle:]], **kwargs)


@pytest.mark.os_agnostic
def test_the_members_are_the_three_line_terminators() -> None:
    """LF, CRLF and CR carry the bytes they stand for, and a value string names its member."""
    assert [(member.name, member.value) for member in LineEnding] == [("LF", "\n"), ("CRLF", "\r\n"), ("CR", "\r")]
    assert LineEnding("\r\n") is LineEnding.CRLF


@pytest.mark.os_agnostic
def test_line_ending_is_exported_from_the_package() -> None:
    """The enum is public API: importable from pwshpy and listed in its __all__."""
    assert pwshpy.LineEnding is LineEnding
    assert "LineEnding" in pwshpy.__all__


@pytest.mark.os_agnostic
@pytest.mark.parametrize("verb", _VERBS)
@pytest.mark.parametrize(
    ("newline", "expected"),
    [
        (LineEnding.LF, b"a\nb\nc\n"),
        (LineEnding.CRLF, b"a\r\nb\r\nc\r\n"),
        (LineEnding.CR, b"a\rb\rc\r"),
        ("\n", b"a\nb\nc\n"),
        ("\r\n", b"a\r\nb\r\nc\r\n"),
        ("\r", b"a\rb\rc\r"),
    ],
)
def test_every_member_and_its_value_string_write_their_line_end(
    tmp_path: Path, verb: str, newline: LineEnding | str, expected: bytes
) -> None:
    """Each member, and the plain string it stands for, turns every CRLF, CR and LF into itself."""
    target = tmp_path / "out.txt"
    _write(verb, target, "a\r\nb\rc\n", newline=newline)
    assert target.read_bytes() == expected


@pytest.mark.os_agnostic
@pytest.mark.parametrize("verb", _VERBS)
def test_the_default_line_end_is_lf(tmp_path: Path, verb: str) -> None:
    """Without newline the file gets LF, as before the enum existed."""
    target = tmp_path / "out.txt"
    _write(verb, target, "a\r\nb\n")
    assert target.read_bytes() == b"a\nb\n"


@pytest.mark.os_agnostic
@pytest.mark.parametrize("verb", _VERBS)
@pytest.mark.parametrize("newline", ["", "XYZ", "\n\n", " ", 10])
def test_a_newline_that_is_no_line_terminator_is_refused_and_nothing_is_written(
    tmp_path: Path, verb: str, newline: object
) -> None:
    """Anything but a member or its value is a ConfigurationError, raised before the file exists."""
    target = tmp_path / "out.txt"
    with pytest.raises(ConfigurationError, match="newline must be one of"):
        _write(verb, target, "a\nb\n", newline=cast(Any, newline))
    assert not target.exists()


@pytest.mark.os_agnostic
def test_the_cli_crlf_flag_writes_crlf(
    cli_runner: CliRunner, production_factory: Callable[[], AppServices], tmp_path: Path
) -> None:
    """write_text --crlf reaches the stream writer as CRLF; without it the file gets LF."""
    crlf, lf = tmp_path / "crlf.txt", tmp_path / "lf.txt"
    for target, extra in ((crlf, ["--crlf"]), (lf, [])):
        result = cli_runner.invoke(cli, ["write_text", str(target), *extra], input="a\nb\n", obj=production_factory)
        assert result.exit_code == 0, result.output
    assert (crlf.read_bytes(), lf.read_bytes()) == (b"a\r\nb\r\n", b"a\nb\n")
