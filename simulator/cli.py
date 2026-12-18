"""Command line options and startup."""

import argparse
import asyncio
import logging
import re

from .charger import Charger
from .connection import connection_loop
from .console import console


def auth_key(value):
    if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}){8,20}", value):
        raise argparse.ArgumentTypeError("16 to 40 hexadecimal characters")
    return value


def parse_options():
    parser = argparse.ArgumentParser(description="OCPP 1.6-J charge point simulator")
    parser.add_argument("--id", default="CP-000001", help="charge point id")
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/ocpp")
    parser.add_argument(
        "--password",
        type=auth_key,
        help="AuthorizationKey, 40 hexadecimal characters, for HTTP Basic authentication",
    )
    parser.add_argument(
        "--profile",
        type=int,
        choices=(0, 1, 2, 3),
        help="security profile to start with; default 1 with --password, else 0",
    )
    parser.add_argument(
        "--tls-url",
        default="wss://127.0.0.1:8443/ws/ocpp",
        help="where to connect with security profiles 2 and 3",
    )
    parser.add_argument(
        "--serial", default="20430034", help="serial number, the CN of its certificates"
    )
    parser.add_argument(
        "--cpo-name", default="", help="CpoName, the O of its certificate requests"
    )
    parser.add_argument("--connectors", type=int, default=2)
    parser.add_argument(
        "--meter-interval", type=int, default=10, help="seconds between meter values"
    )
    parser.add_argument(
        "--finishing-time",
        type=float,
        default=120,
        help="seconds until the car is unplugged after a transaction",
    )
    parser.add_argument(
        "--suspend-chance",
        type=float,
        default=0.05,
        help="chance per meter interval that charging pauses",
    )
    parser.add_argument(
        "--speed", type=float, default=1, help="multiplier for delivered energy"
    )
    parser.add_argument(
        "--battery", type=float, default=60, help="battery size of the cars in kWh"
    )
    parser.add_argument(
        "--retry", type=float, default=5, help="seconds between connection attempts"
    )
    parser.add_argument(
        "--boot-once",
        action="store_true",
        help="boot only once: after a reconnect, carry on as accepted (as EVerest does)",
    )
    options = parser.parse_args()
    if options.profile is None:
        options.profile = 1 if options.password else 0
    return options


async def main(options):
    charger = Charger(options)
    charger.spawn(charger.heartbeat_loop())
    charger.spawn(connection_loop(charger))
    await console(charger)


def run():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    try:
        asyncio.run(main(parse_options()))
    except KeyboardInterrupt:
        pass
