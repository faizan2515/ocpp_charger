"""What the suites share: the API of the central system, simulators, checks."""

import asyncio
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import websockets

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASSWORD = "E2e-pass-123!"


class Suite:
    """One run of a suite: its account, its simulators, its results."""

    def __init__(self, name, options):
        self.name = name
        self.api = options.api.rstrip("/")
        self.ws = options.ws.rstrip("/")
        self.logs = options.logs
        self.fails = []
        self.count = 0
        self.sims = []
        self.chargers = []
        self.token = None

    # ---- Results ----

    def ok(self, name, passed, info=""):
        self.count += 1
        print("ok  " if passed else "FAIL", name, "" if passed else info, flush=True)
        if not passed:
            self.fails.append(name)
        return passed

    @staticmethod
    def wait(check, seconds=20):
        """The first truthy value of check(), or None after the time is up."""
        end = time.time() + seconds
        while time.time() < end:
            value = check()
            if value:
                return value
            time.sleep(0.3)
        return None

    # ---- REST API ----

    def req(self, method, path, data=None, token=None):
        """(HTTP status, JSON body) of a request, with the suite's token by default."""
        token = self.token if token is None else token
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = json.dumps(data).encode() if data is not None else None
        request = urllib.request.Request(self.api + path, method=method, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request) as response:
                raw = response.read()
                return response.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, raw[:300]

    def get(self, path, token=None):
        return self.req("GET", path, None, token)[1]

    def post(self, path, data=None, token=None):
        return self.req("POST", path, {} if data is None else data, token)

    def register(self, label):
        """A new test account; returns its token. The first becomes the suite's."""
        email = f"e2e-{self.name}-{label}-{int(time.time() * 1000)}@example.com"
        status, body = self.req("POST", "/auth/register/", {"email": email, "full_name": "E2E Test", "password": PASSWORD}, "")
        assert status == 201, (status, body)
        if not self.token:
            self.token = body["access"]
        return body["access"]

    def new_charger(self, name="E2E charger", **fields):
        """(point id, password) of a new charger of the suite's account."""
        status, body = self.post("/chargers/", {"name": name, **fields})
        assert status == 201, (status, body)
        self.chargers.append(body["point_id"])
        return body["point_id"], body["auth_key"]

    def charger(self, point_id):
        return self.get(f"/chargers/{point_id}/")

    def connector(self, point_id, number):
        """Status of a connector, or None."""
        connectors = (self.charger(point_id) or {}).get("connectors", [])
        return next((c["status"] for c in connectors if c["connector_id"] == number), None)

    def connector_is(self, point_id, number, status, seconds=20):
        return self.wait(lambda: self.connector(point_id, number) == status, seconds)

    def task(self, task_id, seconds=20):
        """The task once it is no longer Pending, or None."""
        def done():
            task = self.get(f"/tasks/{task_id}/")
            return task if task["status"] != "Pending" else None
        return self.wait(done, seconds)

    def command(self, path, data=None, seconds=20):
        """POST a command and wait for its reply: (HTTP status, task or body)."""
        status, body = self.post(path, data)
        if status not in (200, 201) or not body.get("task_id"):
            return status, body
        return status, self.task(body["task_id"], seconds)

    def action(self, point_id, action, payload=None, seconds=20):
        """Any OCPP command through /tasks/action/: the finished task, or None."""
        status, task = self.command("/tasks/action/", {"point_id": point_id, "action": action, "payload": payload or {}}, seconds)
        return task if status in (200, 201) else None

    def activities(self, point_id, size=100):
        return self.get(f"/chargers/{point_id}/activities/?page_size={size}")["results"]

    def notifications(self):
        body = self.get("/notifications/?page_size=100")
        return body["results"] if isinstance(body, dict) else body

    # ---- Simulators ----

    def simulator(self, point_id, password=None, *options, label=None):
        """Start charger.py for a charger, with more of its options; it runs until the suite ends."""
        label = label or point_id
        path = os.path.join(self.logs, f"{self.name}-{label}.log")
        log = open(path, "w")
        args = [sys.executable, "-u", os.path.join(ROOT, "charger.py"), "--id", point_id,
                "--url", self.ws, "--retry", "1", "--suspend-chance", "0", *options]
        if password:
            args += ["--password", password]
        process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=log, stderr=log, text=True)
        sim = Simulator(process, path)
        self.sims.append(sim)
        return sim

    # ---- WebSocket ----

    def basic(self, point_id, password):
        """HTTP Basic auth header; password as bytes, or as hex text to send raw bytes."""
        if isinstance(password, str):
            password = bytes.fromhex(password)
        return {"Authorization": "Basic " + base64.b64encode(point_id.encode() + b":" + password).decode()}

    def connect(self, point_id, password=None, subprotocols=("ocpp1.6",)):
        """A raw WebSocket, for messages no real charger would send."""
        headers = self.basic(point_id, password) if password else None
        return websockets.connect(f"{self.ws}/{point_id}/", subprotocols=list(subprotocols) or None,
                                  additional_headers=headers, open_timeout=10)

    def handshake(self, point_id, password=None, subprotocols=("ocpp1.6",)):
        """(HTTP status, agreed subprotocol, close code) of a connection attempt."""
        async def attempt():
            try:
                async with self.connect(point_id, password, subprotocols) as ws:
                    try:
                        await asyncio.wait_for(ws.recv(), 3)
                    except websockets.ConnectionClosed as e:
                        return 101, ws.subprotocol, e.rcvd.code if e.rcvd else None
                    except asyncio.TimeoutError:
                        return 101, ws.subprotocol, None
                    return 101, ws.subprotocol, None
            except websockets.InvalidStatus as e:
                return e.response.status_code, None, None
        return asyncio.run(attempt())

    # ---- End ----

    def cleanup(self):
        for sim in self.sims:
            sim.quit()
        time.sleep(1.5)
        for sim in self.sims:
            sim.kill()
        for point_id in self.chargers:
            self.req("DELETE", f"/chargers/{point_id}/")


class Simulator:
    """A running charger.py: type console commands, read its output."""

    def __init__(self, process, path):
        self.process = process
        self.path = path

    def say(self, line):
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def log(self):
        with open(self.path) as f:
            return f.read()

    def answer(self, action, reply):
        """Make the next reply to an action different (console command `answer`)."""
        before = self.log().count(f"Next {action}: ")
        self.say(f"answer {action} {reply}")
        assert Suite.wait(lambda: self.log().count(f"Next {action}: ") > before, 5), "answer not taken"

    def quit(self):
        if self.process.poll() is not None:
            return
        try:
            self.say("quit")
        except (OSError, ValueError):
            pass

    def kill(self):
        self.process.kill()
        self.process.wait()
        try:
            self.process.stdin.close()
        except (OSError, ValueError):
            pass  # nothing left to flush into a process that is gone
