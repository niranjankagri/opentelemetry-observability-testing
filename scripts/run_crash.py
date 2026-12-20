"""Kills the checkout in the middle of a payment and checks what becomes of the order.

    python scripts/run_crash.py

The customer gets no answer, but the payments service finishes its work. The restarted checkout has to find the order,
ask for the result, and ship it once. Writes reports/crash/; tests/stack/test_crash.py holds the expected result.
"""

from __future__ import annotations

import json
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from run_stack import ROOT, Stack, build_services, run_journey
from telemetrycheck.contract import Contract

# The payment takes longer than the restart, so the checkout also meets a payment that is still being processed
SLOW = {"SLOW_PAYMENT_SECONDS": "10", "PAYMENTS_TIMEOUT_SECONDS": "25"}
READ_STATUS = (
    "import sqlite3; print(*(row[0] for row in sqlite3.connect('/tmp/orders.db').execute('SELECT status FROM orders')))"
)


def wait_for_status(stack: Stack, accepted: set[str]) -> str:
    """The status of the only order in the database, as soon as it is one of the accepted ones."""
    deadline = time.monotonic() + 60
    status = ""
    while time.monotonic() < deadline:
        status = stack.compose("exec", "-T", "checkout", "python", "-c", READ_STATUS).strip()
        if status in accepted:
            return status
        time.sleep(0.2)
    raise RuntimeError(f"Expected an order with a status of {sorted(accepted)}, found {status!r}")


def main() -> int:
    contract = Contract.load(ROOT / "contracts/checkout.toml")
    slow = next(journey for journey in contract.journeys if journey.name == "payment timeout")
    trace_id = secrets.token_hex(16)
    build_services()
    started = time.monotonic()
    with Stack("crash", SLOW) as stack, ThreadPoolExecutor(max_workers=1) as customer:
        call = customer.submit(run_journey, stack.url("checkout", 8080), slow, trace_id)
        during_payment = wait_for_status(stack, {"open"})
        # SIGKILL: no handler runs, nothing is saved or sent any more
        stack.compose("kill", "checkout")
        error = call.exception()
        if not isinstance(error, OSError):
            raise RuntimeError(f"The customer should have lost the connection, got {error or call.result()}")
        stack.compose("start", "checkout")
        afterwards = wait_for_status(stack, {"paid", "declined", "payment_unavailable", "payment_timeout"})
        # In the direction of the data, so that everything is done and sent
        stack.compose("stop", "--timeout", "20", "checkout", "payments")
        stack.compose("stop", "--timeout", "20", "shipping")
        stack.compose("stop", "--timeout", "20", "collector")
        result = {"trace_id": trace_id, "during_payment": during_payment, "afterwards": afterwards}
        (stack.out / "crash.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"crash: {during_payment} -> {afterwards} in {time.monotonic() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
