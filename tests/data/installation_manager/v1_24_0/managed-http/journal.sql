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
INSERT INTO "events" VALUES(1,'8e7dda65-c945-410c-a33f-97894a89a1fb','admitted','2026-12-09T16:14:32.298740+00:00','admitted',NULL,NULL,NULL,NULL,NULL);
INSERT INTO "events" VALUES(2,'8e7dda65-c945-410c-a33f-97894a89a1fb','owner_acquired','2026-12-09T16:14:32.301348+00:00','admitted','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00',NULL,NULL,NULL);
INSERT INTO "events" VALUES(3,'8e7dda65-c945-410c-a33f-97894a89a1fb','checkpoint','2026-12-09T16:14:32.303965+00:00','preparing','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"preparing"}','admitted',5);
INSERT INTO "events" VALUES(4,'8e7dda65-c945-410c-a33f-97894a89a1fb','checkpoint','2026-12-09T16:14:32.306283+00:00','prepared','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"prepared"}','preparing',2);
INSERT INTO "events" VALUES(5,'8e7dda65-c945-410c-a33f-97894a89a1fb','checkpoint','2026-12-09T16:14:32.308691+00:00','migrating','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"migrating"}','prepared',2);
INSERT INTO "events" VALUES(6,'8e7dda65-c945-410c-a33f-97894a89a1fb','checkpoint','2026-12-09T16:14:32.310911+00:00','applying','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"applying"}','migrating',2);
INSERT INTO "events" VALUES(7,'8e7dda65-c945-410c-a33f-97894a89a1fb','checkpoint','2026-12-09T16:14:32.314396+00:00','verifying','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"verifying"}','applying',3);
INSERT INTO "events" VALUES(8,'8e7dda65-c945-410c-a33f-97894a89a1fb','checkpoint','2026-12-09T16:14:32.317270+00:00','resuming','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"resuming"}','verifying',2);
INSERT INTO "events" VALUES(9,'8e7dda65-c945-410c-a33f-97894a89a1fb','checkpoint','2026-12-09T16:14:32.319569+00:00','succeeded','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"verified","reason":null,"stage":"succeeded"}','resuming',2);
INSERT INTO "events" VALUES(10,'70f21301-d122-42e3-9d64-05de26266a1a','admitted','2026-12-09T16:14:32.329718+00:00','admitted',NULL,NULL,NULL,NULL,NULL);
INSERT INTO "events" VALUES(11,'70f21301-d122-42e3-9d64-05de26266a1a','owner_acquired','2026-12-09T16:14:32.333009+00:00','admitted','233d6d8b-211a-4528-ad8d-bc13ad8fc099','2026-12-09T16:14:32.333009+00:00',NULL,NULL,NULL);
INSERT INTO "events" VALUES(12,'70f21301-d122-42e3-9d64-05de26266a1a','checkpoint','2026-12-09T16:14:32.335709+00:00','preparing','233d6d8b-211a-4528-ad8d-bc13ad8fc099','2026-12-09T16:14:32.333009+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"preparing"}','admitted',5);
INSERT INTO "events" VALUES(13,'70f21301-d122-42e3-9d64-05de26266a1a','checkpoint','2026-12-09T16:14:32.338186+00:00','preparing','233d6d8b-211a-4528-ad8d-bc13ad8fc099','2026-12-09T16:14:32.333009+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"retryable_error","reason":"registry_unavailable","stage":"preparing"}',NULL,NULL);
INSERT INTO "events" VALUES(14,'70f21301-d122-42e3-9d64-05de26266a1a','checkpoint','2026-12-09T16:14:32.343150+00:00','cancelled','233d6d8b-211a-4528-ad8d-bc13ad8fc099','2026-12-09T16:14:32.333009+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"cancelled"}','preparing',7);
INSERT INTO "events" VALUES(15,'2d60004c-b84b-4878-9626-c0429a2bb0fa','admitted','2026-12-09T16:14:32.349382+00:00','admitted',NULL,NULL,NULL,NULL,NULL);
INSERT INTO "events" VALUES(16,'2d60004c-b84b-4878-9626-c0429a2bb0fa','owner_acquired','2026-12-09T16:14:32.351712+00:00','admitted','7da05684-363e-4772-9ba6-5982753f0e54','2026-12-09T16:14:32.351712+00:00',NULL,NULL,NULL);
INSERT INTO "events" VALUES(17,'2d60004c-b84b-4878-9626-c0429a2bb0fa','checkpoint','2026-12-09T16:14:32.354069+00:00','preparing','7da05684-363e-4772-9ba6-5982753f0e54','2026-12-09T16:14:32.351712+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"preparing"}','admitted',4);
INSERT INTO "events" VALUES(18,'2d60004c-b84b-4878-9626-c0429a2bb0fa','checkpoint','2026-12-09T16:14:32.356487+00:00','prepared','7da05684-363e-4772-9ba6-5982753f0e54','2026-12-09T16:14:32.351712+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"prepared"}','preparing',2);
INSERT INTO "events" VALUES(19,'2d60004c-b84b-4878-9626-c0429a2bb0fa','checkpoint','2026-12-09T16:14:32.359621+00:00','maintenance','7da05684-363e-4772-9ba6-5982753f0e54','2026-12-09T16:14:32.351712+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"maintenance"}','prepared',3);
INSERT INTO "events" VALUES(20,'2d60004c-b84b-4878-9626-c0429a2bb0fa','checkpoint','2026-12-09T16:14:32.362556+00:00','backup','7da05684-363e-4772-9ba6-5982753f0e54','2026-12-09T16:14:32.351712+00:00','{"observation":{"backup_id":"2d60004c-b84b-4878-9626-c0429a2bb0fa","observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"backup"}','maintenance',2);
INSERT INTO "events" VALUES(21,'2d60004c-b84b-4878-9626-c0429a2bb0fa','checkpoint','2026-12-09T16:14:32.368402+00:00','migrating','7da05684-363e-4772-9ba6-5982753f0e54','2026-12-09T16:14:32.351712+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"migrating"}','backup',5);
INSERT INTO "events" VALUES(22,'2d60004c-b84b-4878-9626-c0429a2bb0fa','checkpoint','2026-12-09T16:14:32.371102+00:00','applying','7da05684-363e-4772-9ba6-5982753f0e54','2026-12-09T16:14:32.351712+00:00','{"observation":{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null},"outcome":"progress","reason":null,"stage":"applying"}','migrating',2);
CREATE TABLE identity (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        instance_id TEXT NOT NULL UNIQUE,
        metadata TEXT NOT NULL
    );
