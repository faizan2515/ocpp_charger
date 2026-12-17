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
| `--connectors` | `2` | number of connectors |
| `--meter-interval` | `10` | seconds between meter values |
| `--speed` | `1` | multiplies the delivered energy, to fill a battery sooner |
| `--battery` | `60` | battery size of the cars in kWh |
| `--suspend-chance` | `0.05` | chance per meter interval that charging pauses; `0` for repeatable tests |
| `--finishing-time` | `120` | seconds until the driver unplugs after a session |
| `--retry` | `5` | seconds between connection attempts |

## Act as the driver

Type these while it runs:

| Command | What happens |
| --- | --- |
| `swipe 1 CARD-1` | holds an ID tag to connector 1: starts, or stops the session of that tag |
| `unplug 1` | pulls the cable after a session, without waiting for `--finishing-time` |
| `fault 1` / `clear 1` | connector 1 gets a ground failure / is repaired |
| `drop` | loses the connection, then reconnects |
| `status` | prints the state of the connectors |
| `quit` | switches the charger off |

A session started from the dashboard needs no command here. When the battery is full the car stops
drawing power, and the session stays open until somebody stops it.

## Code

`charger.py` only starts the `simulator` package:

```
simulator/
  cli.py                options and startup
  connection.py         the WebSocket: connect, reconnect, `Link`
  console.py            the commands of the driver
  charger.py            `Charger`: its state, sending messages, boot, heartbeat, reset
  transactions.py       authorize, start, charge, meter values, stop, unplug
  charging_profiles.py  smart charging: which limit applies now
  configuration.py      the configuration keys and their defaults
  connector.py          state of one connector
  constants.py, utils.py
  handlers/             replies to the central system, one file per OCPP feature profile:
                        core, firmware, local_list, reservation, smart_charging, remote_trigger
```

`Link` is one connection and is replaced after every reconnect. `Charger` outlives it, so anything
that must survive a lost connection belongs there. To answer an operation differently, change its
`@on` method in `handlers/`; what the charger does after its reply goes in the `@after` method.

## Simplified

- Firmware updates and diagnostics only send their status messages; no file is transferred.
- Smart charging applies the profile with the highest stack level as the current limit.
- Settings are kept in memory and are gone after `quit`.
