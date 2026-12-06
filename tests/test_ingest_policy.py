"""logr.ingest_policy: which pages Logr reads for a user, and when it gives up
and asks them to paste the text instead (Phase 10.2).

- LinkedIn is never fetched (any subdomain, lnkd.in, also after a redirect).
- robots.txt is honoured for Logr's user agent, per hop; a missing one allows,
  one Logr can't read refuses. It is cached for a day.
- 401, 403, 429 or a bot-challenge page: give up at once, never retry.

Never touches the network: a fake resolver and an httpx transport stand in."""

from __future__ import annotations

import httpx
import pytest
from test_netguard import PUBLIC, resolver
from test_netguard_fetch import Site, html, moved

from logr import ingest_policy
from logr.ingest_policy import CantFetch, PasteInstead, allowed_by_robots, fetch_page, fetch_text


@pytest.fixture(autouse=True)
def _fresh_cache():
    ingest_policy.clear_robots_cache()
    yield
    ingest_policy.clear_robots_cache()


def robots(text: str, status: int = 200, ctype: str = "text/plain") -> httpx.Response:
    return httpx.Response(status, text=text, headers={"Content-Type": ctype})


def get(url: str, site: Site, **kw):
    return fetch_page(url, transport=site, resolver=resolver(PUBLIC), **kw)


def hosts(site: Site) -> list[str]:
    return [r.headers["host"] + r.url.raw_path.decode() for r in site.requests]


# --- LinkedIn ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://www.linkedin.com/posts/someone_hackathon-activity-1234", "https://linkedin.com/feed/update/x",
    "https://in.linkedin.com/company/x", "http://LinkedIn.com/x", "https://lnkd.in/abcdef", "https://LNKD.IN/x",
    "https://www.linkedin.com./posts/x", "https://linkedin.cn/x",
])
def test_linkedin_is_never_fetched(url):
    site = Site({})
    calls: list = []
    with pytest.raises(PasteInstead) as e:
        fetch_page(url, transport=site, resolver=resolver(PUBLIC, calls=calls))
    assert "paste" in str(e.value).lower() and "LinkedIn" in str(e.value)
    assert site.requests == [] and calls == []  # not even a name lookup


@pytest.mark.parametrize("url", ["https://notlinkedin.com/x", "https://linkedin.com.example.org/x",
                                 "https://example.org/linkedin.com/x"])
def test_names_that_only_look_like_linkedin_are_fetched(url):
    host = url.split("/")[2]
    path = "/" + url.split("/", 3)[3]
    site = Site({f"{host}{path}": html()})
    assert get(url, site).ok


def test_a_redirect_to_linkedin_is_refused_before_it_is_followed():
    site = Site({"short.example.net/x": moved("https://www.linkedin.com/posts/y")})
    with pytest.raises(PasteInstead, match="LinkedIn"):
        get("https://short.example.net/x", site)
    assert not any("linkedin" in h for h in hosts(site))


# --- robots.txt --------------------------------------------------------------------------------------


def test_a_page_robots_txt_disallows_is_not_fetched():
    site = Site({"event.example.org/robots.txt": robots("User-agent: *\nDisallow: /hack\n"),
                 "event.example.org/hack": html()})
    with pytest.raises(PasteInstead) as e:
        get("https://event.example.org/hack", site)
    assert "robots.txt" in str(e.value) and "paste" in str(e.value).lower()
    assert hosts(site) == ["event.example.org/robots.txt"]


def test_an_allowed_page_is_fetched_after_robots_txt():
    site = Site({"event.example.org/robots.txt": robots("User-agent: *\nDisallow: /admin\n"),
                 "event.example.org/hack": html("<p>Garage Hack</p>")})
    page = get("https://event.example.org/hack", site)
    assert page.body == b"<p>Garage Hack</p>"
    assert hosts(site) == ["event.example.org/robots.txt", "event.example.org/hack"]


@pytest.mark.parametrize("status", [404, 410])
def test_a_missing_robots_txt_allows(status):
    site = Site({"event.example.org/robots.txt": robots("gone", status, "text/html"),
                 "event.example.org/hack": html()})
    assert get("https://event.example.org/hack", site).ok


