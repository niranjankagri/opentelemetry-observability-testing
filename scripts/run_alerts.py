"""Runs journeys phase by phase and records which alerts fire in a real Prometheus and what the dashboard shows.

    python scripts/run_alerts.py

Every variant gets the same phases. Normal traffic, with a declined card and an invalid order, must stay quiet. Each
failure after it must raise its alert. Then Grafana is asked for the data of every panel. The broken variants show how
alerts and panels mislead while customers see the same errors: missing-metric does not count failed payments,
late-counter lacks the zero a counter needs to start from, coarse-buckets measures time too roughly.

Writes alerts.json and dashboard.json to reports/alerts/<variant>/. The expected values are in tests/stack.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from read_dashboard import read_dashboard
from run_stack import HEALTHY, ROOT, Stack, build_services, get_json, results, run_journey
from telemetrycheck.contract import Contract

VARIANTS = {
    HEALTHY: {},
    "missing-metric": {"TELEMETRY_DEFECT": "missing-metric"},
    "late-counter": {"TELEMETRY_DEFECT": "late-counter"},
    "coarse-buckets": {"TELEMETRY_DEFECT": "coarse-buckets"},
}
# Phase name -> journeys of the contract. Alerts look back five minutes, so one that fired stays on in later phases
PHASES = {
    "normal traffic": ["paid order", "declined card", "invalid order"],
    "first timeout": ["payment timeout"],
    "outage": ["payment outage"],
    "second timeout": ["payment timeout"],
}
# Both numbers are totals from the services' HTTP library, which no variant breaks
ANSWERED = 'sum(http_server_request_duration_seconds_count{job="checkout", http_route="/orders"})'
PAID_CALLS = 'sum(http_server_request_duration_seconds_count{job="payments", http_route="/payments"})'
# The services export every second. A request can fall between the reading of two counters, so the rules must be
# evaluated once more after the next export
EXPORT_SECONDS = 1.0
# Fires all the time, see alerts/checkout.yaml
HEARTBEAT = "Watchdog"
LIMIT_SECONDS = 90


def total(prometheus: str, query: str) -> int:
    """The current value of a query with one number as its answer; 0 when there is no data yet."""
    found = results(get_json(f"{prometheus}/api/v1/query?query={urllib.parse.quote(query)}"))
    return int(float(found[0]["value"][1])) if found else 0


def alert_rules(prometheus: str) -> list[dict[str, Any]]:
    groups = (get_json(f"{prometheus}/api/v1/rules?type=alert").get("data") or {}).get("groups", [])
    return [rule for group in groups for rule in group["rules"]]


def settled_alerts(prometheus: str, orders: int, payments: int) -> dict[str, str]:
    """The state of each alert once Prometheus has judged all orders sent so far.

    "Silent" only counts as a result after the data has arrived, the rules were evaluated on it, and no alert is still
    pending. Without that, a test for silence would pass simply by asking too early. The payments are waited for too:
    after a timeout they finish later than the order.
    """
    deadline = time.monotonic() + LIMIT_SECONDS
    arrived: float | None = None
    while time.monotonic() < deadline:
        if arrived is None:
            if total(prometheus, ANSWERED) == orders and total(prometheus, PAID_CALLS) == payments:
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


def run_phases(stack: Stack, contract: Contract) -> list[dict[str, Any]]:
    """Sends the journeys phase by phase; returns the HTTP statuses and the settled alerts of each phase."""
    journeys = {journey.name: journey for journey in contract.journeys}
    checkout, prometheus = stack.url("checkout", 8080), stack.url("prometheus", 9090)
    # The zeros must be exported before the first order, or its step from 0 to 1 is lost
    time.sleep(2 * EXPORT_SECONDS)
    phases: list[dict[str, Any]] = []
    orders = payments = 0
    for phase, names in PHASES.items():
        statuses = {name: run_journey(checkout, journeys[name]).status for name in names}
        orders += len(names)
        payments += sum("payments" not in journeys[name].absent_services for name in names)
        alerts = settled_alerts(prometheus, orders, payments)
        phases.append({"phase": phase, "statuses": statuses, "alerts": alerts})
    return phases


def run_variant(variant: str, contract: Contract) -> None:
    started = time.monotonic()
    with Stack(f"alerts/{variant}", VARIANTS[variant], profile="alerts") as stack:
        phases = run_phases(stack, contract)
        (stack.out / "alerts.json").write_text(json.dumps(phases, indent=2), encoding="utf-8")
        # Grafana needs a while for its first start, so it starts while the journeys run and is first asked here
        panels = read_dashboard(stack.url("grafana", 3000))
        (stack.out / "dashboard.json").write_text(json.dumps(panels, indent=2), encoding="utf-8")
    print(f"{variant}: {len(phases)} phases in {time.monotonic() - started:.0f} s", flush=True)
    for phase in phases:
        firing = [name for name, state in phase["alerts"].items() if state == "firing" and name != HEARTBEAT]
        print(f"  {phase['phase']:15} {', '.join(firing) or 'quiet'}", flush=True)
    for title, values in panels.items():
        shown = ", ".join(f"{name} {value:.2f}" for name, value in values.items())
        print(f"  {title:25} {shown or 'no data'}", flush=True)


def main() -> int:
    contract = Contract.load(ROOT / "contracts/checkout.toml")
    build_services()
    with ThreadPoolExecutor(max_workers=len(VARIANTS)) as pool:
        for done in [pool.submit(run_variant, name, contract) for name in VARIANTS]:
            done.result()
    return 0


if __name__ == "__main__":
    sys.exit(main())
