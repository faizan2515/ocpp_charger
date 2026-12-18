"""
Smart charging (OCPP 1.6, 3.13). Per purpose the valid profile with the highest
stack level prevails; a TxProfile overrules the TxDefaultProfile, a profile for
the connector one for connector 0. What applies is the lowest of the
ChargePointMaxProfile and that session profile.
"""

from datetime import datetime, timedelta, timezone

from .constants import MAX_CURRENT, VOLTAGE
from .utils import parse_time

RECURRENCE = {"Daily": 86400, "Weekly": 7 * 86400}
STEP = 60  # seconds between samples of a composite schedule


def to_ampere(limit, unit):
    """Per phase; the simulated chargers use three phases."""
    return limit / (3 * VOLTAGE) if unit == "W" else limit


class ChargingProfiles:
    def __init__(self):
        self.installed = []  # (connector_id, profile)

    def add(self, connector_id, profile):
        # The ocpp library parses limits as Decimal, which JSON cannot encode
        for period in profile["charging_schedule"]["charging_schedule_period"]:
            period["limit"] = float(period["limit"])
        # Same id, or same stack level and purpose on that connector (5.16)
        self.remove(
            lambda c, p: p["charging_profile_id"] == profile["charging_profile_id"]
            or (
                c == connector_id
                and p["stack_level"] == profile["stack_level"]
                and p["charging_profile_purpose"]
                == profile["charging_profile_purpose"]
            )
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

    # ---- What applies ----

    @staticmethod
    def _valid(profile, at):
        start, end = profile.get("valid_from"), profile.get("valid_to")
        return (not start or parse_time(start) <= at) and (
            not end or at < parse_time(end)
        )

    def _prevailing(self, purpose, connector_id, at):
        candidates = [
            p
            for c, p in self.installed
            if c == connector_id
            and p["charging_profile_purpose"] == purpose
            and self._valid(p, at)
        ]
        return max(candidates, key=lambda p: p["stack_level"], default=None)

    def _applicable(self, connector_id, at):
        profiles = [self._prevailing("ChargePointMaxProfile", 0, at)]
        if connector_id:
            profiles.append(
                self._prevailing("TxProfile", connector_id, at)
                or self._prevailing("TxDefaultProfile", connector_id, at)
                or self._prevailing("TxDefaultProfile", 0, at)
            )
        return [p for p in profiles if p]

    @staticmethod
    def _limit(profile, at, started_at):
        """Ampere per phase that `profile` allows at `at`, or None."""
        schedule = profile["charging_schedule"]
        if profile["charging_profile_kind"] == "Relative" or not schedule.get(
            "start_schedule"
        ):
            start = started_at or at
        else:
            start = parse_time(schedule["start_schedule"])
        elapsed = (at - start).total_seconds()
        period_length = RECURRENCE.get(profile.get("recurrency_kind"))
        if profile["charging_profile_kind"] == "Recurring" and period_length:
            elapsed %= period_length
        duration = schedule.get("duration")
        if elapsed < 0 or (duration and elapsed >= duration):
            return None
        limit = None
        for period in schedule["charging_schedule_period"]:
            if period["start_period"] <= elapsed:
                limit = period["limit"]
        return None if limit is None else to_ampere(limit, schedule["charging_rate_unit"])

    def limit_at(self, connector_id, at, started_at=None):
        limits = [
            limit
            for p in self._applicable(connector_id, at)
            if (limit := self._limit(p, at, started_at)) is not None
        ]
        return min(limits + [MAX_CURRENT])

    def current_limit(self, connector):
        """Limit in ampere per phase that applies right now."""
        return self.limit_at(
            connector.id, datetime.now(timezone.utc), connector.started_at
        )

    def composite(self, connector_id, duration, started_at=None):
        """[(start offset, ampere)], sampled every STEP seconds and merged."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        periods = []
        for offset in range(0, max(duration, 1), STEP):
            limit = round(
                self.limit_at(connector_id, now + timedelta(seconds=offset), started_at),
                1,
            )
            if not periods or periods[-1][1] != limit:
                periods.append((offset, limit))
        return now, periods
