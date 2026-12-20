"""The gate result as Markdown, for the terminal and the GitHub job summary."""

from __future__ import annotations

from collections.abc import Sequence

from telemetrycheck.contract import Contract
from telemetrycheck.model import JourneyRun, Snapshot, Violation


def markdown(
    title: str, contract: Contract, snapshot: Snapshot, runs: Sequence[JourneyRun], found: Sequence[Violation]
) -> str:
    """A verdict, one row per journey, and one row per violation."""
    verdict = f"❌ BLOCKED, {len(found)} violation{'s' if len(found) > 1 else ''}" if found else "✅ PASSED"
    counts = f"{len(snapshot.spans)} spans, {len(snapshot.metrics)} metric series and {len(snapshot.logs)} log records"
    lines = [
        f"## {title}: {verdict}",
        "",
        f"Checked {counts}.",
        "",
        "| Journey | HTTP | Spans in trace | Logs in trace | Violations |",
        "|---|---:|---:|---:|---:|",
    ]
    by_name = {run.name: run for run in runs}
    for journey in contract.journeys:
        run = by_name[journey.name]
        spans = sum(span.trace_id == run.trace_id for span in snapshot.spans)
        logs = sum(record.trace_id == run.trace_id for record in snapshot.logs)
        count = sum(violation.where == journey.name for violation in found)
        lines.append(f"| {journey.name} | {run.status} | {spans} | {logs} | {count} |")
    if found:
        lines += ["", "| Rule | Where | What is wrong |", "|---|---|---|"]
        lines += [f"| `{v.rule}` | {v.where} | {v.message} |" for v in found]
    return "\n".join(lines) + "\n"
