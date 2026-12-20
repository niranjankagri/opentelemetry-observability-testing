"""Runs journeys phase by phase and records which alerts fire in a real Prometheus.

    python scripts/run_alerts.py

Every variant gets the same phases. Normal traffic, with a declined card and an invalid order, must stay quiet. Each
failure after it must raise its alert. Two variants show how alerts go silent while customers see the same errors:
missing-metric does not count failed payments, late-counter lacks the zero a counter needs to start from.

Writes reports/alerts/<variant>/alerts.json. tests/stack/test_alerts.py holds the expected alerts.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from run_stack import HEALTHY, ROOT, Stack, build_services, get_json, results, run_journey
from telemetrycheck.contract import Contract

VARIANTS = {
    HEALTHY: {},
    "missing-metric": {"TELEMETRY_DEFECT": "missing-metric"},
    "late-counter": {"TELEMETRY_DEFECT": "late-counter"},
}
# Phase name -> journeys of the contract. Alerts look back five minutes, so one that fired stays on in later phases
PHASES = {
    "normal traffic": ["paid order", "declined card", "invalid order"],
    "first timeout": ["payment timeout"],
    "outage": ["payment outage"],
    "second timeout": ["payment timeout"],
}
ANSWERED = 'sum(http_server_request_duration_seconds_count{job="checkout", http_route="/orders"})'
# The services export every second. A request can fall between the reading of two counters, so the rules must be
# evaluated once more after the next export
EXPORT_SECONDS = 1.0
LIMIT_SECONDS = 90


def answered_orders(prometheus: str) -> int:
    """How many answered orders Prometheus knows about."""
    found = results(get_json(f"{prometheus}/api/v1/query?query={urllib.parse.quote(ANSWERED)}"))
    return int(float(found[0]["value"][1])) if found else 0


def alert_rules(prometheus: str) -> list[dict[str, Any]]:
    groups = (get_json(f"{prometheus}/api/v1/rules?type=alert").get("data") or {}).get("groups", [])
    return [rule for group in groups for rule in group["rules"]]


def settled_alerts(prometheus: str, orders: int) -> dict[str, str]:
    """The state of each alert once Prometheus has judged all orders sent so far.

    "Silent" only counts as a result after the data has arrived, the rules were evaluated on it, and no alert is still
    pending. Without that, a test for silence would pass simply by asking too early.
    """
    deadline = time.monotonic() + LIMIT_SECONDS
    arrived: float | None = None
    while time.monotonic() < deadline:
        if arrived is None:
            if answered_orders(prometheus) == orders:
                # The clock of Prometheus, not ours: it is compared with the evaluation times below
                arrived = float(get_json(f"{prometheus}/api/v1/query?query=time()")["data"]["result"][1])
        else:
            rules = alert_rules(prometheus)
            evaluated = [datetime.fromisoformat(rule["lastEvaluation"]).timestamp() for rule in rules]
            broken = [rule["name"] for rule in rules if rule["health"] == "err"]
            if broken:
                raise RuntimeError(f"Prometheus cannot evaluate {', '.join(broken)}")
            states = {rule["name"]: rule["state"] for rule in rules}
            if rules and min(evaluated) > arrived + 2 * EXPORT_SECONDS and "pending" not in states.values():
                return states
        time.sleep(0.5)
    raise RuntimeError(f"The alerts did not settle within {LIMIT_SECONDS} s ({orders} orders, arrived: {arrived})")


def run_variant(variant: str, contract: Contract) -> None:
    started = time.monotonic()
    journeys = {journey.name: journey for journey in contract.journeys}
    phases: list[dict[str, Any]] = []
    with Stack(f"alerts/{variant}", VARIANTS[variant], profile="alerts") as stack:
        checkout, prometheus = stack.url("checkout", 8080), stack.url("prometheus", 9090)
        orders = 0
        for phase, names in PHASES.items():
            statuses = {name: run_journey(checkout, journeys[name]).status for name in names}
            orders += len(names)
            phases.append({"phase": phase, "statuses": statuses, "alerts": settled_alerts(prometheus, orders)})
        (stack.out / "alerts.json").write_text(json.dumps(phases, indent=2), encoding="utf-8")
    print(f"{variant}: {len(phases)} phases in {time.monotonic() - started:.0f} s", flush=True)
    for phase in phases:
        firing = [name for name, state in phase["alerts"].items() if state == "firing"]
        print(f"  {phase['phase']:15} {', '.join(firing) or 'quiet'}", flush=True)


def main() -> int:
    contract = Contract.load(ROOT / "contracts/checkout.toml")
    build_services()
    with ThreadPoolExecutor(max_workers=len(VARIANTS)) as pool:
        for done in [pool.submit(run_variant, name, contract) for name in VARIANTS]:
            done.result()
    return 0


if __name__ == "__main__":
    sys.exit(main())
