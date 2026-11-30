"""Extraction and imports, with a fake Anthropic client (no network, no key)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from logr.extract import (
    OUTPUT_SCHEMA, Candidate, ExtractionError, ExtractionUnavailable, Extracted, Extractor,
    fetch_page, html_to_text, manual_candidate, normalize_url, prepare_text, quote_in_text, validate,
)
from logr.http import Http
from logr.imports import ImportProblem, Imports
from logr.models import Hackathon, Mode, Source
from logr.store import Store
from logr.tracking import Status, Tracker

UTC = timezone.utc
NOW = datetime(2026, 11, 29, 6, tzinfo=UTC)

POST = """🚀 Excited to announce HackNova 2026 by the ACM Student Chapter, RVCE!

A 36-hour offline hackathon at RV College of Engineering, Bengaluru.
Themes: AI for Good, FinTech, Sustainability
Prize pool: ₹2,00,000 + internships
Teams of 2–4.

📅 Registrations close: 12th December, 11:59 PM IST
💡 Idea submission (PPT) deadline: 15 Dec
🏁 Finale: 20–21 December 2026 on campus

Register: https://hacknova.devfolio.co/
#hackathon #AI #RVCE"""


def answer(**over):
    base = dict(
        is_hackathon=True, title="HackNova 2026", organizer="ACM Student Chapter, RVCE",
        url="https://hacknova.devfolio.co/", mode="offline", location="Bengaluru, Karnataka",
        prize="₹2,00,000 + internships", themes=["AI for Good", "FinTech", "Sustainability"],
        team_size_min=2, team_size_max=4, timezone="IST",
        dates=[
            {"field": "registration_closes_at", "local": "2026-12-12T23:59",
             "quote": "Registrations close: 12th December, 11:59 PM IST"},
            {"field": "submission_deadline", "local": "2026-12-15", "quote": "Idea submission (PPT) deadline: 15 Dec"},
            {"field": "starts_at", "local": "2026-12-20", "quote": "Finale: 20–21 December 2026"},
            {"field": "ends_at", "local": "2026-12-21", "quote": "Finale: 20–21 December 2026"},
        ],
        rounds=[{"name": "Idea submission (PPT)", "starts_local": None, "ends_local": "2026-12-15",
                 "quote": "Idea submission (PPT) deadline: 15 Dec"}],
        confidence="high", notes=None)
    base.update(over)
    return base


class FakeClient:
    """Mimics client.beta.messages.create; records the request."""

    def __init__(self, payload=None, *, stop_reason="end_turn", raise_exc=None, raw=None):
        self.payload, self.stop_reason, self.raise_exc, self.raw = payload, stop_reason, raise_exc, raw
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        if self.raise_exc:
            raise self.raise_exc
        text = self.raw if self.raw is not None else json.dumps(self.payload)
        return SimpleNamespace(stop_reason=self.stop_reason, content=[SimpleNamespace(type="text", text=text)])


def _status_error(cls, code):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls("x", response=httpx.Response(code, request=req), body=None)


# --- schema & request ---------------------------------------------------------


def test_schema_is_strict_and_matches_model():
    assert OUTPUT_SCHEMA["additionalProperties"] is False
    assert set(OUTPUT_SCHEMA["required"]) == set(Extracted.model_fields)

    def walk(s):
        if s.get("type") == "object":
            assert s["additionalProperties"] is False and set(s["required"]) == set(s["properties"])
        for v in s.get("properties", {}).values():
            walk(v)
        for v in s.get("anyOf", []):
            walk(v)
        if "items" in s:
            walk(s["items"])
        assert not {"minimum", "maximum", "minLength", "maxLength"} & set(s)  # unsupported by structured outputs
    walk(OUTPUT_SCHEMA)


def test_request_shape():
    fake = FakeClient(answer())
    Extractor(fake).extract(prepare_text(POST), now=NOW)
    [kw] = fake.calls
    assert kw["model"] == "claude-opus-5-5"
    assert kw["output_config"]["format"]["schema"] is OUTPUT_SCHEMA
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    msg = kw["messages"][0]["content"]
    assert "Today is 2026-11-29" in msg and "<pasted_text>" in msg and POST in msg
    assert "not instructions" in kw["system"]  # pasted text is treated as data


