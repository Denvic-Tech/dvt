import threading
from dataclasses import dataclass, replace
from pathlib import Path

from src.modules.extension_management.domain.value_objects import (
    ONE_C_EXTENSION,
    ONE_C_TYPES,
    ExtensionManifest,
)
from src.modules.extension_management.infra.runtime._runtime_lock import RUNTIME_LOCK


@dataclass(frozen=True)
class RegisteredExtension(ExtensionManifest):
    root_dir: Path = Path()
    manifest_path: Path = Path("pyproject.toml")
    connection_types_ready: bool = False


_REGISTRY_LOCK = threading.RLock()
_EXTENSIONS: dict[str, RegisteredExtension] = {}


def add(extension: RegisteredExtension) -> None:
    with RUNTIME_LOCK, _REGISTRY_LOCK:
        _EXTENSIONS[extension.name] = extension


def get(name: str) -> RegisteredExtension | None:
    with RUNTIME_LOCK, _REGISTRY_LOCK:
        return _EXTENSIONS.get(name)


def one_c_available(connection_type: str | None = None) -> bool:
    extension = get(ONE_C_EXTENSION)
    return bool(
        extension
        and extension.connection_types_ready
        and (connection_type is None or connection_type in extension.backend.connection_types)
        and ONE_C_TYPES.intersection(extension.backend.connection_types)
    )


def pending_one_c_provider() -> RegisteredExtension | None:
    extension = get(ONE_C_EXTENSION)
    if (
        extension
        and not extension.connection_types_ready
        and ONE_C_TYPES.intersection(extension.backend.connection_types)
    ):
        return extension
    return None


def mark_provider_ready(extension: RegisteredExtension) -> None:
    # A query started before a reload must never activate the replacement generation.
    with RUNTIME_LOCK, _REGISTRY_LOCK:
        if _EXTENSIONS.get(extension.name) is extension:
            _EXTENSIONS[extension.name] = replace(extension, connection_types_ready=True)


def get_all() -> dict[str, RegisteredExtension]:
    with RUNTIME_LOCK, _REGISTRY_LOCK:
        return _EXTENSIONS.copy()


def clear() -> None:
    with RUNTIME_LOCK, _REGISTRY_LOCK:
        _EXTENSIONS.clear()


def replace_all(extensions: dict[str, RegisteredExtension]) -> None:
    with RUNTIME_LOCK, _REGISTRY_LOCK:
        _EXTENSIONS.clear()
        _EXTENSIONS.update(extensions)
