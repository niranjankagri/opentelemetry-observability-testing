"""Command line: `telemetrycheck` judges one captured run.

Exit codes: 0 the telemetry meets the contract, 1 it does not, 2 the gate could not judge (bad or missing input).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from telemetrycheck.contract import Contract
from telemetrycheck.model import InputError, JourneyRun, Snapshot, Violation
from telemetrycheck.otlp import read_snapshot
from telemetrycheck.report import markdown
from telemetrycheck.rules import check


def judge(contract: Contract, run_dir: Path) -> tuple[Snapshot, list[JourneyRun], list[Violation]]:
    """Reads one run folder (telemetry.jsonl and journeys.json) and checks it."""
    snapshot = read_snapshot(run_dir / "telemetry.jsonl")
    try:
        runs = [JourneyRun(**item) for item in json.loads((run_dir / "journeys.json").read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError) as error:
        raise InputError(f"Cannot read the journeys of {run_dir}: {error}") from error
    return snapshot, runs, check(contract, snapshot, runs)


def main(argv: Sequence[str] | None = None) -> int:
    """Prints the report, adds it to the GitHub job summary when there is one, and returns the exit code."""
    parser = argparse.ArgumentParser(prog="telemetrycheck", description="Checks a run's telemetry against a contract")
    parser.add_argument("run_dir", type=Path, help="folder with telemetry.jsonl and journeys.json")
    parser.add_argument("--contract", type=Path, default=Path("contracts/checkout.toml"))
    parser.add_argument("--title", default="Telemetry gate")
    args = parser.parse_args(argv)
    try:
        contract = Contract.load(args.contract)
        snapshot, runs, found = judge(contract, args.run_dir)
    except InputError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    report = markdown(args.title, contract, snapshot, runs, found)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as file:
            file.write(report + "\n")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
