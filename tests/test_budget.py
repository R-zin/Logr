"""Phase 6 hardening: per-site request budgets."""
import httpx
import pytest

from logr.http import BudgetExceeded, Http, site_of
from logr.models import Source
from logr.store import Store
from logr.sync import SyncOptions, sync
from test_phase2 import FIX, _open_devpost


def test_site_of_groups_subdomains():
    assert site_of("https://kiroween.devpost.com/details/dates") == "devpost.com"
    assert site_of("https://devpost.com/api/hackathons") == "devpost.com"
    assert site_of("https://api.devfolio.co/api/search") == "devfolio.co"
    assert site_of("http://localhost:8000/x") == "localhost"


def test_budget_counts_retries_and_stops():
    n = {"calls": 0}

    def handler(req):
        n["calls"] += 1
        return httpx.Response(503)

    http = Http(httpx.Client(transport=httpx.MockTransport(handler)), retries=3, backoff=0,
                min_interval=0, budget_per_site=2)
    with pytest.raises(BudgetExceeded):  # 2 attempts (1 + 1 retry), then the budget blocks the next retry
        http.get_json("https://a.example.com/")
    with pytest.raises(BudgetExceeded, match="example.com"):
        http.get_json("https://b.example.com/")
    assert n["calls"] == 2  # never more requests than the budget, retries included
    other = Http(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))),
                 min_interval=0, budget_per_site=2)
    assert other.get_json("https://x.org/") == {}


def test_budget_exhaustion_keeps_partial_enrichment():
    listings = [dict(h, id=5000 + i) for i, h in enumerate(_open_devpost(3) * 4)]  # 12 open listings
    page = (FIX / "devpost_dates.html").read_text()
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.host == "devpost.com":
            return httpx.Response(200, json={"hackathons": listings, "meta": {"total_count": len(listings)}})
        return httpx.Response(200, text=page)

    http = Http(httpx.Client(transport=httpx.MockTransport(handler)), min_interval=0, budget_per_site=5)
    s = Store(":memory:")
    [r] = sync(s, [Source.DEVPOST], http=http, options=SyncOptions())
    assert r.error is None and r.fetched == 12
    assert r.enriched == 4 and r.enrich_errors == 0  # 1 listing request + 4 detail pages = budget of 5
    assert len(calls) == 5 and len(s.all()) == 12
