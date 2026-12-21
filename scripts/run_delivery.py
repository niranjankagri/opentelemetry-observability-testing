"""Checks whether a firing alert reaches a person: real journeys, a real Prometheus and a real Alertmanager.

    python scripts/run_delivery.py

healthy            the configuration of the repository
wrong-route        a typo in the severity of the pager route: every alert fires, but nobody is woken up
alertmanager-down  Alertmanager has stopped: no alert can report that, only the missing heartbeat does
backlog            shipping has stopped, a paid order waits, and shipping comes back: the alert and its end
queue-down         the same with the queue; the checkout is restarted too, and the message is sent a second time
payments-frozen    payments stops answering during a payment: the order fails, and the refund has to wait
mailer-frozen      the mailer stops answering during a payment: the order is paid, and the email has to wait

Writes reports/delivery/<variant>/delivery.json. tests/stack/test_delivery.py holds the expected messages.
"""

from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Any

from run_alerts import run_phases
from run_crash import wait_for_status
from run_stack import HEALTHY, ROOT, Stack, build_services, get_json, run_journey
from telemetrycheck.contract import Contract

CONFIG = ROOT / "alertmanager" / "alertmanager.yaml"
WRONG_ROUTE, DOWN = "wrong-route", "alertmanager-down"
VARIANTS = (HEALTHY, WRONG_ROUTE, DOWN)
BACKLOG, QUEUE_DOWN = "backlog", "queue-down"
# The service that stops in each incident
INCIDENTS = {BACKLOG: "shipping", QUEUE_DOWN: "queue"}
FROZEN, MAILER_FROZEN = "payments-frozen", "mailer-frozen"
# The service that freezes in the middle of a slow payment, and the alert that must say so
FREEZES = {FROZEN: ("payments", "RefundOverdue"), MAILER_FROZEN: ("mailer", "EmailsWaiting")}
# Enough time to freeze a service while the payment is running. The checkout gives up after ten seconds, so the payment
# succeeds unless payments itself is frozen
SLOW = {"SLOW_PAYMENT_SECONDS": "8", "PAYMENTS_TIMEOUT_SECONDS": "10"}
# Two heartbeats take at most 40 s: each comes after 15 s, at the next multiple of the 5 s interval
SILENCE_SECONDS = 45
# The longest way of a message: the end of an alert, which Alertmanager sends once per minute. Two minutes and a reserve
MESSAGE_SECONDS = 150


def write_config(variant: str) -> str:
    """The Alertmanager configuration of a variant, always made from the real one, so it cannot become outdated."""
    text = CONFIG.read_text(encoding="utf-8")
    if variant == WRONG_ROUTE:
        correct = 'severity="page"'
        if text.count(correct) != 1:
            raise RuntimeError(f"{CONFIG.name} must contain {correct} once")
        text = text.replace(correct, 'severity="pager"')
    path = ROOT / "reports" / "delivery" / f"alertmanager-{variant}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def messages(receiver: str) -> list[dict[str, Any]]:
    """Everything the receivers got so far."""
    found: Any = get_json(receiver)
    if not isinstance(found, list):
        raise RuntimeError(f"The receiver does not answer: {found}")
    return found


def two_heartbeats_arrive(receiver: str) -> bool:
    """The heartbeat is the clock: it goes the same way as the alerts and is slower than their waiting time. After two
    of them every message that was due has arrived. False when the time limit has passed without them.
    """
    start = len(messages(receiver))
    deadline = time.monotonic() + SILENCE_SECONDS
    while time.monotonic() < deadline:
        if sum(message["receiver"] == "heartbeat" for message in messages(receiver)[start:]) >= 2:
            return True
        time.sleep(0.5)
    return False


def wait_for_ticket(receiver: str, alert: str, status: str) -> None:
    deadline = time.monotonic() + MESSAGE_SECONDS
    while time.monotonic() < deadline:
        for message in messages(receiver):
            if message["receiver"] == "tickets" and (alert, status) in states(message):
                return
        time.sleep(0.5)
    raise RuntimeError(f"No ticket says that {alert} is {status}; got {messages(receiver)}")


def states(message: dict[str, Any]) -> list[tuple[str, str]]:
    return [(alert["labels"]["alertname"], alert["status"]) for alert in message["alerts"]]


