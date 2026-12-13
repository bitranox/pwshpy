"""``pwshpy`` web commands - HTTP requests with typed / JSON output (native, portable).

``invoke_web_request`` prints the response body (or the whole ``WebResponse`` with
``--json``; piped, the body is written as UTF-8 bytes whatever the console code page);
``invoke_rest_method`` sends/receives JSON.  A curl with typed output.  Both fail on any status
urllib does not follow (a refused 3xx, 304, 4xx, 5xx), as the cmdlets do, unless
``--skip-http-error-check`` is given.

Contents:
    * the ``cli_*`` web commands, collected in ``WEB_COMMANDS``.
"""

from __future__ import annotations

import pydantic_core
import rich_click as click

from ..constants import CLICK_CONTEXT_SETTINGS
from ..context import get_cli_context
from ..output import emit, emit_json, emit_text
from ..typed_click import argument, option
from ._common import PairSyntax, parse_pairs, resolve_format


def _parse_headers(pairs: tuple[str, ...]) -> dict[str, str]:
    """Parse curl-style ``('Accept: application/json',)`` headers into a dict."""
    return parse_pairs(pairs, PairSyntax.HTTP_HEADER)


@click.command("invoke_web_request", context_settings=CLICK_CONTEXT_SETTINGS)
@argument("url")
@option("--method", "-X", default="GET", help="HTTP method (default GET).")
@option("--header", "-H", "headers", multiple=True, help="A request header as 'Name: value' (repeatable).")
@option("--body", default=None, help="Request body (string).")
@option("--timeout", type=float, default=30.0, help="Seconds before the request is abandoned.")
@option(
    "--skip-http-error-check",
    is_flag=True,
    default=False,
    help=(
        "Return any answer that is not followed (a refused 3xx, 304, 4xx, 5xx) instead of failing on it "
        "(like -SkipHttpErrorCheck)."
    ),
)
@option(
    "--max-bytes",
    type=click.IntRange(min=1),
    default=None,
    help="Fail instead of keeping a response body longer than this many bytes (default: no limit).",
)
@option("--json", "as_json", is_flag=True, default=False, help="Emit the full WebResponse record as JSON.")
@click.pass_context
def cli_invoke_web_request(
    ctx: click.Context,
    url: str,
    method: str,
    headers: tuple[str, ...],
    body: str | None,
    timeout: float,
    skip_http_error_check: bool,
    max_bytes: int | None,
    as_json: bool,
) -> None:
    """Perform an HTTP request; print the body, or the full record with --json (like Invoke-WebRequest).

    \f
    Example:
        >>> from click.testing import CliRunner
        >>> CliRunner().invoke(cli_invoke_web_request, ["--help"]).exit_code
        0
    """
    ps = get_cli_context(ctx).services.ps
    response = ps.invoke_web_request(
        url,
        method=method,
        headers=_parse_headers(headers),
        body=body,
        timeout=timeout,
        skip_http_error_check=skip_http_error_check,
        max_bytes=max_bytes,
    )
    if as_json:
        emit([response], resolve_format(as_json=True, as_jsonl=False))
    else:
        emit_text(response.text)


@click.command("invoke_rest_method", context_settings=CLICK_CONTEXT_SETTINGS)
@argument("url")
@option("--method", "-X", default="GET", help="HTTP method (default GET).")
@option("--header", "-H", "headers", multiple=True, help="A request header as 'Name: value' (repeatable).")
@option("--body-json", default=None, help="Request body as a JSON string (sent as application/json).")
@option("--timeout", type=float, default=30.0, help="Seconds before the request is abandoned.")
@option(
    "--skip-http-error-check",
    is_flag=True,
    default=False,
    help=(
        "Return any answer that is not followed (a refused 3xx, 304, 4xx, 5xx) instead of failing on it "
        "(like -SkipHttpErrorCheck)."
    ),
)
@option(
    "--max-bytes",
    type=click.IntRange(min=1),
    default=None,
    help="Fail instead of keeping a response body longer than this many bytes (default: no limit).",
)
@click.pass_context
def cli_invoke_rest_method(
    ctx: click.Context,
    url: str,
    method: str,
    headers: tuple[str, ...],
    body_json: str | None,
    timeout: float,
    skip_http_error_check: bool,
    max_bytes: int | None,
) -> None:
    """Perform an HTTP request and print the parsed JSON response (like Invoke-RestMethod)."""
    ps = get_cli_context(ctx).services.ps
    # Encoded first: an argv byte that is not UTF-8 (a lone surrogate) then fails as a ValueError,
    # like any other body that is not JSON, instead of pydantic-core's TypeError.
    parsed_body = None if body_json is None else pydantic_core.from_json(body_json.encode("utf-8"), allow_inf_nan=False)
    result = ps.invoke_rest_method(
        url,
        method=method,
        headers=_parse_headers(headers),
        json_body=parsed_body,
        timeout=timeout,
        skip_http_error_check=skip_http_error_check,
        max_bytes=max_bytes,
    )
    emit_json(result)


@click.command("download_file", context_settings=CLICK_CONTEXT_SETTINGS)
@argument("url")
@argument("dest")
@option("--timeout", type=float, default=30.0, help="Seconds before the download is abandoned.")
@click.pass_context
def cli_download_file(ctx: click.Context, url: str, dest: str, timeout: float) -> None:
    """Stream a URL to DEST, memory-bounded (never buffers the whole body; unlike Invoke-WebRequest)."""
    written = get_cli_context(ctx).services.ps.download_file(url, dest, timeout=timeout)
    # Through emit_text, not click.echo: a destination path outside the console code page
    # raised UnicodeEncodeError on a piped cp1252 stdout after the download had finished.
    emit_text(f"downloaded {url} -> {written}\n")


WEB_COMMANDS = (
    cli_invoke_web_request,
    cli_invoke_rest_method,
    cli_download_file,
)

__all__ = ["WEB_COMMANDS"]
