"""Bounded readiness probe for a trusted 1C Extractor Web publication."""

import asyncio
import base64
import json
from io import BytesIO
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

import httpx
from db_connection import ValidationFailedError
from db_connection.connectors.base import Connector
from db_connection.domain.entities import ConnectionCheckResult, ValidatedConnection

from src.modules.extension_management.domain.value_objects import ONE_C_WEB

from .one_c import require_one_c_available, require_trusted_publication

_LIMIT = 1024 * 1024


async def _readiness(response: httpx.Response) -> bool:
    data = bytearray()
    async for chunk in response.aiter_raw(chunk_size=65536):
        data.extend(chunk)
        if len(data) > _LIMIT:
            return False
    if response.headers.get("X-Extractor-Content-Encoding", "").casefold() == "zip+base64":
        raw = base64.b64decode(b"".join(data.split()), validate=True)
        with ZipFile(BytesIO(raw)) as archive:
            files = [entry for entry in archive.infolist() if not entry.is_dir()]
            if len(files) != 1 or files[0].file_size > _LIMIT:
                return False
            with archive.open(files[0]) as source:
                data = source.read(_LIMIT + 1)
            if len(data) > _LIMIT:
                return False
    payload = json.loads(data)
    if not isinstance(payload, dict) or payload.get("ok") is False:
        return False
    version = payload.get("methodsVersion")
    capabilities = payload.get("capabilities")
    return (
        isinstance(version, str)
        and bool(version.strip())
        and isinstance(capabilities, list)
        and all(isinstance(item, str) and item.strip() for item in capabilities)
    )


class OneCWebConnector(Connector):
    async def check(self, connection: ValidatedConnection) -> ConnectionCheckResult:
        require_one_c_available(ONE_C_WEB)
        url = connection.properties.url
        require_trusted_publication(url, ONE_C_WEB)
        try:
            async with (
                asyncio.timeout(30),
                httpx.AsyncClient(
                    auth=httpx.BasicAuth(connection.secrets.login, connection.secrets.password),
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(20, connect=10),
                    headers={"Accept": "application/json", "Accept-Encoding": "identity"},
                ) as client,
                client.stream("POST", f"{url}/service/readiness", json={}) as response,
            ):
                if response.status_code in {401, 403}:
                    message = "1С отклонила доступ к Web API Экстрактора."
                elif response.status_code != 200:
                    message = f"Web API Экстрактора вернул HTTP {response.status_code}."
                elif await _readiness(response):
                    return ConnectionCheckResult(name=connection.name, connected=True)
                else:
                    message = "Сервис 1С не подтвердил версию и возможности Экстрактора."
        except (httpx.TimeoutException, TimeoutError):
            message = "Истекло время проверки Web API Экстрактора в Gateway."
        except httpx.HTTPError:
            message = "Сетевая ошибка при подключении к Web API Экстрактора из Gateway."
        except (ValueError, BadZipFile, RuntimeError, ZlibError, EOFError):
            message = "Некорректный ответ service/readiness Экстрактора."
        return ConnectionCheckResult(name=connection.name, connected=False, message=message)

    async def get_client(self, connection: ValidatedConnection):  # noqa: ARG002
        raise ValidationFailedError("Use a typed 1C connection port.")
