"""Checks whether a firing alert reaches a person: real journeys, a real Prometheus and a real Alertmanager.

    python scripts/run_delivery.py

healthy            the configuration of the repository
wrong-route        a typo in the severity of the pager route: every alert fires, but nobody is woken up
alertmanager-down  Alertmanager has stopped: no alert can report that, only the missing heartbeat does

Writes reports/delivery/<variant>/delivery.json. tests/stack/test_delivery.py holds the expected messages.
"""

from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from run_alerts import run_phases
from run_stack import HEALTHY, ROOT, Stack, build_services, get_json
from telemetrycheck.contract import Contract

CONFIG = ROOT / "alertmanager" / "alertmanager.yaml"
WRONG_ROUTE, DOWN = "wrong-route", "alertmanager-down"
VARIANTS = (HEALTHY, WRONG_ROUTE, DOWN)
# Two heartbeats take at most 40 s: each comes after 15 s, at the next multiple of the 5 s interval
SILENCE_SECONDS = 45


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


def wait_for_two_heartbeats(receiver: str) -> None:
    """The heartbeat is the clock: it goes the same way as the alerts and is slower than their waiting time. After two
    of them every message that was due has arrived. Without heartbeats the time limit is the proof of silence.
    """
    start = len(messages(receiver))
    deadline = time.monotonic() + SILENCE_SECONDS
    while time.monotonic() < deadline:
        if sum(message["receiver"] == "heartbeat" for message in messages(receiver)[start:]) >= 2:
            return
        time.sleep(0.5)


def run_variant(variant: str, contract: Contract) -> str:
    """Returns what happened as text, so that variants running side by side do not mix their output."""
    started = time.monotonic()
    with Stack(f"delivery/{variant}", {"ALERTMANAGER_CONFIG": write_config(variant)}, profile="delivery") as stack:
        receiver = stack.url("notifications", 8080)
        if variant == DOWN:
            stack.compose("stop", "alertmanager")
        before = len(messages(receiver))
        phases = run_phases(stack, contract)
        wait_for_two_heartbeats(receiver)
        result = {"phases": phases, "messages": messages(receiver)[before:]}
        (stack.out / "delivery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    lines = [f"{variant}: {time.monotonic() - started:.0f} s"]
    for message in result["messages"]:
        names = ", ".join(sorted({alert["labels"]["alertname"] for alert in message["alerts"]}))
        lines.append(f"  {message['receiver']:10} {names} (answered {message['answer']})")
    return "\n".join(lines if result["messages"] else [*lines, "  no messages"])


def main() -> int:
    contract = Contract.load(ROOT / "contracts/checkout.toml")
    build_services()
    with ThreadPoolExecutor(max_workers=len(VARIANTS)) as pool:
        for done in [pool.submit(run_variant, name, contract) for name in VARIANTS]:
            print(done.result(), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
