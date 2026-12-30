"""The words of an approval as a messenger shows them.

What a request would do is text from outside: from a model, a mail, a record. Somebody
approves on a phone what they read there, so it has to read as what it is. Nothing in it
may hide, turn the reading direction or look like a line or a button of oc8.

One place for all channels: core calls `clean` before a notice goes to any of them, and
the capas ask `button_options` which answers may be a button.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace

from oc8.channels.notice import ApprovalNotice, NoticeOption

_ZWNJ, _ZWJ, _VS15, _VS16 = "\u200c", "\u200d", "\ufe0e", "\ufe0f"

#: Drawn as nothing though Unicode counts them as letters, marks or signs.
_BLANK = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0")
#: Scripts that write with joiners: Arabic to Thaana, the Indic ones, Myanmar, Khmer,
#: Mongolian, and the presentation forms of Arabic.
_JOINING = re.compile("[\u0600-\u0dff\u1000-\u109f\u1780-\u18af\ufb50-\ufdff\ufe70-\ufefc]")
#: Emoji that Unicode does not count as a sign.
_ALSO_EMOJI = frozenset("\u2139\u3030\u203c\u2049")
#: The flags of England, Scotland and Wales end in letters nobody sees.
_FLAG = re.compile(
    "\U0001f3f4\U000e0067\U000e0062(?:\U000e0065\U000e006e\U000e0067"
    "|\U000e0073\U000e0063\U000e0074|\U000e0077\U000e006c\U000e0073)\U000e007f"
)

#: What stands at the start of every line of a value of ours, and what looks like it.
_BARS = (
    "|\u00a6\u2016\u2223\u2225\u2502\u2503\u2551\u254e\u254f\u2506\u2507\u250a\u250b"
    "\u257d\u257f\u258f\u258e\u258d\u258c\u258b\u258a\u2589\u2588\u2590\u2595\u2758\u2759"
    "\u275a\u01c0\u01c1\u239f\u239c\u23a2\u23a5\u23aa\u23b8\u23b9\u23d0\u23f8\u2f01\u3021"
    "\uff5c\uffe4\uffe8\u4e28\u3163\u1175"
)
_BAR_FIRST = re.compile(rf"^(?=[^\S\n]*[{re.escape(_BARS)}])", re.MULTILINE)


def _is_emoji(char: str) -> bool:
    return unicodedata.category(char) in ("So", "Sk", "Sm") or char in _ALSO_EMOJI


def _belongs(char: str, before: str, after: str) -> bool:
    """Whether an invisible character does here what it is made for."""
    if char == _ZWJ and before and after and _is_emoji(after):
        return _is_emoji(before) or before == _VS16
    if char in (_ZWJ, _ZWNJ):
        return bool(before and _JOINING.match(before))
    if char in (_VS15, _VS16):
        keycap = before and before in "0123456789#*" and after == "\u20e3"
        return bool(before and (keycap or _is_emoji(before)))
    # Which of the forms of a Chinese character is meant.
    return bool(before) and unicodedata.name(before, "").startswith("CJK ")


def _is_invisible(char: str) -> bool:
    return (
        char in _BLANK
        or unicodedata.category(char) in ("Cc", "Cf", "Co", "Cs", "Zl", "Zp")
        or "\ufe00" <= char <= "\ufe0f"
        or "\U000e0100" <= char <= "\U000e01ef"
    )


def visible(text: str) -> str:
    """`text` with everything in it to be seen: a character that is drawn as nothing or
    turns the direction stands there as `[U+202E]`. Joiners stay inside an emoji and in the
    scripts that need them. Line breaks and tabs stay; every line break is one `\\n`."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    at = 0
    while at < len(text):
        char = text[at]
        if flag := _FLAG.match(text, at):
            out.append(flag.group(0))
            at = flag.end()
            continue
        if char in "\n\t" or not _is_invisible(char):
            out.append(char)
        elif _belongs(char, text[at - 1] if at else "", text[at + 1 : at + 2]):
            out.append(char)
        else:
            out.append(f"[U+{ord(char):04X}]")
        at += 1
    return "".join(out)


def one_line(text: str) -> str:
    """For a title, a label or a link: `visible`, and nothing of it on a line of its own."""
    return " ".join(visible(text).split())


def free_text(text: str) -> str:
    """For what somebody wrote in words: `visible`, and no line begins like one of a field."""
    return _BAR_FIRST.sub("· ", visible(text))


