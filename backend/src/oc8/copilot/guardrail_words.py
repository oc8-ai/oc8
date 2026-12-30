"""The words the Copilot's card shows for why a rule or an own action is not
✅ yet, in German and English: plain language, no codes.

`reason_words(detail)` words a check's `detail.reason`, with what went
wrong in detail -- an own action's `problem` at its `path`
(`own_actions.check`), a test's `failure` (`status.TEST_FAILURES`). A
reason without words here (an unread text, say) is worded by the card
itself. Pure: no database, no model.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from oc8.runtime.fencing import one_line

#: Why a rule or an own action is not ✅ yet, in plain words for the card
#: (German, English); `reason_words` adds the detail. `{path}` is the match
#: path an own-action problem names.
REASON_WORDS: Final[dict[str, tuple[str, str]]] = {
    "unknown_own_action": (
        "Die Regel nennt eine eigene Aktion, die es nicht gibt",
        "The rule names an own action that does not exist",
    ),
    "match_not_in_schema": (
        "Die eigene Aktion kann so nie erkannt werden",
        "The own action can never be recognised like this",
    ),
    "read_tool_not_declared": (
        "Mit dieser Aktion liest die Verbindung keine Datensätze",
        "The connection does not read records with this action",
    ),
    "check_path_not_declared": (
        "So liest die Verbindung den Datensatz nicht",
        "This is not how the connection reads the record",
    ),
    "record_path_mismatch": (
        "Feld und Datensatz-Nummer stammen nicht aus demselben Datensatz",
        "The field and the record number do not come from the same record",
    ),
    "check_path_unguarded": (
        "Die Regel könnte einen anderen Datensatz lesen als den, um den es im Aufruf geht",
        "The rule could read a different record than the one the call is about",
    ),
    "read_tool_not_offered": (
        "Die Leseaktion gibt es bei dieser Verbindung nicht, oder sie tut mehr als lesen",
        "That read action is not offered on this connection, or it does more than read",
    ),
    "record_scope_unsupported": (
        "Ein Feld aus dem Datensatz geht nur bei genau einer Aktion",
        "A field of the record only works for exactly one action",
    ),
    "recipients_scope_unsupported": (
        "Eine Bedingung auf alle Empfänger geht nur bei genau einer Aktion",
        "A condition on every recipient only works for exactly one action",
    ),
    "recipients_undeclared": (
        "Bei dieser Aktion ist nicht angegeben, wo ihre Empfänger stehen: eine Regel, "
        "die für bestimmte Empfänger lockert, kann hier nie greifen",
        "This action does not declare where its recipients are: a rule that loosens for "
        "certain recipients can never apply here",
    ),
    "test_pending": (
        "Wird getestet … an einem echten Datensatz; bis dahin braucht es eine Freigabe",
        "Being tested … on a real record; until then it needs approval",
    ),
    "test_failed": (
        "Der Test an einem echten Datensatz hat nicht geklappt",
        "The test on a real record did not work",
    ),
    "schema_unknown": (
        "Wird noch geprüft: oc8 kennt die Felder dieser Aktion gerade nicht",
        "Still being checked: oc8 does not know this action's fields right now",
    ),
    "catalog_unknown": (
        "Wird noch geprüft: oc8 kennt die Aktionen dieser Verbindung gerade nicht",
        "Still being checked: oc8 does not know this connection's actions right now",
    ),
    "limit_scope_unsupported": (
        "Eine Höchstzahl geht nur für eine Verbindung oder eine ihrer Aktionen, nicht "
        "für eine Art von Aktionen oder eine eigene Aktion",
        "A maximum count only works for a connection or one of its actions, not for a "
        "kind of action or an own action",
    ),
    "kind_not_of_tool": (
        "Gilt nie: Die Aktion ist nicht von der Art, die die Regel nennt",
        "Never applies: the action is not of the kind the rule names",
    ),
}
#: Why an own action can never be recognised (`match_not_in_schema`'s
#: `problem`).
MATCH_PROBLEM_WORDS: Final[dict[str, tuple[str, str]]] = {
    "not_declared": (
        "Die Aktion kennt kein Feld „{path}“",
        "The action has no field “{path}”",
    ),
    "through_list": (
        "„{path}“ führt durch eine Liste, das erkennt oc8 nicht sicher",
        "“{path}” goes through a list, which oc8 cannot recognise safely",
    ),
    "not_an_object": (
        "„{path}“ führt in ein Feld, das keine Unterfelder hat",
        "“{path}” leads into a field that has no sub-fields",
    ),
    "not_in_enum": (
        "Der Wert für „{path}“ ist keiner der erlaubten Werte",
        "The value for “{path}” is not one of the allowed values",
    ),
    "wrong_type": (
        "Der Wert für „{path}“ hat die falsche Art, etwa Text statt Zahl",
        "The value for “{path}” is the wrong kind, for example text instead of a number",
    ),
    "overlapping_paths": (
        "„{path}“ liegt unter einem anderen Feld der Aktion; beides zugleich kommt nie vor",
        "“{path}” lies under another field of the action; a call never has both",
    ),
}
#: Why a test on a real record did not work (`test_failed`'s `failure`):
#: exactly `status.TEST_FAILURES`. A timeout is no failure -- the rule stays
#: pending and is tested again -- so it has no words here.
TEST_FAILURE_WORDS: Final[dict[str, tuple[str, str]]] = {
    "entity_from_call": (
        "welche Datensatz-Art gelesen wird, steht erst im Aufruf: "
        "gib beim erneuten Testen eine an, z. B. account.move",
        "the kind of record read is only known from each call: "
        "name one when you test again, e.g. account.move",
    ),
    "incomplete": (
        "der Test hat nicht jede Bedingung geprüft",
        "the test did not cover every condition",
    ),
    "no_example": ("es wurde kein Beispiel-Datensatz gefunden", "no example record was found"),
    "refused": ("die Verbindung hat das Lesen abgelehnt", "the connection refused the read"),
    "personal_login": (
        "der Agent liest mit dem eigenen Login der jeweiligen Person, also gibt es keinen "
        "einen Login zum Testen",
        "the agent reads with each person's own login, so there is no single login to test with",
    ),
    "no_data_access": (
        "wer den Test gestartet hat, darf diese Daten im System nicht sehen",
        "whoever started the test may not see this data in the system",
    ),
    "missing": ("das Feld fehlt im Datensatz", "the field is missing from the record"),
    "type": (
        "das Feld hat eine andere Art als die Regel",
        "the field is a different kind than the rule's",
    ),
    "ambiguous": ("die Antwort war nicht eindeutig", "the answer was not clear"),
    "id_mismatch": ("die Antwort war ein anderer Datensatz", "the answer was a different record"),
}


def reason_words(detail: Mapping[str, Any]) -> dict[str, str] | None:
    """`detail.reason` in plain German and English words for the card, with
    what went wrong in detail (an own action's `problem` at its `path`, a
    test's `failure`); None for a reason without words here (the card words
    those itself)."""
    reason = detail.get("reason")
    if not isinstance(reason, str) or reason not in REASON_WORDS:
        return None
    de, en = REASON_WORDS[reason]
    problem = detail.get("problem")
    if reason == "match_not_in_schema" and isinstance(problem, str):
        found = MATCH_PROBLEM_WORDS.get(problem)
        if found is not None:
            path = one_line(str(detail.get("path") or ""), 120)
            de = f"{de}: {found[0].format(path=path)}"
            en = f"{en}: {found[1].format(path=path)}"
    failure = detail.get("failure")
    if reason == "test_failed" and isinstance(failure, str):
        said = TEST_FAILURE_WORDS.get(failure)
        if said is not None:
            de, en = f"{de}: {said[0]}", f"{en}: {said[1]}"
    return {"de": de, "en": en}


def _number(value: float, *, lang: str, eur: bool) -> str:
    """A bound as a person reads it: grouped, at most two decimals, "€" only
    for an amount (German "1.900 €", English "€1,900")."""
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    if lang == "de":
        text = text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")
        return f"{text} €" if eur else text
    return f"€{text}" if eur else text


def _joined(domains: Sequence[str], last: str) -> str:
    """`@a.de`, `@a.de und @b.de`, `@a.de, @b.de und @c.de`."""
    named = [f"@{d}" for d in domains]
    if len(named) == 1:
        return named[0]
    return f"{', '.join(named[:-1])} {last} {named[-1]}"


def suggestion_words(
    *,
    pattern: str,
    change: str,
    bound: float | None,
    old_bound: float | None,
    value_kind: str,
    domains: Sequence[str] = (),
) -> dict[str, str]:
    """What an open rule suggestion would do, in German and English. The
    bound is the rule's own number (the person sees it as a rule value);
    never the approved or rejected values behind it. A "domains" suggestion
    names its proposed domains (`@`-prefixed), never an address (D1)."""
    if pattern == "domains" and domains:
        return {
            "de": (
                f"Künftig an {_joined(domains, 'und')} selbstständig, an alle anderen mit Freigabe"
            ),
            "en": (
                f"From now on on its own to {_joined(domains, 'and')}, "
                "to everyone else with approval"
            ),
        }
    eur = value_kind == "eur"
    if pattern != "up_to" or bound is None:
        return {"de": "Künftig selbstständig", "en": "From now on on its own"}
    if change == "raise_bound" and old_bound is not None:
        return {
            "de": (
                f"Grenze von {_number(old_bound, lang='de', eur=eur)} "
                f"auf {_number(bound, lang='de', eur=eur)} anheben"
            ),
            "en": (
                f"Raise the limit from {_number(old_bound, lang='en', eur=eur)} "
                f"to {_number(bound, lang='en', eur=eur)}"
            ),
        }
    return {
        "de": (
            f"Künftig bis {_number(bound, lang='de', eur=eur)} selbstständig, darüber mit Freigabe"
        ),
        "en": (
            f"From now on on its own up to {_number(bound, lang='en', eur=eur)}, "
            "above that with approval"
        ),
    }


def words_json() -> dict[str, dict[str, dict[str, str]]]:
    """Every map of this module as the browser's copy keeps it
    (`frontend/src/lib/guardrail-words.json`): code -> {de, en}."""
    maps = {
        "reason": REASON_WORDS,
        "match_problem": MATCH_PROBLEM_WORDS,
        "test_failure": TEST_FAILURE_WORDS,
    }
    return {
        name: {code: {"de": de, "en": en} for code, (de, en) in words.items()}
        for name, words in maps.items()
    }


if __name__ == "__main__":  # pragma: no cover - regenerates the browser's copy
    import json
    import sys

    json.dump(words_json(), sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")
