"""The one lazy import of pywin32's COM client (Windows-only), with its cache index kept usable.

Importing ``win32com.client`` unpickles an index file, ``dicts.dat`` in pywin32's ``gen_py`` folder
(under ``%TEMP%`` unless the installation has one of its own). pywin32 rebuilds the file when it is
missing, but a damaged one makes the import raise whatever unpickling raises (``EOFError`` for an
empty file), so every COM call of the account fails until somebody deletes it. pywin32 writes the
file in place, so a process killed at that moment can leave it cut short.

The file only caches what pywin32 can rebuild from the modules beside it, so it is removed and the
import tried once more. A second failure is a typed error that names the file.

Contents:
    * :func:`load_com_client` - import ``win32com.client``, or raise a typed pwshpy error.
"""

from __future__ import annotations

import contextlib
import importlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...domain.errors import PlatformUnsupportedError
from .marshal import native_error

_CLIENT = "win32com.client"
_INDEX_NAME = "dicts.dat"


def load_com_client(*, unavailable: str, load: Callable[[str], object] | None = None) -> Any:
    """Import pywin32's ``win32com.client``, removing a damaged cache index once.

    Args:
        unavailable: The message of the error raised when pywin32 is not installed.
        load: Module loader for the pywin32 modules; ``None`` is :func:`importlib.import_module`.

    Returns:
        The ``win32com.client`` module.

    Raises:
        PlatformUnsupportedError: pywin32 is not installed.
        NativeCallError: The import failed for another reason; the message names the index file.

    Example:
        >>> load_com_client(unavailable="needs pywin32", load={"win32com.client": "the client"}.__getitem__)
        'the client'
    """
    loader = load if load is not None else importlib.import_module
    try:
        return _import_client(loader)
    except ImportError as exc:
        raise PlatformUnsupportedError(unavailable) from exc
    except Exception as exc:
        index = _index_path(loader)
        raise native_error(f"pywin32 cannot use its COM cache index {index}: {exc or type(exc).__name__}", exc) from exc


def _import_client(load: Callable[[str], object]) -> object:
    """Import the client; when unpickling its index fails, remove the index and import once more."""
    try:
        return load(_CLIENT)
    except (ImportError, OSError):
        # No pywin32, or an index that cannot be written: removing the file helps neither.
        raise
    except Exception:
        # Unpickling damaged bytes raises almost any type, so no narrower list would be complete.
        # A refused removal is not the end: the program holding the file may have just finished it.
        with contextlib.suppress(OSError):
            _index_path(load).unlink(missing_ok=True)
        return load(_CLIENT)


def _index_path(load: Callable[[str], object]) -> Path:
    package: Any = load("win32com")
    return Path(package.__gen_path__) / _INDEX_NAME


__all__ = ["load_com_client"]