def run_incident(variant: str, contract: Contract) -> str:
    """One paid order while a service is down, until the tickets have both messages: the alert, and that it is over."""
    started = time.monotonic()
    paid = next(journey for journey in contract.journeys if journey.name == "paid order")
    with Stack(f"delivery/{variant}", {"ALERTMANAGER_CONFIG": write_config(variant)}, profile="delivery") as stack:
        receiver = stack.url("notifications", 8080)
        stack.compose("stop", INCIDENTS[variant])
        order = run_journey(stack.url("checkout", 8080), paid)
        ordered = time.monotonic()
        wait_for_ticket(receiver, "ShippingBacklog", "firing")
        if variant == QUEUE_DOWN:
            stack.compose("restart", "--timeout", "20", "checkout")
        stack.compose("start", INCIDENTS[variant])
        waited = time.monotonic() - ordered
        wait_for_ticket(receiver, "ShippingBacklog", "resolved")
        if variant == QUEUE_DOWN:
            send_again(stack)
        stack.stop_services()
        stack.compose("stop", "--timeout", "20", "collector")
        result = {"order": asdict(order), "waited_seconds": waited, "messages": messages(receiver)}
        (stack.out / "delivery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return describe(variant, started, result["messages"])


def run_frozen(variant: str, contract: Contract) -> str:
    """The container is frozen, so it neither answers nor forgets. The requests of the checkout pile up until it goes
    on.

    The order is saved as open only after the address went to the mailer, so freezing then never stops the hand-over.
    """
    started = time.monotonic()
    service, alert = FREEZES[variant]
    slow = next(journey for journey in contract.journeys if journey.name == "payment timeout")
    config = {"ALERTMANAGER_CONFIG": write_config(variant)}
    with Stack(f"delivery/{variant}", config | SLOW, profile="delivery") as stack, ThreadPoolExecutor(1) as customer:
        receiver = stack.url("notifications", 8080)
        call = customer.submit(run_journey, stack.url("checkout", 8080), slow)
        wait_for_status(stack, {"open"})
        stack.compose("pause", service)
        order = call.result()
        wait_for_ticket(receiver, alert, "firing")
        # While payments is frozen, the email of the failed order must still wait: it promises that nothing is charged
        during = get_json(stack.url("mailer", 8080) + "/emails") if service != "mailer" else None
        stack.compose("unpause", service)
        wait_for_ticket(receiver, alert, "resolved")
        emails = get_json(stack.url("mailer", 8080) + "/emails")
        stack.stop_services()
        stack.compose("stop", "--timeout", "20", "collector")
        result = {"order": asdict(order), "emails_during": during, "emails": emails, "messages": messages(receiver)}
        (stack.out / "delivery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return describe(variant, started, result["messages"])


def send_again(stack: Stack) -> None:
    """The message of the shipped order once more, as after a crash of the checkout between sending and noting it."""
    valkey = ("exec", "-T", "queue", "valkey-cli", "--raw")
    shipped = stack.compose(*valkey, "KEYS", "shipped:*").split()
    if len(shipped) != 1:
        raise RuntimeError(f"Expected one shipped order, found {shipped}")
    stack.compose(*valkey, "XADD", "paid-orders", "*", "order_id", shipped[0].removeprefix("shipped:"))


def describe(variant: str, started: float, received: list[dict[str, Any]]) -> str:
    """The messages as text. Returned, not printed, so that variants running side by side do not mix their output."""
    lines = [f"{variant}: {time.monotonic() - started:.0f} s"]
    for message in received:
        names = ", ".join(sorted({f"{name} {status}" for name, status in states(message)}))
        lines.append(f"  {message['receiver']:10} {names} (answered {message['answer']})")
    return "\n".join(lines if received else [*lines, "  no messages"])


def run_variant(variant: str, contract: Contract) -> str:
    started = time.monotonic()
    with Stack(f"delivery/{variant}", {"ALERTMANAGER_CONFIG": write_config(variant)}, profile="delivery") as stack:
        receiver = stack.url("notifications", 8080)
        if variant == DOWN:
            stack.compose("stop", "alertmanager")
        before = len(messages(receiver))
        phases = run_phases(stack, contract)
        # Silence is the expected result only without Alertmanager. Anywhere else the messages cannot be judged
        if two_heartbeats_arrive(receiver) == (variant == DOWN):
            raise RuntimeError(f"{variant}: the heartbeat did not behave as expected; got {messages(receiver)}")
        result = {"phases": phases, "messages": messages(receiver)[before:]}
        (stack.out / "delivery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return describe(variant, started, result["messages"])


def main() -> int:
    contract = Contract.load(ROOT / "contracts/checkout.toml")
    build_services()
    with ThreadPoolExecutor(max_workers=len(VARIANTS) + len(INCIDENTS) + len(FREEZES)) as pool:
        runs = [pool.submit(run_variant, name, contract) for name in VARIANTS]
        runs += [pool.submit(run_incident, name, contract) for name in INCIDENTS]
        runs += [pool.submit(run_frozen, name, contract) for name in FREEZES]
        for done in runs:
            print(done.result(), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
