"""The fetcher against an HTTP server on localhost started by the test."""

import contextlib
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from src.modules.agent_skills.domain.exceptions import SkillBundleFetchError
from src.modules.agent_skills.infra.gateways.skill_bundle_fetcher import HttpSkillBundleFetcher

LIMIT = 1024
BUNDLE = b"PK\x03\x04" + b"z" * 100

_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")


class _Server:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.requests: list[tuple[str, dict[str, str]]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                server.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                route = getattr(server, "route_" + self.path.strip("/").replace("-", "_"))
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    route(self)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}/{path}"

    @staticmethod
    def _send(handler, status: int, body: bytes = b"", headers: dict[str, str] | None = None):
        handler.send_response(status)
        for name, value in (headers or {}).items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def route_file(self, handler) -> None:
        self._send(handler, 200, BUNDLE, {"Content-Type": "application/zip"})

    def route_redirect(self, handler) -> None:
        self._send(
            handler,
            302,
            headers={"Location": "/file", "Set-Cookie": "session=abc; Path=/"},
        )

    def route_redirect_to_ftp(self, handler) -> None:
        self._send(handler, 302, headers={"Location": "ftp://127.0.0.1/dvt-skills.zip"})

    def route_missing(self, handler) -> None:
        self._send(handler, 404, b"Not Found")

    def route_broken(self, handler) -> None:
        self._send(handler, 500, b"Internal Server Error")

    def route_large_declared(self, handler) -> None:
        self._send(handler, 200, b"z" * (LIMIT + 1))

    def route_large_undeclared(self, handler) -> None:
        # HTTP/1.0 without Content-Length: the body ends when the connection closes.
        handler.send_response(200)
        handler.end_headers()
        for _ in range(8):
            handler.wfile.write(b"z" * 512)
            handler.wfile.flush()

    def route_silent(self, handler) -> None:
        self.release.wait(5)

    def route_slow_body(self, handler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(BUNDLE)))
        handler.end_headers()
        handler.wfile.write(BUNDLE[:10])
        handler.wfile.flush()
        self.release.wait(5)


@pytest.fixture
def server(monkeypatch) -> Iterator[_Server]:
    for name in _PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    instance = _Server()
    instance.thread.start()
    yield instance
    instance.release.set()
    instance.httpd.shutdown()
    instance.httpd.server_close()


def _fetcher(**kwargs) -> HttpSkillBundleFetcher:
    return HttpSkillBundleFetcher(max_bytes=LIMIT, **kwargs)


@pytest.mark.asyncio
async def test_a_published_file_is_returned(server) -> None:
    assert await _fetcher().fetch(server.url("file")) == BUNDLE


@pytest.mark.asyncio
async def test_redirects_are_followed_without_cookies_or_credentials(server) -> None:
    assert await _fetcher().fetch(server.url("redirect")) == BUNDLE

    assert [path for path, _ in server.requests] == ["/redirect", "/file"]
    for _, headers in server.requests:
        assert "cookie" not in headers
        assert "authorization" not in headers
        assert headers["user-agent"] == "dvt-skills-fetch"


@pytest.mark.asyncio
async def test_404_means_not_published(server) -> None:
    assert await _fetcher().fetch(server.url("missing")) is None


@pytest.mark.asyncio
async def test_another_status_fails(server) -> None:
    with pytest.raises(SkillBundleFetchError, match="HTTP 500"):
        await _fetcher().fetch(server.url("broken"))


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["large-declared", "large-undeclared"])
async def test_a_body_over_the_limit_fails(server, path) -> None:
    with pytest.raises(SkillBundleFetchError, match=f"limit of {LIMIT} bytes"):
        await _fetcher().fetch(server.url(path))


@pytest.mark.asyncio
async def test_a_redirect_to_another_scheme_fails(server) -> None:
    with pytest.raises(SkillBundleFetchError, match="unsupported scheme 'ftp'"):
        await _fetcher().fetch(server.url("redirect-to-ftp"))


@pytest.mark.asyncio
async def test_a_server_that_does_not_answer_times_out(server) -> None:
    with pytest.raises(SkillBundleFetchError, match="did not answer in time"):
        await _fetcher(read_timeout_sec=0.2).fetch(server.url("silent"))


@pytest.mark.asyncio
async def test_a_download_over_the_total_timeout_fails(server) -> None:
    fetcher = _fetcher(read_timeout_sec=5, total_timeout_sec=0.3)

    with pytest.raises(SkillBundleFetchError, match=r"within 0\.3 seconds"):
        await fetcher.fetch(server.url("slow-body"))


@pytest.mark.asyncio
async def test_an_unreachable_server_fails(server) -> None:
    address = server.url("file")
    server.httpd.shutdown()
    server.httpd.server_close()

    with pytest.raises(SkillBundleFetchError, match="ConnectError"):
        await _fetcher(connect_timeout_sec=1).fetch(address)
