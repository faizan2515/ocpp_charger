from ocpp.routing import on
from ocpp.v16 import call_result
from ocpp.v16.enums import (
    ChargingProfileStatus,
    ClearChargingProfileStatus,
    GetCompositeScheduleStatus,
)

from ..constants import MAX_CURRENT, VOLTAGE
from ..utils import utc_now


class SmartChargingHandlers:
    @on("SetChargingProfile")
    async def set_charging_profile(self, connector_id, cs_charging_profiles):
        connector = self.charger.connectors.get(connector_id)
        is_tx = cs_charging_profiles["charging_profile_purpose"] == "TxProfile"
        if (connector_id and not connector) or (
            is_tx and not (connector and connector.transaction_id)
        ):
            return call_result.SetChargingProfile(status=ChargingProfileStatus.rejected)
        self.charger.profiles.add(connector_id, cs_charging_profiles)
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

        cleared = self.charger.profiles.remove(matches)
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
        schedule = self.charger.profiles.active_schedule(connector_id) or {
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