INSERT INTO "identity" VALUES(1,'7547045c-a17a-492d-b0b8-bd800883226e','{"compose_project":"dvt","data_dir":"/var/lib/dvt","manager_address":"0.0.0.0","manager_port":8888,"public_url":"http://dvt.example.com"}');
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
INSERT INTO "operations" VALUES(1,'8e7dda65-c945-410c-a33f-97894a89a1fb','7547045c-a17a-492d-b0b8-bd800883226e','dbdacfba94e13158e2a06038e42c25809d989956e96a08bc836e0d164b420eae','{"ai_mcp_enabled":false,"app_port":8080,"bundle_id":null,"config_id":"b2cf1e2d-4026-475b-87e2-19e5b22c1483","kind":"install","release":{"manifest_digest":"sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","release_id":"dvt-1.24.0"},"restore_backup_id":null,"task_workers_count":4}','succeeded','2026-12-09T16:14:32.298740+00:00','2026-12-09T16:14:32.319569+00:00','2026-12-09T16:14:32.319569+00:00','8173bf7c-79df-4f92-89b6-8935551f612e','2026-12-09T16:14:32.301348+00:00','{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null}');
INSERT INTO "operations" VALUES(2,'70f21301-d122-42e3-9d64-05de26266a1a','7547045c-a17a-492d-b0b8-bd800883226e','c9cbd4e0ee7ddcf46120e9e9d0b62d8321d4828e0efa4cfac2edba805e9aca5c','{"ai_mcp_enabled":null,"app_port":null,"bundle_id":null,"config_id":"8f3eb2eb-8472-4b78-9a69-fa80bc9bcabe","kind":"update","release":{"manifest_digest":"sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","release_id":"dvt-1.23.9"},"restore_backup_id":null,"task_workers_count":null}','cancelled','2026-12-09T16:14:32.329718+00:00','2026-12-09T16:14:32.343150+00:00','2026-12-09T16:14:32.343150+00:00','233d6d8b-211a-4528-ad8d-bc13ad8fc099','2026-12-09T16:14:32.333009+00:00','{"backup_id":null,"observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null}');
INSERT INTO "operations" VALUES(3,'2d60004c-b84b-4878-9626-c0429a2bb0fa','7547045c-a17a-492d-b0b8-bd800883226e','26532a368e615222b48a0b7d7fc29174d1746840f88c33ae5726cb66e9850653','{"ai_mcp_enabled":null,"app_port":null,"bundle_id":null,"config_id":"36043415-2f5b-493f-973d-47d9cf9a8ee7","kind":"update","release":{"manifest_digest":"sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","release_id":"dvt-1.24.1"},"restore_backup_id":null,"task_workers_count":null}','applying','2026-12-09T16:14:32.349382+00:00','2026-12-09T16:14:32.371102+00:00',NULL,'7da05684-363e-4772-9ba6-5982753f0e54','2026-12-09T16:14:32.351712+00:00','{"backup_id":"2d60004c-b84b-4878-9626-c0429a2bb0fa","observed_digest":null,"observed_revision":null,"source_digest":null,"source_revision":null,"staging_id":null,"target_digest":null,"target_revision":null}');
CREATE TABLE operator_log (
                cursor INTEGER PRIMARY KEY, operation_id TEXT NOT NULL REFERENCES operations(id),
                at TEXT NOT NULL, message TEXT NOT NULL
            );
