"""native filesystem - typed file/directory operations over ``pathlib`` + ``shutil``.

Native, portable equivalents of the PowerShell filesystem provider cmdlets, returning
typed :class:`~pwshpy.domain.records.FileSystemItem` records instead of the
``PSCustomObject`` grab-bag ``Get-ChildItem`` yields.  Read (``get_child_item`` /
``get_item`` / ``get_content`` / ``test_path``) and mutate (``new_item`` / ``copy_item``
/ ``move_item`` / ``remove_item``); every fallible call maps to
:class:`~pwshpy.domain.errors.NativeCallError`: an ``OSError``, an unknown encoding
(``LookupError``) and text that is not valid in the encoding (``UnicodeDecodeError``).
A ``ValueError`` that is a usage error (a NUL in a path) stays a ``ValueError``.

Contents:
    * :class:`NativeFileSystem` - the filesystem operations (read + mutating).
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from ...domain.enums import FileItemType
from ...domain.errors import NativeAccessDeniedError, NativeCallError
from ...domain.records import FileSystemItem
from .marshal import native_error, skip_or_raise

logger = logging.getLogger(__name__)

#: The errors that mean "absent", copied from pathlib's own ignore set (``_IGNORED_ERRNOS`` /
#: ``_IGNORED_WINERRORS`` behind ``Path.exists()`` on 3.10-3.13): no such entry, a component that
#: is a file, a bad descriptor, a symlink loop; on Windows a drive not ready (21), an invalid name
#: such as a wildcard (123) and an unresolvable link (1921).  Anything else, a refusal above all,
#: is not an answer about existence.
_ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})
_ABSENT_WINERRORS = frozenset({21, 123, 1921})


def _is_absent(exc: OSError) -> bool:
    """Whether ``exc`` is one of pathlib's "the path does not exist" errors.

    ``winerror`` is read with getattr because only Windows' OSError carries it.

    Example:
        >>> _is_absent(FileNotFoundError(errno.ENOENT, "gone")), _is_absent(PermissionError(errno.EACCES, "no"))
        (True, False)
    """
    return exc.errno in _ABSENT_ERRNOS or getattr(exc, "winerror", None) in _ABSENT_WINERRORS


def _exists(target: Path) -> bool:
    """Whether ``target`` exists; a refusal raises, typed, on every Python.

    Not ``Path.exists()``: on 3.10-3.13 it lets a raw ``PermissionError`` out, and on 3.14 it
    answers False for every OSError, so a denied path would read as missing. Only pathlib's own
    not-found set (:data:`_ABSENT_ERRNOS`, :data:`_ABSENT_WINERRORS`) answers False here.
    """
    try:
        target.stat()
    except ValueError:
        return False  # a NUL in the path: Path.exists() answered False here, keep that answer
    except OSError as exc:
        if _is_absent(exc):
            return False
        raise native_error(f"cannot read {str(target)!r}: {exc}", exc) from exc
    return True


def _to_item(entry: Path) -> FileSystemItem:
    """Marshal a path into a typed FileSystemItem (size ``None`` for a directory)."""
    try:
        info = entry.stat()
    except OSError as exc:
        raise native_error(f"cannot stat {str(entry)!r}: {exc}", exc) from exc
    # The kind comes from the same stat result: Path.is_dir() would stat the entry a second time
    # (both follow symlinks, so the answer is the same), which is a third of the cost per item.
    is_dir = stat.S_ISDIR(info.st_mode)
    return FileSystemItem(
        path=str(entry),
        name=entry.name,
        is_directory=is_dir,
        size=None if is_dir else info.st_size,
        modified=datetime.fromtimestamp(info.st_mtime, tz=timezone.utc),
    )


class _Entry(NamedTuple):
    """One directory entry: its name, and whether a recursive listing enters it."""

    name: str
    is_folder: bool


def _scan(directory: Path) -> list[_Entry]:
    """Read one directory's entries; a symlink to a folder is not one to enter (it could loop).

    Read to the end before returning, so no handle stays open while the caller works on the
    items: on Windows an open one blocks removing the folder.

    Raises:
        OSError: The directory cannot be listed.
    """
    with os.scandir(directory) as entries:
        return [_Entry(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]


def _to_items(directory: Path, entries: list[_Entry]) -> Iterator[FileSystemItem]:
    """Marshal one directory's entries, in the order the OS returned them."""
    for entry in entries:
        yield _to_item(directory / entry.name)


def _walk_below(root: Path, entries: list[_Entry], *, strict: bool) -> Iterator[FileSystemItem]:
    """Yield everything below ``root``'s own ``entries``, one folder at a time.

    Not ``Path.rglob``: it leaves out a folder it cannot list without a word, so the caller
    reads a partial listing as a complete one.  Only the folders still to visit are held.
    """
    pending = _folders(root, entries)
    while pending:
        folder = pending.pop()
        try:
            found = _scan(folder)
        except OSError as exc:
            skip_or_raise(f"cannot list {str(folder)!r}", exc, strict=strict, log=logger)
            continue
        yield from _to_items(folder, found)
        pending.extend(_folders(folder, found))


