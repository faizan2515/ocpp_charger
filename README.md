# OCPP Charger Implementation (Python)

This repository contains a basic implementation of an **OCPP (Open Charge Point Protocol)** charger using the [ocpp](https://github.com/mobilityhouse/ocpp) library.  
It provides a foundation for simulating, testing, and integrating EV chargers with a Central System (CSMS).

## Features
- Implements OCPP 1.6J (JSON over WebSocket).
- Charger simulator that can connect to a Central System.
- Handles key OCPP messages:
  - `BootNotification`
  - `Heartbeat`
  - `StatusNotification`
  - `StartTransaction`
  - `StopTransaction`
  - `MeterValues`
 
## Requirements
- Python 3.9+
- [ocpp](https://pypi.org/project/ocpp/)
- [websockets](https://pypi.org/project/websockets/)

## Install dependencies:
```bash
pip install -r requirements.txt
```

## Usage
1. Run Central System
Start the Central System server that listens for incoming charger connections.
2. Run Charger
Simulate a charger connecting to the Central System:
```bash
python charger.py
```
By default, the charger connects to:
```bash
ws://127.0.0.1:8000/ws/ocpp/CP-000001/
```
You can change the endpoint and charger ID in the charger.py file.

## Example Workflow
1. Have central system running.
2. Run `charger.py`
3. Charger sends:
    - `BootNotification`
    - Periodic `Heartbeat`
    - `StatusNotification`
4. Central System responds with Accepted messages.
