"""Phase 8.2-8.3 in the domain layer: the new filter criteria (so saved
searches get them), the profile and its "may not be eligible" warnings, the
list orders, "not interested", "new since last visit", and changes to prize,
mode, location and team size, which are recorded but never sent as "deadline
moved" alerts. The API and CLI are in tests/test_discovery_api.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from logr import discovery, limits, searches, tracking
from logr import store as store_mod
from logr.cli import select_listings
from logr.dedupe import Listing
from logr.models import Eligibility, Hackathon, Kind, Level, Mode, Money, Place, Source
from logr.notify import NotifierConfig, collect, run_pass
from logr.scopes import Scope
from logr.searches import Filter, Preferences, SavedSearches
from logr.store import Store
from logr.tracking import Tracker

NOW = datetime(2026, 11, 25, 6, tzinfo=UTC)
P = discovery.Profile


def hk(sid: str = "x", title: str | None = None, source: Source = Source.DEVFOLIO, **kw) -> Hackathon:
    kw.setdefault("registration_closes_at", NOW + timedelta(days=10))
    return Hackathon(source=source, source_id=sid, title=title or f"Event {sid}", url=f"https://{sid}.example", **kw)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "d.db")
    yield s
    s.close()


# --- the new filter criteria ---------------------------------------------------------


def test_free_means_an_entry_fee_known_to_be_zero():
    f = Filter(free=True)
    assert f.matches(hk("a", entry_fee=Money(amount=0, currency="INR")), NOW)
    assert not f.matches(hk("b", entry_fee=Money(amount=99, currency="INR")), NOW)
    assert not f.matches(hk("c"), NOW), "an unknown fee isn't known to be free"
    assert Filter().matches(hk("b", entry_fee=Money(amount=99, currency="INR")), NOW)


def test_kind_is_membership_and_an_unstated_kind_does_not_match():
    f = Filter(kinds=[Kind.IDEATHON, Kind.QUIZ])
    assert f.matches(hk("a", kind=Kind.IDEATHON), NOW) and f.matches(hk("q", kind=Kind.QUIZ), NOW)
    assert not f.matches(hk("b", kind=Kind.HACKATHON), NOW)
    assert not f.matches(hk("c"), NOW)


def test_country_is_where_it_happens_or_whom_it_is_restricted_to():
    f = Filter(country="in")
    assert f.matches(hk("a", place=Place(city="Pune", country_code="IN")), NOW)
    assert f.matches(hk("b", mode=Mode.ONLINE, eligibility=Eligibility(countries=["US", "IN"])), NOW)
    assert not f.matches(hk("c", place=Place(country_code="US")), NOW)
    assert not f.matches(hk("d", eligibility=Eligibility(countries=["US"])), NOW)
    assert not f.matches(hk("e"), NOW), "nothing known about the country"


def test_region_also_reads_the_structured_place():
    sf = hk("sf", place=Place(city="San Francisco", region="California", country_code="US"))  # no location text
    assert Filter(region="san francisco").matches(sf, NOW)
    assert Filter(region="California").matches(sf, NOW)
    assert Filter(region="us").matches(sf, NOW), "a region that is a country code matches the place's country"
    assert not Filter(region="texas").matches(sf, NOW)
    assert not Filter(region="in").matches(sf, NOW)
    assert Filter(region="bengaluru").matches(hk("blr", place=Place(city="Bangalore", country_code="IN")), NOW)
    assert Filter(region="bengaluru").matches(hk("t", location="Bangalore, Karnataka"), NOW)  # the text, as before
    assert not Filter(region="pune").matches(hk("o", mode=Mode.ONLINE), NOW)


def test_country_names_go_through_one_hook():
    """``searches.country_code_of`` turns what someone typed into an ISO code:
    two-letter codes and the names ``logr.countries`` knows, so the region
    filter, the country filter and the profile country all accept "India"."""
    sf = hk("sf", place=Place(city="San Francisco", region="California", country_code="US"))
    assert Filter(region="united states").matches(sf, NOW)
    assert not Filter(region="india").matches(sf, NOW)
    assert Filter.from_dict({"country": "United States"}).to_dict() == {"country": "US"}
    assert searches.norm_country("united states") == "US" and searches.norm_country("India") == "IN"
    assert searches.norm_country("uk") == "GB" and searches.norm_country("in") == "IN"
    with pytest.raises(ValueError):
        searches.norm_country("Narnia")


@pytest.mark.parametrize("who,elig,expected", [
    ("student", None, True),  # eligibility unknown: possibly open
    ("student", Eligibility(), True),
    ("student", Eligibility(students_only=True), True),
    ("student", Eligibility(levels=[Level.UNDERGRAD]), True),
    ("student", Eligibility(levels=[Level.GRAD]), True),
    ("student", Eligibility(levels=[Level.PROFESSIONAL]), False),
    ("student", Eligibility(levels=[Level.HIGH_SCHOOL]), False),
    ("professional", None, True),
    ("professional", Eligibility(students_only=True), False),
    ("professional", Eligibility(students_only=False), True),
    ("professional", Eligibility(levels=[Level.UNDERGRAD, Level.PROFESSIONAL]), True),
    ("professional", Eligibility(levels=[Level.UNDERGRAD, Level.GRAD]), False),
    ("high_school", Eligibility(levels=[Level.HIGH_SCHOOL, Level.UNDERGRAD]), True),
    ("high_school", Eligibility(levels=[Level.UNDERGRAD, Level.GRAD]), False),
    ("high_school", Eligibility(students_only=True), True),
])
def test_open_to_counts_unknown_eligibility_as_possibly_open(who, elig, expected):
    assert Filter(open_to=who).matches(hk("a", eligibility=elig), NOW) is expected


def test_invite_only_listings_are_hidden_unless_asked_for():
    h = hk("a", eligibility=Eligibility(invite_only=True))
    assert not Filter().matches(h, NOW)
    assert Filter(include_invite_only=True).matches(h, NOW)
    assert Filter().matches(hk("b", eligibility=Eligibility(invite_only=False)), NOW)


def test_the_new_criteria_survive_a_saved_search(store):
    f = Filter(free=True, kinds=[Kind.IDEATHON], country="in", open_to="student", include_invite_only=True)
    d = f.to_dict()
    assert d == {"free": True, "kinds": ["ideathon"], "country": "IN", "open_to": "student",
                 "include_invite_only": True}
    SavedSearches(store.db).save("free-ideas", f)
    back = SavedSearches(store.db).get("free-ideas")
    assert back is not None and back.to_dict() == d
    assert back.describe() == "ideathon · country IN · open to students · free to enter · incl. invite-only"
    assert Filter(free=False, include_invite_only=False).is_empty()


def test_merging_a_saved_search_with_the_new_criteria():
    base = Filter(free=True, country="US", kinds=[Kind.QUIZ])
    out = base.merged(Filter(country="IN", open_to="professional"))
    assert (out.free, out.country, out.open_to, out.kinds) == (True, "IN", "professional", [Kind.QUIZ])
    assert out.kinds is not base.kinds, "lists aren't shared with the saved search"
    assert Filter(include_invite_only=True).merged(Filter()).include_invite_only is True


@pytest.mark.parametrize("bad", [
    {"free": "yes"}, {"kinds": ["hackathons"]}, {"kinds": "quiz"}, {"country": "Narnia"}, {"country": 91},
    {"open_to": "everyone"}, {"include_invite_only": 1},
])
def test_bad_values_for_the_new_criteria_are_refused(bad):
    with pytest.raises(ValueError):
        Filter.from_dict(bad)


# --- the profile ----------------------------------------------------------------------


@pytest.mark.parametrize("key,value,stored", [
    ("profile_student", "yes", "true"), ("profile_student", " No ", "false"), ("profile_student", "TRUE", "true"),
    ("profile_country", " in ", "IN"),
    ("profile_age", "19", "19"), ("profile_age", " 100 ", "100"),
    ("skills", " Python, design ,python,, ", "Python, design"),
    ("discover_seen_at", "2026-12-01T10:00:00+05:30", "2026-12-01T04:30:00Z"),
    ("discover_seen_at", "2026-12-01T04:30:00Z", "2026-12-01T04:30:00Z"),
])
def test_profile_values_are_checked_and_normalized(key, value, stored):
    assert discovery.validate_pref(key, value) == stored


@pytest.mark.parametrize("key,value", [
    ("profile_student", "maybe"), ("profile_country", "Narnia"), ("profile_country", "I1"),
    ("profile_age", "nineteen"), ("profile_age", "9"), ("profile_age", "101"), ("profile_age", "19.5"),
    ("skills", ", ".join(f"skill{i}" for i in range(limits.SKILLS_MAX + 1))),
    ("skills", "x" * (limits.SKILL_CHARS + 1)), ("skills", " , "),
    ("discover_seen_at", "yesterday"), ("discover_seen_at", "2026-12-01T10:00:00"),
])
def test_bad_profile_values_are_refused(key, value):
    with pytest.raises(ValueError):
        discovery.validate_pref(key, value)


def test_the_profile_is_read_from_preferences_and_ignores_values_it_cannot_use(store):
    prefs = Preferences(store.db)
    for k, v in [("profile_student", "false"), ("profile_country", "IN"), ("profile_age", "17"),
                 ("skills", "Rust, ML")]:
        prefs.set(k, v)
    assert P.from_prefs(prefs.all()) == P(student=False, country="IN", age=17, skills=("Rust", "ML"))
    # a value written around the checks (an old import, a hand edit) is ignored, not an error
    assert P.from_prefs({"profile_age": "old", "profile_student": "perhaps"}) == P()


@pytest.mark.parametrize("elig,profile,expected", [
    (None, P(student=False, country="IN", age=30), []),
    (Eligibility(), P(student=False, country="IN", age=30), []),
    (Eligibility(invite_only=True), P(), ["Invite only"]),
    (Eligibility(students_only=True), P(student=False), ["For students"]),
    (Eligibility(students_only=True), P(student=True), []),
    (Eligibility(students_only=True), P(), []),  # the profile doesn't say: no warning
    (Eligibility(levels=[Level.UNDERGRAD, Level.GRAD]), P(student=False), ["For students"]),
    (Eligibility(levels=[Level.HIGH_SCHOOL]), P(student=False), ["For high school students"]),
    (Eligibility(levels=[Level.PROFESSIONAL]), P(student=True), ["For professionals"]),
    (Eligibility(levels=[Level.UNDERGRAD, Level.PROFESSIONAL]), P(student=False), []),
    (Eligibility(levels=[Level.UNDERGRAD, Level.PROFESSIONAL]), P(student=True), []),
    (Eligibility(min_age=18, max_age=25), P(age=17), ["Ages 18–25"]),
    (Eligibility(min_age=18, max_age=25), P(age=26), ["Ages 18–25"]),
    (Eligibility(min_age=18, max_age=25), P(age=18), []),
    (Eligibility(min_age=18, max_age=25), P(age=25), []),
    (Eligibility(min_age=18), P(age=16), ["Ages 18+"]),
    (Eligibility(max_age=30), P(age=31), ["Up to age 30"]),
    (Eligibility(min_age=18), P(), []),
    (Eligibility(countries=["IN", "US"]), P(country="GB"), ["Open to IN, US only"]),
    (Eligibility(countries=["IN", "US"]), P(country="IN"), []),
    (Eligibility(countries=["IN", "US"]), P(), []),
    (Eligibility(countries=["AE", "GB", "IN", "SG", "US"]), P(country="FR"), ["Open to AE, GB, IN and 2 more only"]),
    (Eligibility(invite_only=True, students_only=True, min_age=18, countries=["IN"]),
     P(student=False, age=16, country="US"), ["Invite only", "For students", "Ages 18+", "Open to IN only"]),
])
def test_eligibility_warnings_compare_the_profile_with_what_the_source_says(elig, profile, expected):
    assert discovery.eligibility_warnings(elig, profile) == expected


# --- sorting ------------------------------------------------------------------------------


def _rows(*hs: Hackathon) -> list[Listing]:
    return select_listings([Listing(h) for h in hs], now=NOW, filter=Filter(include_closed=True))


def test_deadline_order_breaks_ties_by_uid_whatever_order_listings_come_in():
    same = NOW + timedelta(days=3)
    a, b, c = (hk(s, registration_closes_at=same) for s in ("b-second", "a-first", "c-third"))
    for order in ((a, b, c), (c, b, a), (b, c, a)):
        assert [r.primary.source_id for r in _rows(*order)] == ["a-first", "b-second", "c-third"]


def test_most_participants_first_unknown_last_ties_keep_deadline_order():
    rows = _rows(hk("few", participants=10, registration_closes_at=NOW + timedelta(days=1)),
                 hk("none", registration_closes_at=NOW + timedelta(days=2)),
                 hk("many-late", participants=500, registration_closes_at=NOW + timedelta(days=9)),
                 hk("many-soon", participants=500, registration_closes_at=NOW + timedelta(days=4)))
    out = discovery.sort_listings(rows, "participants", NOW, {})
    assert [r.primary.source_id for r in out] == ["many-soon", "many-late", "few", "none"]


def test_starts_soonest_then_under_way_then_unknown():
    rows = _rows(hk("started-long-ago", starts_at=NOW - timedelta(days=30)),
                 hk("no-start"),
                 hk("in-5d", starts_at=NOW + timedelta(days=5)),
                 hk("started-yesterday", starts_at=NOW - timedelta(days=1)),
                 hk("in-1d", starts_at=NOW + timedelta(days=1)))
    out = discovery.sort_listings(rows, "starts", NOW, {})
    assert [r.primary.source_id for r in out] == ["in-1d", "in-5d", "started-yesterday", "started-long-ago",
                                                   "no-start"]


def test_newest_first_by_when_logr_first_saw_the_hackathon():
    rows = _rows(hk("old"), hk("new"), hk("unknown"), hk("mid"))
    seen = {"devfolio:old": "2026-11-01T00:00:00Z", "devfolio:new": "2026-11-20T00:00:00Z",
            "devfolio:mid": "2026-11-10T00:00:00.5Z"}
    out = discovery.sort_listings(rows, "newest", NOW, seen)
    assert [r.primary.source_id for r in out] == ["new", "mid", "old", "unknown"]


def test_a_merged_group_was_first_seen_when_its_first_copy_was():
    a, b = hk("a", source=Source.DEVFOLIO), hk("b", source=Source.LUMA)
    lst = Listing(a, [b])
    seen = {a.uid: "2026-11-20T00:00:00Z", b.uid: "2026-11-02T00:00:00Z"}
    assert discovery.first_seen_of(lst, seen) == datetime(2026, 11, 2, tzinfo=UTC)
    assert not discovery.is_new(lst, seen, datetime(2026, 11, 10, tzinfo=UTC))
    assert discovery.is_new(lst, seen, datetime(2026, 11, 1, tzinfo=UTC))
    assert not discovery.is_new(lst, seen, None), "no last visit: nothing is new"


def test_prize_sort_is_the_same_function_the_api_used():
    rows = _rows(hk("none"), hk("small", prize="$100"), hk("big", prize="₹5 lakh"))
    assert [r.primary.source_id for r in discovery.sort_listings(rows, "prize", NOW, {})] == ["big", "small", "none"]


# --- not interested -----------------------------------------------------------------------


def test_not_interested_add_undo_and_per_user(store):
    mine, theirs = discovery.NotInterested(store.db, "local"), discovery.NotInterested(store.db, "github:2")
    assert mine.add("devfolio:a") is True
    assert mine.add("devfolio:a") is False, "already hidden"
    assert mine.uids() == {"devfolio:a"} and theirs.uids() == set()
    assert [uid for uid, _ in mine.all()] == ["devfolio:a"]
    assert mine.remove("devfolio:a") is True and mine.remove("devfolio:a") is False
    assert mine.uids() == set()


def test_hiding_never_moves_the_catalog_version(store):
    store.upsert_many([hk("a")])
    v = store.catalog_version()
    discovery.NotInterested(store.db, "local").add("devfolio:a")
    assert store.catalog_version() == v, "per-user data must not rebuild everyone's listings cache"


def test_how_many_listings_one_user_can_hide_is_limited(store, monkeypatch):
    monkeypatch.setattr(limits, "NOT_INTERESTED_MAX", 2)
    ni = discovery.NotInterested(store.db, "local")
    ni.add("devfolio:a")
    ni.add("devfolio:b")
    assert ni.add("devfolio:b") is False  # hiding one already hidden isn't another
    with pytest.raises(limits.LimitReached, match="at most 2"):
        ni.add("devfolio:c")


def test_hiding_one_copy_hides_the_whole_merged_group():
    a, b, c = hk("a", source=Source.DEVFOLIO), hk("b", source=Source.LUMA), hk("c")
    rows = [Listing(a, [b]), Listing(c)]
    assert discovery.without_hidden(rows, {b.uid}) == [rows[1]]
    assert discovery.without_hidden(rows, set()) == rows


def test_marking_discover_seen_returns_the_previous_visit(store):
    prefs = Preferences(store.db)
    assert discovery.last_visit(prefs.all()) is None
    assert discovery.mark_seen(prefs, NOW) is None
    assert discovery.last_visit(prefs.all()) == NOW
    assert discovery.mark_seen(prefs, NOW + timedelta(hours=2)) == NOW
    assert prefs.get("discover_seen_at") == "2026-11-25T08:00:00Z"


# --- changes to prize, mode, location and team size ---------------------------------------


def _upsert(store, monkeypatch, h, at):
    monkeypatch.setattr(store_mod, "utcnow", lambda: at)
    return store.upsert_many([h])


def test_prize_mode_location_and_team_size_changes_are_recorded(store, monkeypatch):
    t0 = NOW - timedelta(days=5)
    base = dict(prize="Prize TBA", mode=Mode.ONLINE, team_size_min=1, team_size_max=4)
    _upsert(store, monkeypatch, hk("a", **base), t0)
    res = _upsert(store, monkeypatch, hk("a", **(base | dict(
        prize="$5,000", mode=Mode.OFFLINE, location="Pune", team_size_min=2))), t0 + timedelta(days=1))
    rows = [(r["field"], r["old_value"], r["new_value"]) for r in store.history("devfolio:a")]
    assert rows == [("mode", "online", "offline"), ("prize", "Prize TBA", "$5,000"), ("team_size", "1–4", "2–4")]
    assert ("devfolio:a", "prize", "Prize TBA", "$5,000") in res.date_changes
    _upsert(store, monkeypatch, hk("a", **(base | dict(prize="$5,000", mode=Mode.OFFLINE, location="Mumbai",
                                                      team_size_min=2))), t0 + timedelta(days=2))
    assert [(r["field"], r["old_value"], r["new_value"]) for r in store.history("devfolio:a")][-1] == (
        "location", "Pune", "Mumbai")


def test_a_value_published_for_the_first_time_is_not_a_change(store, monkeypatch):
    _upsert(store, monkeypatch, hk("a"), NOW - timedelta(days=2))  # mode unknown, no prize, place or team
    _upsert(store, monkeypatch, hk("a", mode=Mode.ONLINE, prize="$1,000", location="Online", team_size_max=4),
            NOW - timedelta(days=1))
    assert store.history("devfolio:a") == []
    _upsert(store, monkeypatch, hk("a", mode=Mode.ONLINE, team_size_max=4), NOW)  # the prize is gone again
    assert [(r["field"], r["old_value"], r["new_value"]) for r in store.history("devfolio:a")] == [
        ("location", "Online", None), ("prize", "$1,000", None)]


def test_a_prize_change_is_never_sent_as_a_moved_deadline(store, monkeypatch):
    monkeypatch.setattr(tracking, "utcnow", lambda: NOW - timedelta(days=3))
    far = datetime(2027, 3, 1, 18, 29, tzinfo=UTC)  # no reminders in play
    _upsert(store, monkeypatch, hk("a", prize="Prize TBA", location="Pune", registration_closes_at=far),
            NOW - timedelta(days=4))
    Tracker(store.db, Scope.user("local")).track("devfolio:a")
    Preferences(store.db).set("notify_email", "me@example.com")
    _upsert(store, monkeypatch, hk("a", prize="$5,000", location="Mumbai", mode=Mode.OFFLINE,
                                   registration_closes_at=far), NOW - timedelta(days=2))
    assert {r["field"] for r in store.history("devfolio:a")} == {"prize", "location"}
    assert collect(store, "local", NOW, since=None) == []
    # a date move in the same history still is one
    _upsert(store, monkeypatch, hk("a", prize="$5,000", location="Mumbai", mode=Mode.OFFLINE,
                                   registration_closes_at=far + timedelta(days=7)), NOW - timedelta(days=1))
    sent: list = []

    class Sink:
        name = "email"

        def send(self, msg):
            sent.append(msg)

    run_pass(store, NOW, NotifierConfig(), channel_factory=lambda prefs, config: [Sink()])
    assert [m.kind for m in sent] == ["moved"]
    assert "registration closes moved" in sent[0].text and "$5,000" not in sent[0].text
