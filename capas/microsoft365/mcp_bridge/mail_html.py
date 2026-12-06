"""HTML for Outlook mail bodies, with the standard library only.

`sanitize_html` keeps an allow-list of tags and attributes and drops the rest:
no scripts or styles, no event handlers, links only to http, https and mailto,
and images only from a `cid:` (an inline attachment) or from a source the
caller allows, which is the quoted original's own images. An agent cannot add
a remote image (a tracking pixel) to a mail it writes.

`html_to_text` reads a body as plain text, for the model and for a signature
appended to a text mail.
"""

from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser

#: Allowed tags -> the attributes each may keep.
_ALLOWED: dict[str, frozenset[str]] = {
    **{
        tag: frozenset()
        for tag in (
            "p",
            "br",
            "div",
            "span",
            "b",
            "strong",
            "i",
            "em",
            "u",
            "ul",
            "ol",
            "li",
            "table",
            "tr",
            "thead",
            "tbody",
            "h1",
            "h2",
            "h3",
            "h4",
            "blockquote",
        )
    },
    "a": frozenset({"href", "title"}),
    "img": frozenset({"src", "alt", "width", "height"}),
    "td": frozenset({"colspan", "rowspan"}),
    "th": frozenset({"colspan", "rowspan"}),
}
_VOID = frozenset({"br", "img"})
#: Dropped together with everything inside them.
_DROP_CONTENT = frozenset(
    {
        "script",
        "style",
        "head",
        "title",
        "iframe",
        "object",
        "embed",
        "noscript",
        "template",
        "svg",
        "math",
        "textarea",
        "select",
        "frameset",
        "noembed",
    }
)
_SAFE_HREF = re.compile(r"(?i)^(?:https?://|mailto:)")
_CONTROL = re.compile(r"[\x00-\x20\x7f]")
#: Markup this module keeps: text holding none of it is not HTML.
_TAG = re.compile(
    r"<\s*/?\s*(?:" + "|".join(sorted(_ALLOWED, key=len, reverse=True)) + r")(?:\s[^>]*)?/?>",
    re.IGNORECASE,
)


