"""native psutil disk-usage source — portable, runs on every OS."""

from __future__ import annotations

import errno
import logging

import psutil  # pyright: ignore[reportMissingTypeStubs]
import pytest
from oserror_fakes import WindowsOSError

from pwshpy.adapters.native import iter_disks
from pwshpy.domain.errors import NativeCallError
from pwshpy.domain.records import DiskUsage


def _refuse_every_usage_read(monkeypatch: pytest.MonkeyPatch, error: OSError) -> None:
    """Make the OS refuse the usage read; the partition list stays the machine's own."""

    def refuse(path: str) -> None:
        raise error

    monkeypatch.setattr(psutil, "disk_usage", refuse)


@pytest.mark.os_agnostic
def test_a_volume_whose_usage_cannot_be_read_is_skipped_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One WARNING per volume left out."""
    _refuse_every_usage_read(monkeypatch, PermissionError(errno.EACCES, "denied"))
    with caplog.at_level(logging.WARNING):
        assert list(iter_disks()) == []
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings
    assert all("cannot read the usage of volume" in record.getMessage() for record in warnings)


@pytest.mark.os_agnostic
def test_strict_raises_on_a_volume_whose_usage_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under strict the refused read is the typed error."""
    _refuse_every_usage_read(monkeypatch, PermissionError(errno.EACCES, "denied"))
    with pytest.raises(NativeCallError, match="cannot read the usage of volume"):
        list(iter_disks(strict=True))


@pytest.mark.os_agnostic
@pytest.mark.parametrize("strict", [False, True])
def test_a_drive_without_a_medium_is_left_out_quietly(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, strict: bool
) -> None:
    """An empty card reader (Windows ERROR_NOT_READY) holds no volume, so nothing was missed."""
    _refuse_every_usage_read(monkeypatch, WindowsOSError(21, errno.EACCES))
    with caplog.at_level(logging.WARNING):
        assert list(iter_disks(strict=strict)) == []
    assert not caplog.records


@pytest.mark.os_agnostic
def test_iter_disks_yields_disk_usage_records() -> None:
    """Each yielded item is a typed DiskUsage with coherent numbers."""
    disks = list(iter_disks())
    assert disks, "expected at least one mounted filesystem"
    for disk in disks:
        assert isinstance(disk, DiskUsage)
        assert disk.total >= 0
        assert 0.0 <= disk.percent <= 100.0
        # Reserved blocks mean used + free need not equal total; but neither can
        # individually exceed it.
        assert disk.free <= disk.total
        assert disk.used <= disk.total


@pytest.mark.os_agnostic
def test_iter_disks_covers_a_real_mountpoint() -> None:
    """At least one record has a non-empty device and mountpoint."""
    assert any(disk.device and disk.mountpoint for disk in iter_disks())
