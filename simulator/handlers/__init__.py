"""
Replies to the operations of the central system, one class per OCPP feature profile.

`Link` inherits them all. `@on` returns the reply, `@after` runs once it has been sent.
"""

from .core import CoreHandlers
from .firmware import FirmwareHandlers
from .iso15118 import Iso15118Handlers
from .local_list import LocalListHandlers
from .remote_trigger import RemoteTriggerHandlers
from .reservation import ReservationHandlers
from .security import SecurityHandlers
from .smart_charging import SmartChargingHandlers

__all__ = [
    "CoreHandlers",
    "FirmwareHandlers",
    "Iso15118Handlers",
    "LocalListHandlers",
    "RemoteTriggerHandlers",
    "ReservationHandlers",
    "SecurityHandlers",
    "SmartChargingHandlers",
]
