"""The "For you" order (docs/PLAN.md 10.4): recommendations without an LLM.

Each open listing gets a score from what one user said and did, and 1 to 3
short reasons for it. Pure Python over data a list request has already read
(the listings cache, the user's tracked hackathons, hidden listings and
preferences), so it costs no SQL statement and needs no new dependency. It is
computed per request and never stored: the shared listings cache holds only
what is the same for everyone (``logr.catalog``).

The score is a sum of parts (weights below):

- ``W_SKILL`` × (skills of the profile found in the listing's title or themes,
  1 → ½, 2 or more → 1), by the theme filter's word rule (``phrase_in``).
- ``W_TASTE`` × the cosine between the listing's terms and the user's taste:
  the terms (title and theme words, TF-IDF weighted over the listings in
  play) of every hackathon they track, each weighted by how far they went
  (``STATUS_WEIGHT``) plus ``NOTE_WEIGHT`` if they wrote notes on it. A
  tracked listing is scored without its own part ("leave one out"), so it
  isn't recommended because it is tracked.
- − ``W_DISMISSED`` × the cosine with the listings they marked "not interested".
- − ``W_ELIGIBILITY`` when the profile says they may not be eligible (the
  Phase 8 warnings; "invite only" counts).
- ``W_PRIZE`` × log10(1 + prize in USD) / 5, at most 1 ($100,000).
- ``W_MODE`` when the listing's mode is the one they usually pick (at least
  ``MODE_MIN`` tracked hackathons whose mode is known, ``MODE_SHARE`` of the
  weight in one mode).
- ``W_REGION`` when an in-person or hybrid event is in the profile's country.
- ``W_SOON`` × (1 − days to its next deadline / ``SOON_DAYS``), at least 0:
  among listings alike for you, the one you must act on first. It gives no
  reason; on synthetic users it raised hits@10 from 46 to 56 (deadline: 35),
  see scripts/eval_for_you.py.

Ties keep the deadline order (the sort is stable), and terms are summed in a
fixed order, so the same data always gives the same order. With no history
(no skills, nothing tracked, nothing hidden) the deadline order stands and
``Ranked.note`` says why.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache

from logr.dedupe import Listing
from logr.discovery import Profile, eligibility_warnings
from logr.models import Hackathon, Mode, utcnow
from logr.searches import phrase_in, prize_usd, words
from logr.tracking import Status, Tracked

W_SKILL = 3.0
W_TASTE = 4.0
W_DISMISSED = 3.0
W_ELIGIBILITY = 2.0
W_PRIZE = 1.0
W_MODE = 1.0
W_REGION = 1.0
W_SOON = 2.0
SOON_DAYS = 30.0

# How much a tracked hackathon says about taste: how far the user went with it.
STATUS_WEIGHT: dict[Status, float] = {
    Status.INTERESTED: 1.0, Status.WITHDRAWN: 0.5,
    Status.APPLIED: 2.0, Status.WAITLISTED: 2.0, Status.ACCEPTED: 2.0, Status.REGISTERED: 2.0,
    Status.TEAM_FORMED: 2.5, Status.REJECTED: 1.5,
    Status.SUBMITTED: 3.0, Status.SHORTLISTED: 3.0, Status.WON: 3.0, Status.LOST: 3.0,
}
ENTERED = frozenset(STATUS_WEIGHT) - {Status.INTERESTED, Status.WITHDRAWN}  # "like ones you entered"
NOTE_WEIGHT = 1.0  # a tracked hackathon with notes counts this much more
MODE_MIN, MODE_SHARE = 3, 0.6
SHOWN = 0.2  # a part worth less than this gives no reason
COLD_NOTE = ("Sorted by deadline: Logr doesn't know what you like yet. Add your skills in Settings, or track or "
             "hide a few hackathons, and “For you” will use them.")

# Words of titles and themes that say nothing about what a hackathon is about.
STOPWORDS = frozenset("""
a an and at by for from in into of on or the to with vs your our you we is are be
hack hacks hacking hackathon hackathons hackfest jam jams buildathon ideathon challenge challenges competition
contest cup edition season series summit fest festival week weekend day days event events online virtual global
international annual open presents powered
""".split())
_TERM = re.compile(r"[^\W_]+")


@lru_cache(maxsize=8192)
def _terms(title: str, themes: tuple[str, ...]) -> tuple[tuple[str, ...], frozenset[str]]:
    """(the terms of a title and its themes, sorted; the theme terms alone).
    Shared by everyone, so caching it here holds nothing per user."""
    def of(text: str) -> set[str]:
        return {t for t in _TERM.findall(text.lower()) if len(t) > 1 and not t.isdigit() and t not in STOPWORDS}
    theme_terms = set().union(*(of(t) for t in themes)) if themes else set()
    return tuple(sorted(of(title) | theme_terms)), frozenset(theme_terms)


def terms_of(lst: Listing | Hackathon) -> tuple[str, ...]:
    hs = lst.all if isinstance(lst, Listing) else [lst]
    return tuple(sorted({t for h in hs for t in _terms(h.title, tuple(h.themes))[0]}))


def _theme_terms(lst: Listing) -> frozenset[str]:
    return frozenset().union(*(_terms(h.title, tuple(h.themes))[1] for h in lst.all))


@dataclass(frozen=True)
class Engaged:
    """One tracked hackathon as evidence of taste."""

    listing: Hackathon
    weight: float
    entered: bool  # went further than "interested"


@dataclass(frozen=True)
class Taste:
    """What one user said and did, as ``rank`` uses it. Built per request
    (``taste_of``); never cached."""

    profile: Profile = field(default_factory=Profile)
    engaged: tuple[Engaged, ...] = ()
    dismissed: tuple[Hackathon, ...] = ()
    mode: Mode | None = None  # the mode they usually pick

    @property
    def cold(self) -> bool:
        """Nothing to go on: no skills, nothing tracked, nothing hidden."""
        return not (self.profile.skills or self.engaged or self.dismissed)


def _usual_mode(engaged: Iterable[Engaged]) -> Mode | None:
    known = [(e.listing.mode, e.weight) for e in engaged if e.listing.mode is not Mode.UNKNOWN]
    if len(known) < MODE_MIN:
        return None
    by: dict[Mode, float] = {}
    for m, w in known:
        by[m] = by.get(m, 0.0) + w
    total = sum(by.values())
    mode, weight = max(sorted(by.items()), key=lambda kv: kv[1])
    return mode if weight >= MODE_SHARE * total else None


def taste_of(tracked: Iterable[Tracked], record_of: Callable[[str], Hackathon | None], hidden: Iterable[str],
             prefs: Mapping[str, str]) -> Taste:
    """The taste of a user who tracks ``tracked`` and hid ``hidden``, with
    these preferences. ``record_of`` finds a listing by uid without a query
    (the request's cached set); one it can't find tells nothing."""
    engaged = []
    for t in sorted(tracked, key=lambda t: t.uid):
        h = record_of(t.uid)
        if h is not None:
            weight = STATUS_WEIGHT.get(t.status, 1.0) + (NOTE_WEIGHT if t.note_entries else 0.0)
            engaged.append(Engaged(h, weight, t.status in ENTERED))
    dismissed = tuple(h for h in (record_of(u) for u in sorted(hidden)) if h is not None)
    return Taste(Profile.from_prefs(prefs), tuple(engaged), dismissed, _usual_mode(engaged))


# --- scoring -------------------------------------------------------------------------------------


Vector = dict[str, float]


def _norm(v: Mapping[str, float]) -> float:
    return math.sqrt(sum(v[t] ** 2 for t in sorted(v)))


@dataclass
class Ranked:
    """``rows`` in "For you" order; ``reasons`` and ``scores`` by the uid of
    each row's primary record; ``note`` when the deadline order was kept."""

    rows: list[Listing]
    reasons: dict[str, list[str]] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)
    note: str | None = None


