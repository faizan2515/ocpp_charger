"""Every command the central system sends, sessions, reservations, reports, tenant isolation."""

import time
from datetime import datetime, timedelta, timezone


def run(t):
    t.register("a")
    Z = t.register("b")  # another tenant
    P, KEY = t.new_charger(latitude="52.370000", longitude="4.890000")
    c = t.charger(P)
    t.ok("password and Pending on create", len(KEY) == 40 and c["has_password"] and c["registration_status"] == "Pending", c)

    for path in ("/chargers/", "/sessions/", "/id-tags/", "/tasks/", "/reservations/", "/analytics/overview/", f"/configurations/{P}/"):
        s, b = t.req("GET", path, token="")
        t.ok("anonymous 401 " + path, s == 401, (s, b))
    s, b = t.post("/id-tags/", {"tag_number": "TAG1", "name": "Driver"})
    t.ok("create tag", s == 201, (s, b))
    s, b = t.post("/id-tags/", {"tag_number": "tag1"})
    t.ok("duplicate tag (other case) 400", s == 400, (s, b))
    s, b = t.post(f"/chargers/{P}/reset/", {"type": "Soft"})
    t.ok("command to an offline charger 400", s == 400, (s, b))

    sim = t.simulator(P, KEY, "--meter-interval", "1", "--finishing-time", "3", "--speed", "200", "--battery", "6000")
    conn = lambda n: t.connector(P, n)
    is_ = lambda n, status, seconds=20: t.connector_is(P, n, status, seconds)

    def expect(name, task, want="Accepted"):
        t.ok(f"{name} -> {want}", bool(task) and task["status"] == "Completed" and (want is None or task["ocpp_status"] == want), task)
        return task

    def act(action, payload, want="Accepted"):
        return expect(action, t.action(P, action, payload), want)

    def post(name, path, data, want="Accepted"):
        s, task = t.command(path, data)
        if s > 201:
            return t.ok(name, False, (s, task))
        return expect(name, task, want)

    t.ok("online, 2 connectors available", is_(1, "Available", 40) and is_(2, "Available"), t.charger(P))
    c = t.charger(P)
    t.ok("boot data and heartbeat", c["is_connected"] and c["charge_point_vendor"] and c["last_heartbeat"], c)
    t.ok("configuration stored", t.wait(lambda: len(t.get(f"/configurations/{P}/")["configurations"]) >= 20))

    # ---- Tenant isolation ----
    for method, path, data in (
        ("GET", f"/chargers/{P}/", None),
        ("POST", f"/chargers/{P}/reset/", {"type": "Soft"}),
        ("GET", f"/configurations/{P}/", None),
        ("POST", "/tasks/action/", {"point_id": P, "action": "ClearCache", "payload": {}}),
        ("POST", "/sessions/start/", {"point_id": P, "connector_id": 1, "id_tag": "TAG1"}),
        ("DELETE", f"/chargers/{P}/", None),
    ):
        s, b = t.req(method, path, data, Z)
        t.ok(f"other tenant 404 {method} {path}", s == 404, (s, b))

    # ---- Simple commands ----
    act("ClearCache", {})
    act("GetConfiguration", {"key": ["HeartbeatInterval", "Nope"]}, None)
    act("GetLocalListVersion", {}, None)
    act("SendLocalList", {"listVersion": 1, "updateType": "Full", "localAuthorizationList": [{"idTag": "LOCAL", "idTagInfo": {"status": "Accepted"}}]})
    act("SendLocalList", {"listVersion": 1, "updateType": "Differential"}, "VersionMismatch")
    vendor = t.charger(P)["charge_point_vendor"]
    act("DataTransfer", {"vendorId": vendor, "data": "x"})
    act("DataTransfer", {"vendorId": "X"}, "UnknownVendorId")
    act("TriggerMessage", {"requestedMessage": "StatusNotification", "connectorId": 1})
    act("UnlockConnector", {"connectorId": 1}, "Unlocked")

    def profile(number, purpose):
        return {"chargingProfileId": number, "stackLevel": 1, "chargingProfilePurpose": purpose, "chargingProfileKind": "Relative",
                "chargingSchedule": {"chargingRateUnit": "A", "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 10.5}]}}

    act("SetChargingProfile", {"connectorId": 1, "csChargingProfiles": profile(1, "TxDefaultProfile")})
    act("GetCompositeSchedule", {"connectorId": 1, "duration": 600, "chargingRateUnit": "W"})
    act("ClearChargingProfile", {"id": 1})
    act("ClearChargingProfile", {"id": 1}, "Unknown")
    act("GetDiagnostics", {"location": "ftp://example.com/x"}, None)
    t.ok("diagnostics uploaded", t.wait(lambda: t.charger(P)["diagnostics_status"] == "Uploaded"))
    act("UpdateFirmware", {"location": "ftp://example.com/x", "retrieveDate": "2020-01-01T00:00:00Z"}, None)
    t.ok("firmware installed", t.wait(lambda: t.charger(P)["firmware_status"] == "Installed"))
    s, b = t.post("/tasks/action/", {"point_id": P, "action": "Reset", "payload": {"type": "Wrong"}})
    t.ok("invalid payload 400", s == 400, (s, b))
    s, b = t.post("/tasks/action/", {"point_id": P, "action": "Nope", "payload": {}})
    t.ok("unknown action 400", s == 400, (s, b))

    # ---- Configuration and availability ----
    post("change configuration", f"/configurations/{P}/", {"key": "MeterValueSampleInterval", "value": "2"})
    t.ok("read-only key 400", t.post(f"/configurations/{P}/", {"key": "NumberOfConnectors", "value": "9"})[0] == 400)
    post("refresh configuration", f"/configurations/{P}/refresh/", {}, None)
    config = {x["key"]: x["value"] for x in t.get(f"/configurations/{P}/")["configurations"]}
    t.ok("configuration values", config["MeterValueSampleInterval"] == "2" and config["NumberOfConnectors"] == "2", config)
    post("inoperative", f"/chargers/{P}/change-availability/", {"connector_id": 2, "type": "Inoperative"})
    t.ok("connector 2 out of service", is_(2, "Unavailable"))
    post("operative", f"/chargers/{P}/change-availability/", {"connector_id": 0, "type": "Operative"})
    t.ok("connector 2 available", is_(2, "Available"))

    # ---- Remote session ----
    s, b = t.post("/sessions/start/", {"point_id": P, "connector_id": 1, "id_tag": "UNKNOWN"})
    t.ok("start with an unknown tag refused", s in (400, 404), (s, b))
    post("remote start", "/sessions/start/", {"point_id": P, "connector_id": 1, "id_tag": "tag1"})
    t.ok("charging", is_(1, "Charging"))
    running = lambda: t.get("/sessions/?running=true")["results"]
    x = t.wait(lambda: (lambda r: r[0] if r and float(r[0]["total_energy"] or 0) > 0 and r[0]["current_power"] else None)(running()))
    t.ok("live energy, power and charge level", bool(x) and 5 < float(x["current_power"]) < 23 and x["current_soc"], x)
    o = t.get("/analytics/overview/")
    t.ok("overview", o["active_sessions"] == 1 and o["active_chargers"] == 1 and o["markers"][0]["status"] == "Available", o)
    o = t.get("/analytics/overview/", Z)
    t.ok("overview of another tenant empty", o["total_chargers"] == 0 and o["active_sessions"] == 0 and not o["markers"], o)
    t.ok("sessions of another tenant empty", t.get("/sessions/", Z)["count"] == 0)
    post("remote stop", "/sessions/end/", {"point_id": P, "transaction_id": x["transaction_id"]})
    t.ok("finishing", is_(1, "Finishing", 5))
    t.ok("available again", is_(1, "Available"))
    session = lambda tx: next(r for r in t.get("/sessions/")["results"] if r["transaction_id"] == tx)
    r = session(x["transaction_id"])
    t.ok("session completed", r["status"] == "Completed" and r["stop_reason"] == "Remote" and float(r["total_energy"]) > 0 and r["end_time"] and r["total_idle_time"], r)

    # ---- Local session ----
    sim.say("swipe 2 NOBODY")
    time.sleep(3)
    t.ok("unknown card refused", conn(2) == "Available" and not running(), running())
    sim.say("swipe 2 TAG1")
    t.ok("card starts", is_(2, "Charging"))
    n = t.wait(lambda: running() or None)[0]["transaction_id"]
    sim.say("drop")
    time.sleep(4)
    t.ok("session survives a reconnect", is_(2, "Charging") and running()[0]["transaction_id"] == n, running())
    sim.say("swipe 2 TAG1")
    t.ok("card stops", is_(2, "Available"))
    r = session(n)
    t.ok("local stop", r["status"] == "Completed" and r["stop_reason"] == "Local", r)

    # ---- Reservation ----
    expiry = lambda seconds: (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
    latest = lambda: t.get("/reservations/")["results"][0]
    post("reserve", "/reservations/reserve/", {"point_id": P, "connector_id": 1, "id_tag": "TAG1", "expiry_date": expiry(600)})
    t.ok("reserved", is_(1, "Reserved") and latest()["status"] == "Accepted", latest())
    post("cancel reservation", "/reservations/reserve/cancel/", {"reservation_id": latest()["reservation_id"]})
    t.ok("cancelled", is_(1, "Available") and latest()["status"] == "Cancelled", latest())
    post("reserve again", "/reservations/reserve/", {"point_id": P, "connector_id": 1, "id_tag": "TAG1", "expiry_date": expiry(600)})
    is_(1, "Reserved")
    post("start on the reservation", "/sessions/start/", {"point_id": P, "connector_id": 1, "id_tag": "TAG1"})
    t.ok("charging on the reservation", is_(1, "Charging"))
    t.ok("reservation used", latest()["status"] in ("Consumed", "Used"), latest())
    n = running()[0]["transaction_id"]
    act("SetChargingProfile", {"connectorId": 1, "csChargingProfiles": profile(2, "TxProfile")})
    t.ok("power limited to 10.5 A", t.wait(lambda: running() and 0 < float(running()[0]["current_power"] or 0) <= 7.3), running())

    # ---- Reset, fault, reports ----
    post("hard reset", f"/chargers/{P}/reset/", {"type": "Hard"})
    r = t.wait(lambda: (lambda r: r if r["status"] == "Completed" else None)(session(n)))
    t.ok("reset stops the session", bool(r) and r["stop_reason"] == "HardReset", session(n))
    t.ok("back online", t.wait(lambda: t.charger(P)["is_connected"] and conn(1) == "Available"))
    sim.say("fault 1")
    t.ok("faulted", is_(1, "Faulted"))
    o = t.get("/analytics/overview/")
    t.ok("overview counts the fault", o["offline_or_faulted_chargers"] == 1, o)
    sim.say("clear 1")
    t.ok("fault cleared", is_(1, "Available"))
    for period, buckets in (("daily", 24), ("monthly", 30), ("yearly", 12)):
        s, b = t.req("GET", "/analytics/reports/?period=" + period)
        t.ok("report " + period, s == 200 and sum(b["sessions"]) == 3 and sum(b["energy"]) > 0 and len(b["categories"]) == buckets, (s, b))
    log = t.get(f"/chargers/{P}/activities/")
    t.ok("message log", log["count"] > 50, log["count"])
    failed = [a for a in log["results"] if a["status"] == "Failed"]
    t.ok("no failed message", not failed, failed)

    sim.kill()
    t.ok("offline after the charger is gone", t.wait(lambda: not t.charger(P)["is_connected"], 50), t.charger(P))
    s, b = t.req("DELETE", f"/chargers/{P}/")
    t.ok("delete charger", s == 204, (s, b))
    t.chargers.remove(P)
