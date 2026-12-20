"""Finds personal data and credentials in telemetry values.

Every detector needs a sign that a harmless value does not have: a check digit, a fixed prefix or a fixed form. A gate
with false alarms gets switched off, so a rare miss is better than a pattern that matches any long number.
"""

from __future__ import annotations

import re
from collections.abc import Callable

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_BEARER = re.compile(r"\bbearer\s+[\w.~+/-]{8,}", re.IGNORECASE)
# 13 to 19 digits, optionally grouped with spaces or dashes, and not part of a longer number or hex id.
# Payment cards start with 2 to 6. Timestamps start with 1, and one in ten of them has a valid check digit by chance
_CARD = re.compile(r"(?<![0-9A-Za-z])[2-6](?:[ -]?\d){12,18}(?![0-9A-Za-z])")
# Only the international form. A national number such as 030 1234567 looks like any other number
_PHONE = re.compile(r"(?<![\w+])\+[1-9](?:[ ()/-]{0,2}\d){8,14}(?!\w)")
# Header and payload are JSON objects in base64, and '{"' always becomes "eyJ"
_JWT = re.compile(r"\beyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]*")
_API_KEY = re.compile(
    r"\b(?:(?:AKIA|ASIA)[0-9A-Z]{16}"  # AWS
    r"|gh[pousr]_[0-9A-Za-z]{36}|github_pat_\w{30,}"  # GitHub
    r"|[sr]k_(?:live|test)_[0-9A-Za-z]{16,}"  # Stripe
    r"|xox[abprs]-[0-9A-Za-z-]{10,}"  # Slack
    r"|AIza[\w-]{35})"  # Google
    r"|-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"
)
# The length of an IBAN is fixed per country; these are the countries of the SEPA payment area
_IBAN_LENGTHS = {
    **{"AT": 20, "BE": 16, "BG": 22, "CH": 21, "CY": 28, "CZ": 24, "DE": 22, "DK": 18, "EE": 20, "ES": 24, "FI": 18},
    **{"FR": 27, "GB": 22, "GR": 27, "HR": 21, "HU": 28, "IE": 22, "IS": 26, "IT": 27, "LI": 21, "LT": 20, "LU": 20},
    **{"LV": 21, "MC": 27, "MT": 31, "NL": 18, "NO": 15, "PL": 28, "PT": 25, "RO": 24, "SE": 24, "SI": 19, "SK": 24},
    "SM": 27,
}
_IBAN = re.compile(
    r"(?<![0-9A-Za-z])(?:"
    + "|".join(rf"{country}\d\d(?: ?[0-9A-Z]){{{length - 4}}}" for country, length in _IBAN_LENGTHS.items())
    + r")(?![0-9A-Za-z])"
)


def has_iban(text: str) -> bool:
    """An account number with the right length for its country and valid check digits."""
    return any(_mod97(match.group().replace(" ", "")) == 1 for match in _IBAN.finditer(text))


def _mod97(iban: str) -> int:
    """The check of ISO 13616: country and check digits go to the end, letters count as 10 to 35."""
    return int("".join(str(int(char, 36)) for char in iban[4:] + iban[:4])) % 97


def has_card_number(text: str) -> bool:
    """A digit run with a valid check digit. Without that test, every long number would be reported."""
    return any(_luhn([int(c) for c in match.group() if c.isdigit()]) for match in _CARD.finditer(text))


def _luhn(digits: list[int]) -> bool:
    doubled = [sum(divmod(digit * 2, 10)) for digit in digits[-2::-2]]
    return (sum(digits[-1::-2]) + sum(doubled)) % 10 == 0


DETECTORS: dict[str, Callable[[str], bool]] = {
    "card-number": has_card_number,
    "email-address": lambda text: _EMAIL.search(text) is not None,
    "phone-number": lambda text: _PHONE.search(text) is not None,
    "iban": has_iban,
    "bearer-token": lambda text: _BEARER.search(text) is not None,
    "jwt": lambda text: _JWT.search(text) is not None,
    "api-key": lambda text: _API_KEY.search(text) is not None,
}
