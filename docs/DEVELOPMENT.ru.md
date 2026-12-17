# DVT Development Guide

Подробное руководство для разработчиков DVT: архитектура, локальное окружение, запуск сервисов,
Docker workflow, тестирование, расширение Node DSL и troubleshooting.

## Описание проекта

DVT состоит из нескольких backend-сервисов и общего Python-ядра в `src/`. Пользователь
проектирует граф из узлов в UI, Gateway сохраняет его в PostgreSQL, а затем запускает
исполнение через Orchestrator и Task Worker. Выполнение задач идет асинхронно через
Celery + Valkey, статусы и события пробрасываются обратно в UI по WebSocket.

### Основные возможности

- Визуальный редактор pipeline на основе узлов
- Распределенное выполнение задач через Celery workers
- Node DSL для расширения набора ETL-узлов
- Кэширование данных и метаданных между узлами
- Планировщик запуска проектов по cron
- Real-time мониторинг выполнения через WebSocket
- REST API и OpenAPI для управления проектами
- Расширения (`extensions/`) и инфраструктурные интеграции

## Текущая архитектура

### Сервисы

- **Gateway** (`services/gateway/`) — основной FastAPI API gateway. Отвечает за auth,
  проекты, граф, запуск задач, OpenAPI и WebSocket.
- **Orchestrator** (`services/orchestrator/`) — gRPC сервис оркестрации. Принимает
  внутренние задачи от Gateway, отслеживает heartbeat/telemetry воркеров и назначает
  задания в Celery queue.
- **Task Worker** (`services/task_worker/`) — Celery worker, который исполняет pipeline
  и публикует execution events, heartbeat и telemetry.
- **Project Scheduler** (`services/project_scheduler/`) — отдельный сервис cron-планировщика
  для регулярного запуска проектов.
- **Installation Manager** (`services/installation_manager/`) — независимый веб-мастер
  установки, обновления и восстановления с отдельным исполнителем и журналом операций.
- **migrate** (`services/gateway/migrate.py`) — одноразовая подготовка схемы БД и расширений
  из того же образа, что и Gateway. Compose ожидает её успешного завершения перед запуском
  зависимых сервисов приложения.
- **UI** (`services/ui/`) — Vite frontend с визуальным редактором узлов.
- **Proxy** (`services/proxy/`) — Nginx reverse proxy для выдачи UI и проксирования API.
- **Task Benchmarking** (`services/task_benchmarking/`) — benchmarking pipeline по времени
  и памяти.
- **Tester** (`services/tester/`) — CI helper образ для запуска тестов.

### Инфраструктура

- **PostgreSQL** — основная БД для проектов, графов, задач, расписаний и системных данных
- **Valkey** — Celery broker/result backend, Pub/Sub канал heartbeat и stream событий выполнения
- **Celery** — доставка задач от Orchestrator к Task Worker
- **gRPC** — межсервисное взаимодействие Gateway, Orchestrator и WS-forward каналов
- **WebSocket** — real-time доставка статусов и событий в UI
- **APScheduler** — cron-планирование запуска проектов

### Архитектурный поток выполнения

1. Пользователь изменяет граф проекта или запускает задачу через Gateway API.
2. Gateway читает `GraphNode` / `GraphEdge` из PostgreSQL и собирает исполняемый `Pipeline`.
3. Gateway формирует внутреннюю задачу и отправляет ее в Orchestrator по gRPC.
4. Orchestrator ставит задачу в pending queue и выбирает живой worker по heartbeat/telemetry.
5. Назначение задачи происходит через Celery очередь в Valkey.
6. Task Worker выполняет pipeline через `src.pipeline`, используя `src.node_dsl`,
   `src.nodes`, `src.caching`, `src.runtime` и другие общие модули.
7. Worker публикует heartbeat, execution events и telemetry через Valkey Pub/Sub и Stream.
8. Orchestrator обновляет статусы/метаданные и пересылает события в Gateway через WS-forward.
9. Gateway транслирует обновления в UI по WebSocket.

## Структура репозитория

