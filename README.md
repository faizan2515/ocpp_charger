# OCPP 1.6 charger simulator

Behaves like a real EV charger towards a central system (CSMS), over OCPP 1.6-J. It is used to
develop and test Amplytic Cloud. Built on the [ocpp](https://github.com/mobilityhouse/ocpp) library.

It boots, sends heartbeats and connector statuses, checks ID tags, runs transactions with meter
values, and answers all 19 operations a central system can send. It reconnects after a lost
connection, and its transactions go on in the meantime.

## Install

```bash
python -m venv venv
venv\Scripts\python -m pip install -r requirements.txt     # Linux and macOS: venv/bin/python
```

## Run

The charger must exist in the central system first: add it in the dashboard, which shows its ID.

```bash
venv\Scripts\python charger.py --id CP-000001
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--id` | `CP-000001` | charge point ID |
| `--url` | `ws://127.0.0.1:8000/ws/ocpp` | central system, without the ID |
| `--password` | none | the charger's password (`AuthorizationKey`, 40 hex characters), shown by the dashboard |
| `--profile` | 1 with a password, else 0 | security profile it starts with (0–3) |
| `--tls-url` | `wss://127.0.0.1:8443/ws/ocpp` | central system for profiles 2 and 3 (the TLS proxy) |
| `--serial` | `20430034` | serial number, the CN of its certificates |
| `--cpo-name` | empty | `CpoName`, the O of its certificate requests |
| `--connectors` | `2` | number of connectors |
| `--meter-interval` | `10` | seconds between meter values |
| `--speed` | `1` | multiplies the delivered energy, to fill a battery sooner |
| `--battery` | `60` | battery size of the cars in kWh |
| `--suspend-chance` | `0.05` | chance per meter interval that charging pauses; `0` for repeatable tests |
| `--finishing-time` | `120` | seconds until the driver unplugs after a session |
| `--retry` | `5` | seconds between connection attempts |
| `--boot-once` | off | boot only at start (and after a reset): a reconnect carries on as accepted, as EVerest does |

## Act as the driver

Type these while it runs:

| Command | What happens |
| --- | --- |
| `swipe 1 CARD-1` | holds an ID tag to connector 1: starts, or stops the session of that tag |
| `unplug 1` | pulls the cable after a session, without waiting for `--finishing-time` |
| `fault 1` / `clear 1` | connector 1 gets a ground failure / is repaired |
| `data com.amplytic Echo hello` | sends a DataTransfer (vendorId, messageId, data) and prints the reply |
| `security TamperDetectionActivated Cover opened` | sends a SecurityEventNotification (type, optional info) |
| `sign` / `sign-v2g` | asks for a new charge point certificate / ISO 15118 certificate (Plug & Charge) |
| `answer Reset Rejected` | replies differently to the next request of an action: a status, `error NotImplemented` (a CALLERROR), `silent` (no reply) or `json {...}` (any payload) |
| `drop` | loses the connection, then reconnects |
| `status` | prints the state of the connectors |
| `quit` | switches the charger off |

A session started from the dashboard needs no command here.

DataTransfer from the central system, with the charger's vendor as vendorId: `Echo` returns the data,
`GetStatus` the state of the connectors as JSON, `Display` prints the data as if on its screen. Other
messageIds get `UnknownMessageId`, other vendors `UnknownVendorId`.

Charging profiles combine as OCPP 1.6 describes: per purpose the valid profile with the highest stack
level, a `TxProfile` over the `TxDefaultProfile`, a profile for the connector over one for connector 0,
and the lowest of that and the `ChargePointMaxProfile` applies. `GetCompositeSchedule` reports it in
periods of at least a minute.

Firmware updates and diagnostics are only messages; no file is transferred. To test failures, put
`fail-download`, `fail-install` or `fail-upload` in the location of `UpdateFirmware` or
`GetDiagnostics`, e.g. `ftp://example.com/fail-install.bin`.

## Password and registration

With `--password`, the charger logs in with HTTP Basic authentication, sending the 20 bytes of the key
as OCPP-J 1.6 describes. A new key sent by the central system (`ChangeConfiguration AuthorizationKey`)
is used from the next connection on; the simulator prints it, so you can restart with it. The key is
write-only: `GetConfiguration` doesn't report it.

When the central system answers a boot with `Pending`, the charger waits for the interval, or until it
is asked to boot with `TriggerMessage`, and answers requests meanwhile. After `Rejected`, it ignores the
central system until it boots again. Either way it sends nothing else until accepted. Once accepted, it
refuses `TriggerMessage(BootNotification)`, as the errata recommend. When the battery is full the car stops
drawing power, and the session stays open until somebody stops it.

## Security extension

The simulator speaks the OCPP 1.6 security whitepaper (edition 3) and the OCA Plug & Charge note:

- **Profiles.** 0 is no password, 1 a password, 2 a password over TLS (`--tls-url`), 3 TLS with a
  client certificate. `ChangeConfiguration SecurityProfile` switches after the reply; after three failed
  attempts with the new profile it falls back to the old one (A05.FR.07). TLS trusts only the
  central system roots installed on it.
- **Certificates.** `SignCertificate` sends a CSR with CN = serial and O = `CpoName`; `CertificateSigned`
  installs the chain if it fits its own key. `InstallCertificate`, `GetInstalledCertificateIds` and
  `DeleteCertificate` manage roots, with hashes it calculates itself.
- **Logs and signed firmware.** `GetLog` and `SignedUpdateFirmware` send their status messages; a firmware
  signature is checked against the signing certificate. The location markers `bad-signature`,
  `fail-download` and `fail-install` test failures. `ExtendedTriggerMessage` triggers any of them.
- **Plug & Charge.** DataTransfer with vendorId `org.openchargealliance.iso15118pnc` carries the
  ISO 15118 versions of the certificate messages; a `TriggerMessage` there makes it ask for a new V2G
  certificate.

## End-to-end tests

The `e2e` package tests a running central system (Amplytic Cloud) together with the simulator. Start the
backend first; each suite registers test accounts of its own (`e2e-...@example.com`) and deletes its
chargers at the end.

```bash
venv\Scripts\python -m e2e                      # all suites, about 5 minutes
venv\Scripts\python -m e2e answers protocol     # some of them
venv\Scripts\python -m unittest                 # the simulator's own tests, no server needed
```

| Suite | What it checks |
| --- | --- |
| `commands` | every command of the central system, remote and local sessions, reservations, reset, faults, reports, tenant isolation |
| `security` | charger passwords, boot registration (Pending, Rejected), `ConcurrentTx` |
| `data` | the WebSocket handshake, power limits, the local list, DataTransfer both ways |
| `answers` | the rarer answers of a charger: every refusal, CALLERRORs, no reply, invalid replies, each `TriggerMessage` |
| `certificates` | security profiles and the TLS proxy, certificate requests, roots, security events, logs, signed firmware, `ExtendedTriggerMessage` |
| `pnc` | Plug & Charge: V2G certificates, ISO 15118 roots, contract certificates and their OCSP status |
| `protocol` | OCPP-J framing over a raw WebSocket: broken frames, unknown actions, payloads that break the schema and their CALLERROR codes, repeated message ids, unknown transactions |

It prints `ok` or `FAIL` per check and a summary, and exits with 1 if anything failed. The simulators' output
goes to `e2e-logs/`. Options: `--api` and `--ws` for another server, `--logs` for another folder.

## Load test

`load.py` runs many chargers in one process to measure a central system. Each is a full `Charger`: it
boots, answers every request and sends heartbeats, and its connectors charge part of the time. The
dashboard's chargers must exist, so `setup` creates them through its API, in an account of their own:

```bash
venv\Scripts\python load.py setup --count 1000             # writes load-chargers.json
venv\Scripts\python load.py run --duration 600 --ramp 20   # connects 20 a second, then measures
venv\Scripts\python load.py teardown                      # deletes the chargers and tags
```

`run` prints a line every 10 seconds and a table per action at the end:

```
   200s  online 1000/1000  charging 600  55.2 msg/s  p50 22ms  p95 80ms  p99 130ms  max 200ms  timeouts 0  connect errors +0  client lag 14ms
```

The reply times are the server's as the chargers see them. If `client lag` grows beyond a few tens of
milliseconds, this process is the bottleneck, not the server: share the file between processes or
machines with `--part 1/4`, `--part 2/4`, ... The load comes from `--busy` (the share of time each
connector charges), `--session` (minutes), `--meter-interval` and the heartbeat interval given at
`setup` (`--interval`, 300 seconds). One machine can open only about 16,000 connections to one server
address (its free ports), so go beyond that from several machines.

## Code

`charger.py` only starts the `simulator` package; `e2e` and `tests` test with it:

```
e2e/                    end-to-end tests of a central system (`python -m e2e`)
  common.py             the API, simulators, checks; one file per suite
tests/                  unit tests of the simulator (`python -m unittest`)
simulator/
  cli.py                options and startup
  load.py               load test: setup, run and teardown of many chargers
  connection.py         the WebSocket: connect, reconnect, `Link`
  console.py            the commands of the driver
  charger.py            `Charger`: its state, sending messages, boot, heartbeat, reset
  security.py           profile, TLS, its certificates and installed roots
  security_flows.py     security events, certificate requests, profile switch, logs, signed firmware
  transactions.py       authorize, start, charge, meter values, stop, unplug
  charging_profiles.py  smart charging: which limit applies now
  configuration.py      the configuration keys and their defaults
  connector.py          state of one connector
  constants.py, utils.py
  handlers/             replies to the central system, one file per OCPP feature profile:
                        core, firmware, local_list, reservation, smart_charging, remote_trigger,
                        security (the whitepaper's messages), iso15118 (Plug & Charge over DataTransfer)
```

`Link` is one connection and is replaced after every reconnect. `Charger` outlives it, so anything
that must survive a lost connection belongs there. To answer an operation differently, change its
`@on` method in `handlers/`; what the charger does after its reply goes in the `@after` method.

## Simplified

- Firmware updates and diagnostics only send their status messages; no file is transferred.
- Smart charging applies the profile with the highest stack level as the current limit.
- Settings are kept in memory and are gone after `quit`.
