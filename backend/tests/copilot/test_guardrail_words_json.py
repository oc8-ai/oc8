"""The browser words reason codes with a copy of the server's words
(`frontend/src/lib/guardrail-words.json`); it must say exactly what
`copilot.guardrail_words` says. Regenerate it with
`python -m oc8.copilot.guardrail_words > frontend/src/lib/guardrail-words.json`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from oc8.copilot.guardrail_words import words_json

COPY = Path(__file__).resolve().parents[3] / "frontend" / "src" / "lib" / "guardrail-words.json"


def test_words_json_covers_every_map() -> None:
    out = words_json()
    assert set(out) == {"reason", "match_problem", "test_failure"}
    assert out["test_failure"]["entity_from_call"]["de"].startswith("welche Datensatz-Art")
    assert out["reason"]["test_pending"]["en"].startswith("Being tested")


def test_the_browsers_copy_matches_the_module() -> None:
    if not COPY.exists():
        pytest.skip("no frontend next to this backend")
    assert json.loads(COPY.read_text(encoding="utf-8")) == words_json()
