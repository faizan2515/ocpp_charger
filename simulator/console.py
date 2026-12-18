"""Console commands that act as the driver standing at the charger."""

import asyncio
import sys
import threading

from ocpp.v16 import call

HELP = """
  swipe <connector> <tag>  present a card (starts, or stops a running transaction)
  unplug <connector>       drive away after a transaction has finished
  fault <connector>        simulate a ground fault
  clear <connector>        repair the fault
  data <vendor> [message] [data...]
                           send a DataTransfer to the central system, e.g.
                           data com.amplytic Echo hello
  drop                     lose the connection (transactions keep running)
  status                   show the connectors
  quit
"""


async def run_command(charger, line):
    """Execute one console line. Returns False to quit."""
    name, *args = line.split() or [""]
    try:
        if name == "quit":
            return False
        if name == "drop":
            if charger.link:
                await charger.link.disconnect()
        elif name == "status":
            for c in charger.connectors.values():
                print(
                    f"{c.id}: {c.status} meter={c.meter}Wh tx={c.transaction_id}",
                    flush=True,
                )
        elif name == "swipe":
            connector = charger.connectors[int(args[0])]
            charger.spawn(charger.swipe(connector, args[1]))
        elif name == "data":
            charger.spawn(data_transfer(charger, args[0], *args[1:2], " ".join(args[2:])))
        elif name in ("unplug", "fault", "clear"):
            connector = charger.connectors[int(args[0])]
            charger.spawn(getattr(charger, name)(connector))
        elif name:
            print(HELP, flush=True)
    except (IndexError, KeyError, ValueError):
        print(HELP, flush=True)
    return True


async def data_transfer(charger, vendor_id, message_id=None, data=""):
    reply = await charger.request(
        call.DataTransfer(vendor_id=vendor_id, message_id=message_id, data=data or None)
    )
    print(f"DataTransfer reply: {reply.status} {reply.data or ''}".rstrip(), flush=True)


async def console(charger):
    """Read commands without blocking the event loop (works on Windows too)."""
    loop = asyncio.get_running_loop()
    lines = asyncio.Queue()

    def read():
        for line in sys.stdin:
            loop.call_soon_threadsafe(lines.put_nowait, line)

    threading.Thread(target=read, daemon=True).start()
    while await run_command(charger, await lines.get()):
        pass
