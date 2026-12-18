"""
The OCPP 1.6 security extension (whitepaper edition 3): security events, our
certificates, security profiles 2 and 3 through the TLS proxy, GetLog and
signed firmware. Needs the proxy of the backend (wss://localhost:8443).
"""

import asyncio
import ssl
import time

import websockets

TLS_URL = "wss://127.0.0.1:8443/ws/ocpp"


def run(t):
    t.register("a")
    P, KEY = t.new_charger("Secure")
    Q, KEY2 = t.new_charger("Other CPO")
    get, command = t.get, t.command
    security = lambda point_id: get(f"/security/{point_id}/")
    events = lambda point_id: [e["event_type"] for e in get(f"/security/{point_id}/events/?page_size=100")["results"]]
    cpo = security(P)["cpo_name"]
    t.ok("server has a TLS address", security(P)["tls_url"] == f"{TLS_URL}/{P}", security(P))

    sim = t.simulator(P, KEY, "--cpo-name", cpo, "--tls-url", TLS_URL, label="secure")
    online = lambda p: t.wait(lambda: (lambda c: c["is_connected"] and c["registration_status"] == "Accepted")(t.charger(p)), 40)
    t.ok("online with profile 1", online(P) and t.charger(P)["security_profile"] == 1, t.charger(P))

    # ---- Security events (A04) ----
    t.ok("startup reported", t.wait(lambda: "StartupOfTheDevice" in events(P)), events(P))
    sim.say("security TamperDetectionActivated Cover opened")
    t.ok("tamper event stored", t.wait(lambda: "TamperDetectionActivated" in events(P)), events(P))
    event = get(f"/security/{P}/events/")["results"][0]
    t.ok("critical, with its information", event["critical"] and event["tech_info"] == "Cover opened", event)
    notes = [n for n in t.notifications() if "security-events" in (n.get("link") or "")]
    t.ok("tamper notified, startup not", len(notes) == 1 and "tab=security" in notes[0]["link"], notes)

    # ---- Root certificates ----
    s, task = command(f"/security/{P}/installed/refresh/", {"certificate_type": "CentralSystemRootCertificate"})
    t.ok("holds no root yet", reply(task) == "NotFound", task)
    s, b = t.post(f"/security/{P}/profile/", {"profile": 2})
    t.ok("profile 2 refused without our root", s == 400 and "root" in str(b), (s, b))
    s, task = command(f"/security/{P}/install-root/", {"certificate_type": "CentralSystemRootCertificate"})
    t.ok("our root installed", reply(task) == "Accepted", task)
    s, task = command(f"/security/{P}/installed/refresh/", {"certificate_type": "CentralSystemRootCertificate"})
    installed = security(P)["installed"]
    t.ok("charger reports our root", [i["ours"] for i in installed] == ["Our CPO root"], (task, installed))
    s, b = t.post(f"/security/{P}/profile/", {"profile": 1})
    t.ok("never a lower or equal profile", s == 400, (s, b))
    s, b = t.post(f"/security/{P}/profile/", {"profile": 3})
    t.ok("profile 3 refused without a certificate", s == 400 and "certificate" in str(b), (s, b))

    # ---- Charge point certificate (A02) ----
    s, task = command(f"/security/{P}/renew/", {"kind": "ChargePointCertificate"})
    t.ok("renewal triggered", reply(task) == "Accepted", task)
    issued = lambda p: security(p)["issued"]
    t.ok("certificate signed and accepted", t.wait(lambda: issued(P) and issued(P)[0]["status"] == "Accepted"), issued(P))
    cert = issued(P)[0]
    t.ok("CN is its serial number, O the CPO name", (cert["common_name"], cert["organization"]) == ("20430034", cpo), cert)
    t.ok("simulator took it", "New ChargePointCertificate" in sim.log())

    sim2 = t.simulator(Q, KEY2, "--cpo-name", "Somebody Else", label="other")
    online(Q)
    t.wait(lambda: security(Q)["configured_cpo_name"])
    s, b = t.post(f"/security/{Q}/renew/", {"kind": "ChargePointCertificate"})
    t.ok("renewal asks to set CpoName first", s == 400 and "CpoName" in str(b), (s, b))
    sim2.say("sign")
    t.ok("request with another O refused", t.wait(lambda: "CertificateRequestRefused" in events(Q)), events(Q))
    t.ok("nothing issued for it", issued(Q) == [], issued(Q))
    t.ok("simulator told Rejected", t.wait(lambda: "SignCertificate: Rejected" in sim2.log(), 5))
    s, task = command(f"/security/{Q}/cpo-name/")
    t.ok("CpoName set", reply(task) == "Accepted" and security(Q)["configured_cpo_name"] == cpo, (task, security(Q)))
    s, task = command(f"/security/{Q}/renew/", {"kind": "ChargePointCertificate"})
    t.ok("then signed", t.wait(lambda: issued(Q)), (s, task))
    # It doesn't hold our root, so it can't check the chain (A02.FR.08)
    t.ok("charger without our root rejects it", t.wait(lambda: issued(Q)[0]["status"] == "Rejected"), issued(Q))
    t.ok("and reports it", t.wait(lambda: "InvalidChargePointCertificate" in events(Q)), events(Q))

    # ---- Profile 2: TLS with password (A05) ----
    s, task = command(f"/security/{P}/profile/", {"profile": 2})
    t.ok("profile 2 accepted by the charger", reply(task) == "Accepted", (s, task))
    t.ok("reconnected over TLS", t.wait(lambda: t.charger(P)["security_profile"] == 2 and t.charger(P)["is_connected"], 40), t.charger(P))
    t.ok("change recorded", "ReconfigurationOfSecurityParameters" in events(P), events(P))
    t.ok("plain connection now refused (A05.FR.09)", t.handshake(P, KEY)[0] == 403)
    t.ok("TLS without password refused", tls_handshake(P)[0] == 401)
    accepted = sim.log().count("Accepted by the central system")
    t.ok("TLS with password connects", tls_handshake(P, t.basic(P, KEY))[0] == 101)
    # That connection replaced the simulator's: wait until it is back
    t.wait(lambda: sim.log().count("Accepted by the central system") > accepted, 30)
    online(P)

    # ---- Profile 3: TLS with a client certificate ----
    s, task = command(f"/security/{P}/profile/", {"profile": 3})
    t.ok("profile 3 accepted by the charger", reply(task) == "Accepted", (s, task))
    t.ok("reconnected with its certificate", t.wait(lambda: t.charger(P)["security_profile"] == 3 and t.charger(P)["is_connected"], 40), t.charger(P))
    t.ok("TLS with only a password refused", tls_handshake(P, t.basic(P, KEY))[0] == 403)
    t.ok("works on profile 3", (t.action(P, "TriggerMessage", {"requestedMessage": "Heartbeat"}) or {}).get("ocpp_status") == "Accepted")

    # ---- Logs (N01) ----
    log_status = lambda p: security(p)["log_status"]
    s, task = command(f"/security/{P}/log/", {"log_type": "SecurityLog", "remote_location": "ftp://logs.example.com/"})
    t.ok("GetLog accepted with a file name", reply(task) == "Accepted" and task["response"]["filename"].startswith("security-"), task)
    t.ok("log uploaded", t.wait(lambda: log_status(P) == "Uploaded"), log_status(P))
    command(f"/security/{P}/log/", {"log_type": "DiagnosticsLog", "remote_location": "ftp://logs.example.com/fail-upload"})
    t.ok("failed upload reported", t.wait(lambda: log_status(P) == "UploadFailure"), log_status(P))
    t.ok("failed upload notified", t.wait(lambda: any("#logs" in (n.get("link") or "") for n in t.notifications())))
    task = t.action(P, "ExtendedTriggerMessage", {"requestedMessage": "LogStatusNotification"})
    t.ok("ExtendedTriggerMessage accepted", task and task["ocpp_status"] == "Accepted", task)

    # ---- Signed firmware (L01) ----
    firmware = lambda location, certificate=cert["certificate"]: {
        "location": location, "retrieve_at": "2020-01-01T00:00:00Z",
        "signing_certificate": certificate, "signature": "c2lnbmF0dXJl",
    }
    s, b = t.post(f"/security/{P}/signed-firmware/", firmware("https://fw.example.com/a.bin", "not a certificate"))
    t.ok("unreadable signing certificate refused", s == 400, (s, b))
    s, task = command(f"/security/{P}/signed-firmware/", firmware("https://fw.example.com/a.bin"))
    t.ok("signed firmware accepted", reply(task) == "Accepted", task)
    t.ok("installed", t.wait(lambda: t.charger(P)["firmware_status"] == "Installed", 30), t.charger(P)["firmware_status"])
    t.ok("FirmwareUpdated reported", t.wait(lambda: "FirmwareUpdated" in events(P)), events(P))
    command(f"/security/{P}/signed-firmware/", firmware("https://fw.example.com/bad-signature.bin"))
    t.ok("bad signature reported", t.wait(lambda: t.charger(P)["firmware_status"] == "InvalidSignature", 30), t.charger(P)["firmware_status"])
    t.ok("and its security event", t.wait(lambda: "InvalidFirmwareSignature" in events(P)), events(P))

    # ---- Deleting a certificate ----
    command(f"/security/{Q}/install-root/", {"certificate_type": "CentralSystemRootCertificate"})
    root = t.wait(lambda: security(Q)["installed"])
    s, task = command(f"/security/{Q}/installed/{root[0]['id']}/delete/")
    t.ok("root deleted", reply(task) == "Accepted" and security(Q)["installed"] == [], (task, security(Q)["installed"]))
    s, task = command(f"/security/{Q}/installed/refresh/", {"certificate_type": "CentralSystemRootCertificate"})
    t.ok("charger agrees", reply(task) == "NotFound", task)

    # ---- Revoked certificate ----
    s, b = t.post(f"/security/{P}/issued/{cert['id']}/revoke/")
    t.ok("certificate revoked", s == 200 and b["revoked_at"], (s, b))
    sim.say("drop")
    t.ok("revoked certificate refused", t.wait(lambda: "InvalidChargePointCertificate" in events(P), 20), events(P))
    time.sleep(2)
    t.ok("charger stays out", not t.charger(P)["is_connected"], t.charger(P))


def reply(task):
    """The status in a charger's reply, or what went wrong."""
    if not isinstance(task, dict) or not isinstance(task.get("response"), dict):
        return task
    return task["response"].get("status")


def tls_handshake(point_id, headers=None):
    """HTTP status of a TLS connection attempt (the proxy's certificate isn't checked here)."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE

    async def attempt():
        try:
            async with websockets.connect(f"{TLS_URL}/{point_id}", subprotocols=["ocpp1.6"],
                                          additional_headers=headers, ssl=context, open_timeout=10):
                return (101,)
        except websockets.InvalidStatus as e:
            return (e.response.status_code,)
    return asyncio.run(attempt())
