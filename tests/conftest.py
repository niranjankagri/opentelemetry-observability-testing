"""Shared fixtures: the contract and one recorded healthy run."""

from __future__ import annotations

from pathlib import Path

import pytest

from telemetrycheck.cli import judge
from telemetrycheck.contract import Contract
from telemetrycheck.model import JourneyRun, Snapshot

ROOT = Path(__file__).parent.parent
CONTRACT = ROOT / "contracts/checkout.toml"
# Recorded with scripts/run_stack.py; test customers and public test cards only
HEALTHY = ROOT / "tests/fixtures/healthy"


@pytest.fixture(scope="session")
def contract() -> Contract:
    return Contract.load(CONTRACT)


@pytest.fixture(scope="session")
def healthy(contract: Contract) -> Snapshot:
    return judge(contract, HEALTHY)[0]


@pytest.fixture(scope="session")
def runs(contract: Contract) -> list[JourneyRun]:
    return judge(contract, HEALTHY)[1]
