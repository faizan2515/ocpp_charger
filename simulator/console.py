"""Console commands that act as the driver standing at the charger."""

import asyncio
import json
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
  answer <action> <reply>  reply differently to the next request of an action:
                           answer Reset Rejected       {"status": "Rejected"}
                           answer Reset error NotImplemented   a CALLERROR
                           answer Reset silent         no reply at all
                           answer Reset json {"status": "Nope"}   any payload
  security <type> [info]   send a SecurityEventNotification, e.g.
                           security TamperDetectionActivated Cover opened
  sign                     ask for a new charge point certificate (SignCertificate)
  sign-v2g                 ask for a new ISO 15118 certificate (Plug & Charge)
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
        elif name == "security":
            charger.spawn(charger.security_event(args[0], " ".join(args[1:]) or None))
        elif name == "sign":
            charger.spawn(charger.sign_certificate())
        elif name == "sign-v2g":
            charger.spawn(charger.sign_v2g_certificate())
        elif name == "status":
            security = charger.security
            print(
                f"security profile {security.profile}, certificate "
                f"{'yes' if security.cp_chain else 'no'}, roots {len(security.roots)}",
                flush=True,
            )
            for c in charger.connectors.values():
                print(
                    f"{c.id}: {c.status} meter={c.meter}Wh tx={c.transaction_id}",
                    flush=True,
                )
        elif name == "swipe":
            connector = charger.connectors[int(args[0])]
            charger.spawn(charger.swipe(connector, args[1]))
        elif name == "answer":
            print(f"Next {args[0]}: {set_answer(charger, args[0], args[1:])}", flush=True)
        elif name == "data":
            charger.spawn(data_transfer(charger, args[0], *args[1:2], " ".join(args[2:])))
        elif name in ("unplug", "fault", "clear"):
            connector = charger.connectors[int(args[0])]
            charger.spawn(getattr(charger, name)(connector))
        elif name:
            print(HELP, flush=True)
    except (IndexError, KeyError, ValueError):  # json errors are ValueErrors
        print(HELP, flush=True)
    return True


def set_answer(charger, action, words):
    kind = words[0]
    if kind == "silent":
        answer = ("silent", None)
    elif kind == "error":
        answer = ("error", words[1])
    elif kind == "json":
        answer = ("result", json.loads(" ".join(words[1:])))
    else:
        answer = ("result", {"status": kind})
    charger.answers[action] = answer
    return " ".join(words)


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
