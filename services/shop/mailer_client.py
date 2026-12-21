"""How the checkout talks to the mailer service."""

from __future__ import annotations

import requests


class MailerClient:
    """Raises requests.RequestException when the mailer cannot be reached or fails; the caller decides what follows."""

    def __init__(self, url: str) -> None:
        self.url = url
        # A session of its own: the payment calls stay apart, also when a test replaces them
        self.session = requests.Session()

    def remember(self, order_id: str, email: str) -> None:
        """Hands the address over for the email at the end of the order."""
        answer = self.session.post(f"{self.url}/contacts", json={"order_id": order_id, "email": email}, timeout=1)
        answer.raise_for_status()

    def send(self, order_id: str, kind: str) -> bool:
        """Asks for the email of the order. False when the mailer has no address for it: it can never be sent."""
        answer = self.session.post(f"{self.url}/emails", json={"order_id": order_id, "kind": kind}, timeout=2)
        if answer.status_code == 404:
            return False
        answer.raise_for_status()
        return True
