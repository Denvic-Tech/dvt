# Кандидатный bootstrap мастера DVT

Для публичной установки используйте
[руководство оператора](customer_installation.md).

## Частная проверка публичного входа

Разместите ту же версию `install.sh` на изолированном HTTPS-origin.
Запустите приватный каталог Distributor с точным подписанным RC.
В манифесте укажите bytes `host_bootstrap.py` с поддержкой контейнерного
режима и digest утверждённого образа. Новый SHA bootstrap требует нового
подписанного манифеста. Выдавайте artifact на подписанном HTTPS URL.
Проверяйте с хоста без Python. Bootstrap исполняется в одном временном
контейнере этого же образа, а хостовый systemd вызывает сохранённый POSIX
launcher для продолжения.

~~~bash
bash <(curl -fsS --cacert "$TEST_CA" "$TEST_RAW/dvt/install.sh") \
  --dir /var/lib/dvt-private --project dvt-private --port 8889 \
  --catalog-origin "$TEST_CATALOG" --catalog-ca "$TEST_CA" --test-rc \
  --public-url https://dvt.example.org
~~~

`TEST_CA` подтверждает сертификаты raw, каталога и HTTPS assets. Настройте
доверие тестового Docker Registry отдельно в Engine. Выполняйте команду
в административном терминале. Проверьте выбор точного RC и его закреплённого
digest. Мастер показывает RC в общем списке и передаёт `confirm_rc` при выборе
предварительного релиза. [Частный Distributor](https://github.com/Denvic-Tech/denvic-distributor)

## Закрепление вручную и замена мастера

Для установки кандидата нужны локальный Docker Engine с Linux amd64 и Compose,
systemd для регистрации службы, административный терминал и доверенные digest трёх ролей. Роли исходного мастера и исполнителя могут использовать один образ с поддержкой соответствующих режимов. Целевой образ отличается от исходного. Используйте выделенный экземпляр и проверяйте происхождение digest до запуска.

Из корня доверенного комплекта запустите одну команду.

~~~bash
sudo /usr/bin/python3 ./services/installation_manager/host_bootstrap.py bootstrap --non-interactive \
  --dir /var/lib/dvt-beta --project dvt-beta --port 8888 \
  --public-url https://dvt.example.org \
  --manager "registry.example.org/dvt/manager@sha256:<source_digest>" \
  --candidate "registry.example.org/dvt/manager@sha256:<target_digest>" \
  --executor "registry.example.org/dvt/manager@sha256:<executor_digest>" \
  --cert /secure/manager-cert.pem --key /secure/manager-key.pem \
  --ca /secure/manager-ca.pem --containerd-root /var/lib/containerd
~~~

Подставьте полные digest вместо угловых скобок. Для файлов TLS используйте PEM, сертификат с SAN `DNS:localhost` и CA, которой доверяет рабочее место. Не добавляйте приватный ключ в комплект. В интерактивном режиме опустите `--non-interactive` для заполнения недостающих значений. На хосте без Docker команда выведет необходимость административных прав и подготовит APT-пакеты из подписанного репозитория Docker только по `--install-docker` или после согласия в терминале. Источник закреплён за опубликованным основным fingerprint.

Если Engine использует containerd image store, передайте его фактический каталог, определённый по конфигурации этой ВМ. Например, типовое системное значение `/var/lib/containerd` отличается от каталога встроенного containerd. Для Engine без containerd image store опустите `--containerd-root`. Дополнительные `--temporary` и `--backup` задают реальные каталоги хоста. По умолчанию это `tmp` и `backup` под каталогом DVT. Bootstrap фиксирует путь хранилища Docker по ответу локального Unix socket и передаёт backing paths и хостовый `/etc/os-release` в контейнер за пределами приложения. Исполнитель использует хостовое сетевое пространство. Эти параметры берутся из root-owned конфигурации.

Команда возвращает `https://localhost:8888`, ID экземпляра, канонический каталог и проект. Повтор с теми же параметрами сохраняет их. В удалённом сценарии запустите из рабочего места `ssh -N -L 127.0.0.1:8888:127.0.0.1:8888 administrator@host`, проверьте SSH host key и откройте тот же HTTPS-адрес в браузере. Используйте доверенный для браузера CA и проверку имени localhost. Мастер публикует порт только на IPv4 loopback хоста. Если локальный порт занят, освободите его для туннеля с тем же номером, который сохранён в identity.

При первом запуске из административного терминала команда печатает одноразовый код на 10 минут. Введите его в поле мастера. После запуска без терминала или по истечении срока получите новый код командой `sudo /usr/bin/python3 /var/lib/dvt-beta/.bootstrap/host_bootstrap.py bootstrap --dir /var/lib/dvt-beta --new-pairing-token` из защищённого терминала. Сессия действует восемь часов и сохраняется при пересоздании мастера. Для автоматизации используется отдельный Bearer, хранящийся в защищённом файле `.bootstrap/machine-token`. Передаваемые браузером изменения требуют точного Origin и заголовка CSRF, машинный вход используется вне браузера. Передача секретов в URL не поддерживается.

## Операция кандидата

- `GET /api/operations/candidate` возвращает закреплённое намерение обслуживания управляющего интерфейса.
- `POST /api/operations` принимает `{"kind":"manager_recovery","release":{"release_id":"…","manifest_digest":"sha256:…"}}` и заголовок `Idempotency-Key`. Ответ `202` подтверждает сохранённый ID. `409` содержит активный ID и `Location`.
- `GET /api/operations/active`, `GET /api/operations` и `GET /api/operations/{id}` читают текущее состояние и историю. `GET /api/operations/{id}/events?after=0&limit=100` читает журнал страницами. `POST /api/operations/{id}/resume` запускает продолжение того же ID.
- Хостовый unit `dvt-bootstrap-<project>.service` после старта Docker запускает временного исполнителя для незавершённого ID. Исполнитель повторно сверяет контейнеры, подхватывает host lock, проверяет формат журнала и подтверждает HTTP-доступ к тому же ID на том же адресе.
- Старые HTTP-входы в этом экземпляре требуют авторизации и возвращают `410` с указанием нового API. Для прежнего мастера предусмотрен отдельный raw URL `dvt/services/installation_manager/install.sh`.

Дескриптор `manager-handoff-v1` закрепляет образы исходного и целевого мастеров и исполнителя, платформу и формат журнала. Он согласуется хостовым администратором для данного стендового экземпляра. Формат подписанного release-манифеста и проверка продукта описаны отдельно. Bootstrap Compose находится в `.bootstrap/bootstrap.compose.yaml`, а Compose кандидатной операции и подтверждение передачи лежат в её staging-каталоге. Контролируемый Compose содержит только мастер. При проверенном возврате предыдущего digest состояние операции `cancelled`, а журнал сохраняет причину недоступности цели. Установка приложения выполняется через операторский API с подготовкой и проверенной миграцией. Обновление также включает проверенную резервную копию. [Проверенная подготовка релиза](verified_staging.md) · [Применение приложения](migration_apply.md)


## Локальная проверка образа мастера

В одноразовом Debian с работающим Docker и Compose запустите корневой
`install.sh` из копии репозитория. Образ мастера заранее загрузите в Docker
этого Debian с проверяемым RepoDigest. В примере используется
локальный образ `dvt/installation_manager:latest`.

```sh
sh ./install.sh --local-image dvt/installation_manager:latest --channel rc \
  --public-url http://localhost --containerd-root /var/lib/docker/containerd/daemon
```

Режим `--local-image` использует локальный digest и чистый каталог данных.
Укажите фактический корень containerd, если Docker использует его для хранения
образов. Команда выше указывает путь для тестового Debian. Мастер и отдельный
исполнитель используют локальный образ, а каталог релизов предоставляет политику
доверия и проверяемые данные релиза DVT. Если Debian запущен во вложенном
Docker, пробросьте порт мастера на loopback рабочего компьютера и откройте
полную ссылку с одноразовым кодом, напечатанную в терминале.


Чтобы проверить локальную сборку интерфейса DVT, добавьте к команде `install.sh`
флаг `--local-ui-image dvt/ui:local-setup`. Образ можно собрать командой
`docker build -t dvt/ui:local-setup .` из каталога `dvt-ui`, затем загрузить
в Docker тестового хоста с проверяемым RepoDigest.

Флаг доступен вместе с `--local-image` при новой онлайн-установке. Bootstrap
фиксирует digest локального образа. Исполнитель проверяет подписанный Compose
и манифест, после чего использует локальный digest для сервиса `ui`.
Остальные сервисы используют образы из подписанного релиза.

## Installer step (hand-over to the target release's installer)

Every update is run by the installer of the release being installed. The installed
installer hands the operation over before anything is prepared; the stage is `installer`,
between `admitted` and `preparing`. An offline update takes this step only when the installed
installer advertises the offline step (see
[offline updates](#offline-updates-through-the-installer-step)); otherwise the command-line
tool prepares it as before. When the target release uses the installed installer image, there
is no hand-over and preparation continues in the same installer.

What the installed installer does at the `installer` stage:

1. Verifies the signature of the selected manifest and reads only its header (version,
   channel, installer image, minimum installer version). A release that needs a newer
   installer is blocked with `incompatible_release`.
2. Checks that the running manager, `.bootstrap/current-manager` and the committed Compose
   file all name the committed release's installer.
3. Pulls the target installer image and runs `installer-info` in it without a network. The
   answer must name the manifest's version, kernel `1` and journal format `1`. An offline
   update never pulls: the image must already be local under its signed reference (otherwise
   the operation is blocked with `invalid_package`), and the answer must also list offline
   step `1` (otherwise `incompatible_release`).
4. Saves a snapshot of the journal and of the control files, and writes the switch record
   with the state `switching`.
5. Replaces the manager container with the target installer (the committed Compose file with
   only the manager image changed) and waits until it answers
   `GET /api/installer/handover/{operation_id}` with its version, this instance, this
   operation and the stage `installer`.
6. Writes the state `switched` (the commit point of the switch), points
   `host.json` `executor` and `.bootstrap/current-manager` at the target installer and starts
   its executor through `candidate-executor-handoff`. The target installer continues the same
   operation from the journal.

A failure before step 4 leaves the operation at `installer` with a retryable or blocked
error and changes nothing. A failure in step 5 puts the previous installer back from the
snapshot and blocks the operation with `manager_unavailable`.

Files (excluded from backups):

- `.bootstrap/installer-switch/switch.json`: the switch record. States `switching`,
  `switched`, `returning`, `returned`; from `returning` on it carries the outcome
  (`retry`, `blocked` or `cancelled`).
- `.bootstrap/installer-switch/snapshot/`: the journal and control files as they were before
  the switch.
- `.bootstrap/installer-switch/manager.compose.json`: the Compose model the target manager
  was started from.
- `.bootstrap/installer-history/<operation_id>/`: the closed record and, after a return, the
  journal the target installer wrote. The ten newest are kept.

Every executor action settles the switch before it opens the journal and again when it ends:
it finishes an interrupted switch or return, commits the switch after the update succeeded
(the record moves to the history), or hands the operation to the other installer. An
installer that is neither side of the recorded switch refuses and changes nothing.

Once no operation, switch or executor runs, the committed release's installer points the host
launcher files (`host.json`, `launch-host.conf`, the saved `host_bootstrap.py` and its digest)
at itself: the executor after its final settle, admission before an update, and the manager
in the background. See [host files after an update](recovery.md#host-files-after-an-update).

Actions of the installer image that other installers and the host rely on:

- `installer-info`: prints one JSON line with `format`, `version`, `kernels`,
  `journal_formats` and `offline_steps`. Installers before the offline step print no
  `offline_steps`; readers treat a missing key as none and ignore unknown keys.
- `installer-resume <data>`: starts the executor for the active operation, or for the
  operation of a switch record that is still open; otherwise starts the manager.
- `installer-force-return <data>`: see [recovery](recovery.md).

### Offline updates through the installer step

`offline_bundles update` (the host command-line tool) first asks the committed release's
installer for `installer-info`; releases before 1.24.1-rc1 have no such action and are not
asked. When the answer lists no offline step `1`, or no committed release can be read, the
tool prepares the update in its own process up to `prepared`, as before. When the installer
cannot be asked (Docker error, timeout, unreadable answer), the tool refuses and admits
nothing; run the command again. Otherwise:

1. A switch record left by a previous update gets its executor started, and the tool refuses
   with "retry shortly", as admission in the manager does.
2. A release whose minimum installer version is newer than the installed installer is
   refused before admission with the release to install first.
3. The tool reads the committed settings and the release candidate consent as before, loads
   only the target installer image from the archive, saves the signed manifest as the
   selected manifest, names the committed installer as the executor, publishes the bundle and
   admits the operation.
4. It starts the executor, which runs the installer step; the target installer's executor
   prepares the update from the published bundle with local images only. The tool waits and
   prints each stage change on stderr. At `prepared` it prints the operation ID as before.
   When the operation ends, or stays at rest (no executor runs and no switch or return is
   open) for 120 seconds, it prints the stage, the reason if known and the operation ID, and
   exits with status 1.

Running the tool again with `--operation-id` (or the same archive) before `prepared` loads the
installer image from the published bundle when needed, saves the manifest, starts the
executor and waits; from `prepared` on it only prints the operation ID. An offline
installation on a fresh host has no installer step.

What the target installer inherits, a contract with every later installer: the operation row
(kind `update`, the release pin, `bundle_id` and `config_id` set, no `operator.json` in the
saved configuration), the saved settings, the published bundle under
`artifacts/bundle/<bundle_id>/` (index format 1), the signed manifest under the selected
manifest path and its own image local under the signed reference.

These actions, the hand-over endpoint, the switch record, the snapshot layout, the executor
run rules and the `executor` and `current-manager` pointers are a fixed contract between
installers of different releases (`kernel.py`, `infrastructure/installer_snapshot.py`). An
installer already installed at a customer cannot be patched, so a change to any of them needs
a new kernel number and a release that still serves the old one.
