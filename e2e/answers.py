"""
The rarer answers of a charger: refusals, errors, no reply, invalid replies.

The simulator gives most of them only when told to (console command `answer`),
the others come from the state it is in: busy, faulted, out of service.
"""

import time
from datetime import datetime, timedelta, timezone


def run(t):
    t.register("a")
    P, KEY = t.new_charger("Answers")
    t.post("/id-tags/", {"tag_number": "ANS-1"})
    sim = t.simulator(P, KEY, "--meter-interval", "1", "--finishing-time", "2")
    t.ok("online", t.connector_is(P, 1, "Available", 40) and t.connector_is(P, 2, "Available"), t.charger(P))

    def act(action, payload=None, answer=None, seconds=20):
        if answer:
            sim.answer(action, answer)
        return t.action(P, action, payload, seconds)

    def answered(name, task, status):
        return t.ok(f"{name}: {status}", bool(task) and task["status"] == "Completed" and task["ocpp_status"] == status, task)

    def notified(words):
        return t.wait(lambda: [n for n in t.notifications() if all(w in n["title"] + " " + n["message"] for w in words)], 10)

    running = lambda: t.get(f"/sessions/?running=true&search={P}")["results"]
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()

    # ---- Refusals with only a status ----
    answered("Reset refused", act("Reset", {"type": "Soft"}, "Rejected"), "Rejected")
    time.sleep(2)
    t.ok("no restart after a refused reset", "Rebooting" not in sim.log() and t.charger(P)["is_connected"])
    answered("ClearCache refused", act("ClearCache", {}, "Rejected"), "Rejected")
    answered("UnlockConnector failed", act("UnlockConnector", {"connectorId": 1}, "UnlockFailed"), "UnlockFailed")
    answered("UnlockConnector not supported", act("UnlockConnector", {"connectorId": 1}, "NotSupported"), "NotSupported")
    answered("GetCompositeSchedule refused", act("GetCompositeSchedule", {"connectorId": 1, "duration": 60}, "Rejected"), "Rejected")
    answered("TriggerMessage not implemented", act("TriggerMessage", {"requestedMessage": "Heartbeat"}, "NotImplemented"), "NotImplemented")
    answered("DataTransfer refused", act("DataTransfer", {"vendorId": "X"}, "Rejected"), "Rejected")

    # ---- Availability ----
    sim.answer("ChangeAvailability", "Rejected")
    s, task = t.command(f"/chargers/{P}/change-availability/", {"connector_id": 2, "type": "Inoperative"})
    answered("ChangeAvailability refused", task, "Rejected")
    time.sleep(1)
    t.ok("connector stays available", t.connector(P, 2) == "Available")

    # ---- Configuration ----
    config = lambda key: next((c for c in t.get(f"/configurations/{P}/")["configurations"] if c["key"] == key), None)
    before = config("HeartbeatInterval")["value"]
    answered("ChangeConfiguration refused", act("ChangeConfiguration", {"key": "HeartbeatInterval", "value": "77"}, "Rejected"), "Rejected")
    after = config("HeartbeatInterval")
    t.ok("refused value not stored", after["value"] == before and after["status"] == "Rejected", after)
    answered("ChangeConfiguration needs a reboot", act("ChangeConfiguration", {"key": "HeartbeatInterval", "value": "78"}, "RebootRequired"), "RebootRequired")
    after = config("HeartbeatInterval")
    t.ok("value stored, reboot noted", after["value"] == "78" and after["status"] == "RebootRequired", after)
    answered("unknown configuration key", act("ChangeConfiguration", {"key": "NoSuchKey", "value": "1"}), "NotSupported")

    # A charger that refuses a new password keeps the old one
    sim.answer("ChangeConfiguration", "Rejected")
    s, b = t.post(f"/chargers/{P}/password/", {"send_to_charger": True})
    answered("new password refused", t.task(b["task_id"]) if s == 200 else None, "Rejected")
    sim.say("drop")
    time.sleep(3)
    t.ok("old password still works", t.wait(lambda: t.charger(P)["is_connected"]) and "HTTP 401" not in sim.log(), sim.log()[-300:])

    # ---- Power limits ----
    profile = {"chargingProfileId": 70, "stackLevel": 3, "chargingProfilePurpose": "TxDefaultProfile", "chargingProfileKind": "Relative",
               "chargingSchedule": {"chargingRateUnit": "A", "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 12}]}}
    profiles = lambda: [p["profile_id"] for p in t.get(f"/chargers/{P}/charging-profiles/")["results"]]
    answered("SetChargingProfile refused", act("SetChargingProfile", {"connectorId": 1, "csChargingProfiles": profile}, "Rejected"), "Rejected")
    answered("SetChargingProfile not supported", act("SetChargingProfile", {"connectorId": 1, "csChargingProfiles": profile}, "NotSupported"), "NotSupported")
    t.ok("refused profiles not stored", 70 not in profiles(), profiles())

    # ---- Local list ----
    local_list = lambda: t.get(f"/chargers/{P}/local-list/")
    full = {"listVersion": 5, "updateType": "Full", "localAuthorizationList": [{"idTag": "ANS-1", "idTagInfo": {"status": "Accepted"}}]}
    answered("full list failed", act("SendLocalList", full, "Failed"), "Failed")
    ll = local_list()
    t.ok("failed list not stored", ll["version"] is None and not ll["results"], ll)
    t.ok("full list accepted", act("SendLocalList", full)["ocpp_status"] == "Accepted")
    diff = {"listVersion": 6, "updateType": "Differential", "localAuthorizationList": [{"idTag": "ANS-2"}]}
    answered("differential update failed", act("SendLocalList", diff, "Failed"), "Failed")
    full_after = lambda: [x for x in t.get("/tasks/?page_size=20")["results"] if x["command"] == "SendLocalList" and x["payload"].get("updateType") == "Full"
                          and x["payload"]["listVersion"] == 6 and x["ocpp_status"] == "Accepted"]
    t.ok("full list sent after it (5.15)", t.wait(full_after) and (lambda l: l["synced"] and l["version"] == 6)(local_list()), local_list())
    task = act("GetLocalListVersion", {}, 'json {"listVersion": 99}')
    t.ok("charger reports another version", task and task["status"] == "Completed", task)
    t.ok("list then unknown", not local_list()["synced"], local_list())
    task = act("GetLocalListVersion", {}, 'json {"listVersion": -1}')
    t.ok("charger without a local list (-1)", task and not local_list()["supported"], local_list())
    answered("SendLocalList not supported", act("SendLocalList", full, "NotSupported"), "NotSupported")
    t.ok("list unsupported", not local_list()["supported"], local_list())
    act("GetLocalListVersion", {})  # the simulator's real version: supported again

    # ---- TriggerMessage: each message a charger can be asked for ----
    for message, connector in (("Heartbeat", None), ("StatusNotification", None), ("StatusNotification", 2), ("MeterValues", 1),
                               ("DiagnosticsStatusNotification", None), ("FirmwareStatusNotification", None)):
        since = {a["id"] for a in t.activities(P, 30)}
        payload = {"requestedMessage": message, **({"connectorId": connector} if connector else {})}
        answered(f"TriggerMessage {message}", act("TriggerMessage", payload), "Accepted")
        expected = {"StatusNotification": 2 if connector is None else 1}.get(message, 1)
        sent = t.wait(lambda: (lambda found: found if len(found) >= expected else None)(
            [a for a in t.activities(P, 30) if a["id"] not in since and a["action"] == message and a["status"] == "Completed"]), 10)
        t.ok(f"charger sent {message}" + (f" for connector {connector}" if connector else ""), sent and len(sent) >= expected, sent)

    # ---- Firmware and diagnostics failures ----
    act("GetDiagnostics", {"location": "ftp://example.com/fail-upload.zip"})
    t.ok("diagnostics upload failed", t.wait(lambda: t.charger(P)["diagnostics_status"] == "UploadFailed"), t.charger(P)["diagnostics_status"])
    t.ok("notified: upload failed", notified(["couldn't upload"]))
    act("UpdateFirmware", {"location": "ftp://example.com/fail-download.bin", "retrieveDate": "2020-01-01T00:00:00Z"})
    t.ok("firmware download failed", t.wait(lambda: t.charger(P)["firmware_status"] == "DownloadFailed"), t.charger(P)["firmware_status"])
    t.ok("notified: download failed", notified(["couldn't download"]))
    act("UpdateFirmware", {"location": "ftp://example.com/fail-install.bin", "retrieveDate": "2020-01-01T00:00:00Z"})
    t.ok("firmware installation failed", t.wait(lambda: t.charger(P)["firmware_status"] == "InstallationFailed", 30), t.charger(P)["firmware_status"])
    t.ok("notified: installation failed", notified(["couldn't install"]))
    t.wait(lambda: t.charger(P)["is_connected"] and t.connector(P, 1) == "Available", 30)

    # ---- Reservations refused ----
    reservation = lambda: t.get("/reservations/")["results"][0]

    def reserve(connector=1, answer=None):
        if answer:
            sim.answer("ReserveNow", answer)
        s, b = t.post("/reservations/reserve/", {"point_id": P, "connector_id": connector, "id_tag": "ANS-1", "expiry_date": expiry})
        return t.task(b["task_id"]) if s in (200, 201) else (s, b)

    answered("ReserveNow refused", reserve(1, "Rejected"), "Rejected")
    t.ok("reservation stored as refused", reservation()["status"] == "Rejected", reservation())
    t.ok("notified: reservation refused", notified(["was refused", "Rejected"]))
    task = reserve(1, "error InternalError")
    t.ok("ReserveNow error: task failed", task and task["status"] == "Failed", task)
    t.ok("reservation with an error is refused", t.wait(lambda: reservation()["status"] == "Rejected"), reservation())

    # The API reserves only connectors that are available; the charger may know better
    sim.say("fault 2")
    t.connector_is(P, 2, "Faulted")
    s, b = reserve(2)
    t.ok("a faulted connector can't be reserved", s == 400 and "Faulted" in str(b), (s, b))
    sim.say("clear 2")
    t.connector_is(P, 2, "Available")
    for status in ("Faulted", "Occupied", "Unavailable"):
        answered(f"ReserveNow answered {status}", reserve(2, status), status)
        t.ok(f"reservation stored as {status}", reservation()["status"] == status, reservation())
        t.ok(f"notified: {status}", notified(["was refused", status]))

    answered("ReserveNow", reserve(1), "Accepted")
    t.connector_is(P, 1, "Reserved")
    rid = reservation()["reservation_id"]
    sim.answer("CancelReservation", "Rejected")
    s, task = t.command("/reservations/reserve/cancel/", {"reservation_id": rid})
    answered("CancelReservation refused", task, "Rejected")
    t.ok("reservation still on", reservation()["status"] == "Accepted" and t.connector(P, 1) == "Reserved", reservation())
    s, task = t.command("/reservations/reserve/cancel/", {"reservation_id": rid})
    answered("CancelReservation", task, "Accepted")
    t.connector_is(P, 1, "Available")

    # ---- Sessions ----
    sim.answer("RemoteStartTransaction", "Rejected")
    s, task = t.command("/sessions/start/", {"point_id": P, "connector_id": 1, "id_tag": "ANS-1"})
    answered("RemoteStartTransaction refused", task, "Rejected")
    time.sleep(2)
    t.ok("no session after a refused start", not running() and t.connector(P, 1) == "Available", running())

    s, task = t.command("/sessions/start/", {"point_id": P, "connector_id": 1, "id_tag": "ANS-1"})
    t.ok("charging", t.connector_is(P, 1, "Charging"))
    tx = t.wait(lambda: running() or None)[0]["transaction_id"]
    s, b = reserve(1)
    t.ok("a busy connector can't be reserved", s == 400, (s, b))
    sim.answer("RemoteStopTransaction", "Rejected")
    s, task = t.command("/sessions/end/", {"point_id": P, "transaction_id": tx})
    answered("RemoteStopTransaction refused", task, "Rejected")
    time.sleep(2)
    t.ok("session goes on after a refused stop", running() and t.connector(P, 1) == "Charging", running())

    s, task = t.command(f"/chargers/{P}/change-availability/", {"connector_id": 1, "type": "Inoperative"})
    answered("out of service during a session", task, "Scheduled")
    t.ok("charging until the session ends", t.connector(P, 1) == "Charging")
    t.command("/sessions/end/", {"point_id": P, "transaction_id": tx})
    t.ok("out of service after the session", t.connector_is(P, 1, "Unavailable"), t.connector(P, 1))
    t.command(f"/chargers/{P}/change-availability/", {"connector_id": 1, "type": "Operative"})
    t.ok("back in service", t.connector_is(P, 1, "Available"))

    # ---- No usable reply ----
    task = act("Reset", {"type": "Soft"}, "error NotImplemented")
    t.ok("CALLERROR: task failed with its code", task and task["status"] == "Failed" and (task["response"] or {}).get("errorCode") == "NotImplemented", task)
    t.ok("notified: Reset failed", notified(["Reset to", "failed", "NotImplemented"]))
    error_log = next((a for a in t.activities(P, 30) if a["action"] == "Reset"), None)
    t.ok("message log shows the error", error_log and error_log["status"] == "Failed", error_log)

    task = act("Reset", {"type": "Soft"}, 'json {"status": "Nope"}')
    t.ok("invalid reply: task failed", task and task["status"] == "Failed" and "Nope" in (task["response"] or {}).get("errorDescription", ""), task)
    invalid = next((a for a in t.activities(P, 30) if a["action"] == "Reset"), None)
    t.ok("message log keeps the invalid reply", invalid and invalid["status"] == "Failed" and invalid["call_result_payload"] == {"status": "Nope"}, invalid)
    t.ok("charger still connected", t.charger(P)["is_connected"])

    started = time.time()
    task = act("ClearCache", {}, "silent", seconds=60)
    t.ok("no reply: task failed", task and task["status"] == "Failed", task)
    t.ok("given up after about 30 seconds", 25 < time.time() - started < 50, round(time.time() - started))
    t.ok("notified: no reply", notified(["ClearCache to", "failed", "did not reply"]))
    answered("next command works again", act("ClearCache", {}), "Accepted")
