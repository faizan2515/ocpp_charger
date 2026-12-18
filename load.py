"""
Load test a central system with many simulated chargers.

Run `python load.py setup|run|teardown --help` for the options. The code is in
`simulator/load.py`.
"""

from simulator.load import run

if __name__ == "__main__":
    run()
