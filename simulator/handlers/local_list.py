from ocpp.routing import on
from ocpp.v16 import call_result
from ocpp.v16.enums import UpdateStatus


class LocalListHandlers:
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
