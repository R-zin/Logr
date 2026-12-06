"""Logr keeps facts and links about a hackathon, never the source's own prose
(PLAN.md 7.5, docs/SOURCES.md). This runs every recorded fixture through the
real sync path (listing parse, detail-page enrichment, the store) and checks
what ends up in the database.

The rule, and why:
1. Stored listing fields are an explicit allow-list of facts (``FACT_FIELDS``):
   title, link, organizer, mode, place, themes, prize, counts, team size,
   dates and the round timeline. A new field must be added here on purpose,
   which is when someone should ask "is this a fact or copied text?". A short
   tagline would pass a length check, so the allow-list is what stops it.
2. Every stored string other than a link is one line of at most
   ``MAX_FACT_CHARS`` (200) characters. The longest fact in the fixtures is a
   venue address of about 130; titles, places, prizes, themes and round names
   are labels well under that. An event description or "about" text, even a
   short one, is a paragraph: several sentences, usually line breaks, and well
   over 200 characters. So the cap keeps every real fact and catches prose.
3. Links (``url``, ``image_url``) are http(s) URLs: a link is a fact.
4. The fixtures are "poisoned" with description-like fields (long and short)
   under the names sources really use; none of that text may be stored
   anywhere in the database, including the enrichment cache.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

import logr.sync
from logr.http import Http
from logr.models import Hackathon, Source
from logr.sources import CONNECTORS
from logr.store import Store
from logr.sync import SyncOptions, sync

FIX = Path(__file__).parent / "fixtures"
MAX_FACT_CHARS = 200
LINK_FIELDS = {"url", "image_url", "submission", "gallery", "participants"}  # the last three: Hackathon.links
FACT_FIELDS = {
    "source", "source_id", "title", "url", "organizer", "mode", "location", "themes", "prize",
    "participants", "team_size_min", "team_size_max", "image_url",
    "registration_opens_at", "registration_closes_at", "submission_deadline", "starts_at", "ends_at",
    "approx_fields", "rounds",
    # model v3 (Phase 8.1): structured facts; their free-text parts are capped by the model
    "kind", "eligibility", "entry_fee", "place", "event_tz", "prizes", "application_required", "links",
    "winners_announced", "owner", "suggested_by",
}
ROUND_FIELDS = {"name", "kind", "starts_at", "ends_at"}
# fixtures are from late November 2026: sync "then", so listings are open and get detail requests
WHEN = datetime(2026, 11, 20, tzinfo=UTC)

MARK = "COPIEDPROSE"
LONG = (f"{MARK} Join us for an unforgettable weekend of building. This hackathon brings together "
        "students, designers and engineers to solve real problems.\n\nPrizes, mentors, swag and food "
        "await. Read the rules carefully before you register, and bring your laptop.")
SHORT = f"{MARK} Build. Ship. Win."
# description-like keys the sources (or ones like them) send
PROSE_KEYS = ("description", "desc", "tagline", "about", "summary", "details", "description_md",
              "eligibility_requirement_invite_only_description", "rules", "intro")


def poison(item: dict[str, Any]) -> dict[str, Any]:
    for k in PROSE_KEYS:
        if not item.get(k):  # fixtures carry some of these as null ("tagline": null)
            item[k] = LONG if len(k) % 2 else SHORT
    return item


def _load(name: str) -> Any:
    return json.loads((FIX / name).read_text())


def poisoned_payloads() -> dict[str, Any]:
    devpost = _load("devpost.json")
    for h in devpost["hackathons"]:
        poison(h)
    devfolio = _load("devfolio.json")
    for hit in devfolio["hits"]["hits"]:
        poison(hit["_source"])
        poison(hit["_source"]["hackathon_setting"])
    unstop = _load("unstop.json")
    for x in unstop["data"]["data"]:
        poison(x)
    comp = _load("unstop_competition.json")
    poison(comp["data"]["competition"])
    for r in comp["data"]["competition"]["rounds"]:
        poison(r)
        for d in r["details"]:
            poison(d)
    h2s = _load("hack2skill.json")
    for bucket in ("flagshipEvents", "communityEvents"):
        for e in h2s["data"][bucket]:
            poison(e)
    luma = _load("luma.json")
    for e in luma["entries"]:
        poison(e)
        poison(e["event"])
    # Phase 8.1: the model v3 fixtures (eligibility, fees, prizes, an invite-only event) go through it too
    unstop["data"]["data"] += [poison(x) for x in _load("unstop_v3.json")["data"]["data"]]
    devpost["hackathons"] += [poison(h) for h in _load("devpost_v3.json")["hackathons"]]
    dates = (FIX / "devpost_dates.html").read_text().replace(
        '<div id="challenge-dates">', f'<div class="description"><p>{LONG}</p></div><div id="challenge-dates">')
    # Phase 8.5 sources
    hackclub = [poison(e) for e in _load("hackclub.json")]
    hackerearth = _load("hackerearth.json")
    for e in hackerearth["response"]:
        poison(e)
    return {"devpost": devpost, "devfolio": devfolio, "unstop": unstop, "unstop_competition": comp,
            "hack2skill": h2s, "luma": luma, "devpost_dates": dates, "hackclub": hackclub,
            "mlh": _poisoned_mlh(), "hackquest": _poisoned_hackquest(), "hackerearth": hackerearth}


def _poisoned_mlh() -> str:
    """MLH's page with prose planted in every event (its data is JSON in a script tag)."""
    page = (FIX / "mlh.html").read_text()
    m = re.search(r'(<script data-page="app" type="application/json">)(.*?)(</script>)', page, re.S)
    assert m, "mlh.html has no data-page script"
    data = json.loads(m.group(2))
    for e in data["props"]["upcomingEvents"] + data["props"]["pastEvents"]:
        poison(e)
        poison(e["customFields"])
    return page[:m.start(2)] + json.dumps(data).replace("/", "\\/") + page[m.end(2):]


