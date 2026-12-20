"""The dashboard on real runs: every panel shows the true numbers, and each broken variant shows how it misleads.

The case ids match docs/manual-test-cases.md.
"""

from __future__ import annotations

import json

import pytest

from read_dashboard import Panel
from run_alerts import VARIANTS
from run_stack import HEALTHY, ROOT

REPORTS = ROOT / "reports" / "alerts"
pytestmark = [
    pytest.mark.stack,
    pytest.mark.skipif(not (REPORTS / HEALTHY).exists(), reason="run `python scripts/run_alerts.py` first"),
]

ORDERS, PAYMENTS, FAILED = "Orders by outcome", "Payments by outcome", "Failed payments"
CHARGED, TIME, NOT_COUNTED = "Charged without an order", "Checkout time (p95)", "Orders not counted"

# The phases of run_alerts.py added up: what really happened in every variant
TRUE_ORDERS = {"paid": 1, "declined": 1, "rejected": 1, "payment_timeout": 2, "payment_unavailable": 1}
TRUE_PAYMENTS = {"authorized": 3, "declined": 1, "unavailable": 1}


def panels(variant: str) -> dict[str, Panel]:
    return json.loads((REPORTS / variant / "dashboard.json").read_text(encoding="utf-8"))


def counts(panel: Panel) -> dict[str, int]:
    """`increase` estimates the growth up to the edges of the time range, so a count of 2 is shown as 2.04, say."""
    return {name: round(value) for name, value in panel.items()}


def test_tc714_every_panel_shows_what_really_happened() -> None:
    shown = panels(HEALTHY)
    assert counts(shown[ORDERS]) == TRUE_ORDERS
    assert counts(shown[PAYMENTS]) == TRUE_PAYMENTS
    assert shown[FAILED]["failed"] == pytest.approx(0.5, abs=0.02)
    # The timeouts ended after one second, and the next limit of the histogram is 2.5 s
    assert 1 < shown[TIME]["p95"] <= 2.5
    assert counts(shown[NOT_COUNTED]) == {"missing": 0}


def test_tc715_nobody_is_charged_without_an_order() -> None:
    """Both timeouts were authorized after the checkout had given up, and both were refunded."""
    assert counts(panels(HEALTHY)[CHARGED]) == {"charged": 0}
    # A paid order that is not counted looks like a customer who paid for nothing
    assert counts(panels("late-counter")[CHARGED]) == {"charged": 1}


def test_tc716_a_missing_metric_makes_the_dashboard_look_perfect() -> None:
    """Half of the orders failed and the panel says 0 %. Only the comparison with the requests gives it away."""
    shown = panels("missing-metric")
    assert counts(shown[ORDERS]) == TRUE_ORDERS | {"payment_timeout": 0, "payment_unavailable": 0}
    assert shown[FAILED] == {"failed": 0}
    assert counts(shown[NOT_COUNTED]) == {"missing": 3}


def test_tc717_a_counter_without_a_zero_hides_all_first_events() -> None:
    """Six orders, and the panel shows one."""
    assert {name: n for name, n in counts(panels("late-counter")[ORDERS]).items() if n} == {"payment_timeout": 1}


def test_tc718_coarse_buckets_show_a_wrong_time() -> None:
    """The first limit above 0 is 5 s, so every order counts as "up to 5 s" and the estimate is close to that."""
    shown = panels("coarse-buckets")
    assert shown[TIME]["p95"] == pytest.approx(4.75, abs=0.01)
    # Everything else is right, so nothing on the dashboard hints at the mistake
    assert counts(shown[ORDERS]) == TRUE_ORDERS


def test_every_panel_is_checked() -> None:
    for variant in VARIANTS:
        assert set(panels(variant)) == {ORDERS, PAYMENTS, FAILED, CHARGED, TIME, NOT_COUNTED}, variant
