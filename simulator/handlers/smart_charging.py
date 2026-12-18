from ocpp.routing import on
from ocpp.v16 import call_result
from ocpp.v16.enums import (
    ChargingProfileStatus,
    ClearChargingProfileStatus,
    GetCompositeScheduleStatus,
)

from ..constants import VOLTAGE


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
        connector = self.charger.connectors.get(connector_id)
        start, periods = self.charger.profiles.composite(
            connector_id, duration, connector.started_at if connector else None
        )
        unit = charging_rate_unit or "A"
        factor = 3 * VOLTAGE if unit == "W" else 1
        return call_result.GetCompositeSchedule(
            status=GetCompositeScheduleStatus.accepted,
            connector_id=connector_id,
            schedule_start=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            charging_schedule={
                "duration": duration,
                "start_schedule": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "charging_rate_unit": unit,
                "charging_schedule_period": [
                    {"start_period": offset, "limit": round(limit * factor, 1)}
                    for offset, limit in periods
                ],
            },
        )