def test_an_html_page_served_as_robots_txt_is_no_robots_txt():
    # single-page apps answer every path with their page
    site = Site({"event.example.org/robots.txt": robots("<html>Disallow: /</html>", 200, "text/html"),
                 "event.example.org/hack": html()})
    assert get("https://event.example.org/hack", site).ok


@pytest.mark.parametrize("answer", [robots("err", 500), robots("err", 503), robots("no", 401), robots("no", 403),
                                    robots("slow down", 429)])
def test_a_robots_txt_logr_cannot_read_refuses(answer):
    site = Site({"event.example.org/robots.txt": answer, "event.example.org/hack": html()})
    with pytest.raises(CantFetch, match="robots.txt"):
        get("https://event.example.org/hack", site)
    assert hosts(site) == ["event.example.org/robots.txt"]


def test_an_unreachable_robots_txt_refuses_and_isnt_cached():
    def down(request):
        raise httpx.ConnectError("refused")
    with pytest.raises(CantFetch, match="robots.txt"):
        fetch_page("https://event.example.org/hack", transport=httpx.MockTransport(down), resolver=resolver(PUBLIC))
    site = Site({"event.example.org/robots.txt": robots("User-agent: *\nAllow: /\n"),
                 "event.example.org/hack": html()})
    assert get("https://event.example.org/hack", site).ok  # asked again


def test_robots_txt_is_checked_for_every_hop():
    site = Site({"short.example.net/robots.txt": robots("User-agent: *\nAllow: /\n"),
                 "short.example.net/x": moved("https://event.example.org/private/hack"),
                 "event.example.org/robots.txt": robots("User-agent: *\nDisallow: /private\n"),
                 "event.example.org/private/hack": html()})
    with pytest.raises(PasteInstead, match="robots.txt"):
        get("https://short.example.net/x", site)
    assert "event.example.org/private/hack" not in hosts(site)


def test_robots_txt_is_cached_for_a_day(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ingest_policy, "_monotonic", lambda: clock[0])
    site = Site({"event.example.org/robots.txt": robots("User-agent: *\nAllow: /\n"),
                 "event.example.org/a": html(), "event.example.org/b": html()})
    get("https://event.example.org/a", site)
    get("https://event.example.org/b", site)
    assert hosts(site).count("event.example.org/robots.txt") == 1
    clock[0] += ingest_policy.ROBOTS_TTL + 1
    get("https://event.example.org/a", site)
    assert hosts(site).count("event.example.org/robots.txt") == 2
    assert 3600 * 12 <= ingest_policy.ROBOTS_TTL <= 3600 * 48


# The rules themselves (RFC 9309): the most specific match wins, Allow wins a
# tie, Logr's own group replaces the * group, * and $ are wildcards.
RULES = [
    ("User-agent: *\nDisallow: /", "/hack", False),
    ("User-agent: *\nDisallow:", "/hack", True),  # an empty Disallow allows everything
    ("", "/hack", True),
    ("User-agent: *\nAllow: /\nDisallow: /events/private", "/events/private/1", False),  # longer wins
    ("User-agent: *\nDisallow: /\nAllow: /events", "/events/x", True),
    ("User-agent: *\nDisallow: /events\nAllow: /events", "/events", True),  # a tie: Allow
    ("User-agent: *\nDisallow: /\n\nUser-agent: Logr\nAllow: /", "/hack", True),  # Logr's group only
    ("User-agent: *\nAllow: /\n\nUser-agent: logr/0.1\nDisallow: /hack", "/hack/1", False),
    ("User-agent: GoogleBot\nDisallow: /\n\nUser-agent: *\nAllow: /", "/hack", True),
    ("User-agent: OtherBot\nUser-agent: Logr\nDisallow: /x", "/x/y", False),  # a group naming several agents
    ("User-agent: Logr\nDisallow: /a\n\nUser-agent: Logr\nDisallow: /b", "/b", False),  # groups are merged
    ("User-agent: *\nDisallow: /*.json$", "/data.json", False),
    ("User-agent: *\nDisallow: /*.json$", "/data.json?x=1", True),
    ("User-agent: *\nDisallow: /*?session=", "/hack?session=1", False),
    ("User-agent: *\nDisallow: /hack # no bots\n", "/hack", False),  # comments
    ("user-agent: *\r\ndisallow: /HACK", "/hack", True),  # paths are case-sensitive
    ("User-agent: *\nDisallow: /", "/robots.txt", True),
    ("Disallow: /\nUser-agent: *\nAllow: /", "/hack", True),  # a rule before any group counts for none
    ("User-agent: *\nCrawl-delay: 10\nSitemap: https://x/s.xml\nDisallow: /x", "/x", False),
]


