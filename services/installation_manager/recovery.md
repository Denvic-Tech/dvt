# Продолжение и восстановление DVT

## Действия по ID

Защищённый мастер показывает доступные действия в сохранённой операции. Сохраните
исходный ID, скачайте диагностику и продолжайте по этому ID. Для экземпляра,
созданного публичной командой, используйте сохранённый launcher.

```sh
sudo /bin/sh /var/lib/dvt/.bootstrap/host-launch.sh resume /var/lib/dvt
sudo /bin/sh /var/lib/dvt/.bootstrap/host-launch.sh recover-manager /var/lib/dvt \
  --operation-id "$OPERATION_ID"
```

Подставьте фактический каталог экземпляра. Для ранее созданных экземпляров и
офлайн-поставок CLI из `.bootstrap/host_bootstrap.py` принимает те же ID и использует
тот же исполнитель и блокировку.
На подготовке можно отменить операцию без остановки действующего комплекта. Повтор подготовки
использует `VerifiedStaging.prepare` с тем же закреплённым манифестом. Если до подготовки
первой онлайн-установки пропал bootstrap-мастер и проект пуст, повтор bootstrap или хостовый
`resume` поднимает последний подтверждённый образ. Подготовка продолжится с прежним ID
после проверки исходного digest. В незамороженном окне можно продлить ожидание или
отложить обслуживание.

После проверенной копии и до появления контекста миграции `return-to-source --operation-id ID`
возвращает прежние процессы. Исполнитель проверяет рабочий Compose, реальные ID контейнеров,
образы, ревизию, идентификатор PostgreSQL и копию. Gate остаётся замороженным, пока прежние
приложение и его публичный URL не подтвердят готовность. Открытие gate и запись о возврате
совершаются одной транзакцией. Операция заканчивается отменой, прошлые записи остаются в журнале.

После обрыва миграции исполнитель проверяет фактическую ревизию, активный контейнер и
advisory lock PostgreSQL. Он различает начало, незавершённый результат, завершённую core
транзакцию и подтверждённую целевую схему. При наличии `done` продолжает запуск закреплённого
целевого комплекта. При необъяснимой ревизии нужен подтверждённый сценарий восстановления.
Более ранний релиз отклоняется на обычной подготовке обновления.

Действие `recover-manager --operation-id ID` на хосте может вернуть прежний совместимый образ
мастера отдельно от состояния приложения и PostgreSQL. Оно подтверждает тот же адрес,
порт, экземпляр, журнал и ID операции по сохранённому HTTP- или HTTPS-адресу.

Защищённый `GET /api/operations/{id}/diagnostics` возвращает сведения об операции, ранее
сохранённый отказ, последнюю наблюдённую версию Compose, состояния ролей, digest, ревизии
из журнала, свободное место и inode по назначению файловых систем и ограниченную страницу
структурированных событий. Содержимое Compose, `.env`, произвольный Docker stdout и данные
аутентификации не включаются. Наблюдение содержит время съёма.

## Переход из прежнего менеджера

Для DVT `1.22.0`, `1.23.0` и `1.24.0-rc1`–`rc12` со старым менеджером
обновление запускается в профиле через точную стабильную версию или `latest`.
Менеджер проверяет версию и фактическую ревизию PostgreSQL, принимает экземпляр
на базовый комплект `1.24.0`, затем продолжает закреплённый маршрут к выбранной цели.
Оператор получает результат по исходному ID. Поддерживаются следующие пары.

| Исходная версия | Ревизия БД |
| --- | --- |
| `1.22.0` | `0061` |
| `1.23.0` | `0063` |
| `1.24.0-rc1` | `0065` |
| `1.24.0-rc2` | `0068` |
| `1.24.0-rc3` | `0069` |
| `1.24.0-rc4` | `0070` |
| `1.24.0-rc5` | `0063` |
| `1.24.0-rc6`–`rc12` | `0070` |

Проверки также учитывают реальные контейнеры, исходный Compose, конфигурацию,
локальный PostgreSQL и сохранённую копию. Для несовпадающей схемы или изменённой
инфраструктуры требуется отдельный план перехода.
[Действия в старом UI](customer_installation.md)

## Ручное обследование и принятие старого bootstrap

Сначала запустите только наблюдение на Linux с локальным Docker. Доверенный список predecessor
описывает полный набор **активных** ролей с registry digest и ожидаемую Alembic-ревизию для
каждой утверждённой версии.