```text
src/
├── node_dsl/         # Фреймворк для определения ETL-узлов
├── nodes/            # Реализации ETL-узлов
├── pipeline/         # Построение, валидация и выполнение pipeline
├── clients/          # Gateway / Orchestrator / Scheduler / WS-forward / external clients
├── crud/             # Операции чтения/записи в PostgreSQL
├── models/           # SQLModel модели домена и БД
├── schemas/          # Pydantic схемы HTTP / gRPC / event payloads
├── dto/              # DTO между слоями и сервисами
├── db/               # Настройка подключения к БД
├── caching/          # Кэширование промежуточных данных и индексов
├── infra/            # Infrastructure/use-case helpers вокруг задач и выполнения
├── managers/         # Сервисные менеджеры и orchestration helpers
├── runtime/          # Runtime утилиты и инфраструктурные каналы
├── extensions/       # Runtime расширений
├── logger/           # Логирование в stdout / БД / WebSocket
└── utils/            # Вспомогательные функции

core/                 # Общие низкоуровневые инфраструктурные примитивы
contracts/            # gRPC/protobuf контракты и сгенерированный код
migrations/           # Alembic миграции
scripts/              # Скрипты запуска сервисов, Docker и утилиты
services/             # Deployable сервисы и entrypoints
tests/                # Unit / integration / e2e тесты
docker/               # Compose-файлы для dev/test окружений
.codex/skills/         # Project skills для локальной разработки и диагностики
```

## Node DSL

Проект использует собственный DSL для описания ETL-узлов:

- `BaseNode` — базовый класс узла
- `InputField` / `OutputField` — декларативное описание входов и выходов
- автоматическая регистрация узлов через registry
- lifecycle выполнения через `execute()` / hooks / `process()`
- типизированные категории узлов: источники, трансформации, назначения, системные узлы

## Требования

