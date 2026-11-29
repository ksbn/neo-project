"""Predicted passes scored by the anomaly rules: an early warning, before the pass happens."""

from __future__ import annotations

from collections.abc import Iterable

from planetary_defense.domain.anomaly_rules import Rule, evaluate
from planetary_defense.domain.models import AnomalyAlert, UpcomingApproach


def score_upcoming(passes: Iterable[UpcomingApproach], rules: Iterable[Rule]) -> list[AnomalyAlert]:
    """The alerts the anomaly rules raise for predicted passes."""
    return evaluate((p.observation() for p in passes), rules)