class _Scorer:
    def __init__(self, taste: Taste, rows: list[Listing], now: datetime) -> None:
        self.taste = taste
        self.now = now
        docs = [terms_of(lst) for lst in rows] + [terms_of(e.listing) for e in taste.engaged] + [
            terms_of(h) for h in taste.dismissed]
        df: Counter[str] = Counter(t for d in docs for t in d)
        n = len(docs)
        self.idf = {t: math.log((n + 1) / (df[t] + 1)) + 1.0 for t in sorted(df)}
        self.entered: Vector = {}
        self.interest: Vector = {}
        self.own: dict[str, list[tuple[Engaged, tuple[str, ...]]]] = {}  # uid -> its parts of the taste
        for e in taste.engaged:
            terms = terms_of(e.listing)
            self.own.setdefault(e.listing.uid, []).append((e, terms))
            into = self.entered if e.entered else self.interest
            for t in terms:
                into[t] = into.get(t, 0.0) + e.weight * self.idf[t]
        self.norm = _norm({t: self.entered.get(t, 0.0) + self.interest.get(t, 0.0)
                           for t in self.entered.keys() | self.interest.keys()})
        self.dismissed: Vector = {}
        for h in taste.dismissed:
            for t in terms_of(h):
                self.dismissed[t] = self.dismissed.get(t, 0.0) + self.idf[t]
        self.dismissed_norm = _norm(self.dismissed)

    def _taste(self, lst: Listing, terms: tuple[str, ...]) -> tuple[float, bool, str | None]:
        """(cosine with the taste, without this listing's own part; whether
        entered ones weigh most; the theme term that weighs most). Touches
        only this listing's terms (and, for a tracked one, its own part)."""
        minus_e: Vector = {}
        minus_i: Vector = {}
        for h in lst.all:
            for e, own_terms in self.own.get(h.uid, []):
                into = minus_e if e.entered else minus_i
                for t in own_terms:
                    into[t] = into.get(t, 0.0) + e.weight * self.idf[t]
        square = self.norm ** 2
        for t in sorted(minus_e.keys() | minus_i.keys()):
            before = self.entered.get(t, 0.0) + self.interest.get(t, 0.0)
            square += (before - minus_e.get(t, 0.0) - minus_i.get(t, 0.0)) ** 2 - before ** 2
        norm = math.sqrt(max(square, 0.0))
        x_norm = math.sqrt(sum(self.idf[t] ** 2 for t in terms))
        if norm <= 1e-9 or x_norm == 0:
            return 0.0, False, None
        dot_e = sum((self.entered.get(t, 0.0) - minus_e.get(t, 0.0)) * self.idf[t] for t in terms)
        dot_i = sum((self.interest.get(t, 0.0) - minus_i.get(t, 0.0)) * self.idf[t] for t in terms)
        themes = _theme_terms(lst)
        weigh = [((self.entered.get(t, 0.0) - minus_e.get(t, 0.0) + self.interest.get(t, 0.0)
                   - minus_i.get(t, 0.0)) * self.idf[t], t) for t in terms if t in themes]
        top = max(weigh, default=(0.0, None))
        sim = (dot_e + dot_i) / (norm * x_norm)
        return (sim if sim > 1e-9 else 0.0), dot_e >= dot_i, top[1] if top[0] > 1e-9 else None

    def score(self, lst: Listing) -> tuple[float, list[str]]:
        h, taste = lst.primary, self.taste
        terms = terms_of(lst)
        parts: list[tuple[float, str | None]] = []
        have = [w for x in lst.all for w in words(" ".join([x.title, *x.themes]))]
        skills = [s for s in taste.profile.skills if phrase_in(words(s), have)]
        if skills:
            parts.append((W_SKILL * min(len(skills), 2) / 2, f"matches your skill: {skills[0].lower()}"))
        sim, entered, top = self._taste(lst, terms)
        if sim > 0:
            label = f"like ones you {'entered' if entered else 'track'}" + (f": {top}" if top else "")
            parts.append((W_TASTE * sim, label))
        if self.dismissed_norm > 0 and terms:
            dot = sum(self.dismissed.get(t, 0.0) * self.idf[t] for t in terms)
            x_norm = math.sqrt(sum(self.idf[t] ** 2 for t in terms))
            if dot > 0:
                parts.append((-W_DISMISSED * dot / (self.dismissed_norm * x_norm), "like ones you hid"))
        if eligibility_warnings(h.eligibility, taste.profile):
            parts.append((-W_ELIGIBILITY, "you may not be eligible"))
        usd = prize_usd(h.prize)
        if usd:
            parts.append((W_PRIZE * min(1.0, math.log10(1 + usd) / 5), f"prize ≈ ${usd:,.0f}" if usd >= 1000 else None))
        if taste.mode is not None and h.mode is taste.mode:
            parts.append((W_MODE, f"{h.mode.value}, like most you track"))
        if (taste.profile.country and h.mode in (Mode.OFFLINE, Mode.HYBRID)
                and h.country_code == taste.profile.country):
            parts.append((W_REGION, "in your country"))
        nd = h.next_deadline(self.now)
        if nd is not None:  # what you can still act on soon: within the taste, sooner first
            left = (nd.at - self.now).total_seconds() / 86400
            parts.append((W_SOON * max(0.0, 1 - left / SOON_DAYS), None))
        total = sum(c for c, _ in parts)
        return total, _reasons(parts)


