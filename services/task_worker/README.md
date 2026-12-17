# Task Worker

## Назначение
`task_worker` выполняет ETL-задачи пайплайна. Задачи приходят через Celery + Valkey, а STOP
наблюдается по authoritative marker PostgreSQL. HTTP API больше не используется — сервис работает как фоновой исполнитель
и отправляет heartbeat и события.

Сервис запускается одним Celery воркером с одним execution slot. В production/Linux используется
`prefork`: MainProcess один раз прогревает built-in/extension runtime, а каждый Celery task выполняется
в отдельном child-процессе, который после задачи завершается. Это оставляет task-scoped cleanup основным
логическим cleanup-механизмом, но дополнительно гарантирует возврат ОС памяти, файловых дескрипторов и
состояния native-библиотек между pipeline execution.

На native Windows для локальной разработки по умолчанию используется `solo`, поскольку Celery prefork
на Windows работает через `spawn` и не является поддерживаемым production-equivalent режимом. В `solo`
нет отдельного execution child, поэтому process isolation и принудительный `HARD_STOP` выполняемой задачи
не эквивалентны production. Для проверки recycling/HARD_STOP следует запускать Task Worker в Docker/Linux.

## Взаимодействие с другими сервисами
- Gateway (`services/gateway`):
  - Используется `GatewayClient` для взаимодействия с gateway API.
  - Логи могут пересылаться в WebSocket через gRPC forward.
- Orchestrator/Scheduler:
  - Должны отправлять задания в Celery очередь `CELERY_TASKS_QUEUE`.
  - Orchestrator сохраняет STOP в lifecycle задачи; worker наблюдает marker и останавливается cooperative.
  - Heartbeat публикуется в Valkey канал `CELERY_HEARTBEAT_CHANNEL`.
- Store/Index Store:
  - Используются gRPC клиенты из `services/task_worker/helpers` и `services/task_worker/deps`.
- PostgreSQL:
  - Authoritative lifecycle читается/изменяется через `src/modules/task_execution`.
- Valkey:
  - Используется как брокер Celery и как канал для heartbeat.
- gRPC WS forward:
  - Используется для логирования в WebSocket (если `LOG_TO_WS=true`).

## Поток обработки задач
1) Производитель кладет задание в очередь `CELERY_TASKS_QUEUE`.
2) Celery worker получает задание `task_worker.handle_task`.
3) Статус задачи меняется на STARTED в БД.
4) В Linux/prefork задание выполняется в отдельном Celery worker child-процессе.
5) После завершения Celery task child завершается (`max_tasks_per_child=1`), а MainProcess создаёт свежий
   child из уже прогретого runtime для следующей задачи.
6) Прогресс и статус отправляются через WS forward (если разрешено), а результат фиксируется в БД.

Built-in ноды и актуальные extensions загружаются в prefork MainProcess до создания pool, поэтому обычная
смена child не требует полного импорта всех нод перед каждой задачей. Если child замечает новую generation
расширений, он обновляет runtime для текущей задачи и просит MainProcess безопасно обновить warm template:
приём task/deps очередей приостанавливается, текущая работа дренируется, pool временно уменьшается до `0`,
parent обновляет registries, после чего единственный execution slot восстанавливается и очереди возобновляются.

Обновлением управляет `extension_refresh.py`. Перед `shrink` контроллер ждёт
`WORKER_UP`: до этого ребёнок ещё может использовать унаследованный обработчик SIGTERM
родителя и не завершиться по сигналу. После выхода контроллер ждёт полного удаления ребёнка
из пула, асинхронно загружает registry, создаёт новый слот и возвращает подписки только после
его готовности. Celery event loop продолжает работать во время загрузки.
Выбор очередей также восстанавливается для последующих reconnect; QoS не меняется при
временном уменьшении пула, поскольку итоговая concurrency остаётся равной `1`.

Ожидание готовности ребёнка ограничено 30 секундами, загрузка registry — 60 секундами.
Если простаивающий ребёнок не вышел за 10 секунд после `shrink`, контроллер отправляет ему
SIGKILL и ждёт удаления ещё 5 секунд. Таймауты восстановления не прерывают активный запрос,
включая его result/ack обработку. Если после завершения задачи refresh нельзя безопасно
закончить, процесс выходит с кодом `70`; production Compose перезапускает контейнер по
`restart: unless-stopped`. Такой выход обходит graceful async cleanup, поскольку зависший
импорт ещё может занимать async runner или менять registry: создавать ребёнка из такого
состояния нельзя.