def _poisoned_hackquest() -> str:
    """HackQuest's page with prose planted in every hackathon. Its data is a React
    stream split over script tags; the hackathon lists are ``<id>:{"data":[...]}`` rows."""
    page = (FIX / "hackquest.html").read_text()
    chunks = re.findall(r"self\.__next_f\.push\((\[.*?\])\)</script>", page, re.S)
    stream = "".join(json.loads(c)[1] for c in chunks)

    def plant(m: re.Match[str]) -> str:
        rows = json.loads(m.group(2))
        for h in rows["data"]:
            poison(h)
            poison(h["info"])
        return f"{m.group(1)}:{json.dumps(rows)}"

    stream, n = re.subn(r'^([0-9a-f]+):(\{"data":\[.*)$', plant, stream, flags=re.M)
    assert n >= 2, "hackquest.html has no hackathon lists"
    return f"<html><body><script>self.__next_f.push({json.dumps([1, stream])})</script></body></html>"


def fixture_http(payloads: dict[str, Any], served: set[str]) -> Http:
    def handler(req: httpx.Request) -> httpx.Response:
        host, path = req.url.host, req.url.path
        if path.endswith("/details/dates"):
            served.add("devpost_dates")
            return httpx.Response(200, text=payloads["devpost_dates"])
        if host == "devpost.com":
            name = "devpost"
        elif host == "api.devfolio.co":
            name = "devfolio"
        elif host == "unstop.com" and "/competition/" in path:
            name = "unstop_competition"
        elif host == "unstop.com":
            name = "unstop"
        elif host == "hack2skill.com":
            name = "hack2skill"
        elif host == "api.lu.ma":
            name = "luma"
        elif host == "hackathons.hackclub.com":
            name = "hackclub"
        elif host == "www.mlh.com":
            name = "mlh"
        elif host == "www.hackquest.io":
            name = "hackquest"
        elif host == "www.hackerearth.com":
            name = "hackerearth"
        else:
            return httpx.Response(404)
        served.add(name)
        body = payloads[name]
        return httpx.Response(200, text=body) if isinstance(body, str) else httpx.Response(200, json=body)

    return Http(httpx.Client(transport=httpx.MockTransport(handler)), min_interval=0, retries=0)


@pytest.fixture(scope="module")
def synced(tmp_path_factory) -> Store:
    mp = pytest.MonkeyPatch()
    # every connector, including those off by default until their owners agree (DEFAULT_OFF)
    mp.setenv("LOGR_SOURCES", ",".join(s.value for s in CONNECTORS))
    mp.setattr(logr.sync, "utcnow", lambda: WHEN)
    served: set[str] = set()
    store = Store(tmp_path_factory.mktemp("facts") / "facts.db")
    try:
        reports = sync(store, None, http=fixture_http(poisoned_payloads(), served),
                       options=SyncOptions(connector_opts={s: {"max_pages": 1} for s in CONNECTORS}))
    finally:
        mp.undo()
    assert all(r.error is None for r in reports), [r.error for r in reports]
    # every fixture was used, and both enrichers wrote to the cache
    assert served == {"devpost", "devfolio", "unstop", "unstop_competition", "hack2skill", "luma", "devpost_dates",
                      "hackclub", "mlh", "hackquest", "hackerearth"}
    enriched = {r.source: r.enriched for r in reports}
    assert enriched[Source.DEVPOST] > 0 and enriched[Source.UNSTOP] > 0
    return store


