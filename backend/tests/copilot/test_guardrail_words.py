"""The words a rule suggestion reads in, German and English."""

from __future__ import annotations

from oc8.copilot.guardrail_words import suggestion_words


def test_suggestion_words_always() -> None:
    out = suggestion_words(
        pattern="always", change="new_rule", bound=None, old_bound=None, value_kind="eur"
    )
    assert out == {"de": "Künftig selbstständig", "en": "From now on on its own"}


def test_suggestion_words_up_to_in_both_languages() -> None:
    out = suggestion_words(
        pattern="up_to", change="new_rule", bound=1900.0, old_bound=None, value_kind="eur"
    )
    assert out["de"] == "Künftig bis 1.900 € selbstständig, darüber mit Freigabe"
    assert out["en"] == "From now on on its own up to €1,900, above that with approval"


def test_suggestion_words_plain_number_for_a_record_field() -> None:
    out = suggestion_words(
        pattern="up_to", change="new_rule", bound=1900, old_bound=None, value_kind="number"
    )
    assert out["de"] == "Künftig bis 1.900 selbstständig, darüber mit Freigabe"
    assert out["en"] == "From now on on its own up to 1,900, above that with approval"


def test_suggestion_words_raise_old_to_new() -> None:
    out = suggestion_words(
        pattern="up_to", change="raise_bound", bound=1900, old_bound=500, value_kind="eur"
    )
    assert out["de"] == "Grenze von 500 € auf 1.900 € anheben"
    assert out["en"] == "Raise the limit from €500 to €1,900"


def test_suggestion_words_keep_decimals() -> None:
    out = suggestion_words(
        pattern="up_to", change="new_rule", bound=1.5, old_bound=None, value_kind="number"
    )
    assert out["de"].startswith("Künftig bis 1,5 ")
    assert out["en"].startswith("From now on on its own up to 1.5,")


def test_suggestion_words_domains() -> None:
    assert suggestion_words(
        pattern="domains",
        change="new_rule",
        bound=None,
        old_bound=None,
        value_kind="number",
        domains=["kunde.de", "partner.de"],
    ) == {
        "de": "Künftig an @kunde.de und @partner.de selbstständig, an alle anderen mit Freigabe",
        "en": "From now on on its own to @kunde.de and @partner.de, to everyone else with approval",
    }


def test_suggestion_words_one_domain() -> None:
    out = suggestion_words(
        pattern="domains",
        change="new_rule",
        bound=None,
        old_bound=None,
        value_kind="number",
        domains=["partner.de"],
    )
    assert out == {
        "de": "Künftig an @partner.de selbstständig, an alle anderen mit Freigabe",
        "en": "From now on on its own to @partner.de, to everyone else with approval",
    }


def test_suggestion_words_three_domains() -> None:
    out = suggestion_words(
        pattern="domains",
        change="new_rule",
        bound=None,
        old_bound=None,
        value_kind="number",
        domains=["a.de", "b.de", "c.de"],
    )
    assert out["de"].startswith("Künftig an @a.de, @b.de und @c.de selbstständig")
    assert out["en"].startswith("From now on on its own to @a.de, @b.de and @c.de,")
