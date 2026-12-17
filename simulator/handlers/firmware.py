import asyncio
from datetime import datetime

from ocpp.routing import after, on
from ocpp.v16 import call, call_result
from ocpp.v16.enums import DiagnosticsStatus, FirmwareStatus

from ..utils import parse_time, seconds_until


class FirmwareHandlers:
    """Only the messages are simulated, no file is transferred."""

    @on("GetDiagnostics")
    async def get_diagnostics(self, location, **kwargs):
        return call_result.GetDiagnostics(
            file_name=f"diagnostics-{self.id}-{datetime.now():%Y%m%d%H%M%S}.log"
        )

    @after("GetDiagnostics")
    async def after_get_diagnostics(self, **kwargs):
        for status in (DiagnosticsStatus.uploading, DiagnosticsStatus.uploaded):
            await self.charger.request(
                call.DiagnosticsStatusNotification(status=status)
            )
            await asyncio.sleep(1)

    @on("UpdateFirmware")
    async def update_firmware(self, location, retrieve_date, **kwargs):
        return call_result.UpdateFirmware()

    @after("UpdateFirmware")
    async def after_update_firmware(self, location, retrieve_date, **kwargs):
        await asyncio.sleep(seconds_until(parse_time(retrieve_date)))
        for status in (
            FirmwareStatus.downloading,
            FirmwareStatus.downloaded,
            FirmwareStatus.installing,
            FirmwareStatus.installed,
        ):
            await self.charger.request(call.FirmwareStatusNotification(status=status))
            await asyncio.sleep(1)
