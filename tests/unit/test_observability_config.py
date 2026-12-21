"""P8-04: the dashboards and alert rules only use metrics the application exports.

A renamed metric would otherwise leave a panel empty or an alert that can never fire, with
nothing failing.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from prometheus_client import REGISTRY

import nexusai.observability.metrics  # noqa: F401  (registers the metrics)

ROOT = Path(__file__).resolve().parents[2] / "infra/observability"
DASHBOARDS = sorted((ROOT / "grafana/dashboards").glob("*.json"))
NAME = re.compile(r"\bnexusai_[a-z_]+")


def exported() -> set[str]:
    """Series names by metric type. Samples alone would miss a labelled metric not used yet."""
    by_type = {
        "counter": ("_total",),
        "histogram": ("_bucket", "_count", "_sum"),
        "gauge": ("",),
    }
    return {
        f"{metric.name}{suffix}"
        for metric in REGISTRY.collect()
        for suffix in by_type.get(metric.type, ("",))
    }


def referenced(text: str) -> set[str]:
    return set(NAME.findall(text))


def test_there_are_four_dashboards() -> None:
    assert [p.stem for p in DASHBOARDS] == ["agents-cost", "api-health", "rag", "workers-security"]


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.stem)
def test_every_dashboard_query_uses_an_exported_metric(path: Path) -> None:
    dashboard = json.loads(path.read_text())
    exprs = [t["expr"] for panel in dashboard["panels"] for t in panel["targets"]]

    assert exprs
    missing = {n for e in exprs for n in referenced(e)} - exported()
    assert not missing, missing


def test_every_alert_uses_an_exported_metric() -> None:
    rules = (ROOT / "prometheus/alerts.yml").read_text()

    assert len(re.findall(r"^\s+- alert: ", rules, re.M)) == 10
    missing = referenced(rules) - exported()
    assert not missing, missing


def test_dashboards_query_the_provisioned_datasource() -> None:
    datasource = (ROOT / "grafana/provisioning/datasources/prometheus.yml").read_text()
    uid = re.search(r"uid: (\S+)", datasource)
    assert uid is not None

    for path in DASHBOARDS:
        panels = json.loads(path.read_text())["panels"]
        assert {p["datasource"]["uid"] for p in panels} == {uid.group(1)}
