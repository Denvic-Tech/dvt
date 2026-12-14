from enum import StrEnum


class FieldKind(StrEnum):
    STRING = "STRING"
    INT = "INT"
    DECIMAL = "DECIMAL"
    BOOLEAN = "BOOLEAN"
    DATE = "DATE"
    DATETIME = "DATETIME"
    CHOICE = "CHOICE"
    # Reserved for V2+ extensions (cross-form references and computed formulas).
    FORM_REF = "FORM_REF"
    COMPUTED = "COMPUTED"


V1_ACTIVE_FIELD_KINDS: frozenset[FieldKind] = frozenset(
    {
        FieldKind.STRING,
        FieldKind.INT,
        FieldKind.DECIMAL,
        FieldKind.BOOLEAN,
        FieldKind.DATE,
        FieldKind.DATETIME,
        FieldKind.CHOICE,
    }
)


class FormVersionStatus(StrEnum):
    ACTIVE = "ACTIVE"
    MIGRATING = "MIGRATING"
    LOCKED = "LOCKED"


class FormPopulateMode(StrEnum):
    MANUAL = "MANUAL"
    AUTO_SYNC = "AUTO_SYNC"
    EXTERNAL_PROVIDER = "EXTERNAL_PROVIDER"


class FormStorageKind(StrEnum):
    INTERNAL_DB = "INTERNAL_DB"
    EXTERNAL_CONNECTION = "EXTERNAL_CONNECTION"


class ExcelImportMode(StrEnum):
    REPLACE = "replace"
    APPEND = "append"
    UPSERT_BY_KEY = "upsert_by_key"


class VersionRestoreMode(StrEnum):
    KEEP_CURRENT_ROWS = "keep_current_rows"
    RESTORE_VERSION_ROWS = "restore_version_rows"


class SchemaChangeKind(StrEnum):
    NONE = "none"
    IN_PLACE = "in_place"
    NEW_VERSION = "new_version"
