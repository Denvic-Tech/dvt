"""Prepare extension dependencies in the local runtime under a process lock."""
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

from sqlmodel import select

from src.db import AsyncSessionLocal
from src.logger import logger
from src.modules.extension_management.infra.db_models import ExtensionRecord
from src.modules.extension_management.infra.errors import sanitize_extension_error, stage_error

# Extensions whose dependencies could not be installed in this container: name -> error.
# The node runtime of this process leaves them out; the shared extension records and the
# other containers are not affected. Prefork children inherit the parent's value.
_local_dependency_failures: dict[str, str] = {}


def lock_file(file):
    if os.name == 'nt':  # Windows
        import msvcrt
        # Перемещаем указатель в начало и блокируем 1 байт
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_LOCK, 1)
    else:  # Unix (Linux/Mac)
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX)

def unlock_file(file):
    if os.name == 'nt':  # Windows
        import msvcrt
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
    else:  # Unix
        import fcntl
        fcntl.flock(file, fcntl.LOCK_UN)

def _lock_path() -> str:
    if os.name == 'nt':
        # Для Windows используем временную папку пользователя
        lock_path = os.path.join(os.environ.get('TEMP', 'C:\\Temp'), 'extension_deps.lock')
        # Убедимся, что папка существует
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        return lock_path
    return '/tmp/extension_deps.lock'


def local_dependency_failures() -> dict[str, str]:
    """Extensions this container could not prepare, with the installation error of each."""
    return dict(_local_dependency_failures)


def replace_local_dependency_failures(failures: Mapping[str, str]) -> None:
    _local_dependency_failures.clear()
    _local_dependency_failures.update(failures)


async def install_local_extension_deps(extension_names: Iterable[str]) -> dict[str, str]:
    """Install the named extensions' dependencies in this container, one extension at a time.

    Returns the error of every extension that failed in this call and remembers the outcome
    of every attempted extension in this process. One failing extension does not stop the
    others. The shared status and error of the extension records stay unchanged.
    """
    from src.modules.extension_management.infra.dependency_manager import (
        ExtensionDependencyManager,
    )

    names = sorted(set(extension_names))
    failures: dict[str, str] = {}
    if not names:
        return failures

    dependency_manager = ExtensionDependencyManager()
    with Path(_lock_path()).open('a') as f:
        lock_file(f)
        try:
            for name in names:
                try:
                    result = await dependency_manager.install_dependencies(
                        name, publish_status=False,
                    )
                    error = None if result.success else (
                        result.error_message or "unknown dependency installation error"
                    )
                except Exception as exc:
                    error = str(exc) or type(exc).__name__
                if error is None:
                    _local_dependency_failures.pop(name, None)
                    continue
                failures[name] = sanitize_extension_error(error)
                _local_dependency_failures[name] = failures[name]
                logger.error(
                    f"Extension '{name}' dependencies could not be installed in this "
                    f"container: {failures[name]}"
                )
        finally:
            unlock_file(f)
    return failures


async def ensure_extension_deps_installed(
    *, raise_on_failure: bool = False, publish_status: bool = True,
) -> None:
    """Устанавливает зависимости расширений локально в текущей среде.

    ``raise_on_failure`` требует, чтобы установка всех расширений завершилась успешно.
    ``publish_status=False`` оставляет общие статусы и ошибки расширений неизменными.
    Task Worker использует ``install_local_extension_deps``.
    """
    from src.modules.extension_management.infra.dependency_manager import (
        ExtensionDependencyManager,
    )
    from src.modules.extension_management.infra.repositories.db import ExtensionDBManager

    async def persist_dependency_error(
        extension_name: str,
        error_message: str | None,
        *,
        clear_only_dependency_error: bool = False,
    ) -> None:
        if not publish_status:
            return
        async with AsyncSessionLocal() as session:
            db_manager = ExtensionDBManager(session)
            current = await db_manager.get_extension(extension_name)
            if current is None:
                return
            if clear_only_dependency_error and not (
                current.error_message
                and current.error_message.startswith("Dependency installation failed:")
            ):
                return
            await db_manager.set_runtime_error(current, error_message)

    lock_path = _lock_path()

    try:
        # Открываем файл (режим 'a' создаст файл, если его нет, и не очистит его)
        with open(lock_path, 'a') as f:
            logger.debug(f"Waiting for lock on {lock_path}...")

            # БЛОКИРОВКА: Здесь процесс замрет, если другой воркер уже занят установкой
            lock_file(f)

            try:
                logger.info("Local lock acquired. Starting dependency installation...")

                # Теперь мы внутри "критической секции". Выполняем работу с БД.
                async with AsyncSessionLocal() as session:
                    result = await session.execute(
                        select(ExtensionRecord).where(ExtensionRecord.is_installed == True)
                    )
                    extensions = result.scalars().all()

                dependency_manager = ExtensionDependencyManager()
                failures: list[str] = []
                for extension in extensions:
                    try:
                        res = await dependency_manager.install_dependencies(
                            extension.name, publish_status=publish_status,
                        )

                        if res.success:
                            logger.info(f"Extension '{extension.name}' deps ready.")
                            await persist_dependency_error(
                                extension.name,
                                None,
                                clear_only_dependency_error=True,
                            )
                        else:
                            message = f"Extension '{extension.name}' failure: {res.error_message}"
                            logger.error(message)
                            failures.append(message)
                            await persist_dependency_error(
                                extension.name,
                                stage_error(
                                    "Dependency installation failed",
                                    res.error_message
                                    or "unknown dependency installation error",
                                ),
                            )

                    except Exception as exc:
                        message = f"Error installing '{extension.name}': {exc}"
                        logger.warning(message)
                        failures.append(message)
                        await persist_dependency_error(
                            extension.name,
                            stage_error("Dependency installation failed", exc),
                        )

                if failures and raise_on_failure:
                    raise RuntimeError("; ".join(failures))

            finally:
                # РАЗБЛОКИРОВКА: В любом случае снимаем замок
                unlock_file(f)
                logger.debug("Local lock released.")

    except Exception as exc:
        logger.warning(f"Failed to manage lock or install extension deps: {exc}")
        if raise_on_failure:
            raise