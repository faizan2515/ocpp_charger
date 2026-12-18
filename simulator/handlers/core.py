import json
import logging
import re

from ocpp.routing import after, on
from ocpp.v16 import call_result
from ocpp.v16.enums import (
    AvailabilityStatus,
    AvailabilityType,
    ChargePointStatus,
    ClearCacheStatus,
    ConfigurationStatus,
    DataTransferStatus,
    Reason,
    RemoteStartStopStatus,
    ResetStatus,
    UnlockStatus,
)

from ..constants import VENDOR
from ..security_flows import PNC_VENDOR

logger = logging.getLogger(__name__)

AUTH_KEY = re.compile(r"(?:[0-9A-Fa-f]{2}){8,20}")


class CoreHandlers:
    @on("ChangeAvailability")
    async def change_availability(self, connector_id, type):
        charger = self.charger
        if connector_id and connector_id not in charger.connectors:
            return call_result.ChangeAvailability(status=AvailabilityStatus.rejected)

        targets = (
            [charger.connectors[connector_id]]
            if connector_id
            else list(charger.connectors.values())
        )
        for connector in targets:
            connector.operative = type == AvailabilityType.operative
        busy = any(c.transaction_id for c in targets)
        return call_result.ChangeAvailability(
            status=(
                AvailabilityStatus.scheduled if busy else AvailabilityStatus.accepted
            )
        )

    @after("ChangeAvailability")
    async def after_change_availability(self, connector_id, type):
        for connector in self.charger.connectors.values():
            if connector_id not in (0, connector.id) or connector.transaction_id:
                continue  # running transactions apply it when they finish
            wanted = connector.idle_status
            if connector.status != wanted and connector.status in (
                ChargePointStatus.available,
                ChargePointStatus.unavailable,
            ):
                await self.charger.set_status(connector, wanted)

    @on("ChangeConfiguration")
    async def change_configuration(self, key, value):
        if key == "AuthorizationKey":
            return call_result.ChangeConfiguration(status=self._set_auth_key(value))
        if key == "SecurityProfile":
            # Applied once the reply is sent: after_change_configuration
            ok = self.charger.security.check_profile(value, bool(self.charger.auth_key))
            self.new_profile = int(value) if ok else None
            return call_result.ChangeConfiguration(
                status=ConfigurationStatus.accepted if ok else ConfigurationStatus.rejected
            )
        entry = self.charger.config.get(key)
        if not entry:
            status = ConfigurationStatus.not_supported
        elif entry[1]:
            status = ConfigurationStatus.rejected
        elif entry[0].isdigit() and not value.isdigit():
            status = ConfigurationStatus.rejected
        else:
            entry[0] = value
            if key == "HeartbeatInterval":
                self.charger.interval = max(int(value), 1)
            status = ConfigurationStatus.accepted
        return call_result.ChangeConfiguration(status=status)

    @after("ChangeConfiguration")
    async def after_change_configuration(self, key, value):
        if key == "SecurityProfile" and getattr(self, "new_profile", None):
            profile, self.new_profile = self.new_profile, None
            await self.charger.switch_profile(profile)

    def _set_auth_key(self, value):
        """Used from the next connection on (OCPP-J 6.2.2)."""
        if not AUTH_KEY.fullmatch(value):
            return ConfigurationStatus.rejected
        self.charger.auth_key = value
        logger.info(f"New AuthorizationKey {value}: use --password {value}")
        return ConfigurationStatus.accepted

    @on("GetConfiguration")
    async def get_configuration(self, key=None):
        config = self.charger.config
        # AuthorizationKey is write-only: not reported at all
        requested = [k for k in key or config if k != "AuthorizationKey"]
        return call_result.GetConfiguration(
            configuration_key=[
                {"key": k, "value": config[k][0], "readonly": config[k][1]}
                for k in requested
                if k in config
            ],
            unknown_key=[k for k in requested if k not in config],
        )

    @on("ClearCache")
    async def clear_cache(self):
        return call_result.ClearCache(status=ClearCacheStatus.accepted)

    @on("DataTransfer")
    async def data_transfer(self, vendor_id, message_id=None, data=None):
        """
        Vendor messages under vendorId VENDOR: Echo returns the data, GetStatus
        the state of the connectors as JSON, Display shows the data on the
        screen (prints it). Without a messageId the data comes back too.
        """
        if vendor_id == PNC_VENDOR:
            status, reply = self.pnc_request(message_id, data)
            return call_result.DataTransfer(
                status=status, data=json.dumps(reply) if reply is not None else None
            )
        if vendor_id != VENDOR:
            return call_result.DataTransfer(status=DataTransferStatus.unknown_vendor_id)
        if message_id in (None, "Echo"):
            return call_result.DataTransfer(
                status=DataTransferStatus.accepted, data=data
            )
        if message_id == "GetStatus":
            state = {
                str(c.id): {
                    "status": c.status,
                    "meterWh": round(c.meter),
                    "soc": round(c.soc),
                    "transactionId": c.transaction_id,
                }
                for c in self.charger.connectors.values()
            }
            return call_result.DataTransfer(
                status=DataTransferStatus.accepted, data=json.dumps(state)
            )
        if message_id == "Display":
            if not data:
                return call_result.DataTransfer(status=DataTransferStatus.rejected)
            print(f"[display] {data}", flush=True)
            return call_result.DataTransfer(status=DataTransferStatus.accepted)
        return call_result.DataTransfer(status=DataTransferStatus.unknown_message_id)

    @after("DataTransfer")
    async def after_data_transfer(self, vendor_id, message_id=None, data=None):
        if vendor_id == PNC_VENDOR and getattr(self, "pnc_sign_requested", False):
            self.pnc_sign_requested = False
            await self.charger.sign_v2g_certificate()

    @on("RemoteStartTransaction")
    async def remote_start(self, id_tag, connector_id=None, charging_profile=None):
        connector = self._connector_for(id_tag, connector_id)
        if not connector:
            return call_result.RemoteStartTransaction(
                status=RemoteStartStopStatus.rejected
            )
        authorize = self.charger.config["AuthorizeRemoteTxRequests"][0] == "true"
        self.charger.spawn(
            self.charger.start_transaction(
                connector, id_tag, authorize, charging_profile
            )
        )
        return call_result.RemoteStartTransaction(status=RemoteStartStopStatus.accepted)

    def _connector_for(self, id_tag, connector_id):
        for connector in self.charger.connectors.values():
            if connector_id not in (None, connector.id):
                continue
            if connector.status in (
                ChargePointStatus.available,
                ChargePointStatus.preparing,
            ) or (
                connector.status == ChargePointStatus.reserved
                and connector.id_tag == id_tag
            ):
                return connector
        return None

    @on("RemoteStopTransaction")
    async def remote_stop(self, transaction_id):
        for connector in self.charger.connectors.values():
            if connector.transaction_id == transaction_id:
                self.charger.spawn(
                    self.charger.stop_transaction(connector, Reason.remote)
                )
                return call_result.RemoteStopTransaction(
                    status=RemoteStartStopStatus.accepted
                )
        return call_result.RemoteStopTransaction(status=RemoteStartStopStatus.rejected)

    @on("Reset")
    async def reset(self, type):
        return call_result.Reset(status=ResetStatus.accepted)

    @after("Reset")
    async def after_reset(self, type):
        await self.charger.reset(type)

    @on("UnlockConnector")
    async def unlock_connector(self, connector_id):
        connector = self.charger.connectors.get(connector_id)
        if not connector:
            return call_result.UnlockConnector(status=UnlockStatus.not_supported)
        if connector.transaction_id:
            self.charger.spawn(
                self.charger.stop_transaction(connector, Reason.unlock_command)
            )
        return call_result.UnlockConnector(status=UnlockStatus.unlocked)
