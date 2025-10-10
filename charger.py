import asyncio
import logging
import random
import websockets

from datetime import datetime, timezone
from ocpp.v16 import ChargePoint as cp
from ocpp.v16 import call, call_result
from ocpp.routing import on
from ocpp.v16.enums import (
    RegistrationStatus,
    AuthorizationStatus,
    ChargePointStatus,
    ChargePointErrorCode,
    ReservationStatus,
    CancelReservationStatus,
    AvailabilityStatus,
    ConfigurationStatus,
    ResetStatus,
    ClearCacheStatus,
    RemoteStartStopStatus,
    Reason,
)


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

POINT_ID = "CP-000001"


class ChargePoint(cp):
    connectors = {
        1: {
            "status": "Unavailable",
            "transaction_id": None,  # Current transaction if charging
            "reservation_id": None,  # Current reservation id, if reserved
            "reserved_until": None,  # Expiry datetime of reservation
            "reservation_task": None,
            "id_tag": None,
            "meter": 0,
            "meter_task": None,
        },
        2: {
            "status": "Unavailable",
            "transaction_id": None,  # Current transaction if charging
            "reservation_id": None,  # Current reservation id, if reserved
            "reserved_until": None,  # Expiry datetime of reservation
            "reservation_task": None,
            "id_tag": None,
            "meter": 0,
            "meter_task": None,
        },
    }

    id_tag = "IDTAG"

    interval = 30

    async def authorize(self):
        request = call.Authorize(self.id_tag)
        response = await self.call(request)

        if response["id_tag_info"]["status"] == AuthorizationStatus.accepted:
            await self.start_transaction(id_tag=self.id_tag, connector_id=1)

    async def boot_notification(self):
        request = call.BootNotification(
            charge_box_serial_number="20430034",
            charge_point_model="G-PC1Z5BZ40",
            charge_point_serial_number="20430034",
            charge_point_vendor="Etrel",
            firmware_version="6.0:6.0",
            iccid="89852121912174784767",
            imsi="454120801478476",
            meter_serial_number="20430034",
            meter_type="IntegratedAfe",
        )
        response = await self.call(request)
        if response.status == RegistrationStatus.accepted:
            logger.info("Connected to central system.")
            # set connectors to Available after successful boot
            self.connectors[1]["status"] = ChargePointStatus.available
            self.connectors[2]["status"] = ChargePointStatus.available
            self.interval = response.interval
            asyncio.create_task(
                self.heartbeat(),
            )
            asyncio.create_task(
                self.status_notification(1, self.connectors[1]["status"]),
            )
            asyncio.create_task(
                self.status_notification(2, self.connectors[2]["status"]),
            )

    async def data_transfer(self):
        request = call.DataTransfer(
            vendor_id="Etrel",
            message_id="test_123",
            data="passing data from charger to central system",
        )
        await self.call(request)

    async def heartbeat(self):
        request = call.Heartbeat()
        while True:
            await asyncio.sleep(self.interval)
            await self.call(request)

    async def start_transaction(self, **kwargs):
        id_tag = kwargs.get("id_tag")
        connector_id = kwargs.get("connector_id")

        if connector_id is None:
            logger.error("⚠️ Both connectors occupied. Cannot start new transaction.")
            return

        self.connectors[connector_id]["id_tag"] = id_tag

        # send start transaction request
        request = call.StartTransaction(
            connector_id=connector_id,
            id_tag=id_tag,
            meter_start=self.connectors[connector_id]["meter"],
            timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + "Z",
            reservation_id=self.connectors[connector_id]["reservation_id"],
        )

        if self.connectors[connector_id]["reservation_id"] and self.connectors[
            connector_id
        ].get("reservation_task"):
            task = self.connectors[connector_id].get("reservation_task")
            if task:
                task.cancel()
            self.connectors[connector_id]["reservation_id"] = None
            self.connectors[connector_id]["reserved_until"] = None

        response = await self.call(request)

        status = (
            response.id_tag_info.get("status")
            if isinstance(response.id_tag_info, dict)
            else None
        )
        if status == AuthorizationStatus.accepted:
            logger.info(f"Transaction started on connector {connector_id}")
            self.connectors[connector_id]["status"] = (
                ChargePointStatus.charging
                if self.connectors[connector_id]["status"]
                == ChargePointStatus.preparing
                else ChargePointStatus.preparing
            )

            self.connectors[connector_id]["transaction_id"] = response.transaction_id
            asyncio.create_task(
                self.status_notification(
                    connector_id, self.connectors[connector_id]["status"]
                )
            )

            if self.connectors[connector_id]["status"] == ChargePointStatus.preparing:
                await asyncio.sleep(1)
                self.connectors[connector_id]["status"] = ChargePointStatus.charging
                asyncio.create_task(
                    self.status_notification(
                        connector_id, self.connectors[connector_id]["status"]
                    )
                )
                self.connectors[connector_id]["meter_task"] = asyncio.create_task(
                    self.meter_values(connector_id=connector_id)
                )
        else:
            logger.warning(f"Transaction rejected on connector {connector_id}")

    async def stop_transaction(self, **kwargs):
        connector_id = kwargs.get("connector_id")
        reason = kwargs.get("reason")
        task = self.connectors[connector_id].get("meter_task")
        if task:
            task.cancel()

        meter_stop = self.connectors[connector_id]["meter"]
        transaction_id = self.connectors[connector_id]["transaction_id"]
        id_tag = self.connectors[connector_id]["id_tag"]

        self.connectors[connector_id]["transaction_id"] = None
        self.connectors[connector_id]["id_tag"] = None

        request = call.StopTransaction(
            meter_stop=meter_stop,
            timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + "Z",
            transaction_id=transaction_id,
            reason=reason,
            id_tag=id_tag,
        )

        await self.call(request)

        self.connectors[connector_id]["status"] = (
            ChargePointStatus.finishing
            if self.connectors[connector_id]["status"] == ChargePointStatus.suspended_ev
            else ChargePointStatus.suspended_ev
        )

        asyncio.create_task(
            self.status_notification(
                connector_id, self.connectors[connector_id]["status"]
            )
        )

        if self.connectors[connector_id]["status"] == ChargePointStatus.suspended_ev:
            await asyncio.sleep(1)
            self.connectors[connector_id]["status"] = ChargePointStatus.finishing
            asyncio.create_task(
                self.status_notification(
                    connector_id, self.connectors[connector_id]["status"]
                )
            )
            await asyncio.sleep(120)
            self.connectors[connector_id]["status"] = ChargePointStatus.available
            asyncio.create_task(
                self.status_notification(
                    connector_id, self.connectors[connector_id]["status"]
                )
            )

    async def status_notification(self, connector_id, status):
        request = call.StatusNotification(
            info="",
            connector_id=connector_id,
            error_code=ChargePointErrorCode.no_error,
            status=status,
            timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + "Z",
            vendor_error_code="",
            vendor_id="",
        )

        await self.call(request)

    async def meter_values(self, connector_id):
        """Send periodic meter values during a transaction."""
        transaction_id = self.connectors[connector_id].get("transaction_id")

        if not transaction_id:
            logger.warning(f"No active transaction on connector {connector_id}")
            return

        try:
            while self.connectors[connector_id]["status"] == ChargePointStatus.charging:
                if random.random() < 0.05:  # ~5% chance each cycle
                    suspend_type = random.choice(
                        [
                            ChargePointStatus.suspended_ev,
                            ChargePointStatus.suspended_evse,
                        ]
                    )
                    self.connectors[connector_id]["status"] = suspend_type
                    asyncio.create_task(
                        self.status_notification(
                            connector_id, self.connectors[connector_id]["status"]
                        )
                    )
                    logger.info(
                        f"Connector {connector_id} switched to {suspend_type} for suspension"
                    )

                    # Stay suspended for 60–120 seconds
                    suspend_duration = random.randint(60, 120)
                    for _ in range(suspend_duration // 10):
                        await self._send_meter_values(
                            connector_id, transaction_id, suspended=True
                        )
                        await asyncio.sleep(10)

                    # Resume charging
                    self.connectors[connector_id]["status"] = ChargePointStatus.charging
                    asyncio.create_task(
                        self.status_notification(
                            connector_id, self.connectors[connector_id]["status"]
                        )
                    )
                    logger.info(f"Connector {connector_id} resumed charging")

                # Normal charging
                await self._send_meter_values(
                    connector_id, transaction_id, suspended=False
                )
                await asyncio.sleep(10)

        except asyncio.CancelledError:
            logger.info(f"MeterValues loop cancelled for connector {connector_id}")

    async def _send_meter_values(self, connector_id, transaction_id, suspended=False):
        """Helper to send meter values (normal or suspended)."""

        if suspended:
            l1, l2, l3, total_kw = 0, 0, 0, 0
            # Do NOT increment kWh
        else:
            l1 = random.uniform(10, 32)
            l2 = random.uniform(10, 32)
            l3 = random.uniform(10, 32)
            voltage = 230
            p1, p2, p3 = l1 * voltage, l2 * voltage, l3 * voltage
            total_kw = (p1 + p2 + p3) / 1000

        # Increase kWh register (Wh)
        self.connectors[connector_id]["meter"] += int(
            (total_kw * (10 / 3600) * 1000)
        )  # 10s interval

        request = call.MeterValues(
            connector_id=connector_id,
            transaction_id=transaction_id,
            meter_value=[
                {
                    "timestamp": datetime.now(timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%S"
                    )
                    + "Z",
                    "sampledValue": [
                        {
                            "unit": "A",
                            "phase": "L1",
                            "value": f"{l1:.2f}",
                            "measurand": "Current.Import",
                        },
                        {
                            "unit": "A",
                            "phase": "L2",
                            "value": f"{l2:.2f}",
                            "measurand": "Current.Import",
                        },
                        {
                            "unit": "A",
                            "phase": "L3",
                            "value": f"{l3:.2f}",
                            "measurand": "Current.Import",
                        },
                        {
                            "unit": "kWh",
                            "value": f"{self.connectors[connector_id]['meter']/1000:.5f}",
                            "measurand": "Energy.Active.Import.Register",
                        },
                        {"value": "49.96", "measurand": "Frequency"},
                        {
                            "unit": "kW",
                            "value": f"{total_kw:.2f}",
                            "measurand": "Power.Active.Import",
                        },
                        {
                            "unit": "Celsius",
                            "value": f"{random.uniform(40, 55):.1f}",
                            "measurand": "Temperature",
                        },
                    ],
                }
            ],
        )
        await self.call(request)

    @on("GetConfiguration")
    async def get_configuration(self, key):
        """
        Respond to a GetConfiguration request from the central system.

        :param key: Optional list of configuration keys requested.
        :return: call_result.GetConfiguration instance
        """
        all_config = {
            "AuthorizeRemoteTxRequests": {"value": True, "readonly": False},
            "ClockAlignedDataInterval": {"value": 60, "readonly": False},
            "ConnectionTimeOut": {"value": 60, "readonly": False},
            "ConnectorPhaseRotation": {
                "value": "0.RST,1.RST,2.RTS",
                "readonly": False,
            },
            "GetConfigurationMaxKeys": {"value": 20, "readonly": True},
            "HeartbeatInterval": {"value": self.interval, "readonly": False},
            "LocalAuthorizeOffline": {"value": True, "readonly": False},
            "LocalPreAuthorize": {"value": False, "readonly": False},
            "MeterValuesAlignedData": {"value": "", "readonly": False},
            "MeterValuesSampledData": {
                "value": "Current.L1,Current.L2,Current.L3,Energy.Active.Import.Register,Frequency,Power.Active.Total,Temperature",
                "readonly": False,
            },
            "MeterValueSampleInterval": {"value": 60, "readonly": False},
            "NumberOfConnectors": {"value": len(self.connectors), "readonly": True},
            "ResetRetries": {"value": 2, "readonly": False},
            "StopTransactionOnEVSideDisconnect": {"value": True, "readonly": False},
            "StopTransactionOnInvalidId": {"value": True, "readonly": False},
            "StopTxnAlignedData": {"value": True, "readonly": False},
            "StopTxnSampledData": {"value": "", "readonly": False},
            "SupportedFeatureProfiles": {"value": "", "readonly": True},
            "TransactionMessageAttempts": {"value": 3, "readonly": False},
            "TransactionMessageRetryInterval": {"value": 60, "readonly": False},
            "UnlockConnectorOnEVSideDisconnect": {"value": True, "readonly": False},
            "LocalAuthListEnabled": {"value": True, "readonly": False},
            "LocalAuthListMaxLength": {"value": 50, "readonly": True},
            "SendLocalListMaxLength": {"value": 50, "readonly": True},
            "ChargeProfileMaxStackLevel": {"value": 99, "readonly": True},
            "ChargingScheduleAllowedChargingRateUnit": {
                "value": "Current,Power",
                "readonly": True,
            },
            "ChargingScheduleMaxPeriods": {"value": 86400, "readonly": True},
            "MaxChargingProfilesInstalled": {"value": 100, "readonly": True},
        }
        # Normalize key to list
        if key is None or (isinstance(key, list) and len(key) == 0):
            requested_keys = list(all_config.keys())
        elif isinstance(key, str):
            requested_keys = [key]
        elif isinstance(key, list):
            requested_keys = key
        else:
            raise ValueError(f"Invalid key type: {type(key)}")

        configuration_key = []
        unknown_key = []

        for k in requested_keys:
            if k in all_config:
                value = all_config[k]["value"]
                # Convert Python bool to lowercase string for OCPP
                if isinstance(value, (bool, int, float)):
                    value = (
                        str(value).lower() if isinstance(value, bool) else str(value)
                    )
                configuration_key.append(
                    {
                        "key": k,
                        "value": value,
                        "readonly": all_config[k]["readonly"],
                    }
                )
            else:
                unknown_key.append(k)

        return call_result.GetConfiguration(
            configuration_key=configuration_key, unknown_key=unknown_key
        )

    @on("ReserveNow")
    async def reserve_now(self, **kwargs):
        # Extract fields safely
        connector_id = kwargs.get("connector_id")
        expiry_date = kwargs.get("expiry_date")
        id_tag = kwargs.get("id_tag")
        reservation_id = kwargs.get("reservation_id")

        # Check missing fields
        missing_fields = [
            f
            for f in ["connector_id", "expiry_date", "id_tag", "reservation_id"]
            if not kwargs.get(f)
        ]
        if missing_fields:
            missing_str = ", ".join(missing_fields)
            return call_result.ReserveNow(
                status="Rejected",
                status_info={"reason": f"Missing fields: {missing_str}"},
            )

        # Validate connector exists
        if connector_id not in self.connectors:
            return call_result.ReserveNow(
                status=ReservationStatus.rejected,
                status_info={"reason": f"Connector {connector_id} not found"},
            )

        # Check availability
        connector_status = self.connectors[connector_id]["status"]
        if connector_status != ChargePointStatus.available:
            return call_result.ReserveNow(status=ReservationStatus.occupied)

        # Mark connector as reserved
        self.connectors[connector_id]["status"] = ChargePointStatus.reserved
        self.connectors[connector_id]["reservation_id"] = reservation_id
        self.connectors[connector_id]["reserved_until"] = expiry_date
        self.connectors[connector_id]["id_tag"] = id_tag

        asyncio.create_task(
            self.status_notification(
                connector_id, self.connectors[connector_id]["status"]
            )
        )

        # Schedule automatic expiry reset
        async def expire_reservation():
            # Convert expiry_date to datetime if it's a string
            if isinstance(expiry_date, str):
                expiry_dt = datetime.fromisoformat(expiry_date.replace("Z", "+00:00"))
            else:
                expiry_dt = expiry_date

            delay = (expiry_dt - datetime.now(timezone.utc)).total_seconds()
            if delay > 0:
                await asyncio.sleep(delay)

            # Reset connector only if it is still reserved for this reservation
            if (
                self.connectors[connector_id]["status"] == ChargePointStatus.reserved
                and self.connectors[connector_id]["reservation_id"] == reservation_id
            ):
                self.connectors[connector_id]["status"] = ChargePointStatus.available
                self.connectors[connector_id]["reservation_id"] = None
                self.connectors[connector_id]["reserved_until"] = None
                self.connectors[connector_id]["id_tag"] = None

                # Notify central system about status update
                await self.status_notification(
                    connector_id, ChargePointStatus.available
                )
                logger.info(
                    f"Reservation {reservation_id} expired. Connector {connector_id} is now available."
                )

        self.connectors[connector_id]["reservation_task"] = asyncio.create_task(
            expire_reservation()
        )

        return call_result.ReserveNow(status=ReservationStatus.accepted)

    @on("CancelReservation")
    async def cancel_reservation(self, **kwargs):
        # Extract reservation_id safely
        reservation_id = kwargs.get("reservation_id")

        # Check missing field
        if not reservation_id:
            return call_result.CancelReservation(
                status=CancelReservationStatus.rejected,
            )

        # Find which connector has this reservation
        connector_id = None
        for cid, conn in self.connectors.items():
            if conn.get("reservation_id") == reservation_id:
                connector_id = cid
                break

        if connector_id is None:
            # Reservation not found on any connector
            return call_result.CancelReservation(
                status=CancelReservationStatus.rejected,
            )

        # Reset connector reservation info
        self.connectors[connector_id]["status"] = ChargePointStatus.available
        self.connectors[connector_id]["reservation_id"] = None
        self.connectors[connector_id]["reserved_until"] = None
        self.connectors[connector_id]["id_tag"] = None

        # Notify central system about status change
        asyncio.create_task(
            self.status_notification(
                connector_id, self.connectors[connector_id]["status"]
            )
        )

        return call_result.CancelReservation(status=ReservationStatus.accepted)

    @on("ChangeAvailability")
    async def change_availability(self, **kwargs):
        connector_id = kwargs.get("connector_id")

        if connector_id == 0:
            return call_result.ChangeAvailability(status=AvailabilityStatus.accepted)

        current_connector = self.connectors[connector_id]
        if (
            current_connector["status"] != ChargePointStatus.available
            and current_connector["status"] != ChargePointStatus.unavailable
            and current_connector["status"] != ChargePointStatus.faulted
        ):
            return call_result.ChangeAvailability(status=AvailabilityStatus.scheduled)

        if current_connector["status"] == ChargePointStatus.faulted:
            return call_result.ChangeAvailability(status=AvailabilityStatus.rejected)

        return call_result.ChangeAvailability(status=AvailabilityStatus.accepted)

    @on("ChangeConfiguration")
    async def change_configuration(self, **kwargs):
        """
        Randomly return a status for testing purposes.
        """
        possible_statuses = [
            ConfigurationStatus.accepted,
            ConfigurationStatus.rejected,
            ConfigurationStatus.reboot_required,
            ConfigurationStatus.not_supported,
        ]

        status = random.choice(possible_statuses)
        return call_result.ChangeConfiguration(status=status)

    @on("Reset")
    async def reset(self, **kwargs):
        """
        Randomly return a status for testing purposes.
        """
        possible_statuses = [
            ResetStatus.accepted,
            ResetStatus.rejected,
        ]

        status = random.choice(possible_statuses)
        return call_result.Reset(status=status)

    @on("ClearCache")
    async def clear_cache(self, **kwargs):
        """
        Randomly return a status for testing purposes.
        """
        possible_statuses = [
            ClearCacheStatus.accepted,
            ClearCacheStatus.rejected,
        ]

        status = random.choice(possible_statuses)
        return call_result.ClearCache(status=status)

    @on("RemoteStartTransaction")
    async def remote_start_transaction(self, **kwargs):
        connector_id = kwargs.get("connector_id")
        id_tag = kwargs.get("id_tag")
        charging_profile = kwargs.get("charging_profile")

        if self.connectors[connector_id]["status"] in [
            ChargePointStatus.available,
            ChargePointStatus.preparing,
        ]:
            asyncio.create_task(
                self.start_transaction(id_tag=id_tag, connector_id=connector_id),
            )
            return call_result.RemoteStartTransaction(
                status=RemoteStartStopStatus.accepted
            )
        elif (
            self.connectors[connector_id]["status"] == ChargePointStatus.reserved
            and self.connectors[connector_id]["id_tag"] == id_tag
        ):
            asyncio.create_task(
                self.start_transaction(id_tag=id_tag, connector_id=connector_id),
            )
            return call_result.RemoteStartTransaction(
                status=RemoteStartStopStatus.accepted
            )

        return call_result.RemoteStartTransaction(status=RemoteStartStopStatus.rejected)

    @on("RemoteStopTransaction")
    async def remote_stop_transaction(self, **kwargs):
        transaction_id = kwargs.get("transaction_id")
        connector_id = None

        if self.connectors[1]["transaction_id"] == transaction_id:
            connector_id = 1
        elif self.connectors[2]["transaction_id"] == transaction_id:
            connector_id = 2

        if connector_id is None:
            return call_result.RemoteStopTransaction(
                status=RemoteStartStopStatus.rejected
            )
        else:
            asyncio.create_task(
                self.stop_transaction(connector_id=connector_id, reason=Reason.remote)
            )
            return call_result.RemoteStopTransaction(
                status=RemoteStartStopStatus.accepted
            )


async def main():
    while True:
        try:
            async with websockets.connect(
                f"ws://127.0.0.1:8000/ws/ocpp/{POINT_ID}/", subprotocols=["ocpp1.6"]
            ) as ws:
                charge_point = ChargePoint(POINT_ID, ws)

                await asyncio.gather(
                    charge_point.start(),
                    charge_point.boot_notification(),
                )
        except Exception as e:
            logger.error(f"❌ Connection failed: {e}. Retrying in 60s...")
            await asyncio.sleep(60)  # wait before retry


if __name__ == "__main__":
    asyncio.run(main())
