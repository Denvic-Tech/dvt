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
CREATE TABLE identity (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        instance_id TEXT NOT NULL UNIQUE,
        metadata TEXT NOT NULL
    );
INSERT INTO "identity" VALUES(1,'34dfd550-7cbb-4221-93c4-536e2c25fdcb','{"compose_project":"dvt","data_dir":"/var/lib/dvt-setup","manager_address":"0.0.0.0","manager_port":8888,"public_url":"http://93.184.215.14"}');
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
CREATE TABLE operator_log (
                cursor INTEGER PRIMARY KEY, operation_id TEXT NOT NULL REFERENCES operations(id),
                at TEXT NOT NULL, message TEXT NOT NULL
            );
CREATE UNIQUE INDEX one_active_operation
    ON operations(instance_id) WHERE finished_at IS NULL
    ;
CREATE INDEX operation_event_cursor ON events(operation_id, cursor);
CREATE INDEX operator_log_cursor
                ON operator_log(operation_id, cursor);
COMMIT;
