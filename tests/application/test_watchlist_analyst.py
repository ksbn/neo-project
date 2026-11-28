"""The LLM answer is untrusted text: strict schema validation, invented IDs ignored (ADR 0004)."""

from __future__ import annotations

import json

import pytest

from planetary_defense.application.watchlist_analyst import parse_reasons
from planetary_defense.domain.errors import LlmUnavailable

GOOD = "Passes inside the Moon's orbit at 25 km/s; worth tracking closely."


def answer(*items: dict) -> str:
    return json.dumps({"proposals": list(items)})


def test_valid_reasons_are_kept_and_whitespace_normalised():
    messy = "  Passes inside the Moon's orbit\n at 25 km/s; worth tracking. "
    text = answer({"neo_reference_id": "1", "reason": messy})
    assert parse_reasons(text, ["1"]) == {"1": "Passes inside the Moon's orbit at 25 km/s; worth tracking."}


def test_a_markdown_fence_around_the_json_is_tolerated():
    assert parse_reasons(f"```json\n{answer({'neo_reference_id': '1', 'reason': GOOD})}\n```", ["1"]) == {"1": GOOD}


def test_invented_ids_are_ignored_and_missing_ones_left_to_the_rules():
    text = answer({"neo_reference_id": "1", "reason": GOOD}, {"neo_reference_id": "999", "reason": GOOD})
    assert parse_reasons(text, ["1", "2"]) == {"1": GOOD}


@pytest.mark.parametrize("text", [
    "Sure! Here are the reasons...",                                          # not JSON
    '{"proposals": [{"neo_reference_id": "1"}]}',                             # missing reason
    '{"proposals": [{"neo_reference_id": "1", "reason": "too short"}]}',      # under 20 characters
    json.dumps({"proposals": [{"neo_reference_id": "1", "reason": "x" * 401}]}),  # over 400
    '{"proposals": [{"neo_reference_id": 1, "reason": "' + GOOD + '"}]}',  # id must be a string
    '{"items": []}',                                                          # wrong top-level shape
    "[]",
])
def test_anything_outside_the_schema_is_unavailable(text):
    with pytest.raises(LlmUnavailable, match="schema"):
        parse_reasons(text, ["1"])
