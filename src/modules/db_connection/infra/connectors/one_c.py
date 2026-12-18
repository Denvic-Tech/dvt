"""DVT-owned publication settings and bounded 1C publication probe."""

import asyncio
from urllib.parse import unquote
from xml.parsers import expat

import httpx
from db_connection import ValidationFailedError
from db_connection.connectors.base import Connector
from db_connection.domain.entities import ConnectionCheckResult, ValidatedConnection
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.modules.extension_management.domain.value_objects import ONE_C_ODATA, ONE_C_WEB
from src.modules.extension_management.infra.runtime.registry import one_c_available

import config

_ODATA_PATH = "/odata/standard.odata"
_WEB_PATH = "/hs/extractor-projects/v1"
_MAX_BYTES = 64 * 1024**2
_METADATA_TIMEOUT = 120
_EDMX = "http://schemas.microsoft.com/ado/2007/06/edmx"
_EDM = {
    "http://schemas.microsoft.com/ado/2008/09/edm",
    "http://schemas.microsoft.com/ado/2009/11/edm",
    "http://schemas.microsoft.com/ado/2006/04/edm",
}


def publication_url(value: str, connection_type: str = ONE_C_ODATA) -> str:
    value = value.strip()
    if any(c in value for c in ("?", "#", "\\", "@")) or not value.isprintable():
        raise ValueError("Provide a publication URL without credentials, query or fragment.")
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL:
        raise ValueError("Invalid 1C publication URL.") from None
    if url.scheme not in {"https", "http"} or not url.host or url.userinfo:
        raise ValueError("Use an absolute HTTP(S) publication URL.")
    path = unquote(url.raw_path.decode("ascii")).rstrip("/")
    if any(s in {".", ".."} for s in path.split("/")) or any(c in path for c in "?#%\\"):
        raise ValueError("Invalid 1C publication path.")
    if not path.isprintable() and path:
        raise ValueError("Invalid 1C publication path.")
    suffix = {ONE_C_ODATA: _ODATA_PATH, ONE_C_WEB: _WEB_PATH}[connection_type]
    if path.lower().endswith(suffix):
        path = path[:-len(suffix)]
    if "/hs/" in path.lower() or "/odata/" in path.lower():
        raise ValueError("Provide the publication root or the matching service URL.")
    path += suffix
    normalized = str(url.copy_with(path=path))
    if len(normalized) > 2048:
        raise ValueError("The normalized publication URL is too long.")
    return normalized


def require_one_c_available(connection_type: str = ONE_C_ODATA) -> None:
    if not one_c_available(connection_type):
        raise ValidationFailedError("Enable support for this 1C connection type in DVT.")


def require_trusted_publication(url: str, connection_type: str = ONE_C_ODATA) -> None:
    for entry in config.ONE_C.TRUSTED_PUBLICATIONS:
        try:
            if publication_url(entry, connection_type) == url:
                return
        except ValueError:
            continue
    raise ValidationFailedError("The 1C publication is not trusted by this DVT installation.")


class OneCPublicationInput(BaseModel):
    """PATCH has no type discriminator. Preserve the URL until the record type is known."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    url: str = Field(max_length=2048)


class OneCProperties(OneCPublicationInput):
    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return publication_url(value)


class OneCWebProperties(OneCPublicationInput):
    @field_validator("url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        return publication_url(value, ONE_C_WEB)


def one_c_properties_model(connection_type: str) -> type[OneCProperties]:
    return {ONE_C_ODATA: OneCProperties, ONE_C_WEB: OneCWebProperties}[connection_type]


class OneCSecrets(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    login: str = Field(min_length=1, repr=False)
    password: str = Field(min_length=1, repr=False)

    @field_validator("login")
    @classmethod
    def validate_login(cls, value: str) -> str:
        if ":" in value or not value.isprintable() or not value.strip():
            raise ValueError("Invalid 1C login.")
        return value


class _MetadataSizeError(ValueError):
    def __init__(self, size: int, *, declared: bool):
        source = "сервер указал" if declared else "получено не менее"
        super().__init__(
            f"Превышен размер $metadata 1С. Лимит {_MAX_BYTES // 1024**2} МиБ "
            f"({_MAX_BYTES} байт), {source} {size} байт."
        )


async def _check_metadata(response: httpx.Response) -> bool:
    length = response.headers.get("content-length", "")
    if length.isdecimal() and int(length) > _MAX_BYTES:
        raise _MetadataSizeError(int(length), declared=True)

    # Parse incrementally without building the metadata tree or resolving entities.
    parser = expat.ParserCreate(namespace_separator=" ")
    stack: list[str] = []
    schema_found = False

    def start(tag: str, attributes: dict[str, str]) -> None:
        nonlocal schema_found
        if not stack and tag != f"{_EDMX} Edmx":
            raise ValueError("Expected OData EDMX.")
        if len(stack) >= 128:
            raise ValueError("Metadata nesting limit exceeded.")
        if len(stack) == 2 and stack[1] == f"{_EDMX} DataServices":
            ns, _, local = tag.rpartition(" ")
            if ns in _EDM and local == "Schema" and attributes.get("Namespace"):
                schema_found = True
        stack.append(tag)

    def reject_doctype(*_args) -> None:
        raise ValueError("DTD is not allowed.")

    parser.StartDoctypeDeclHandler = reject_doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda _tag: stack.pop()
    size = 0
    async for chunk in response.aiter_raw(chunk_size=65536):
        size += len(chunk)
        if size > _MAX_BYTES:
            raise _MetadataSizeError(size, declared=False)
        parser.Parse(chunk, False)
    parser.Parse(b"", True)
    return schema_found


class OneCODataConnector(Connector):
    async def check(self, connection: ValidatedConnection) -> ConnectionCheckResult:
        require_one_c_available()
        url = connection.properties.url
        require_trusted_publication(url)
        auth = httpx.BasicAuth(connection.secrets.login, connection.secrets.password)
        try:
            async with (
                asyncio.timeout(_METADATA_TIMEOUT),
                httpx.AsyncClient(
                    auth=auth,
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(_METADATA_TIMEOUT, connect=20),
                    headers={"Accept": "application/xml", "Accept-Encoding": "identity"},
                ) as client,
                client.stream("GET", f"{url}/$metadata") as response,
            ):
                if response.status_code in {401, 403}:
                    message = "1C denied access to OData metadata."
                elif response.status_code != 200:
                    message = f"1C returned HTTP {response.status_code}."
                elif response.headers.get("content-encoding", "identity").lower() != "identity":
                    message = "Для проверки $metadata нужен несжатый ответ 1С."
                elif await _check_metadata(response):
                    return ConnectionCheckResult(name=connection.name, connected=True)
                else:
                    message = "В $metadata 1С отсутствует поддерживаемая схема OData."
        except _MetadataSizeError as exc:
            message = str(exc)
        except httpx.ConnectTimeout:
            message = "Gateway не смог подключиться к 1С за 20 секунд."
        except (httpx.TimeoutException, TimeoutError):
            message = f"Истекло время ожидания $metadata 1С в Gateway (до {_METADATA_TIMEOUT} с)."
        except httpx.HTTPError:
            message = "Сетевая ошибка при получении $metadata 1С из Gateway."
        except (expat.ExpatError, ValueError):
            message = "Некорректный XML $metadata 1С. Ожидается документ OData EDMX."
        return ConnectionCheckResult(name=connection.name, connected=False, message=message)

    async def get_client(self, connection: ValidatedConnection):  # noqa: ARG002
        raise ValidationFailedError("Use a typed 1C connection port.")
