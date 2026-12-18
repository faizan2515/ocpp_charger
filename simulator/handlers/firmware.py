import asyncio
from datetime import datetime

from ocpp.routing import after, on
from ocpp.v16 import call, call_result
from ocpp.v16.enums import DiagnosticsStatus, FirmwareStatus

from ..utils import parse_time, seconds_until


class FirmwareHandlers:
    """
    Only the messages are simulated, no file is transferred. A location with
    `fail-upload`, `fail-download` or `fail-install` in it makes that step fail.
    """

    @on("GetDiagnostics")
    async def get_diagnostics(self, location, **kwargs):
        return call_result.GetDiagnostics(
            file_name=f"diagnostics-{self.id}-{datetime.now():%Y%m%d%H%M%S}.log"
        )

    @after("GetDiagnostics")
    async def after_get_diagnostics(self, location, **kwargs):
        last = (
            DiagnosticsStatus.upload_failed
            if "fail-upload" in location
            else DiagnosticsStatus.uploaded
        )
        for status in (DiagnosticsStatus.uploading, last):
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
        if "fail-download" in location:
            steps = (FirmwareStatus.downloading, FirmwareStatus.download_failed)
        elif "fail-install" in location:
            steps = (
                FirmwareStatus.downloading,
                FirmwareStatus.downloaded,
                FirmwareStatus.installing,
                FirmwareStatus.installation_failed,
            )
        else:
            steps = (
                FirmwareStatus.downloading,
                FirmwareStatus.downloaded,
                FirmwareStatus.installing,
                FirmwareStatus.installed,
            )
        for status in steps:
            await self.charger.request(call.FirmwareStatusNotification(status=status))
            await asyncio.sleep(1)