def clean(notice: ApprovalNotice) -> ApprovalNotice:
    """`notice` as every channel may show it. Applied twice it changes nothing more."""
    return replace(
        notice,
        title=free_text(one_line(notice.title)),
        detail=free_text(notice.detail),
        amount_text=free_text(one_line(notice.amount_text)),
        options=tuple(
            replace(option, label=one_line(option.label), detail=visible(option.detail))
            for option in notice.options
        ),
        fields=tuple(
            replace(field, label=free_text(one_line(field.label)), value=visible(field.value))
            for field in notice.fields
        ),
        hint=free_text(notice.hint),
        record_url=one_line(notice.record_url),
        hint_url=one_line(notice.hint_url),
        open_url=one_line(notice.open_url),
    )


#: What the two buttons of oc8 say, in every language it ships (`i18n/*.po`), and words that
#: mean the same.
_OUR_WORDS = (
    "approve approved reject rejected decline declined deny denied "
    "zustimmen zugestimmt freigeben freigegeben genehmigen genehmigt "
    "ablehnen abgelehnt zurückweisen zurueckweisen zurückgewiesen verweigern verweigert "
    "godkend godkendt afvis afvist "
    "aprobar aprobado rechazar rechazado "
    "approuver approuvé refuser refusé rejeter rejeté "
    "goedkeuren goedgekeurd afwijzen afgewezen weigeren geweigerd"
)
#: A longer label is shortened by a phone.
_MAX_LABEL = 64

#: Letters of other scripts that look like the Latin ones in those words.
_LOOKS_LIKE = {
    look: letter
    for letter, looks in {
        "a": "\u0430\u0410\u03b1\u0391",
        "b": "\u0412\u0432\u042c\u0392\u03b2",
        "c": "\u0441\u0421\u03f2\u03f9",
        "d": "\u0501\u0500\u03b4",
        "e": "\u0435\u0415\u0454\u03b5\u0395",
        "f": "\u0493\u03dd",
        "g": "\u050d",
        "h": "\u041d\u043d\u04bb\u04ba\u0397",
        "i": "\u0456\u0406\u03b9\u0399",
        "j": "\u0458\u0408\u03f3",
        "k": "\u043a\u041a\u03ba\u039a",
        "l": "\u04cf\u04c0\u4e28\u3163",
        "m": "\u043c\u041c\u039c",
        "n": "\u043f\u041f\u0438\u0418\u03b7\u039d",
        "o": "\u043e\u041e\u03bf\u039f\u03c3\u53e3\u30ed\u3147",
        "p": "\u0440\u0420\u03c1\u03a1",
        "r": "\u0433\u0413\u044f\u042f",
        "s": "\u0455\u0405\u03c2",
        "t": "\u0442\u0422\u03c4\u03a4",
        "u": "\u03c5\u0446",
        "v": "\u0475\u0474\u03bd",
        "w": "\u051d\u051c\u0448\u03c9\u0461",
        "x": "\u0445\u0425\u03c7\u03a7",
        "y": "\u0443\u0423\u04af\u03a5\u03b3",
        "z": "\u0396\u0437\u0417",
    }.items()
    for look in looks
}
#: `LATIN SMALL LETTER O WITH STROKE` is an o, a dotless i an i.
_LATIN_BASE = re.compile(r"LATIN (?:SMALL|CAPITAL) LETTER (?:DOTLESS |TURNED |REVERSED )?([A-Z])\b")
#: They look the same in many typefaces, or as a letter of another script: the Cyrillic n
#: is drawn like an H.
_ALIKE = str.maketrans("i10hu34", "llonvea")
#: Signs that stand for a letter when they stand in a word: circled and squared letters, half
#: a flag, a currency sign before a letter, a digit between two.
_SIGN_AS_LETTER = re.compile(
    "[\u24b6-\u24e9\U0001f110-\U0001f189]"
    "|(?<![\U0001f1e6-\U0001f1ff])(?:[\U0001f1e6-\U0001f1ff]{2})*[\U0001f1e6-\U0001f1ff]"
    "(?![\U0001f1e6-\U0001f1ff])"
    r"|[|!@\u00a9\u00ae\u00a2-\u00a5\u20a0-\u20bf$](?=[^\W\d_])"
    r"|(?<=[^\W\d_])\d+(?=[^\W\d_])"
)

