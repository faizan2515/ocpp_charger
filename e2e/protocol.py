"""
OCPP-J framing and odd messages from a charger: broken JSON, unknown actions,
payloads that break the schema, repeated message ids, unknown transactions.

A real charger (the simulator) never sends these, so this suite talks over a
raw WebSocket.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

# OCPP-J 1.6, 4.2.3: the error codes of a CALLERROR
ERROR_CODES = {"NotImplemented", "NotSupported", "InternalError", "ProtocolError", "SecurityError", "FormationViolation",
               "PropertyConstraintViolation", "OccurenceConstraintViolation", "TypeConstraintViolation", "GenericError"}


def now(offset=None):
    moment = datetime.now(timezone.utc)
    if offset is not None:
        return moment.astimezone(timezone(timedelta(hours=offset))).isoformat()
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class RawCharger:
    """Sends frames as given; answers the central system's requests by itself."""

    def __init__(self, ws):
        self.ws = ws
        self.replies = {}  # message id: list of replies (CALLRESULT or CALLERROR)
        self.requests = []  # CALLs of the central system
        self.counter = 0
        self.reader = asyncio.create_task(self.read())

    async def read(self):
        async for raw in self.ws:
            message = json.loads(raw)
            if message[0] == 2:
                self.requests.append(message)
                action = message[2]
                if action == "GetConfiguration":
                    payload = {"configurationKey": [{"key": "NumberOfConnectors", "readonly": True, "value": "1"}]}
                elif action == "TriggerMessage":
                    payload = {"status": "Accepted"}
                    if message[3].get("requestedMessage") == "BootNotification":
                        asyncio.get_running_loop().call_later(0.2, lambda: asyncio.ensure_future(self.boot()))
                else:
                    payload = {"status": "Accepted"}
                await self.ws.send(json.dumps([3, message[1], payload]))
            else:
                self.replies.setdefault(message[1], []).append(message)

    async def send_raw(self, frame):
        await self.ws.send(frame if isinstance(frame, str) else json.dumps(frame))

    async def reply(self, message_id, seconds=5):
        """The first reply to a message id, or None."""
        for _ in range(int(seconds * 20)):
            if self.replies.get(message_id):
                return self.replies[message_id][0]
            await asyncio.sleep(0.05)
        return None

    async def call(self, action, payload, message_id=None, seconds=5):
        self.counter += 1
        message_id = message_id or f"raw-{self.counter}"
        await self.send_raw([2, message_id, action, payload])
        return await self.reply(message_id, seconds)

    async def boot(self):
        return await self.call("BootNotification", {"chargePointVendor": "Raw", "chargePointModel": "Frames"})


def run(t):
    t.register("a")
    P, KEY = t.new_charger("Frames")
    t.post("/id-tags/", {"tag_number": "RAW-OK"})
    t.post("/id-tags/", {"tag_number": "RAW-BLOCKED"})
    t.post("/id-tags/", {"tag_number": "RAW-OLD", "expiry_date": "2020-01-01T00:00:00Z"})
    blocked = next(x for x in t.get("/id-tags/")["results"] if x["tag_number"] == "RAW-BLOCKED")
    t.req("PATCH", f"/id-tags/{blocked['id']}/", {"is_active": False})
    asyncio.run(frames(t, P, KEY))


