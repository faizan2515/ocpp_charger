"""
OCPP 1.6-J charge point simulator.

Run `python charger.py --help` for the options. While it runs, type `help` for the
commands that act as the driver standing at the charger (swipe a card, unplug, ...).
"""

import argparse
import asyncio
import logging
import random
import sys
import threading
from datetime import datetime, timedelta, timezone

import websockets
from ocpp.routing import after, on
from ocpp.v16 import ChargePoint as cp
from ocpp.v16 import call, call_result
from ocpp.v16.enums import (
    AuthorizationStatus,
    AvailabilityStatus,
    AvailabilityType,
    CancelReservationStatus,
    ChargePointErrorCode,
    ChargePointStatus,
    ChargingProfileStatus,
    ClearCacheStatus,
    ClearChargingProfileStatus,
    ConfigurationStatus,
    DataTransferStatus,
    DiagnosticsStatus,
    FirmwareStatus,
    GetCompositeScheduleStatus,
    Reason,
    RegistrationStatus,
    RemoteStartStopStatus,
    ReservationStatus,
    ResetStatus,
    TriggerMessageStatus,
    UnlockStatus,
    UpdateStatus,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("charger")

VENDOR = "Etrel"
VOLTAGE = 230
MAX_CURRENT = 32


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class Connector:
    def __init__(self, number):
        self.id = number
        self.status = ChargePointStatus.available
        self.error_code = ChargePointErrorCode.no_error
        self.operative = True
        self.meter = 0  # Wh, never reset, like a real meter
        self.soc = 0  # battery of the car, in percent
        self.transaction_id = None
        self.started_at = None
        self.id_tag = None
        self.reservation_id = None
        self.charging_task = None
        self.reservation_task = None

    def clear_reservation(self):
        if self.reservation_task:
            self.reservation_task.cancel()
        self.reservation_task = None
        self.reservation_id = None


class Charger:
    """
    State and behaviour of the charger. It outlives the WebSocket, so a running
    transaction continues while the charger is offline.
    """

    def __init__(self, options):
        self.options = options
        self.connectors = {
            n: Connector(n) for n in range(1, options.connectors + 1)
        }
        self.link = None  # current ChargePoint connection
        self.online = asyncio.Event()
        self.interval = 30
        self.local_list = {}
        self.local_list_version = 0
        self.profiles = []  # (connector_id, profile)
        self.tasks = set()
        # key: [value, readonly]
        self.config = {
            "AuthorizeRemoteTxRequests": ["true", False],
            "ChargeProfileMaxStackLevel": ["99", True],
            "ChargingScheduleAllowedChargingRateUnit": ["Current,Power", True],
            "ChargingScheduleMaxPeriods": ["24", True],
            "ClockAlignedDataInterval": ["0", False],
            "ConnectionTimeOut": ["60", False],
            "ConnectorPhaseRotation": ["0.RST,1.RST,2.RTS", False],
            "GetConfigurationMaxKeys": ["50", True],
            "HeartbeatInterval": ["30", False],
            "LocalAuthListEnabled": ["true", False],
            "LocalAuthListMaxLength": ["50", True],
            "LocalAuthorizeOffline": ["true", False],
            "LocalPreAuthorize": ["false", False],
            "MaxChargingProfilesInstalled": ["100", True],
            "MeterValueSampleInterval": [str(options.meter_interval), False],
            "MeterValuesAlignedData": ["", False],
            "MeterValuesSampledData": [
                "Current.Import,Energy.Active.Import.Register,Frequency,"
                "Power.Active.Import,SoC,Temperature,Voltage",
                False,
            ],
            "NumberOfConnectors": [str(options.connectors), True],
            "ResetRetries": ["2", False],
            "SendLocalListMaxLength": ["50", True],
            "StopTransactionOnEVSideDisconnect": ["true", False],
            "StopTransactionOnInvalidId": ["true", False],
            "StopTxnAlignedData": ["", False],
            "StopTxnSampledData": ["", False],
            "SupportedFeatureProfiles": [
                "Core,FirmwareManagement,LocalAuthListManagement,Reservation,"
                "SmartCharging,RemoteTrigger",
                True,
            ],
            "TransactionMessageAttempts": ["3", False],
            "TransactionMessageRetryInterval": ["60", False],
            "UnlockConnectorOnEVSideDisconnect": ["true", False],
        }

    # ---- Plumbing ----

    def spawn(self, coroutine):
        """Run in the background and keep a reference until it is done."""
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error("Task failed", exc_info=task.exception())

    async def request(self, payload):
        """
        Send a message and return the reply. While offline it waits and is sent
        after reconnecting, as OCPP requires for transaction messages.
        """
        while True:
            await self.online.wait()
            link = self.link
            try:
                return await link.call(payload)
            except (websockets.ConnectionClosed, asyncio.TimeoutError):
                if link is self.link and link.closed:
                    self.online.clear()
                await asyncio.sleep(1)

    async def set_status(self, connector, status, error_code=None):
        connector.status = status
        connector.error_code = error_code or ChargePointErrorCode.no_error
        await self.send_status(connector)

    async def send_status(self, connector):
        await self.request(
            call.StatusNotification(
                connector_id=connector.id,
                error_code=connector.error_code,
                status=connector.status,
                timestamp=utc_now(),
            )
        )

    # ---- Life cycle ----

    async def on_connected(self, link):
        """Boot and report every connector, then release queued messages."""
        while True:
            response = await link.call(self.boot_request())
            if response.status == RegistrationStatus.accepted:
                break
            await asyncio.sleep(response.interval or 10)

        self.interval = response.interval
        self.config["HeartbeatInterval"][0] = str(response.interval)
        self.link = link
        self.online.set()
        logger.info("Accepted by the central system")
        await link.call(
            call.StatusNotification(
                connector_id=0,
                error_code=ChargePointErrorCode.no_error,
                status=ChargePointStatus.available,
                timestamp=utc_now(),
            )
        )
        for connector in self.connectors.values():
            await self.send_status(connector)

    @staticmethod
    def boot_request():
        return call.BootNotification(
            charge_box_serial_number="20430034",
            charge_point_model="G-PC1Z5BZ40",
            charge_point_serial_number="20430034",
            charge_point_vendor=VENDOR,
            firmware_version="6.0:6.0",
            iccid="89852121912174784767",
            imsi="454120801478476",
            meter_serial_number="20430034",
            meter_type="IntegratedAfe",
        )

    async def heartbeat_loop(self):
        while True:
            await asyncio.sleep(self.interval)
            await self.request(call.Heartbeat())

    async def reset(self, kind):
        reason = Reason.hard_reset if kind == "Hard" else Reason.soft_reset
        for connector in self.connectors.values():
            if connector.transaction_id:
                await self.stop_transaction(connector, reason, finish=False)
                connector.status = ChargePointStatus.available
        logger.info(f"{kind} reset, rebooting")
        await self.link.disconnect()

    # ---- Charging ----

    def is_locally_authorized(self, id_tag):
        entry = self.local_list.get(id_tag.lower())
        return bool(entry) and entry.get("status") == AuthorizationStatus.accepted

    async def authorize(self, id_tag):
        if self.is_locally_authorized(id_tag):
            return True
        response = await self.request(call.Authorize(id_tag=id_tag))
        return response.id_tag_info["status"] == AuthorizationStatus.accepted

    async def start_transaction(self, connector, id_tag, authorize=True, profile=None):
        reservation_id = connector.reservation_id
        previous = connector.status
        await self.set_status(connector, ChargePointStatus.preparing)

        if authorize and not await self.authorize(id_tag):
            logger.warning(f"Tag {id_tag} refused")
            await self.set_status(connector, previous)
            return

        connector.clear_reservation()
        connector.id_tag = id_tag
        connector.soc = random.randint(15, 60)
        connector.started_at = datetime.now(timezone.utc)
        response = await self.request(
            call.StartTransaction(
                connector_id=connector.id,
                id_tag=id_tag,
                meter_start=connector.meter,
                timestamp=utc_now(),
                reservation_id=reservation_id,
            )
        )
        connector.transaction_id = response.transaction_id

        if response.id_tag_info["status"] != AuthorizationStatus.accepted:
            logger.warning(f"Transaction refused: {response.id_tag_info['status']}")
            await self.stop_transaction(connector, Reason.de_authorized)
            return

        if profile:
            self.add_profile(connector.id, profile)
        await self.set_status(connector, ChargePointStatus.charging)
        logger.info(f"Transaction {connector.transaction_id} on {connector.id}")
        connector.charging_task = self.spawn(self.charge(connector))

    async def stop_transaction(self, connector, reason, finish=True):
        if connector.charging_task:
            connector.charging_task.cancel()
            connector.charging_task = None

        request = call.StopTransaction(
            meter_stop=connector.meter,
            timestamp=utc_now(),
            transaction_id=connector.transaction_id,
            reason=reason,
            id_tag=connector.id_tag,
        )
        connector.transaction_id = None
        connector.id_tag = None
        # A TxProfile ends with its transaction
        self.profiles = [
            (c, p)
            for c, p in self.profiles
            if not (
                c == connector.id and p["charging_profile_purpose"] == "TxProfile"
            )
        ]
        await self.request(request)
        logger.info(f"Transaction {request.transaction_id} stopped ({reason})")

        if finish:
            await self.set_status(connector, ChargePointStatus.finishing)
            self.spawn(self.unplug_later(connector))

    async def unplug_later(self, connector):
        await asyncio.sleep(self.options.finishing_time)
        await self.unplug(connector)

    async def unplug(self, connector):
        if connector.status == ChargePointStatus.finishing:
            await self.set_status(
                connector,
                (
                    ChargePointStatus.available
                    if connector.operative
                    else ChargePointStatus.unavailable
                ),
            )

    async def charge(self, connector):
        """Deliver energy and report meter values until cancelled."""
        while True:
            interval = max(int(self.config["MeterValueSampleInterval"][0]), 1)

            if connector.soc >= 100:
                # A full car stops drawing power, the transaction stays open
                if connector.status != ChargePointStatus.suspended_ev:
                    await self.set_status(connector, ChargePointStatus.suspended_ev)
                await self.send_meter_values(connector, [0, 0, 0])
                await asyncio.sleep(interval)
                continue

            if random.random() < self.options.suspend_chance:
                await self.set_status(
                    connector,
                    random.choice(
                        [
                            ChargePointStatus.suspended_ev,
                            ChargePointStatus.suspended_evse,
                        ]
                    ),
                )
                for _ in range(random.randint(3, 6)):
                    await self.send_meter_values(connector, [0, 0, 0])
                    await asyncio.sleep(interval)
                await self.set_status(connector, ChargePointStatus.charging)

            limit = self.current_limit(connector)
            currents = [min(random.uniform(10, MAX_CURRENT), limit) for _ in range(3)]
            await asyncio.sleep(interval)
            power = sum(currents) * VOLTAGE  # W
            energy = round(power * interval / 3600 * self.options.speed)  # Wh
            connector.meter += energy
            battery = self.options.battery * 1000
            connector.soc = min(100, connector.soc + energy / battery * 100)
            await self.send_meter_values(connector, currents)

    async def send_meter_values(self, connector, currents):
        def sample(value, measurand, unit, **extra):
            return {"value": value, "measurand": measurand, "unit": unit, **extra}

        power = sum(currents) * VOLTAGE
        samples = [
            sample(f"{amps:.2f}", "Current.Import", "A", phase=f"L{i}")
            for i, amps in enumerate(currents, 1)
        ]
        samples += [
            # Default unit (Wh) and default measurand are left out on purpose,
            # real chargers do that too
            {"value": str(connector.meter)},
            sample(f"{power / 1000:.2f}", "Power.Active.Import", "kW"),
            sample(str(VOLTAGE), "Voltage", "V"),
            sample(str(int(connector.soc)), "SoC", "Percent"),
            sample(f"{random.uniform(40, 55):.1f}", "Temperature", "Celsius"),
            {"value": "49.96", "measurand": "Frequency"},
        ]
        await self.request(
            call.MeterValues(
                connector_id=connector.id,
                transaction_id=connector.transaction_id,
                meter_value=[{"timestamp": utc_now(), "sampled_value": samples}],
            )
        )

    # ---- Smart charging (simplified: highest stack level wins) ----

    def add_profile(self, connector_id, profile):
        # The ocpp library parses limits as Decimal, which JSON cannot encode
        for period in profile["charging_schedule"]["charging_schedule_period"]:
            period["limit"] = float(period["limit"])
        self.profiles = [
            (c, p)
            for c, p in self.profiles
            if p["charging_profile_id"] != profile["charging_profile_id"]
        ] + [(connector_id, profile)]

    def active_schedule(self, connector_id):
        matching = [p for c, p in self.profiles if c in (0, connector_id)]
        if not matching:
            return None
        return max(matching, key=lambda p: p["stack_level"])["charging_schedule"]

    def current_limit(self, connector):
        """Limit in ampere per phase that applies right now."""
        schedule = self.active_schedule(connector.id)
        if not schedule:
            return MAX_CURRENT
        start = schedule.get("start_schedule")
        start = parse_time(start) if start else connector.started_at
        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        limit = MAX_CURRENT
        for period in schedule["charging_schedule_period"]:
            if period["start_period"] <= elapsed:
                limit = period["limit"]
        if schedule["charging_rate_unit"] == "W":
            limit /= 3 * VOLTAGE
        return min(limit, MAX_CURRENT)

    # ---- Driver at the charger ----

    async def swipe(self, number, id_tag):
        """Present a card: starts a transaction, or stops the running one."""
        connector = self.connectors[number]
        if connector.transaction_id:
            await self.stop_transaction(connector, Reason.local)
        elif connector.status in (
            ChargePointStatus.available,
            ChargePointStatus.preparing,
            ChargePointStatus.reserved,
        ):
            await self.start_transaction(connector, id_tag)
        else:
            logger.warning(f"Connector {number} is {connector.status}")

    async def fault(self, number):
        connector = self.connectors[number]
        if connector.transaction_id:
            await self.stop_transaction(connector, Reason.other, finish=False)
        await self.set_status(
            connector, ChargePointStatus.faulted, ChargePointErrorCode.ground_failure
        )

    async def clear(self, number):
        await self.set_status(self.connectors[number], ChargePointStatus.available)


class Link(cp):
    """One WebSocket connection: answers the central system's requests."""

    def __init__(self, charger, websocket):
        super().__init__(charger.options.id, websocket)
        self.charger = charger

    @property
    def closed(self):
        return self._connection.close_code is not None

    async def disconnect(self):
        await self._connection.close()

    # ---- Core profile ----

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
            wanted = (
                ChargePointStatus.available
                if connector.operative
                else ChargePointStatus.unavailable
            )
            if connector.status in (
                ChargePointStatus.available,
                ChargePointStatus.unavailable,
            ):
                if connector.status != wanted:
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

    # ---- Firmware management ----

    @on("GetDiagnostics")
    async def get_diagnostics(self, location, **kwargs):
        # Only the messages are simulated, nothing is uploaded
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
        wait = (parse_time(retrieve_date) - datetime.now(timezone.utc)).total_seconds()
        await asyncio.sleep(max(wait, 0))
        for status in (
            FirmwareStatus.downloading,
            FirmwareStatus.downloaded,
            FirmwareStatus.installing,
            FirmwareStatus.installed,
        ):
            await self.charger.request(call.FirmwareStatusNotification(status=status))
            await asyncio.sleep(1)

    # ---- Local authorization list ----

    @on("GetLocalListVersion")
    async def get_local_list_version(self):
        return call_result.GetLocalListVersion(
            list_version=self.charger.local_list_version
        )

    @on("SendLocalList")
    async def send_local_list(
        self, list_version, update_type, local_authorization_list=None
    ):
        charger = self.charger
        if update_type == "Differential":
            if list_version <= charger.local_list_version:
                return call_result.SendLocalList(status=UpdateStatus.version_mismatch)
        else:
            charger.local_list = {}
        for entry in local_authorization_list or []:
            tag = entry["id_tag"].lower()
            if entry.get("id_tag_info"):
                charger.local_list[tag] = entry["id_tag_info"]
            else:
                charger.local_list.pop(tag, None)
        charger.local_list_version = list_version
        return call_result.SendLocalList(status=UpdateStatus.accepted)

    # ---- Reservation ----

    @on("ReserveNow")
    async def reserve_now(
        self, connector_id, expiry_date, id_tag, reservation_id, parent_id_tag=None
    ):
        connector = self.charger.connectors.get(connector_id)
        if not connector:
            return call_result.ReserveNow(status=ReservationStatus.rejected)
        replacing = connector.reservation_id == reservation_id
        if connector.status != ChargePointStatus.available and not replacing:
            status = {
                ChargePointStatus.faulted: ReservationStatus.faulted,
                ChargePointStatus.unavailable: ReservationStatus.unavailable,
            }.get(connector.status, ReservationStatus.occupied)
            return call_result.ReserveNow(status=status)

        connector.clear_reservation()
        connector.reservation_id = reservation_id
        connector.id_tag = id_tag
        connector.reservation_task = self.charger.spawn(
            self._expire_reservation(connector, parse_time(expiry_date))
        )
        self.charger.spawn(
            self.charger.set_status(connector, ChargePointStatus.reserved)
        )
        return call_result.ReserveNow(status=ReservationStatus.accepted)

    async def _expire_reservation(self, connector, expiry):
        wait = (expiry - datetime.now(timezone.utc)).total_seconds()
        await asyncio.sleep(max(wait, 0))
        connector.reservation_task = None
        connector.reservation_id = None
        connector.id_tag = None
        await self.charger.set_status(connector, ChargePointStatus.available)

    @on("CancelReservation")
    async def cancel_reservation(self, reservation_id):
        for connector in self.charger.connectors.values():
            if connector.reservation_id == reservation_id:
                connector.clear_reservation()
                connector.id_tag = None
                self.charger.spawn(
                    self.charger.set_status(connector, ChargePointStatus.available)
                )
                return call_result.CancelReservation(
                    status=CancelReservationStatus.accepted
                )
        return call_result.CancelReservation(status=CancelReservationStatus.rejected)

    # ---- Smart charging ----

    @on("SetChargingProfile")
    async def set_charging_profile(self, connector_id, cs_charging_profiles):
        connector = self.charger.connectors.get(connector_id)
        is_tx = cs_charging_profiles["charging_profile_purpose"] == "TxProfile"
        if (connector_id and not connector) or (
            is_tx and not (connector and connector.transaction_id)
        ):
            return call_result.SetChargingProfile(status=ChargingProfileStatus.rejected)
        self.charger.add_profile(connector_id, cs_charging_profiles)
        return call_result.SetChargingProfile(status=ChargingProfileStatus.accepted)

    @on("ClearChargingProfile")
    async def clear_charging_profile(
        self,
        id=None,
        connector_id=None,
        charging_profile_purpose=None,
        stack_level=None,
    ):
        def matches(connector, profile):
            if id is not None:
                return profile["charging_profile_id"] == id
            return (
                connector_id in (None, connector)
                and charging_profile_purpose
                in (None, profile["charging_profile_purpose"])
                and stack_level in (None, profile["stack_level"])
            )

        kept = [(c, p) for c, p in self.charger.profiles if not matches(c, p)]
        cleared = len(kept) < len(self.charger.profiles)
        self.charger.profiles = kept
        return call_result.ClearChargingProfile(
            status=(
                ClearChargingProfileStatus.accepted
                if cleared
                else ClearChargingProfileStatus.unknown
            )
        )

    @on("GetCompositeSchedule")
    async def get_composite_schedule(
        self, connector_id, duration, charging_rate_unit=None
    ):
        if connector_id and connector_id not in self.charger.connectors:
            return call_result.GetCompositeSchedule(
                status=GetCompositeScheduleStatus.rejected
            )
        schedule = self.charger.active_schedule(connector_id) or {
            "charging_rate_unit": "A",
            "charging_schedule_period": [{"start_period": 0, "limit": MAX_CURRENT}],
        }
        unit = charging_rate_unit or schedule["charging_rate_unit"]
        factor = 1
        if unit != schedule["charging_rate_unit"]:
            factor = 3 * VOLTAGE if unit == "W" else 1 / (3 * VOLTAGE)
        return call_result.GetCompositeSchedule(
            status=GetCompositeScheduleStatus.accepted,
            connector_id=connector_id,
            schedule_start=utc_now(),
            charging_schedule={
                "duration": duration,
                "charging_rate_unit": unit,
                "charging_schedule_period": [
                    {**p, "limit": round(p["limit"] * factor, 1)}
                    for p in schedule["charging_schedule_period"]
                    if p["start_period"] < duration
                ],
            },
        )

    # ---- Remote trigger ----

    @on("TriggerMessage")
    async def trigger_message(self, requested_message, connector_id=None):
        if connector_id and connector_id not in self.charger.connectors:
            return call_result.TriggerMessage(status=TriggerMessageStatus.rejected)
        return call_result.TriggerMessage(status=TriggerMessageStatus.accepted)

    @after("TriggerMessage")
    async def after_trigger_message(self, requested_message, connector_id=None):
        charger = self.charger
        targets = [
            c for c in charger.connectors.values() if connector_id in (None, 0, c.id)
        ]
        if requested_message == "BootNotification":
            await charger.request(charger.boot_request())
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
                await charger.send_meter_values(connector, [0, 0, 0])


HELP = """
  swipe <connector> <tag>  present a card (starts, or stops a running transaction)
  unplug <connector>       drive away after a transaction has finished
  fault <connector>        simulate a ground fault
  clear <connector>        repair the fault
  drop                     lose the connection (transactions keep running)
  status                   show the connectors
  quit
"""


async def run_command(charger, line):
    """Execute one console line. Returns False to quit."""
    name, *args = line.split() or [""]
    try:
        if name == "quit":
            return False
        if name == "swipe":
            charger.spawn(charger.swipe(int(args[0]), args[1]))
        elif name == "unplug":
            charger.spawn(charger.unplug(charger.connectors[int(args[0])]))
        elif name == "fault":
            charger.spawn(charger.fault(int(args[0])))
        elif name == "clear":
            charger.spawn(charger.clear(int(args[0])))
        elif name == "drop":
            if charger.link:
                await charger.link.disconnect()
        elif name == "status":
            for c in charger.connectors.values():
                print(
                    f"{c.id}: {c.status} meter={c.meter}Wh tx={c.transaction_id}",
                    flush=True,
                )
        elif name:
            print(HELP, flush=True)
    except (IndexError, KeyError, ValueError):
        print(HELP, flush=True)
    return True


async def console(charger):
    """Read commands without blocking the event loop (works on Windows too)."""
    loop = asyncio.get_running_loop()
    lines = asyncio.Queue()

    def read():
        for line in sys.stdin:
            loop.call_soon_threadsafe(lines.put_nowait, line)

    threading.Thread(target=read, daemon=True).start()
    while await run_command(charger, await lines.get()):
        pass


async def connection_loop(charger):
    options = charger.options
    url = f"{options.url.rstrip('/')}/{options.id}/"
    while True:
        boot = None
        try:
            async with websockets.connect(url, subprotocols=["ocpp1.6"]) as ws:
                if ws.subprotocol != "ocpp1.6":
                    logger.warning("The server did not confirm subprotocol ocpp1.6")
                link = Link(charger, ws)
                boot = charger.spawn(charger.on_connected(link))
                await link.start()
        except websockets.ConnectionClosed:
            logger.info("Connection closed")
        except Exception as e:
            logger.error(f"Connection failed: {e}")
        finally:
            charger.online.clear()
            if boot:
                boot.cancel()
        logger.info(f"Reconnecting in {options.retry}s")
        await asyncio.sleep(options.retry)


async def main(options):
    charger = Charger(options)
    charger.spawn(charger.heartbeat_loop())
    charger.spawn(connection_loop(charger))
    await console(charger)


def parse_options():
    parser = argparse.ArgumentParser(description="OCPP 1.6-J charge point simulator")
    parser.add_argument("--id", default="CP-000001", help="charge point id")
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/ocpp")
    parser.add_argument("--connectors", type=int, default=2)
    parser.add_argument(
        "--meter-interval", type=int, default=10, help="seconds between meter values"
    )
    parser.add_argument(
        "--finishing-time",
        type=float,
        default=120,
        help="seconds until the car is unplugged after a transaction",
    )
    parser.add_argument(
        "--suspend-chance",
        type=float,
        default=0.05,
        help="chance per meter interval that charging pauses",
    )
    parser.add_argument(
        "--speed", type=float, default=1, help="multiplier for delivered energy"
    )
    parser.add_argument(
        "--battery", type=float, default=60, help="battery size of the cars in kWh"
    )
    parser.add_argument(
        "--retry", type=float, default=5, help="seconds between connection attempts"
    )
    return parser.parse_args()


if __name__ == "__main__":
    try:
        asyncio.run(main(parse_options()))
    except KeyboardInterrupt:
        pass
