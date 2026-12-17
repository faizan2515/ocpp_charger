from ocpp.v16.enums import ChargePointErrorCode, ChargePointStatus


class Connector:
    """State of one connector."""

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

    @property
    def idle_status(self):
        """The status without a car, a reservation or a fault."""
        if self.operative:
            return ChargePointStatus.available
        return ChargePointStatus.unavailable

    def clear_reservation(self):
        if self.reservation_task:
            self.reservation_task.cancel()
        self.reservation_task = None
        self.reservation_id = None
