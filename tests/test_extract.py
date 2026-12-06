"""The extractor's interface (logr.extract): what the model returns
(``Extraction``), what Logr makes of it (``to_draft`` -> ``Draft``), and the
pieces the next agents build on (``Extractor``, ``FakeExtractor``,
``get_extractor``, ``strict_schema``, ``cache_key``).

``to_draft`` is where Logr refuses to trust the model: it converts every date
to UTC itself, checks every quote against the text, and maps the result onto
``ListingFields`` so a confirmed draft is saved exactly like ``logr add``."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from logr import cli, extract, limits, manual
from logr.extract import (
    Draft,
    Extraction,
    Extractor,
    ExtractorError,
    ExtractorUnavailable,
    FakeExtractor,
    to_draft,
)
from logr.llmconfig import load
from logr.manual import ListingFields
from logr.models import Kind, Mode
from logr.store import Store

NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)

TEXT = """Garage Hack 2026 — a 36-hour build weekend by the Robotics Club, IIT Example.
Mode: Hybrid (online + on campus in Pune)
Registration opens: 1 December 2026
Registration closes: 20 December 2026, 11:59 PM IST
Prototype submission deadline: 27 Dec 2026, 18:00 IST
Hacking: 26–27 December 2026
Prizes worth ₹1,50,000. Teams of 2 to 4.
Themes: AI for agriculture, climate, open hardware.
Open to undergraduate students in India. Entry is free.
Register at https://garage.example.org/register
"""


def val(value, evidence=None, confidence="high"):
    return {"value": value, "confidence": confidence, "evidence": evidence}


def when(local, tz="Asia/Kolkata", *, date_only=False, tz_source="stated", evidence=None, confidence="high"):
    return {"local": local, "date_only": date_only, "tz": tz, "tz_source": tz_source, "evidence": evidence,
            "confidence": confidence}


def extraction(**fields) -> Extraction:
    return Extraction.model_validate({"is_hackathon": True, "reason": "a hackathon with prizes and a deadline",
                                      **fields})


FULL = dict(
    title=val("Garage Hack 2026", "Garage Hack 2026"),
    organizer=val("Robotics Club, IIT Example", "by the Robotics Club, IIT Example"),
    url=val("https://garage.example.org/register", "Register at https://garage.example.org/register"),
    mode=val("hybrid", "Mode: Hybrid (online + on campus in Pune)"),
    location=val("Pune", "on campus in Pune"),
    kind=val("hackathon", "a 36-hour build weekend"),
    registration_opens=when("2026-12-01", date_only=True, evidence="Registration opens: 1 December 2026"),
    registration_closes=when("2026-12-20 23:59", evidence="Registration closes: 20 December 2026, 11:59 PM IST"),
    submission_deadline=when("2026-12-27 18:00", evidence="Prototype submission deadline: 27 Dec 2026, 18:00 IST"),
    starts=when("2026-12-26", date_only=True, evidence="Hacking: 26–27 December 2026"),
    ends=when("2026-12-27", date_only=True, evidence="Hacking: 26–27 December 2026"),
    prize=val("₹1,50,000", "Prizes worth ₹1,50,000."),
    team_size_min=val(2, "Teams of 2 to 4."),
    team_size_max=val(4, "Teams of 2 to 4."),
    themes=val(["AI for agriculture", "climate", "open hardware"],
               "Themes: AI for agriculture, climate, open hardware."),
    eligibility=val("Undergraduate students in India", "Open to undergraduate students in India."),
    entry_fee=val("Free", "Entry is free."),
)


def utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# --- dates: Logr converts them, the model never does ----------------------------------------------


def test_a_stated_zone_gives_an_exact_utc_time():
    d = to_draft(extraction(**FULL), TEXT, "Europe/London", NOW)
    assert d.values.registration_closes_at == utc("2026-12-20T18:29:00Z")  # 23:59 IST
    assert d.values.submission_deadline == utc("2026-12-27T12:30:00Z")
    info = d.fields["registration_closes_at"]
    assert (info.approximate, info.tz, info.confidence, info.evidence_found) == (False, "Asia/Kolkata", "high", True)


def test_a_date_without_a_time_is_approximate_end_of_day_for_deadlines_start_for_starts():
    # as `logr add --deadline 2026-12-20` (23:59 that day); a start is the day's first minute
    d = to_draft(extraction(**FULL), TEXT, "UTC", NOW)
    assert d.values.ends_at == utc("2026-12-27T18:29:00Z")  # 23:59 in Kolkata
    assert d.values.starts_at == utc("2026-12-25T18:30:00Z")  # 00:00 on the 26th in Kolkata
    assert d.values.registration_opens_at == utc("2026-11-30T18:30:00Z")
    for f in ("starts_at", "ends_at", "registration_opens_at"):
        assert d.fields[f].approximate is True, f
    # a bare date is date-only even when the model says otherwise
    d = to_draft(extraction(submission_deadline=when("2026-12-27", evidence="27 Dec 2026")), TEXT, "UTC", NOW)
    assert d.values.submission_deadline == utc("2026-12-27T18:29:00Z")
    assert d.fields["submission_deadline"].approximate is True


def test_a_zone_inferred_from_the_location_is_approximate():
    d = to_draft(extraction(submission_deadline=when(
        "2026-12-27 18:00", tz_source="inferred_from_location", evidence="27 Dec 2026, 18:00")), TEXT, "UTC", NOW)
    assert d.values.submission_deadline == utc("2026-12-27T12:30:00Z")
    assert d.fields["submission_deadline"].approximate is True
    assert any("inferred" in w and "submission deadline" in w for w in d.warnings)


@pytest.mark.parametrize("tz, tz_source", [(None, "unknown"), ("Asia/Kolkata", "unknown"), ("IST", "stated"),
                                           ("Mars/Olympus", "stated"), (None, "stated")])
def test_an_unknown_or_unusable_zone_falls_back_to_the_users_and_says_so(tz, tz_source):
    d = to_draft(extraction(submission_deadline=when("2026-12-27 18:00", tz=tz, tz_source=tz_source,
                                                      evidence="27 Dec 2026, 18:00")), TEXT, "America/New_York", NOW)
    assert d.values.submission_deadline == utc("2026-12-27T23:00:00Z")  # 18:00 in New York
    info = d.fields["submission_deadline"]
    assert info.approximate is True and info.tz == "America/New_York"
    assert any("your timezone (America/New_York)" in w for w in d.warnings)


@pytest.mark.parametrize("tz", ["UTC+05:30", "GMT+5:30", "+05:30", "UTC +5:30"])
def test_a_stated_utc_offset_is_exact(tz):
    d = to_draft(extraction(submission_deadline=when("2026-12-27 18:00", tz=tz, evidence="27 Dec 2026, 18:00")),
                 TEXT, "UTC", NOW)
    assert d.values.submission_deadline == utc("2026-12-27T12:30:00Z")
    assert d.fields["submission_deadline"].approximate is False


def test_a_local_time_that_a_clock_change_skips_or_repeats_is_approximate():
    # New York: clocks went back at 02:00 on 1 Nov 2026 and go forward at 02:00 on 14 Mar 2027
    text = "Kickoff 1 Nov 2026 01:30 ET. Deadline 14 March 2027, 02:30 ET. Results 8 March 2027, 02:30 ET."
    d = to_draft(extraction(
        starts=when("2026-11-01 01:30", tz="America/New_York", evidence="1 Nov 2026 01:30 ET"),
        submission_deadline=when("2027-03-14 02:30", tz="America/New_York", evidence="14 March 2027, 02:30 ET"),
        ends=when("2027-03-08 02:30", tz="America/New_York", evidence="8 March 2027, 02:30 ET")),
        text, "UTC", datetime(2026, 10, 1, tzinfo=UTC))
    assert d.fields["starts_at"].approximate is True  # 01:30 happened twice that night
    assert d.fields["submission_deadline"].approximate is True  # 02:30 didn't happen
    assert d.fields["ends_at"].approximate is False  # an ordinary night
    assert any("happens twice" in w and "start" in w for w in d.warnings)
    assert any("doesn't exist" in w and "submission deadline" in w for w in d.warnings)


@pytest.mark.parametrize("local", ["2026-12-27T12:30:00Z", "2026-12-27 18:00+05:30", "2026-12-27T18:00:00.000Z",
                                   "27/12/2026", "2026-12-32", "2026-02-30 10:00", "2026-12-27 25:00", "soon"])
def test_the_model_cannot_hand_logr_a_computed_utc_time_or_a_malformed_date(local):
    with pytest.raises(ValidationError):
        extraction(submission_deadline=when(local))


def test_local_times_with_seconds_or_a_t_are_read():
    for local in ("2026-12-27T18:00", "2026-12-27 18:00:00"):
        d = to_draft(extraction(submission_deadline=when(local, evidence="27 Dec 2026, 18:00")), TEXT, "UTC", NOW)
        assert d.values.submission_deadline == utc("2026-12-27T12:30:00Z")


def test_dates_far_from_today_get_low_confidence_and_a_check_the_year_warning():
    text = "Deadline: 20 December 2019. Final: 3 Jan 2031."
    d = to_draft(extraction(submission_deadline=when("2019-12-20 23:59", evidence="20 December 2019"),
                            ends=when("2031-01-03 18:00", evidence="3 Jan 2031")), text, "UTC", NOW)
    for f in ("submission_deadline", "ends_at"):
        assert d.fields[f].confidence == "low", f
    assert sum("check the year" in w for w in d.warnings) == 2


def test_a_deadline_already_past_is_pointed_out():
    d = to_draft(extraction(registration_closes=when("2026-12-01 10:00", evidence="1 December 2026")),
                 TEXT, "UTC", NOW)
    assert any("registration close" in w and "passed" in w for w in d.warnings)
    assert d.fields["registration_closes_at"].confidence == "high"


def test_dates_out_of_order_are_flagged_low():
    d = to_draft(extraction(starts=when("2026-12-27 10:00", evidence="27 Dec 2026"),
                            ends=when("2026-12-26 10:00", evidence="26–27 December 2026")), TEXT, "UTC", NOW)
    assert d.fields["starts_at"].confidence == d.fields["ends_at"].confidence == "low"
    assert any("ends before it starts" in w for w in d.warnings)


# --- evidence: every quote must be in the text ---------------------------------------------------


def test_a_quote_found_in_the_text_keeps_its_confidence():
    d = to_draft(extraction(**FULL), TEXT, "UTC", NOW)
    assert all(info.evidence_found for info in d.fields.values()), {
        k: v for k, v in d.fields.items() if not v.evidence_found}
    assert d.fields["prize"].confidence == "high" and d.warnings == []


def test_a_quote_not_in_the_text_drops_the_field_to_low_with_a_warning():
    d = to_draft(extraction(submission_deadline=when("2026-12-27 18:00",
                                                      evidence="Submissions close 27 December at 6 PM IST")),
                 TEXT, "UTC", NOW)
    info = d.fields["submission_deadline"]
    assert (info.confidence, info.evidence_found) == ("low", False)
    assert info.evidence == "Submissions close 27 December at 6 PM IST"  # shown, so the user can judge
    assert d.values.submission_deadline is not None  # kept: the user decides
    assert any("submission deadline" in w and "isn't in the text" in w for w in d.warnings)


def test_a_value_without_a_quote_is_low():
    d = to_draft(extraction(prize=val("₹1,50,000", None, "high")), TEXT, "UTC", NOW)
    assert (d.fields["prize"].confidence, d.fields["prize"].evidence_found) == ("low", False)
    assert any("prize" in w and "no quote" in w for w in d.warnings)


@pytest.mark.parametrize("quote", [
    "registration CLOSES:   20 december 2026,\n11:59 pm ist",  # case and whitespace
    "Hacking: 26-27 December 2026",  # an ASCII hyphen for the en dash
    "Registration closes: ... 11:59 PM IST",  # shortened with an ellipsis
    "Registration closes: … 11:59 PM IST",
    "“Registration closes: 20 December 2026, 11:59 PM IST”",  # wrapped in quotation marks
])
def test_quotes_are_compared_ignoring_case_spacing_and_typography(quote):
    d = to_draft(extraction(registration_closes=when("2026-12-20 23:59", evidence=quote)), TEXT, "UTC", NOW)
    assert d.fields["registration_closes_at"].evidence_found is True, quote


def test_styled_unicode_letters_match_plain_ones():
    text = "𝐃𝐞𝐚𝐝𝐥𝐢𝐧𝐞: 𝟐𝟎 𝐃𝐞𝐜 𝟐𝟎𝟐𝟔"  # how LinkedIn posts get bold text
    d = to_draft(extraction(submission_deadline=when("2026-12-20", date_only=True, evidence="Deadline: 20 Dec 2026")),
                 text, "UTC", NOW)
    assert d.fields["submission_deadline"].evidence_found is True


@pytest.mark.parametrize("quote", ["11:59 PM IST ... Registration closes", "Registration ... 2031", "...", "  "])
def test_parts_out_of_order_or_empty_quotes_are_not_evidence(quote):
    d = to_draft(extraction(registration_closes=when("2026-12-20 23:59", evidence=quote)), TEXT, "UTC", NOW)
    assert d.fields["registration_closes_at"].evidence_found is False, quote


@pytest.mark.parametrize("quote", [
    "2 ... 5",  # digits that occur, in order, in almost any text
    "Dec ... 2026",
    "Registration closes: ... PM",  # one real part is not enough: every part must say something
    "Prizes ... 4",  # a short word, then a digit somewhere after it
    "a ... b ... c ... d",
    "Prizes worth ... 2 to 4.",  # seven characters: one short of a meaningful part
])
def test_a_shortened_quote_of_tiny_fragments_is_not_evidence(quote):
    # Phase 10.1 (a): "..." between fragments of a few characters would match
    # nearly any text, so a model could "quote" a date that isn't there
    assert extract.quote_found(quote, extract.normalize(TEXT)) is False, quote
    d = to_draft(extraction(registration_closes=when("2026-12-20 23:59", evidence=quote)), TEXT, "UTC", NOW)
    assert d.fields["registration_closes_at"].confidence == "low", quote


@pytest.mark.parametrize("quote", [
    "Registration closes: ... 11:59 PM IST",  # each part at least eight characters
    "Prototype submission ... 18:00 IST",
    "Registration closes: ... 11:59 PM",  # exactly eight
    "Registration closes: 20 December 2026",  # not shortened: matched as before, whatever its length
    "Pune",
])
def test_a_shortened_quote_of_meaningful_parts_is_still_found(quote):
    assert extract.quote_found(quote, extract.normalize(TEXT)) is True, quote


def test_a_link_must_be_in_the_text_or_be_the_page_itself():
    made_up = val("https://garage-hack.devfolio.co/", "Register at https://garage.example.org/register")
    d = to_draft(extraction(url=made_up), TEXT, "UTC", NOW)
    assert d.fields["url"].confidence == "low" and any("link" in w for w in d.warnings)
    page = "https://garage.example.org/about"
    d = to_draft(extraction(url=val(page, "Garage Hack 2026")), TEXT, "UTC", NOW, source_url=page)
    assert d.fields["url"].confidence == "high"


# --- mapping onto ListingFields ------------------------------------------------------------------


def test_values_mirror_listing_fields():
    assert set(extract.DraftValues.model_fields) == set(ListingFields.model_fields)


def test_a_confirmed_draft_saves_exactly_like_logr_add(tmp_path, monkeypatch, capsys):
    d = to_draft(extraction(**FULL), TEXT, "Asia/Kolkata", NOW)
    assert d.values.mode is Mode.HYBRID and d.values.kind is Kind.HACKATHON
    assert (d.values.team_size_min, d.values.team_size_max) == (2, 4)
    assert d.hints.eligibility == "Undergraduate students in India" and d.hints.entry_fee == "Free"
    db = tmp_path / "a.db"
    s = Store(db)
    drafted = manual.add(s, "local", d.listing_fields())
    s.close()
    monkeypatch.setenv("LOGR_TZ", "Asia/Kolkata")
    assert cli.main(["--db", str(db), "add", "Garage Hack 2026", "https://garage.example.org/register",
                     "--organizer", "Robotics Club, IIT Example", "--mode", "hybrid", "--location", "Pune",
                     "--kind", "hackathon", "--prize", "₹1,50,000", "--theme", "AI for agriculture",
                     "--theme", "climate", "--theme", "open hardware", "--team-min", "2", "--team-max", "4",
                     "--opens", "2026-12-01 00:00", "--closes", "2026-12-20 23:59", "--due", "2026-12-27 18:00",
                     "--starts", "2026-12-26 00:00", "--ends", "2026-12-27"]) == 0
    typed_uid = capsys.readouterr().out.split("(", 1)[1].split(")", 1)[0]
    s = Store(db)
    typed = manual.get(s, "local", typed_uid)
    assert ListingFields.from_hackathon(drafted) == ListingFields.from_hackathon(typed)
    assert drafted.owner == typed.owner and drafted.source == typed.source


def test_the_user_fills_in_what_the_draft_lacks():
    d = to_draft(extraction(submission_deadline=FULL["submission_deadline"]), TEXT, "UTC", NOW)
    assert d.values.title is None and d.values.url is None
    with pytest.raises(ValidationError):
        d.listing_fields()
    f = d.listing_fields(title="Garage Hack", url="https://garage.example.org/")
    assert f.title == "Garage Hack" and f.submission_deadline == utc("2026-12-27T12:30:00Z")


def test_the_page_address_is_the_link_when_the_text_names_none():
    d = to_draft(extraction(title=FULL["title"]), TEXT, "UTC", NOW, source_url="https://garage.example.org/hack")
    assert d.values.url == "https://garage.example.org/hack"
    assert (d.fields["url"].confidence, d.fields["url"].evidence_found) == ("high", None)
    assert d.source_url == "https://garage.example.org/hack"
    # only an https page can be the link, as for `logr add`
    d = to_draft(extraction(title=FULL["title"]), TEXT, "UTC", NOW, source_url="http://garage.example.org/hack")
    assert d.values.url is None


def test_values_listing_fields_would_refuse_are_dropped_or_cut_with_a_warning():
    long_title = "Garage Hack " + "x" * 300
    text = TEXT + "\n" + long_title + "\nhttp://garage.example.org/old\nTeams of 0 to 500"
    themes = [f"theme {i}" for i in range(14)] + ["Theme 1", "t" * 80]
    d = to_draft(extraction(
        title=val(long_title, long_title), url=val("http://garage.example.org/old", "http://garage.example.org/old"),
        team_size_min=val(0, "Teams of 0 to 500"), team_size_max=val(500, "Teams of 0 to 500"),
        themes=val(themes, "Themes:")), text, "UTC", NOW)
    assert d.values.title is not None and len(d.values.title) == 200 and d.values.title.endswith("…")
    assert d.values.url is None and any("https" in w for w in d.warnings)
    assert d.values.team_size_min is None and d.values.team_size_max is None
    assert len(d.values.themes) == manual.THEMES_MAX and all(len(t) <= manual.THEME_CHARS for t in d.values.themes)
    assert d.values.themes[:2] == ["theme 0", "theme 1"]  # "Theme 1" is the same theme
    d.listing_fields(url="https://garage.example.org/")  # with the link the user gives, the rest is accepted


def test_smallest_team_larger_than_largest_is_flagged():
    d = to_draft(extraction(team_size_min=val(5, "Teams of 2 to 4."), team_size_max=val(2, "Teams of 2 to 4.")),
                 TEXT, "UTC", NOW)
    assert d.fields["team_size_min"].confidence == d.fields["team_size_max"].confidence == "low"
    assert any("team size" in w for w in d.warnings)


def test_not_a_hackathon_and_a_shortened_page_are_said():
    d = to_draft(Extraction.model_validate({"is_hackathon": False, "reason": "a job advert"}), "We're hiring",
                 "UTC", NOW, truncated=True)
    assert d.is_hackathon is False and d.reason == "a job advert"
    assert any("doesn't look like a hackathon" in w and "a job advert" in w for w in d.warnings)
    assert d.truncated is True and any("shortened" in w for w in d.warnings)


def test_an_empty_extraction_is_all_null():
    e = Extraction.model_validate({"is_hackathon": True, "reason": "x"})
    assert all(getattr(e, f) is None for f in Extraction.model_fields if f not in ("is_hackathon", "reason"))
    d = to_draft(e, "x", "UTC", NOW)
    assert d.fields == {} and d.values.model_dump() == extract.DraftValues().model_dump()


def test_a_null_value_inside_a_field_counts_as_absent():
    d = to_draft(extraction(prize=val(None, None), themes=val(None, None)), TEXT, "UTC", NOW)
    assert d.values.prize is None and d.values.themes == [] and "prize" not in d.fields


def test_a_draft_round_trips_as_json_within_its_size_limit():
    big = {k: v for k, v in FULL.items()}
    long_quote = "Registration closes: 20 December 2026, 11:59 PM IST " * 40
    big["registration_closes"] = when("2026-12-20 23:59", evidence=long_quote)
    d = to_draft(extraction(**big), TEXT * 3, "UTC", NOW, source_url="https://garage.example.org/", truncated=True)
    raw = d.model_dump_json()
    assert len(raw) <= limits.INGEST_DRAFT_CHARS
    assert len(d.fields["registration_closes_at"].evidence or "") <= extract.EVIDENCE_CHARS
    assert Draft.model_validate_json(raw) == d


def test_user_timezone_must_be_real():
    with pytest.raises(ValueError):
        to_draft(extraction(**FULL), TEXT, "Not/AZone", NOW)


# --- the schema sent to the model ----------------------------------------------------------------


def _walk(node, depth=0):
    """(depth, node) for every object or array schema, depth counting nesting."""
    if isinstance(node, dict):
        kind = node.get("type")
        kinds = kind if isinstance(kind, list) else [kind]
        if "object" in kinds or "array" in kinds:
            yield depth + 1, node
            for child in (node.get("properties") or {}).values():
                yield from _walk(child, depth + 1)
            if "items" in node:
                yield from _walk(node["items"], depth + 1)
        for alt in node.get("anyOf", []):
            yield from _walk(alt, depth)


def test_strict_schema_is_flat_strict_and_plain():
    schema = extract.strict_schema()
    text = json.dumps(schema)
    for word in ('"$ref"', '"$defs"', '"format"', '"minimum"', '"maximum"', '"pattern"', '"default"'):
        assert word not in text, word
    assert len(schema["properties"]) <= 40
    nodes = list(_walk(schema))
    assert max(depth for depth, _ in nodes) <= 3
    for _, node in nodes:
        if "properties" in node:
            assert node["additionalProperties"] is False
            assert sorted(node["required"]) == sorted(node["properties"])
    # a field that may be missing is its value or null
    assert {"type": "null"} in schema["properties"]["submission_deadline"]["anyOf"]
    assert schema["properties"]["prize"]["anyOf"][1] == {"type": "null"}


def test_what_the_schema_describes_validates():
    sample = {name: None for name in extract.strict_schema()["properties"]}
    sample |= {"is_hackathon": True, "reason": "x", **FULL}
    assert Extraction.model_validate(sample) == extraction(**FULL, reason="x")


def test_cache_key_depends_on_model_schema_and_input_not_on_spacing(monkeypatch):
    k = extract.cache_key("m", "Garage  Hack\n2026 ")
    assert k == extract.cache_key("m", "Garage Hack 2026") and len(k) == 64
    assert k != extract.cache_key("m2", "Garage Hack 2026")
    assert k != extract.cache_key("m", "Garage Hack 2027")
    assert k != extract.cache_key("m", "garage hack 2026")  # case can matter (a link's path)
    monkeypatch.setattr(extract, "SCHEMA_VERSION", extract.SCHEMA_VERSION + "-next")
    assert extract.cache_key("m", "Garage Hack 2026") != k


# --- the Extractor interface ---------------------------------------------------------------------


def test_fake_extractor_answers_from_canned_extractions():
    fake = FakeExtractor({"Garage Hack 2026": extraction(**FULL)})
    assert isinstance(fake, Extractor)
    d = fake.extract(TEXT, source_url=None, user_tz="Asia/Kolkata", now=NOW, purpose="ingest", user_id="u")
    assert d == to_draft(extraction(**FULL), TEXT, "Asia/Kolkata", NOW)
    assert fake.calls == [{"purpose": "ingest", "user_id": "u", "source_url": None, "chars": len(TEXT)}]
    with pytest.raises(ExtractorError):
        fake.extract("something else", source_url=None, user_tz="UTC", now=NOW, purpose="ingest", user_id="u")


def test_fake_extractor_can_be_unavailable_and_caps_long_input():
    fake = FakeExtractor({}, unavailable="budget")
    with pytest.raises(ExtractorUnavailable) as e:
        fake.extract(TEXT, source_url=None, user_tz="UTC", now=NOW, purpose="ingest", user_id="u")
    assert e.value.reason == "budget"
    long = TEXT + ("filler words without any dates in them. " * 4000)
    fake = FakeExtractor({"Garage Hack": extraction(**FULL)}, max_input_tokens=2_000)
    d = fake.extract(long, source_url=None, user_tz="UTC", now=NOW, purpose="ingest", user_id="u")
    assert d.truncated is True and any("shortened" in w for w in d.warnings)
    assert d.fields["submission_deadline"].evidence_found is True  # the dates were kept


def test_get_extractor_is_unavailable_until_llm_settings_are_given(tmp_path, monkeypatch):
    for var in ("LOGR_LLM_PROVIDER", "LOGR_LLM_BASE_URL", "LOGR_LLM_MODEL", "LOGR_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    db = Store(tmp_path / "a.db").db
    with pytest.raises(ExtractorUnavailable) as e:
        extract.get_extractor(db)
    assert e.value.reason == "not_configured" and "isn't set up" in str(e.value)
    assert extract.available(None) is False
    cfg = load({"LOGR_LLM_PROVIDER": "openrouter", "LOGR_LLM_API_KEY": "k", "LOGR_LLM_MODEL": "m"})
    assert extract.available(cfg) is True


def test_changing_what_an_extraction_holds_means_bumping_the_schema_version_that_keys_the_cache():
    """Cached answers (llm_cache) are keyed by SCHEMA_VERSION, so an answer cached before a field
    was added (rounds, Phase 10.3) can't be served as if it had it. If this fails: you changed
    ``Extraction``; bump ``SCHEMA_VERSION`` and put the new pair here."""
    import hashlib
    shape = hashlib.sha256(json.dumps(extract.Extraction.model_json_schema(), sort_keys=True).encode()).hexdigest()[:16]
    assert (extract.SCHEMA_VERSION, shape) == ("2", "a2c4948410fc7f0e")
