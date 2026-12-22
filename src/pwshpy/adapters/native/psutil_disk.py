"""native disk-usage source over ``psutil`` (portable, cross-platform).

Typed facade over the untyped ``psutil`` surface (the ``# pyright: ignore`` for
its missing stubs is confined here).  Mirrors ``Get-Volume``: each mounted
partition marshals into a :class:`DiskUsage` via ``model_construct``.

Contents:
    * :func:`iter_disks` - yield one :class:`DiskUsage` per mounted filesystem.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import psutil as _psutil_module  # pyright: ignore[reportMissingTypeStubs]

from ...domain.records import DiskUsage
from .marshal import skip_or_raise

logger = logging.getLogger(__name__)

#: ERROR_NOT_READY (winerror.h): the drive holds no medium, so there is no volume to report.
_ERROR_NOT_READY = 21

# Funnel the untyped module through an explicit ``Any`` alias (see psutil_process).
_psutil: Any = _psutil_module


def _to_disk_usage(partition: Any, usage: Any) -> DiskUsage:
    """Marshal a psutil partition + usage pair into a :class:`DiskUsage`."""
    return DiskUsage.model_construct(
        device=str(partition.device),
        mountpoint=str(partition.mountpoint),
        fstype=str(partition.fstype),
        total=int(usage.total),
        used=int(usage.used),
        free=int(usage.free),
        percent=float(usage.percent),
    )


def iter_disks(*, strict: bool = False) -> Iterator[DiskUsage]:
    """Yield a :class:`DiskUsage` for every mounted filesystem visible to the caller.

    A volume whose usage cannot be read (a permission error, a dead network mount)
    is skipped with a WARNING.  A Windows drive with no medium in it (an empty card
    reader) is left out without one, in both modes: nothing was missed.

    Args:
        strict: True raises on the unreadable volume instead of skipping it.

    Raises:
        NativeCallError: Under ``strict``, a volume's usage cannot be read.

    Example:
        >>> from pwshpy.domain.records import DiskUsage
        >>> all(isinstance(d, DiskUsage) for d in iter_disks())
        True
    """
    for partition in _psutil.disk_partitions(all=False):
        try:
            usage = _psutil.disk_usage(partition.mountpoint)
        except OSError as exc:
            # winerror is read with getattr because only Windows' OSError carries it.
            if getattr(exc, "winerror", None) != _ERROR_NOT_READY:
                what = f"cannot read the usage of volume {str(partition.mountpoint)!r}"
                skip_or_raise(what, exc, strict=strict, log=logger)
            continue
        yield _to_disk_usage(partition, usage)


__all__ = ["iter_disks"]
