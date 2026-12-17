from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.app_settings.public import get_app_settings

from ..domain.gateways import FormLimitsGateway
from ..domain.value_objects import MasterFormsLimits


class AppSettingsFormLimitsGateway(FormLimitsGateway):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_limits(self) -> MasterFormsLimits:
        try:
            settings = await get_app_settings(self._session)
        except OperationalError as error:
            if (
                self._session.get_bind().dialect.name == "sqlite"
                and str(error.orig) == "no such table: app_setting_values"
            ):
                return MasterFormsLimits()
            raise
        return MasterFormsLimits(
            max_rows_per_form=settings.master_forms.max_rows_per_form,
            max_excel_upload_mb=settings.master_forms.max_excel_upload_mb,
        )
