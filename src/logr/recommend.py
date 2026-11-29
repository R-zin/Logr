"""Suggest open hackathons you're likely to want, with the reasons why.

There is no training data here (Logr can't know who won what), so this is a
transparent score, not a learned model. Every point added comes with a reason
the user can check:

- **interests**: the ``skills`` pref (e.g. "AI, web3, healthcare") plus the themes
  and title words of hackathons you track, weighted by how far you went
  (won/shortlisted/submitted count more than "interested");
- **fit**: the modes and cities you tend to pick, and your usual team size;
- **practicality**: enough time left to act (not closing in hours, not months
  away), and the prize, on a log scale so big prizes don't drown everything.

Already-tracked, closed and delisted hackathons are never suggested.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from logr.dedupe import Listing, group
from logr.models import Hackathon, Mode
from logr.searches import prize_usd, region_matches
from logr.tracking import Status, Tracked

STATUS_WEIGHT = {
    Status.INTERESTED: 1.0, Status.REGISTERED: 2.0, Status.TEAM_FORMED: 2.5, Status.SUBMITTED: 3.0,
    Status.SHORTLISTED: 3.5, Status.WON: 4.0, Status.LOST: 2.5, Status.WITHDRAWN: 0.5,
}
_STOP = {"hackathon", "hack", "hacks", "the", "and", "for", "with", "2025", "2026", "2027", "challenge",
         "edition", "season", "build", "builders", "innovation", "summit", "india", "global", "online",
         "offline", "event", "day", "week", "fest", "presents"}
_WORD = re.compile(r"[a-z][a-z0-9+#.]{1,}")


def normalize_skills(value: str) -> str:
    """Validate the ``skills`` pref: comma-separated, at most 20 items of at most
    40 characters each. Returns the cleaned value; ValueError otherwise."""
    items: list[str] = []
    for raw in value.split(","):
        item = " ".join(raw.split())
        if not item:
            continue
        if len(item) > 40:
            raise ValueError(f"{item[:20]}… is too long (40 characters max per skill)")
        if item.lower() not in (i.lower() for i in items):
            items.append(item)
    if not items:
        raise ValueError("list at least one skill, e.g. 'AI, web3, healthcare'")
    if len(items) > 20:
        raise ValueError("20 skills at most")
    return ", ".join(items)


def _words(text: str) -> set[str]:
    return {w.strip(".") for w in _WORD.findall(text.lower())} - _STOP


# Theme labels that say nothing about the subject.
GENERIC_THEMES = {"open ended", "beginner friendly", "other", "others", "general", "misc", "miscellaneous",
                  "any", "all", "open innovation", "none", "quizzes treasure hunt"}


def theme_phrases(h: Hackathon) -> dict[str, str]:
    """normalized phrase → display form, e.g. "Machine Learning/AI" → {"machine learning", "ai"}."""
    out: dict[str, str] = {}
    for theme in h.themes:
        for part in re.split(r"[/,&|+]", theme):
            disp = " ".join(part.split())
            key = disp.lower()
            if key and key not in GENERIC_THEMES and len(key) <= 40:
                out.setdefault(key, disp)
    return out


def _topic_words(h: Hackathon) -> set[str]:
    words = _words(h.title)
    for phrase in theme_phrases(h):
        words |= _words(phrase) or {phrase}
    return words


def _skill_matches(skill: str, h: Hackathon, words: set[str]) -> bool:
    sw = _words(skill) or {skill.lower()}
    return sw <= words or skill.lower() in theme_phrases(h)


@dataclass
class Profile:
    interests: Counter = field(default_factory=Counter)  # word → weight
    skills: list[str] = field(default_factory=list)  # as the user typed them
    modes: Counter = field(default_factory=Counter)
    places: Counter = field(default_factory=Counter)  # first part of tracked locations, e.g. "bengaluru"
    labels: dict[str, str] = field(default_factory=dict)  # theme key → display form
    team_size: int | None = None
    history: int = 0  # how many tracked hackathons the profile was built from

    @property
    def empty(self) -> bool:
        return not self.skills and not self.interests and not self.modes


def build_profile(tracked: list[Tracked], records: dict[str, Hackathon], skills: str | None) -> Profile:
    p = Profile()
    for raw in (skills or "").split(","):
        sk = " ".join(raw.split())
        if sk:
            p.skills.append(sk)
    sizes = []
    for t in tracked:
        h = records.get(t.uid)
        if h is None:
            continue
        p.history += 1
        weight = STATUS_WEIGHT.get(t.status, 1.0)
        for key, disp in theme_phrases(h).items():  # themes, not titles: titles are mostly names
            p.interests[key] += weight
            p.labels.setdefault(key, disp)
        if h.mode is not Mode.UNKNOWN:
            p.modes[h.mode] += weight
        if h.location:
            p.places[h.location.split(",")[0].strip().lower()] += weight
        if t.team:
            sizes.append(len(t.team) + 1)
    if sizes:
        p.team_size = round(sum(sizes) / len(sizes))
    return p


@dataclass
class Suggestion:
    listing: Listing
    score: float
    reasons: list[str]

    @property
    def hackathon(self) -> Hackathon:
        return self.listing.primary


def _fmt_money(usd: float) -> str:
    return f"${usd:,.0f}" if usd < 10_000 else f"${usd / 1000:,.0f}k"


def score(h: Hackathon, p: Profile, now: datetime) -> tuple[float, list[str]]:
    s, reasons = 0.0, []

    # interests: your stated skills count most, then themes of hackathons you track
    words = _topic_words(h)
    skill_hits = [sk for sk in p.skills if _skill_matches(sk, h, words)]
    if skill_hits:
        s += 4.0 + 2.0 * (len(skill_hits) - 1)
        reasons.append("matches your skills: " + ", ".join(skill_hits[:3]))
    phrases = theme_phrases(h)
    hist = sorted(((p.interests[k], k) for k in phrases if p.interests.get(k)), reverse=True)[:3]
    if hist:
        s += min(sum(w for w, _ in hist), 6.0)
        reasons.append("like ones you track: " + ", ".join(p.labels.get(k, phrases[k]) for _, k in hist))

    # fit: mode and place
    total_modes = sum(p.modes.values())
    if total_modes and h.mode is not Mode.UNKNOWN:
        share = p.modes[h.mode] / total_modes
        if share >= 0.5:
            s += 2.0 * share
            reasons.append(f"{h.mode} like most you track")
    if h.mode in (Mode.OFFLINE, Mode.HYBRID) and h.location and p.places:
        near = next((pl for pl, _ in p.places.most_common(5) if region_matches(pl, h.location)), None)
        if near:
            s += 3.0
            reasons.append(f"in {near.title()}, where you've joined before")

    # team size
    if p.team_size and (h.team_size_min or h.team_size_max):
        lo, hi = h.team_size_min or 1, h.team_size_max or 99
        if lo <= p.team_size <= hi:
            s += 1.0
            reasons.append(f"fits your usual team of {p.team_size}")
        else:
            s -= 2.0

    # time to act
    nd = h.next_deadline(now)
    if nd:
        left = nd.at - now
        if left < timedelta(hours=24):
            s -= 3.0
        elif left <= timedelta(days=21):
            s += 1.5
            reasons.append(f"{nd.label} in {left.days} day{'s' if left.days != 1 else ''}")
        elif left > timedelta(days=90):
            s -= 0.5

    # prize (log scale)
    usd = prize_usd(h.prize)
    if usd and usd >= 100:
        s += min(math.log10(usd) - 1.5, 3.0)
        if usd >= 1000:
            reasons.append(f"prize about {_fmt_money(usd)}")
    return s, reasons


def recommend(
    items: list[Hackathon],
    tracked: list[Tracked],
    *,
    now: datetime,
    skills: str | None = None,
    limit: int = 10,
    best_records: dict[str, Hackathon] | None = None,
) -> tuple[list[Suggestion], Profile]:
    """Top ``limit`` open, untracked hackathons for this user."""
    listings = group(items)
    by_uid = {h.uid: lst for lst in listings for h in lst.all}
    records = best_records or {uid: lst.primary for uid, lst in by_uid.items()}
    profile = build_profile(tracked, records, skills)
    tracked_uids = {t.uid for t in tracked}

    out = []
    for lst in listings:
        if any(h.uid in tracked_uids for h in lst.all):
            continue
        h = lst.primary
        if not h.is_open(now) or h.next_deadline(now) is None:
            continue
        s, reasons = score(h, profile, now)
        out.append(Suggestion(lst, round(s, 2), reasons))
    # Ties (common for a cold start) go to the soonest deadline you can still make.
    out.sort(key=lambda sg: (-sg.score, sg.hackathon.next_deadline(now).at))
    return out[:limit], profile