def _folders(directory: Path, entries: list[_Entry]) -> list[Path]:
    """The folders among ``entries``, last first: the walk pops from the end."""
    return [directory / entry.name for entry in reversed(entries) if entry.is_folder]


class NativeFileSystem:
    """File/directory operations as typed records (native, portable).

    Example:
        >>> fs = NativeFileSystem()
        >>> callable(fs.get_child_item)
        True
    """

    def get_child_item(self, path: str, *, recurse: bool = False, strict: bool = False) -> Iterator[FileSystemItem]:
        """List a directory's entries as records (like Get-ChildItem); ``recurse`` walks the tree.

        A folder below ``path`` that cannot be listed is skipped with a WARNING, or raises under
        ``strict``.  ``path`` itself always raises: skipping it would answer "empty folder".
        """
        root = Path(path)
        try:
            entries = _scan(root)
        except OSError as exc:
            raise native_error(f"cannot list {path!r}: {exc}", exc) from exc
        yield from _to_items(root, entries)
        if recurse:
            yield from _walk_below(root, entries, strict=strict)

    def get_item(self, path: str) -> FileSystemItem:
        """Return one file/directory as a record (like Get-Item)."""
        target = Path(path)
        if not _exists(target):
            raise NativeCallError(f"path not found: {path!r}")
        return _to_item(target)

    def get_content(self, path: str, *, encoding: str = "utf-8") -> str:
        """Return a file's whole text content (like ``Get-Content -Raw``).

        Reads the entire file into memory - fine for config-sized files; for a large or
        unbounded file use :meth:`get_content_lines`, which streams.
        """
        try:
            return Path(path).read_text(encoding=encoding)
        # UnicodeDecodeError is a ValueError, named here so a NUL-in-path ValueError stays raw.
        except (OSError, LookupError, UnicodeDecodeError) as exc:
            raise native_error(f"cannot read {path!r}: {exc}", exc) from exc

    def get_content_lines(self, path: str, *, encoding: str = "utf-8") -> Iterator[str]:
        """Yield a file's lines lazily, **memory-bounded** (like ``Get-Content`` line-by-line).

        The file is opened eagerly (so a missing/unreadable path raises straight away) but
        read one line at a time, so even a multi-gigabyte file stays flat in memory.
        """
        try:
            # Open eagerly so a bad path raises here, not on first iteration; the generator
            # below closes it via `with handle` (SIM115's context-manager requirement is met there).
            handle = Path(path).open(encoding=encoding)  # noqa: SIM115
        except (OSError, LookupError) as exc:
            raise native_error(f"cannot read {path!r}: {exc}", exc) from exc

        def _lines() -> Iterator[str]:
            with handle:
                try:
                    yield from handle
                except (OSError, UnicodeDecodeError) as exc:
                    raise native_error(f"error while reading {path!r}: {exc}", exc) from exc

        return _lines()

    def test_path(self, path: str) -> bool:
        """Return whether ``path`` exists (like Test-Path).

        A path the caller may not read answers False, as Test-Path does, and logs one WARNING
        naming the path, where Test-Path writes a non-terminating error. A path that cannot exist
        (pathlib's not-found set: no such entry, a file as a component, a symlink loop, a Windows
        invalid name such as a wildcard) answers False without a warning.
        """
        try:
            return _exists(Path(path))
        except NativeAccessDeniedError as exc:
            logger.warning("test_path: access to %r is denied, reporting it absent: %s", path, exc)
        except NativeCallError as exc:
            logger.warning("test_path: cannot check %r, reporting it absent: %s", path, exc)
        return False

    def new_item(self, path: str, *, item_type: FileItemType = FileItemType.FILE) -> FileSystemItem:
        """Create a file or directory (per ``item_type``); return it (like New-Item) (**mutating**)."""
        target = Path(path)
        try:
            if item_type is FileItemType.DIRECTORY:
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
        except OSError as exc:
            raise native_error(f"cannot create {path!r}: {exc}", exc) from exc
        return _to_item(target)

    def copy_item(self, source: str, destination: str, *, recurse: bool = False) -> None:
        """Copy a file, or a directory tree when ``recurse`` (like Copy-Item) (**mutating**)."""
        src = Path(source)
        try:
            if src.is_dir() and recurse:
                shutil.copytree(src, destination, dirs_exist_ok=True)
            else:
                shutil.copy2(src, destination)
        except OSError as exc:
            raise native_error(f"cannot copy {source!r} -> {destination!r}: {exc}", exc) from exc

    def move_item(self, source: str, destination: str) -> None:
        """Move/rename a file or directory (like Move-Item) (**mutating**)."""
        try:
            shutil.move(source, destination)
        except OSError as exc:
            raise native_error(f"cannot move {source!r} -> {destination!r}: {exc}", exc) from exc

    def remove_item(self, path: str, *, recurse: bool = False) -> None:
        """Delete a file, or a directory (``recurse`` removes its contents too) (**mutating**)."""
        target = Path(path)
        try:
            if target.is_dir():
                shutil.rmtree(target) if recurse else target.rmdir()
            else:
                target.unlink()
        except OSError as exc:
            raise native_error(f"cannot remove {path!r}: {exc}", exc) from exc


__all__ = ["NativeFileSystem"]
