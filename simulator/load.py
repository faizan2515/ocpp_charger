"""
Load mode: many chargers in one process, to measure a central system.

    setup     create chargers and ID tags through the dashboard API, saved to a file
    run       connect them all, charge, and report the server's reply times
    teardown  delete what setup created

Every simulated charger is a full `Charger`: it boots, answers every request of
the central system, sends heartbeats, and its connectors start and stop sessions.
"""

import argparse
import asyncio
import json
import logging
import math
import random
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from ocpp.v16.enums import ChargePointStatus, Reason

from .charger import Charger
from .connection import connection_loop

logger = logging.getLogger("load")


# ---- Dashboard API, for setup and teardown ----


class Api:
    def __init__(self, base, email, password):
        self.base = base.rstrip("/")
        self.email, self.password = email, password
        self.token = None

    def call(self, method, path, data=None, retry=True, missing_ok=False):
        request = urllib.request.Request(
            self.base + path,
            method=method,
            data=None if data is None else json.dumps(data).encode(),
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {self.token}"} if self.token else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = response.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            if e.code == 404 and missing_ok:
                return None
            if e.code == 401 and retry and self.token:
                self.login()  # the token expired during a long setup
                return self.call(method, path, data, retry=False, missing_ok=missing_ok)
            raise RuntimeError(f"{method} {path}: HTTP {e.code} {e.read()[:300]!r}")

    def login(self):
        self.token = None
        body = {"email": self.email, "password": self.password}
        self.token = self.call("POST", "/auth/login/", body)["access"]

    def register(self):
        body = {"email": self.email, "full_name": "Load test", "password": self.password}
        self.token = self.call("POST", "/auth/register/", body)["access"]


def setup(options):
    if options.email:
        api = Api(options.api, options.email, options.password)
        api.login()
    else:
        # A tenant of its own keeps the test data apart from real chargers
        stamp = int(time.time())
        api = Api(options.api, f"load-{stamp}@example.com", f"Load-{stamp}-pass!")
        api.register()
        print(f"Registered {api.email}")

    def create(n):
        name = f"Load {n:05d}"
        charger = api.call("POST", "/chargers/", {"name": name, "interval": options.interval})
        tags = []
        for connector in range(1, options.connectors + 1):
            # One tag per connector: a tag charging elsewhere gets ConcurrentTx
            tag = api.call(
                "POST", "/id-tags/", {"tag_number": f"L-{charger['point_id']}-{connector}"}
            )
            tags.append({"id": tag["id"], "tag": tag["tag_number"]})
        return {"id": charger["point_id"], "key": charger.get("auth_key"), "tags": tags}

    started = time.monotonic()
    chargers = []
    with ThreadPoolExecutor(options.workers) as pool:
        for i, charger in enumerate(pool.map(create, range(1, options.count + 1)), 1):
            chargers.append(charger)
            if i % 100 == 0 or i == options.count:
                print(f"  {i}/{options.count} chargers", flush=True)

    data = {
        "api": options.api,
        "email": api.email,
        "password": api.password,
        "connectors": options.connectors,
        "chargers": chargers,
    }
    with open(options.file, "w") as f:
        json.dump(data, f, indent=1)
    print(f"Created {len(chargers)} chargers in {time.monotonic() - started:.0f}s: {options.file}")


def teardown(options):
    with open(options.file) as f:
        data = json.load(f)
    api = Api(options.api or data["api"], data["email"], data["password"])
    api.login()

    def delete(charger):
        # Gone already, e.g. after an interrupted teardown: fine
        api.call("DELETE", f"/chargers/{charger['id']}/", missing_ok=True)
        for tag in charger["tags"]:
            api.call("DELETE", f"/id-tags/{tag['id']}/", missing_ok=True)

    with ThreadPoolExecutor(options.workers) as pool:
        for i, _ in enumerate(pool.map(delete, data["chargers"]), 1):
            if i % 100 == 0 or i == len(data["chargers"]):
                print(f"  {i}/{len(data['chargers'])} deleted", flush=True)
    print(f"The account {data['email']} is left, without chargers.")


# ---- Measuring ----


def percentile(values, share):
    if not values:
        return 0
    values = sorted(values)
    return values[min(len(values) - 1, math.ceil(share * len(values)) - 1)]


class Stats:
    """What the simulated chargers saw of the server."""

    def __init__(self):
        self.latencies = {}  # action: seconds, for the whole run
        self.window = []  # seconds, since the last report
        self.timeouts = {}
        self.errors = {}  # CALLERROR or other failure of a call, by action
        self.connection_failures = {}  # reason: count
        self.lag = []  # seconds the event loop of this process was late

    def reply(self, action, seconds):
        self.latencies.setdefault(action, []).append(seconds)
        self.window.append(seconds)

    def timeout(self, action):
        self.timeouts[action] = self.timeouts.get(action, 0) + 1

    def error(self, action):
        self.errors[action] = self.errors.get(action, 0) + 1

    def connection_failed(self, error):
        reason = str(error).split(":")[-1].strip()[:60] or type(error).__name__
        self.connection_failures[reason] = self.connection_failures.get(reason, 0) + 1


async def measure_lag(stats):
    """A late wake-up means this process, not the server, is the bottleneck."""
    while True:
        started = time.monotonic()
        await asyncio.sleep(0.5)
        stats.lag.append(time.monotonic() - started - 0.5)


def ms(seconds):
    return f"{seconds * 1000:.0f}ms" if seconds < 10 else f"{seconds:.0f}s"


async def report(stats, chargers, every, started):
    previous_failures = 0
    while True:
        await asyncio.sleep(every)
        window, stats.window = stats.window, []
        lag, stats.lag = stats.lag, []
        online = sum(c.online.is_set() for c in chargers)
        charging = sum(
            1
            for c in chargers
            for connector in c.connectors.values()
            if connector.transaction_id
        )
        failures = sum(stats.connection_failures.values())
        print(
            f"{time.monotonic() - started:6.0f}s  online {online}/{len(chargers)}"
            f"  charging {charging}  {len(window) / every:6.1f} msg/s"
            f"  p50 {ms(percentile(window, .5))}  p95 {ms(percentile(window, .95))}"
            f"  p99 {ms(percentile(window, .99))}  max {ms(max(window, default=0))}"
            f"  timeouts {sum(stats.timeouts.values())}"
            f"  connect errors +{failures - previous_failures}"
            f"  client lag {ms(max(lag, default=0))}",
            flush=True,
        )
        previous_failures = failures


def summary(stats, seconds):
    print(f"\nReplies of the server over {seconds:.0f}s, as the chargers saw them:")
    print(f"  {'action':<20}{'count':>8}{'p50':>9}{'p95':>9}{'p99':>9}{'max':>9}{'timeouts':>10}{'errors':>8}")
    actions = sorted(set(stats.latencies) | set(stats.timeouts) | set(stats.errors))
    for action in actions:
        values = stats.latencies.get(action, [])
        print(
            f"  {action:<20}{len(values):>8}"
            + "".join(f"{ms(percentile(values, p)):>9}" for p in (.5, .95, .99))
            + f"{ms(max(values, default=0)):>9}"
            + f"{stats.timeouts.get(action, 0):>10}{stats.errors.get(action, 0):>8}"
        )
    total = sum(len(v) for v in stats.latencies.values())
    print(f"  {total} replies, {total / max(seconds, 1):.1f} per second")
    if stats.connection_failures:
        print("Failed connection attempts:")
        for reason, count in sorted(stats.connection_failures.items(), key=lambda x: -x[1]):
            print(f"  {count:>6}  {reason}")


# ---- Running ----


async def drive(charger, connector, tag, options):
    """
    A connector that charges about `busy` of the time: idle, a session of
    `session` minutes on average, then the car leaves.
    """
    session_mean = options.session * 60
    idle_mean = session_mean * (1 - options.busy) / options.busy if options.busy else None
    if idle_mean is None:
        return
    # Spread the first sessions over the start of the run
    await asyncio.sleep(random.uniform(0, idle_mean + session_mean))
    while True:
        await charger.online.wait()
        if connector.status == ChargePointStatus.available:
            try:
                await charger.start_transaction(connector, tag)
                await asyncio.sleep(random.expovariate(1 / session_mean))
                if connector.transaction_id:
                    await charger.stop_transaction(connector, Reason.local)
            except Exception as e:
                logger.warning(f"{charger.options.id} connector {connector.id}: {e!r}")
        await asyncio.sleep(options.finishing_time + random.expovariate(1 / idle_mean))


def charger_options(entry, options, connectors):
    return SimpleNamespace(
        id=entry["id"],
        url=options.url,
        password=entry["key"],
        profile=1,
        tls_url="",
        serial="20430034",
        cpo_name="",
        connectors=connectors,
        meter_interval=options.meter_interval,
        finishing_time=options.finishing_time,
        suspend_chance=0,
        speed=1,
        battery=60,
        # Spread reconnections, so a server restart isn't met by all at once
        retry=random.uniform(5, 15),
        boot_once=False,
    )


async def run_load(options):
    with open(options.file) as f:
        data = json.load(f)
    entries = data["chargers"]
    if options.part:
        index, parts = (int(x) for x in options.part.split("/"))
        entries = entries[index - 1 :: parts]
    if options.count:
        entries = entries[: options.count]

    stats = Stats()
    started = time.monotonic()
    chargers = []
    tasks = [
        asyncio.create_task(measure_lag(stats)),
        asyncio.create_task(report(stats, chargers, options.report, started)),
    ]
    print(f"Connecting {len(entries)} chargers, {options.ramp} per second")

    for entry in entries:
        charger = Charger(charger_options(entry, options, data["connectors"]))
        charger.stats = stats
        chargers.append(charger)
        charger.spawn(charger.heartbeat_loop())
        charger.spawn(connection_loop(charger))
        for connector, tag in zip(charger.connectors.values(), entry["tags"]):
            charger.spawn(drive(charger, connector, tag["tag"], options))
        await asyncio.sleep(1 / options.ramp)

    try:
        await asyncio.sleep(max(0, options.duration - (time.monotonic() - started)))
    finally:
        for task in tasks:
            task.cancel()
        summary(stats, time.monotonic() - started)
        for charger in chargers:
            for task in list(charger.tasks):
                task.cancel()


def parse_options():
    parser = argparse.ArgumentParser(description="Load test a central system")
    commands = parser.add_subparsers(dest="command", required=True)

    s = commands.add_parser("setup", help="create chargers and ID tags")
    s.add_argument("--api", default="http://127.0.0.1:8000/api/v1")
    s.add_argument("--email", help="an existing account; a new one by default")
    s.add_argument("--password")
    s.add_argument("--count", type=int, default=100)
    s.add_argument("--connectors", type=int, default=2)
    s.add_argument(
        "--interval", type=int, default=300, help="heartbeat interval of the chargers"
    )
    s.add_argument("--workers", type=int, default=16, help="parallel API requests")
    s.add_argument("--file", default="load-chargers.json")

    r = commands.add_parser("run", help="connect the chargers and measure")
    r.add_argument("--file", default="load-chargers.json")
    r.add_argument("--url", default="ws://127.0.0.1:8000/ws/ocpp")
    r.add_argument("--count", type=int, help="only the first N chargers of the file")
    r.add_argument(
        "--part", help="i/n: every n-th charger from the i-th, to share the file "
        "between processes or machines"
    )
    r.add_argument("--ramp", type=float, default=20, help="new connections per second")
    r.add_argument("--duration", type=float, default=300, help="seconds")
    r.add_argument("--busy", type=float, default=0.3, help="share of time charging")
    r.add_argument("--session", type=float, default=30, help="minutes per session")
    r.add_argument("--meter-interval", type=int, default=60, help="seconds")
    r.add_argument("--finishing-time", type=float, default=60, help="seconds")
    r.add_argument("--report", type=float, default=10, help="seconds between lines")

    t = commands.add_parser("teardown", help="delete the chargers and tags of setup")
    t.add_argument("--file", default="load-chargers.json")
    t.add_argument("--api", help="default: the one setup used")
    t.add_argument(
        "--workers", type=int, default=4, help="parallel API requests; deletes are heavy"
    )
    options = parser.parse_args()
    if options.command == "setup" and bool(options.email) != bool(options.password):
        parser.error("--email and --password go together")
    if options.command == "run" and not 0 <= options.busy < 1:
        parser.error("--busy is a share below 1")
    return options


def run():
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    options = parse_options()
    if options.command == "setup":
        setup(options)
    elif options.command == "teardown":
        teardown(options)
    else:
        try:
            asyncio.run(run_load(options))
        except KeyboardInterrupt:
            sys.exit(130)
