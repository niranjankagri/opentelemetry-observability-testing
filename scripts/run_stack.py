"""Runs the journeys against the real services and keeps the telemetry they sent.

    python scripts/run_stack.py                      the healthy services, with Jaeger, Prometheus and Loki
    python scripts/run_stack.py --all                the same, then every deliberately broken variant
    python scripts/run_stack.py --variant leaked-data

Each variant writes reports/<variant>/: telemetry.jsonl (from the Collector) and journeys.json; the healthy run also
writes backends.json. The services are stopped before the telemetry is read: they flush on shutdown, so a signal that
is missing afterwards was really never sent, and no run depends on a guessed waiting time.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Any

from telemetrycheck.contract import Contract, Journey
from telemetrycheck.model import JourneyRun

ROOT = Path(__file__).resolve().parent.parent
HEALTHY = "healthy"
# Environment that turns the healthy stack into each broken variant
VARIANTS: dict[str, dict[str, str]] = {
    HEALTHY: {},
    "lost-context": {"PAYMENTS_PROPAGATORS": "baggage"},
    **{
        name: {"TELEMETRY_DEFECT": name}
        for name in (
            *("lost-queue-context", "missing-metric", "swallowed-error", "leaked-data", "leaked-credentials"),
            *("uncorrelated-logs", "high-cardinality", "leftover-span"),
        )
    },
}


# Compose profile -> the Collector file that sends the data on
COLLECTOR_FILES = {
    "backends": "collector-backends.yaml",
    "alerts": "collector-alerts.yaml",
    "delivery": "collector-alerts.yaml",
}


class Stack:
    """One Compose project: started, used, and always removed again."""

    def __init__(self, name: str, variant: dict[str, str], profile: str = "") -> None:
        """`name` is the folder below reports/; `profile` adds the backends of that Compose profile."""
        self.name = name
        self.profile = profile
        self.out = ROOT / "reports" / name
        configs = ["collector.yaml"] + ([COLLECTOR_FILES[profile]] if profile else [])
        self.env = os.environ | {
            "TELEMETRY_DIR": str(self.out),
            "COLLECTOR_ARGS": " ".join(f"--config=/etc/otel/{name}" for name in configs),
            # On Linux the Collector writes as the current user, or its file could not be read afterwards
            **({"COLLECTOR_USER": f"{os.getuid()}:{os.getgid()}"} if hasattr(os, "getuid") else {}),
            **variant,
        }

    def compose(self, *args: str) -> str:
        project = "telemetry-" + self.name.replace("/", "-")
        command = ["docker", "compose", "-p", project, "-f", str(ROOT / "stack/compose.yaml")]
        command += ["--profile", self.profile] if self.profile else []
        done = subprocess.run([*command, *args], env=self.env, capture_output=True, text=True, encoding="utf-8")
        if done.returncode:
            raise RuntimeError(f"{self.name}: docker compose {' '.join(args)} failed\n{done.stdout}{done.stderr}")
        return done.stdout

    def stop_services(self) -> None:
        """In the direction of the data. Each one finishes its work first, and the next one is still there for it: the
        checkout cancels payments and sends its messages and emails, payments ends what is running, shipping empties
        the queue into the carrier.
        """
        for service in ("checkout", "payments", "mailer", "shipping", "carrier"):
            self.compose("stop", "--timeout", "20", service)

    def url(self, service: str, port: int) -> str:
        return "http://" + self.compose("port", service, str(port)).strip()

    def __enter__(self) -> Stack:
        shutil.rmtree(self.out, ignore_errors=True)
        self.out.mkdir(parents=True)
        self.compose("down", "--volumes")
        try:
            self.compose("up", "--detach", "--wait", "--wait-timeout", "120")
        except RuntimeError as error:
            # __exit__ does not run when __enter__ fails
            logs = self.compose("logs", "--no-color")
            self.compose("down", "--volumes")
            raise RuntimeError(f"{error}\n{logs}") from error
        return self

    def __exit__(self, *_: object) -> None:
        (self.out / "containers.log").write_text(self.compose("logs", "--no-color"), encoding="utf-8")
        self.compose("down", "--volumes")


def run_journey(base_url: str, journey: Journey, trace_id: str = "") -> JourneyRun:
    """Sends the request with a trace context of our own, so its telemetry can be found by trace id."""
    trace_id, span_id = trace_id or secrets.token_hex(16), secrets.token_hex(8)
    request = urllib.request.Request(
        f"{base_url}/orders",
        data=json.dumps(dict(journey.request)).encode(),
        headers={"Content-Type": "application/json", "traceparent": f"00-{trace_id}-{span_id}-01"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
    return JourneyRun(journey.name, trace_id, span_id, status)


def get_json(url: str) -> dict[str, Any]:
    """One backend query. "Not found" and "not ready yet" are answers too: the caller asks again."""
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return json.loads(response.read())
    except (OSError, ValueError) as error:
        return {"error": str(error)}


def query_backends(stack: Stack, contract: Contract, runs: list[JourneyRun]) -> dict[str, Any]:
    """Asks each backend for the journeys until everything has arrived, for at most a minute."""
    jaeger, prometheus, loki = (stack.url(*p) for p in (("jaeger", 16686), ("prometheus", 9090), ("loki", 3100)))
    logql = '{service_name=~"checkout|payments|mailer|shipping"} | trace_id="%s"'
    deadline = time.monotonic() + 60
    while True:
        evidence = {
            "traces": {run.name: get_json(f"{jaeger}/api/traces/{run.trace_id}") for run in runs},
            "logs": {
                run.name: get_json(f"{loki}/loki/api/v1/query_range?query={urllib.parse.quote(logql % run.trace_id)}")
                for run in runs
            },
            "orders": get_json(f"{prometheus}/api/v1/query?query=shop_orders_total"),
        }
        complete = all(
            count_spans(evidence["traces"][journey.name]) >= len(journey.span)
            and count_logs(evidence["logs"][journey.name]) >= len(journey.log)
            for journey in contract.journeys
        ) and len(results(evidence["orders"])) >= len(contract.journeys)
        if complete or time.monotonic() > deadline:
            return evidence
        time.sleep(0.5)


def results(answer: dict[str, Any]) -> list[dict[str, Any]]:
    """The result list of a Prometheus or Loki answer; both use the same envelope."""
    return (answer.get("data") or {}).get("result", [])


def count_spans(answer: dict[str, Any]) -> int:
    return sum(len(trace["spans"]) for trace in answer.get("data") or [])


def count_logs(answer: dict[str, Any]) -> int:
    return sum(len(stream["values"]) for stream in results(answer))


def run_variant(variant: str, contract: Contract) -> None:
    """Captures one variant. Only the healthy one gets the backends: they add nothing to a defect the gate sees."""
    started = time.monotonic()
    backends = variant == HEALTHY
    with Stack(variant, VARIANTS[variant], profile="backends" if backends else "") as stack:
        checkout = stack.url("checkout", 8080)
        runs = [run_journey(checkout, journey) for journey in contract.journeys]
        (stack.out / "journeys.json").write_text(json.dumps([asdict(run) for run in runs], indent=2), encoding="utf-8")
        stack.stop_services()
        if backends:
            evidence = query_backends(stack, contract, runs)
            (stack.out / "backends.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        stack.compose("stop", "--timeout", "20", "collector")
    print(f"{variant}: {len(runs)} journeys captured in {time.monotonic() - started:.0f} s", flush=True)


def build_services() -> None:
    subprocess.run(["docker", "build", "--quiet", "--tag", "telemetry-shop:local", str(ROOT / "services")], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--variant", choices=VARIANTS, default=HEALTHY)
    parser.add_argument("--all", action="store_true", help="the healthy run, then every broken variant")
    args = parser.parse_args()
    contract = Contract.load(ROOT / "contracts/checkout.toml")
    build_services()

    if not args.all:
        run_variant(args.variant, contract)
        return 0
    # The healthy run goes first and alone: its backends need the most memory. The small variants then share the machine
    run_variant(HEALTHY, contract)
    with ThreadPoolExecutor(max_workers=3) as pool:
        for done in [pool.submit(run_variant, name, contract) for name in VARIANTS if name != HEALTHY]:
            done.result()
    return 0


if __name__ == "__main__":
    sys.exit(main())