```sh
sudo env PYTHONPATH="$DVT_CHECKOUT" "$DVT_VENV/bin/python" \
  -m services.installation_manager.application.legacy_transition \
  --dir "$DVT_DATA" --project "$DVT_PROJECT" --predecessors "$APPROVED_PREDECESSORS"
```

Формат JSON — `{"format_version":1,"predecessors":[{"version":"…","revision":"…","images":{…}}]}`.
Проверка читает Docker labels, действительные image IDs и `RepoDigests`, рабочие Compose и
`.env`, а также ревизию из PostgreSQL. `DVT_VERSION` из `.env` только сравнивается с
наблюдаемой версией. Отчёт показывает привязки TCP, имена сетей, относительные bind-каталоги,
реплики и расхождения. Для выбора маршрута дополнительно передайте
`--target-manifest`, `--target-digest`, `--target-release` и `--trust`.

`application.legacy_adopt` — отдельный opt-in для старого bootstrap, который уже запускает
образа с admission v1 из известного совместимого комплекта. Команда проверяет подписи и pin
исходного и целевого комплектов, сверяет подписанный исходный Compose, фактический gate и
версию. Подготовленная host-конфигурация указывает тот же UUID из `installation/instance_id`,
каталог, проект, localhost bind, публичный origin, Docker backing directories и закреплённые
образы `manager`, `candidate`, `executor`. TLS-каталог содержит `ca.pem`, `cert.pem`,
`key.pem` для localhost. Сторонние сети/профили вне подписанного комплекта не переносятся.

```sh
sudo env PYTHONPATH="$DVT_CHECKOUT" "$DVT_VENV/bin/python" \
  -m services.installation_manager.application.legacy_adopt \
  --dir "$DVT_DATA" --bootstrap-config "$HOST_CONFIG" --tls-dir "$TLS_DIR" \
  --predecessors "$APPROVED_PREDECESSORS" --trust "$TRUST" \
  --source-manifest "$SOURCE_MANIFEST" --source-digest "$SOURCE_DIGEST" \
  --source-release "$SOURCE_RELEASE" \
  --target-manifest "$TARGET_MANIFEST" --target-digest "$TARGET_DIGEST" \
  --target-release "$TARGET_RELEASE"
```

Операция заменяет только веб-мастер, проверяет его ответ с тем же ID и сохраняет подтверждённый
исходный комплект. При недоступности нового веб-мастера возвращается старый контроллер,
а продолжение идёт через `legacy_adopt --dir "$DVT_DATA" --resume "$OPERATION_ID"`.
Данные, исходный PostgreSQL, работающие роли приложения и сохранённые значения `.env`
остаются на месте. Допуск этого ручного сценария требует подтверждённых подписи,
схемы, Compose и admission v1. Для прежнего менеджера в перечисленных выше
исторических версиях используйте контролируемый импорт через базовый `1.24.0`.

## Полная копия на чистом хосте

Поддерживается логическая копия формата 1 из окна обслуживания admission v1. На получателе
нужны тот же абсолютный путь экземпляра, свободный Compose project, совместимые Linux и Docker
Compose и локально проверенные прежние образы по digest, включая исходный PostgreSQL.
Папка экземпляра ещё отсутствует. Телеметрия и подтверждение идут через защищённый журнал
с тем же ID. Старый работающий источник доступен отдельно до переключения входящего трафика.

```sh
sudo env PYTHONPATH="$DVT_CHECKOUT" "$DVT_VENV/bin/python" \
  -m services.installation_manager.application.portable_restore plan --copy "$COPY"
```

План показывает digest манифеста и UTC-время копии. Записи после этой точки и внешние
эффекты ETL копия не восстанавливает. Для подтверждения передайте **оба** значения плана.

```sh
sudo env PYTHONPATH="$DVT_CHECKOUT" "$DVT_VENV/bin/python" \
  -m services.installation_manager.application.portable_restore restore-data \
  --dir "$DVT_DATA" --copy "$COPY" \
  --confirm-manifest "$BACKUP_MANIFEST_DIGEST" --confirm-loss-after "$COPIED_AT"
```

Для сохранения ошибки после точки копии можно дополнить вызов
`--source-diagnostics <закрытый JSON>`. Это авторизованный ответ исходного мастера
`/api/operations/{id}/diagnostics`, полученный после отказа. При недоступности мастера
администратор хоста может получить минимальный экспорт через
`python -m services.installation_manager.application.recovery --dir "$DVT_DATA" --operation-id "$OPERATION_ID"`
и перенаправить его в закрытый файл. В новом экземпляре сохраняется
только первый структурированный исходный отказ для того же экземпляра и операции.
При утрате исходного диска без такого экспорта доступна история до точки копии.
Если содержимое менялось или проверка не прошла, подготовка прекращается до публикации
каталога. Подготовка восстанавливает роли и БД, identity, конфигурацию, файлы и расширения
в изолированном PostgreSQL. Gate сохраняется замороженным.