@pytest.mark.parametrize(("text", "path", "allowed"), RULES)
def test_robots_rules(text, path, allowed):
    assert allowed_by_robots(text, path) is allowed


# --- refusals and bot walls --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_refusal_means_paste_the_text_and_no_retry(status):
    site = Site({"event.example.org/robots.txt": robots("", 404), "event.example.org/hack": html("no", status)})
    with pytest.raises(PasteInstead) as e:
        get("https://event.example.org/hack", site)
    assert "paste" in str(e.value).lower()
    assert hosts(site).count("event.example.org/hack") == 1


CHALLENGES = [
    html("<title>Just a moment...</title><script>window._cf_chl_opt={}</script>", 503),
    html("<p>checking</p>", 403, **{"cf-mitigated": "challenge"}),
    html("<p>One moment.</p>", 200, **{"cf-mitigated": "challenge"}),  # the header alone says it
    html("<html><title>Just a moment...</title></html>", 200),
    html('<div class="cf-browser-verification">Checking your browser before accessing</div>', 200),
    html('<script src="https://ct.captcha-delivery.com/c.js"></script>', 200),
    html('<div id="px-captcha"></div>', 200),
    html("<script>var _Incapsula_Resource = 1;</script>", 200),
    html("<script>AwsWafIntegration.checkForceRefresh()</script>", 200),
    html("<h1>Please verify you are human</h1>", 200),
]


@pytest.mark.parametrize("answer", CHALLENGES, ids=range(len(CHALLENGES)))
def test_a_bot_challenge_means_paste_the_text(answer):
    site = Site({"event.example.org/robots.txt": robots("", 404), "event.example.org/hack": answer})
    with pytest.raises(PasteInstead, match="(?i)paste"):
        get("https://event.example.org/hack", site)
    assert hosts(site).count("event.example.org/hack") == 1


def test_ordinary_pages_that_mention_captchas_are_not_challenges():
    page = ('<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
            '<form><div class="g-recaptcha"></div></form><p>Register by 20 Dec</p>' + "<p>more</p>" * 5000
            + "<p>Please verify you are human when you register.</p>")
    site = Site({"event.example.org/robots.txt": robots("", 404), "event.example.org/hack": html(page)})
    assert get("https://event.example.org/hack", site).ok


@pytest.mark.parametrize(("status", "words"), [(404, "wasn't found"), (500, "error"), (502, "error")])
def test_other_failures_say_what_happened(status, words):
    site = Site({"event.example.org/robots.txt": robots("", 404), "event.example.org/hack": html("x", status)})
    with pytest.raises(CantFetch, match=words) as e:
        get("https://event.example.org/hack", site)
    assert not isinstance(e.value, PasteInstead)  # nothing says the site refuses Logr


def test_guard_refusals_become_cant_fetch_without_the_address():
    with pytest.raises(CantFetch) as e:
        fetch_page("https://event.example.org/SECRET", transport=Site({}), resolver=resolver("10.0.0.1"))
    assert "SECRET" not in str(e.value)
    with pytest.raises(CantFetch):
        fetch_page("file:///etc/passwd", transport=Site({}), resolver=resolver(PUBLIC))


def test_fetch_text_gives_the_final_address_and_the_page_as_text():
    site = Site({"event.example.org/robots.txt": robots("", 404),
                 "event.example.org/old": moved("/hack"),
                 "event.example.org/hack": html('<h1>Garage Hack</h1><a href="/register">Register</a>')})
    url, text = fetch_text("https://event.example.org/old", transport=site, resolver=resolver(PUBLIC))
    assert url == "https://event.example.org/hack"
    assert text == "Garage Hack\nRegister <https://event.example.org/register>"
