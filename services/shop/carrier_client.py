"""How the shipping service talks to the carrier."""

from __future__ import annotations

import requests


class CarrierClient:
    """Raises requests.RequestException when the carrier cannot be reached or fails: the order stays in the queue."""

    def __init__(self, url: str, timeout: float = 5) -> None:
        self.url = url
        self.timeout = timeout
        self.session = requests.Session()

    def ship(self, order_id: str) -> bool:
        """Hands the order over. True when the carrier created its parcel now, False when it had one already."""
        answer = self.session.post(f"{self.url}/parcels", json={"order_id": order_id}, timeout=self.timeout)
        answer.raise_for_status()
        return answer.status_code == 201
