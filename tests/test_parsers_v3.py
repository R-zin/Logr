"""Phase 8.1: the five parsers fill the model v3 fields from data the sources
already send (PLAN.md 1.4): kind, eligibility, entry fee, place, event time
zone, per-rank prizes, links and winners. Everything here parses recorded
fixtures (``unstop_v3.json`` is a real payload; ``devpost_v3.json`` is marked
hand-written) or a copy of a recorded item with one field changed.

A field the source doesn't send stays None: Logr never guesses a fact.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

import logr.sync
from logr.countries import country_code
from logr.http import Http
from logr.models import Eligibility, Hackathon, Kind, Level, Links, Money, Place, Prize
from logr.sources import CONNECTORS
from logr.sources.base import currency_code, iana_zone, kind_of
from logr.sources.devfolio import DevfolioConnector
from logr.sources.devpost import DevpostConnector
from logr.sources.hack2skill import Hack2skillConnector
from logr.sources.luma import LumaConnector
from logr.sources.unstop import UnstopConnector, parse_rank
from logr.store import Store
from logr.sync import SyncOptions, sync

FIX = Path(__file__).parent / "fixtures"
# the fixtures were recorded in late November / early December 2026: sync "then"
WHEN = datetime(2026, 11, 20, tzinfo=UTC)


def load(name: str) -> Any:
    return json.loads((FIX / f"{name}.json").read_text())


def by_id(items: list[Hackathon]) -> dict[str, Hackathon]:
    return {h.source_id: h for h in items}


# --- shared helpers -------------------------------------------------------------------


@pytest.mark.parametrize("raw,code", [
    ("India", "IN"), (" india ", "IN"), ("United States", "US"), ("USA", "US"),
    ("United States of America", "US"), ("United Kingdom", "GB"), ("UK", "GB"), ("France", "FR"),
    ("United Arab Emirates", "AE"), ("in", "IN"), ("FR", "FR"),
    ("Atlantis", None), ("IND", None), ("", None), (None, None), (42, None),
])
def test_country_names_and_codes_become_iso2(raw, code):
    assert country_code(raw) == code


@pytest.mark.parametrize("raw,zone", [
    ("Asia/Calcutta", "Asia/Kolkata"),  # Devfolio's spelling; not every system still has the old name
    ("Asia/Kolkata", "Asia/Kolkata"), ("America/Los_Angeles", "America/Los_Angeles"), ("UTC", "UTC"),
    (" Europe/Paris ", "Europe/Paris"),
    ("India Standard Time", None), ("../../etc/passwd", None), ("Mars/Olympus", None), ("", None), (None, None),
])
def test_time_zones_are_canonical_iana_names_or_none(raw, zone):
    assert iana_zone(raw) == zone


@pytest.mark.parametrize("raw,kind", [
    ("hackathon", Kind.HACKATHON), ("HACKATHON", Kind.HACKATHON),
    ("online_coding_challenge", Kind.HACKATHON),  # Unstop files every hackathon under this subtype
    ("ideathon", Kind.IDEATHON), ("quiz", Kind.QUIZ), ("Quizzes", Kind.QUIZ),
    ("case_study", Kind.CASE_STUDY), ("Case Study", Kind.CASE_STUDY), ("case-study", Kind.CASE_STUDY),
    ("workshop", Kind.OTHER), ("", None), ("  ", None), (None, None), (7, None),
])
def test_kind_from_the_sources_own_word(raw, kind):
    assert kind_of(raw) is kind


@pytest.mark.parametrize("raw,code", [("INR", "INR"), ("usd", "USD"), (" eur ", "EUR"),
                                      ("Rs.", None), ("rupees", None), ("", None), (None, None)])
def test_currency_codes_are_iso4217_or_none(raw, code):
    assert currency_code(raw) == code


# --- Unstop ---------------------------------------------------------------------------

GEMINI, WINTER, NEXUS, OFED, BEACH = "1841214", "1841253", "1825823", "1840412", "1759192"


def unstop_v3() -> dict[str, Hackathon]:
    return by_id(list(UnstopConnector.parse(load("unstop_v3"))))


def unstop_with(sid: str, **changes: Any) -> Hackathon:
    """A recorded Unstop item with some fields replaced (None removes the key)."""
    item = copy.deepcopy(next(x for x in load("unstop_v3")["data"]["data"] if str(x["id"]) == sid))
    for k, v in changes.items():
        if v is None:
            item.pop(k, None)
        else:
            item[k] = v
    (h,) = UnstopConnector.parse({"data": {"data": [item]}})
    return h


def test_unstop_kind_comes_from_subtype():
    assert {h.kind for h in unstop_v3().values()} == {Kind.HACKATHON}
    assert unstop_with(NEXUS, subtype="quiz").kind is Kind.QUIZ
    assert unstop_with(NEXUS, subtype="ideathon").kind is Kind.IDEATHON
    assert unstop_with(NEXUS, subtype="case_study").kind is Kind.CASE_STUDY
    assert unstop_with(NEXUS, subtype="webinar").kind is Kind.OTHER
    assert unstop_with(NEXUS, subtype=None).kind is None


def test_unstop_eligibility_from_filters_and_registration_requirements():
    u = unstop_v3()
    assert u[GEMINI].eligibility == Eligibility(
        students_only=True, levels=[Level.UNDERGRAD, Level.GRAD],
        raw_text="Engineering Students, Postgraduate, Undergraduate, Management, Medical, Law, "
                 "Arts, Commerce, Sciences & Others")
    assert u[NEXUS].eligibility == Eligibility(
        students_only=True, levels=[Level.UNDERGRAD], raw_text="Engineering Students, Undergraduate")
    # sector "students" + "fresher": recent graduates may enter too
    assert u[OFED].eligibility == Eligibility(
        students_only=False, levels=[Level.UNDERGRAD, Level.GRAD, Level.PROFESSIONAL],
        raw_text="Engineering Students, Postgraduate, Undergraduate, Fresher, Management, Medical, Law, "
                 "Arts, Commerce, Sciences & Others")
    # "All" and no registration requirements: anyone may enter
    assert u[WINTER].eligibility == Eligibility(students_only=False, raw_text="All")
    assert u[BEACH].eligibility == Eligibility(
        students_only=True, levels=[Level.UNDERGRAD, Level.GRAD],
        raw_text="Engineering Students, Postgraduate, Undergraduate, Management")
    assert all(h.eligibility.invite_only is None for h in u.values())


def test_unstop_eligibility_is_unknown_when_the_source_says_nothing():
    # the older fixture carries neither filters nor registration requirements
    assert [h.eligibility for h in UnstopConnector.parse(load("unstop"))] == [None, None, None]
    assert unstop_with(NEXUS, filters=[{"id": 1, "name": "Bengaluru", "type": "location"}],
                       regnRequirements={"end_regn_dt": "2027-01-27T00:00:00+05:30"}).eligibility is None


def test_unstop_eligibility_from_the_sector_alone_and_from_filters_alone():
    regn = load("unstop_v3")["data"]["data"][2]["regnRequirements"]  # HackNexus: sector ["students"]
    assert unstop_with(NEXUS, filters=[]).eligibility == Eligibility(students_only=True)
    pro = dict(regn, eligibility=json.dumps({"sector": ["fresher"]}))
    assert unstop_with(NEXUS, filters=[], regnRequirements=pro).eligibility == Eligibility(
        students_only=False, levels=[Level.PROFESSIONAL])
    # an unreadable requirements blob falls back to the filters, never fails the listing
    broken = dict(regn, eligibility="{not json")
    assert unstop_with(NEXUS, regnRequirements=broken).eligibility == Eligibility(
        levels=[Level.UNDERGRAD], raw_text="Engineering Students, Undergraduate")
    mixed = dict(regn, eligibility=json.dumps({"sector": ["students", "somethingnew"]}))
    assert unstop_with(NEXUS, regnRequirements=mixed).eligibility.students_only is None


def test_unstop_entry_fee():
    u = unstop_v3()
    assert u[NEXUS].entry_fee == Money(amount=599, currency="INR") and u[NEXUS].is_free is False
    assert u[GEMINI].entry_fee == Money(amount=0, currency="INR") and u[GEMINI].is_free is True
    # the older fixture doesn't say: unknown, not free
    assert [h.entry_fee for h in UnstopConnector.parse(load("unstop"))] == [None, None, None]
    assert unstop_with(NEXUS, payment_services=[]).entry_fee is None  # paid, amount not given
    several = [{"id": 1, "amount": 599, "required": 1}, {"id": 2, "amount": 299, "required": 1},
               {"id": 3, "amount": 50, "required": 0}]
    assert unstop_with(NEXUS, payment_services=several).entry_fee == Money(amount=299, currency="INR")
    assert unstop_with(GEMINI, isPaid=None).entry_fee is None


def test_unstop_prizes_per_rank():
    u = unstop_v3()
    nexus = "The best work gets an internship offer"
    assert u[NEXUS].prizes == [
        Prize(rank=1, amount=10000, currency="INR", non_cash=nexus),
        Prize(rank=2, amount=7500, currency="INR", non_cash=nexus),
        Prize(rank=3, amount=5000, currency="INR", non_cash=nexus),
    ]
    assert u[OFED].prizes == [
        Prize(rank=1, amount=10000, currency="INR", non_cash="Winner certificate and featured on OfEd and LinkedIn"),
        Prize(rank=2, amount=6000, currency="INR", non_cash="Certificate and featured on OfEd"),
        Prize(rank=3, amount=4000, currency="INR", non_cash="Certificate and featured on OfEd"),
        Prize(title="Best Tamil / Indic-language agent", amount=2500, currency="INR",
              non_cash="Special prize for the best agent that works in Tamil or another Indian language"),
        Prize(title="Best social-impact agent", amount=2500, currency="INR",
              non_cash="Special prize for the agent with the strongest social impact"),
    ]
    assert u[BEACH].prizes == [
        Prize(title="Main Track - Beachhack", amount=100000, currency="INR"),
        Prize(title="HackForChrist (Exclusively for Christ College of Engineering students)", amount=50000,
              currency="INR"),
        Prize(title="Sponsor Credits", amount=750000, currency="INR"),
    ]
    assert u[WINTER].prizes == []
    # the older fixture: organizers' own words for places
    divergent = by_id(list(UnstopConnector.parse(load("unstop"))))["1814036"]
    assert divergent.prizes == [
        Prize(rank=1, amount=2000, currency="INR"),
        Prize(title="Second Runner Up", amount=1000, currency="INR"),  # ambiguous in use: kept as written
        Prize(rank=3, amount=500, currency="INR"),
    ]


@pytest.mark.parametrize("label,expected", [
    ("1", (1, None)), (2, (2, None)), ("2nd", (2, None)), ("3rd Prize", (3, None)), ("3RD PRIZE", (3, None)),
    ("4th place", (4, None)), ("First Prize", (1, None)), ("second", (2, None)), ("Winner", (1, None)),
    ("Runner Up", (None, "Runner Up")), ("Best UI", (None, "Best UI")), ("0", (None, "0")),
    ("", (None, None)), (None, (None, None)), (True, (None, None)),
])
def test_unstop_prize_rank_labels(label, expected):
    assert parse_rank(label) == expected


def test_unstop_prizes_without_a_cash_amount():
    base = {"rank": "4", "cash": 0, "currency": "fa-rupee", "certificate": 1, "others": "", "currencyCode": "INR",
            "pre_placement_internship": 0, "pre_placement_opportunity": 0, "prize_type": "cash"}
    prizes = [
        base | {"others": "Goodies"},
        base,  # nothing but a rank: dropped
        base | {"rank": "5", "pre_placement_internship": 1},
        base | {"rank": "6", "pre_placement_opportunity": 1, "others": "Swag"},
        base | {"rank": "7", "cash": 300, "currencyCode": "Rs."},  # a currency Logr can't name
        {k: v for k, v in base.items() if k != "currencyCode"} | {"rank": "8", "cash": 100},  # Unstop's default
        base | {"rank": "Best UI"},  # a named prize with no reward given: the category is still a fact
        "not a prize",
    ]
    assert unstop_with(NEXUS, prizes=prizes).prizes == [
        Prize(rank=4, non_cash="Goodies"),
        Prize(rank=5, non_cash="Pre-placement internship"),
        Prize(rank=6, non_cash="Swag; Pre-placement offer"),
        Prize(rank=7, amount=300),
        Prize(rank=8, amount=100, currency="INR"),
        Prize(title="Best UI"),
    ]


def test_unstop_place_from_the_address():
    u = unstop_v3()
    assert u[NEXUS].place == Place(city="Coimbatore", region="Tamil Nadu", country_code="IN")
    assert u[BEACH].place == Place(city="Thrissur", region="Kerala", country_code="IN")
    assert u[NEXUS].country_code == "IN"
    assert u[GEMINI].place is None  # online
    assert unstop_with(NEXUS, region="online").place is None  # an online event's address isn't where it happens
    addr = load("unstop_v3")["data"]["data"][2]["address_with_country_logo"]
    named = dict(addr, country={"id": 1, "name": "United Arab Emirates"})
    assert unstop_with(NEXUS, address_with_country_logo=named).place.country_code == "AE"
    plain = dict(addr, country="India")
    assert unstop_with(NEXUS, address_with_country_logo=plain).place.country_code == "IN"
    unknown = dict(addr, country={"id": 1, "name": "Atlantis", "iso": "XX1"})
    assert unstop_with(NEXUS, address_with_country_logo=unknown).place == Place(
        city="Coimbatore", region="Tamil Nadu")
    empty = dict(addr, city="", state="", country=None)
    assert unstop_with(NEXUS, address_with_country_logo=empty).place is None


def test_unstop_states_no_time_zone_and_no_links():
    # Unstop gives UTC offsets ("+05:30"), not a zone: event_tz stays unknown
    for h in unstop_v3().values():
        assert (h.event_tz, h.links, h.application_required, h.winners_announced) == (None, None, None, None)


# --- Devpost --------------------------------------------------------------------------


def test_devpost_keeps_invite_only_events_and_flags_them():
    (h,) = DevpostConnector.parse(load("devpost_v3"))
    assert h.uid == "devpost:39001" and h.invite_only is True
    assert h.eligibility == Eligibility(invite_only=True,
                                        raw_text="Open to Acme Corp employees and invited partners only.")


def test_devpost_v3_fields_for_an_open_event():
    k = by_id(list(DevpostConnector.parse(load("devpost"))))["31667"]
    assert k.kind is Kind.HACKATHON
    assert k.eligibility == Eligibility(invite_only=False) and k.invite_only is False
    assert k.winners_announced is False
    assert k.links == Links(submission="https://kiroween.devpost.com/challenges/start_a_submission",
                            gallery="https://kiroween.devpost.com/project-gallery")
    assert (k.entry_fee, k.place, k.event_tz, k.prizes) == (None, None, None, [])


def devpost_with(**changes: Any) -> Hackathon:
    item = copy.deepcopy(load("devpost")["hackathons"][0])
    for k, v in changes.items():
        if v is None:
            item.pop(k, None)
        else:
            item[k] = v
    (h,) = DevpostConnector.parse({"hackathons": [item]})
    return h


def test_devpost_eligibility_text_is_read_only_for_invite_only_events():
    # The field is "eligibility_requirement_invite_only_description": for an open event it isn't a fact
    assert devpost_with(eligibility_requirement_invite_only_description="Bring snacks").eligibility == \
        Eligibility(invite_only=False)
    long = "Only for students of Example University.\n\n" + "Read the rules first. " * 30
    h = devpost_with(invite_only=True, eligibility_requirement_invite_only_description=long)
    assert h.eligibility.raw_text.startswith("Only for students of Example University. Read the rules")
    assert len(h.eligibility.raw_text) == 200 and "\n" not in h.eligibility.raw_text
    assert devpost_with(invite_only=None).eligibility is None


def test_devpost_links_and_winners_must_be_well_formed():
    h = devpost_with(start_a_submission_url="javascript:alert(1)",
                     submission_gallery_url="//kiroween.devpost.com/project-gallery")
    assert h.links == Links(gallery="https://kiroween.devpost.com/project-gallery")
    assert devpost_with(start_a_submission_url=None, submission_gallery_url=None).links is None
    assert devpost_with(winners_announced=True).winners_announced is True
    assert devpost_with(winners_announced="yes").winners_announced is None
    assert devpost_with(winners_announced=None).winners_announced is None


# --- Devfolio -------------------------------------------------------------------------


def devfolio_with(i: int = 0, **changes: Any) -> Hackathon:
    data = load("devfolio")
    src = data["hits"]["hits"][i]["_source"]
    src.update(changes)
    data["hits"]["hits"] = [data["hits"]["hits"][i]]
    (h,) = DevfolioConnector.parse(data)
    return h


def test_devfolio_time_zone_place_and_kind():
    maker, founders = DevfolioConnector.parse(load("devfolio"))
    assert maker.event_tz == "Asia/Kolkata"  # sent as "Asia/Calcutta"
    assert maker.place == Place(city="Thiruvananthapuram", region="Keralam", country_code="IN")
    assert maker.kind is Kind.HACKATHON
    assert founders.event_tz == "Asia/Kolkata"
    assert founders.place is None  # in person, but no city or country given
    assert devfolio_with(timezone="Mars/Olympus").event_tz is None
    assert devfolio_with(is_online=True).place is None
    assert devfolio_with(type="IDEATHON").kind is Kind.IDEATHON
    # Devfolio's listing doesn't say whether applications are reviewed
    assert (maker.application_required, maker.entry_fee, maker.links) == (None, None, None)


def test_devfolio_prizes_keep_their_names():
    maker = devfolio_with()
    assert maker.prizes == [Prize(title="Prize Pool")]
    sponsor = {"parent_prize_uuid": None, "name": "Best use of Polygon", "is_sponsor_prize": True,
               "uuid": "x1", "desc": ""}
    unnamed = {"parent_prize_uuid": None, "name": "", "is_sponsor_prize": False, "uuid": "x2", "desc": ""}
    h = devfolio_with(prizes=[*load("devfolio")["hits"]["hits"][0]["_source"]["prizes"], sponsor, unnamed])
    # whose sponsor prize it is isn't in the listing, so no sponsor is invented
    assert h.prizes == [Prize(title="Prize Pool"), Prize(title="Best use of Polygon")]


# --- Hack2skill -----------------------------------------------------------------------


def hack2skill_with(**tags: Any) -> Hackathon:
    data = load("hack2skill")
    e = data["data"]["flagshipEvents"][0]
    for k, v in tags.items():
        if v is None:
            e["tags"].pop(k, None)
        else:
            e["tags"][k] = v
    data["data"] = {"flagshipEvents": [e]}
    (h,) = Hack2skillConnector.parse(data)
    return h


def test_hack2skill_age_fee_and_registrations():
    build, prompt, codeverse = Hack2skillConnector.parse(load("hack2skill"))
    assert build.eligibility == Eligibility(min_age=16, max_age=65)
    assert build.entry_fee == Money(amount=0, currency="INR") and build.is_free is True
    assert (build.participants, prompt.participants, codeverse.participants) == (1360, 55473, 445)
    # Hack2skill's list sends no place, time zone, kind or prize breakdown
    assert (build.place, build.event_tz, build.kind, build.prizes) == (None, None, None, [])


def test_hack2skill_odd_values_are_dropped_not_guessed():
    assert hack2skill_with(ticket={"value": "PAID", "isHidden": False}).entry_fee is None
    assert hack2skill_with(ticket=None).entry_fee is None
    assert hack2skill_with(age=None).eligibility is None
    assert hack2skill_with(age={"min": None, "max": 30, "isHidden": False}).eligibility == Eligibility(max_age=30)
    assert hack2skill_with(age={"min": 30, "max": 18, "isHidden": False}).eligibility is None
    assert hack2skill_with(age={"min": -1, "max": 500, "isHidden": False}).eligibility is None
    assert hack2skill_with(registrations=None).participants is None
    assert hack2skill_with(registrations={"value": "lots", "isHidden": True}).participants is None


# --- Luma -----------------------------------------------------------------------------


def luma_with(**event: Any) -> Hackathon:
    data = load("luma")
    entry = data["entries"][0]
    entry["event"].update(event)
    data["entries"] = [entry]
    (h,) = LumaConnector.parse(data)
    return h


def test_luma_place_and_time_zone():
    bay, _, launch = LumaConnector.parse(load("luma"))
    assert bay.place == Place(city="San Francisco", region="California", country_code="US")
    assert bay.event_tz == "America/Los_Angeles" and bay.country_code == "US"
    assert launch.place == Place(city="Paris", region="Île-de-France", country_code="FR")
    assert launch.event_tz == "Europe/Paris"
    online = luma_with(location_type="online", geo_address_info=None)
    assert online.place is None and online.event_tz == "America/Los_Angeles"
    assert luma_with(location_type="online").place is None  # the host's city isn't where it happens
    geo = load("luma")["entries"][0]["event"]["geo_address_info"]
    assert luma_with(geo_address_info=dict(geo, country_code=None)).place.country_code == "US"  # from the name
    assert luma_with(timezone="Pacific Time").event_tz is None


# --- the sync, end to end -------------------------------------------------------------

V3_FIELDS = ("kind", "eligibility", "entry_fee", "place", "event_tz", "prizes", "application_required", "links",
             "winners_announced")


def fixture_http() -> Http:
    unstop = load("unstop")
    unstop["data"]["data"] += load("unstop_v3")["data"]["data"]
    devpost = load("devpost")
    devpost["hackathons"] += load("devpost_v3")["hackathons"]
    payloads = {"devpost.com": devpost, "api.devfolio.co": load("devfolio"), "unstop.com": unstop,
                "hack2skill.com": load("hack2skill"), "api.lu.ma": load("luma")}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/details/dates"):
            return httpx.Response(200, text=(FIX / "devpost_dates.html").read_text())
        if req.url.host == "unstop.com" and "/competition/" in req.url.path:
            return httpx.Response(200, json=load("unstop_competition"))
        body = payloads.get(req.url.host)
        return httpx.Response(200, json=body) if body is not None else httpx.Response(404)

    return Http(httpx.Client(transport=httpx.MockTransport(handler)), min_interval=0, retries=0)


def run_sync(store: Store, monkeypatch) -> list:
    monkeypatch.delenv("LOGR_SOURCES", raising=False)
    monkeypatch.setattr(logr.sync, "utcnow", lambda: WHEN)
    reports = sync(store, None, http=fixture_http(),
                   options=SyncOptions(connector_opts={s: {"max_pages": 1} for s in CONNECTORS}))
    assert all(r.error is None for r in reports), [r.error for r in reports]
    return reports


def test_the_sync_stores_v3_fields_next_to_enrichment(tmp_path, monkeypatch):
    s = Store(tmp_path / "a.db")
    run_sync(s, monkeypatch)
    nexus = s.get("unstop:1825823")
    assert nexus.rounds, "the detail request's rounds were overlaid"
    assert nexus.entry_fee == Money(amount=599, currency="INR") and nexus.place.country_code == "IN"
    assert nexus.prizes[0] == Prize(rank=1, amount=10000, currency="INR",
                                    non_cash="The best work gets an internship offer")
    kiro = s.get("devpost:31667")
    assert kiro.rounds and kiro.links.gallery == "https://kiroween.devpost.com/project-gallery"
    assert s.get("devpost:39001").invite_only is True
    cols = dict((r[0], r[1:]) for r in s.db.execute("SELECT uid, kind, country_code FROM hackathons"))
    assert cols["unstop:1825823"] == ("hackathon", "IN")
    assert cols["luma:evt-GBmrVcljPOXQC9S"] == (None, "US")
    assert cols["devfolio:931ca9149c46417bb0526ce1eb44b920"] == ("hackathon", "IN")


def test_the_api_serves_the_new_facts(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from logr.api import create_app

    path = tmp_path / "a.db"
    s = Store(path)
    run_sync(s, monkeypatch)
    s.close()
    monkeypatch.undo()
    c = TestClient(create_app(path))
    body = c.get("/api/hackathons/unstop:1825823", headers={"X-Requested-With": "logr"}).json()
    assert body["kind"] == "hackathon" and body["is_free"] is False
    assert body["entry_fee"] == {"amount": 599.0, "currency": "INR"}
    assert body["eligibility"]["students_only"] is True and body["eligibility"]["levels"] == ["undergrad"]
    assert body["place"]["country_code"] == "IN" and body["prizes"][0]["rank"] == 1
    luma = c.get("/api/hackathons/luma:evt-GBmrVcljPOXQC9S", headers={"X-Requested-With": "logr"}).json()
    assert luma["event_tz"] == "America/Los_Angeles" and luma["place"]["region"] == "California"


def test_logr_show_prints_the_new_facts(tmp_path, monkeypatch, capsys):
    from logr import cli

    path = tmp_path / "a.db"
    s = Store(path)
    run_sync(s, monkeypatch)
    s.close()
    monkeypatch.undo()  # back to the real clock for the CLI

    def show(uid: str) -> dict[str, str]:
        assert cli.main(["--db", str(path), "--tz", "UTC", "show", uid]) == 0
        lines = capsys.readouterr().out.splitlines()
        return {ln[2:22].strip(): ln[23:] for ln in lines if ln.startswith("  ") and not ln.startswith("   ")}

    nexus = show("unstop:1825823")
    assert nexus["Kind"] == "hackathon" and nexus["Entry fee"] == "INR 599"
    assert nexus["Open to"] == "students only, undergrad"
    assert nexus["Eligibility"] == "Engineering Students, Undergraduate"
    assert nexus["Prizes"].startswith("#1: 10,000 INR, The best work gets an internship offer; #2: 7,500 INR")
    beach = show("unstop:1759192")
    assert beach["Prizes"] == ("Main Track - Beachhack: 100,000 INR"
                               "; HackForChrist (Exclusively for Christ College of Engineering students): 50,000 INR"
                               "; Sponsor Credits: 750,000 INR")
    kiro = show("devpost:31667")
    assert kiro["Submit at"] == "https://kiroween.devpost.com/challenges/start_a_submission"
    assert kiro["Gallery"] == "https://kiroween.devpost.com/project-gallery" and "Winners" not in kiro
    invite = show("devpost:39001")
    assert invite["Open to"] == "invite only"
    build = show("hack2skill:6afbd909dffa09e082d43012")
    assert build["Entry fee"] == "Free" and build["Open to"] == "ages 16–65"
    bay = show("luma:evt-GBmrVcljPOXQC9S")
    assert bay["Organizer's zone"] == "America/Los_Angeles" and "Entry fee" not in bay and "Open to" not in bay


def test_a_listing_gaining_v3_fields_is_not_a_date_change(tmp_path, monkeypatch):
    s = Store(tmp_path / "a.db")
    run_sync(s, monkeypatch)
    # make every stored record look like it was written before model v3
    with s.db:
        for uid, data in s.db.execute("SELECT uid, data FROM hackathons").fetchall():
            old = {k: v for k, v in json.loads(data).items() if k not in V3_FIELDS}
            s.db.execute("UPDATE hackathons SET data = ? WHERE uid = ?", (json.dumps(old, sort_keys=True), uid))
    assert s.get("unstop:1825823").eligibility is None
    reports = run_sync(s, monkeypatch)
    assert sum(r.result.updated for r in reports) >= 10
    assert [c for r in reports for c in r.result.date_changes] == []
    assert s.db.execute("SELECT COUNT(*) FROM date_changes").fetchone()[0] == 0
    assert s.get("unstop:1825823").eligibility.students_only is True
