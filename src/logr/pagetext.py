"""A page or a paste as the plain text the extractor reads (docs/PLAN.md §5, "Input").

- ``html_to_text``: the words a person reads, one block per line, without
  scripts, styles, navigation, footers, forms' option lists or hidden
  elements. Kept because they hold exact dates: JSON-LD blocks (as compact
  JSON) and the ``datetime`` of ``<time>`` elements. The page's title and
  description lead; a link's address follows its text when it is absolute
  (resolved against the page's address when one is given).
- ``decode`` and ``page_text``: bytes as fetched (``netguard.fetch``) to text,
  by content type and charset.
- ``cap_input``: text within a token budget. It never cuts silently: it keeps
  the beginning (title, organizer) and the lines that look like dates, with
  their neighbours, marks each gap with ``CUT`` and says it shortened the text
  (``truncated``), which the draft then tells the user.

Standard library only (``html.parser``): no new dependency.
"""

from __future__ import annotations

import codecs
import json
import math
import re
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

CUT = "[…]"  # where cap_input left text out
MIN_TOKENS = 100

# Never read: code, styling, navigation and widgets whose text isn't the page's content.
_SKIP = frozenset({"script", "style", "noscript", "template", "svg", "math", "nav", "footer", "iframe", "object",
                   "embed", "canvas", "select", "datalist"})
# A new line before and after.
_BLOCK = frozenset({"address", "article", "aside", "blockquote", "br", "dd", "details", "dialog", "div", "dl", "dt",
                    "fieldset", "figcaption", "figure", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr",
                    "li", "main", "ol", "p", "pre", "section", "summary", "table", "tbody", "thead", "tfoot", "tr",
                    "ul", "body", "caption", "legend", "option"})
_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source",
                   "track", "wbr"})
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)


def _clean(s: str) -> str:
    return " ".join(s.translate(_INVISIBLE).split())


class _Text(HTMLParser):
    def __init__(self, base_url: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.open: list[tuple[str, str | None]] = []  # (tag, a <time>'s datetime) not yet closed
        self.skip_from: int | None = None  # depth of the element being skipped
        self.lines: list[str] = []
        self.line: list[str] = []
        self.title: list[str] = []
        self.meta: dict[str, str] = {}
        self.ld: list[str] = []  # JSON-LD blocks
        self.ld_buf: list[str] | None = None
        self.in_title = False
        self.links: list[str | None] = []  # the href of each open <a>
        self.seen_links: set[str] = set()

    # -- structure ----------------------------------------------------------------------------------
    def _flush(self) -> None:
        text = _clean("".join(self.line))
        if text:
            self.lines.append(text)
        self.line = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title" and self.skip_from is None:  # not an <svg>'s <title>
            self.in_title = True
        elif tag == "meta":
            name = (a.get("name") or a.get("property") or "").lower()
            if name in ("description", "og:description") and a.get("content"):
                self.meta.setdefault(name, _clean(a["content"]))
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self.ld_buf = []
        if tag in _VOID:
            if tag == "br" and self.skip_from is None:
                self._flush()
            return
        self.open.append((tag, _clean(a["datetime"]) if tag == "time" and a.get("datetime") else None))
        if self.skip_from is None and (tag in _SKIP or "hidden" in a or a.get("aria-hidden", "").lower() == "true"):
            self.skip_from = len(self.open)
        if self.skip_from is not None:
            return
        if tag in _BLOCK:
            self._flush()
        elif tag in ("td", "th"):
            self.line.append(" ")
        elif tag == "a":
            self.links.append(self._href(a.get("href", "")))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        if tag == "script" and self.ld_buf is not None:
            self.ld.append("".join(self.ld_buf))
            self.ld_buf = None
        if all(name != tag for name, _ in self.open):
            return  # a stray end tag
        while self.open:  # close everything opened inside it too (<li> without </li>)
            name, when = self.open.pop()
            if self.skip_from is not None:
                if len(self.open) < self.skip_from:
                    self.skip_from = None
            else:
                self._close(name, when)
            if name == tag:
                return

    def _close(self, name: str, when: str | None) -> None:
        if when is not None:
            self.line.append(f" [datetime={when}]")
        elif name == "a" and self.links:
            href = self.links.pop()
            text = _clean("".join(self.line))
            if href and href not in self.seen_links and href not in text:
                self.seen_links.add(href)
                self.line.append(f" <{href}>")
        elif name in _BLOCK:
            self._flush()
        elif name in ("td", "th"):
            self.line.append(" ")

    def handle_data(self, data: str) -> None:
        if self.ld_buf is not None:
            self.ld_buf.append(data)
        elif self.in_title:
            self.title.append(data)
        elif self.skip_from is None:
            self.line.append(data)

    def _href(self, href: str) -> str | None:
        href = href.strip()
        if not href or href.startswith("#"):
            return None
        if self.base_url:
            href = urljoin(self.base_url, href)
        parts = urlsplit(href)
        if parts.scheme.lower() not in ("http", "https") or not parts.netloc or any(c.isspace() for c in href):
            return None
        return href.split("#", 1)[0]

    def text(self) -> str:
        self._flush()
        head = []
        if title := _clean("".join(self.title)):
            head.append(f"Title: {title}")
        if desc := self.meta.get("description") or self.meta.get("og:description"):
            head.append(f"Description: {desc}")
        for block in self.ld:
            try:
                compact = json.dumps(json.loads(block), ensure_ascii=False, separators=(",", ":"))
            except ValueError:
                compact = _clean(block)
            if compact:
                head.append(f"Structured data: {compact}")
        return "\n".join(head + self.lines)


def html_to_text(html: str, base_url: str | None = None) -> str:
    """The text of an HTML page (see the module docstring)."""
    parser = _Text(base_url)
    parser.feed(html)
    parser.close()
    return parser.text()


# --- bytes to text -------------------------------------------------------------------------------

_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]+)""", re.I)
_HTML_TYPES = ("text/html", "application/xhtml+xml")


def _media_type(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def _charset(content_type: str | None) -> str | None:
    for param in (content_type or "").split(";")[1:]:
        key, _, value = param.partition("=")
        if key.strip().lower() == "charset" and value.strip().strip("\"'"):
            return value.strip().strip("\"'")
    return None


def decode(body: bytes, content_type: str | None) -> str:
    """``body`` as text: a byte-order mark, then the header's charset, then an
    HTML page's own ``<meta charset>``, then UTF-8. Bytes that don't decode
    become U+FFFD rather than an error."""
    for bom, enc in ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if body.startswith(bom):
            return body.decode(enc, errors="replace")
    candidates = [_charset(content_type)]
    if _media_type(content_type) in _HTML_TYPES or not content_type:
        m = _META_CHARSET.search(body[:4096])
        candidates.append(m.group(1).decode("ascii") if m else None)
    for enc in candidates:
        if enc:
            try:
                return body.decode(enc, errors="replace")
            except LookupError:
                continue
    return body.decode("utf-8", errors="replace")


def page_text(body: bytes, content_type: str | None, base_url: str | None = None) -> str:
    """What the extractor reads of a fetched page: HTML as ``html_to_text``,
    JSON compacted, plain text with its spacing tidied."""
    text = decode(body, content_type)
    kind = _media_type(content_type)
    if kind in _HTML_TYPES:
        return html_to_text(text, base_url)
    if kind == "application/json" or kind.endswith("+json"):
        try:
            return json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))
        except ValueError:
            return text.strip()
    return "\n".join(line for line in map(_clean, text.splitlines()) if line)


# --- the token budget ----------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Tokens ``text`` may take, erring high: about 3.5 characters a token for
    ASCII (most tokenizers do better), one a character for anything else
    (Devanagari and other scripts cost far more per character than Latin)."""
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    return math.ceil(ascii_chars / 3.5) + (len(text) - ascii_chars)


