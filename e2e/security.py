"""Charger passwords, boot registration (Pending, Rejected) and ConcurrentTx."""

import asyncio
import json
import time


def run(t):
    t.register("a")
    P, KEY = t.new_charger("Main")
    Q, KEY2 = t.new_charger("Second")
    R, KEY3 = t.new_charger("Raw")
    t.post("/id-tags/", {"tag_number": "TAG1"})
    sim_options = ("--meter-interval", "1", "--finishing-time", "2", "--speed", "50", "--battery", "6000")
    conn = t.connector

    # ---- Passwords (OCPP-J 6.2.2) ----
    t.ok("refused without password, asked for Basic auth", t.handshake(P)[0] == 401)
    t.ok("refused with a wrong password", t.handshake(P, "00" * 20)[0] == 401)
    t.ok("refused with another charger's password", t.handshake(Q, KEY)[0] == 401)
    t.ok("password as raw bytes (the spec)", t.handshake(P, KEY)[0] == 101)
    t.ok("password as hexadecimal text", t.handshake(P, KEY.lower().encode())[0] == 101)
    time.sleep(1)
    t.ok("attempts left it offline", not t.charger(P)["is_connected"], t.charger(P))

    nopw = t.simulator(P, None, *sim_options, label="nopw")
    time.sleep(4)
    t.ok("simulator without password stays out", not t.charger(P)["is_connected"] and "HTTP 401" in nopw.log(), nopw.log()[-300:])
    nopw.kill()

    # ---- Pending until set up, then Accepted ----
    async def raw_session():
        """Before being accepted, only BootNotification is answered (errata 3.10)."""
        async with t.connect(R, KEY3.encode()) as ws:
            await ws.send(json.dumps([2, "m1", "Heartbeat", {}]))
            first = json.loads(await ws.recv())
            await ws.send(json.dumps([2, "m2", "BootNotification", {"chargePointVendor": "Raw", "chargePointModel": "Test"}]))
            while True:  # skip the server's own requests (GetConfiguration)
                second = json.loads(await ws.recv())
                if second[0] == 3 and second[1] == "m2":
                    return first, second

    first, second = asyncio.run(raw_session())
    t.ok("message before the boot gets SecurityError", first[0] == 4 and first[2] == "SecurityError", first)
    t.ok("first boot is Pending", second[2]["status"] == "Pending" and second[2]["interval"] == 30, second)

    sim = t.simulator(P, KEY, *sim_options, label="main")
    t.ok("accepted after its configuration was read", t.wait(lambda: t.charger(P)["registration_status"] == "Accepted", 30), t.charger(P))
    t.ok("connectors reported", t.connector_is(P, 1, "Available"), t.charger(P))
    acts = t.activities(P)
    replies = [(a["call_result_payload"] or {}).get("status") for a in reversed(acts) if a["action"] == "BootNotification"]
    t.ok("boots Pending, then Accepted", replies[:1] == ["Pending"] and replies[-1] == "Accepted", replies)
    t.ok("asked to boot again (TriggerMessage)", any(a["action"] == "TriggerMessage" and a["call_payload"].get("requestedMessage") == "BootNotification" for a in acts))
    t.ok("configuration stored", len(t.get(f"/configurations/{P}/")["configurations"]) >= 20)
    s, b = t.post("/tasks/action/", {"point_id": P, "action": "TriggerMessage", "payload": {"requestedMessage": "BootNotification"}})
    t.ok("no boot asked for once accepted", s == 400 and "Restart" in str(b), (s, b))

    sim2 = t.simulator(Q, KEY2, *sim_options, label="second")
    t.ok("second charger accepted", t.connector_is(Q, 1, "Available", 30), t.charger(Q))

    # ---- ConcurrentTx ----
    sim.say("swipe 1 TAG1")
    t.ok("card charges at the first", t.connector_is(P, 1, "Charging"))
    s, b = t.post("/sessions/start/", {"point_id": Q, "connector_id": 1, "id_tag": "TAG1"})
    t.ok("remote start with a busy card refused", s == 400 and P in str(b), (s, b))
    sim2.say("swipe 1 TAG1")
    sessions = lambda p: [x for x in t.get("/sessions/?page_size=50")["results"] if x["point_id"] == p]
    t.ok("second charger stops it (ConcurrentTx)", t.wait(lambda: sessions(Q) and sessions(Q)[0]["stop_reason"] == "DeAuthorized"), sessions(Q))
    t.ok("StartTransaction answered ConcurrentTx", any(
        a["action"] == "StartTransaction" and (a["call_result_payload"] or {}).get("idTagInfo", {}).get("status") == "ConcurrentTx"
        for a in t.activities(Q)))
    s, b = t.post(f"/chargers/{P}/disable/")
    t.ok("no disabling while a session runs", s == 400, (s, b))
    s, task = t.command("/sessions/end/", {"point_id": P, "transaction_id": sessions(P)[0]["transaction_id"]})
    t.ok("first session stopped", s == 200 and task["status"] == "Completed")
    t.ok("card free again", t.wait(lambda: sessions(P)[0]["status"] == "Completed"))
    t.connector_is(Q, 1, "Available")
    s, b = t.post("/sessions/start/", {"point_id": Q, "connector_id": 1, "id_tag": "TAG1"})
    t.ok("now it starts at the second", s == 200 and t.connector_is(Q, 1, "Charging"), (s, b, t.charger(Q)))
    t.post("/sessions/end/", {"point_id": Q, "transaction_id": sessions(Q)[0]["transaction_id"]})

    # ---- New password, sent to the charger ----
    s, b = t.post(f"/chargers/{P}/password/", {"send_to_charger": True})
    NEW = b["auth_key"]
    task = t.task(b["task_id"])
    t.ok("charger accepted the new password", s == 200 and task["ocpp_status"] == "Accepted", (s, b, task))
    t.ok("simulator took it", t.wait(lambda: NEW in sim.log(), 5))
    logs = json.dumps(t.activities(P)) + json.dumps(t.get("/tasks/?page_size=100"))
    t.ok("never stored in plain text", NEW not in logs and "********" in logs)
    t.ok("old password refused now", t.handshake(P, KEY)[0] == 401)
    sim.say("drop")
    time.sleep(3)
    t.ok("reconnects with the new one", t.wait(lambda: t.charger(P)["is_connected"] and conn(P, 1) == "Available") and "HTTP 401" not in sim.log(), sim.log()[-400:])

    # ---- New password, entered by hand ----
    s, b = t.post(f"/chargers/{P}/password/", {"send_to_charger": False})
    t.ok("password entered by hand applies at once", s == 200 and b["task_id"] is None and t.handshake(P, NEW)[0] == 401)
    s, b = t.post(f"/chargers/{P}/password/", {"send_to_charger": True})
    t.task(b["task_id"])
    s, b = t.post("/tasks/action/", {"point_id": P, "action": "ChangeConfiguration", "payload": {"key": "AuthorizationKey", "value": "secret"}})
    t.ok("bad key refused", s == 400, (s, b))

    # ---- Disable and enable ----
    sim2.kill()
    s, b = t.post(f"/chargers/{P}/disable/")
    t.ok("disabled", s == 200 and b["registration_status"] == "Rejected", (s, b))
    time.sleep(1)
    t.ok("connection dropped", "Connection closed" in sim.log() or not t.charger(P)["is_connected"])
    t.ok("reconnects and is Rejected", t.wait(lambda: "Registration Rejected" in sim.log()), sim.log()[-400:])
    s, b = t.post(f"/chargers/{P}/reset/", {"type": "Soft"})
    t.ok("commands refused while disabled", s == 400 and "disabled" in str(b), (s, b))
    s, b = t.post(f"/chargers/{P}/enable/")
    t.ok("enabled: Pending", s == 200 and b["registration_status"] == "Pending", (s, b))
    t.ok("accepted at its next boot", t.wait(lambda: t.charger(P)["registration_status"] == "Accepted" and conn(P, 1) == "Available"
                                              and sim.log().count("Accepted by the central system") >= 3, 80), sim.log()[-500:])
    s, task = t.command(f"/chargers/{P}/reset/", {"type": "Soft"})
    t.ok("commands work again", s == 200 and task["ocpp_status"] == "Accepted", (s, task))

    # ---- A charger that boots only once (as EVerest does) ----
    O, KEY4 = t.new_charger("Boots once")
    once = t.simulator(O, KEY4, *sim_options, "--boot-once", label="once")
    t.ok("boots once and is accepted", t.wait(lambda: t.charger(O)["registration_status"] == "Accepted" and conn(O, 1) == "Available", 60), once.log()[-400:])
    s, b = t.post(f"/chargers/{O}/disable/")
    t.ok("disabled", s == 200 and b["registration_status"] == "Rejected", (s, b))
    t.ok("reconnects without a boot", t.wait(lambda: "Reconnected without booting" in once.log() and t.charger(O)["is_connected"], 30), once.log()[-400:])
    boots = lambda: [a["action"] for a in t.activities(O)].count("BootNotification")
    booted = boots()  # Pending, then the boot the server asked for
    s, b = t.post(f"/chargers/{O}/enable/")
    t.ok("enabled: Pending", s == 200 and b["registration_status"] == "Pending", (s, b))
    t.ok("set up without a boot and accepted", t.wait(lambda: t.charger(O)["registration_status"] == "Accepted" and t.charger(O)["is_connected"], 60), once.log()[-500:])
    t.ok("never booted again", boots() == booted, (booted, boots()))
    actions = [a["action"] for a in t.activities(O)]
    t.ok("server read its configuration and asked for its statuses", "GetConfiguration" in actions and "TriggerMessage" in actions, actions[:15])
    t.ok("its statuses accepted again", t.wait(lambda: conn(O, 1) == "Available" and conn(O, 2) == "Available", 30))
    s, task = t.command(f"/chargers/{O}/reset/", {"type": "Soft"})
    t.ok("commands work", s == 200 and task["ocpp_status"] == "Accepted", (s, task))
    t.ok("boots after a reset", t.wait(lambda: boots() == booted + 1 and t.charger(O)["registration_status"] == "Accepted", 30), boots())
    once.kill()