INSERT INTO "operator_log" VALUES(1,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.298740+00:00','Запрос принят');
INSERT INTO "operator_log" VALUES(2,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.303965+00:00','Подготовка комплекта');
INSERT INTO "operator_log" VALUES(3,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.306283+00:00','Комплект проверен');
INSERT INTO "operator_log" VALUES(4,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.308691+00:00','Настройка базы данных');
INSERT INTO "operator_log" VALUES(5,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.310911+00:00','Запуск сервисов');
INSERT INTO "operator_log" VALUES(6,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.314396+00:00','Проверка доступности');
INSERT INTO "operator_log" VALUES(7,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.317270+00:00','Завершение операции');
INSERT INTO "operator_log" VALUES(8,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.319569+00:00','Операция завершена');
INSERT INTO "operator_log" VALUES(9,'8e7dda65-c945-410c-a33f-97894a89a1fb','2026-12-09T16:14:32.321984+00:00','Installation finished');
INSERT INTO "operator_log" VALUES(10,'70f21301-d122-42e3-9d64-05de26266a1a','2026-12-09T16:14:32.329718+00:00','Запрос принят');
INSERT INTO "operator_log" VALUES(11,'70f21301-d122-42e3-9d64-05de26266a1a','2026-12-09T16:14:32.335709+00:00','Подготовка комплекта');
INSERT INTO "operator_log" VALUES(12,'70f21301-d122-42e3-9d64-05de26266a1a','2026-12-09T16:14:32.338186+00:00','Подготовка комплекта (registry_unavailable)');
INSERT INTO "operator_log" VALUES(13,'70f21301-d122-42e3-9d64-05de26266a1a','2026-12-09T16:14:32.343150+00:00','Операция отменена');
INSERT INTO "operator_log" VALUES(14,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.349382+00:00','Запрос принят');
INSERT INTO "operator_log" VALUES(15,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.354069+00:00','Подготовка комплекта');
INSERT INTO "operator_log" VALUES(16,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.356487+00:00','Комплект проверен');
INSERT INTO "operator_log" VALUES(17,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.359621+00:00','Начало обслуживания');
INSERT INTO "operator_log" VALUES(18,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.362556+00:00','Создание резервной копии');
INSERT INTO "operator_log" VALUES(19,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.365605+00:00','Backup verified');
INSERT INTO "operator_log" VALUES(20,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.368402+00:00','Настройка базы данных');
INSERT INTO "operator_log" VALUES(21,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.371102+00:00','Запуск сервисов');
INSERT INTO "operator_log" VALUES(22,'2d60004c-b84b-4878-9626-c0429a2bb0fa','2026-12-09T16:14:32.373585+00:00','Starting the target installation manager');
CREATE UNIQUE INDEX one_active_operation
    ON operations(instance_id) WHERE finished_at IS NULL
    ;
CREATE INDEX operation_event_cursor ON events(operation_id, cursor);
CREATE INDEX operator_log_cursor
                ON operator_log(operation_id, cursor);
COMMIT;