def _reasons(parts: list[tuple[float, str | None]]) -> list[str]:
    """Up to three: what raised it most, then what lowered it most; a part
    too small to matter says nothing. What lowered it is a warning (you may not
    be eligible): it keeps a place however many things raised it, so two
    reasons for and the strongest against are shown, not three for."""
    up = [r for c, r in sorted(parts, key=lambda p: -p[0]) if c >= SHOWN and r]
    down = [r for c, r in sorted(parts, key=lambda p: p[0]) if c <= -SHOWN and r]
    shown_up = up[:2] if down else up[:3]
    out = shown_up + down[: 3 - len(shown_up)]
    return out or ["no clear match with what you like yet"]


def rank(rows: list[Listing], taste: Taste | None, now: datetime | None = None) -> Ranked:
    """``rows`` (in deadline order) in "For you" order. ``taste`` None: a
    signed-out visitor, who gets the deadline order and a note."""
    if taste is None:
        return Ranked(list(rows), note="Sorted by deadline: sign in, and “For you” will use your skills "
                                       "and the hackathons you track.")
    if taste.cold:
        return Ranked(list(rows), note=COLD_NOTE)
    scorer = _Scorer(taste, rows, now or utcnow())
    scored = [(scorer.score(lst), lst) for lst in rows]
    out = sorted(scored, key=lambda x: -round(x[0][0], 9))  # stable: ties keep the deadline order
    return Ranked([lst for _, lst in out], reasons={lst.primary.uid: r for (_, r), lst in out},
                  scores={lst.primary.uid: s for (s, _), lst in out})
