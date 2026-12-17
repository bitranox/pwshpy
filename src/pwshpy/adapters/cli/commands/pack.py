"""``pwshpy`` packer commands - ship a Python script as a single self-extracting ``.ps1``.

``pack`` embeds an entry script and the local modules it imports into a PowerShell runner
that unpacks itself, provisions ``uv`` when the target machine has none, runs the script and
returns its exit code.  ``unpack`` restores those sources so a pack can be edited and packed
again.

Contents:
    * :func:`cli_pack`, :func:`cli_unpack`, exported as ``PACK_COMMANDS``.
"""

from __future__ import annotations

import rich_click as click

from ....domain.enums import RunnerFormat
from ....domain.packing import MIN_UV_AUTO, PackOptions
from ....domain.records import PackedScript
from ..constants import CLICK_CONTEXT_SETTINGS
from ..context import get_cli_context
from ..output import emit
from ..typed_click import argument, option
from ._common import resolve_format


@click.command("pack", context_settings=CLICK_CONTEXT_SETTINGS)
@argument("entry")
@option(
    "--out",
    "-o",
    "dest",
    default=None,
    help="Output path (default: the entry with a .ps1 suffix, or .sh for --format sh).",
)
@option("--include", "-i", multiple=True, help="Extra file to embed; repeatable (data files, dynamic imports).")
@option("--with", "-w", "with_packages", multiple=True, help="Extra dependency for uv run; repeatable.")
@option("--root", default=None, help="Directory local imports resolve against (default: the entry's parent).")
@option(
    "--format",
    "runner_format",
    # sorted: the enum declares AUTO last, while --help has always listed [auto|ps1|sh]
    type=click.Choice(sorted(fmt.value for fmt in RunnerFormat)),
    default=RunnerFormat.AUTO.value,
    help="Runner format: 'ps1' (PowerShell), 'sh' (POSIX shell), or 'auto' (by the -o extension).",
)
@option("--force", "-f", is_flag=True, default=False, help="Overwrite the output if it already exists.")
@option(
    "--elevate",
    is_flag=True,
    default=False,
    help=(
        "Make the runner relaunch itself elevated (UAC on Windows, sudo on POSIX) when started without "
        "admin rights, as its -PwshPyElevate / --pwshpy-elevate switch does."
    ),
)
@option(
    "--min-uv",
    "min_uv",
    default=MIN_UV_AUTO,
    show_default=True,
    help=(
        "Oldest uv the runner runs the script with (X.Y.Z): at every start it runs uv self update on "
        "the uv it finds, and installs a current one when that uv is still older. 'auto' takes the "
        "version of the uv this machine runs; 'none' records no minimum (no version check, no update)."
    ),
)
@option("--json", "as_json", is_flag=True, default=False, help="Emit the manifest as a JSON array.")
@option("--jsonl", "as_jsonl", is_flag=True, default=False, help="Emit the manifest as one JSON line.")
@click.pass_context
def cli_pack(
    ctx: click.Context,
    *,
    entry: str,
    dest: str | None,
    include: tuple[str, ...],
    with_packages: tuple[str, ...],
    root: str | None,
    runner_format: str,
    force: bool,
    elevate: bool,
    min_uv: str,
    as_json: bool,
    as_jsonl: bool,
) -> None:
    """Pack ENTRY and its local modules into a self-extracting PowerShell (.ps1) or shell (.sh) script.

    \f
    Example:
        >>> from click.testing import CliRunner
        >>> CliRunner().invoke(cli_pack, ["--help"]).exit_code
        0
    """
    options = PackOptions(
        include=list(include),
        with_packages=list(with_packages),
        root=root,
        force=force,
        format=RunnerFormat(runner_format),
        elevate=elevate,
        min_uv=min_uv,
    )
    manifest = get_cli_context(ctx).services.ps.pack_script(entry, dest, options=options)
    _warn_on_undeclared(manifest)
    _warn_on_no_min_uv(manifest, requested=min_uv)
    emit([manifest], resolve_format(as_json, as_jsonl))


@click.command("unpack", context_settings=CLICK_CONTEXT_SETTINGS)
@argument("source")
@option("--out", "-o", "dest", default=".", help="Directory to restore the sources into (default: cwd).")
@option("--force", "-f", is_flag=True, default=False, help="Overwrite files that already exist.")
@option("--json", "as_json", is_flag=True, default=False, help="Emit the manifest as a JSON array.")
@option("--jsonl", "as_jsonl", is_flag=True, default=False, help="Emit the manifest as one JSON line.")
@click.pass_context
def cli_unpack(ctx: click.Context, *, source: str, dest: str, force: bool, as_json: bool, as_jsonl: bool) -> None:
    """Restore the Python sources embedded in a packed .ps1 or .sh script (the inverse of ``pack``).

    \f
    Example:
        >>> from click.testing import CliRunner
        >>> CliRunner().invoke(cli_unpack, ["--help"]).exit_code
        0
    """
    manifest = get_cli_context(ctx).services.ps.unpack_script(source, dest, force=force)
    emit([manifest], resolve_format(as_json, as_jsonl))


def _warn_on_undeclared(manifest: PackedScript) -> None:
    """Warn when a script imports third-party modules but declares no dependencies at all.

    Deliberately coarse: it fires only when nothing is declared anywhere - no PEP 723 block
    and no ``--with`` - because checking name-by-name would mean mapping an import name to a
    distribution name, and that mapping is exactly the guess this feature refuses to make
    (``yaml`` is PyYAML, ``cv2`` is opencv-python).  A declared script is never nagged.
    """
    if not manifest.external_imports or manifest.has_script_metadata or manifest.uv_args:
        return
    click.echo(
        f"warning: {manifest.entry} imports {', '.join(manifest.external_imports)} but declares no "
        "dependencies. Add a PEP 723 block to it (or pass --with) or the pack will fail on the target machine.",
        err=True,
    )


def _warn_on_no_min_uv(manifest: PackedScript, *, requested: str) -> None:
    """Warn when ``--min-uv auto`` found no uv to read a version from, so the runner records no minimum.

    Such a runner runs whatever uv it finds, an old one included, so a script needing a recent
    Python can fail on the target with uv's "No download found". Asked-for ``none`` stays silent.
    """
    if requested != MIN_UV_AUTO or manifest.min_uv:
        return
    click.echo(
        f"warning: no uv found to read a version from (the UV variable, then PATH), so {manifest.output_path} "
        "records no minimum uv version and runs whatever uv it finds; pass --min-uv X.Y.Z to set one.",
        err=True,
    )


PACK_COMMANDS = (cli_pack, cli_unpack)

__all__ = ["PACK_COMMANDS"]
