"""Filters, saved searches and preferences.

CONTRACT (Phase 3). Signatures and semantics here are fixed; other modules
(cli.py) are written against them.

Storage lives in the same SQLite file as the listings (pass ``Store.db``), with a
``user_id`` column (always ``"local"`` for now) so Phase 4 can add accounts.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

from logr import limits, migrations
from logr.countries import country_code
from logr.models import Eligibility, Hackathon, Kind, Level, Mode, Place, Source

LOCAL_USER = "local"

# Approximate conversion to USD for the --min-prize filter. Deliberately static
# (no network); good enough to compare "₹5 lakh" with "$5,000". Keys are ISO codes.
RATES_TO_USD: dict[str, float] = {
    "USD": 1.0, "INR": 0.012, "EUR": 1.08, "GBP": 1.27, "CAD": 0.73, "AUD": 0.66,
    "SGD": 0.74, "AED": 0.27, "JPY": 0.0067,
}

# Spelling variants of the same city, so --region bengaluru matches "Bangalore, Karnataka".
CITY_ALIASES: list[set[str]] = [
    {"bengaluru", "bangalore"}, {"mumbai", "bombay"}, {"chennai", "madras"},
    {"kolkata", "calcutta"}, {"gurugram", "gurgaon"}, {"thiruvananthapuram", "trivandrum"},
    {"kochi", "cochin"}, {"mysuru", "mysore"}, {"puducherry", "pondicherry"},
    {"varanasi", "banaras", "benares"}, {"vadodara", "baroda"}, {"pune", "poona"},
    {"new delhi", "delhi"},
]


# --- prize parsing ----------------------------------------------------------

# Currency markers that may stand before or after an amount. Symbols map to ISO
# codes; bare ISO codes are recognised for the rated currencies plus a set of
# other common ones (those parse, but ``prize_usd`` returns None for them).
# Codes are matched upper-case only, so ordinary words ("try", "top") never count.
_SYMBOLS: dict[str, str] = {
    "US$": "USD", "S$": "SGD", "A$": "AUD", "C$": "CAD",
    "$": "USD", "₹": "INR", "€": "EUR", "£": "GBP", "¥": "JPY",
}
_EXTRA_CODES = (
    "CHF", "CNY", "HKD", "NZD", "SEK", "NOK", "DKK", "ZAR", "BRL", "MXN", "KRW",
    "IDR", "MYR", "THB", "VND", "NGN", "KES", "PKR", "BDT", "LKR", "NPR", "SAR",
    "QAR", "EGP", "PLN", "ILS", "TWD", "GHS", "UAH", "CZK", "HUF", "RON",
)
_CODES = tuple(dict.fromkeys([*RATES_TO_USD, *_EXTRA_CODES]))

_CUR = (
    r"(?P<{g}>"
    + "|".join(
        # Letter-bearing symbols must not be the tail of a longer word ("BUS$").
        (r"(?<![A-Za-z])" if s[0].isalpha() else "") + re.escape(s)
        for s in sorted(_SYMBOLS, key=len, reverse=True)
    )
    + r"|(?<![A-Za-z])[Rr][Ss]\.?(?![A-Za-z])"
    + r"|(?<![A-Za-z])(?:" + "|".join(_CODES) + r")(?![A-Za-z])"
    + r")"
)
# 1,00,000 / 100,000 / 1.5 / 2500 — commas are grouping separators.
_NUM = r"(?P<{g}>\d+(?:,\d+)*(?:\.\d+)?)"
# Word multipliers may be separated by a space; single letters must be attached.
_MULT = (
    r"(?P<{g}>\s*(?i:thousand|million|billion|lakhs?|lacs?|crores?|mn|bn|cr)(?![A-Za-z])"
    r"|[kKmMbB](?![A-Za-z]))?"
)
_PRIZE_RE = re.compile(
    # "$10K", "₹ 5 lakh", "Rs. 25,000", "INR 50,000"
    _CUR.format(g="pcur") + r"\s*" + _NUM.format(g="pnum") + _MULT.format(g="pmult")
    # "50,000 INR", "2,500€". The marker must not itself lead another amount, so
    # in "Top 3 $500" the 3 is not taken as dollars.
    + r"|(?<![\d.,])" + _NUM.format(g="snum") + _MULT.format(g="smult") + r"\s*"
    + _CUR.format(g="scur") + r"(?!\s*\d)",
)
_MULTIPLIERS: dict[str, float] = {
    "k": 1e3, "thousand": 1e3, "m": 1e6, "mn": 1e6, "million": 1e6,
    "b": 1e9, "bn": 1e9, "billion": 1e9,
    "lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5,
    "crore": 1e7, "crores": 1e7, "cr": 1e7,
}


def _currency_code(marker: str) -> str:
    if marker in _SYMBOLS:
        return _SYMBOLS[marker]
    if marker.rstrip(".").lower() == "rs":
        return "INR"
    return marker


def parse_prize(text: str | None) -> list[tuple[str, float]]:
    """Extract (ISO currency, amount) pairs from a prize string, in order.

    Must handle what the connectors produce: "$100,000", "₹500,000",
    "₹51,000 + $1,000", "€2,500", "£1,000", "INR 50,000", "50,000 INR",
    "$10K", "$1.5M", "₹5 lakh", "₹1.2 crore", "Rs. 25,000". "$" means USD.
    Text with no amount (Devfolio's "Prize Pool, Swags") → [].
    """
    if not text:
        return []
    out: list[tuple[str, float]] = []
    for m in _PRIZE_RE.finditer(text):
        if m.group("pcur") is not None:
            cur, num, mult = m.group("pcur"), m.group("pnum"), m.group("pmult")
        else:
            cur, num, mult = m.group("scur"), m.group("snum"), m.group("smult")
        amount = float(num.replace(",", ""))
        if mult:
            amount *= _MULTIPLIERS[mult.strip().lower()]
        out.append((_currency_code(cur), amount))
    return out


def prize_usd(text: str | None) -> float | None:
    """Sum of ``parse_prize`` converted with RATES_TO_USD. None if nothing parsed
    or a currency has no rate."""
    parts = parse_prize(text)
    if not parts:
        return None
    total = 0.0
    for cur, amount in parts:
        rate = RATES_TO_USD.get(cur)
        if rate is None:
            return None
        total += amount * rate
    return total


# --- region -----------------------------------------------------------------


def _norm_place(s: str) -> str:
    return " ".join(s.lower().split())


@lru_cache(maxsize=512)
def _region_variants(region: str) -> frozenset[str]:
    """``region`` plus every spelling obtained by swapping a known city alias.
    Remembered: a search or region filter asks this once per listing, with the
    same text each time, and it compiles a pattern per alias."""
    variants = {region}
    for aliases in CITY_ALIASES:
        for name in aliases:
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])")
            if pat.search(region):
                for other in aliases - {name}:
                    variants.add(pat.sub(other, region))
    return frozenset(variants)


def region_matches(region: str, location: str | None, place: Place | None = None) -> bool:
    """Case-insensitive substring match of ``region`` in ``location`` or in the
    structured ``place`` (city, region), also trying every alias from
    CITY_ALIASES; or ``region`` names the place's country (``country_code_of``:
    "us" matches San Francisco). Nothing known about where → False."""
    if place is not None and place.country_code and country_code_of(region) == place.country_code:
        return True
    texts = [t for t in (location, *((place.city, place.region) if place is not None else ())) if t]
    if not texts:
        return False
    loc = _norm_place(" ; ".join(texts))
    reg = _norm_place(region)
    if not reg:
        return True
    # A substring that starts at a word boundary, so "bengaluru" matches
    # "Bengaluru, Karnataka" but "in" doesn't match "Chennai".
    return any(re.search(rf"(?<![a-z0-9]){re.escape(v)}", loc) for v in _region_variants(reg))


# --- words ------------------------------------------------------------------

_WORD = re.compile(r"[^\W\d_]+|\d+")
_STEM_MIN = 4  # shorter words are acronyms or fragments: "ai", "ml", "art", "web"


def words(text: str) -> list[str]:
    """Lowercase words and numbers, letters and digits split apart:
    "Web3" → ["web", "3"], "AI/ML" → ["ai", "ml"], "Inteligência" stays one word."""
    return _WORD.findall(text.lower())


def _word_eq(want: str, have: str) -> bool:
    return want == have or (len(want) >= _STEM_MIN and have.startswith(want))


def phrase_in(want: list[str], have: list[str]) -> bool:
    """``want`` appears as consecutive words of ``have``. A word of 4+ letters
    also matches the start of a word ("health" → "Healthcare"); shorter ones must
    match whole, so "ai" never matches "Blockchain" or "Air" and "art" never
    matches "Artificial". An empty ``want`` matches anything."""
    n = len(want)
    return any(all(_word_eq(a, b) for a, b in zip(want, have[i:i + n], strict=True)) for i in range(len(have) - n + 1))


def theme_matches(want: str, theme: str) -> bool:
    return phrase_in(words(want), words(theme))


def search_matches(query: str, have: list[str]) -> bool:
    """Every query word is somewhere in ``have`` (the listing's words), in any
    order: "ai hackathon" finds "AI Agents Hackathon". Words follow ``phrase_in``'s
    rule, except the last, which may be the start of any word, since the
    dashboard searches as you type ("hac"). A city also matches its other
    spellings ("bengaluru" finds "Bangalore")."""
    for variant in _region_variants(_norm_place(query)):
        want = words(variant)
        last = len(want) - 1
        if all(any(_word_eq(w, h) or (i == last and h.startswith(w)) for h in have)
               for i, w in enumerate(want)):
            return True
    return False


# --- eligibility (Phase 8.2) ------------------------------------------------

# Who ``Filter.open_to`` asks about, and the levels that let each in.
OPEN_TO: dict[str, frozenset[Level]] = {
    "student": frozenset({Level.UNDERGRAD, Level.GRAD}),
    "professional": frozenset({Level.PROFESSIONAL}),
    "high_school": frozenset({Level.HIGH_SCHOOL}),
}
OPEN_TO_LABEL = {"student": "students", "professional": "professionals", "high_school": "high school students"}
_ISO2 = re.compile(r"[A-Z]{2}")


def country_code_of(text: str) -> str | None:
    """The ISO 3166-1 alpha-2 code ``text`` stands for, in capitals, or None.
    The one place country input is read: ``norm_country`` (the country filter,
    ``profile_country``) and ``region_matches`` both go through it. Today only
    two-letter codes ("in" → "IN") and the names ``logr.countries`` knows
    ("India" → "IN", "united states" → "US")."""
    return country_code(text) if isinstance(text, str) else None


def norm_country(code: str) -> str:
    """``country_code_of(code)``; ValueError when it names no country."""
    c = country_code_of(code)
    if c is None:
        raise ValueError(f"country must be a two-letter ISO code like IN or US, or a country name, not {code!r}")
    return c


def country_matches(country: str, h: Hackathon) -> bool:
    """Held in ``country``, or open only to people from a list that includes it.
    An online event open to everyone isn't "in" any country, just as it isn't in a region."""
    c = country.strip().upper()
    return h.country_code == c or (h.eligibility is not None and c in h.eligibility.countries)


def may_be_open_to(who: str, e: Eligibility | None) -> bool:
    """False only when the source says ``who`` can't take part. Sources are
    incomplete, so an event that says nothing counts as possibly open."""
    if e is None:
        return True
    if who == "professional" and e.students_only:
        return False
    return not e.levels or bool(OPEN_TO[who] & set(e.levels))


# --- filter -----------------------------------------------------------------


def _fmt_num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:g}"


@dataclass
class Filter:
    """Every criterion is optional; unset criteria match everything.

    Semantics (all must hold):
    - include_closed False → ``h.is_open(now)`` must be True
    - within_days → ``h.next_deadline(now)`` exists and is ``<= now + within_days``
    - sources / modes → membership
    - search → case-insensitive substring of title + organizer + location + themes
    - themes → ANY of them is a case-insensitive substring of ANY of ``h.themes``
    - region → ``region_matches(region, h.location, h.place)``: the location text,
      the place's city or region, or the place's country (online listings have
      neither, so they don't match a region)
    - min_prize_usd → ``prize_usd(h.prize)`` is not None and >= value
    - team_size → fits ``[h.team_size_min or 1, h.team_size_max or ∞]``; unknown
      bounds don't exclude
    - free → the entry fee is known and 0 (``h.is_free``); unknown doesn't match
    - kinds → ``h.kind`` is one of them; an unstated kind doesn't match
    - country → ``country_matches``: held there, or open only to a list of
      countries that includes it
    - open_to (student | professional | high_school) → ``may_be_open_to``:
      unknown eligibility counts as possibly open
    - include_invite_only False → invite-only listings are left out (a tracked
      one still shows in its tracker's list, which isn't filtered)
    """

    sources: list[Source] | None = None
    modes: list[Mode] | None = None
    within_days: float | None = None
    search: str | None = None
    include_closed: bool = False
    themes: list[str] | None = None
    region: str | None = None
    min_prize_usd: float | None = None
    team_size: int | None = None
    # Phase 8.2
    free: bool = False
    kinds: list[Kind] | None = None
    country: str | None = None
    open_to: str | None = None
    include_invite_only: bool = False

    def matches(self, h: Hackathon, now: datetime) -> bool:
        if not self.include_closed and not h.is_open(now):
            return False
        if not self.include_invite_only and h.invite_only:
            return False
        if self.free and h.is_free is not True:
            return False
        if self.kinds and h.kind not in self.kinds:
            return False
        if self.country and not country_matches(self.country, h):
            return False
        if self.open_to and not may_be_open_to(self.open_to, h.eligibility):
            return False
        if self.within_days is not None:
            nd = h.next_deadline(now)
            if nd is None or nd.at > now + within_window(self.within_days):
                return False
        if self.sources and h.source not in self.sources:
            return False
        if self.modes and h.mode not in self.modes:
            return False
        if self.search:
            hay = words(" ".join([h.title, h.organizer or "", h.location or "", *h.themes]))
            if not search_matches(self.search, hay):
                return False
        if self.themes:
            if not any(theme_matches(want, t) for want in self.themes for t in h.themes):
                return False
        if self.region and self.region.strip() and not region_matches(self.region, h.location, h.place):
            return False
        if self.min_prize_usd is not None:
            usd = prize_usd(h.prize)
            if usd is None or usd < self.min_prize_usd:
                return False
        if self.team_size is not None:
            lo = h.team_size_min or 1
            hi = h.team_size_max or math.inf
            if not lo <= self.team_size <= hi:
                return False
        return True

    def merged(self, override: Filter) -> Filter:
        """A copy where every criterion set in ``override`` (not None, and
        include_closed only if True) replaces this one's."""
        changes: dict[str, Any] = {}
        for f in fields(self):
            v = getattr(override, f.name)
            if f.name in _FLAGS:
                if v:
                    changes[f.name] = True
            elif v is not None:
                changes[f.name] = list(v) if isinstance(v, list) else v
        out = replace(self, **changes)
        for name in _LISTS:  # don't share lists with self
            if getattr(out, name) is not None and name not in changes:
                setattr(out, name, list(getattr(out, name)))
        return out

    def is_empty(self) -> bool:
        """True when no criterion is set (include_closed False counts as unset)."""
        return not self.to_dict()

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe; omits unset criteria; enums as their values."""
        d: dict[str, Any] = {}
        if self.sources:
            d["sources"] = [Source(s).value for s in self.sources]
        if self.modes:
            d["modes"] = [Mode(m).value for m in self.modes]
        if self.within_days is not None:
            d["within_days"] = self.within_days
        if self.search:
            d["search"] = self.search
        if self.include_closed:
            d["include_closed"] = True
        if self.themes:
            d["themes"] = list(self.themes)
        if self.region is not None and self.region.strip():
            d["region"] = self.region
        if self.min_prize_usd is not None:
            d["min_prize_usd"] = self.min_prize_usd
        if self.team_size is not None:
            d["team_size"] = self.team_size
        if self.free:
            d["free"] = True
        if self.kinds:
            d["kinds"] = [Kind(k).value for k in self.kinds]
        if self.country is not None and self.country.strip():
            d["country"] = self.country.strip().upper()
        if self.open_to:
            d["open_to"] = self.open_to
        if self.include_invite_only:
            d["include_invite_only"] = True
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Filter:
        """Inverse of to_dict. Unknown keys raise ValueError."""
        if not isinstance(d, dict):
            raise ValueError(f"filter must be an object, not {type(d).__name__}")
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown filter keys: {', '.join(sorted(unknown))}")
        kw: dict[str, Any] = {}
        for key, v in d.items():
            if v is None:
                continue
            if key in _LISTS:
                if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                    raise ValueError(f"{key} must be a list of strings")
                if key == "sources":
                    v = [Source(x) for x in v]  # ValueError on a bad value
                elif key == "modes":
                    v = [Mode(x) for x in v]
                elif key == "kinds":
                    v = [Kind(x) for x in v]
                else:
                    v = list(v)
            elif key in ("within_days", "min_prize_usd"):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError(f"{key} must be a number")
            elif key == "team_size":
                if isinstance(v, bool) or not isinstance(v, int):
                    raise ValueError("team_size must be an integer")
            elif key in ("search", "region"):
                if not isinstance(v, str):
                    raise ValueError(f"{key} must be a string")
            elif key in _FLAGS:
                if not isinstance(v, bool):
                    raise ValueError(f"{key} must be true or false")
            elif key == "country":
                v = norm_country(v)
            elif key == "open_to":
                if v not in OPEN_TO:
                    raise ValueError(f"open_to must be one of {', '.join(OPEN_TO)}")
            kw[key] = v
        return cls(**kw)

    def describe(self) -> str:
        """One line for humans, e.g. "online · themes AI, Web3 · ≥ $1,000 · within 14d".
        "(everything)" when empty."""
        parts: list[str] = []
        if self.sources:
            parts.append("from " + ", ".join(Source(s).value for s in self.sources))
        if self.modes:
            parts.append(", ".join(Mode(m).value for m in self.modes))
        if self.kinds:
            parts.append(", ".join(Kind(k).value.replace("_", " ") for k in self.kinds))
        if self.search:
            parts.append(f'matching "{self.search}"')
        if self.themes:
            parts.append("themes " + ", ".join(self.themes))
        if self.region is not None and self.region.strip():
            parts.append(f"in {self.region.strip()}")
        if self.country is not None and self.country.strip():
            parts.append(f"country {self.country.strip().upper()}")
        if self.open_to:
            parts.append(f"open to {OPEN_TO_LABEL.get(self.open_to, self.open_to)}")
        if self.min_prize_usd is not None:
            parts.append(f"≥ ${self.min_prize_usd:,.0f}")
        if self.free:
            parts.append("free to enter")
        if self.team_size is not None:
            parts.append(f"team of {self.team_size}")
        if self.within_days is not None:
            parts.append(f"within {_fmt_num(self.within_days)}d")
        if self.include_closed:
            parts.append("incl. closed")
        if self.include_invite_only:
            parts.append("incl. invite-only")
        return " · ".join(parts) if parts else "(everything)"


# Criteria that only count when True, and the list-valued ones.
_FLAGS = ("include_closed", "free", "include_invite_only")
_LISTS = ("sources", "modes", "themes", "kinds")


# --- persistence ------------------------------------------------------------

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")

MAX_WITHIN_DAYS = 36500  # 100 years: far past any deadline, far below where timedelta overflows


def within_window(days: float) -> timedelta:
    """``within_days`` as a timedelta that cannot overflow, whatever was stored: a search saved with
    1e308 days (the API once accepted it) made ``timedelta`` raise, so the page that applied it as the
    user's default search answered 500 on every load. Not a number, or negative: no window at all."""
    if not math.isfinite(days) or days < 0:
        return timedelta(0)
    return timedelta(days=min(days, MAX_WITHIN_DAYS))


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _norm_name(name: str) -> str:
    return name.strip().lower()


# Saved-search alerts (Phase 9.1): how often new matches are sent (logr.alerts).
ALERTS = ("off", "instant", "daily", "weekly")


def _check_alert(alert: object) -> None:
    if alert not in ALERTS:
        raise ValueError("alert must be off, instant, daily or weekly")


def _parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)


class SavedSearches:
    def __init__(self, db: sqlite3.Connection, user_id: str = LOCAL_USER, *, migrate: bool = True) -> None:
        """Tables come from ``logr.migrations`` (``migrate=False``: see ``Preferences``)."""
        self.user_id = user_id
        self.db = db
        if migrate:
            migrations.migrate(db)

    def save(self, name: str, f: Filter, *, alert: str | None = None, now: datetime | None = None) -> None:
        """Insert, or change the filter of an existing search. Name is stripped
        and lower-cased; must match ``[a-z0-9][a-z0-9_-]{0,39}`` else ValueError.
        Saving again keeps the search's alert and its window (Phase 9.1: it used
        to be INSERT OR REPLACE, which reset them); ``alert`` sets it too
        (``set_alert``)."""
        key = _norm_name(name)
        if not _NAME_RE.fullmatch(key):
            raise ValueError(
                f"invalid search name {name!r}: use 1-40 letters, digits, '-' or '_', "
                "starting with a letter or digit")
        if alert is not None:
            _check_alert(alert)
        if f.within_days is not None and not (math.isfinite(f.within_days) and 0 <= f.within_days <= MAX_WITHIN_DAYS):
            raise ValueError(f"within_days must be between 0 and {MAX_WITHIN_DAYS}")
        blob = json.dumps(f.to_dict(), sort_keys=True, ensure_ascii=False)
        limits.check_text("the search", blob, limits.FILTER_CHARS)
        if self.get(key) is None:
            n = self.db.execute("SELECT COUNT(*) FROM saved_searches WHERE user_id=?", (self.user_id,)).fetchone()[0]
            limits.check_count(n, limits.SEARCHES_MAX, "saved searches (delete one first)")
        with self.db:
            self.db.execute(
                "INSERT INTO saved_searches (user_id, name, filter, updated_at) VALUES (?,?,?,?)"
                " ON CONFLICT (user_id, name) DO UPDATE SET filter = excluded.filter, updated_at = excluded.updated_at",
                (self.user_id, key, blob, _now_iso()),
            )
            if alert is not None:
                self._set_alert(key, alert, now)

    # --- alerts (Phase 9.1, logr.alerts) ---

    def set_alert(self, name: str, alert: str, *, now: datetime | None = None) -> bool:
        """``off``, ``instant``, ``daily`` or ``weekly`` (else ValueError); False
        if there's no such search. Turning an alert on starts its window at
        ``now``: the first digest has only what's first seen after it. Changing
        between instant, daily and weekly keeps the window; off clears it."""
        _check_alert(alert)
        with self.db:
            return self._set_alert(_norm_name(name), alert, now)

    def _set_alert(self, key: str, alert: str, now: datetime | None) -> bool:
        at = (now or datetime.now(UTC)).astimezone(UTC).isoformat().replace("+00:00", "Z")
        # In SET, ``alert`` and ``alert_sent_at`` are the row's values before this update.
        cur = self.db.execute(
            "UPDATE saved_searches SET alert = ?, alert_sent_at = CASE WHEN ? = 'off' THEN NULL"
            " WHEN alert = 'off' OR alert_sent_at IS NULL THEN ? ELSE alert_sent_at END"
            " WHERE user_id = ? AND name = ?", (alert, alert, at, self.user_id, key))
        return cur.rowcount > 0

    def alert(self, name: str) -> tuple[str, datetime | None] | None:
        """(alert, when its window starts), or None if there's no such search."""
        row = self.db.execute("SELECT alert, alert_sent_at FROM saved_searches WHERE user_id = ? AND name = ?",
                              (self.user_id, _norm_name(name))).fetchone()
        return (row[0], _parse_time(row[1])) if row else None

    def alerts(self) -> dict[str, str]:
        """name -> alert, for every search."""
        return {r[0]: r[1] for r in self.db.execute(
            "SELECT name, alert FROM saved_searches WHERE user_id = ? ORDER BY name", (self.user_id,))}

    def get(self, name: str) -> Filter | None:
        row = self.db.execute(
            "SELECT filter FROM saved_searches WHERE user_id = ? AND name = ?",
            (self.user_id, _norm_name(name)),
        ).fetchone()
        return Filter.from_dict(json.loads(row[0])) if row else None

    def all(self) -> list[tuple[str, Filter]]:
        """Sorted by name."""
        rows = self.db.execute(
            "SELECT name, filter FROM saved_searches WHERE user_id = ? ORDER BY name",
            (self.user_id,),
        ).fetchall()
        return [(r[0], Filter.from_dict(json.loads(r[1]))) for r in rows]

    def delete(self, name: str) -> bool:
        with self.db:
            cur = self.db.execute(
                "DELETE FROM saved_searches WHERE user_id = ? AND name = ?",
                (self.user_id, _norm_name(name)),
            )
        return cur.rowcount > 0


# Preference keys the CLI understands. Values are strings.
PREF_KEYS: dict[str, str] = {
    "tz": "IANA timezone for displayed dates (used when --tz and $LOGR_TZ are absent)",
    "luma_near": "';'-separated Luma places for sync (used when --luma-near and $LOGR_LUMA_NEAR are absent)",
    "default_search": "saved search applied by `logr list` unless --saved or --no-prefs is given",
    # Phase 5 — validated by logr.notify.validate_pref
    "notify_email": "email address for deadline reminders",
    "notify_telegram_chat": "Telegram chat id for reminders (message the bot first; numeric id or @channel)",
    "notify_discord_webhook": "Discord webhook URL for reminders (secret: shown masked)",
    "remind_offsets": "when to remind before each deadline, e.g. 7d,1d,3h (default)",
    # Phase 9.3 — validated by logr.notify.validate_pref
    "quiet_hours": "hours with no notifications, in your timezone, e.g. 22:00-07:00 "
                   "(a reminder that would come after its deadline is sent anyway)",
    "notify_routes": "which channels get which messages, e.g. reminder=email,telegram;digest=email "
                     "(kinds: reminder, moved, digest, account; unset: every channel gets everything)",
    "notify_ntfy": "ntfy topic address for notifications, e.g. https://ntfy.sh/your-topic (secret: shown masked)",
    "notify_webhook": "webhook URL that gets a JSON POST for each notification (secret: shown masked)",
    "notify_webhook_format": "what the webhook gets: json (default) or slack (Slack-compatible {\"text\": ...})",
    # Phase 8.2-8.3 — validated by logr.discovery.validate_pref. The profile only
    # adds "may not be eligible" badges; it never hides a listing.
    "profile_student": "are you a student? yes or no (only for \"may not be eligible\" badges)",
    "profile_country": "your country as a two-letter code, e.g. IN (only for \"may not be eligible\" badges)",
    "profile_age": "your age in years (only for \"may not be eligible\" badges)",
    "skills": "your skills, comma-separated, e.g. python, design (kept with your profile)",
    "discover_seen_at": "when you last looked at Discover; listings first seen after it are marked new "
                        "(the dashboard sets it; so does `logr list --mark-seen`)",
    # Phase 9.2 — validated by logr.workspaces.validate_feed_pref
    "feed_workspaces": "include your workspaces' boards in your calendar feed: yes (default) or no",
}

# Pref values that are secrets: display layers show them masked.
SECRET_PREF_KEYS: frozenset[str] = frozenset({"notify_discord_webhook", "notify_ntfy", "notify_webhook"})


class Preferences:
    def __init__(self, db: sqlite3.Connection, user_id: str = LOCAL_USER, *, migrate: bool = True) -> None:
        """Tables come from ``logr.migrations``. ``migrate=False`` when the
        caller's ``Store`` has just migrated this connection (one statement less
        per API request)."""
        self.user_id = user_id
        self.db = db
        if migrate:
            migrations.migrate(db)

    def get(self, key: str) -> str | None:
        row = self.db.execute(
            "SELECT value FROM preferences WHERE user_id = ? AND key = ?", (self.user_id, key),
        ).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        """Unknown key (not in PREF_KEYS) raises KeyError; a value over
        ``limits.PREF_CHARS`` raises ``LimitReached``."""
        if key not in PREF_KEYS:
            raise KeyError(key)
        limits.check_text(key, str(value), limits.PREF_CHARS)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO preferences (user_id, key, value, updated_at) VALUES (?,?,?,?)",
                (self.user_id, key, str(value), _now_iso()),
            )

    def unset(self, key: str) -> bool:
        with self.db:
            cur = self.db.execute(
                "DELETE FROM preferences WHERE user_id = ? AND key = ?", (self.user_id, key),
            )
        return cur.rowcount > 0

    def all(self) -> dict[str, str]:
        rows = self.db.execute(
            "SELECT key, value FROM preferences WHERE user_id = ? ORDER BY key", (self.user_id,),
        ).fetchall()
        return {r[0]: r[1] for r in rows}
