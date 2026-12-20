"""Finds personal data and credentials in telemetry values."""

from __future__ import annotations

import re
from collections.abc import Callable

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_BEARER = re.compile(r"\bbearer\s+[\w.~+/-]{8,}", re.IGNORECASE)
# 13 to 19 digits, optionally grouped with spaces or dashes, and not part of a longer number or hex id
_CARD = re.compile(r"(?<![0-9A-Za-z])\d(?:[ -]?\d){12,18}(?![0-9A-Za-z])")


def has_card_number(text: str) -> bool:
    """A digit run with a valid check digit. Without that test, timestamps and counters would be reported."""
    return any(_luhn([int(c) for c in match.group() if c.isdigit()]) for match in _CARD.finditer(text))


def _luhn(digits: list[int]) -> bool:
    doubled = [sum(divmod(digit * 2, 10)) for digit in digits[-2::-2]]
    return (sum(digits[-1::-2]) + sum(doubled)) % 10 == 0


DETECTORS: dict[str, Callable[[str], bool]] = {
    "card-number": has_card_number,
    "email-address": lambda text: _EMAIL.search(text) is not None,
    "bearer-token": lambda text: _BEARER.search(text) is not None,
}
