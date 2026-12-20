"""Reads the dashboard as a person would see it: asks Grafana for the data behind every panel.

The queries go through Grafana, not straight to Prometheus. So the test also covers that the dashboard file loads, that
its data source exists, and that Grafana fills in variables such as $__range.
"""

from __future__ import annotations

import json
import math
import time
import urllib.request
from typing import Any

from run_stack import get_json

DASHBOARD = "checkout"
LIMIT_SECONDS = 60

# The legend of each series -> its value; a panel without data is an empty dict
Panel = dict[str, float]


def load_dashboard(grafana: str) -> dict[str, Any]:
    """The dashboard as Grafana loaded it. Grafana imports the file shortly after it has started."""
    deadline = time.monotonic() + LIMIT_SECONDS
    while True:
        answer = get_json(f"{grafana}/api/dashboards/uid/{DASHBOARD}")
        if "dashboard" in answer:
            return answer["dashboard"]
        if time.monotonic() > deadline:
            raise RuntimeError(f"Grafana did not load the dashboard {DASHBOARD!r}: {answer}")
        time.sleep(0.5)


def read_dashboard(grafana: str) -> dict[str, Panel]:
    """Panel title -> the values it shows now."""
    dashboard = load_dashboard(grafana)
    return {panel["title"]: read_panel(grafana, panel, dashboard["time"]) for panel in dashboard["panels"]}


def read_panel(grafana: str, panel: dict[str, Any], window: dict[str, str]) -> Panel:
    """Sends the panel's queries the way the browser does, with the dashboard's own time range."""
    queries = [{"datasource": panel["datasource"], "intervalMs": 1000, **target} for target in panel["targets"]]
    request = urllib.request.Request(
        f"{grafana}/api/ds/query",
        data=json.dumps({"queries": queries, **window}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        answers = json.loads(response.read())["results"]
    values: Panel = {}
    for answer in answers.values():
        if "error" in answer:
            raise RuntimeError(f"Panel {panel['title']!r}: {answer['error']}")
        for frame in answer["frames"]:
            # One frame per series: a time column and a value column
            for field, column in zip(frame["schema"]["fields"], frame["data"]["values"], strict=True):
                if field["type"] == "number" and column and is_number(column[-1]):
                    values[field["config"]["displayNameFromDS"]] = float(column[-1])
    return values


def is_number(value: object) -> bool:
    """Prometheus answers NaN for 0 divided by 0; Grafana shows such a panel as empty."""
    return isinstance(value, int | float) and math.isfinite(value)
