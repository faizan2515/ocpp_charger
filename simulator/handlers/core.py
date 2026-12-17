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

    @on("GetConfiguration")
    async def get_configuration(self, key=None):
        config = self.charger.config
        requested = key or list(config)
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
        if vendor_id != VENDOR:
            return call_result.DataTransfer(status=DataTransferStatus.unknown_vendor_id)
        return call_result.DataTransfer(status=DataTransferStatus.accepted, data=data)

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
