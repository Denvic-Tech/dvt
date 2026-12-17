BEGIN TRANSACTION;
CREATE TABLE events (
        cursor INTEGER PRIMARY KEY,
        operation_id TEXT NOT NULL REFERENCES operations(id),
        kind TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        stage TEXT NOT NULL,
        owner_claim TEXT,
        owner_acquired_at TEXT,
        checkpoint TEXT,
        previous_stage TEXT,
        previous_stage_duration_ms INTEGER
    );
INSERT INTO "events" VALUES(1,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','admitted','2026-12-09T16:14:32.489264+00:00','admitted',NULL,NULL,NULL,NULL,NULL);
INSERT INTO "events" VALUES(2,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','owner_acquired','2026-12-09T16:14:32.492262+00:00','admitted','bb78c376-633e-40c8-a829-096c41a6c764','2026-12-09T16:14:32.492262+00:00',NULL,NULL,NULL);
INSERT INTO "events" VALUES(3,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','checkpoint','2026-12-09T16:14:32.495192+00:00','preparing','bb78c376-633e-40c8-a829-096c41a6c764','2026-12-09T16:14:32.492262+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"preparing"}','admitted',5);
INSERT INTO "events" VALUES(4,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','checkpoint','2026-12-09T16:14:32.498327+00:00','prepared','bb78c376-633e-40c8-a829-096c41a6c764','2026-12-09T16:14:32.492262+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"prepared"}','preparing',3);
INSERT INTO "events" VALUES(5,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','checkpoint','2026-12-09T16:14:32.501079+00:00','maintenance','bb78c376-633e-40c8-a829-096c41a6c764','2026-12-09T16:14:32.492262+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"maintenance"}','prepared',2);
INSERT INTO "events" VALUES(6,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','checkpoint','2026-12-09T16:14:32.503584+00:00','backup','bb78c376-633e-40c8-a829-096c41a6c764','2026-12-09T16:14:32.492262+00:00','{"observation":{"backup_id":"a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05","observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"backup"}','maintenance',2);
INSERT INTO "events" VALUES(7,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','checkpoint','2026-12-09T16:14:32.508525+00:00','migrating','bb78c376-633e-40c8-a829-096c41a6c764','2026-12-09T16:14:32.492262+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"migrating"}','backup',4);
INSERT INTO "events" VALUES(8,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','checkpoint','2026-12-09T16:14:32.510947+00:00','applying','bb78c376-633e-40c8-a829-096c41a6c764','2026-12-09T16:14:32.492262+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"applying"}','migrating',2);
CREATE TABLE identity (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        instance_id TEXT NOT NULL UNIQUE,
        metadata TEXT NOT NULL
    );
INSERT INTO "identity" VALUES(1,'f5520e7c-05b5-4845-a2bb-b2d724c3be33','{"compose_project":"dvt","data_dir":"/srv/dvt","manager_address":"127.0.0.1","manager_port":8443,"public_url":"https://localhost:8443"}');
CREATE TABLE operations (
        admission_order INTEGER PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        instance_id TEXT NOT NULL REFERENCES identity(instance_id),
        key_hash TEXT NOT NULL UNIQUE,
        request TEXT NOT NULL,
        stage TEXT NOT NULL,
        admitted_at TEXT NOT NULL,
        stage_started_at TEXT NOT NULL,
        finished_at TEXT,
        owner_claim TEXT,
        owner_acquired_at TEXT,
        observation TEXT NOT NULL,
        CHECK ((owner_claim IS NULL) = (owner_acquired_at IS NULL)),
        CHECK ((stage IN ('succeeded', 'failed', 'cancelled')) = (finished_at IS NOT NULL))
    );
INSERT INTO "operations" VALUES(1,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','f5520e7c-05b5-4845-a2bb-b2d724c3be33','26532a368e615222b48a0b7d7fc29174d1746840f88c33ae5726cb66e9850653','{"ai_mcp_enabled":null,"app_port":null,"bundle_id":null,"config_id":"b4491749-d758-442f-ada7-49246118c6f6","kind":"update","release":{"manifest_digest":"sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","release_id":"dvt-1.24.1"},"restore_backup_id":null,"task_workers_count":null}','applying','2026-12-09T16:14:32.489264+00:00','2026-12-09T16:14:32.510947+00:00',NULL,'bb78c376-633e-40c8-a829-096c41a6c764','2026-12-09T16:14:32.492262+00:00','{"backup_id":"a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05","observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null}');
CREATE TABLE operator_log (
                cursor INTEGER PRIMARY KEY, operation_id TEXT NOT NULL REFERENCES operations(id),
                at TEXT NOT NULL, message TEXT NOT NULL
            );
INSERT INTO "operator_log" VALUES(1,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.489264+00:00','Запрос принят');
INSERT INTO "operator_log" VALUES(2,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.495192+00:00','Подготовка комплекта');
INSERT INTO "operator_log" VALUES(3,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.498327+00:00','Комплект проверен');
INSERT INTO "operator_log" VALUES(4,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.501079+00:00','Начало обслуживания');
INSERT INTO "operator_log" VALUES(5,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.503584+00:00','Создание резервной копии');
INSERT INTO "operator_log" VALUES(6,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.505997+00:00','Backup verified');
INSERT INTO "operator_log" VALUES(7,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.508525+00:00','Настройка базы данных');
INSERT INTO "operator_log" VALUES(8,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.510947+00:00','Запуск сервисов');
INSERT INTO "operator_log" VALUES(9,'a78cfd6d-53fd-4b3a-ade4-94d48b7c6e05','2026-12-09T16:14:32.513326+00:00','Starting the target installation manager');
CREATE UNIQUE INDEX one_active_operation
    ON operations(instance_id) WHERE finished_at IS NULL
    ;
CREATE INDEX operation_event_cursor ON events(operation_id, cursor);
CREATE INDEX operator_log_cursor
                ON operator_log(operation_id, cursor);
COMMIT;