def _first_of_each(attrs: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    """Each attribute once, as its first occurrence: a browser follows the
    first `href` of `<a href="x" href="y">`, so that is the one to check."""
    seen: set[str] = set()
    first: list[tuple[str, str | None]] = []
    for name, value in attrs:
        if name not in seen:
            seen.add(name)
            first.append((name, value))
    return first


class _Sanitizer(HTMLParser):
    def __init__(self, image_sources: frozenset[str]) -> None:
        super().__init__(convert_charrefs=True)
        self._images = image_sources
        self._out: list[str] = []
        self._open: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROP_CONTENT:
            self._skip += 1
            return
        if self._skip or tag not in _ALLOWED:
            return
        kept = self._attributes(tag, attrs)
        if kept is None:
            return
        rendered = "".join(f' {name}="{escape(value, quote=True)}"' for name, value in kept)
        self._out.append(f"<{tag}{rendered}>")
        if tag not in _VOID:
            self._open.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _DROP_CONTENT:
            return
        self.handle_starttag(tag, attrs)
        if tag not in _VOID and self._open and self._open[-1] == tag:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROP_CONTENT:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip or tag not in self._open:
            return
        while self._open:
            name = self._open.pop()
            self._out.append(f"</{name}>")
            if name == tag:
                break

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._out.append(escape(data, quote=False))

    def _attributes(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> list[tuple[str, str]] | None:
        """The attributes kept, or None when the element itself goes (an
        image from a source nobody allowed)."""
        allowed = _ALLOWED[tag]
        attrs = _first_of_each(attrs)
        kept: list[tuple[str, str]] = []
        for name, raw in attrs:
            value = (raw or "").strip()
            if name not in allowed:
                continue
            if name == "href" and not (_SAFE_HREF.match(value) and not _CONTROL.search(value)):
                continue
            if name == "src":
                continue
            kept.append((name, value))
        if tag == "img":
            src = next(((raw or "").strip() for name, raw in attrs if name == "src"), "")
            if not (src.lower().startswith("cid:") or (src and src in self._images)):
                return None
            kept.insert(0, ("src", src))
        return kept

    def result(self) -> str:
        self.close()
        return "".join(self._out) + "".join(f"</{tag}>" for tag in reversed(self._open))


def sanitize_html(html: str, image_sources: frozenset[str] = frozenset()) -> str:
    """`html` cut down to the allow-list. `image_sources` are the remote
    image sources that may stay (those of the quoted original)."""
    parser = _Sanitizer(image_sources)
    parser.feed(html)
    return parser.result()


class _Images(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sources: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            for name, value in attrs:
                if name == "src" and value and value.strip():
                    self.sources.add(value.strip())


def image_sources(html: str) -> frozenset[str]:
    """Every image source an HTML body shows."""
    parser = _Images()
    parser.feed(html)
    parser.close()
    return frozenset(parser.sources)


#: Attributes that hold a URL a mail links to (`[link: …]`) ...
_LINK_ATTRIBUTES = frozenset({"href", "xlink:href", "action", "formaction", "cite", "longdesc"})
#: ... or loads (`[resource: …]`).
_RESOURCE_ATTRIBUTES = frozenset({"src", "srcset", "background", "poster", "data"})
_CSS_URL = re.compile(r"""url\(\s*(['"]?)(.*?)\1\s*\)|@import\s*(['"])(.*?)\3""", re.IGNORECASE)
#: CSS this module does not read URLs out of: escapes, image functions,
#: comments (`@import/**/"x"`, `url(/*)*/x)`) and any `@import`. Such a
#: value is shown whole, as `[style: …]`.
_OPAQUE_CSS = re.compile(r"\\|image-set\(|image\(|/\*|@import", re.IGNORECASE)
#: How deep conditional comments are read; anything deeper shows as raw text.
_MAX_CONDITIONAL_DEPTH = 3
#: `<!--[if mso]>…<![endif]-->`: Outlook renders what is inside.
_CONDITIONAL = re.compile(r"^\[if[^\]]*\]>(.*?)(?:<!\[endif\])?$", re.IGNORECASE | re.DOTALL)


def _css_urls(css: str) -> list[str]:
    return [(m.group(2) or m.group(4) or "").strip() for m in _CSS_URL.finditer(css)]


def _css_targets(css: str) -> list[str]:
    shown = [f"[resource: {url}]" for url in _css_urls(css) if url]
    if _OPAQUE_CSS.search(css):
        shown.append(f"[style: {' '.join(css.split())}]")
    return shown


def _srcset_urls(value: str) -> list[str]:
    return [part.split()[0] for part in value.split(",") if part.split()]


class _Text(HTMLParser):
    _BLOCKS = frozenset(
        {
            "p",
            "div",
            "br",
            "li",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "table",
            "hr",
            "blockquote",
        }
    )
    _SKIP = frozenset({"script", "style", "head", "title"})
    #: With `targets`, text in head and title shows too: a mail client may
    #: render it, and a stray `<head><p>` must not hide words.
    _SKIP_TARGETS = frozenset({"script", "style"})

    def __init__(self, targets: bool = False, depth: int = 0) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._style = 0
        self._targets = targets
        self._depth = depth

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._targets:
            # At the start tag, from every element (even one whose text is
            # not shown): an element never closed cannot hide its target.
            self._show_targets(tag, attrs)
        if tag == "style":
            self._style += 1
        if tag in self._skipped():
            self._skip += 1
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._targets:
            self._show_targets(tag, attrs)
        if tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._style = max(0, self._style - 1)
        if tag in self._skipped():
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._targets and self._style:
            self.parts.extend(_css_targets(data))
        if not self._skip:
            self.parts.append(data)

    def _skipped(self) -> frozenset[str]:
        return self._SKIP_TARGETS if self._targets else self._SKIP

    def handle_comment(self, data: str) -> None:
        """A conditional comment's content, read like the rest of the mail."""
        if not self._targets:
            return
        found = _CONDITIONAL.match(data.strip())
        if found is None:
            return
        if self._depth >= _MAX_CONDITIONAL_DEPTH:
            # Nested past any real mail: shown as it is, never parsed deeper.
            self.parts.append(f"[style: {' '.join(found.group(1).split())}]")
            return
        inner = _Text(targets=True, depth=self._depth + 1)
        inner.feed(found.group(1))
        inner.close()
        self.parts.extend(inner.parts)

    def _show_targets(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        first = _first_of_each(attrs)
        refresh = any(
            name == "http-equiv" and (value or "").strip().lower() == "refresh"
            for name, value in first
        )
        for name, raw in first:
            value = (raw or "").strip()
            if not value:
                continue
            if tag == "meta" and refresh and name == "content":
                self.parts.append(f"[link: {value}]")
            elif name == "srcdoc":
                self.parts.append(f"[resource: {' '.join(value.split())}]")
            elif name in _LINK_ATTRIBUTES and tag != "link":
                self.parts.append(f"[link: {value}]")
            elif name in _LINK_ATTRIBUTES or name in _RESOURCE_ATTRIBUTES:
                urls = _srcset_urls(value) if name == "srcset" else [value]
                self.parts.extend(f"[resource: {url}]" for url in urls)
            elif name == "style":
                self.parts.extend(_css_targets(value))


def html_to_text(html: str, targets: bool = False) -> str:
    """`html` as plain text.

    With `targets`, every URL the mail links to or loads is shown where its
    element starts, in a stable form: `[link: url]` for href, xlink:href,
    action, formaction, cite and longdesc; `[resource: url]` for src, each
    srcset entry, background, poster, data, a `<link>`'s href, and every CSS
    `url(...)`/`@import` in a style attribute or `<style>` block. That is the
    form a draft is read in (mail_get) and confirmed in (mail_send_draft), so
    nothing a mail points at goes unseen."""
    parser = _Text(targets)
    parser.feed(html)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def text_to_html(text: str) -> str:
    return escape(text, quote=False).replace("\r\n", "\n").replace("\n", "<br>")


def looks_like_html(text: str) -> bool:
    return bool(_TAG.search(text))
