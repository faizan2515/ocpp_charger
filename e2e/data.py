"""Handshake rules, power limits (charging profiles), the local list and DataTransfer both ways."""

import json
import time


def run(t):
    t.register("a")
    P, KEY = t.new_charger("Data")
    for tag in ("DATA-1", "DATA-2"):
        t.post("/id-tags/", {"tag_number": tag})
    get, command = t.get, t.command

    # ---- Handshake (OCPP-J 3.1.2) ----
    t.ok("unknown charger gets 404", t.handshake("CP-999999")[0] == 404)
    result = t.handshake(P, KEY, subprotocols=("ocpp2.0.1",))
    t.ok("other subprotocol: handshake, then closed", result == (101, None, 1002), result)
    result = t.handshake(P, KEY, subprotocols=())
    t.ok("no subprotocol: handshake, then closed", result == (101, None, 1002), result)
    time.sleep(1)
    t.ok("refused attempts left it offline", not t.charger(P)["is_connected"])

    sim = t.simulator(P, KEY, "--meter-interval", "1")
    t.ok("online and accepted", t.wait(lambda: (lambda c: c["is_connected"] and c["registration_status"] == "Accepted")(t.charger(P)), 40))
    t.ok("configuration read", t.wait(lambda: any(x["key"] == "SupportedFeatureProfiles" for x in get(f"/configurations/{P}/")["configurations"])))

    # ---- Power limits ----
    profiles = lambda: get(f"/chargers/{P}/charging-profiles/")["results"]
    s, task = command(f"/chargers/{P}/charging-profiles/", {"connector_id": 0, "purpose": "ChargePointMaxProfile", "limit": 22000, "unit": "W"})
    t.ok("whole charger limit accepted", task and task["ocpp_status"] == "Accepted", (s, task))
    s, task = command(f"/chargers/{P}/charging-profiles/", {"connector_id": 1, "purpose": "TxDefaultProfile", "limit": 16, "unit": "A"})
    t.ok("every session limit accepted", task and task["ocpp_status"] == "Accepted", (s, task))
    t.ok("both stored", sorted(p["purpose"] for p in profiles()) == ["ChargePointMaxProfile", "TxDefaultProfile"], profiles())
    s, b = t.post(f"/chargers/{P}/charging-profiles/", {"connector_id": 1, "purpose": "TxProfile", "limit": 10, "unit": "A"})
    t.ok("session limit refused without a session", s == 400, (s, b))

    task = t.action(P, "GetCompositeSchedule", {"connectorId": 1, "duration": 600, "chargingRateUnit": "A"})
    limit = task and task["response"]["chargingSchedule"]["chargingSchedulePeriod"][0]["limit"]
    t.ok("charger applies the limit", limit == 16, task)

    sim.say("swipe 1 DATA-1")
    tx = t.wait(lambda: (lambda r: r["results"][0]["transaction_id"] if r["count"] else None)(get("/sessions/?search=DATA-1&status=Active")))
    t.ok("session started", tx)
    s, task = command(f"/chargers/{P}/charging-profiles/", {"connector_id": 1, "purpose": "TxProfile", "limit": 10, "unit": "A"})
    t.ok("session limit accepted", task and task["ocpp_status"] == "Accepted", (s, task))
    tx_profile = next((p for p in profiles() if p["purpose"] == "TxProfile"), None)
    t.ok("session limit stored with its transaction", tx_profile and tx_profile["transaction_id"] == tx, tx_profile)
    sim.say("swipe 1 DATA-1")
    t.ok("session limit gone with the session", t.wait(lambda: not any(p["purpose"] == "TxProfile" for p in profiles())))

    # A profile sent by hand is stored as well, and replaces the one of its stack level and purpose
    t.action(P, "SetChargingProfile", {"connectorId": 1, "csChargingProfiles": {
        "chargingProfileId": 50, "stackLevel": 0, "chargingProfilePurpose": "TxDefaultProfile", "chargingProfileKind": "Recurring",
        "recurrencyKind": "Daily", "chargingSchedule": {"chargingRateUnit": "A", "startSchedule": "2026-01-01T00:00:00Z",
                                                        "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 8}, {"startPeriod": 25200, "limit": 32}]}}})
    current = profiles()
    t.ok("manual profile replaced the one of its stack level", [p["profile_id"] for p in current if p["purpose"] == "TxDefaultProfile"] == [50], current)
    t.ok("its schedule is stored", any(p["recurrency_kind"] == "Daily" and len(p["schedule"]["chargingSchedulePeriod"]) == 2 for p in current))

    whole = next(p for p in current if p["purpose"] == "ChargePointMaxProfile")
    s, task = command(f"/chargers/{P}/charging-profiles/{whole['profile_id']}/clear/")
    t.ok("limit removed", task and task["ocpp_status"] == "Accepted" and len(profiles()) == 1, task)
    s, task = command(f"/chargers/{P}/charging-profiles/{whole['profile_id']}/clear/")
    t.ok("removing it again: Unknown", task and task["ocpp_status"] == "Unknown", task)

    # ---- Local list ----
    local_list = lambda: get(f"/chargers/{P}/local-list/")
    ll = local_list()
    t.ok("list not sent yet", ll["version"] is None and ll["supported"] and ll["changes"] == 2, ll)
    s, task = command(f"/chargers/{P}/local-list/sync/")
    t.ok("full list accepted", task and task["ocpp_status"] == "Accepted" and task["payload"]["updateType"] == "Full", task)
    ll = local_list()
    t.ok("stored: version 1, 2 tags, up to date", ll["version"] == 1 and ll["synced"] and len(ll["results"]) == 2 and ll["changes"] == 0, ll)
    s, b = t.post(f"/chargers/{P}/local-list/sync/")
    t.ok("nothing to send", s == 400, (s, b))

    d1 = next(x for x in get("/id-tags/")["results"] if x["tag_number"] == "DATA-1")
    t.req("PATCH", f"/id-tags/{d1['id']}/", {"is_active": False})
    t.post("/id-tags/", {"tag_number": "DATA-3"})
    t.ok("two changes", local_list()["changes"] == 2)
    s, task = command(f"/chargers/{P}/local-list/sync/")
    t.ok("differential accepted", task and task["ocpp_status"] == "Accepted" and task["payload"]["updateType"] == "Differential" and task["payload"]["listVersion"] == 2, task)
    statuses = {e["id_tag"]: e["id_tag_info"]["status"] for e in local_list()["results"]}
    t.ok("charger holds the changes", statuses == {"DATA-1": "Blocked", "DATA-2": "Accepted", "DATA-3": "Accepted"}, statuses)

    s, task = command(f"/chargers/{P}/local-list/check/")
    t.ok("charger reports version 2", task and task["response"].get("listVersion") == 2 and local_list()["synced"], task)

    # A differential update the charger refuses (old version) is followed by the full list (5.15)
    t.post("/id-tags/", {"tag_number": "DATA-4"})
    task = t.action(P, "SendLocalList", {"listVersion": 1, "updateType": "Differential", "localAuthorizationList": [{"idTag": "DATA-4", "idTagInfo": {"status": "Accepted"}}]})
    t.ok("old version: VersionMismatch", task and task["ocpp_status"] == "VersionMismatch", task)
    t.ok("full list sent after it", t.wait(lambda: (lambda l: l["version"] == 3 and l["synced"] and len(l["results"]) == 4)(local_list())), local_list())

    s, task = command(f"/chargers/{P}/local-list/sync/", {"clear": True})
    ll = local_list()
    t.ok("list emptied", task and task["ocpp_status"] == "Accepted" and ll["results"] == [] and ll["version"] == 4, ll)

    # ---- DataTransfer, central system to charger ----
    vendor = t.charger(P)["charge_point_vendor"]
    dt = lambda payload: t.action(P, "DataTransfer", payload)
    task = dt({"vendorId": vendor, "messageId": "GetStatus"})
    state = json.loads(task["response"]["data"]) if task and task["response"].get("data") else {}
    t.ok("charger sends its status", task["ocpp_status"] == "Accepted" and set(state) == {"1", "2"} and "meterWh" in state["1"], task)
    task = dt({"vendorId": vendor, "messageId": "Echo", "data": "ping"})
    t.ok("charger echoes", task["ocpp_status"] == "Accepted" and task["response"]["data"] == "ping", task)
    task = dt({"vendorId": vendor, "messageId": "Display", "data": "Welcome"})
    t.ok("charger shows a message", task["ocpp_status"] == "Accepted" and t.wait(lambda: "[display] Welcome" in sim.log(), 5), task)
    t.ok("charger rejects an empty message", dt({"vendorId": vendor, "messageId": "Display"})["ocpp_status"] == "Rejected")
    t.ok("unknown message id", dt({"vendorId": vendor, "messageId": "Nope"})["ocpp_status"] == "UnknownMessageId")
    t.ok("unknown vendor", dt({"vendorId": "acme"})["ocpp_status"] == "UnknownVendorId")

    # ---- DataTransfer, charger to central system ----
    def from_charger(line, expect):
        sim.say(line)
        return t.wait(lambda: expect in sim.log(), 10)

    t.ok("server echoes", from_charger("data com.amplytic Echo hello world", "DataTransfer reply: Accepted hello world"))
    t.ok("server sends its time", from_charger("data com.amplytic Time", 'DataTransfer reply: Accepted {"currentTime"'))
    t.ok("server rejects bad JSON", from_charger("data com.amplytic Json oops", "DataTransfer reply: Rejected"))
    t.ok("server: unknown message", from_charger("data com.amplytic Nope", "DataTransfer reply: UnknownMessageId"))
    t.ok("server: unknown vendor", from_charger("data acme", "DataTransfer reply: UnknownVendorId"))
    echo = next((a for a in t.activities(P, 50) if a["action"] == "DataTransfer" and a["call_payload"].get("data") == "hello world"), None)
    t.ok("message log has the data and the reply", echo and echo["call_result_payload"].get("data") == "hello world", echo)
