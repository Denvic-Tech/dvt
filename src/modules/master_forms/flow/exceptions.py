from ..domain import MasterFormsDomainError


class MasterFormInvalidNameError(MasterFormsDomainError):
    status_code = 422
    name = "MASTER_FORM_INVALID_NAME"
    code = "MASTER_FORMS_014"
    category = "MASTER_FORM_INVALID_NAME"
    description = "Master form name must not be empty"


class MasterFormRowPositionError(MasterFormsDomainError):
    status_code = 422
    name = "MASTER_FORM_INVALID_ROW_POSITION"
    code = "MASTER_FORMS_015"
    category = "MASTER_FORM_INVALID_ROW_POSITION"
    description = "Master form row position is invalid"


class MasterFormBusyError(MasterFormsDomainError):
    status_code = 409
    name = "MASTER_FORM_BUSY"
    code = "MASTER_FORMS_016"
    category = "MASTER_FORM_BUSY"
    description = "Another editor is working on this master form"