STOP не проходит через очередь Celery: после текущей node worker видит `CANCEL_REQUESTED` и не запускает следующую.

## Task duration and worker changes

`runtime.max_task_duration_sec` is a positive number of seconds or null (unlimited).
The worker reads it before claiming each task. The claim stores `tasks.started_at` and
`tasks.deadline_at` together, so queue time is excluded and later edits leave the
deadline unchanged. Extension preparation counts toward the limit. The worker requests
cooperative cancellation at the deadline. The Orchestrator also checks stored deadlines
after a restart or while the execution process is blocked. It escalates after
`TASK_STOP_GRACE_PERIOD_SEC`. A timeout ends as `ERROR` with reason `TASK_TIMEOUT` and
uses the ordinary scheduled retry policy. A user stop already recorded before the timer
fires keeps its reason.

Before a reduction or replacement, the Installation Manager pauses new root starts in
`task_admission_control`. Previously prepared roots, queued tasks, verified nested
submissions and extension installs can finish. The scheduler records new occurrences
under its usual no-overlap rule and defers their execution. The manager waits for
terminal writes, dependency installations and idle workers. Cancelling the wait
reopens admission without stopping a task. After switching workers, the manager checks
the registered workers against the running containers before reopening admission.

## MainProcess supervisor
In `prefork` mode the MainProcess keeps its own record of the running request (`supervisor.py`)
and shares no lock with the execution process (child). A request is marked busy in Celery's
`on_accepted` hook (for any task, including an extension dependency install); `active_task_id`
appears after the claim in PostgreSQL. The child reports its claim, the end of the task and a
result it could not write as short JSON records (up to 4096 bytes) through a pipe created before
the pool starts. A separate thread, `task-worker-supervisor`, reads the records. It has its own
event loop, its own PostgreSQL connection (`NullPool`; connect, statement and lock timeouts; TCP
keepalive and `tcp_user_timeout`) and its own Valkey client; it does not use the shared engine,
`AsyncSessionLocal` or the shared event client.

The final state of a task is written by the function in `final_write.py`; both the child and the
supervisor call it with their own dependencies. The child makes up to three attempts (pauses of 1
and 2 seconds; an attempt is cancelled after 15 seconds, but closing a broken connection can take
longer). An attempt that failed may still have committed, so when `finalize` rejects a later
attempt, the task row is checked and the result counts as written if the row already holds the
intended status. If PostgreSQL never answered, the child hands the result to the supervisor (an
`intent` record) and ends the task; a successful task is never written as `ERROR` with a database
error text. The supervisor repeats the write (an attempt is cancelled after 15 seconds; its TCP
settings drop a silent connection after about 15 seconds; pauses from 1 to 10 seconds) until
PostgreSQL answers, then sends the terminal event. A failure to clear the changed-node marks
after `SUCCESS` is only logged and does not prevent the event.

If the child dies uncleanly, the worker stops taking tasks at once and publishes its heartbeat
without a free slot. An unclean death is a `WorkerLostError` (for example a kernel SIGKILL), and
also `Terminated` after a revoke-terminate (STOP/HARD_STOP by SIGTERM) if the Celery task function
did not reach the end of its `finally`: the Orchestrator repeats SIGTERM, and a repeated signal or
an OOM kill ends the process in the middle of its cleanup. For `WorkerLostError` the supervisor
writes `WORKER_LOST` for the task, or `OOM_GUARD` after a kernel memory kill (see "Memory"
below), and sends the event, retrying without a time limit while the database is unavailable;
the write is fenced on this worker's id, so a row another worker owns is left unchanged; for `Terminated` the final state
is left to the Orchestrator. When every write has been answered, no request runs and Celery holds
no request, the process writes one line to stderr and exits with code `70`;
`restart: unless-stopped` starts a clean container. Reason: the dead child may have left locks
held that it shares with the MainProcess (the log bridge queue, loguru handlers with
`enqueue=True`). For the same reason the supervisor thread writes only to stderr after an unclean
death, and the child removes, at its start, the inherited loguru handlers that write to
MainProcess queues and logs through the bridge. A SIGTERM after which the task finished its
`finally` normally is not an unclean death. If the supervisor cannot be built or started, the
worker exits with code `70` at start. If an extension refresh fails while the supervisor still
owes a final write, the worker closes in the same way and exits only after that write.