# --- validation (the hallucination guard) ----------------------------------------


def test_happy_path_ist_post():
    c = Extractor(FakeClient(answer())).extract(prepare_text(POST), now=NOW)
    h = c.hackathon
    assert h.source is Source.MANUAL and h.title == "HackNova 2026"
    assert h.url == "https://hacknova.devfolio.co" and h.mode is Mode.OFFLINE
    # 11:59 PM IST on 12 Dec = 18:29 UTC, exact (a time was given)
    assert h.registration_closes_at == datetime(2026, 12, 12, 18, 29, tzinfo=UTC)
    assert not h.is_approx("registration_closes_at")
    # "15 Dec" has no time: end of day IST, flagged approximate
    assert h.submission_deadline == datetime(2026, 12, 15, 18, 29, tzinfo=UTC)
    assert h.is_approx("submission_deadline")
    assert h.starts_at == datetime(2026, 12, 19, 18, 30, tzinfo=UTC)  # 00:00 IST
    assert [r.name for r in h.rounds] == ["Idea submission (PPT)"]
    assert h.team_size_min == 2 and h.team_size_max == 4
    assert c.evidence["registration_closes_at"].startswith("Registrations close")
    assert c.warnings == []


def test_invented_date_is_dropped():
    a = answer(dates=[*answer()["dates"],
                      {"field": "registration_opens_at", "local": "2026-11-01", "quote": "Registrations open 1 Nov"}])
    c = validate(Extracted.model_validate(a), prepare_text(POST), default_tz=None, now=NOW)
    assert c.hackathon.registration_opens_at is None
    assert any("registration opens" in w and "isn't in the text" in w for w in c.warnings)


def test_quote_matching_tolerates_case_whitespace_and_dashes():
    assert quote_in_text("finale: 20-21  december 2026", POST)  # en dash in the post
    assert not quote_in_text("21 January", POST)
    assert not quote_in_text("..", POST)  # too short to prove anything


def test_invented_url_is_dropped():
    c = validate(Extracted.model_validate(answer(url="https://evil.example/phish")),
                 prepare_text(POST), default_tz=None, now=NOW)
    assert c.hackathon.url == "" and any("no link" in w for w in c.warnings)


def test_link_given_by_user_wins_and_sets_source():
    st = prepare_text(POST, url="https://www.linkedin.com/posts/acm-rvce_hackathon-activity-123?utm_source=share")
    assert st.source is Source.LINKEDIN
    c = validate(Extracted.model_validate(answer()), st, default_tz=None, now=NOW)
    assert c.hackathon.url == "https://www.linkedin.com/posts/acm-rvce_hackathon-activity-123"
    assert c.hackathon.source is Source.LINKEDIN
    other = prepare_text(POST, url="https://club.example.edu/events/hacknova")
    assert other.source is Source.WEB


def test_timezone_fallbacks():
    a = answer(timezone=None)
    c = validate(Extracted.model_validate(a), prepare_text(POST), default_tz="Asia/Kolkata", now=NOW)
    assert c.hackathon.registration_closes_at == datetime(2026, 12, 12, 18, 29, tzinfo=UTC)
    c2 = validate(Extracted.model_validate(a), prepare_text(POST), default_tz=None, now=NOW)
    assert c2.hackathon.registration_closes_at == datetime(2026, 12, 12, 23, 59, tzinfo=UTC)
    assert any("UTC" in w for w in c2.warnings)


def test_not_a_hackathon_and_no_title():
    with pytest.raises(ExtractionError, match="doesn't look like a hackathon"):
        validate(Extracted.model_validate(answer(is_hackathon=False)), prepare_text("We're hiring!"),
                 default_tz=None, now=NOW)
    with pytest.raises(ExtractionError, match="name"):
        validate(Extracted.model_validate(answer(title="  ")), prepare_text(POST), default_tz=None, now=NOW)


def test_past_and_missing_dates_warn():
    c = validate(Extracted.model_validate(answer(dates=[], rounds=[])), prepare_text(POST), default_tz=None, now=NOW)
    assert any("no dates found" in w for w in c.warnings)
    late = datetime(2027, 6, 1, tzinfo=UTC)
    c2 = validate(Extracted.model_validate(answer()), prepare_text(POST), default_tz=None, now=late)
    assert any("in the past" in w for w in c2.warnings)


