"""
ISO 15118 Plug & Charge with OCPP 1.6 (OCA application note): the central
system's messages, as JSON in a DataTransfer of vendorId PNC_VENDOR. There is no
car: Authorize and the rest of what a charger asks are sent with the console
command `data`.
"""

import json
import logging

from ..security import MO_ROOT, V2G_CHAIN, V2G_ROOT

logger = logging.getLogger(__name__)

PNC_TYPES = (V2G_ROOT, MO_ROOT, V2G_CHAIN)


class Iso15118Handlers:
    def pnc_request(self, message_id, data):
        """(DataTransfer status, reply data as a dict) of a Plug & Charge message."""
        handler = {
            "InstallCertificate": self._pnc_install,
            "GetInstalledCertificateIds": self._pnc_installed,
            "DeleteCertificate": self._pnc_delete,
            "CertificateSigned": self._pnc_certificate_signed,
            "TriggerMessage": self._pnc_trigger,
        }.get(message_id)
        if handler is None:
            return "UnknownMessageId", None
        try:
            request = json.loads(data or "{}")
        except ValueError:
            return "Rejected", None
        if not isinstance(request, dict):
            return "Rejected", None
        return "Accepted", handler(request)

    def _pnc_install(self, request):
        if request.get("certificateType") not in (V2G_ROOT, MO_ROOT):
            return {"status": "Rejected"}
        return {"status": self.charger.security.install(request["certificateType"], request.get("certificate", ""))}

    def _pnc_installed(self, request):
        types = request.get("certificateType") or list(PNC_TYPES)
        found = self.charger.security.installed(types)
        if not found:
            return {"status": "NotFound"}
        chain = []
        for certificate_type, data, children in found:
            entry = {"certificateType": certificate_type, "certificateHashData": data}
            if children:
                entry["childCertificateHashData"] = children
            chain.append(entry)
        return {"status": "Accepted", "certificateHashDataChain": chain}

    def _pnc_delete(self, request):
        return {"status": self.charger.security.delete(request.get("certificateHashData") or {})}

    def _pnc_certificate_signed(self, request):
        accepted = self.charger.security.accept_chain("V2GCertificate", request.get("certificateChain", ""), V2G_ROOT)
        return {"status": "Accepted" if accepted else "Rejected"}

    def _pnc_trigger(self, request):
        # The note's TriggerMessage has no fields; OCPP 2.0.1's names SignV2GCertificate
        if request.get("requestedMessage", "SignV2GCertificate") != "SignV2GCertificate":
            return {"status": "Rejected"}
        self.pnc_sign_requested = True  # sent once the reply is: see core.after_data_transfer
        return {"status": "Accepted"}
