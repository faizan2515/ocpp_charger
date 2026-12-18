"""The WebSocket to the central system."""

import asyncio
import base64
import json
import logging
import time

import websockets
from ocpp.v16 import ChargePoint
from ocpp.v16.enums import RegistrationStatus

from .handlers import (
    CoreHandlers,
    FirmwareHandlers,
    Iso15118Handlers,
    LocalListHandlers,
    RemoteTriggerHandlers,
    ReservationHandlers,
    SecurityHandlers,
    SmartChargingHandlers,
)

logger = logging.getLogger(__name__)

SUBPROTOCOL = "ocpp1.6"


class Link(
    CoreHandlers,
    FirmwareHandlers,
    LocalListHandlers,
    ReservationHandlers,
    SmartChargingHandlers,
    RemoteTriggerHandlers,
    SecurityHandlers,
    Iso15118Handlers,
    ChargePoint,
):
    """One WebSocket connection: answers the central system's requests."""

    def __init__(self, charger, websocket):
        super().__init__(charger.options.id, websocket)
        self.charger = charger

    @property
    def closed(self):
        return self._connection.close_code is not None

    async def disconnect(self):
        await self._connection.close()

    async def call(self, payload, *args, **kwargs):
        stats = self.charger.stats
        if not stats:
            return await super().call(payload, *args, **kwargs)
        action = type(payload).__name__.removesuffix("Payload")
        started = time.monotonic()
        try:
            response = await super().call(payload, *args, **kwargs)
        except asyncio.TimeoutError:
            stats.timeout(action)
            raise
        except websockets.ConnectionClosed:
            raise
        except Exception:
            stats.error(action)
            raise
        if response is None:  # a CALLERROR
            stats.error(action)
        else:
            stats.reply(action, time.monotonic() - started)
        return response

    async def route_message(self, raw_msg):
        try:
            message = json.loads(raw_msg)
        except ValueError:
            message = None
        if (
            isinstance(message, list)
            and len(message) > 3
            and message[0] == 2
            and message[2] in self.charger.answers
        ):
            await self._answer(message[1], self.charger.answers.pop(message[2]))
            return
        if isinstance(message, list) and len(message) > 2:
            payload = message[2]
            if message[0] == 3 and isinstance(payload, dict) and "currentTime" in payload:
                # A BootNotification reply. Its status applies to the very next
                # message, which can come before on_connected() sees the reply.
                self.charger.registration = payload.get("status")
            elif (
                message[0] == 2
                and self.charger.registration == RegistrationStatus.rejected
            ):
                # While rejected, a charger does not answer the central system
                logger.info("Rejected: request of the central system ignored")
                return
        await super().route_message(raw_msg)

    async def _answer(self, unique_id, answer):
        """A reply set with the console command `answer`, instead of the handler's."""
        kind, value = answer
        if kind == "silent":
            logger.info("Not answering, as asked")
            return
        if kind == "error":
            reply = [4, unique_id, value, "Simulated error", {}]
        else:
            reply = [3, unique_id, value]
        await self._send(json.dumps(reply))


def auth_headers(charger):
    """HTTP Basic authentication: the raw 20 bytes of the key (OCPP-J 6.2.2)."""
    if not charger.auth_key:
        return None
    credentials = charger.options.id.encode() + b":" + bytes.fromhex(charger.auth_key)
    return {"Authorization": "Basic " + base64.b64encode(credentials).decode()}


# Failed attempts with a new security profile before going back to the old one
PROFILE_ATTEMPTS = 3


async def connection_loop(charger):
    """
    Connect, and connect again whenever the connection is lost. The security
    profile decides how: 0 plain, 1 with a password, 2 over TLS with a
    password, 3 over TLS with a client certificate (whitepaper 2).
    """
    options = charger.options
    security = charger.security
    failures = 0
    while True:
        boot = None
        profile = security.profile
        try:
            async with websockets.connect(
                security.url(profile) + "/",
                subprotocols=[SUBPROTOCOL],
                additional_headers=auth_headers(charger) if profile in (1, 2) else None,
                ssl=security.ssl_context(profile),
            ) as ws:
                failures = 0
                if ws.subprotocol != SUBPROTOCOL:
                    logger.warning(f"The server did not confirm {SUBPROTOCOL}")
                link = Link(charger, ws)
                boot = charger.spawn(charger.on_connected(link))
                await link.start()
        except websockets.ConnectionClosed:
            logger.info("Connection closed")
        except Exception as e:
            logger.error(f"Connection failed: {e}")
            if charger.stats:
                charger.stats.connection_failed(e)
            failures += 1
            if security.fallback is not None and failures >= PROFILE_ATTEMPTS:
                # A05.FR.07: the new profile doesn't work, back to the old one
                logger.warning(f"Security profile {profile} failed, back to {security.fallback}")
                security.profile, security.fallback = security.fallback, None
                failures = 0
        finally:
            charger.online.clear()
            if boot:
                boot.cancel()
        logger.info(f"Reconnecting in {options.retry}s")
        await asyncio.sleep(options.retry)
