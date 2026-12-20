"""Each rule against a recorded healthy run with exactly one thing changed."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from telemetrycheck.contract import Contract
from telemetrycheck.model import InputError, JourneyRun, LogRecord, MetricPoint, Snapshot, Span
from telemetrycheck.rules import check

Change = Callable[[Snapshot], Snapshot]


def test_healthy_run_has_no_violations(contract: Contract, healthy: Snapshot, runs: list[JourneyRun]) -> None:
    assert check(contract, healthy, runs) == []


def edit_span(service: str, name: str, **changes: object) -> Change:
    """Changes the first span with this name."""

    def apply(snapshot: Snapshot) -> Snapshot:
        target = next(s for s in snapshot.spans if (s.service, s.name) == (service, name))
        edited = replace(target, **changes)  # type: ignore[arg-type]
        return replace(snapshot, spans=tuple(edited if s is target else s for s in snapshot.spans))

    return apply


def edit_log(**changes: object) -> Change:
    def apply(snapshot: Snapshot) -> Snapshot:
        edited = replace(snapshot.logs[0], **changes)  # type: ignore[arg-type]
        return replace(snapshot, logs=(edited, *snapshot.logs[1:]))

    return apply


def edit_metric(name: str, edit: Callable[[MetricPoint], MetricPoint]) -> Change:
    """Changes one series of a metric."""

    def apply(snapshot: Snapshot) -> Snapshot:
        target = next(p for p in snapshot.metrics if p.name == name)
        return replace(snapshot, metrics=tuple(edit(p) if p is target else p for p in snapshot.metrics))

    return apply


def drop_span(service: str, name: str) -> Change:
    def apply(snapshot: Snapshot) -> Snapshot:
        target = next(s for s in snapshot.spans if (s.service, s.name) == (service, name))
        return replace(snapshot, spans=tuple(s for s in snapshot.spans if s is not target))

    return apply


CHARGE = ("checkout", "checkout.charge")
AUTHORIZE = ("payments", "payments.authorize")


@pytest.mark.parametrize(
    ("change", "rules"),
    [
        pytest.param(drop_span(*AUTHORIZE), {"span-missing", "log-span"}, id="span-missing"),
        pytest.param(lambda s: replace(s, spans=(*s.spans, s.spans[0])), {"span-duplicate"}, id="span-duplicate"),
        pytest.param(edit_span(*CHARGE, parent_id=""), {"span-parent"}, id="span-without-parent"),
        pytest.param(edit_span(*CHARGE, parent_id="f" * 16), {"span-parent"}, id="span-with-unknown-parent"),
        pytest.param(edit_span(*CHARGE, kind="CLIENT"), {"span-kind"}, id="span-kind"),
        pytest.param(edit_span(*CHARGE, status="OK"), {"span-status"}, id="span-status"),
        pytest.param(edit_span(*AUTHORIZE, attributes={}), {"span-attribute"}, id="span-attribute-missing"),
        pytest.param(
            edit_span(*AUTHORIZE, attributes={"shop.payment.outcome": "lost"}),
            {"span-attribute"},
            id="span-attribute-wrong",
        ),
        pytest.param(
            lambda s: replace(s, spans=(*s.spans, replace(s.spans[0], trace_id="e" * 32))),
            {"stray-trace"},
            id="stray-trace",
        ),
        pytest.param(
            edit_metric("shop.orders", lambda p: replace(p, value=2.0)), {"metric-total"}, id="metric-counted-twice"
        ),
        pytest.param(edit_metric("shop.orders", lambda p: replace(p, unit="1")), {"metric-unit"}, id="metric-unit"),
        pytest.param(
            edit_metric("shop.orders", lambda p: replace(p, attributes={**p.attributes, "shop.order.id": "a1"})),
            {"metric-attribute"},
            id="metric-attribute",
        ),
        pytest.param(edit_log(trace_id="", span_id=""), {"log-uncorrelated"}, id="log-uncorrelated"),
        pytest.param(edit_log(body="something else"), {"log-missing"}, id="log-missing"),
        pytest.param(edit_log(span_id="f" * 16), {"log-span"}, id="log-in-unknown-span"),
        pytest.param(edit_log(severity="DEBUG"), {"log-severity"}, id="log-severity"),
    ],
)
def test_one_change_breaks_one_rule(
    contract: Contract, healthy: Snapshot, runs: list[JourneyRun], change: Change, rules: set[str]
) -> None:
    changed = change(healthy)
    assert changed != healthy
    assert {violation.rule for violation in check(contract, changed, runs)} == rules


CARD, EMAIL = "4242 4242 4242 4242", "jane@example.org"


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(edit_span(*CHARGE, attributes={"note": EMAIL}), id="span-attribute"),
        pytest.param(edit_span(*CHARGE, status_message=f"refused {CARD}"), id="span-status-message"),
        pytest.param(edit_span(*CHARGE, events=(("exception", {"exception.message": CARD}),)), id="span-event"),
        pytest.param(edit_span(*CHARGE, events=((EMAIL, {}),)), id="span-event-name"),
        pytest.param(
            lambda s: replace(s, logs=(*s.logs, LogRecord("checkout", f"mail to {EMAIL}", "INFO", "", ""))),
            id="log-body",
        ),
        pytest.param(
            lambda s: replace(s, metrics=(*s.metrics, MetricPoint("checkout", "other", "", {"who": EMAIL}, 1))),
            id="metric-attribute",
        ),
        pytest.param(lambda s: replace(s, resources={"checkout": {"owner": EMAIL}}), id="resource"),
        pytest.param(edit_span(*CHARGE, attributes={"Customer.Email.Hash": "x"}), id="forbidden-name"),
        pytest.param(edit_span(*CHARGE, attributes={"headers": ["Bearer abcdef123456"]}), id="nested-value"),
    ],
)
def test_sensitive_data_is_found_everywhere_and_never_repeated(
    contract: Contract, healthy: Snapshot, runs: list[JourneyRun], change: Change
) -> None:
    violations = check(contract, change(healthy), runs)

    assert {violation.rule for violation in violations} == {"sensitive-data"}
    text = " ".join(violation.message for violation in violations)
    assert CARD not in text and EMAIL not in text and "abcdef123456" not in text


def test_service_that_must_stay_out_of_a_journey(contract: Contract, healthy: Snapshot, runs: list[JourneyRun]) -> None:
    rejected = next(run for run in runs if run.name == "invalid order")
    extra = Span("payments", "POST /payments", rejected.trace_id, "a" * 16, rejected.span_id, "SERVER", "UNSET")

    violations = check(contract, replace(healthy, spans=(*healthy.spans, extra)), runs)

    assert [(v.rule, v.where) for v in violations] == [("span-unexpected", "invalid order")]


@pytest.mark.parametrize(("strict", "expected"), [(True, ["span-unexpected"]), (False, [])])
def test_only_a_strict_journey_refuses_unknown_spans(
    contract: Contract, healthy: Snapshot, runs: list[JourneyRun], strict: bool, expected: list[str]
) -> None:
    paid = runs[0].trace_id
    extra = tuple(Span("checkout", "SELECT stock", paid, i * 16, "c" * 16, "CLIENT", "UNSET") for i in "ab")
    journeys = (replace(contract.journeys[0], strict=strict), *contract.journeys[1:])

    violations = check(replace(contract, journeys=journeys), replace(healthy, spans=(*healthy.spans, *extra)), runs)

    # Two spans with the same name are one line in the report
    assert [v.rule for v in violations] == expected
    assert all("found 2" in v.message for v in violations)


def test_strict_journey_reports_a_forbidden_service_once(
    contract: Contract, healthy: Snapshot, runs: list[JourneyRun]
) -> None:
    rejected = runs[-1]
    extra = Span("payments", "POST /payments", rejected.trace_id, "a" * 16, rejected.span_id, "SERVER", "UNSET")
    journeys = (*contract.journeys[:-1], replace(contract.journeys[-1], strict=True))

    violations = check(replace(contract, journeys=journeys), replace(healthy, spans=(*healthy.spans, extra)), runs)

    assert [v.rule for v in violations] == ["span-unexpected"]


def test_wrong_http_status_is_reported(contract: Contract, healthy: Snapshot, runs: list[JourneyRun]) -> None:
    violations = check(contract, healthy, [replace(runs[0], status=500), *runs[1:]])
    assert [v.rule for v in violations] == ["journey-status"]


@pytest.mark.parametrize("pick", [slice(1, None), slice(0, 0)], ids=["one-missing", "none"])
def test_run_without_every_journey_is_refused(
    contract: Contract, healthy: Snapshot, runs: list[JourneyRun], pick: slice
) -> None:
    with pytest.raises(InputError, match="every journey exactly once"):
        check(contract, healthy, runs[pick])