async def frames(t, P, KEY):
    async def ok_reply(name, reply):
        return t.ok(name, bool(reply) and reply[0] == 3, reply)

    def error(name, reply, codes):
        codes = {codes} if isinstance(codes, str) else set(codes)
        t.ok(f"{name}: CALLERROR {'/'.join(sorted(codes))}", bool(reply) and reply[0] == 4 and reply[2] in codes and len(reply) == 5, reply)

    async with t.connect(P, KEY.encode()) as ws:
        cp = RawCharger(ws)

        # ---- Boot: Pending, set up, then Accepted ----
        reply = await cp.boot()
        t.ok("boot Pending", reply and reply[2]["status"] == "Pending", reply)
        accepted = await poll(lambda: any(r[2].get("status") == "Accepted" for rs in cp.replies.values() for r in rs if r[0] == 3 and isinstance(r[2], dict)), 20)
        t.ok("accepted after the configuration was read", accepted, cp.replies)
        t.ok("server's message ids at most 36 characters", cp.requests and all(len(r[1]) <= 36 for r in cp.requests), [r[1] for r in cp.requests])
        await ok_reply("status of connector 1", await cp.call("StatusNotification", {"connectorId": 1, "errorCode": "NoError", "status": "Available"}))

        # ---- Frames that are not OCPP ----
        for name, frame in (("not JSON", "this is not json"), ("JSON, not an array", '{"a": 1}'), ("empty array", "[]"),
                            ("unknown message type", json.dumps([5, "x-5", "Heartbeat", {}])), ("CALL without payload", json.dumps([2, "x-short", "Heartbeat"]))):
            await cp.send_raw(frame)
            await asyncio.sleep(0.5)
            reply = await cp.call("Heartbeat", {})
            t.ok(f"{name}: connection stays usable", bool(reply) and reply[0] == 3 and not ws.close_code, (reply, ws.close_code))
            short = cp.replies.get("x-short", [None])[0]
            if name == "CALL without payload" and short:
                t.ok("CALL without payload: a CALLERROR if answered", short[0] == 4 and short[2] in ERROR_CODES, short)
        await cp.send_raw([3, "nobody-asked", {}])
        await cp.send_raw([4, "nobody-asked-either", "GenericError", "", {}])
        await ok_reply("replies to nothing are ignored", await cp.call("Heartbeat", {}))

        # ---- Actions ----
        error("unknown action", await cp.call("FlyToTheMoon", {}), "NotImplemented")
        error("action of the central system", await cp.call("Reset", {"type": "Soft"}), "NotSupported")

        # ---- Payloads that break the schema ----
        error("required field missing", await cp.call("BootNotification", {"chargePointVendor": "Raw"}), "ProtocolError")
        error("wrong type", await cp.call("StatusNotification", {"connectorId": "one", "errorCode": "NoError", "status": "Available"}), "TypeConstraintViolation")
        error("value not in the list", await cp.call("StatusNotification", {"connectorId": 1, "errorCode": "NoError", "status": "Flying"}),
              "PropertyConstraintViolation")
        error("string too long", await cp.call("Authorize", {"idTag": "X" * 21}), "TypeConstraintViolation")
        error("unknown field", await cp.call("Heartbeat", {"extra": 1}), "FormationViolation")
        error("unknown field in an inner object", await cp.call("MeterValues", {"connectorId": 1, "meterValue": [
            {"timestamp": now(), "sampledValue": [{"value": "1", "colour": "red"}]}]}), "FormationViolation")
        error("payload not an object", await cp.call("Heartbeat", []), "FormationViolation")
        errors = [r for rs in cp.replies.values() for r in rs if r[0] == 4]
        t.ok("only error codes of OCPP-J 1.6", errors and all(r[2] in ERROR_CODES for r in errors), sorted({r[2] for r in errors}))

        # ---- Message ids ----
        first = await cp.call("Heartbeat", {}, message_id="same-id")
        cp.replies.pop("same-id", None)
        second = await cp.call("Heartbeat", {}, message_id="same-id")
        t.ok("repeated message id still answered", bool(first) and bool(second) and second[0] == 3, (first, second))
        ids = [f"burst-{n}" for n in range(5)]
        for message_id in ids:  # without waiting for the replies
            await cp.send_raw([2, message_id, "Heartbeat", {}])
        replies = [await cp.reply(message_id) for message_id in ids]
        t.ok("calls sent at once all answered", all(r and r[0] == 3 for r in replies), replies)

        # ---- ID tags ----
        for tag, status in (("RAW-OK", "Accepted"), ("raw-ok", "Accepted"), ("RAW-BLOCKED", "Blocked"), ("RAW-OLD", "Expired"), ("NOBODY", "Invalid")):
            reply = await cp.call("Authorize", {"idTag": tag})
            t.ok(f"Authorize {tag}: {status}", reply and reply[2]["idTagInfo"]["status"] == status, reply)

        # ---- Transactions the central system doesn't know, or doesn't like ----
        reply = await cp.call("StartTransaction", {"connectorId": 1, "idTag": "NOBODY", "meterStart": 0, "timestamp": now()})
        tx = reply and reply[2].get("transactionId")
        t.ok("unknown tag: Invalid, with a transaction id", reply and reply[2]["idTagInfo"]["status"] == "Invalid" and isinstance(tx, int), reply)
        await ok_reply("its meter values stored", await cp.call("MeterValues", {"connectorId": 1, "transactionId": tx, "meterValue": [
            {"timestamp": now(), "sampledValue": [{"value": "1500", "measurand": "Energy.Active.Import.Register", "unit": "Wh"}]}]}))
        await ok_reply("and its stop answered", await cp.call("StopTransaction", {"transactionId": tx, "meterStop": 1500, "timestamp": now(), "reason": "DeAuthorized"}))
        await ok_reply("stop of an unknown transaction answered", await cp.call("StopTransaction", {"transactionId": 987654321, "meterStop": 10, "timestamp": now(), "reason": "Local"}))
        await ok_reply("meter values of an unknown transaction answered", await cp.call("MeterValues", {"connectorId": 1, "transactionId": 987654321, "meterValue": [
            {"timestamp": now(), "sampledValue": [{"value": "10"}]}]}))
        await ok_reply("meter values without a transaction", await cp.call("MeterValues", {"connectorId": 0, "meterValue": [
            {"timestamp": now(), "sampledValue": [{"value": "230", "measurand": "Voltage", "unit": "V"}]}]}))
        await ok_reply("both spellings of Celsius (errata 2.1)", await cp.call("MeterValues", {"connectorId": 1, "meterValue": [
            {"timestamp": now(), "sampledValue": [{"value": "21", "measurand": "Temperature", "unit": "Celsius"},
                                                  {"value": "21", "measurand": "Temperature", "unit": "Celcius"}]}]}))
        await ok_reply("stop without a reason (errata 2.6)", await cp.call("StopTransaction", {"transactionId": 987654322, "meterStop": 10, "timestamp": now()}))
        await ok_reply("timestamp without an offset (read as UTC)", await cp.call("StatusNotification", {"connectorId": 1, "errorCode": "NoError", "status": "Available",
                                                                                                    "timestamp": now()[:-1]}))
        await ok_reply("status with a time zone offset", await cp.call("StatusNotification", {"connectorId": 1, "errorCode": "NoError", "status": "Available", "timestamp": now(2)}))
        await ok_reply("status of a connector not seen before", await cp.call("StatusNotification", {"connectorId": 3, "errorCode": "NoError", "status": "Available"}))
        await ok_reply("status of the whole charger (connector 0)", await cp.call("StatusNotification", {"connectorId": 0, "errorCode": "NoError", "status": "Available"}))
        await ok_reply("firmware status", await cp.call("FirmwareStatusNotification", {"status": "Idle"}))
        await ok_reply("diagnostics status", await cp.call("DiagnosticsStatusNotification", {"status": "Idle"}))
        await ok_reply("DataTransfer without data", await cp.call("DataTransfer", {"vendorId": "com.amplytic"}))

        reply = await cp.call("Heartbeat", {})
        t.ok("still connected after all of it", reply and reply[0] == 3 and not ws.close_code)
        cp.reader.cancel()

    sessions = [s for s in t.get("/sessions/?page_size=50")["results"] if s["point_id"] == P]
    known = next((s for s in sessions if s["transaction_id"] == tx), None)
    t.ok("session of the unknown tag completed", known and known["status"] == "Completed" and float(known["total_energy"] or 0) == 1.5, known)
    t.ok("connector 3 created", t.connector(P, 3) == "Available", t.charger(P)["connectors"])
    log = t.activities(P, 200)
    refused = next((a for a in log if a["action"] == "FlyToTheMoon"), None)
    t.ok("message log has a refused message with its error", refused and refused["status"] == "Failed" and refused["call_error_payload"], refused)


async def poll(check, seconds):
    for _ in range(int(seconds * 10)):
        if check():
            return True
        await asyncio.sleep(0.1)
    return False