- [uv](https://docs.astral.sh/uv/getting-started/installation/) для Python 3.13 на хосте
- На Linux для локального Python-окружения нужны компилятор C и заголовки PostgreSQL для
  сборки `psycopg2`, а также библиотека ODBC для загрузки `pyodbc`. На Debian и Ubuntu
  эти зависимости предоставляют пакеты `build-essential`, `libpq-dev` и `libodbc2`.
- Docker и Docker Compose
- Node.js 16+ для UI-сценариев
- PostgreSQL и Valkey (обычно поднимаются через Docker)

## Установка и окружение

### Canonical repository и UI submodule

Canonical Source of Truth для Backend — GitHub repository `Denvic-Tech/dvt`. Внутренние GitLab repositories являются CI/CD-инфраструктурой и зеркалами; доступ к ним для разработки и contribution не требуется.

Frontend подключён как pinned Git submodule `services/ui` из canonical GitHub repository `Denvic-Tech/dvt-ui`. Обычная инициализация использует зафиксированный Backend gitlink SHA:

```bash
git submodule update --init --recursive
```

Чтобы явно обновить локальный UI до актуального состояния его configured branch и смержить обновление в submodule worktree, используйте существующий developer workflow:

```bash
git submodule update --remote --merge services/ui
```

После этого новый UI gitlink нужно закоммитить вместе с Backend-изменением; release/build CI никогда не делает `--remote` и не подменяет pinned UI revision на `latest`.

### 1. Клонирование

```bash
git clone --recurse-submodules https://github.com/Denvic-Tech/dvt.git
cd dvt
```

### 2. Зависимости Python и gRPC-контракты

Выполните из корня репозитория. Команды одинаковы для Linux и PowerShell на Windows.
uv создаст `.venv` и при необходимости загрузит Python 3.13.

```shell
uv sync --locked
uv run --locked python -m contracts.tools.gen_protos
```

После настройки используйте `uv run --no-sync`. DVT устанавливает зависимости расширений
через `pip` в это же окружение, а `--no-sync` оставляет его текущий состав и версии пакетов.
При обновлении зависимостей в окружении с установленными расширениями команда
`uv sync --locked --inexact` сохраняет дополнительные пакеты и восстанавливает зафиксированные
версии общих зависимостей. После правок в `.proto` выполните
`uv run --no-sync python -m contracts.tools.gen_protos`.

Чтобы подключить Git-хуки после настройки окружения, выполните
`uv run --no-sync pre-commit install --hook-type pre-commit --hook-type commit-msg --hook-type pre-push`.

### 3. Минимальные переменные окружения

Локальные defaults уже зашиты в `config.py`, но обычно достаточно явно задать:

```bash
POSTGRES_HOST=127.0.0.1
POSTGRES_PORT=15433
POSTGRES_USER=postgres
POSTGRES_PASSWORD=postgres
POSTGRES_DB=DVT

VALKEY_HOST=127.0.0.1
VALKEY_PORT=16379
VALKEY_PASSWORD=valkeypass
VALKEY_DB=0

GATEWAY_HOST=127.0.0.1
GATEWAY_PORT=8200

ORCHESTRATOR_HOST=127.0.0.1
ORCHESTRATOR_PORT=8250

PROJECT_SCHEDULER_HOST=127.0.0.1
PROJECT_SCHEDULER_PORT=8201

GRPC_FORWARD_SERVICE_HOST=127.0.0.1
GRPC_FORWARD_SERVICE_PORT=45061
GRPC_FORWARD_SERVICE_TOKEN=secret-token-WS-FORWARD
```

`CELERY_BROKER_URL` и `CELERY_RESULT_BACKEND` по умолчанию собираются из `VALKEY_*`.
`CELERY_VISIBILITY_TIMEOUT_SEC` задаёт время ожидания подтверждения Celery-задачи и по
умолчанию равен `28800` секунд (8 часов). В Docker Compose параметр переопределяется через
`DVT_CELERY_VISIBILITY_TIMEOUT_SEC`. Значение должно с запасом превышать максимальную
длительность ETL-задачи. При жёстком падении worker большое значение может на это же время
задержать возврат неподтверждённой задачи в очередь.

В Docker Compose контейнеры `postgres` и `valkey` запускаются с `oom_score_adj: -500`: при
нехватке памяти на хосте ядро Linux сначала завершает другие процессы (например, процесс
пайплайна), а не хранилища. Это приоритет, а не лимит памяти. Значение переопределяется через
`DVT_STORE_OOM_SCORE_ADJ`; на rootless Docker, который не может понижать это значение, задайте
`DVT_STORE_OOM_SCORE_ADJ=0`.

MCP-сервер для AI-агентов обслуживает сам Gateway по адресу `/mcp`: отдельного контейнера,
профиля Compose и внутреннего секрета нет. По умолчанию MCP выключен; суперадминистратор
включает и выключает его в настройках (runtime-настройка `ai_mcp.enabled`) без перезапуска.

`DVT_AI_MCP_ENABLED=true` в окружении Gateway задаёт только начальное значение: оно
записывается один раз, если настройка ещё ни разу не сохранялась, и не перезаписывает
сохранённое значение. Эту переменную задаёт переключатель **Включить AI MCP** в мастере
установки.

Пока MCP выключен, `/mcp` отвечает `503` с кодом `AI_MCP_DISABLED`, а Gateway отклоняет
запросы MCP-токенов и подключения агентов с `503`. Контейнер `dvt-ai-mcp`, оставшийся от
прежней версии, удаляется однократным запуском `scripts/docker/deploy_dev.py` или
`scripts/docker/deploy_prod.py` с флагом `--remove-orphans`.

Production installer также генерирует отдельные JWT secrets и code hash salt для Gateway.

## Локальный запуск backend (без полного Docker-стека)

### 1. Поднять инфраструктуру

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  up -d postgres valkey
```

### 2. Подготовить БД и расширения

Из корня репозитория с тем же окружением БД, которое будет использовать Gateway, выполните:

```bash
uv run --no-sync python -m services.gateway.migrate
```

Команда ожидает PostgreSQL, применяет миграции ядра под advisory lock и готовит
установленные расширения. Затем можно запускать сервисы. В полном Compose-стеке
эту команду выполняет одноразовый сервис `migrate` из образа Gateway.

### 3. Запустить сервисы

Откройте несколько терминалов и запустите:

```bash
# Gateway
uv run --no-sync python -m scripts.services.run_gateway

# Orchestrator
uv run --no-sync python -m scripts.services.run_orchestrator

# Task Worker
uv run --no-sync python -m scripts.services.run_task_worker

# Project Scheduler
uv run --no-sync python -m scripts.services.run_project_scheduler
```

### 4. Локальные адреса

- Gateway API: `http://localhost:8200/api/docs`
- Project Scheduler API: `http://localhost:8201/docs`

### Масштабирование Task Worker

- Параллелизм управляется через `CELERY_WORKER_CONCURRENCY` и `TASK_WORKER_MAX_CONCURRENT`
- Имя очереди выполнения задаётся через `CELERY_TASKS_QUEUE`; STOP хранится в lifecycle PostgreSQL.
- В Docker можно поднять несколько воркеров:

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  up --scale task-worker=3 task-worker
```

## Изменение версии DVT

Команда `bump` входит в группу зависимостей `dev`. В новом окружении её устанавливает
`uv sync --locked`. После обновления существующего окружения выполните
`uv sync --locked --inexact`, чтобы сохранить дополнительные пакеты расширений.
На Linux и Windows команды выполняются из корня репозитория.

```shell
git fetch --tags
uv run bump --help
uv run --no-sync bump rc --dry-run
uv run --no-sync bump rc
```

Для стабильной версии доступны `major`, `minor` и `patch`. Добавьте `--rc`, чтобы начать
цикл кандидатов, например `uv run bump minor --rc`. Во время цикла `uv run bump rc`
повышает номер кандидата, а `uv run bump stable` завершает цикл.

Параметр `--no-sync` перед `bump` отключает предварительную синхронизацию окружения
и файла блокировки. Параметр `--dry-run` после операции показывает будущую версию.
Команда проверяет локальные теги. После успешной проверки в терминале она предложит
создать коммит только для `pyproject.toml` и `uv.lock`. Для подтверждения введите `y`.
Enter оставляет изменения без коммита. Остальные подготовленные изменения сохраняются в индексе.

- `uv run bump rc --commit` создаёт коммит без запроса подтверждения, в том числе в CI.
- `uv run bump rc --no-commit` оставляет изменения для ручной проверки.
- По умолчанию в CI и при перенаправлении ввода или вывода запрос пропускается.
  В режиме `--dry-run` коммит не создаётся.

Если один из файлов уже изменён, команда по умолчанию пропустит предложение коммита,
а с `--commit` остановится до повышения версии. Если во время подтверждения файлы изменились
или Git отклонил коммит, проверьте изменения и создайте коммит вручную. Повторный запуск
`bump` снова повысит версию. Создание тега и отправка изменений остаются ручными.

## Release Docker images

Официальные release-образы собираются в CI через Docker Buildx Bake ровно один раз под pipeline-specific candidate tag. После push CI фиксирует digest каждого candidate image; integration tests загружают backend candidates по immutable `@sha256` refs, а promotion использует сохранённые протестированные digest'ы, а не изменяемый candidate tag. После тестов те же remote manifests без пересборки получают version tag, а stable release дополнительно получает `latest`. Compose-файлы остаются источником build definitions, а `docker/docker-bake.release.hcl` задаёт release group, registry и candidate tagging policy для `cr.distribution.denvic.tech/dvt/*`.

Локальная production-like сборка через Compose по-прежнему поддерживает `UI_BUILD_CONTEXT`, поэтому UI можно собирать из отдельного checkout с незапушенными изменениями. Официальный candidate Bake всегда принудительно использует pinned Git submodule `services/ui` и `VITE_API_BASE_URL=/api`.

### Подписанный релиз и проверка установщика

`scripts/release/build_manifest.py` формирует подписанный манифест из точной ревизии
Backend. Он фиксирует версию из `pyproject.toml`, SHA Backend и UI gitlink, целевую
Alembic-ревизию, совместимые исходные версии, требования к хосту и digest образов.
Compose и `host_bootstrap.py` берутся из той же ревизии и публикуются как артефакты
с закреплёнными размером и SHA-256. Gateway и `migrate` используют один образ.
Установщик выбирает готовый релиз из подписанного каталога и проверяет комплект
перед изменением экземпляра.

Для проверки изменений используйте сценарий, затронутый правкой.

| Сценарий | Средство и результат |
| --- | --- |
| Контракты и отдельные шаги | Существующие тесты в `tests/unit/services/installation_manager/`, `tests/unit/services/gateway/` и `tests/unit/scripts/release/` |
| Чистая установка | [test_install_candidate.py](../scripts/release/test_install_candidate.py) проверяет точный подписанный комплект в отдельном Docker daemon, готовность и первый вход, затем выдаёт install E2E receipt |
| Обновление старого экземпляра | [test_legacy_update.py](../scripts/release/test_legacy_update.py) проверяет исходную версию, обновление через старый UI, сохранение ID экземпляра, проекта и числа воркеров, затем выполняет сохранённый проект |
| Матрица приёмки на ВМ | [acceptance.py](../scripts/release/acceptance.py) создаёт шаблон AT-01–AT-13 и проверяет собранные свидетельства для точного digest манифеста |

Сценарии Docker требуют хоста с поддержкой привилегированного временного daemon.
Для проверки старого обновления укажите поддерживаемую исходную версию
(`--source`), точную стабильную цель или `latest` (`--target`), ожидаемые итоговые
версию и ревизию (`--expected-version`, `--revision`), доступный из daemon raw origin
и закреплённый тестовый образ Docker (`--raw-origin`, `--dind-image`).
Аргументы каждого инструмента доступны через
`uv run --no-sync python -m scripts.release.<имя_модуля> --help`.

## Установка и обновление экземпляра заказчика

Публичная команда, параметры адресов и первый вход описаны в
[руководстве оператора](../services/installation_manager/customer_installation.md).
Онлайн-путь использует Linux amd64, локальные Docker и Compose и systemd для службы
продолжения. Приёмочная матрица включает Debian 13 и Ubuntu 24.04 LTS.
Выбор онлайн-релиза учитывает платформу и требования комплекта независимо от имени
и версии дистрибутива. Для автоматической установки Docker через APT нужны данные
репозитория Docker для ОС хоста. Офлайн-профили включают собственный набор пакетов
для заявленной ОС.

Суперадминистратор готовит обновление через **Профиль → Обновление DVT**.
Независимый мастер и отдельный исполнитель продолжают операцию при остановке
основного приложения. Журнал `.installation-state/journal.sqlite3` хранит ID,
выбранный комплект и подтверждённые шаги. PostgreSQL хранит состояние допуска задач
и подтверждения миграции.

Подготовка проверяет подписи, digest, совместимость, место и образы при работающем
приложении. После подтверждения обслуживания исполнитель закрывает приём новых
запусков, дожидается завершения принятых задач, останавливает писателей, создаёт
проверенную копию, выполняет миграцию и проверяет весь комплект. Приём открывается
после подтверждения готовности. Доступные действия продолжения зависят от сохранённой
стадии операции.

Для прежнего менеджера в `1.22.0`, `1.23.0` и `1.24.0-rc1`–`rc12` предусмотрен
переход через базовый комплект `1.24.0` с проверкой фактической ревизии БД.
При выборе более поздней стабильной версии менеджер сохраняет маршрут следующих
переходов и исходный ID для оператора.

Подробные процедуры приведены в руководствах по
[обслуживанию и копии](../services/installation_manager/maintenance_backup.md),
[применению релиза](../services/installation_manager/migration_apply.md),
[восстановлению](../services/installation_manager/recovery.md)
и [офлайн-поставке](../scripts/offline/README.md).

## Запуск в Docker

### Полный dev-стек

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  up --build
```

Фоновый запуск:

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  up -d --build
```

Логи:

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  logs -f
```

Остановка:

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  down
```

### Доступные endpoints в Docker dev

- UI: `http://localhost:81`
- Gateway API: `http://localhost:8001/api/docs`
- Project Scheduler API: `http://localhost:8002/docs`
- Proxy: `http://localhost:80`

### Поднять только часть стека

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  up gateway orchestrator task-worker
```

## Работа с БД

### Миграции

```bash
# Применить миграции ядра и подготовить расширения
uv run --no-sync python -m services.gateway.migrate

# Создать новую миграцию ядра
uv run --no-sync python -m alembic revision --autogenerate -m "Add new table"
```

## Тестирование

### Локальный запуск

```bash
# Все тесты
uv run --no-sync python -m pytest

# Только unit
uv run --no-sync python -m pytest tests/unit

# Только integration
uv run --no-sync python -m pytest tests/integration

# По ключевому слову
uv run --no-sync python -m pytest -k "test_node_execution"
```

### Dockerized тесты

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  -f docker/docker-compose.tests.yaml \
  --profile testing up tester_unit
```

Или через проектные скрипты:

```bash
uv run --no-sync python -m scripts.docker.unit_tests
uv run --no-sync python -m scripts.docker.integration_tests
uv run --no-sync python -m scripts.docker.e2e_tests
```

Юнит-тесты запускаются только из `tests/unit`, без установки и подключения расширений.
Для выборочного запуска передайте путь внутри `tests/unit` первым аргументом
`unit_tests.py`; остальные аргументы передаются в pytest.

Для интеграционных тестов скрипт собирает четыре сервиса и тестовый образ
из групп одного `uv.lock` и сверяет версии общих пакетов. По умолчанию
`DVT_TEST_GROUP=all`. Для запуска частями укажите `main` (без Oracle) и
`oracle` в двух последовательных запусках. Тесты FTP занимают порты
21000–21010. Для параллельных запусков нужны разные Docker-демоны.
Результаты сохраняются в `tmp/integration/dev-<группа>/`, включая JUnit,
список тестов, журнал выполнения, версии пакетов и минимум свободного места.

Для проверки после развёртывания запустите `scripts/docker/build_prod_integration.py`,
затем `scripts/docker/integration_tests_postdeploy.py` на том же Docker-демоне.
Скрипт устанавливает совместимые пакеты в отдельном тестовом контейнере.
Встроенные в пакеты тесты запускаются только при явном выборе расширения
или при `DVT_INCLUDE_EXTENSION_TESTS=true`. В `DVT_EXPECTED_EXTENSIONS` и
`DVT_EXPECTED_EXTENSION_SUITES` перечислите ожидаемые имена через пробел.
Для проверки точного числа тестов укажите имя с количеством, например
`sample=12`. Установщик отклоняет несовместимые версии и попытки заместить существующие
модули Python. Пакет с конфликтующими зависимостями нужно пересобрать.

### Benchmarking

Перед экспериментами прочитайте `services/task_benchmarking/README.md`.

## Создание новых узлов

Built-in узел создаётся как отдельный package:

```text
src/nodes/<category>/<node_package>/
├── __init__.py
├── node.py
├── node.yaml
├── README.md       # optional, English
└── README.ru.md    # optional
```

1. В `node.yaml` укажите `schema_version: 1`.
2. Реализуйте ровно один регистрируемый класс узла в package и унаследуйтесь от подходящего базового класса (`DFOutputBaseNode`, `SqlConnectionOutputBaseNode` и т.д.).
3. В `__init__.py` экспортируйте публичный класс и назначьте его в `NODE_CLASS`.
4. Метаданные узла (`TITLE`, `CATEGORY`, `DESCRIPTION`, `TYPE`, `TAGS`, inputs/outputs) оставляйте в Node DSL/class, а не дублируйте в manifest.
5. Общий helper-код категории размещайте в `src/nodes/<category>/_shared/`; category `__init__.py` не должен импортировать узлы.
6. При необходимости colocate документацию в `README.md` и `README.ru.md`.
7. Обновите локализацию и проверьте регистрацию узла.

## Troubleshooting

### Проблемы с PostgreSQL

- Проверьте, что контейнер БД запущен:

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  ps postgres
```

- Проверьте `POSTGRES_*` в `.env`
- Локально defaults используют порт `15433`, а не `5432`

### Проблемы с Valkey / Celery

- Проверьте, что `valkey` запущен и отвечает на `PING`
- Проверьте `VALKEY_HOST`, `VALKEY_PORT`, `VALKEY_PASSWORD`, `VALKEY_DB`
- Если задачи не назначаются, проверьте:
  - запущен ли `orchestrator`
  - запущен ли `task_worker`
  - публикуются ли heartbeat/event сообщения
  - совпадает ли `CELERY_TASKS_QUEUE` у orchestrator и worker

### Ошибки миграций

Для локальной диагностики с тем же окружением БД проверьте ревизию и историю:

```bash
uv run --no-sync python -m alembic current
uv run --no-sync python -m alembic history
```

После устранения причины повторите `services.gateway.migrate`.

В управляемом экземпляре откройте журнал и скачайте диагностику по исходному ID
операции. Исполнитель сверяет реальную ревизию БД, активный мигратор и сохранённые
подтверждения. До начала миграции возможен проверенный возврат к исходному комплекту.
Для восстановления данных подтвердите digest копии и её время, затем пройдите
проверку и возобновление через мастер. Доступные действия и команды приведены
в [руководстве по восстановлению](../services/installation_manager/recovery.md).

### Очистка Docker volumes

```bash
docker compose --project-directory . \
  -f docker/docker-compose.base.yaml \
  -f docker/docker-compose.dev.yaml \
  down -v
```

## Дополнительные материалы

- [Установка и обновление](../services/installation_manager/customer_installation.md) — публичный вход и действия оператора
- [Каталог релизов](../services/installation_manager/release_catalog.md) — выбор версии, доверие и сохранённый каталог
- [Подготовка релиза](../services/installation_manager/verified_staging.md) — pin, образы и ресурсы хоста
- [Частная проверка установщика](../services/installation_manager/bootstrap_candidate.md) — bootstrap и локальные образы
- [`../AGENTS.md`](../AGENTS.md) — инструкции для coding agents и описание сервисов
- `services/task_benchmarking/README.md` — benchmarking workflow
- `docs/` — дополнительная документация (эта директория)
- `contracts/` — gRPC/protobuf контракты

## Поддержка

Если поведение README расходится с фактическим кодом или compose-конфигурацией, ориентируйтесь
на `services/*`, `scripts/services/*`, `docker/docker-compose.*.yaml` и `AGENTS.md`: они отражают
текущее состояние системы точнее, чем устаревшие заметки в старых разделах документации.
