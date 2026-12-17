"""Smart charging, simplified: the profile with the highest stack level wins."""

from .constants import MAX_CURRENT, VOLTAGE
from .utils import parse_time, seconds_since


class ChargingProfiles:
    def __init__(self):
        self.installed = []  # (connector_id, profile)

    def add(self, connector_id, profile):
        # The ocpp library parses limits as Decimal, which JSON cannot encode
        for period in profile["charging_schedule"]["charging_schedule_period"]:
            period["limit"] = float(period["limit"])
        self.remove(
            lambda _, p: p["charging_profile_id"] == profile["charging_profile_id"]
        )
        self.installed.append((connector_id, profile))

    def remove(self, matches):
        """Remove what `matches(connector_id, profile)`. Returns whether any did."""
        kept = [(c, p) for c, p in self.installed if not matches(c, p)]
        removed = len(kept) < len(self.installed)
        self.installed = kept
        return removed

    def end_transaction(self, connector_id):
        """A TxProfile ends with its transaction."""
        self.remove(
            lambda c, p: c == connector_id
            and p["charging_profile_purpose"] == "TxProfile"
        )

    def active_schedule(self, connector_id):
        matching = [p for c, p in self.installed if c in (0, connector_id)]
        if not matching:
            return None
        return max(matching, key=lambda p: p["stack_level"])["charging_schedule"]

    def current_limit(self, connector):
        """Limit in ampere per phase that applies right now."""
        schedule = self.active_schedule(connector.id)
        if not schedule:
            return MAX_CURRENT
        start = schedule.get("start_schedule")
        elapsed = seconds_since(parse_time(start) if start else connector.started_at)
        limit = MAX_CURRENT
        for period in schedule["charging_schedule_period"]:
            if period["start_period"] <= elapsed:
                limit = period["limit"]
        if schedule["charging_rate_unit"] == "W":
            limit /= 3 * VOLTAGE
        return min(limit, MAX_CURRENT)