Limit: on a normal container stop (warm shutdown) or a death of the MainProcess itself, a result
handed to the supervisor and not yet written is lost; the Orchestrator then finalizes that task
as `WORKER_LOST`.

On native Windows (`solo`) there is no supervisor: a result that could not be written is lost,
and a lost process is not written as `WORKER_LOST`.

## Memory
At start the prefork MainProcess checks which memory counters its cgroup offers (`memory_probe.py`:
cgroup v2, cgroup v1 or none) and logs one line with the version and the memory limit. Inside a
container `/sys/fs/cgroup` is the container's own cgroup.

- **Peak per task (`memory_peak_bytes`).** A sampler thread in the MainProcess
  (`task-worker-memory-sampler`, `memory_sampler.py`) reads the working memory every 100 ms while a
  request runs: usage minus the file cache (`memory.current` minus `active_file` and
  `inactive_file` on cgroup v2; the `total_*` counters on cgroup v1). The value is the peak of the
  **whole worker container** during the task, including the MainProcess, not of the pipeline alone;
  a spike shorter than 100 ms can be missed. The MainProcess publishes the running request's peak
  in a small shared memory block created before the pool forks; the execution process only reads
  it and stores it with its own final write. The supervisor stores the peak it sampled when it
  writes a handed-over result or a lost process. The field is null when the cgroup has no memory
  counters (for example a bare host or native Windows) or when someone other than this worker
  finalized the task (for example the Orchestrator after a stop). Sampling is diagnostic: if it
  cannot start, the worker logs it and runs without peaks.
- **Kernel memory kill.** The execution process sets its `oom_score_adj` to 1000 at start, so the
  kernel's OOM killer takes it before the MainProcess, PostgreSQL or Valkey. The MainProcess reads
  the cgroup's kill counters when a request is accepted and again when its process is lost. If the
  process died from SIGKILL and the `oom_kill` counter rose, the task ends `ERROR` with reason
  `OOM_GUARD` and a `termination_detail`: mechanism `kernel`; scope `container` when the
  container's own limit was hit (the `oom` counter rose too) or `host` when the whole host ran out
  (it did not); `memory_bytes` is the highest working memory of the worker container during the
  task and `memory_limit_bytes` the container's limit (null when unlimited). Otherwise the task ends `WORKER_LOST` as before. Like any unclean death, a kernel
  memory kill still makes the worker restart after the final state is written.
- **cgroup v1** is observe-only: peaks are recorded and a memory kill is attributed, but without a
  scope (v1 has no limit-hit counter).
- **Known limit:** attribution uses the counters and the kill signal only. If the kernel killed a
  grandchild process earlier in the task and the execution process is later killed by a SIGKILL
  from someone else, the task is still reported as a memory kill.

## Heartbeat
Celery worker регулярно публикует heartbeat в Valkey канал `CELERY_HEARTBEAT_CHANNEL`.
Формат payload соответствует `src/modules/task_execution/infra/transport/worker_heartbeat.py` и сериализуется в JSON.
Свободный слот публикуется только при готовом соединении с брокером, обеих подписках,
готовом execution child и отсутствии refresh. Отсутствие активной задачи само по себе
не означает готовность воркера.
A worker that is closing after an unclean death of its execution process publishes no free slot
either. The worker is busy from the moment Celery hands a request to the child (including an
extension dependency install); `active_task_id` is set only after the task is claimed in
PostgreSQL.

Read-only Celery inspect-команда `dvt_runtime_state` возвращает готовность и подписки,
этап refresh, категорию отказа, целевой размер пула, число запросов и PID/готовность детей,
а также имена расширений, зависимости которых не удалось установить в этом контейнере.
Payload задач, конфигурация подключений и секреты в ответ не входят.

Зависимости расширений воркер устанавливает по одному расширению и только при изменении
его установки; отключённые расширения пропускаются. Расширение, зависимости которого не
установились в этом контейнере, не загружается в registry этого воркера и не меняет общую
запись расширения. Ошибкой завершается только задача, которой это расширение нужно; для такой
задачи установка повторяется. Если общая запись расширения ещё в статусе `INSTALLING`,
воркер завершает установку сам: переводит её в `READY` или в `ERROR` с текстом ошибки.

