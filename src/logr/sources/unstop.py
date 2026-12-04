"""Unstop — public search API used by unstop.com/hackathons.

Endpoint: GET https://unstop.com/api/public/opportunity/search-result
  ?opportunity=hackathons&oppstatus=open&page=N&per_page=30
Laravel-style pagination (``data.last_page``). Registration window is in
``regnRequirements.start_regn_dt/end_regn_dt``; ``end_date`` is the
opportunity's overall end.

Enrichment: GET https://unstop.com/api/public/competition/<id> returns
``data.competition.rounds[].details[]`` with exact IST start/end per round
(screening, ideation, prototype, finale...). Rounds flagged ``is_hidden`` are
internal (e.g. auto-screening tied to registration) and are skipped.

Model v3 facts, all from the listing (recorded in tests/fixtures/unstop_v3.json):
``subtype`` (kind); ``filters[type=eligible]`` and the JSON string
``regnRequirements.eligibility`` (who may enter); ``isPaid`` and
``payment_services[].amount`` (entry fee, in rupees); per-rank ``prizes[]``;
``address_with_country_logo`` (city, state, country). Unstop states times as
UTC offsets, not a zone, so ``event_tz`` stays unknown.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

from logr.countries import country_code
from logr.models import (
    Eligibility,
    Hackathon,
    Level,
    Mode,
    Money,
    Place,
    Prize,
    Round,
    RoundKind,
    Source,
    classify_round,
)
from logr.sources.base import (
    Connector,
    clean,
    currency_code,
    each_event,
    iso,
    kind_of,
    number,
    parse_dt,
    rounds_json,
)

API = "https://unstop.com/api/public/opportunity/search-result"
DETAIL = "https://unstop.com/api/public/competition/{id}"
_SYMBOL = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}
# Unstop takes registration fees in rupees and sends prizes without a currency as rupees
CURRENCY = "INR"


def _prize(prizes: list[dict[str, Any]] | None) -> str | None:
    if not prizes:
        return None
    by_ccy: dict[str, float] = {}
    for p in prizes:
        if not isinstance(p, dict):
            continue
        cash = number(p.get("cash"))
        if cash is not None and cash > 0:
            ccy = currency_code(p.get("currencyCode")) or "INR"
            by_ccy[ccy] = by_ccy.get(ccy, 0) + cash
    if not by_ccy:
        return None
    return " + ".join(f"{_SYMBOL.get(c, c + ' ')}{amt:,.0f}" for c, amt in by_ccy.items())


_RANK_NUM = re.compile(r"(\d{1,3})(?:st|nd|rd|th)?(?:\s+(?:prize|place|position))?")
_RANK_WORD = re.compile(r"(first|second|third|fourth|fifth)(?:\s+(?:prize|place|position))?")
_ORDINAL = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}


def parse_rank(label: Any) -> tuple[int | None, str | None]:
    """A prize's ``rank`` -> ``(place, None)`` when it plainly names one ("1",
    "2nd", "3rd Prize", "Winner"), else ``(None, the organizer's words)``.
    "Runner Up" stays words: organizers write "Second Runner Up" for 2nd place
    as well as 3rd (fixture: Divergent Merch Design Challenge)."""
    if label is None or isinstance(label, bool):
        return None, None
    if isinstance(label, int):
        return (label, None) if 1 <= label <= 999 else (None, None)
    text = clean(label)
    if not text:
        return None, None
    low = text.lower()
    if m := _RANK_NUM.fullmatch(low):
        return (int(m[1]), None) if int(m[1]) >= 1 else (None, text)
    if m := _RANK_WORD.fullmatch(low):
        return _ORDINAL[m[1]], None
    if low in ("winner", "winners"):
        return 1, None
    return None, text


_PLACEMENT = (("pre_placement_internship", "Pre-placement internship"),
              ("pre_placement_opportunity", "Pre-placement offer"))


def parse_prizes(prizes: Any) -> list[Prize]:
    """Unstop's ``prizes[]``, one Prize each. ``others`` is the organizer's
    "other rewards" box (certificates, internships); a row with neither cash,
    another reward nor a name of its own says nothing and is dropped."""
    out = []
    for p in prizes if isinstance(prizes, list) else []:
        if not isinstance(p, dict):
            continue
        rank, title = parse_rank(p.get("rank"))
        cash = number(p.get("cash"))
        amount = cash if cash is not None and cash > 0 else None
        currency = currency_code(p.get("currencyCode") or CURRENCY) if amount is not None else None
        rewards = [clean(p.get("others")), *(label for key, label in _PLACEMENT if p.get(key))]
        non_cash = "; ".join(r for r in rewards if r) or None
        if amount is None and non_cash is None and title is None:
            continue
        out.append(Prize(rank=rank, title=title, amount=amount, currency=currency, non_cash=non_cash))
    return out


# Unstop's "eligible" filter names (and regnRequirements sectors) that say a stage of life
_FILTER_LEVELS = {
    "undergraduate": Level.UNDERGRAD, "postgraduate": Level.GRAD,
    "fresher": Level.PROFESSIONAL, "freshers": Level.PROFESSIONAL, "professionals": Level.PROFESSIONAL,
    "working professionals": Level.PROFESSIONAL, "experienced professionals": Level.PROFESSIONAL,
    "school students": Level.HIGH_SCHOOL,
}
_SECTOR_LEVELS = {"fresher": Level.PROFESSIONAL, "professional": Level.PROFESSIONAL,
                  "professionals": Level.PROFESSIONAL, "experienced": Level.PROFESSIONAL}
_STUDENT_SECTORS = {"students"}
_STUDENT_LEVELS = {Level.UNDERGRAD, Level.GRAD}
_ANY_STUDENT = _STUDENT_LEVELS | {Level.HIGH_SCHOOL}
_STUDENTS = re.compile(r"\bstudents?\b", re.I)
_EVERYONE = {"all", "everyone"}


def _sectors(regn: Any) -> list[str]:
    """``regnRequirements.eligibility`` is a JSON string; its ``sector`` lists
    who may register ("students", "fresher"). Unreadable -> []."""
    raw = regn.get("eligibility") if isinstance(regn, dict) else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    sector = raw.get("sector") if isinstance(raw, dict) else None
    return [s.strip().lower() for s in sector if isinstance(s, str) and s.strip()] if isinstance(sector, list) else []


def _admits_students(names: list[str], sectors: list[str]) -> bool:
    """The form or a filter lets students in ("Engineering Students"; a
    school-students filter names its own level)."""
    return bool(set(sectors) & _STUDENT_SECTORS) or any(
        _STUDENTS.search(n) and n.lower() not in _FILTER_LEVELS for n in names)


def parse_eligibility(x: dict[str, Any]) -> Eligibility | None:
    names = [n for f in x.get("filters") or [] if isinstance(f, dict) and f.get("type") == "eligible"
             if (n := clean(f.get("name")))]
    sectors = _sectors(x.get("regnRequirements"))
    if not names and not sectors:
        return None
    levels = {_FILTER_LEVELS[n.lower()] for n in names if n.lower() in _FILTER_LEVELS}
    levels |= {_SECTOR_LEVELS[s] for s in sectors if s in _SECTOR_LEVELS}
    if levels and not levels & _ANY_STUDENT and _admits_students(names, sectors):
        # "students and freshers": the levels named are only part of who may
        # enter, and a student must not read "for professionals"
        levels |= _STUDENT_LEVELS
    students_only: bool | None
    if sectors:
        # the registration form's own rule; a sector Logr doesn't know leaves it open
        if set(sectors) <= _STUDENT_SECTORS:
            students_only = True
        elif any(_SECTOR_LEVELS.get(s) is Level.PROFESSIONAL or s in _EVERYONE for s in sectors):
            students_only = False
        else:
            students_only = None
    else:
        # filter names list disciplines ("Engineering Students", "Law"); only "All"
        # or a non-student group answers the question
        everyone = any(n.lower() in _EVERYONE for n in names)
        students_only = False if everyone or Level.PROFESSIONAL in levels else None
    return Eligibility(students_only=students_only, levels=sorted(levels, key=list(Level).index),
                       raw_text=", ".join(names) or None)


def parse_entry_fee(x: dict[str, Any]) -> Money | None:
    """Free only when ``isPaid`` says so; paid -> the cheapest required fee
    (unknown if none is given); no ``isPaid`` -> unknown."""
    paid = x.get("isPaid")
    if not isinstance(paid, (bool, int)) or paid not in (0, 1):
        return None
    if not paid:
        return Money(amount=0, currency=CURRENCY)
    fees = [a for s in x.get("payment_services") or [] if isinstance(s, dict) and s.get("required", 1)
            if (a := number(s.get("amount"))) is not None and a > 0]
    return Money(amount=min(fees), currency=CURRENCY) if fees else None


def _country(c: Any) -> str | None:
    if isinstance(c, dict):  # {"name": "India", "alpha_2": "in", "iso": "IN", ...}
        return country_code(c.get("iso")) or country_code(c.get("alpha_2")) or country_code(c.get("name"))
    return country_code(c)


def parse_place(addr: Any) -> Place | None:
    if not isinstance(addr, dict):
        return None
    city, region = clean(addr.get("city")), clean(addr.get("state"))
    code = _country(addr.get("country")) or country_code(addr.get("country_code"))
    if not (city or region or code):
        return None
    return Place(city=city, region=region, country_code=code)


def parse_rounds(data: dict[str, Any]) -> list[Round]:
    comp = (data.get("data") or {}).get("competition") or {}
    out = []
    for r in sorted(comp.get("rounds") or [], key=lambda r: r.get("round_order") or 0):
        if r.get("is_hidden"):
            continue
        for d in r.get("details") or []:
            name = clean(d.get("title"))
            if not name:
                continue
            start, end = parse_dt(d.get("start_date")), parse_dt(d.get("end_date"))
            if start or end:
                out.append(Round(name=name, kind=classify_round(name), starts_at=start, ends_at=end))
    return out


def rounds_patch(rounds: list[Round]) -> dict[str, Any]:
    patch: dict[str, Any] = {"rounds": rounds_json(rounds)}
    subs = [r.ends_at for r in rounds if r.kind is RoundKind.SUBMISSION and r.ends_at]
    if subs:
        patch["submission_deadline"] = iso(max(subs))
    events = [r.starts_at for r in rounds if r.kind is RoundKind.EVENT and r.starts_at]
    if events:
        patch["starts_at"] = iso(min(events))
    return patch


class UnstopConnector(Connector):
    source = Source.UNSTOP
    can_enrich = True

    def enrich(self, h: Hackathon) -> dict[str, Any] | None:
        rounds = parse_rounds(self.http.get_json(DETAIL.format(id=h.source_id)))
        return rounds_patch(rounds) if rounds else None

    def fetch(self) -> Iterator[Hackathon]:
        page = 1
        while page <= self.max_pages:
            data = self.http.get_json(
                API,
                params={"opportunity": "hackathons", "oppstatus": "open", "page": page, "per_page": 30},
            )
            yield from self.parse(data)
            body = data.get("data") or {}
            if not body.get("data") or page >= (body.get("last_page") or 1):
                return
            page += 1

    @staticmethod
    def parse(data: dict[str, Any]) -> Iterator[Hackathon]:
        return each_event(Source.UNSTOP, (data.get("data") or {}).get("data"), _event)


def _event(x: dict[str, Any]) -> Hackathon:
    regn = x.get("regnRequirements") or {}
    region = (x.get("region") or "").lower()
    mode = {"online": Mode.ONLINE, "offline": Mode.OFFLINE, "hybrid": Mode.HYBRID}.get(region, Mode.UNKNOWN)
    addr = x.get("address_with_country_logo") or {}
    place = ", ".join(p for p in (addr.get("city"), addr.get("state")) if p) or None
    url = x.get("seo_url") or f"https://unstop.com/{x.get('public_url', '')}"
    return Hackathon(
        source=Source.UNSTOP,
        source_id=str(x["id"]),
        title=clean(x.get("title")) or "Untitled",
        url=url,
        organizer=clean((x.get("organisation") or {}).get("name")),
        mode=mode,
        location=None if mode is Mode.ONLINE else place,
        themes=[w["name"] for w in x.get("workfunction") or [] if w.get("name")][:6],
        prize=_prize(x.get("prizes")),
        participants=x.get("registerCount"),
        team_size_min=regn.get("min_team_size"),
        team_size_max=regn.get("max_team_size"),
        image_url=x.get("logoUrl2"),
        registration_opens_at=parse_dt(regn.get("start_regn_dt")),
        registration_closes_at=parse_dt(regn.get("end_regn_dt")),
        ends_at=parse_dt(x.get("end_date")),
        kind=kind_of(x.get("subtype")),
        eligibility=parse_eligibility(x),
        entry_fee=parse_entry_fee(x),
        place=None if mode is Mode.ONLINE else parse_place(addr),
        prizes=parse_prizes(x.get("prizes")),
    )
