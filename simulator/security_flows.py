"""What the charger does on its own for security: events, certificate requests, profile changes."""

import asyncio
import json
import logging

from ocpp.v16 import call

from .security import Security
from .utils import parse_time, seconds_until, utc_now

logger = logging.getLogger(__name__)

PNC_VENDOR = "org.openchargealliance.iso15118pnc"


class SecurityMixin:
    def init_security(self, options):
        self.security = Security(options, self.config)
        # Sent once the next boot is accepted: why the charger (re)started
        self.boot_reason = "StartupOfTheDevice"
        self.log_upload = None  # (request id, status) of the last GetLog
        self.signed_firmware = None  # (request id, status) of the last SignedUpdateFirmware

    async def security_event(self, event_type, tech_info=None):
        """SecurityEventNotification (whitepaper A04)."""
        logger.info(f"Security event {event_type}" + (f": {tech_info}" if tech_info else ""))
        await self.request(call.SecurityEventNotification(type=event_type, timestamp=utc_now(), tech_info=tech_info))

    # ---- Certificates (A02, and ISO 15118 over DataTransfer) ----

    async def sign_certificate(self):
        csr = self.security.request("ChargePointCertificate")
        reply = await self.request(call.SignCertificate(csr=csr))
        logger.info(f"SignCertificate: {reply.status}")

    async def sign_v2g_certificate(self):
        csr = self.security.request("V2GCertificate")
        reply = await self.request(
            call.DataTransfer(
                vendor_id=PNC_VENDOR,
                message_id="SignCertificate",
                data=json.dumps({"csr": csr, "certificateType": "V2GCertificate"}),
            )
        )
        logger.info(f"SignCertificate (ISO 15118): {reply.status} {reply.data}")

    # ---- Security profile (A05) ----

    async def switch_profile(self, profile):
        """Reconnect with the new profile; back to the old one if that fails (A05.FR.06/07)."""
        security = self.security
        security.fallback = security.profile
        security.profile = profile
        logger.info(f"Security profile {security.fallback} to {profile}: reconnecting")
        if self.link:
            await self.link.disconnect()

    # ---- Logs (N01) and signed firmware (L01) ----

    async def upload_log(self, request_id, location):
        for status in ("Uploading", "UploadFailure" if "fail-upload" in location else "Uploaded"):
            self.log_upload = (request_id, status)
            await self.request(call.LogStatusNotification(status=status, request_id=request_id))
            await asyncio.sleep(1)

    async def firmware_status(self, request_id, status):
        self.signed_firmware = (request_id, status)
        await self.request(call.SignedFirmwareStatusNotification(status=status, request_id=request_id))

    async def update_signed_firmware(self, request_id, firmware):
        """
        Only the messages are simulated. A location with `bad-signature`,
        `fail-download` or `fail-install` in it makes that step fail.
        """
        location = firmware["location"]
        await asyncio.sleep(seconds_until(parse_time(firmware["retrieve_date_time"])))
        await self.firmware_status(request_id, "Downloading")
        await asyncio.sleep(1)
        if "fail-download" in location:
            await self.firmware_status(request_id, "DownloadFailed")
            return
        await self.firmware_status(request_id, "Downloaded")
        if "bad-signature" in location:
            # L01.FR.03: InvalidSignature and a security event
            await self.firmware_status(request_id, "InvalidSignature")
            await self.security_event("InvalidFirmwareSignature", f"Firmware from {location}")
            return
        await self.firmware_status(request_id, "SignatureVerified")
        if firmware.get("install_date_time"):
            await self.firmware_status(request_id, "InstallScheduled")
            await asyncio.sleep(seconds_until(parse_time(firmware["install_date_time"])))
        await self.firmware_status(request_id, "Installing")
        await asyncio.sleep(1)
        if "fail-install" in location:
            await self.firmware_status(request_id, "InstallationFailed")
            return
        await self.firmware_status(request_id, "Installed")
        await self.security_event("FirmwareUpdated", f"Firmware from {location}")
