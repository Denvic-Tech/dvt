"""Download of the published skill bundle: one anonymous GET of a configured address."""

import asyncio
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

from ...domain.exceptions import SkillBundleFetchError
from .skill_archive import MAX_ARCHIVE_BYTES

CONNECT_TIMEOUT_SEC = 10.0
READ_TIMEOUT_SEC = 30.0
TOTAL_TIMEOUT_SEC = 60.0
MAX_REDIRECTS = 5
USER_AGENT = "dvt-skills-fetch"

_ALLOWED_SCHEMES = frozenset({"http", "https"})


class _UnsupportedRedirect(Exception):
    pass


async def _check_scheme(request: httpx.Request) -> None:
    # Runs for the first request and for every redirect hop before it is sent.
    if request.url.scheme not in _ALLOWED_SCHEMES:
        raise _UnsupportedRedirect(request.url.scheme)


def _no_cookies() -> CookieJar:
    """A jar that neither keeps nor sends cookies, including between redirect hops."""
    return CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))


class HttpSkillBundleFetcher:
    """Follows redirects and honours the standard proxy variables (`HTTPS_PROXY`, `NO_PROXY`).

    Sends no cookies, no credentials and nothing that identifies the instance.
    """

    def __init__(
        self,
        *,
        max_bytes: int = MAX_ARCHIVE_BYTES,
        connect_timeout_sec: float = CONNECT_TIMEOUT_SEC,
        read_timeout_sec: float = READ_TIMEOUT_SEC,
        total_timeout_sec: float = TOTAL_TIMEOUT_SEC,
    ) -> None:
        self.max_bytes = max_bytes
        self.timeout = httpx.Timeout(read_timeout_sec, connect=connect_timeout_sec)
        self.total_timeout_sec = total_timeout_sec

    async def fetch(self, address: str) -> bytes | None:
        try:
            async with asyncio.timeout(self.total_timeout_sec):
                return await self._download(address)
        except SkillBundleFetchError:
            raise
        except TimeoutError as exc:
            raise SkillBundleFetchError(
                f"The download did not finish within {self.total_timeout_sec:g} seconds."
            ) from exc
        except _UnsupportedRedirect as exc:
            raise SkillBundleFetchError(
                f"The address led to an unsupported scheme '{exc}'; only http and https are "
                "followed."
            ) from exc
        except httpx.TooManyRedirects as exc:
            raise SkillBundleFetchError(
                f"The address redirected more than {MAX_REDIRECTS} times."
            ) from exc
        except httpx.TimeoutException as exc:
            raise SkillBundleFetchError(
                f"The server did not answer in time ({type(exc).__name__})."
            ) from exc
        except httpx.HTTPError as exc:
            detail = str(exc).rstrip(".") or "no detail"
            raise SkillBundleFetchError(
                f"The download failed: {type(exc).__name__}: {detail}."
            ) from exc

    async def _download(self, address: str) -> bytes | None:
        async with (
            httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=True,
                max_redirects=MAX_REDIRECTS,
                trust_env=True,
                cookies=_no_cookies(),
                headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
                event_hooks={"request": [_check_scheme]},
            ) as client,
            client.stream("GET", address) as response,
        ):
            if response.status_code == 404:
                return None
            if response.status_code != 200:
                raise SkillBundleFetchError(
                    f"The server answered HTTP {response.status_code}."
                )
            declared = response.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > self.max_bytes:
                raise self._too_large()
            chunks: list[bytes] = []
            received = 0
            # Raw bytes: the size limit applies to what arrives, never to a decompressed body.
            async for chunk in response.aiter_raw():
                received += len(chunk)
                if received > self.max_bytes:
                    raise self._too_large()
                chunks.append(chunk)
            return b"".join(chunks)

    def _too_large(self) -> SkillBundleFetchError:
        return SkillBundleFetchError(
            f"The published bundle exceeds the limit of {self.max_bytes} bytes."
        )
