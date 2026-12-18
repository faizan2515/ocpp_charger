import asyncio
import logging

import websockets
from ocpp.v16 import call
from ocpp.v16.enums import (
    ChargePointErrorCode,
    ChargePointStatus,
    Reason,
    RegistrationStatus,
)

from .charging_profiles import ChargingProfiles
from .configuration import default_configuration
from .connector import Connector
from .constants import VENDOR
from .security_flows import SecurityMixin
from .transactions import TransactionsMixin
from .utils import utc_now

logger = logging.getLogger(__name__)


class Charger(SecurityMixin, TransactionsMixin):
    """
    State and behaviour of the charger. It outlives the WebSocket, so a running
    transaction continues while the charger is offline.
    """

    def __init__(self, options):
        self.options = options
        self.connectors = {n: Connector(n) for n in range(1, options.connectors + 1)}
        self.link = None  # current connection
        self.online = asyncio.Event()  # connected and accepted
        self.registration = None  # answer to the last BootNotification
        self.boot_now = asyncio.Event()  # TriggerMessage(BootNotification)
        self.auth_key = options.password  # write-only configuration key
        self.interval = 30  # seconds between heartbeats
        self.local_list = {}  # tag in lower case: id_tag_info
        self.local_list_version = 0
        self.profiles = ChargingProfiles()
        self.config = default_configuration(options)
        self.init_security(options)
        self.tasks = set()
        self.stats = None  # load mode: measures the replies of the server
        self.answers = {}  # action: reply to its next request, set with `answer`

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
        # Like EVerest with --boot-once: accepted before, so a reconnect only
        # reports the connectors
        boot = not (
            self.options.boot_once and self.registration == RegistrationStatus.accepted
        )
        if not boot:
            logger.info("Reconnected without booting: accepted before")
        while boot:
            self.boot_now.clear()
            try:
                response = await link.call(self.boot_request())
            except asyncio.TimeoutError:
                # No reply: a busy central system. Try again, as chargers do.
                logger.warning("No reply to BootNotification, booting again in 10s")
                await asyncio.sleep(10)
                continue
            self.registration = response.status
            if response.status == RegistrationStatus.accepted:
                break
            # Pending: the central system sets up the charger, and may ask for a
            # boot sooner. Rejected: it does not talk to the charger meanwhile.
            wait = response.interval or 10
            logger.info(f"Registration {response.status}, booting again in {wait}s")
            try:
                await asyncio.wait_for(self.boot_now.wait(), wait)
            except asyncio.TimeoutError:
                pass

        if boot:
            self.interval = response.interval
            self.config["HeartbeatInterval"][0] = str(response.interval)
        self.link = link
        self.online.set()
        self.security.fallback = None  # the new profile works
        logger.info(f"Accepted by the central system (security profile {self.security.profile})")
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
        if self.boot_reason:
            reason, self.boot_reason = self.boot_reason, None
            await self.security_event(reason)

    def boot_request(self):
        serial = self.options.serial
        return call.BootNotification(
            charge_box_serial_number=serial,
            charge_point_model="G-PC1Z5BZ40",
            charge_point_serial_number=serial,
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
        self.boot_reason = "ResetOrReboot"
        self.registration = None  # a reboot: it boots, also with --boot-once
        await self.link.disconnect()

    # ---- At the charger itself ----

    async def swipe(self, connector, id_tag):
        """Present a card: starts a transaction, or stops the running one."""
        if connector.transaction_id:
            await self.stop_transaction(connector, Reason.local)
        elif connector.status in (
            ChargePointStatus.available,
            ChargePointStatus.preparing,
            ChargePointStatus.reserved,
        ):
            await self.start_transaction(connector, id_tag)
        else:
            logger.warning(f"Connector {connector.id} is {connector.status}")

    async def fault(self, connector):
        if connector.transaction_id:
            await self.stop_transaction(connector, Reason.other, finish=False)
        await self.set_status(
            connector, ChargePointStatus.faulted, ChargePointErrorCode.ground_failure
        )

    async def clear(self, connector):
        await self.set_status(connector, ChargePointStatus.available)
