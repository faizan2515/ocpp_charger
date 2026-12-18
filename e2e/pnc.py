"""
ISO 15118 Plug & Charge over OCPP 1.6 DataTransfer (OCA application note): roots
and certificates of the charger, Authorize with a contract certificate, OCSP.
There is no car: the simulator sends what a charger would on its behalf.

Contract certificates come from the backend's test PKI, through
`docker exec <container> python manage.py issue_contract_certificate`.
"""

import base64
import hashlib
import json
import subprocess

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509 import ocsp

VENDOR = "org.openchargealliance.iso15118pnc"
CONTAINER = "django_server"


def run(t):
    t.register("a")
    R, KEY = t.new_charger("Plug and charge")
    get, command = t.get, t.command
    security = lambda: get(f"/security/{R}/")
    cpo = security()["cpo_name"]
    sim = t.simulator(R, KEY, "--cpo-name", cpo, label="pnc")
    t.ok("online", t.wait(lambda: (lambda c: c["is_connected"] and c["registration_status"] == "Accepted")(t.charger(R)), 40))
    t.ok("Plug & Charge enabled in its configuration", t.wait(lambda: security()["iso15118_enabled"] == "true"), security())

    # ---- Roots (application note 6.5) ----
    for certificate_type in ("V2GRootCertificate", "MORootCertificate"):
        s, task = command(f"/security/{R}/install-root/", {"certificate_type": certificate_type})
        t.ok(f"{certificate_type} installed", pnc_status(task) == "Accepted", (s, task))
    s, task = command(f"/security/{R}/installed/refresh/", {"certificate_type": "ISO15118"})
    ours = sorted(i["ours"] for i in security()["installed"] if i["iso15118"])
    t.ok("charger reports both roots", ours == ["Our V2G root", "Our mobility operator root"], (task, security()["installed"]))

    # ---- Its ISO 15118 certificate (6.1, 6.2) ----
    s, task = command(f"/security/{R}/renew/", {"kind": "V2GCertificate"})
    t.ok("V2G certificate requested", pnc_status(task) == "Accepted", (s, task))
    v2g = lambda: [i for i in security()["issued"] if i["kind"] == "V2GCertificate"]
    t.ok("signed by our CPO sub-CA and accepted", t.wait(lambda: v2g() and v2g()[0]["status"] == "Accepted"), v2g())
    t.ok("simulator took it", "New V2GCertificate" in sim.log())
    command(f"/security/{R}/installed/refresh/", {"certificate_type": "ISO15118"})
    chain = [i for i in security()["installed"] if i["certificate_type"] == "V2GCertificateChain"]
    t.ok("its chain reported, with the sub-CA", len(chain) == 2, chain)

    # ---- Authorize (6.3) ----
    emaid = f"DE-AMP-C{R[-6:]}-1"
    t.post("/id-tags/", {"tag_number": emaid})
    contract = issue_contract(emaid)
    if not t.ok("test contract certificate issued", contract, "docker exec failed"):
        return
    reply = pnc_request(sim, "Authorize", {"idToken": {"idToken": emaid}, "certificate": contract["certificate"]})
    t.ok("contract certificate accepted", reply and reply["certificateStatus"] == "Accepted" and reply["idTokenInfo"]["status"] == "Accepted", reply)
    reply = pnc_request(sim, "Authorize", {"idToken": {"idToken": "DE-AMP-NOBODY-1"}, "certificate": contract["certificate"]})
    t.ok("certificate of another eMAID refused", reply and reply["idTokenInfo"]["status"] == "Invalid", reply)
    data = hash_data(contract)
    reply = pnc_request(sim, "Authorize", {"idToken": {"idToken": emaid}, "iso15118CertificateHashData": [data]})
    t.ok("hash data checked with our OCSP", reply and reply["certificateStatus"] == "Accepted", reply)

    # ---- GetCertificateStatus (6.6) ----
    reply = pnc_request(sim, "GetCertificateStatus", {"ocspRequestData": data})
    status = reply and ocsp.load_der_ocsp_response(base64.b64decode(reply["ocspResult"])).certificate_status
    t.ok("OCSP response says good", status == ocsp.OCSPCertStatus.GOOD, reply)

    # ---- What needs a PKI operator, and errors ----
    reply = pnc_request(sim, "Get15118EVCertificate", {"iso15118SchemaVersion": "urn:iso:15118:2:2013:MsgDef", "action": "Install", "exiRequest": "AA=="})
    t.ok("no contract certificate service: Failed", reply and reply["status"] == "Failed", reply)
    t.ok("unknown message", pnc_request(sim, "Nope", {}, raw=True) == "UnknownMessageId")
    s, b = t.post("/tasks/action/", {"point_id": R, "action": "DataTransfer", "payload": {"vendorId": VENDOR, "messageId": "Nope", "data": "{}"}})
    t.ok("unknown command refused before sending", s == 400, (s, b))

    # ---- DeleteCertificate (6.4) ----
    root = next(i for i in security()["installed"] if i["certificate_type"] == "MORootCertificate")
    s, task = command(f"/security/{R}/installed/{root['id']}/delete/")
    t.ok("MO root deleted", pnc_status(task) == "Accepted", (s, task))
    t.ok("record gone", all(i["id"] != root["id"] for i in security()["installed"]))


def pnc_status(task):
    """The status inside the reply data of a Plug & Charge DataTransfer."""
    try:
        return json.loads(task["response"]["data"])["status"]
    except (KeyError, TypeError, ValueError):
        return task


def pnc_request(sim, message_id, data, raw=False):
    """Send a Plug & Charge DataTransfer from the simulator; its reply data, or status."""
    marker = "DataTransfer reply: "
    before = sim.log().count(marker)
    sim.say(f"data {VENDOR} {message_id} {json.dumps(data)}")
    from .common import Suite

    if not Suite.wait(lambda: sim.log().count(marker) > before, 10):
        return None
    line = sim.log().split(marker)[before + 1].splitlines()[0]
    status, _, body = line.partition(" ")
    if raw:
        return status
    return json.loads(body) if body else None


def issue_contract(emaid):
    try:
        out = subprocess.run(
            ["docker", "exec", CONTAINER, "python", "manage.py", "issue_contract_certificate", emaid],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout
        return json.loads(out.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def hash_data(contract):
    """OCSPRequestData of the contract certificate, as a charger builds it."""
    cert = x509.load_pem_x509_certificate(contract["certificate"].encode())
    issuer = x509.load_pem_x509_certificate(contract["issuer"].encode())
    key = issuer.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return {
        "hashAlgorithm": "SHA256",
        "issuerNameHash": hashlib.sha256(cert.issuer.public_bytes()).hexdigest(),
        "issuerKeyHash": hashlib.sha256(key).hexdigest(),
        "serialNumber": format(cert.serial_number, "x"),
        "responderURL": "http://ocsp.example.com",
    }
