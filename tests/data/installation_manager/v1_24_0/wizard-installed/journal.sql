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
INSERT INTO "events" VALUES(1,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','admitted','2026-12-09T16:14:32.429135+00:00','admitted',NULL,NULL,NULL,NULL,NULL);
INSERT INTO "events" VALUES(2,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','owner_acquired','2026-12-09T16:14:32.432003+00:00','admitted','de27c1c4-b58e-450a-bf3b-3e8d7a5e7fdd','2026-12-09T16:14:32.432003+00:00',NULL,NULL,NULL);
INSERT INTO "events" VALUES(3,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','checkpoint','2026-12-09T16:14:32.435112+00:00','preparing','de27c1c4-b58e-450a-bf3b-3e8d7a5e7fdd','2026-12-09T16:14:32.432003+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"preparing"}','admitted',5);
INSERT INTO "events" VALUES(4,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','checkpoint','2026-12-09T16:14:32.438581+00:00','prepared','de27c1c4-b58e-450a-bf3b-3e8d7a5e7fdd','2026-12-09T16:14:32.432003+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"prepared"}','preparing',3);
INSERT INTO "events" VALUES(5,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','checkpoint','2026-12-09T16:14:32.441026+00:00','maintenance','de27c1c4-b58e-450a-bf3b-3e8d7a5e7fdd','2026-12-09T16:14:32.432003+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"maintenance"}','prepared',2);
INSERT INTO "events" VALUES(6,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','checkpoint','2026-12-09T16:14:32.443694+00:00','backup','de27c1c4-b58e-450a-bf3b-3e8d7a5e7fdd','2026-12-09T16:14:32.432003+00:00','{"observation":{"backup_id":"37cf842f-540b-41c0-bd01-7e6a0482e8ea","observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"backup"}','maintenance',2);
INSERT INTO "events" VALUES(7,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','checkpoint','2026-12-09T16:14:32.448370+00:00','migrating','de27c1c4-b58e-450a-bf3b-3e8d7a5e7fdd','2026-12-09T16:14:32.432003+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"migrating"}','backup',4);
INSERT INTO "events" VALUES(8,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','checkpoint','2026-12-09T16:14:32.450840+00:00','applying','de27c1c4-b58e-450a-bf3b-3e8d7a5e7fdd','2026-12-09T16:14:32.432003+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"applying"}','migrating',2);
CREATE TABLE identity (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        instance_id TEXT NOT NULL UNIQUE,
        metadata TEXT NOT NULL
    );
INSERT INTO "identity" VALUES(1,'34dfd550-7cbb-4221-93c4-536e2c25fdcb','{"compose_project":"dvt","data_dir":"/var/lib/dvt-wizard","manager_address":"0.0.0.0","manager_port":8888,"public_url":"http://93.184.215.14:8080"}');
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
INSERT INTO "operations" VALUES(1,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','34dfd550-7cbb-4221-93c4-536e2c25fdcb','26532a368e615222b48a0b7d7fc29174d1746840f88c33ae5726cb66e9850653','{"ai_mcp_enabled":null,"app_port":null,"bundle_id":null,"config_id":"77adca49-20db-4817-ad66-7f9e4610a4c5","kind":"update","release":{"manifest_digest":"sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","release_id":"dvt-1.24.1"},"restore_backup_id":null,"task_workers_count":null}','applying','2026-12-09T16:14:32.429135+00:00','2026-12-09T16:14:32.450840+00:00',NULL,'de27c1c4-b58e-450a-bf3b-3e8d7a5e7fdd','2026-12-09T16:14:32.432003+00:00','{"backup_id":"37cf842f-540b-41c0-bd01-7e6a0482e8ea","observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null}');
CREATE TABLE operator_log (
                cursor INTEGER PRIMARY KEY, operation_id TEXT NOT NULL REFERENCES operations(id),
                at TEXT NOT NULL, message TEXT NOT NULL
            );
INSERT INTO "operator_log" VALUES(1,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.429135+00:00','Запрос принят');
INSERT INTO "operator_log" VALUES(2,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.435112+00:00','Подготовка комплекта');
INSERT INTO "operator_log" VALUES(3,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.438581+00:00','Комплект проверен');
INSERT INTO "operator_log" VALUES(4,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.441026+00:00','Начало обслуживания');
INSERT INTO "operator_log" VALUES(5,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.443694+00:00','Создание резервной копии');
INSERT INTO "operator_log" VALUES(6,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.446059+00:00','Backup verified');
INSERT INTO "operator_log" VALUES(7,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.448370+00:00','Настройка базы данных');
INSERT INTO "operator_log" VALUES(8,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.450840+00:00','Запуск сервисов');
INSERT INTO "operator_log" VALUES(9,'37cf842f-540b-41c0-bd01-7e6a0482e8ea','2026-12-09T16:14:32.453078+00:00','Starting the target installation manager');
CREATE UNIQUE INDEX one_active_operation
    ON operations(instance_id) WHERE finished_at IS NULL
    ;
CREATE INDEX operation_event_cursor ON events(operation_id, cursor);
CREATE INDEX operator_log_cursor
                ON operator_log(operation_id, cursor);
COMMIT;
