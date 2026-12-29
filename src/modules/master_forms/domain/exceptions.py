from __future__ import annotations

from src.exception_registry import RegisteredException

from .value_objects import DependentProjectUsage, RowValidationIssue


class MasterFormsDomainError(RegisteredException):
    status_code = 400
    name = "MASTER_FORMS_DOMAIN_ERROR"
    code = "MASTER_FORMS_001"
    category = "MASTER_FORMS_DOMAIN_ERROR"
    description = "Master forms domain error"

    def __init__(self, message: str | None = None):
        super().__init__()
        Exception.__init__(self, message or self.description)


class MasterFormNotFoundError(MasterFormsDomainError):
    status_code = 404
    name = "MASTER_FORM_NOT_FOUND"
    code = "MASTER_FORMS_002"
    category = "MASTER_FORM_NOT_FOUND"
    description = "Master form was not found"

    def __init__(self, form_id: str):
        super().__init__(f"Master form not found: {form_id}")
        self.form_id = form_id


class MasterFormAccessDeniedError(MasterFormsDomainError):
    status_code = 403
    name = "MASTER_FORM_ACCESS_DENIED"
    code = "MASTER_FORMS_003"
    category = "MASTER_FORM_ACCESS_DENIED"
    description = "Access to master form is denied"


class MasterFormDuplicateNameError(MasterFormsDomainError):
    status_code = 409
    name = "MASTER_FORM_DUPLICATE_NAME"
    code = "MASTER_FORMS_004"
    category = "MASTER_FORM_DUPLICATE_NAME"
    description = "A master form with this name already exists in the organization"

    def __init__(self, name: str):
        super().__init__(f"Master form '{name}' already exists in this organization")
        self.form_name = name


class MasterFormVersionNotFoundError(MasterFormsDomainError):
    status_code = 404
    name = "MASTER_FORM_VERSION_NOT_FOUND"
    code = "MASTER_FORMS_005"
    category = "MASTER_FORM_VERSION_NOT_FOUND"
    description = "Master form version was not found"

    def __init__(self, form_id: str, version: int | str | None = None):
        suffix = f" (version={version})" if version is not None else ""
        super().__init__(f"Master form version not found for form {form_id}{suffix}")
        self.form_id = form_id
        self.version = version


class MasterFormDuplicateTagError(MasterFormsDomainError):
    status_code = 409
    name = "MASTER_FORM_DUPLICATE_TAG"
    code = "MASTER_FORMS_006"
    category = "MASTER_FORM_DUPLICATE_TAG"
    description = "Version tag is already used by another version of this master form"

    def __init__(self, tag: str):
        super().__init__(f"Version tag '{tag}' is already assigned to another version of this form")
        self.tag = tag


class MasterFormSchemaInvalidError(MasterFormsDomainError):
    status_code = 422
    name = "MASTER_FORM_SCHEMA_INVALID"
    code = "MASTER_FORMS_007"
    category = "MASTER_FORM_SCHEMA_INVALID"
    description = "Master form schema specification is invalid"


class MasterFormRowValidationError(MasterFormsDomainError):
    status_code = 422
    name = "MASTER_FORM_ROW_VALIDATION_FAILED"
    code = "MASTER_FORMS_008"
    category = "MASTER_FORM_ROW_VALIDATION_FAILED"
    description = "One or more master form rows failed schema validation"

    def __init__(
        self,
        issues: tuple[RowValidationIssue, ...] | list[RowValidationIssue],
        message: str | None = None,
    ):
        normalized = tuple(issues)
        super().__init__(
            message or f"Row validation failed with {len(normalized)} issue(s)"
        )
        self.issues = normalized


class MasterFormConcurrencyConflictError(MasterFormsDomainError):
    status_code = 409
    name = "MASTER_FORM_CONCURRENCY_CONFLICT"
    code = "MASTER_FORMS_009"
    category = "MASTER_FORM_CONCURRENCY_CONFLICT"
    description = "Master form was modified concurrently by another user"

    def __init__(
        self,
        message: str | None = None,
        *,
        conflicting_row_ids: tuple[str, ...] = (),
        expected_rev: int | None = None,
        actual_rev: int | None = None,
    ):
        super().__init__(message or self.description)
        self.conflicting_row_ids = conflicting_row_ids
        self.expected_rev = expected_rev
        self.actual_rev = actual_rev


class MasterFormDraftStateError(MasterFormsDomainError):
    status_code = 409
    name = "MASTER_FORM_DRAFT_STATE_CONFLICT"
    code = "MASTER_FORMS_010"
    category = "MASTER_FORM_DRAFT_STATE_CONFLICT"
    description = "Operation is not allowed in the current master form draft/version state"


class MasterFormInUseError(MasterFormsDomainError):
    status_code = 409
    name = "MASTER_FORM_IN_USE"
    code = "MASTER_FORMS_011"
    category = "MASTER_FORM_IN_USE"
    description = "Master form cannot be deleted while referenced by active projects"

    def __init__(
        self,
        form_id: str,
        usages: tuple[DependentProjectUsage, ...] | list[DependentProjectUsage] | None,
    ):
        self.form_id = form_id
        self.usages = tuple(usages) if usages is not None else None
        if self.usages is None:
            self.description = "This master form is in use and cannot be deleted."
            super().__init__(self.description)
        else:
            super().__init__(
                f"Master form {form_id} is referenced by {len(self.usages)} project node(s)"
            )


class MasterFormLimitExceededError(MasterFormsDomainError):
    status_code = 413
    name = "MASTER_FORM_LIMIT_EXCEEDED"
    code = "MASTER_FORMS_012"
    category = "MASTER_FORM_LIMIT_EXCEEDED"
    description = "Master form row or upload size limit exceeded"


class MasterFormExcelInvalidError(MasterFormsDomainError):
    status_code = 422
    name = "MASTER_FORM_EXCEL_INVALID"
    code = "MASTER_FORMS_013"
    category = "MASTER_FORM_EXCEL_INVALID"
    description = "Excel file could not be parsed for master form import"
