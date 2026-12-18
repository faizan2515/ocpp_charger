"""
The OCPP 1.6 security extension (whitepaper edition 3): certificates, logs,
signed firmware, ExtendedTriggerMessage. The profile change is ChangeConfiguration
SecurityProfile, in core.py.
"""

from datetime import datetime

from ocpp.routing import after, on
from ocpp.v16 import call, call_result

from ..security import CS_ROOT


def camel_hash_data(data):
    """certificateHashData as sent: the ocpp library hands it over in snake_case."""
    return {
        "hashAlgorithm": data.get("hash_algorithm"),
        "issuerNameHash": data.get("issuer_name_hash"),
        "issuerKeyHash": data.get("issuer_key_hash"),
        "serialNumber": data.get("serial_number"),
    }


class SecurityHandlers:
    @on("ExtendedTriggerMessage")
    async def extended_trigger_message(self, requested_message, connector_id=None):
        if connector_id and connector_id not in self.charger.connectors:
            return call_result.ExtendedTriggerMessage(status="Rejected")
        if requested_message == "BootNotification" and self.charger.online.is_set():
            return call_result.ExtendedTriggerMessage(status="Rejected")
        return call_result.ExtendedTriggerMessage(status="Accepted")

    @after("ExtendedTriggerMessage")
    async def after_extended_trigger_message(self, requested_message, connector_id=None):
        charger = self.charger
        if requested_message == "SignChargePointCertificate":
            await charger.sign_certificate()
        elif requested_message == "LogStatusNotification":
            request_id, status = charger.log_upload or (None, "Idle")
            if status not in ("Uploading",):
                request_id, status = None, "Idle"
            await charger.request(call.LogStatusNotification(status=status, request_id=request_id))
        elif requested_message == "FirmwareStatusNotification":
            request_id, status = charger.signed_firmware or (None, "Idle")
            if status in ("Installed", "InstallationFailed", "DownloadFailed", "InvalidSignature"):
                request_id, status = None, "Idle"
            await charger.request(call.SignedFirmwareStatusNotification(status=status, request_id=request_id))
        else:
            await self.after_trigger_message(requested_message, connector_id)

    @on("CertificateSigned")
    async def certificate_signed(self, certificate_chain):
        if self.charger.security.accept_chain("ChargePointCertificate", certificate_chain, CS_ROOT):
            return call_result.CertificateSigned(status="Accepted")
        # A02.FR.08
        self.charger.spawn(self.charger.security_event("InvalidChargePointCertificate", "Chain not accepted"))
        return call_result.CertificateSigned(status="Rejected")

    @on("InstallCertificate")
    async def install_certificate(self, certificate_type, certificate):
        return call_result.InstallCertificate(status=self.charger.security.install(certificate_type, certificate))

    @on("GetInstalledCertificateIds")
    async def get_installed_certificate_ids(self, certificate_type):
        found = [data for _, data, _ in self.charger.security.installed([certificate_type])]
        if not found:
            return call_result.GetInstalledCertificateIds(status="NotFound")
        return call_result.GetInstalledCertificateIds(status="Accepted", certificate_hash_data=found)

    @on("DeleteCertificate")
    async def delete_certificate(self, certificate_hash_data):
        status = self.charger.security.delete(camel_hash_data(certificate_hash_data))
        return call_result.DeleteCertificate(status=status)

    @on("GetLog")
    async def get_log(self, log_type, request_id, log, retries=None, retry_interval=None):
        kind = "security" if log_type == "SecurityLog" else "diagnostics"
        return call_result.GetLog(
            status="Accepted", filename=f"{kind}-{self.id}-{datetime.now():%Y%m%d%H%M%S}.log"
        )

    @after("GetLog")
    async def after_get_log(self, log_type, request_id, log, retries=None, retry_interval=None):
        await self.charger.upload_log(request_id, log["remote_location"])

    @on("SignedUpdateFirmware")
    async def signed_update_firmware(self, request_id, firmware, retries=None, retry_interval=None):
        if not self.charger.security.signing_certificate_ok(firmware["signing_certificate"]):
            # L01.FR.02
            self.charger.spawn(
                self.charger.security_event("InvalidFirmwareSigningCertificate", "Unreadable or expired")
            )
            return call_result.SignedUpdateFirmware(status="InvalidCertificate")
        return call_result.SignedUpdateFirmware(status="Accepted")

    @after("SignedUpdateFirmware")
    async def after_signed_update_firmware(self, request_id, firmware, retries=None, retry_interval=None):
        if self.charger.security.signing_certificate_ok(firmware["signing_certificate"]):
            await self.charger.update_signed_firmware(request_id, firmware)