_MONTHS = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?"
           r"|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?")
_HINDI = "जनवरी|फ़रवरी|फरवरी|मार्च|अप्रैल|मई|जून|जुलाई|अगस्त|सितंबर|सितम्बर|अक्टूबर|अक्तूबर|नवंबर|नवम्बर|दिसंबर|दिसम्बर|तिथि|तारीख"
_DATEISH = re.compile(
    rf"\b(?:{_MONTHS})\b|{_HINDI}"
    r"|\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b|\b\d{4}-\d{2}-\d{2}"
    r"|\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|\b\d{1,2}:\d{2}\b"
    r"|\b(?:deadline|last date|closes?|opens?|registrations?|submissions?|timeline|schedule|rounds?|results?)\b"
    r"|\b(?:IST|UTC|GMT)\b|\[datetime=|^Structured data: ",
    re.IGNORECASE)
_PIECE = 1_000  # characters: longer lines are cut into pieces first


class Capped(NamedTuple):
    text: str
    truncated: bool


def _pieces(text: str) -> list[str]:
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        while len(line) > _PIECE:
            cut = line.rfind(" ", _PIECE // 2, _PIECE)
            cut = cut if cut > 0 else _PIECE
            out.append(line[:cut].strip())
            line = line[cut:].strip()
        if line:
            out.append(line)
    return out


def cap_input(text: str, max_tokens: int) -> Capped:
    """``text`` within ``max_tokens`` (by ``estimate_tokens``), in its own
    order: the beginning, then every line that looks like a date (and the line
    either side of it), then whatever else fits. ``truncated`` says whether
    anything was left out; each gap is a ``CUT`` line."""
    if max_tokens < MIN_TOKENS:
        raise ValueError(f"max_tokens must be at least {MIN_TOKENS}")
    if estimate_tokens(text) <= max_tokens:
        return Capped(text, False)
    lines = _pieces(text)
    marker = estimate_tokens(CUT) + 1
    # each kept line costs itself, its line break and possibly a CUT before it; one more CUT may end the text
    cost = [estimate_tokens(line) + 1 + marker for line in lines]
    budget = max_tokens - marker
    keep: set[int] = set()
    spent = 0

    def take(i: int) -> bool:
        nonlocal spent
        if i in keep or not 0 <= i < len(lines):
            return True
        if spent + cost[i] > budget:
            return False
        keep.add(i)
        spent += cost[i]
        return True

    head = budget // 5  # the title, organizer and opening lines
    for i in range(len(lines)):
        if spent + cost[i] > head or not take(i):
            break
    dated = [i for i, line in enumerate(lines) if _DATEISH.search(line)]
    for i in dated:
        if not take(i):
            break
    for i in dated:
        take(i - 1)
        take(i + 1)
    for i in range(len(lines)):
        take(i)
    out: list[str] = []
    for i in range(len(lines)):
        if i in keep:
            out.append(lines[i])
        elif not out or out[-1] != CUT:
            out.append(CUT)
    return Capped("\n".join(out), True)
