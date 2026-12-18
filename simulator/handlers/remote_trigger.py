from ocpp.routing import after, on
from ocpp.v16 import call, call_result
from ocpp.v16.enums import DiagnosticsStatus, FirmwareStatus, TriggerMessageStatus


class RemoteTriggerHandlers:
    @on("TriggerMessage")
    async def trigger_message(self, requested_message, connector_id=None):
        if connector_id and connector_id not in self.charger.connectors:
            return call_result.TriggerMessage(status=TriggerMessageStatus.rejected)
        if requested_message == "BootNotification" and self.charger.online.is_set():
            # Recommended once accepted (OCPP 1.6 errata 3.35)
            return call_result.TriggerMessage(status=TriggerMessageStatus.rejected)
        return call_result.TriggerMessage(status=TriggerMessageStatus.accepted)

    @after("TriggerMessage")
    async def after_trigger_message(self, requested_message, connector_id=None):
        charger = self.charger
        targets = [
            c for c in charger.connectors.values() if connector_id in (None, 0, c.id)
        ]
        if requested_message == "BootNotification":
            charger.boot_now.set()  # on_connected boots again
        elif requested_message == "Heartbeat":
            await charger.request(call.Heartbeat())
        elif requested_message == "DiagnosticsStatusNotification":
            await charger.request(
                call.DiagnosticsStatusNotification(status=DiagnosticsStatus.idle)
            )
        elif requested_message == "FirmwareStatusNotification":
            await charger.request(
                call.FirmwareStatusNotification(status=FirmwareStatus.idle)
            )
        elif requested_message == "StatusNotification":
            for connector in targets:
                await charger.send_status(connector)
        elif requested_message == "MeterValues":
            for connector in targets:
                await charger.send_meter_values(connector)
