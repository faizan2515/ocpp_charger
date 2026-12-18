"""Which limit applies: python -m unittest"""

import unittest
from datetime import datetime, timedelta, timezone

from simulator.charging_profiles import ChargingProfiles


def profile(number, purpose, limit, unit="A", stack=0, kind="Absolute", schedule=None, **fields):
    charging_schedule = {"charging_rate_unit": unit, "start_schedule": "2026-01-01T00:00:00Z",
                         "charging_schedule_period": [{"start_period": 0, "limit": limit}], **(schedule or {})}
    return {"charging_profile_id": number, "stack_level": stack, "charging_profile_purpose": purpose,
            "charging_profile_kind": kind, "charging_schedule": charging_schedule, **fields}


class ChargingProfilesTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.profiles = ChargingProfiles()
        self.profiles.add(0, profile(1, "ChargePointMaxProfile", 22000, "W"))
        self.profiles.add(1, profile(2, "TxDefaultProfile", 16))

    def test_connector_profile_under_the_charger_maximum(self):
        self.assertEqual(self.profiles.limit_at(1, self.now), 16)
        self.assertEqual(round(self.profiles.limit_at(2, self.now), 1), 31.9)  # 22 kW in amperes

    def test_tx_profile_over_the_default_and_lowest_wins(self):
        self.profiles.add(1, profile(3, "TxProfile", 10))
        self.assertEqual(self.profiles.limit_at(1, self.now), 10)
        self.profiles.add(0, profile(4, "ChargePointMaxProfile", 6, stack=1))
        self.assertEqual(self.profiles.limit_at(1, self.now), 6)

    def test_recurring_profile_and_composite_schedule(self):
        start = self.now.replace(microsecond=0).isoformat()
        self.profiles.add(0, profile(5, "TxDefaultProfile", 8, kind="Recurring", recurrency_kind="Daily", schedule={
            "start_schedule": start, "charging_schedule_period": [{"start_period": 0, "limit": 8}, {"start_period": 3600, "limit": 20}]}))
        self.assertEqual(self.profiles.limit_at(2, self.now), 8)
        self.assertEqual(self.profiles.limit_at(2, self.now + timedelta(seconds=3700)), 20)
        _, periods = self.profiles.composite(2, 7200)
        self.assertEqual(periods, [(0, 8), (3600, 20)])

    def test_expired_profile_ignored(self):
        expired = (self.now - timedelta(hours=1)).isoformat()
        self.profiles.add(1, profile(6, "TxDefaultProfile", 12, stack=1, valid_to=expired))
        self.assertEqual(self.profiles.limit_at(1, self.now), 16)

    def test_tx_profile_ends_with_the_transaction(self):
        self.profiles.add(1, profile(3, "TxProfile", 10))
        self.profiles.end_transaction(1)
        self.assertEqual(self.profiles.limit_at(1, self.now), 16)


if __name__ == "__main__":
    unittest.main()
