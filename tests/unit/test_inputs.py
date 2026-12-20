"""Reading the capture and the contract, the detectors, and the command line."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from telemetrycheck.cli import main
from telemetrycheck.contract import Contract
from telemetrycheck.model import InputError
from telemetrycheck.otlp import read_snapshot
from telemetrycheck.sensitive import DETECTORS
from tests.conftest import CONTRACT, HEALTHY


def metric_line(value: str, time: int, instance: str = "a", temporality: int = 2) -> str:
    """One export of a counter, as the Collector writes it."""
    point = {"asInt": value, "timeUnixNano": str(time), "attributes": []}
    metric = {"name": "orders", "sum": {"aggregationTemporality": temporality, "dataPoints": [point]}}
    attributes = [
        {"key": "service.name", "value": {"stringValue": "shop"}},
        {"key": "service.instance.id", "value": {"stringValue": instance}},
    ]
    resource = {"resource": {"attributes": attributes}, "scopeMetrics": [{"metrics": [metric]}]}
    return json.dumps({"resourceMetrics": [resource]})


def write(path: Path, *lines: str) -> Path:
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_only_the_newest_point_of_a_series_counts(tmp_path: Path) -> None:
    # Out of order on purpose: exports can arrive late
    capture = write(tmp_path / "t.jsonl", metric_line("1", 10), metric_line("3", 30), metric_line("2", 20))
    assert [point.value for point in read_snapshot(capture).metrics] == [3]


def test_two_instances_are_two_series(tmp_path: Path) -> None:
    capture = write(tmp_path / "t.jsonl", metric_line("1", 10, "a"), metric_line("4", 10, "b"))
    assert sorted(point.value for point in read_snapshot(capture).metrics) == [1, 4]


def test_every_value_type_is_read(tmp_path: Path) -> None:
    values: dict[str, Any] = {
        "text": {"stringValue": "a"},
        "number": {"intValue": "7"},
        "flag": {"boolValue": False},
        "list": {"arrayValue": {"values": [{"stringValue": "x"}, {"intValue": "1"}]}},
        "map": {"kvlistValue": {"values": [{"key": "k", "value": {"doubleValue": 1.5}}]}},
        "empty": {},
    }
    attributes = [{"key": key, "value": value} for key, value in values.items()]
    line = {"resourceSpans": [{"resource": {"attributes": attributes}, "scopeSpans": []}]}

    snapshot = read_snapshot(write(tmp_path / "t.jsonl", json.dumps(line)))

    assert snapshot.resources["unknown"] == {
        "text": "a",
        "number": 7,
        "flag": False,
        "list": ["x", 1],
        "map": {"k": 1.5},
        "empty": "",
    }


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("", "contains no telemetry"),
        ("{not json", "Cannot read telemetry"),
        ('{"resourceSpans": [{"scopeSpans": []}]}', "not OTLP JSON"),
        (metric_line("1", 10, temporality=1), "not cumulative"),
    ],
    ids=["empty", "broken", "wrong-shape", "delta-metrics"],
)
def test_unusable_telemetry_is_refused(tmp_path: Path, content: str, message: str) -> None:
    with pytest.raises(InputError, match=message):
        read_snapshot(write(tmp_path / "t.jsonl", content))


def test_missing_telemetry_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InputError, match="Cannot read telemetry"):
        read_snapshot(tmp_path / "absent.jsonl")


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("expect_status = 201", "expected_status = 201", "unknown field"),
        ('detectors = ["card-number"', 'detectors = ["card-numbers"', "unknown detectors"),
        ('parent = "checkout: checkout.charge"', 'parent = "checkout: charge"', "no span rule for"),
        ('name = "shop.payments"\nunit', 'name = "shop.payment"\nunit', "no \\[\\[metric\\]\\] definition"),
        ('name = "declined card"', 'name = "paid order"', "not unique"),
        ("[sensitive]", "[secrets]", "sensitive"),
    ],
    ids=["misspelled-field", "detector", "parent", "metric", "duplicate", "no-sensitive-section"],
)
def test_contract_mistakes_are_refused(tmp_path: Path, old: str, new: str, message: str) -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    assert old in text
    with pytest.raises(InputError, match=message):
        Contract.load(write(tmp_path / "c.toml", text.replace(old, new, 1)))


def fake(*parts: str) -> str:
    """Joins a made-up secret, so that no secret scanner reports this file."""
    return "".join(parts)


@pytest.mark.parametrize(
    ("detector", "text", "found"),
    [
        ("card-number", "card=4242424242424242", True),
        ("card-number", "4242-4242-4242-4242", True),
        ("card-number", "378282246310005", True),  # 15 digits
        ("card-number", "4242424242424243", False),  # wrong check digit
        ("card-number", "a4242424242424242", False),  # part of a hex id
        ("card-number", "424242424242", False),  # 12 digits
        ("email-address", "to jane.doe+x@mail.example.org", True),
        ("email-address", "user@localhost", False),
        ("bearer-token", "authorization: bearer eyJhbGciOi.x-y", True),
        ("bearer-token", "the bearer of this letter", False),
        ("phone-number", "call +49 (0)30 1234-5678", True),
        ("phone-number", "phone=+14155550100", True),
        ("phone-number", "030 12345678", False),  # national form: any number looks like that
        ("phone-number", "2026-12-20T10:15:30.123456+05:30", False),  # a time zone
        ("phone-number", "changed by +12345678", False),  # too short
        ("phone-number", "drift +1.2345678901", False),  # a decimal number
        ("iban", "to DE89 3704 0044 0532 0130 00 PAID", True),
        ("iban", "iban=GB82WEST12345698765432", True),
        ("iban", "DE88370400440532013000", False),  # wrong check digits
        ("iban", "DE8937040044053201300", False),  # too short for Germany
        ("iban", "XDE89370400440532013000", False),  # part of a longer id
        ("jwt", f"token={fake('eyJhbGciOiJub25lIn0', '.eyJzdWIiOiI0MiJ9', '.c2ln')}", True),
        ("jwt", "eyJhbGciOiJub25lIn0", False),  # JSON in base64, but not a token
        ("jwt", "com.example.checkout.OrderService", False),
        ("api-key", fake("AKIA", "0" * 16), True),
        ("api-key", fake("ghp", "_", "a" * 36), True),
        ("api-key", fake("github", "_pat_", "a" * 40), True),
        ("api-key", "https://pay.example/charge?key=" + fake("sk", "_live_", "a" * 24), True),
        ("api-key", fake("xoxb", "-1234567890"), True),
        ("api-key", fake("AIza", "a" * 35), True),
        ("api-key", fake("-----BEGIN RSA ", "PRIVATE KEY-----"), True),
        ("api-key", "-----BEGIN CERTIFICATE-----", False),  # public
        ("api-key", fake("task", "_test_", "0" * 24), False),
    ],
)
def test_detectors(detector: str, text: str, found: bool) -> None:
    assert DETECTORS[detector](text) is found


@pytest.mark.parametrize("detector", DETECTORS)
def test_ids_and_times_are_no_false_alarm(detector: str) -> None:
    """Telemetry consists mostly of these. A fixed seed, so a failure can be repeated."""
    rng = random.Random(720)
    for _ in range(5_000):
        uuid = str(UUID(int=rng.getrandbits(128), version=4))
        texts = (uuid, uuid.upper(), f"{rng.getrandbits(128):032x}", f"{rng.getrandbits(64):016X}")
        nanoseconds = 1_790_000_000_000_000_000 + rng.getrandbits(50)
        for text in (*texts, str(nanoseconds), str(nanoseconds // 1_000_000)):
            assert not DETECTORS[detector](text), text


def test_gate_passes_the_healthy_run(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert main([str(HEALTHY), "--contract", str(CONTRACT)]) == 0
    assert "PASSED" in capsys.readouterr().out


def test_gate_blocks_and_writes_the_job_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    telemetry = (HEALTHY / "telemetry.jsonl").read_text(encoding="utf-8")
    write(tmp_path / "telemetry.jsonl", telemetry.replace('"checkout.charge"', '"renamed"', 1))
    write(tmp_path / "journeys.json", (HEALTHY / "journeys.json").read_text(encoding="utf-8"))

    assert main([str(tmp_path), "--contract", str(CONTRACT), "--title", "Broken"]) == 1

    text = summary.read_text(encoding="utf-8")
    assert "## Broken: ❌ BLOCKED" in text and "`span-missing`" in text
    assert text.strip() == capsys.readouterr().out.strip()


@pytest.mark.parametrize("journeys", [None, "[", '[{"name": "x"}]'], ids=["missing", "broken", "wrong-shape"])
def test_gate_that_cannot_judge_returns_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], journeys: str | None
) -> None:
    write(tmp_path / "telemetry.jsonl", (HEALTHY / "telemetry.jsonl").read_text(encoding="utf-8"))
    if journeys is not None:
        write(tmp_path / "journeys.json", journeys)
    assert main([str(tmp_path), "--contract", str(CONTRACT)]) == 2
    assert "error:" in capsys.readouterr().err