Если на новом сервере нет IP из сохранённых привязок прокси, откройте операцию
в независимом мастере до запуска восстановленного DVT. Выберите обнаруженный
локальный адрес для каждого отсутствующего IP и нажмите **Проверить и сохранить
привязки**. Порты сохранятся, прямые URL с этими IP обновятся, а доменные имена
останутся прежними. Проверьте DNS и внешний прокси отдельно. Без явной замены
отсутствующего адреса запуск останется приостановленным.

```sh
sudo env PYTHONPATH="$DVT_CHECKOUT" "$DVT_VENV/bin/python" \
  -m services.installation_manager.application.restore_runtime start \
  --dir "$DVT_DATA" --operation-id "$OPERATION_ID"
```

Если настроен совместимый исполнитель с кодом восстановления, вместо вызова `start` можно
установить и использовать хостовый `host_bootstrap.py restore-start --dir ... --operation-id ...`.
Размещайте копию в каталоге, доступном этому исполнителю. Шаг связывает вновь созданный
PostgreSQL с закреплённым предыдущим комплектом. Новая запись подтверждает ту же ревизию
и frozen gate перед запуском Compose. После успешной готовности прежних образов, воркеров,
профилей, URL и защищённого мастера операция остаётся в `verifying`.

From the saved launcher (`host-launch.sh restore-start <dir> --operation-id ID`) the step runs
in the installer container and only starts the executor. A call of `host_bootstrap.py
restore-start` with the host's Python installs the Python resume unit first; it is refused, with
the saved script unchanged, when another resume unit owns the project or the instance has a
saved launcher (`launch-bootstrap.sha256`). `--executor IMAGE` is accepted only when the image's
`installer-info` lists kernel 1 and journal format 1; `host.json` names it only after every
check has passed.

Войдите прежним администратором DVT и подготовьте свежее значение access cookie. Команда
запрашивает его без эха и проверяет аутентификацию, существующий проект, установленные расширения
через локальный Gateway, а также отсутствие незавершённых задач в замороженной БД.

```sh
sudo env PYTHONPATH="$DVT_CHECKOUT" "$DVT_VENV/bin/python" \
  -m services.installation_manager.application.restore_runtime finalize \
  --dir "$DVT_DATA" --operation-id "$OPERATION_ID" --project-id "$PROJECT_ID"
```

UUID проекта можно опустить только для экземпляра без сохранённых проектов.
Только после этих проверок исполнитель подтверждает открытие gate и завершает операцию.
Контрольный ETL для проверки профиля запускается штатным авторизованным клиентом после resume.
Если готовность или аутентификация не подтверждаются, повторяйте по тому же ID.

## Удаление

`uninstall.sh --plan --dir <каталог>` показывает подтверждённые Compose ресурсы и
место хранения данных и копий. По умолчанию удаление экземпляра оставляет конфигурацию,
данные, тома и копии. Чтобы запланировать удаление данных, добавьте `--delete-data`.
Оно требует отдельного подтверждения полного канонического пути `--confirm-data <каталог>`.
Подтверждение охватывает показанные тома и вложенные копии. Внешние копии и образы сохраняются.

## Installer switch and return

An update first switches to the installer of the target release (stage `installer`;
see [the installer step](bootstrap_candidate.md)); an offline update does so when the
installed installer has the offline step. The Gateway reports this stage as `preparing`.

- **Error at `installer`.** A retryable error (registry, Docker) or a blocked one
  (incompatible release, manager unavailable) leaves the installed installer in place.
  Resume repeats the step from its start. For an offline update whose target installer image
  is not loaded (`invalid_package`), run `offline_bundles update --operation-id <ID>` again:
  it loads the image from the published bundle and starts the step.
- **Interrupted switch or return.** The next executor start finishes it: Resume, any other
  action on the operation, or the host unit after a reboot. Nothing has to be repaired by
  hand. An interrupted switch ends with a retryable `manager_unavailable` at `installer`;
  when the action that finished it was a cancel, the operation is cancelled right after.
