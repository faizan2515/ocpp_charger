import asyncio

from ocpp.routing import on
from ocpp.v16 import call_result
from ocpp.v16.enums import (
    CancelReservationStatus,
    ChargePointStatus,
    ReservationStatus,
)

from ..utils import parse_time, seconds_until


class ReservationHandlers:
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
        await asyncio.sleep(seconds_until(expiry))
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