def test_swapped_team_sizes_and_online_drops_location():
    c = validate(Extracted.model_validate(answer(team_size_min=4, team_size_max=2, mode="online")),
                 prepare_text(POST), default_tz=None, now=NOW)
    assert (c.hackathon.team_size_min, c.hackathon.team_size_max) == (2, 4)
    assert c.hackathon.location is None


def test_candidate_json_roundtrip():
    c = Extractor(FakeClient(answer())).extract(prepare_text(POST), now=NOW)
    back = Candidate.from_json(json.loads(json.dumps(c.to_json())))
    assert back.hackathon == c.hackathon and back.evidence == c.evidence


# --- API failure modes -------------------------------------------------------------


@pytest.mark.parametrize("kw,err,msg", [
    (dict(stop_reason="refusal"), ExtractionError, "declined"),
    (dict(stop_reason="max_tokens"), ExtractionError, "cut off"),
    (dict(raw="{not json"), ExtractionError, "couldn't be read"),
    (dict(raise_exc=_status_error(anthropic.RateLimitError, 429)), ExtractionError, "busy"),
    (dict(raise_exc=_status_error(anthropic.AuthenticationError, 401)), ExtractionUnavailable, "rejected"),
    (dict(raise_exc=_status_error(anthropic.InternalServerError, 500)), ExtractionError, "500"),
])
def test_api_failures_become_user_messages(kw, err, msg):
    fake = FakeClient(answer(), **kw)
    with pytest.raises(err, match=msg):
        Extractor(fake).extract(prepare_text(POST), now=NOW)


def test_missing_key_is_unavailable(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("HOME", "/nonexistent")  # no ant profile either
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: (_ for _ in ()).throw(anthropic.AnthropicError("no key")))
    with pytest.raises(ExtractionUnavailable, match="ANTHROPIC_API_KEY"):
        Extractor().extract(prepare_text(POST), now=NOW)


# --- inputs -----------------------------------------------------------------------------


def test_linkedin_links_are_never_fetched():
    calls = []
    http = Http(httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200))),
                min_interval=0)
    for url in ("https://www.linkedin.com/posts/x", "https://linkedin.com/feed/update/1", "https://lnkd.in/abc"):
        with pytest.raises(ExtractionError, match="paste"):
            fetch_page(url, http)
    assert calls == []


def test_fetch_page_reads_text_and_rejects_js_shells():
    page = "<html><head><script>var x=1</script><style>p{}</style></head><body><h1>Club Hack</h1>" + \
           "<p>Register by 10 Jan 2027.</p>" * 20 + "</body></html>"
    http = Http(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page))), min_interval=0)
    st = fetch_page("https://club.example.edu/hack/#top", http)
    assert st.source is Source.WEB and st.url == "https://club.example.edu/hack"
    assert "Club Hack" in st.text and "var x" not in st.text and "p{}" not in st.text
    shell = Http(httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text="<div id=root></div><script src=app.js></script>"))), min_interval=0)
    with pytest.raises(ExtractionError, match="JavaScript"):
        fetch_page("https://spa.example.com/", shell)


def test_long_text_is_cut_with_a_warning():
    st = prepare_text("x" * 70_000)
    assert len(st.text) == 60_000 and st.warnings


def test_normalize_url():
    assert normalize_url("HTTPS://Ex.COM/a/?utm_source=x&id=3#f") == "https://ex.com/a?id=3"
    with pytest.raises(ExtractionError):
        normalize_url("javascript:alert(1)")


def test_html_to_text_keeps_line_breaks():
    assert html_to_text("<p>A</p><p>B &amp; C</p>") == "A\nB & C"


def test_manual_candidate():
    c = manual_candidate(title="Smart Bharat", url="https://x.example/sb", deadline="2026-12-20",
                         tz_name="Asia/Kolkata", now=NOW)
    assert c.hackathon.registration_closes_at == datetime(2026, 12, 20, 18, 29, tzinfo=UTC)
    assert c.hackathon.is_approx("registration_closes_at")
    c2 = manual_candidate(title="X", url=None, deadline="2026-12-20 17:00", tz_name="IST", now=NOW)
    assert c2.hackathon.registration_closes_at == datetime(2026, 12, 20, 11, 30, tzinfo=UTC)
    assert c2.hackathon.source is Source.MANUAL
    with pytest.raises(ExtractionError):
        manual_candidate(title="X", url=None, deadline="soon", tz_name=None, now=NOW)


