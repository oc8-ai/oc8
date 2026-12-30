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


#: What the two buttons of oc8 say, in the languages it ships, as `_bare` leaves it.
_OURS = frozenset(
    (
        "approve approved reject rejected decline declined deny denied "
        "freigeben freigegeben genehmigen genehmigt ablehnen abgelehnt "
        "zurückweisen zurückgewiesen verweigern verweigert"
    ).split()
)
#: A longer label is shortened by a phone.
_MAX_LABEL = 64


def _bare(label: str) -> str:
    """Its letters and digits alone, in one case, whether `clean` was here before or not."""
    label = re.sub(r"\[U\+[0-9A-F]{4,6}\]", "", label)
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", label).casefold())
    return "".join(char for char in folded if unicodedata.category(char)[0] in "LN")


def _mixes_scripts(bare: str) -> bool:
    """A Cyrillic letter in a Latin word looks like the Latin one."""
    scripts = {unicodedata.name(char, "").split(" ")[0] for char in bare}
    return len(scripts & {"LATIN", "CYRILLIC", "GREEK"}) > 1


def button_options(options: Sequence[NoticeOption]) -> tuple[NoticeOption, ...]:
    """The answers that may be a button, on every channel. Not one that reads like oc8's own
    buttons or like another answer of the card, that says nothing in letters or digits, or
    that a phone would shorten. Such an answer is given in oc8; the text names all of them."""
    bare = [_bare(option.label) for option in options]
    often = Counter(bare)
    return tuple(
        option
        for option, word in zip(options, bare, strict=True)
        if word
        and word not in _OURS
        and often[word] == 1
        and not _mixes_scripts(word)
        and len(option.label) <= _MAX_LABEL
    )


__all__ = ["button_options", "clean", "free_text", "one_line", "visible"]
