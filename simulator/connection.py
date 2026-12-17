"""The WebSocket to the central system."""

import asyncio
import logging

import websockets
from ocpp.v16 import ChargePoint

from .handlers import (
    CoreHandlers,
    FirmwareHandlers,
    LocalListHandlers,
    RemoteTriggerHandlers,
    ReservationHandlers,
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


async def connection_loop(charger):
    """Connect, and connect again whenever the connection is lost."""
    options = charger.options
    url = f"{options.url.rstrip('/')}/{options.id}/"
    while True:
        boot = None
        try:
            async with websockets.connect(url, subprotocols=[SUBPROTOCOL]) as ws:
                if ws.subprotocol != SUBPROTOCOL:
                    logger.warning(f"The server did not confirm {SUBPROTOCOL}")
                link = Link(charger, ws)
                boot = charger.spawn(charger.on_connected(link))
                await link.start()
        except websockets.ConnectionClosed:
            logger.info("Connection closed")
        except Exception as e:
            logger.error(f"Connection failed: {e}")
        finally:
            charger.online.clear()
            if boot:
                boot.cancel()
        logger.info(f"Reconnecting in {options.retry}s")
        await asyncio.sleep(options.retry)