#: The scripts a label may be written in, by the first word of Unicode's names. Any other
#: letter keeps an answer from being a button.
_SCRIPTS = frozenset(
    (
        "ARABIC ARMENIAN BENGALI BOPOMOFO CJK CYRILLIC DEVANAGARI ETHIOPIC GEORGIAN GREEK "
        "GUJARATI GURMUKHI HANGUL HEBREW HIRAGANA KANNADA KATAKANA KHMER LAO LATIN MALAYALAM "
        "MONGOLIAN MYANMAR ORIYA SINHALA SYRIAC TAMIL TELUGU THAANA THAI TIBETAN"
    ).split()
)
#: What is written together as a matter of course.
_TOGETHER = (
    frozenset(("LATIN", "CJK", "HIRAGANA", "KATAKANA", "BOPOMOFO")),
    frozenset(("LATIN", "CJK", "HANGUL")),
)


def _script_of(char: str) -> str:
    """The script of a letter, a digit or a mark on one; empty for one that is nobody's
    ordinary writing: small capitals, phonetic and mathematical letters, a lone accent."""
    name, category = unicodedata.name(char, ""), unicodedata.category(char)
    if name.startswith("LATIN "):
        usual = char < "\u0250" or "\u1e00" <= char <= "\u1eff"
        return "LATIN" if usual and category != "Lo" else ""
    if char == "\u3005":  # repeats the Chinese character before it
        return "CJK"
    if any(word in name for word in ("SMALL CAPITAL", "MATHEMATICAL", "SUBSCRIPT", "SUPERSCRIPT")):
        return ""
    if "ARABIC-INDIC DIGIT" in name:
        return "ARABIC"
    first = re.split(r"[ -]", name)[0]
    return first if first in _SCRIPTS else ""


def _is_ordinary(label: str) -> bool:
    """Whether all of a label is written in one script. Fails closed: a letter this does not
    know is one that could stand for another."""
    if _SIGN_AS_LETTER.search(_written(label)):
        return False
    scripts = {
        _script_of(char)
        for char in unicodedata.normalize("NFC", _written(label))
        if unicodedata.category(char)[0] in "LNM" and not _is_invisible(char)
        # Digits, and what makes a keycap of one.
        if char not in "0123456789\u20e3"
    }
    if "" in scripts:
        return False
    return len(scripts) <= 1 or any(scripts <= usual for usual in _TOGETHER)


def _written(label: str) -> str:
    """The label without what `visible` put there for something invisible."""
    return re.sub(r"\[U\+[0-9A-F]{4,6}\]", "", label)


def _bare(label: str) -> str:
    """Its letters, their marks and its digits alone, in one case."""
    folded = unicodedata.normalize("NFKC", _written(label)).casefold()
    return "".join(
        char
        for char in unicodedata.normalize("NFKC", folded)
        if unicodedata.category(char) in ("Mn", "Mc") or unicodedata.category(char)[0] in "LN"
        if not _is_invisible(char)
    )


def _looks(label: str) -> str:
    """What a label reads like at a glance: no accents, no strokes, and every letter as the
    Latin one it looks like."""
    out = []
    for char in unicodedata.normalize("NFKD", _written(label)):
        if unicodedata.category(char)[0] not in "LN" or _is_invisible(char):
            continue
        base = _LATIN_BASE.match(unicodedata.name(char, ""))
        out.append(_LOOKS_LIKE.get(char) or (base.group(1) if base else char).casefold())
    return "".join(out).translate(_ALIKE)


_OURS = frozenset(map(_looks, _OUR_WORDS.split()))


def button_options(options: Sequence[NoticeOption]) -> tuple[NoticeOption, ...]:
    """The answers that may be a button, on every channel. Not one that reads like oc8's own
    buttons or like another answer of the card, that says nothing in letters or digits, that
    is written in letters of several scripts, or that a phone would shorten. Such an answer
    is given in oc8; the text names all of them."""
    bare = [_bare(option.label) for option in options]
    often = Counter(bare)
    return tuple(
        option
        for option, word in zip(options, bare, strict=True)
        if word
        and often[word] == 1
        and _is_ordinary(option.label)
        and _looks(option.label) not in _OURS
        and len(option.label) <= _MAX_LABEL
    )


__all__ = ["button_options", "clean", "free_text", "one_line", "visible"]
