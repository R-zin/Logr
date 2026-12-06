"""Phase 8.5 connectors: Hack Club, MLH, HackQuest and HackerEarth.

Fixtures (tests/fixtures/), each recorded once on 2026-12-04 with Logr's own
User-Agent after checking the site's robots.txt, then trimmed to a handful of
events with anything personal removed:

- ``hackclub.json``: GET https://hackathons.hackclub.com/api/events/upcoming/
  (no robots.txt on that host). 5 of 15 events kept.
- ``mlh.html``: GET https://www.mlh.com/seasons/2027/events?region=AMER
  (robots.txt allows /seasons/). 5 of 24 upcoming events and 1 past event
  kept; the page's head (fonts, analytics) replaced by a title and one script.
  Page 2 (``&upcoming_page=2``) was fetched once to confirm how the listing pages.
- ``hackquest.html``: GET https://www.hackquest.io/hackathons (robots.txt
  disallows /api/, which Logr never calls). The React stream keeps the "All
  Hackathon" list (2 events, as served), the "Past Hackathon" list (1 of 3), and
  a text row whose recorded content (avatar links) was replaced. Participants'
  ids, avatars and usernames, signed image URLs and the events' prose were removed.
- ``hackerearth.json``: GET https://www.hackerearth.com/chrome-extension/events/
  (robots.txt allows it). All 3 events kept; descriptions removed.

No test here reaches the network: requests go to ``httpx.MockTransport``.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from logr import cli
from logr.api import create_app
from logr.auth import AuthConfig
from logr.dedupe import group
from logr.http import Http
from logr.models import Eligibility, Kind, Level, Mode, Place, RoundKind, Source
from logr.sources import CONNECTORS, DEFAULT_OFF, images_allowed
from logr.sources.devfolio import DevfolioConnector
from logr.sources.devpost import DevpostConnector
from logr.sources.hackclub import HackClubConnector
from logr.sources.hackerearth import HackerEarthConnector
from logr.sources.hackquest import HackQuestConnector, rsc_rows
from logr.sources.mlh import MLHConnector, mlh_time, season_for
from logr.store import Store
from logr.sync import sync

FIX = Path(__file__).parent / "fixtures"
NEW = (Source.HACKCLUB, Source.MLH, Source.HACKQUEST, Source.HACKEREARTH)


def text(name: str) -> str:
    return (FIX / name).read_text()


def load(name: str):
    return json.loads(text(name))


def utc(*a: int) -> datetime:
    return datetime(*a, tzinfo=UTC)


def recording_http(answer) -> tuple[Http, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return answer(req)

    return Http(httpx.Client(transport=httpx.MockTransport(handler)), min_interval=0, retries=0), calls


# --- registration -----------------------------------------------------------------


def test_the_new_connectors_are_registered_and_stay_off_by_default():
    for src in NEW:
        assert src in CONNECTORS and CONNECTORS[src].source is src
        assert src in DEFAULT_OFF
        assert images_allowed(src) is False  # nobody has agreed to hotlinking


# --- Hack Club --------------------------------------------------------------------


def test_hackclub_parse_online_event():
    h = list(HackClubConnector.parse(load("hackclub.json")))[0]
    assert h.uid == "hackclub:pMkIJX"
    assert h.title == "Syntax Hacks 2026"
    assert h.url == "https://www.syntaxhacks.org"
    assert h.kind is Kind.HACKATHON
    assert h.mode is Mode.ONLINE and h.location is None and h.place is None
    assert h.starts_at == utc(2026, 12, 14, 5) and h.ends_at == utc(2027, 1, 17, 22)
    # Hack Club publishes no registration cutoff: the start stands in for it, flagged
    assert h.registration_closes_at == h.starts_at
    assert h.approx_fields == ["registration_closes_at"]
    assert h.eligibility == Eligibility(levels=[Level.HIGH_SCHOOL])
    assert h.organizer is None
    assert h.image_url.startswith("https://dash.hackathons.hackclub.com/")


def test_hackclub_parse_in_person_events_with_place():
    items = {h.source_id: h for h in HackClubConnector.parse(load("hackclub.json"))}
    assert list(items) == ["pMkIJX", "pmyIlv", "01xIOo", "r5KIJ4", "r2RIVj"]
    sf = items["pmyIlv"]
    assert sf.title == "Earth Hacks 2027"
    assert sf.mode is Mode.OFFLINE
    assert sf.location == "San Francisco, California, United States"
    assert sf.place == Place(city="San Francisco", region="California", country_code="US",
                             lat=37.7800771, lng=-122.4201615)
    assert (sf.starts_at, sf.ends_at) == (utc(2027, 1, 23, 17), utc(2027, 1, 24, 5, 30))
    hanoi = items["01xIOo"]
    assert hanoi.title == "checkpoint journeys — hanoi"
    assert hanoi.location == "Hà Đông, Hà Nội, Vietnam" and hanoi.country_code == "VN"
    # Hack Club's own events name it as the organiser; others don't say
    assert items["r2RIVj"].organizer == "Hack Club" and sf.organizer is None


@pytest.mark.parametrize("virtual, hybrid, mode", [(True, False, Mode.ONLINE), (False, True, Mode.HYBRID),
                                                   (True, True, Mode.HYBRID), (False, False, Mode.OFFLINE)])
def test_hackclub_mode(virtual, hybrid, mode):
    e = dict(load("hackclub.json")[1], virtual=virtual, hybrid=hybrid)
    h = next(HackClubConnector.parse([e]))
    assert h.mode is mode
    assert (h.place is None) is (mode is Mode.ONLINE)


@pytest.mark.parametrize("website, url", [
    ("hackpeel.ca", "https://hackpeel.ca"),
    ("http://example.org/x", "http://example.org/x"),
    ("javascript:alert(1)", "https://hackathons.hackclub.com/"),
    (None, "https://hackathons.hackclub.com/"),
    ("", "https://hackathons.hackclub.com/"),
])
def test_hackclub_links_are_always_http(website, url):
    e = dict(load("hackclub.json")[0], website=website)
    assert next(HackClubConnector.parse([e])).url == url


def test_hackclub_skips_broken_entries_and_keeps_undated_ones_unflagged():
    good = load("hackclub.json")[0]
    items = list(HackClubConnector.parse([
        dict(good, id=None), dict(good, name="  "), "not an event",
        dict(good, id="x1", start="soon", end=None),
    ]))
    assert [h.source_id for h in items] == ["x1"]
    assert items[0].starts_at is None and items[0].registration_closes_at is None
    assert items[0].approx_fields == []


def test_hackclub_fetch_is_one_request():
    http, calls = recording_http(lambda req: httpx.Response(200, json=load("hackclub.json")))
    items = list(HackClubConnector(http).fetch())
    assert len(items) == 5 and all(h.source is Source.HACKCLUB for h in items)
    assert [str(c.url) for c in calls] == ["https://hackathons.hackclub.com/api/events/upcoming/"]


# --- MLH ----------------------------------------------------------------------------


@pytest.mark.parametrize("value, expected", [
    ("2027-01-08T22:00:00Z", (utc(2027, 1, 8, 22), False)),
    ("2027-01-23T01:11:11Z", (utc(2027, 1, 23), True)),  # MLH's "date only" start
    ("2027-01-24T23:59:59Z", (utc(2027, 1, 24), True)),  # and its "date only" end
    ("2027-01-24T23:59:00Z", (utc(2027, 1, 24, 23, 59), False)),
    ("2027-01-24T01:11:11+05:30", (datetime.fromisoformat("2027-01-24T01:11:11+05:30"), False)),
    ("JAN 23", (None, False)),
    (None, (None, False)),
])
def test_mlh_time(value, expected):
    assert mlh_time(value) == expected


def test_mlh_parse_exact_in_person_event():
    items = list(MLHConnector.parse(text("mlh.html")))
    h = items[0]
    assert h.uid == "mlh:01a16a32-e904-56ac-4c0e-37892fa37521"
    assert h.title == "Hack Cats"
    assert h.url == "https://www.mlh.com/events/hack-cats-cd/prizes"
    assert h.kind is Kind.HACKATHON
    assert h.mode is Mode.OFFLINE
    assert h.location == "Manhattan, Kansas"
    assert h.place == Place(city="Manhattan", region="Kansas", country_code="US")
    assert (h.starts_at, h.ends_at) == (utc(2026, 12, 4, 22), utc(2026, 12, 6, 17))
    # MLH gives no registration cutoff: the start stands in for it, flagged
    assert h.registration_closes_at == h.starts_at and h.approx_fields == ["registration_closes_at"]
    assert h.themes == ["Software"]
    assert h.eligibility is None  # MLH says nothing about who may enter
    assert h.image_url.startswith("https://mlhusercontent.com/")


def test_mlh_parse_keeps_only_upcoming_events_once_each():
    items = list(MLHConnector.parse(text("mlh.html")))
    assert [h.title for h in items] == ["Hack Cats", "Hack Canada 2027", "HackBI X", "Hackville 2027", "ElleHacks"]
    assert len({h.uid for h in items}) == 5


def test_mlh_date_only_times_are_approximate():
    h = {h.title: h for h in MLHConnector.parse(text("mlh.html"))}["Hackville 2027"]
    assert h.starts_at == utc(2027, 1, 23) and h.ends_at == utc(2027, 1, 24)
    assert h.registration_closes_at == utc(2027, 1, 23)
    assert h.approx_fields == ["registration_closes_at", "starts_at", "ends_at"]


def test_mlh_eligibility_only_where_mlh_states_it():
    by = {h.title: h for h in MLHConnector.parse(text("mlh.html"))}
    assert by["HackBI X"].eligibility == Eligibility(students_only=True, levels=[Level.HIGH_SCHOOL],
                                                     raw_text="High School Students Only")
    # a restriction that isn't about study: kept as MLH words it, nothing inferred
    assert by["ElleHacks"].eligibility == Eligibility(raw_text="Women Only")
    assert by["ElleHacks"].themes == ["Diversity", "Beginner"]
    # a focus is not a restriction
    assert by["Hack Canada 2027"].eligibility is None


def _mlh_page(events: list[dict], *, current: int = 1, next_page: int | None = None) -> str:
    page = text("mlh.html")
    m = re.search(r'(<script data-page="app" type="application/json">)(.*?)(</script>)', page, re.S)
    data = json.loads(m.group(2))
    data["props"]["upcomingEvents"] = events
    data["scrollProps"]["upcomingEvents"].update(currentPage=current, nextPage=next_page)
    return page[:m.start(2)] + json.dumps(data).replace("/", "\\/") + page[m.end(2):]


def _mlh_events() -> list[dict]:
    m = re.search(r'<script data-page="app" type="application/json">(.*?)</script>', text("mlh.html"), re.S)
    return json.loads(m.group(1))["props"]["upcomingEvents"]


def test_mlh_modes_and_online_events_have_no_place():
    base = _mlh_events()[0]
    digital = dict(base, formatType="digital", location="Everywhere, Worldwide",
                   venueAddress={"city": "Everywhere", "state": "Worldwide", "country": "US"})
    hybrid = dict(base, id="h2", formatType="hybrid_physical")
    odd = dict(base, id="h3", formatType="metaverse")
    d, hy, o = MLHConnector.parse(_mlh_page([digital, hybrid, odd]))
    assert (d.mode, d.location, d.place) == (Mode.ONLINE, None, None)
    assert hy.mode is Mode.HYBRID and hy.place.country_code == "US" and hy.location == "Manhattan, Kansas"
    assert o.mode is Mode.UNKNOWN


def test_mlh_fetch_pages_through_every_region_and_dedupes():
    events = _mlh_events()
    page2 = [dict(events[0], id="p2-event", name="Second Page Hacks")]

    def answer(req: httpx.Request) -> httpx.Response:
        region, page = req.url.params["region"], req.url.params.get("upcoming_page")
        if region == "AMER" and page is None:
            return httpx.Response(200, text=_mlh_page(events, next_page=2))
        if region == "AMER" and page == "2":
            return httpx.Response(200, text=_mlh_page(page2, current=2))
        return httpx.Response(200, text=_mlh_page(events[:2]))  # EMEA/APAC repeat two events

    http, calls = recording_http(answer)
    items = list(MLHConnector(http, season=2027).fetch())
    assert [h.title for h in items] == [e["name"] for e in events] + ["Second Page Hacks"]
    assert [(c.url.path, dict(c.url.params)) for c in calls] == [
        ("/seasons/2027/events", {"region": "AMER"}),
        ("/seasons/2027/events", {"region": "AMER", "upcoming_page": "2"}),
        ("/seasons/2027/events", {"region": "EMEA"}),
        ("/seasons/2027/events", {"region": "APAC"}),
    ]
    assert all(c.url.host == "www.mlh.com" for c in calls)


def test_mlh_fetch_stops_when_the_server_ignores_the_page_asked_for():
    # Always answering page 1 ("next page: 2") must not loop until max_pages.
    http, calls = recording_http(lambda req: httpx.Response(200, text=text("mlh.html")))
    items = list(MLHConnector(http, season=2027).fetch())
    assert len(items) == 5
    assert len(calls) == 6  # page 1 and one try at page 2, per region


@pytest.mark.parametrize("next_page", [1, 0, "2", None])
def test_mlh_fetch_stops_when_there_is_no_later_page(next_page):
    http, calls = recording_http(lambda req: httpx.Response(200, text=_mlh_page(_mlh_events(), next_page=next_page)))
    assert len(list(MLHConnector(http, season=2027).fetch())) == 5
    assert len(calls) == 3  # one page per region


def test_mlh_fetch_respects_max_pages():
    http, calls = recording_http(lambda req: httpx.Response(200, text=_mlh_page(
        _mlh_events(), current=int(req.url.params.get("upcoming_page", 1)),
        next_page=int(req.url.params.get("upcoming_page", 1)) + 1)))
    list(MLHConnector(http, season=2027, max_pages=2).fetch())
    assert len(calls) == 6  # 2 pages x 3 regions


@pytest.mark.parametrize("day, season", [(date(2026, 12, 4), 2027), (date(2027, 7, 31), 2027),
                                         (date(2027, 8, 1), 2028), (date(2027, 1, 1), 2027)])
def test_mlh_season_follows_the_calendar(day, season):
    assert season_for(day) == season


def test_mlh_a_page_without_its_data_is_an_error_not_an_empty_list():
    with pytest.raises(ValueError, match="MLH"):
        list(MLHConnector.parse("<html><body>Maintenance</body></html>"))


# --- HackQuest ----------------------------------------------------------------------


def test_hackquest_parse_open_hackathons():
    items = list(HackQuestConnector.parse(text("hackquest.html")))
    assert [h.title for h in items] == ["Arbitrum Open House São Paulo: Online Buildathon",
                                        "2026 Bittensor Global Hackathon"]
    h = items[0]
    assert h.uid == "hackquest:39c0c303-d485-4d36-ada0-356b988f0618"
    assert h.url == "https://www.hackquest.io/hackathons/Arbitrum-Open-House-Sao-Paulo-Online-Buildathon"
    assert h.organizer == "Arbitrum Foundation"
    assert h.kind is Kind.HACKATHON
    assert h.mode is Mode.ONLINE and h.location is None
    assert h.event_tz == "America/Sao_Paulo"
    assert h.registration_opens_at == utc(2026, 11, 2, 3, 1)
    assert h.registration_closes_at == utc(2027, 3, 1, 2, 59)
    assert h.starts_at == utc(2027, 2, 8, 3, 1)  # submissions open: the building starts
    assert h.submission_deadline == utc(2027, 3, 1, 2, 59)
    assert h.ends_at is None
    assert h.approx_fields == []
    assert [(r.name, r.kind, r.starts_at, r.ends_at) for r in h.rounds] == [
        ("Registration", RoundKind.REGISTRATION, utc(2026, 11, 2, 3, 1), utc(2027, 3, 1, 2, 59)),
        ("Submission", RoundKind.SUBMISSION, utc(2027, 2, 8, 3, 1), utc(2027, 3, 1, 2, 59)),
        ("Winners announced", RoundKind.RESULTS, utc(2027, 3, 8, 17), None),
    ]
    assert h.prize == "100,000 USDG"
    assert h.participants == 95
    assert h.themes == ["Solidity", "Rust"]
    assert h.image_url == "https://assets.hackquest.io/hackathons/Jzf3nbZbH5zS6dG9qPnPg.jpg"
    b = items[1]
    assert (b.organizer, b.event_tz, b.prize, b.themes) == ("Federation", "Asia/Shanghai", "$17,000", [])


def test_hackquest_skips_the_past_hackathons_list():
    assert "BNB Bangkok" not in {h.title for h in HackQuestConnector.parse(text("hackquest.html"))}


def test_rsc_rows_reads_text_rows_by_byte_length():
    # A text row has no line end: its length (in UTF-8 bytes, hex) says where the next row starts.
    stream = '1:T5,São!2:{"a":1}\n3:["$","b"]\n'
    assert rsc_rows(stream) == {"1": "São!", "2": '{"a":1}', "3": '["$","b"]'}


def _hackquest_page(mutate) -> str:
    """The fixture with its live hackathons changed by ``mutate`` (re-encoded)."""
    page = text("hackquest.html")
    chunks = re.findall(r"self\.__next_f\.push\((\[.*?\])\)</script>", page, re.S)
    stream = "".join(json.loads(c)[1] for c in chunks)
    head, rest = stream.split("2a:", 1)
    live, tail = rest.split("\n", 1)
    data = json.loads(live)
    mutate(data["data"])
    new = head + "2a:" + json.dumps(data) + "\n" + tail
    return f"<html><body><script>self.__next_f.push({json.dumps([1, new])})</script></body></html>"


def test_hackquest_odd_values_are_dropped_not_fatal():
    def mutate(items):
        items[0]["timeline"]["timeZone"] = "Mars/Olympus_Mons"
        items[0]["info"]["mode"] = "OFFLINE"
        items[0]["rewards"] = [{"totalRewards": 500, "currency": "USD"}, {"totalRewards": 1000, "currency": "Other"}]
        items[1]["timeline"] = None
        items[1]["rewards"] = []

    a, b = HackQuestConnector.parse(_hackquest_page(mutate))
    assert a.event_tz is None and a.mode is Mode.OFFLINE
    assert a.prize == "$500 + 1,000 other"
    assert (b.registration_closes_at, b.submission_deadline, b.rounds, b.prize) == (None, None, [], None)


def test_hackquest_a_page_without_hackathon_lists_is_an_error():
    with pytest.raises(ValueError, match="HackQuest"):
        list(HackQuestConnector.parse("<html><body><h1>Hackathons</h1></body></html>"))


def test_hackquest_fetch_reads_only_the_page_never_the_api():
    http, calls = recording_http(lambda req: httpx.Response(200, text=text("hackquest.html")))
    items = list(HackQuestConnector(http).fetch())
    assert len(items) == 2
    assert [str(c.url) for c in calls] == ["https://www.hackquest.io/hackathons"]
    assert not any(c.url.path.startswith("/api/") for c in calls)  # robots.txt disallows /api/


# --- HackerEarth --------------------------------------------------------------------


def test_hackerearth_keeps_only_hackathons():
    items = list(HackerEarthConnector.parse(load("hackerearth.json")))
    assert [h.uid for h in items] == ["hackerearth:contextcon-remember-everything"]  # not the hiring challenges
    h = items[0]
    assert h.title == "ContextCon: Remember Everything"
    assert h.url == "https://www.hackerearth.com/challenges/hackathon/contextcon-remember-everything/"
    assert h.kind is Kind.HACKATHON
    assert h.starts_at == utc(2026, 11, 7, 13, 30) and h.ends_at == utc(2027, 1, 17, 17, 30)
    # submissions close when the hackathon ends
    assert h.submission_deadline == h.ends_at and h.approx_fields == ["submission_deadline"]
    assert h.registration_closes_at is None
    assert h.event_tz == "America/Vancouver"  # stored by its current name (was "Canada/Pacific")
    assert h.mode is Mode.UNKNOWN and h.place is None
    assert h.image_url.startswith("https://media.hackerearth.com/")


def test_hackerearth_odd_values():
    e = load("hackerearth.json")["response"][0]
    items = list(HackerEarthConnector.parse({"response": [
        dict(e, time="05:30 AM XYZ (Not/AZone)", end_utc_tz=None),
        dict(e, url="https://evil.example/challenges/hackathon/x/"),
        dict(e, url="javascript:alert(1)//challenges/hackathon/"),
        "junk",
    ]}))
    assert len(items) == 1
    assert items[0].event_tz is None and items[0].submission_deadline is None and items[0].approx_fields == []
    assert list(HackerEarthConnector.parse({})) == []


def test_hackerearth_fetch_is_one_request():
    http, calls = recording_http(lambda req: httpx.Response(200, json=load("hackerearth.json")))
    assert len(list(HackerEarthConnector(http).fetch())) == 1
    assert [str(c.url) for c in calls] == ["https://www.hackerearth.com/chrome-extension/events/"]


# --- dedupe: the same hackathon on MLH or Hack Club and on Devpost or Devfolio -------


def _devpost(sid: int, title: str, period: str) -> dict:
    d = copy.deepcopy(load("devpost.json")["hackathons"][0])
    d.update(id=sid, title=title, submission_period_dates=period, url=f"https://{sid}.devpost.com/",
             displayed_location={"icon": "map-marker", "location": "Somewhere"})
    return d


def _devfolio(uuid: str, name: str, starts: str, ends: str, reg_ends: str) -> dict:
    hit = copy.deepcopy(load("devfolio.json")["hits"]["hits"][0])
    hit["_source"].update(uuid=uuid, name=name, starts_at=starts, ends_at=ends, slug=uuid)
    hit["_source"]["hackathon_setting"].update(reg_ends_at=reg_ends, subdomain=uuid)
    return hit


def _merged(items) -> dict[str, list[str]]:
    return {lst.primary.title: sorted(h.uid for h in lst.all) for lst in group(items)}


def test_mlh_and_hackclub_events_merge_with_their_devpost_and_devfolio_twins():
    mlh = {h.title: h for h in MLHConnector.parse(text("mlh.html"))}
    hc = {h.title: h for h in HackClubConnector.parse(load("hackclub.json"))}
    devpost = list(DevpostConnector.parse({"hackathons": [
        _devpost(901, "Hackville 2027", "Jan 23 - 24, 2027"),     # MLH, dates only on both sides
        _devpost(902, "Earth Hacks", "Jan 23 - 24, 2027"),        # Hack Club, exact vs date only
        _devpost(903, "HackBI X", "Jan 16 - 17, 2026"),           # last year's edition: not the same event
    ]}))
    devfolio = list(DevfolioConnector.parse({"hits": {"hits": [
        _devfolio("hc27", "Hack Canada", "2027-01-08T22:00:00Z", "2027-01-10T22:00:00Z", "2027-01-01T04:59:00Z"),
        _devfolio("syn", "Syntax Hacks", "2026-12-14T05:00:00Z", "2027-01-17T22:00:00Z", "2026-12-13T18:29:00Z"),
    ]}}))
    items = [mlh["Hackville 2027"], mlh["Hack Canada 2027"], mlh["HackBI X"], hc["Earth Hacks 2027"],
             hc["Syntax Hacks 2026"], *devpost, *devfolio]
    groups = sorted(sorted(h.uid for h in lst.all) for lst in group(items))
    assert sorted([mlh["Hackville 2027"].uid, "devpost:901"]) in groups
    assert sorted([mlh["Hack Canada 2027"].uid, "devfolio:hc27"]) in groups
    assert sorted([hc["Earth Hacks 2027"].uid, "devpost:902"]) in groups
    assert sorted([hc["Syntax Hacks 2026"].uid, "devfolio:syn"]) in groups
    assert [mlh["HackBI X"].uid] in groups and ["devpost:903"] in groups
    assert len(groups) == 6
    # Devfolio's exact registration close makes it the record shown for Hack Canada
    by_primary = _merged(items)
    assert by_primary["Hack Canada"] == sorted([mlh["Hack Canada 2027"].uid, "devfolio:hc27"])


# --- turning them on: LOGR_SOURCES, the CLI, /api/site and sync status ---------------


def _fixture_http() -> Http:
    def answer(req: httpx.Request) -> httpx.Response:
        if req.url.host == "hackathons.hackclub.com":
            return httpx.Response(200, json=load("hackclub.json"))
        if req.url.host == "www.mlh.com":
            return httpx.Response(200, text=text("mlh.html"))
        if req.url.host == "www.hackquest.io":
            return httpx.Response(200, text=text("hackquest.html"))
        if req.url.host == "www.hackerearth.com":
            return httpx.Response(200, json=load("hackerearth.json"))
        raise AssertionError(f"request to a source that is off: {req.url}")

    return recording_http(answer)[0]


def test_unnamed_they_are_never_contacted_and_named_they_sync(tmp_path, monkeypatch):
    monkeypatch.delenv("LOGR_SOURCES", raising=False)
    store = Store(tmp_path / "a.db")
    assert sync(store, list(NEW), http=_fixture_http()) == []  # off by default: not one request
    monkeypatch.setenv("LOGR_SOURCES", "hackclub,mlh,hackquest,hackerearth")
    store = Store(tmp_path / "a.db")
    reports = sync(store, None, http=_fixture_http())
    assert {r.source: (r.fetched, r.error) for r in reports} == {
        Source.HACKCLUB: (5, None), Source.MLH: (5, None), Source.HACKQUEST: (2, None),
        Source.HACKEREARTH: (1, None)}
    assert {h.source for h in store.all(include_delisted=True)} == set(NEW)


def test_sync_status_and_site_list_them_only_when_named(tmp_path, monkeypatch):
    monkeypatch.setenv("LOGR_SOURCES", "devpost,mlh,hackclub")
    sync(Store(tmp_path / "a.db"), [Source.MLH, Source.HACKCLUB], http=_fixture_http())
    c = TestClient(create_app(tmp_path / "a.db", auth=AuthConfig(mode="local")))
    assert c.get("/api/site").json()["sources"] == ["devpost", "hackclub", "mlh"]  # in Logr's order
    assert sorted(r["source"] for r in c.get("/api/sync/status").json()["runs"]) == ["hackclub", "mlh"]
    monkeypatch.delenv("LOGR_SOURCES")
    c = TestClient(create_app(tmp_path / "a.db", auth=AuthConfig(mode="local")))
    assert c.get("/api/site").json()["sources"] == ["devpost", "devfolio", "unstop", "hack2skill", "luma"]
    assert c.get("/api/sync/status").json()["runs"] == []
    assert c.get("/api/hackathons", params={"no_prefs": 1}).json()["items"] == []


def test_logr_status_shows_their_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOGR_SOURCES", "hackquest")
    sync(Store(tmp_path / "a.db"), None, http=_fixture_http())
    assert cli.main(["--db", str(tmp_path / "a.db"), "status"]) == 0
    out = capsys.readouterr().out
    assert "hackquest" in out and "2 fetched, 2 new" in out


@pytest.mark.parametrize("command", ["sync", "check-sources"])
def test_the_cli_explains_how_to_turn_on_a_source_awaiting_permission(tmp_path, monkeypatch, capsys, command):
    monkeypatch.delenv("LOGR_SOURCES", raising=False)
    called = []
    monkeypatch.setattr(cli, "sync", lambda *a, **k: called.append(a[1]) or [])
    monkeypatch.setattr(cli, "check_sources", lambda *a, **k: called.append(a[0]) or [])
    assert cli.main(["--db", str(tmp_path / "a.db"), command, "--source", "mlh"]) == 2
    err = capsys.readouterr().err
    assert "mlh" in err and "LOGR_SOURCES" in err and "docs/SOURCES.md" in err and "Traceback" not in err
    assert called == []
    monkeypatch.setenv("LOGR_SOURCES", "mlh")
    cli.main(["--db", str(tmp_path / "a.db"), command, "--source", "mlh"])
    assert called == [[Source.MLH]]