Регрессии `tests/integration/services/task_worker/test_extension_refresh_prefork.py`
запускают настоящий Linux prefork в изолированных процессах с memory transport:
два окна раннего SIGTERM и ребёнок, игнорирующий SIGTERM. Каждый сценарий проверяет
возврат подписок и выполнение следующего pool job. Внешние БД/брокер для них не нужны;
полный dispatch и загрузка расширений проверяются существующим Docker integration suite.
`test_supervisor_prefork.py` kills a running child with SIGKILL in the same way and checks that
the worker takes no new task, writes the final state of the lost task and only then calls the
exit. A second scenario checks revoke-terminate: a single SIGTERM whose `finally` completes does
not close the worker, and a SIGKILL in the middle of a slow `finally` closes it without a
`WORKER_LOST` write.

## Конфигурация
Основные переменные окружения (см. `config.py`/`config_prod.py`):
- `VALKEY_HOST`, `VALKEY_PORT`, `VALKEY_PASSWORD`, `VALKEY_DB`.
- `CELERY_BROKER_URL` - URL брокера Valkey.
- `CELERY_RESULT_BACKEND` - backend Celery (по умолчанию равен брокеру).
- `CELERY_VISIBILITY_TIMEOUT_SEC` - время ожидания подтверждения задачи до повторной доставки;
  по умолчанию `28800` секунд (8 часов), должно превышать максимальную длительность задачи.
- `CELERY_TASKS_QUEUE` - очередь для задач выполнения.
- `CELERY_HEARTBEAT_CHANNEL` - Valkey канал для heartbeat.
- `CELERY_WORKER_CONCURRENCY` - конкуррентность воркера; для Task Worker обязана быть `1`.
- `CELERY_WORKER_POOL` - execution pool; default `prefork` на Linux и `solo` на native Windows.
- `CELERY_WORKER_MAX_TASKS_PER_CHILD` - для `prefork` default `1`: execution child перерабатывается после
  каждой Celery task. Значение можно увеличить как осознанный performance/isolation trade-off.
- `CELERY_WORKER_MAX_MEMORY_PER_CHILD` - дополнительный memory-based safety net для prefork.
- `CELERY_WORKER_PREFETCH_MULTIPLIER`, `CELERY_TASK_ACKS_LATE`, `CELERY_TASK_REJECT_ON_WORKER_LOST`.

Увеличение `CELERY_VISIBILITY_TIMEOUT_SEC` предотвращает повторную доставку долгих задач,
но при жёстком падении worker может на это же время задержать их возврат в очередь.

Также используются общие настройки:
- `TASK_WORKER_MAX_CONCURRENT`, `TASK_WORKER_HEARTBEAT_INTERVAL`.
- `LOG_LEVEL`, `LOG_TO_WS`, `LOG_TO_DB`, `GATEWAY_URL`.
- `POSTGRES_*`, `STORE_*`, `INDEX_STORE_*`, `GRPC_FORWARD_*`.

## Запуск

Выполните [настройку Python-окружения](../../docs/DEVELOPMENT.ru.md#2-зависимости-python-и-grpc-контракты)
и запустите один воркер из корня репозитория. Флаг `--no-sync` сохраняет версии пакетов,
которые воркер устанавливает в окружение во время работы.

```shell
uv run --no-sync python -m scripts.services.run_task_worker
```

Для вызова CLI Celery напрямую используйте следующую команду.

```shell
uv run --no-sync python -m celery -A services.task_worker.celery_app worker -Q tasks.worker,tasks.deps
```

## Чем отличается от старого `task_worker`
- Вместо Kafka/Redpanda используется Celery + Valkey.
- Heartbeat публикуется в Valkey канал `CELERY_HEARTBEAT_CHANNEL`, а не в Kafka топик.
- Обработка задач вынесена в Celery task `task_worker.handle_task`.
- Не используется FastStream/Kafka Router; HTTP API удален.

## Формат сообщений
Задание (`task_worker.handle_task`) принимает JSON, совместимый со схемой
`src/schemas/internal/task.py::TaskInternal`.
