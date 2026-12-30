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
_ZWSP, _RLM, _ALM = "\u200b", "\u200f", "\u061c"

#: Drawn as nothing though Unicode counts them as letters, marks or signs.
_BLANK = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u180b\u180c\u180d\u180f\u2800\u3164\uffa0")
#: Scripts that write with joiners: Arabic to Thaana, the Indic ones, Myanmar, Khmer,
#: Mongolian, and the presentation forms of Arabic.
_JOINING = re.compile("[\u0600-\u0dff\u1000-\u109f\u1780-\u18af\ufb50-\ufdff\ufe70-\ufefc]")
#: They mark where a word ends, as nobody writes a space there: Thai, Lao, Myanmar, Khmer.
_WITHOUT_SPACES = re.compile("[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff]")
#: Signs outside the blocks of emoji that are drawn as one or as text.
_ALSO_EMOJI = re.compile(
    "[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u2199\u21a9\u21aa\u231a\u231b\u2328\u23cf"
    "\u23e9-\u23fa\u24c2\u25aa\u25ab\u25b6\u25c0\u25fb-\u25fe\u2934\u2935\u2b05-\u2b07\u2b1b"
    "\u2b1c\u2b50\u2b55\u3030\u303d\u3297\u3299]"
)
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
    "\uff5c\uffe4\uffe8\u4e28\u3163\u1175\ufe31\ufe33\u205e\u2e3d\U0001fb70-\U0001fb75"
)
_BAR_FIRST = re.compile(rf"^[^\S\n]*(?=[{_BARS}])", re.MULTILINE)

#: More than two empty lines, and more blanks than anybody writes: they push what follows
#: out of sight, or to the start of a line on a phone.
_EMPTY_LINES = re.compile(r"\n(?:[^\S\n]*\n){3,}")
_BLANKS = re.compile(r"[^\S\n]{21,}")
#: What newsletters fill their preview with: characters without any width that stand alone
#: between blanks, and the mark some programs put before a text.
_FILLERS = re.compile("(?<!\\S)[\u00ad\u034f\u200b\u200c\u2060\ufeff]+(?!\\S)|\\A\ufeff+")


def _is_emoji(char: str) -> bool:
    if char >= "\U0001f000":
        return unicodedata.category(char) in ("So", "Sk")
    return "\u2600" <= char <= "\u27bf" or bool(_ALSO_EMOJI.match(char))


def _is_letter_of(char: str, *directions: str) -> bool:
    return (
        unicodedata.category(char or " ")[0] == "L"
        and unicodedata.bidirectional(char) in directions
        and not _is_invisible(char)
    )


def _belongs(char: str, before: str, after: str) -> bool:
    """Whether an invisible character does here what it is made for. `before` is what is
    shown before it, so that it is judged the same way a second time."""
    if char == _ZWJ and after >= "\u2190" and _is_emoji(after):
        return before >= "\u2190" and (_is_emoji(before) or before == _VS16)
    # A mark of direction right beside a letter that has the same direction turns nothing:
    # the letter does all it would do. Anywhere else it may turn a number or a Latin word.
    if char == _RLM:
        return _is_letter_of(before, "R") or _is_letter_of(after, "R", "AL")
    if char == _ALM:
        return _is_letter_of(before, "AL") or _is_letter_of(after, "AL")
    if char == _ZWSP:
        return all(
            bool(_WITHOUT_SPACES.match(side)) and not _is_invisible(side)
            for side in (before, after)
        )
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
        # Those without a name yet are drawn as nothing, too.
        or char == "\u2065"
        or "\ufff0" <= char <= "\ufff8"
        or "\U000e0000" <= char <= "\U000e0fff"
    )


def _with_codes(text: str) -> str:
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
        elif _belongs(char, out[-1][-1] if out else "", text[at + 1 : at + 2]):
            out.append(char)
        else:
            out.append(f"[U+{ord(char):04X}]")
        at += 1
    return "".join(out)


