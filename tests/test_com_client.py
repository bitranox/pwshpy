"""The one place pywin32's COM client is imported, and what a damaged cache index costs there."""

from __future__ import annotations

import ast
import os
import pickle
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from pwshpy.adapters.native.com_client import load_com_client
from pwshpy.domain.errors import NativeCallError, PlatformUnsupportedError

_SRC = Path(__file__).resolve().parents[1] / "src" / "pwshpy"
_UNAVAILABLE = "The CIM/WMI subsystem requires pywin32"

_WHOLE = pickle.dumps(1) + pickle.dumps({})
_DAMAGED = [
    pytest.param(b"", id="empty"),
    pytest.param(_WHOLE[:-3], id="cut short"),
    pytest.param(pickle.dumps(1), id="second record missing"),
    pytest.param(b"\x00" * 64, id="zeros"),
    pytest.param(b"not a pickle", id="text"),
]


class _Pywin32:
    """pywin32's import of ``win32com.client``: it unpickles the index, and rebuilds a MISSING one."""

    def __init__(self, folder: Path, *, rebuilt: bytes = _WHOLE) -> None:
        self.index = folder / "dicts.dat"
        self.client = object()
        self.imports = 0
        self._folder = folder
        self._rebuilt = rebuilt

    def load(self, name: str) -> object:
        if name == "win32com":
            return SimpleNamespace(__gen_path__=str(self._folder))
        assert name == "win32com.client"
        self.imports += 1
        if not self.index.exists():
            self.index.write_bytes(self._rebuilt)
        with self.index.open("rb") as raw:
            unpickler = pickle.Unpickler(raw)  # noqa: S301 - bytes this test wrote, read as pywin32 reads them
            unpickler.load()
            unpickler.load()
        return self.client


@pytest.mark.os_agnostic
@pytest.mark.parametrize("damage", _DAMAGED)
def test_a_damaged_index_is_removed_and_the_client_loads(tmp_path: Path, damage: bytes) -> None:
    pywin32 = _Pywin32(tmp_path)
    pywin32.index.write_bytes(damage)
    assert load_com_client(unavailable=_UNAVAILABLE, load=pywin32.load) is pywin32.client
    assert pywin32.index.read_bytes() == _WHOLE


@pytest.mark.os_agnostic
def test_an_index_that_reads_is_left_alone(tmp_path: Path) -> None:
    pywin32 = _Pywin32(tmp_path)
    index = pickle.dumps(1) + pickle.dumps({"a class": "a type library"})
    pywin32.index.write_bytes(index)
    assert load_com_client(unavailable=_UNAVAILABLE, load=pywin32.load) is pywin32.client
    assert (pywin32.imports, pywin32.index.read_bytes()) == (1, index)


@pytest.mark.os_agnostic
def test_an_index_damaged_again_is_a_typed_error_naming_the_file_after_one_retry(tmp_path: Path) -> None:
    pywin32 = _Pywin32(tmp_path, rebuilt=b"")
    pywin32.index.write_bytes(b"")
    with pytest.raises(NativeCallError) as info:
        load_com_client(unavailable=_UNAVAILABLE, load=pywin32.load)
    assert str(pywin32.index) in str(info.value)
    assert isinstance(info.value.__cause__, EOFError)
    assert pywin32.imports == 2


@pytest.mark.os_agnostic
def test_an_index_that_cannot_be_removed_is_a_typed_error_naming_the_file(tmp_path: Path) -> None:
    pywin32 = _Pywin32(tmp_path)

    class _Undeletable(_Pywin32):
        def load(self, name: str) -> object:
            if name == "win32com":
                return super().load(name)
            raise EOFError("Ran out of input")

    # A folder in the index's place: no unlink removes it, on any platform or as root.
    pywin32.index.mkdir()
    with pytest.raises(NativeCallError) as info:
        load_com_client(unavailable=_UNAVAILABLE, load=_Undeletable(tmp_path).load)
    assert str(pywin32.index) in str(info.value)
    assert pywin32.index.is_dir()


@pytest.mark.os_agnostic
def test_an_index_that_cannot_be_written_is_a_typed_error_and_nothing_is_removed(tmp_path: Path) -> None:
    (tmp_path / "dicts.dat").write_bytes(_WHOLE)

    def load(name: str) -> object:
        if name == "win32com":
            return SimpleNamespace(__gen_path__=str(tmp_path))
        raise PermissionError(13, "denied")

    with pytest.raises(NativeCallError) as info:
        load_com_client(unavailable=_UNAVAILABLE, load=load)
    assert isinstance(info.value, PermissionError)
    assert str(tmp_path / "dicts.dat") in str(info.value)
    assert (tmp_path / "dicts.dat").read_bytes() == _WHOLE


@pytest.mark.os_agnostic
@pytest.mark.parametrize("missing", ["win32com", "win32com.client"])
def test_without_pywin32_the_subsystem_is_unsupported(missing: str) -> None:
    def load(name: str) -> object:
        if name.startswith(missing):
            raise ModuleNotFoundError(f"No module named {name!r}")
        return SimpleNamespace(__gen_path__="unused")

    with pytest.raises(PlatformUnsupportedError, match="requires pywin32"):
        load_com_client(unavailable=_UNAVAILABLE, load=load)


@pytest.mark.os_agnostic
def test_no_other_module_imports_the_com_client() -> None:
    files = sorted(_SRC.rglob("*.py"))
    users = {
        path.name
        for path in files
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value == "win32com.client"
    }
    assert len(files) > 50
    assert users == {"com_client.py"}


_DAMAGE_THEN_ASK = """
import sys
from pathlib import Path
import win32com
index = Path(win32com.__gen_path__) / "dicts.dat"
if not index.is_relative_to(Path(sys.argv[1]).resolve()) and not index.is_relative_to(sys.argv[1]):
    sys.exit(f"the index is outside the test's folder: {index}")
index.parent.mkdir(parents=True, exist_ok=True)
index.write_bytes(bytes.fromhex(sys.argv[2]))
from pwshpy.adapters.native.cim import iter_cim
print(next(iter_cim("Win32_OperatingSystem")).class_name)
"""


@pytest.mark.os_windows
@pytest.mark.skipif(sys.platform != "win32", reason="WMI is Windows-only")
@pytest.mark.parametrize("damage", _DAMAGED)
def test_wmi_answers_over_a_damaged_index_with_the_real_pywin32(tmp_path: Path, damage: bytes) -> None:
    # A process and a TEMP of its own: the import runs once per process, and the index of the
    # account that runs the tests is shared with every other program it runs.
    run = subprocess.run(  # noqa: S603 - this interpreter, with a script and bytes of the test's own
        [sys.executable, "-c", _DAMAGE_THEN_ASK, str(tmp_path), damage.hex()],
        env={**os.environ, "TEMP": str(tmp_path), "TMP": str(tmp_path)},
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert (run.returncode, run.stdout.strip()) == (0, "Win32_OperatingSystem"), run.stderr