- **Boot or Resume with a switch record left.** The host unit, `host-launch.sh resume` and
  `installer-resume` start the executor of the active operation; with no active operation, a
  record left in `.bootstrap/installer-switch/` gets the executor of its operation, which
  finishes the switch or the return. No manager is started in either case. Only when neither
  exists does the launcher start the manager (the Python unit starts nothing). When the
  journal or the record cannot be read, the resume still starts a readable record's executor,
  or else the launcher starts the manager, and it exits with status 1.
- **Cancel before migration.** Cancelling the preparation, deferring the maintenance window
  or returning to the source after the backup puts the previous installer back from the
  snapshot: the manager container, the journal and the control files. The previous installer
  records the operation as `cancelled`. The journal the target installer wrote is kept under
  `.bootstrap/installer-history/<operation_id>/` for support.
- **New update while a switch is still open.** Admission answers `503` and starts the
  executor that closes the switch; repeat the request shortly.
- **Manager start.** 60 seconds after it starts, the manager starts the executor that a boot
  would start: the active operation's executor, unless that executor runs or holds its lock
  or the operation stopped with a failure at its current stage (it then waits for Resume, so
  a return that restarts the manager does not retry it); with no active operation, the
  executor of a switch record that is left. A start that the boot unit, a hand-over or an
  action already made is not repeated: all of them start the executor under `launch.lock`.
- **After migration started** there is no installer return. Use the restore from a full
  copy on a clean host (above). A copy taken during such an update names the committed
  release's installer, so it restores with that release.

### Host files after an update

When nothing runs any more, the committed release's installer points the host launcher files
at itself, in this order: `host.json` (`executor`, `manager`, `candidate`), line 2 of
`launch-host.conf`, the saved `host_bootstrap.py` and `launch-bootstrap.sha256`. Only files
that exist are written. `host-launch.sh`, `current-manager`, the release pin on line 6 of the
conf and the resume unit are never changed. The take-over runs:

- in the executor, after its final settle continued (a committed switch is archived first);
- at update admission, before the update's executor is named; a refusal never blocks it;
- in the manager, 30 seconds after start, then every 60 seconds until the files are current,
  then every 10 minutes as a read-only comparison that refreshes only on a difference;
- on `POST /api/operator/host-files/refresh` (paired operator only).

Nothing is written while an operation is active, a switch record exists, the executor runs or
holds its lock, or when `current-manager` or the running manager is not the committed
release's installer. The saved script must be the launcher that the committed release
published (the size and digest of the manifest's `bootstrap` and the staged `bootstrap.sh`).
When no manifest naming this installer is found (baseline, adopted or local-image
installations), the installer's own launcher is saved.

`GET /api/operator/settings` shows the last result as `host_files` (`state`, `reason`,
`checked_at`). `waiting` (`operation_active`, `switch_open`, `executor_running`, `busy`)
clears by itself. `failed` names what to fix: `manager_mismatch` (the pointer or the running
manager is not the committed installer, or Docker did not answer), `launcher_mismatch`,
`manifest_unavailable`, `launch_config_invalid` (a host file has another owner, mode or
layout; nothing was written), `switch_unreadable` or `write_failed`. After the fix, call the
refresh endpoint or wait for the next pass.

A crash between the script and its digest makes `host-launch.sh` stop with "The saved managed
bootstrap failed its digest check". Docker restarts the manager regardless, and its first pass
writes the digest; the refresh endpoint repairs it at once.

### Forced return

Use it only when the target installer cannot run at all (its manager and executor do not
start), so that nobody performs the return. It is run with the PREVIOUS installer image,
which `switch.json` names in `from.image`:

~~~bash
sudo docker run --rm --pull=never --network host \
  --label com.docker.compose.project= --label com.docker.compose.service= \
  --mount type=bind,source=/var/lib/dvt,target=/var/lib/dvt \
  --mount type=bind,source=/var/run/docker.sock,target=/var/run/docker.sock \
  "<previous installer image>" installer-force-return /var/lib/dvt
~~~

It is refused, with nothing changed, when:

- no switch is recorded, or the image is not the previous installer of the recorded switch;
- the operation's executor container (`dvt-bootstrap-executor-<instance>`) is running;
- the switch is committed and the operation has moved past `prepared` (the application may
  have changed). A return that the target installer had already started is finished at any
  stage.

After a forced return the operation is blocked at `installer` with `manager_unavailable`,
unless an outcome was already recorded; cancel it or resume it from the previous installer.
The previous installer image must still be present on the host: the return never pulls.
