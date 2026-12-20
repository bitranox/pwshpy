"""The ``max_bytes`` body cap of invoke_web_request / invoke_rest_method, against a real local server.

A throwaway ``http.server`` on 127.0.0.1 in a thread serves bodies of a size the path names,
with a ``Content-Length`` or chunked (no length announced), as a 200 or as a 500, so the cap is
proven on the bytes actually read, on every path that returns a body.
"""

from __future__ import annotations

import http.server
import socketserver
import threading
import tracemalloc
from collections.abc import Callable, Iterator
from typing import Any, cast

import pytest
from click.testing import CliRunner

from pwshpy.adapters.cli.root import cli
from pwshpy.adapters.native.web import invoke_rest_method, invoke_web_request
from pwshpy.composition import AppServices, build_ps
from pwshpy.domain.errors import ConfigurationError, NativeCallError, ResponseTooLargeError

_CHUNK = 1000


class _Handler(http.server.BaseHTTPRequestHandler):
    """``/size/<n>`` n bytes with a length, ``/chunked/<n>`` n bytes chunked, ``/close/<n>`` n bytes ended
    only by closing the connection, ``/error/<n>`` a 500 of n bytes, ``/closeerror/<n>`` a 500 of n bytes
    ended by the close, ``/json/<n>`` a JSON list holding one string of n characters."""

    protocol_version = "HTTP/1.1"  # chunked transfer encoding needs 1.1

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - matches the base signature; silences logging
        pass

    def do_GET(self) -> None:
        _, kind, size = self.path.split("/")
        count = int(size)
        if kind == "chunked":
            self._chunked(b"x" * count)
        elif kind == "close":
            self._close_delimited(200, b"x" * count)
        elif kind == "closeerror":
            self._close_delimited(500, b"e" * count)
        elif kind == "error":
            self._respond(500, b"e" * count)
        elif kind == "json":
            self._respond(200, b'["' + b"j" * count + b'"]')
        else:
            self._respond(200, b"x" * count)

    def _respond(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _close_delimited(self, status: int, body: bytes) -> None:
        # No Content-Length and no chunking: the client learns the end only from the close, the
        # one shape where http.client hands the caller's read size straight to the socket buffer.
        self.send_response(status)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _chunked(self, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        for start in range(0, len(body), _CHUNK):
            piece = body[start : start + _CHUNK]
            self.wfile.write(f"{len(piece):x}\r\n".encode("ascii") + piece + b"\r\n")
        self.wfile.write(b"0\r\n\r\n")


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True


@pytest.fixture
def base_url() -> Iterator[str]:
    server = _Server(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.os_agnostic
@pytest.mark.parametrize("kind", ["size", "chunked", "close"])
def test_a_body_of_exactly_max_bytes_is_returned_whole(base_url: str, kind: str) -> None:
    """The cap is inclusive: a body of max_bytes bytes comes back complete."""
    result = invoke_web_request(f"{base_url}/{kind}/5000", max_bytes=5000)
    assert result.text == "x" * 5000


@pytest.mark.os_agnostic
@pytest.mark.parametrize("kind", ["size", "chunked", "close"])
def test_a_body_over_max_bytes_raises_naming_the_url_and_the_limit(base_url: str, kind: str) -> None:
    """One byte over the cap raises the typed error; a chunked body (no length announced) is capped too."""
    url = f"{base_url}/{kind}/5001"
    with pytest.raises(ResponseTooLargeError) as caught:
        invoke_web_request(url, max_bytes=5000)
    assert url in str(caught.value)
    assert "5000" in str(caught.value)
    assert caught.value.limit == 5000
    assert isinstance(caught.value, NativeCallError)


_HUGE_CAP = 1 << 30  # 1 GiB: a cap far above the body, as a caller wanting "practically no limit" sets


@pytest.mark.os_agnostic
@pytest.mark.parametrize(
    ("path", "skip_http_error_check"), [("close/10", False), ("closeerror/10", True), ("chunked/10", False)]
)
def test_a_large_cap_costs_memory_for_the_body_not_for_the_cap(
    base_url: str, path: str, *, skip_http_error_check: bool
) -> None:
    """A 10-byte body under a 1 GiB cap allocates a few KiB, never the cap, whatever ends the body.

    One call to the same URL runs first, outside the window: the first call in a process allocates
    once for imports and caches of its own (measured 4.44 MB on a Windows cell), which says nothing
    about the cap and would count against the bound.
    """
    url = f"{base_url}/{path}"
    invoke_web_request(url, max_bytes=_HUGE_CAP, skip_http_error_check=skip_http_error_check)
    tracemalloc.start()
    try:
        result = invoke_web_request(url, max_bytes=_HUGE_CAP, skip_http_error_check=skip_http_error_check)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(result.text) == 10
    assert peak < 4 << 20, f"peak {peak} bytes for a 10-byte body"


@pytest.mark.os_agnostic
def test_without_max_bytes_the_body_is_unlimited(base_url: str) -> None:
    """None (the default) keeps reading the whole body, as before the cap existed."""
    assert len(invoke_web_request(f"{base_url}/chunked/300000").text) == 300000


@pytest.mark.os_agnostic
def test_the_cap_binds_an_error_body_returned_by_skip_http_error_check(base_url: str) -> None:
    """With skip_http_error_check the error answer's body is returned, so the cap applies to it too."""
    assert invoke_web_request(f"{base_url}/error/10", skip_http_error_check=True, max_bytes=10).text == "e" * 10
    with pytest.raises(ResponseTooLargeError, match="max_bytes=10"):
        invoke_web_request(f"{base_url}/error/11", skip_http_error_check=True, max_bytes=10)


@pytest.mark.os_agnostic
def test_a_raised_http_error_is_unchanged_by_the_cap(base_url: str) -> None:
    """Without skip_http_error_check a 500 still raises its HTTP error, never the size error."""
    with pytest.raises(NativeCallError, match="HTTP 500") as caught:
        invoke_web_request(f"{base_url}/error/5000", max_bytes=10)
    assert not isinstance(caught.value, ResponseTooLargeError)


@pytest.mark.os_agnostic
def test_invoke_rest_method_honours_max_bytes(base_url: str) -> None:
    """The REST call reads through the same cap: within it the JSON parses, over it the typed error."""
    assert invoke_rest_method(f"{base_url}/json/3", max_bytes=7) == ["jjj"]
    with pytest.raises(ResponseTooLargeError):
        invoke_rest_method(f"{base_url}/json/4", max_bytes=7)


@pytest.mark.os_agnostic
def test_the_facade_threads_max_bytes_to_both_calls(base_url: str) -> None:
    """ps.invoke_web_request and ps.invoke_rest_method pass the cap down to the adapter."""
    ps = build_ps()
    with pytest.raises(ResponseTooLargeError):
        ps.invoke_web_request(f"{base_url}/size/11", max_bytes=10)
    with pytest.raises(ResponseTooLargeError):
        ps.invoke_rest_method(f"{base_url}/json/9", max_bytes=10)
    assert ps.invoke_web_request(f"{base_url}/size/10", max_bytes=10).text == "x" * 10


_BAD_LIMITS: list[Any] = [0, -1, True, 1.5]


@pytest.mark.os_agnostic
@pytest.mark.parametrize("limit", _BAD_LIMITS)
@pytest.mark.parametrize("verb", ["invoke_web_request", "invoke_rest_method"])
def test_the_facade_refuses_a_cap_below_one_byte(verb: str, limit: Any) -> None:
    """A cap that is no whole number of at least one byte is refused before anything connects.

    The URL points at a port nothing listens on: a cap that slipped through would surface as a
    connection failure (NativeCallError), not as the ConfigurationError asserted here.
    """
    call = cast(Callable[..., object], getattr(build_ps(), verb))
    with pytest.raises(ConfigurationError, match="max_bytes"):
        call("http://127.0.0.1:1/", max_bytes=limit, timeout=1.0)


@pytest.mark.os_agnostic
@pytest.mark.parametrize(("command", "path"), [("invoke_web_request", "size"), ("invoke_rest_method", "json")])
def test_the_cli_exposes_max_bytes(
    cli_runner: CliRunner,
    production_factory: Callable[[], AppServices],
    base_url: str,
    command: str,
    path: str,
) -> None:
    """--max-bytes reaches the call: under the cap the command succeeds, over it the typed error surfaces."""
    fits = cli_runner.invoke(cli, [command, f"{base_url}/{path}/3", "--max-bytes", "100"], obj=production_factory)
    assert fits.exit_code == 0, fits.output
    over = cli_runner.invoke(cli, [command, f"{base_url}/{path}/300", "--max-bytes", "100"], obj=production_factory)
    assert isinstance(over.exception, ResponseTooLargeError), over.output


@pytest.mark.os_agnostic
@pytest.mark.parametrize("command", ["invoke_web_request", "invoke_rest_method"])
def test_the_cli_refuses_a_max_bytes_below_one_as_a_usage_error(
    cli_runner: CliRunner, production_factory: Callable[[], AppServices], command: str
) -> None:
    """--max-bytes 0 is a usage error (exit 2), like an out-of-range --timeout, and sends no request."""
    result = cli_runner.invoke(cli, [command, "http://127.0.0.1:9/x", "--max-bytes", "0"], obj=production_factory)
    assert result.exit_code == 2, result.output
    assert "--max-bytes" in result.output