def visible(text: str) -> str:
    """`text` with everything in it to be seen: a character that is drawn as nothing or
    turns the direction stands there as `[U+202E]`. What does its usual work stays: a joiner
    in an emoji or in a script that needs it, a mark of direction beside a letter of the
    same one. Tabs and line breaks stay, every one as `\\n`; a long run of nothing is
    `[300 line breaks]` or `[80 spaces]`. Applied twice it changes nothing more."""
    text = _EMPTY_LINES.sub(
        lambda run: f"\n[{run.group().count(chr(10))} line breaks]\n", _with_codes(text)
    )
    return _BLANKS.sub(lambda run: f"[{len(run.group())} spaces]", text)


def one_line(text: str) -> str:
    """For a title, a label or a link: `visible`, and nothing of it on a line of its own."""
    return " ".join(_with_codes(text).split())


def free_text(text: str) -> str:
    """For what somebody wrote in words: `visible`, and no line begins like one of a field.
    What only fills a blank with nothing is left out; inside a word it is shown."""
    return _BAR_FIRST.sub("· ", visible(_FILLERS.sub("", text)))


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
_LATIN_BASE = re.compile(r"LATIN (?:SMALL|CAPITAL) LETTER (?:DOTLESS )?([A-Z])\b")
#: The Latin letters without one that languages are written with: ae, oe, sharp s, eth, thorn,
#: eng and schwa.
_NO_BASE = frozenset(
    "\u00e6\u00c6\u0153\u0152\u00df\u1e9e\u00f0\u00d0\u00fe\u00de\u014b\u014a\u0259\u018f"
)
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
        known = char in _NO_BASE or _LATIN_BASE.match(name)
        return "LATIN" if usual and known and category != "Lo" else ""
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


#: Signs that say something of the number after them: "-5 %" is not "+5 %".
_BEFORE_A_NUMBER = re.compile(r"[-+<>~\u00b1\u2212\u2013\u2264\u2265](?=\s*\d)")


def _twin(label: str) -> str:
    """The same for two answers that read alike or look alike. Marks count where the look does
    not come down to Latin letters: in Hindi they are vowels."""
    looks = _looks(label)
    if not looks:
        return ""
    signs = "".join(_BEFORE_A_NUMBER.findall(_written(label)))
    signs = signs.replace("\u2212", "-").replace("\u2013", "-")
    return signs + (looks if looks.isascii() else _bare(label))


#: What every button that approves begins with. Words of a card cannot take it away, and a
#: label that begins like it, or like the button to reject, gets no button.
_APPROVES = "\u2705"
_LIKE_OURS = re.compile(
    r"\W*(?:[\u2705\u2713\u2714\u2611\U0001f5f8\u2715\u2716\u274c]"
    r"|\d+\s*(?:\ufe0f?\u20e3|[^\w\s\u20a0-\u20bf$%+\u00b0(](?!\d)))"
)
#: The line of a message above its answers, and the one above what somebody wrote. The latter
#: stands last on every channel: nothing below it is said by oc8.
EACH_APPROVES = "Each of these answers approves the request:"
TEXT_OF_REQUEST = "Text of the request:"


def button_title(number: int, option: NoticeOption) -> str:
    """What stands on the button of an answer, on every channel. `number` is the one it has in
    the text, from 1. Whatever the label looks like, the button says that it approves."""
    return f"{_APPROVES} {number} \u00b7 {option.label}"


def button_options(options: Sequence[NoticeOption]) -> tuple[NoticeOption, ...]:
    """The answers that may be a button, on every channel. Not one that reads like oc8's own
    buttons or like another answer of the card, that says nothing in letters or digits, that
    is written in letters of several scripts, or that a phone would shorten. Such an answer
    is given in oc8; the text names all of them. A second line only: `button_title` is what
    keeps a button from passing for another."""
    twins = [_twin(option.label) for option in options]
    often = Counter(twins)
    return tuple(
        option
        for option, word in zip(options, twins, strict=True)
        if word
        and not _LIKE_OURS.match(_written(option.label))
        and often[word] == 1
        and _is_ordinary(option.label)
        and _looks(option.label) not in _OURS
        and len(option.label) <= _MAX_LABEL
    )


__all__ = [
    "EACH_APPROVES",
    "TEXT_OF_REQUEST",
    "button_options",
    "button_title",
    "clean",
    "free_text",
    "one_line",
    "visible",
]
