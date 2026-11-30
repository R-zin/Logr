"""Contract checks against the real source endpoints (Phase 6 hardening).

The connectors read undocumented endpoints that a site can change at any time;
the recorded-fixture tests can't notice that. These fetch one page from each
source and check the shape Logr relies on. They run weekly in CI
(.github/workflows/live.yml) and on demand: LOGR_LIVE=1 pytest tests/live -v
"""

from datetime import datetime, timedelta, timezone

import pytest

from logr.http import Http
from logr.models import Source
from logr.sources import CONNECTORS

pytestmark = pytest.mark.live
NOW = datetime.now(timezone.utc)


@pytest.fixture(scope="module")
def http():
    h = Http(min_interval=1.0)  # gentle: a few requests per source, spaced out
    yield h
    h.close()


@pytest.mark.parametrize("source", list(CONNECTORS), ids=lambda s: s.value)
def test_listing_shape(source, http):
    conn = CONNECTORS[source](http, max_pages=1)
    items = []
    for h in conn.fetch():
        items.append(h)
        if len(items) >= 60:
            break
    assert len(items) >= 3, f"{source}: only {len(items)} listings — endpoint changed or empty?"
    assert len({h.uid for h in items}) == len(items), "duplicate ids"
    for h in items:
        assert h.title and h.url.startswith("http"), h
    dated = [h for h in items if h.deadlines() or h.starts_at]
    assert len(dated) >= len(items) * 0.5, f"{source}: most listings lost their dates"
    future = [h for h in dated if h.is_open(NOW)]
    assert future, f"{source}: no open listing at all"
    # sanity: nothing absurdly far out (a year mis-parse would show up here)
    for h in dated:
        for d in h.deadlines():
            assert d.at < NOW + timedelta(days=3 * 365), (h.uid, d)


@pytest.mark.parametrize("source", [s for s, c in CONNECTORS.items() if c.can_enrich], ids=lambda s: s.value)
def test_detail_pages_still_parse(source, http):
    conn = CONNECTORS[source](http, max_pages=1)
    open_items = [h for h in conn.fetch() if h.is_open(NOW)][:5]
    assert open_items, f"{source}: nothing open to check"
    patches = [conn.enrich(h) for h in open_items]
    assert any(p and p.get("rounds") for p in patches), f"{source}: detail pages no longer yield a timeline"