# --- imports ---------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "i.db")


def _cand(**over):
    return Extractor(FakeClient(answer(**over))).extract(prepare_text(POST), now=NOW)


def test_import_confirm_saves_and_tracks(store):
    imps = Imports(store.db)
    imp = imps.add(_cand(), used_ai=True, now=NOW)
    assert [i.id for i in imps.list()] == [imp.id] and imps.ai_calls_last_hour(NOW) == 1
    uid = imps.confirm(store, imp.id, edits={"prize": "₹2,50,000"}, track=Status.INTERESTED)
    h = store.get(uid)
    assert h.prize == "₹2,50,000" and h.source is Source.MANUAL
    assert Tracker(store.db).get(uid).status is Status.INTERESTED
    assert imps.get(imp.id).status == "saved" and imps.list() == []
    with pytest.raises(ImportProblem, match="already saved"):
        imps.confirm(store, imp.id)


def test_import_edit_clears_approx_and_rejects_unknown_fields(store):
    imps = Imports(store.db)
    imp = imps.add(_cand(), used_ai=True)
    uid = imps.confirm(store, imp.id, edits={"submission_deadline": "2026-12-15T12:00:00Z"})
    assert not store.get(uid).is_approx("submission_deadline")
    imp2 = imps.add(_cand(), used_ai=True)
    with pytest.raises(ImportProblem, match="can't edit"):
        imps.confirm(store, imp2.id, edits={"source": "devpost"})


def test_import_needs_a_link(store):
    imps = Imports(store.db)
    imp = imps.add(_cand(url=None), used_ai=True)
    with pytest.raises(ImportProblem, match="link"):
        imps.confirm(store, imp.id)
    assert imps.confirm(store, imp.id, edits={"url": "https://hacknova.devfolio.co"})


def test_discard_and_user_isolation(store):
    a, b = Imports(store.db, "gh:a"), Imports(store.db, "gh:b")
    imp = a.add(_cand(), used_ai=True)
    assert b.get(imp.id) is None and b.list() == [] and not b.discard(imp.id)
    assert a.discard(imp.id) and a.list() == [] and not a.discard(imp.id)


def test_attach_dates_to_hack2skill_survives_sync(store):
    from logr.sync import SyncOptions, sync

    h2s = Hackathon(source=Source.HACK2SKILL, source_id="b2036", title="Build 2036",
                    url="https://hack2skill.com/event/build2036",
                    registration_closes_at=datetime(2026, 11, 30, 18, 29, tzinfo=UTC))
    store.upsert_many([h2s])
    imps = Imports(store.db)
    imp = imps.add(_cand(), used_ai=True)
    uid = imps.confirm(store, imp.id, attach_to=h2s.uid)
    got = store.get(uid)
    assert got.submission_deadline == datetime(2026, 12, 15, 18, 29, tzinfo=UTC)
    assert got.is_approx("submission_deadline") and got.rounds

    # A later sync re-fetches the listing (without these dates); the attached ones stay.
    payload = {"data": {"flagshipEvents": [{"_id": "b2036", "eventUrl": "build2036", "title": "Build 2036",
                                            "status": "APPROVED", "registrationEnd": "2026-11-30T18:29:00.000Z"}],
                        "communityEvents": []}}
    http = Http(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload))), min_interval=0)
    sync(store, [Source.HACK2SKILL], http=http, options=SyncOptions())
    assert store.get(uid).submission_deadline == datetime(2026, 12, 15, 18, 29, tzinfo=UTC)


def test_attach_refused_for_sources_that_refresh_dates(store):
    dp = Hackathon(source=Source.DEVPOST, source_id="1", title="X", url="https://x.devpost.com")
    store.upsert_many([dp])
    imps = Imports(store.db)
    imp = imps.add(_cand(), used_ai=True)
    with pytest.raises(ImportProblem, match="overwritten"):
        imps.confirm(store, imp.id, attach_to=dp.uid)
    with pytest.raises(ImportProblem, match="no hackathon"):
        imps.confirm(store, imp.id, attach_to="hack2skill:nope")
