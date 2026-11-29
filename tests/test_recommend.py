from datetime import datetime, timedelta, timezone

import pytest

from logr.models import Hackathon, Mode, Source
from logr.recommend import build_profile, normalize_skills, recommend, theme_phrases
from logr.tracking import Status, Tracked

UTC = timezone.utc
NOW = datetime(2026, 11, 29, 6, tzinfo=UTC)


def hk(sid, title, *, days=10, themes=(), mode=Mode.ONLINE, location=None, prize=None,
       team=(None, None), source=Source.DEVPOST, **kw):
    return Hackathon(source=source, source_id=sid, title=title, url=f"https://{sid}.example",
                     themes=list(themes), mode=mode, location=location, prize=prize,
                     team_size_min=team[0], team_size_max=team[1],
                     registration_closes_at=NOW + timedelta(days=days), **kw)


def tr(uid, status=Status.REGISTERED, team=()):
    return Tracked(uid=uid, status=status, added_at=NOW, updated_at=NOW, team=list(team))


def titles(sugs):
    return [s.hackathon.title for s in sugs]


def test_theme_phrases_split_and_drop_generic():
    h = hk("a", "X", themes=["Machine Learning/AI", "Open Ended", "Beginner Friendly", "FinTech & Web3"])
    assert set(theme_phrases(h)) == {"machine learning", "ai", "fintech", "web3"}


def test_skills_rank_matching_hackathons_first():
    items = [hk("a", "Pixel Jam", themes=["Gaming"], prize="$50,000"),
             hk("b", "Health AI Sprint", themes=["Healthcare"], prize="$1,000"),
             hk("c", "Ledger Hack", themes=["FinTech"])]
    sugs, profile = recommend(items, [], now=NOW, skills="healthcare, fintech")
    assert titles(sugs)[:2] == ["Health AI Sprint", "Ledger Hack"]
    assert "matches your skills: healthcare" in sugs[0].reasons[0].lower()
    assert profile.skills == ["healthcare", "fintech"]


def test_history_themes_weighted_by_status():
    done = hk("won", "Old Win", themes=["Climate"], days=-30)
    maybe = hk("int", "Old Maybe", themes=["Gaming"], days=-30)
    p = build_profile([tr(done.uid, Status.WON), tr(maybe.uid, Status.INTERESTED)],
                      {done.uid: done, maybe.uid: maybe}, None)
    assert p.interests["climate"] > p.interests["gaming"]
    items = [hk("g", "Game Fest", themes=["Gaming"]), hk("c", "Carbon Hack", themes=["Climate"]), done, maybe]
    sugs, _ = recommend(items, [tr(done.uid, Status.WON), tr(maybe.uid, Status.INTERESTED)], now=NOW)
    assert titles(sugs) == ["Carbon Hack", "Game Fest"]
    assert any("like ones you track: Climate" in r for r in sugs[0].reasons)


def test_excludes_tracked_closed_and_merged_copies():
    mine = hk("m", "ETHIndia 2026", themes=["Web3"], source=Source.DEVFOLIO,
              starts_at=NOW + timedelta(days=20))
    copy = hk("l", "ETHIndia", themes=["Web3"], source=Source.LUMA, starts_at=NOW + timedelta(days=20))
    closed = hk("x", "Gone", days=-1, themes=["Web3"])
    fresh = hk("f", "New Web3 Hack", themes=["Web3"])
    sugs, _ = recommend([mine, copy, closed, fresh], [tr(mine.uid)], now=NOW, skills="web3")
    assert titles(sugs) == ["New Web3 Hack"]  # the Luma copy of a tracked hackathon isn't suggested


def test_place_mode_and_team_fit():
    past = hk("p", "Old BLR", mode=Mode.OFFLINE, location="Bengaluru, Karnataka", days=-10)
    t = tr(past.uid, team=["a", "b", "c"])  # usual team of 4
    items = [past,
             hk("near", "Bangalore Build", mode=Mode.OFFLINE, location="Bangalore, Karnataka", team=(2, 4)),
             hk("far", "Delhi Build", mode=Mode.OFFLINE, location="New Delhi", team=(1, 2))]
    sugs, profile = recommend(items, [t], now=NOW)
    assert profile.team_size == 4
    assert titles(sugs) == ["Bangalore Build", "Delhi Build"]
    r = " | ".join(sugs[0].reasons)
    assert "Bengaluru" in r and "team of 4" in r and "offline like most" in r


def test_time_to_act():
    items = [hk("soon", "Closing Tonight", days=0.3, prize="$100,000"),
             hk("ok", "Next Week", days=7, prize="$100,000")]
    sugs, _ = recommend(items, [], now=NOW)
    assert titles(sugs) == ["Next Week", "Closing Tonight"]
    assert any("in 7 days" in r for r in sugs[0].reasons)


def test_cold_start_prefers_prize_then_soonest():
    items = [hk("a", "Small", prize="$500", days=5), hk("b", "Big", prize="$20,000", days=30),
             hk("c", "None A", days=3), hk("d", "None B", days=2)]
    sugs, profile = recommend(items, [], now=NOW)
    assert profile.empty and titles(sugs) == ["Big", "Small", "None B", "None A"]


def test_limit():
    items = [hk(str(i), f"H{i}") for i in range(20)]
    assert len(recommend(items, [], now=NOW, limit=5)[0]) == 5


@pytest.mark.parametrize("raw,ok", [
    ("AI, web3 ,  healthcare", "AI, web3, healthcare"),
    ("AI, ai, AI", "AI"),
])
def test_normalize_skills(raw, ok):
    assert normalize_skills(raw) == ok


@pytest.mark.parametrize("raw", ["", " , ", "x" * 41, ",".join(f"s{i}" for i in range(21))])
def test_normalize_skills_rejects(raw):
    with pytest.raises(ValueError):
        normalize_skills(raw)
