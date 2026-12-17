"""Transactions: authorize, charge, report meter values, stop, unplug."""

import asyncio
import logging
import random
from datetime import datetime, timezone

from ocpp.v16 import call
from ocpp.v16.enums import AuthorizationStatus, ChargePointStatus, Reason

from .constants import MAX_CURRENT, VOLTAGE
from .utils import utc_now

logger = logging.getLogger(__name__)


class TransactionsMixin:
    """The part of `Charger` that charges cars."""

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
            self.profiles.add(connector.id, profile)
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
        self.profiles.end_transaction(connector.id)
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
            await self.set_status(connector, connector.idle_status)

    async def charge(self, connector):
        """Deliver energy and report meter values until cancelled."""
        while True:
            interval = max(int(self.config["MeterValueSampleInterval"][0]), 1)

            if connector.soc >= 100:
                # A full car stops drawing power, the transaction stays open
                if connector.status != ChargePointStatus.suspended_ev:
                    await self.set_status(connector, ChargePointStatus.suspended_ev)
                await self.send_meter_values(connector)
                await asyncio.sleep(interval)
                continue

            if random.random() < self.options.suspend_chance:
                await self.pause(connector, interval)

            limit = self.profiles.current_limit(connector)
            currents = [min(random.uniform(10, MAX_CURRENT), limit) for _ in range(3)]
            await asyncio.sleep(interval)
            power = sum(currents) * VOLTAGE  # W
            energy = round(power * interval / 3600 * self.options.speed)  # Wh
            connector.meter += energy
            battery = self.options.battery * 1000
            connector.soc = min(100, connector.soc + energy / battery * 100)
            await self.send_meter_values(connector, currents)

    async def pause(self, connector, interval):
        """The car or the charger suspends charging for a few meter values."""
        status = random.choice(
            [ChargePointStatus.suspended_ev, ChargePointStatus.suspended_evse]
        )
        await self.set_status(connector, status)
        for _ in range(random.randint(3, 6)):
            await self.send_meter_values(connector)
            await asyncio.sleep(interval)
        await self.set_status(connector, ChargePointStatus.charging)

    async def send_meter_values(self, connector, currents=(0, 0, 0)):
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