def _strings(value: Any, path: str):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(v, f"{path}.{k}")
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, f"{path}[]")
    elif isinstance(value, str):
        yield path, value


def _check_record(where: str, data: dict[str, Any]) -> list[str]:
    problems = [f"{where}: field {k!r} isn't an allowed fact" for k in sorted(set(data) - FACT_FIELDS)]
    for r in data.get("rounds") or []:
        problems += [f"{where}: round field {k!r} isn't an allowed fact" for k in sorted(set(r) - ROUND_FIELDS)]
    for path, s in _strings(data, where):
        key = path.rsplit(".", 1)[-1]
        if key in LINK_FIELDS:
            if not re.fullmatch(r"https?://\S+", s):
                problems.append(f"{path}: not a link: {s[:60]!r}")
        elif len(s) > MAX_FACT_CHARS or "\n" in s:
            problems.append(f"{path}: {len(s)} characters of free text: {s[:60]!r}")
    return problems


def test_every_source_was_synced_from_its_fixture(synced):
    by_source = {h.source for h in synced.all(include_delisted=True)}
    assert by_source == set(CONNECTORS)


def test_listings_store_only_short_facts_and_links(synced):
    rows = synced.db.execute("SELECT uid, data FROM hackathons").fetchall()
    assert len(rows) >= 10
    problems = [p for uid, data in rows for p in _check_record(uid, json.loads(data))]
    assert problems == []


def test_the_enrichment_cache_keeps_extracted_facts_not_pages(synced):
    rows = synced.db.execute("SELECT uid, patch, error FROM enrichments").fetchall()
    assert rows and all(err is None for _, _, err in rows)
    patches = {uid: json.loads(p) for uid, p, _ in rows if p}
    assert any(p.get("rounds") for p in patches.values())
    problems = [p for uid, patch in patches.items() for p in _check_record(f"enrichment {uid}", patch)]
    assert problems == []


def test_no_copied_description_text_is_stored_anywhere(synced):
    dump = "\n".join(synced.db.iterdump())
    assert MARK not in dump


def test_the_listing_model_holds_only_facts():
    # Adding a field to Hackathon is a deliberate choice: is it a fact or copied text?
    # Update FACT_FIELDS (and docs/SOURCES.md, "What Logr stores") only for facts.
    assert set(Hackathon.model_fields) - {"fetched_at"} == FACT_FIELDS


def test_the_v3_facts_were_stored(synced):
    # the guard above only means something if the new fields were really synced
    nexus, invite = synced.get("unstop:1825823"), synced.get("devpost:39001")
    assert nexus.eligibility.raw_text == "Engineering Students, Undergraduate" and nexus.entry_fee.amount == 599
    assert nexus.prizes[0].non_cash == "The best work gets an internship offer"
    assert invite.eligibility.raw_text == "Open to Acme Corp employees and invited partners only."


def test_who_is_invited_is_the_one_statement_kept_and_it_is_capped():
    # Devpost's eligibility text for an invite-only event is the source's own words
    # (Eligibility.raw_text, PLAN.md 8.1): kept as one line of at most 200 characters.
    # For any other event the same field is ignored (the poisoned sync above).
    item = poison(_load("devpost_v3.json")["hackathons"][0] | {"eligibility_requirement_invite_only_description": LONG})
    (h,) = CONNECTORS[Source.DEVPOST].parse({"hackathons": [item]})
    data = h.model_dump(mode="json", exclude={"fetched_at"})
    assert _check_record(h.uid, data) == []
    assert h.eligibility.raw_text.startswith(MARK) and len(h.eligibility.raw_text) <= MAX_FACT_CHARS
    rest = json.dumps(data | {"eligibility": None})
    assert MARK not in rest, "source wording leaked outside eligibility.raw_text"


def test_the_rule_catches_prose():
    # the checker itself: a description, a long field, a non-link "url" and a new field are reported
    bad = {"title": "x", "url": "javascript:alert(1)", "location": LONG, "description": "Build."}
    found = _check_record("t", copy.deepcopy(bad))
    assert len(found) == 3 and any("description" in p for p in found) and any("link" in p for p in found)
