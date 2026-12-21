"""Two crashes at the worst moment, side by side, and what becomes of the order.

    python scripts/run_crash.py

1. The checkout is killed in the middle of a payment. The customer gets no answer, but the payments service finishes
   its work. The restarted checkout has to find the order, ask for the result, ship it once, and tell the customer in
   one email; the mailer then forgets the address. Writes reports/crash/.
2. Shipping is killed after the carrier created the parcel and before its answer arrived, so the message is not
   confirmed. The restarted shipping hands the order over again, and the carrier must not create a second parcel.
   Writes reports/crash-shipping/.

tests/stack/test_crash.py holds the expected result.
"""

from __future__ import annotations

import json
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from run_stack import ROOT, Stack, build_services, get_json, run_journey
from telemetrycheck.contract import Contract

# The payment takes longer than the restart, so the checkout also meets a payment that is still being processed
SLOW = {"SLOW_PAYMENT_SECONDS": "10", "PAYMENTS_TIMEOUT_SECONDS": "25"}
READ_STATUS = (
    "import sqlite3; print(*(row[0] for row in sqlite3.connect('/tmp/orders.db').execute('SELECT status FROM orders')))"
)
COUNT_ADDRESSES = (
    "import sqlite3; print(sqlite3.connect('/tmp/mailer.db').execute('SELECT count(*) FROM contacts').fetchone()[0])"
)
# The carrier answers 10 s after it created the parcel, and shipping waits for it: the window for the crash
SLOW_PARCEL = {"SLOW_PARCEL_SECONDS": "10", "CARRIER_TIMEOUT_SECONDS": "25"}
COUNT_PARCELS = (
    "import sqlite3; print(sqlite3.connect('/tmp/carrier.db').execute('SELECT count(*) FROM parcels').fetchone()[0])"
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


def wait_for_emails(stack: Stack) -> dict[str, str]:
    """Order id -> kind of the emails the mailer sent, as soon as there is one."""
    deadline = time.monotonic() + 60
    emails: dict[str, str] = {}
    while time.monotonic() < deadline:
        emails = get_json(stack.url("mailer", 8080) + "/emails")
        if emails and "error" not in emails:
            return emails
        time.sleep(0.2)
    raise RuntimeError(f"The mailer sent no email, it answered {emails}")


def wait_until(stack: Stack, service: str, command: list[str], expected: str) -> None:
    """Polls a command until it prints the expected value, for at most a minute."""
    deadline = time.monotonic() + 60
    printed = ""
    while time.monotonic() < deadline:
        printed = stack.compose("exec", "-T", service, *command).strip()
        if printed == expected:
            return
        time.sleep(0.2)
    raise RuntimeError(f"{service}: expected {expected!r}, got {printed!r}")


def crash_checkout(contract: Contract) -> str:
    slow = next(journey for journey in contract.journeys if journey.name == "payment timeout")
    trace_id = secrets.token_hex(16)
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
        emails = wait_for_emails(stack)
        addresses_left = int(stack.compose("exec", "-T", "mailer", "python", "-c", COUNT_ADDRESSES))
        stack.stop_services()
        stack.compose("stop", "--timeout", "20", "collector")
        result = {
            "trace_id": trace_id,
            "during_payment": during_payment,
            "afterwards": afterwards,
            "emails": emails,
            "addresses_left": addresses_left,
        }
        (stack.out / "crash.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return f"crash of the checkout: {during_payment} -> {afterwards} in {time.monotonic() - started:.0f} s"


def crash_shipping(contract: Contract) -> str:
    paid = next(journey for journey in contract.journeys if journey.name == "paid order")
    started = time.monotonic()
    with Stack("crash-shipping", SLOW_PARCEL) as stack:
        order = run_journey(stack.url("checkout", 8080), paid)
        # The parcel exists, and shipping is still waiting for the answer: the message is not confirmed yet
        wait_until(stack, "carrier", ["python", "-c", COUNT_PARCELS], "1")
        stack.compose("kill", "shipping")
        stack.compose("start", "shipping")
        wait_until(stack, "queue", ["valkey-cli", "--raw", "XLEN", "paid-orders"], "0")
        parcels = get_json(stack.url("carrier", 8080) + "/parcels")["parcels"]
        stack.stop_services()
        stack.compose("stop", "--timeout", "20", "collector")
        result = {"trace_id": order.trace_id, "status": order.status, "parcels": parcels}
        (stack.out / "crash.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return f"crash of shipping: {len(parcels)} parcel(s) in {time.monotonic() - started:.0f} s"


def main() -> int:
    contract = Contract.load(ROOT / "contracts/checkout.toml")
    build_services()
    with ThreadPoolExecutor(max_workers=2) as crashes:
        for done in [crashes.submit(crash, contract) for crash in (crash_checkout, crash_shipping)]:
            print(done.result())
    return 0


if __name__ == "__main__":
    sys.exit(main())
