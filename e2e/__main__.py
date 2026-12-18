r"""
Run the end-to-end suites against a running central system (Amplytic Cloud).

    venv\Scripts\python -m e2e                       # all suites
    venv\Scripts\python -m e2e answers protocol      # some of them

Each suite registers test accounts of its own (e2e-...@example.com) and deletes
its chargers at the end. Logs of the simulators go to --logs.
"""

import argparse
import importlib
import os
import sys
import time
import traceback

from .common import ROOT, Suite

SUITES = ["commands", "security", "data", "answers", "protocol", "certificates", "pnc"]


def main():
    parser = argparse.ArgumentParser(prog="python -m e2e", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("suites", nargs="*", metavar="suite", help=", ".join(SUITES))
    parser.add_argument("--api", default="http://127.0.0.1:8000/api/v1")
    parser.add_argument("--ws", default="ws://127.0.0.1:8000/ws/ocpp")
    parser.add_argument("--logs", default=os.path.join(ROOT, "e2e-logs"))
    options = parser.parse_args()
    unknown = set(options.suites) - set(SUITES)
    if unknown:
        parser.error(f"unknown suite {', '.join(sorted(unknown))}; choose from {', '.join(SUITES)}")
    os.makedirs(options.logs, exist_ok=True)

    results = []
    for name in options.suites or SUITES:
        print(f"\n==== {name} ====", flush=True)
        suite = Suite(name, options)
        started = time.time()
        try:
            importlib.import_module(f"e2e.{name}").run(suite)
        except Exception as e:
            traceback.print_exc()
            suite.ok("no exception", False, repr(e))
        finally:
            suite.cleanup()
        results.append((name, suite.count, suite.fails, time.time() - started))

    print("\n==== summary ====")
    for name, count, fails, seconds in results:
        print(f"{name:10} {count - len(fails):3}/{count:<3} passed  {seconds:5.0f}s" + (f"  FAILED: {fails}" if fails else ""))
    sys.exit(1 if any(fails for _, _, fails, _ in results) else 0)


if __name__ == "__main__":
    main()
