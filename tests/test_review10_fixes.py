"""Phase 10 review fixes (fix10): the edges around each fix of tests/test_review10_security.py and
tests/test_review10_correctness.py, and the cheap suspicions proved before they were fixed."""

from __future__ import annotations

import gzip
import imaplib
import json
import logging
import threading
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage

import httpx
import pytest
from test_ingest import ALICE, TEXT, as_, client, db_path, fake  # noqa: F401 - fixtures
from test_llm import KEY, NOW, RESPONSES, Provider, confirmed, custom, extractor, openrouter, run, usage
from test_llm import TEXT as LLM_TEXT
from test_mail_ingest import ALICE as MAIL_ALICE
from test_mail_ingest import FakeImap, address, config, mail, poll  # noqa: F401 - fixtures
from test_mail_ingest import db as maildb  # noqa: F401 - fixture
from test_netguard import PUBLIC, resolver
from test_netguard_fetch import Site, html

from logr import extract, ingest, ingest_policy, llm, llmextract, mailingest, netguard, pagetext, recommend, rounds
from logr.extract import Extraction, FakeExtractor, to_draft
from logr.models import Round
from logr.store import Store


@pytest.fixture
def db(tmp_path):
    store = Store(tmp_path / "s.db")
    yield store.db
    store.close()


def ex(**f) -> Extraction:
    return Extraction.model_validate({"is_hackathon": True, "reason": "r", **f})


# --- pagetext: linear, bounded, never a 500 ---------------------------------------------------------------------


def test_a_page_past_the_html_cap_is_read_only_as_far_as_the_cap(monkeypatch):
    monkeypatch.setattr(pagetext, "MAX_HTML_CHARS", 1_000)
    text = pagetext.html_to_text("<p>first</p>" + "<p>x</p>" * 400 + "<p>LAST-PARAGRAPH</p>")
    assert "first" in text and "LAST-PARAGRAPH" not in text


def test_stray_end_tags_between_valid_nesting_still_close_what_they_name():
    assert pagetext.html_to_text("<ul><li>one<li>two</ul></b><p>three</p>").splitlines() == ["one", "two", "three"]


def test_a_page_with_a_hundred_thousand_stray_end_tags_is_read_in_under_a_second():
    t = time.monotonic()
    pagetext.html_to_text("<div>" * 20_000 + "</i>" * 100_000)
    assert time.monotonic() - t < 1.0


@pytest.mark.parametrize("kind", ["application/json", "application/ld+json"])
def test_deeply_nested_json_as_a_page_is_text_not_an_error(kind):
    out = pagetext.page_text(b"[" * 300_000, kind)
    assert out.startswith("[[[")


def test_json_ld_that_is_too_big_is_kept_as_cut_text_and_few_blocks_are_read(monkeypatch):
    monkeypatch.setattr(pagetext, "MAX_JSON_CHARS", 50)
    big = '{"startDate":"2026-12-20","pad":"' + "x" * 200 + '"}'
    out = pagetext.html_to_text(f'<script type="application/ld+json">{big}</script>')
    assert out.startswith("Structured data: {") and len(out) < 100
    many = "".join('<script type="application/ld+json">{"a":1}</script>' for _ in range(50))
    assert pagetext.html_to_text(many).count("Structured data:") == pagetext.MAX_LD_BLOCKS


def test_a_deep_json_ld_block_does_not_hide_the_page_text():
    html_ = '<script type="application/ld+json">' + "[" * 100_000 + "</script><p>Garage Hack closes 20 Dec</p>"
    assert "Garage Hack closes 20 Dec" in pagetext.html_to_text(html_)


# --- cap_input: lines with real dates first --------------------------------------------------------------------


def test_lines_with_a_real_date_beat_lines_that_only_say_deadline_and_keep_document_order():
    filler = ["Deadline is coming, register now, results soon."] * 300
    dated = ["Round 1: 5 Oct 2026, 10:00 IST", "Round 2: 9 Nov 2026, 10:00 IST"]
    text = "\n".join([*filler[:150], dated[0], *filler[150:], dated[1]])
    capped, dropped = pagetext.cap_input_counted(text, 200)
    assert capped.truncated and dropped == 0
    assert capped.text.index("5 Oct 2026") < capped.text.index("9 Nov 2026")


def test_the_count_of_dated_lines_that_did_not_fit_is_said_in_the_draft():
    lines = [f"Round {i}: {i + 1} Oct 2026, 10:00 IST" for i in range(60)]
    capped, dropped = pagetext.cap_input_counted("\n".join(lines), 150)
    assert capped.truncated and dropped > 0
    d = to_draft(ex(), capped.text, "UTC", NOW, truncated=True, dropped_dated=dropped)
    assert any(f"{dropped} lines with a date did not fit" in w for w in d.warnings)
    d1 = to_draft(ex(), capped.text, "UTC", NOW, truncated=True, dropped_dated=1)
    assert any("1 line with a date did not fit" in w for w in d1.warnings)
    assert not any("did not fit" in w for w in to_draft(ex(), "x", "UTC", NOW, truncated=True).warnings)


# --- robots.txt ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("rules,path,allowed", [
    ("Disallow: /*.pdf$", "/a/b.pdf", False),
    ("Disallow: /*.pdf$", "/a/b.pdf?x=1", True),
    ("Disallow: /*.pdf$", "/a/b.pdfx", True),
    ("Disallow: /a*b*c", "/a-x-b-y-c", False),
    ("Disallow: /a*b*c", "/a-x-c-y-b", True),
    ("Disallow: /fish*", "/fish", False),
    ("Disallow: /fish$", "/fish/", True),
    ("Disallow: /*", "/anything", False),
    ("Disallow: /a*$", "/abc", False),
    ("Disallow: /ab*ab$", "/ab", True),  # the two parts can't overlap
    ("Disallow: /ab*ab$", "/abab", False),
    ("Disallow: /\nAllow: /public*", "/public/x", True),
    ("Disallow: /\nAllow: /public*", "/private/x", False),
    ("Disallow: /x**y", "/x-y", False),
])
def test_wildcards_and_end_anchors_follow_rfc_9309(rules, path, allowed):
    assert ingest_policy.allowed_by_robots(f"User-agent: *\n{rules}\n", path) is allowed


def test_a_robots_txt_with_thousands_of_lines_and_very_long_lines_is_parsed_within_the_caps():
    body = "User-agent: *\n" + "# pad\n" * ingest_policy.ROBOTS_MAX_LINES + "Disallow: /late\n"
    assert ingest_policy.allowed_by_robots(body, "/late")  # past the line cap: ignored
    long = "Disallow: /" + "#" * ingest_policy.ROBOTS_MAX_LINE  # a comment makes it "Disallow: /": everything
    assert ingest_policy.allowed_by_robots("User-agent: *\n" + long + "\nDisallow: /b\n", "/anything")
    assert not ingest_policy.allowed_by_robots("User-agent: *\n" + long + "\nDisallow: /b\n", "/b")


def test_a_wildcard_heavy_robots_file_with_a_huge_path_answers_fast():
    t = time.monotonic()
    rules = "User-agent: *\n" + "".join(f"Disallow: /{'*a' * 20}*b{i}\n" for i in range(200))
    ingest_policy.allowed_by_robots(rules, "/" + "a" * 20_000)
    assert time.monotonic() - t < 2


def test_netguard_truncates_instead_of_refusing_when_asked_and_still_refuses_otherwise():
    page = httpx.Response(200, content=b"x" * 5_000, headers={"Content-Type": "text/plain"})
    kw = {"max_bytes": 1_000, "accept": ("text/plain",), "resolver": resolver(PUBLIC)}
    site = Site({"event.example.org/r": page})
    got = netguard.fetch("https://event.example.org/r", transport=site, truncate=True, **kw)
    assert got.body == b"x" * 1_000
    with pytest.raises(netguard.Refused):
        netguard.fetch("https://event.example.org/r", transport=Site({"event.example.org/r": page}), **kw)


def test_netguard_truncates_a_compressed_body_without_unpacking_it_all():
    bomb = gzip.compress(b"y" * 5_000_000)
    page = httpx.Response(200, content=bomb, headers={"Content-Type": "text/plain", "Content-Encoding": "gzip"})
    got = netguard.fetch("https://event.example.org/r", max_bytes=1_000, accept=("text/plain",), truncate=True,
                         transport=Site({"event.example.org/r": page}), resolver=resolver(PUBLIC))
    assert got.body == b"y" * 1_000


def test_a_rule_past_500_kib_is_ignored_and_one_before_it_applies():
    ingest_policy.clear_robots_cache()
    big = "User-agent: *\nDisallow: /private\n" + "# pad\n" * 120_000 + "Disallow: /late\n"
    site = Site({"event.example.org/robots.txt": httpx.Response(200, text=big, headers={"Content-Type": "text/plain"}),
                 "event.example.org/late": html(), "event.example.org/private": html()})
    assert ingest_policy.fetch_page("https://event.example.org/late", transport=site, resolver=resolver(PUBLIC)).ok
    with pytest.raises(ingest_policy.PasteInstead):
        ingest_policy.fetch_page("https://event.example.org/private", transport=site, resolver=resolver(PUBLIC))


def test_a_rule_cut_in_half_at_the_limit_is_not_taken_for_a_whole_one():
    ingest_policy.clear_robots_cache()
    head = "User-agent: *\n"
    pad = "#" * (ingest_policy.ROBOTS_MAX_BYTES - len(head) - len("Disallow: /sec") - 1)
    body = head + pad + "\nDisallow: /secret\n"  # "Disallow: /sec" ends at the limit, "ret" is cut off
    assert len(head + pad + "\nDisallow: /sec") == ingest_policy.ROBOTS_MAX_BYTES
    site = Site({"event.example.org/robots.txt": httpx.Response(200, text=body, headers={"Content-Type": "text/plain"}),
                 "event.example.org/secondary": html()})
    assert ingest_policy.fetch_page("https://event.example.org/secondary", transport=site,
                                    resolver=resolver(PUBLIC)).ok


# --- llm: depth, usage rows, key, estimates ------------------------------------------------------------------


def test_parse_json_turns_deep_nesting_into_a_value_error():
    with pytest.raises(ValueError, match="nested"):
        llm.parse_json("[" * 300_000)
    with pytest.raises(ValueError, match="nested"):
        llm.parse_json("text " + '{"a":' * 300_000)


def test_a_deep_answer_closes_its_usage_row_and_costs_a_try_not_a_slot(db):
    confirmed(db, "github:7")
    deep = {"status": 200, "body": {"choices": [{"message": {"content": "[" * 300_000}}]}}
    with pytest.raises(extract.ExtractorError):
        run(extractor(db, openrouter(), Provider(deep, deep)), user_id="github:7")
    assert [u["outcome"] for u in usage(db)] == ["invalid"]
    assert not db.execute("SELECT 1 FROM llm_usage WHERE outcome='started'").fetchone()


def test_a_provider_body_nested_too_deep_is_a_failed_request_not_a_crash(db):
    confirmed(db, "github:7")
    p = Provider({"status": 500, "body": {}})
    p.transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"[" * 300_000))
    with pytest.raises(extract.ExtractorError):
        run(extractor(db, openrouter(), p), user_id="github:7")
    assert not db.execute("SELECT 1 FROM llm_usage WHERE outcome='started'").fetchone()


def test_an_unexpected_error_in_the_client_still_closes_the_row(db):
    confirmed(db, "github:7")
    p = Provider(RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        run(extractor(db, openrouter(), p), user_id="github:7")
    assert [u["outcome"] for u in usage(db)] == ["error"]


def _started(db, minutes_ago: int, user="github:7"):
    at = (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.execute("INSERT INTO llm_usage (user_id, at, purpose, base_url, model, outcome) VALUES (?,?,?,?,?,'started')",
               (user, at, "ingest", "https://openrouter.ai/api/v1", "m"))
    db.commit()


def test_a_fresh_started_row_counts_against_the_daily_number_and_a_stale_one_does_not_and_is_swept(db):
    confirmed(db, "github:7")
    _started(db, 1)
    with pytest.raises(extract.ExtractorUnavailable):
        run(extractor(db, openrouter(LOGR_LLM_USER_DAILY="1"), Provider()), user_id="github:7")
    db.execute("DELETE FROM llm_usage")
    _started(db, 60)
    run(extractor(db, openrouter(LOGR_LLM_USER_DAILY="1"), Provider("openrouter_json_schema")), user_id="github:7")
    assert sorted(u["outcome"] for u in usage(db)) == ["error", "ok"]


def test_the_budget_counts_a_running_request_at_its_estimate(db):
    confirmed(db, "github:7")
    cfg = custom(LOGR_LLM_PRICE_IN_PER_M="10", LOGR_LLM_PRICE_OUT_PER_M="10")
    estimate = llmextract.request_estimate(db, cfg, NOW, 5_000)
    budget = cfg.__class__(**{**cfg.__dict__, "budget_usd": estimate * 1.5}) if hasattr(cfg, "__dict__") else None
    assert budget is not None
    assert llmextract.over_budget(db, budget, NOW, 5_000) is False
    _started(db, 1)
    assert llmextract.over_budget(db, budget, NOW, 5_000) is True
    assert llmextract.over_budget(db, budget, NOW, 5_000, except_row=1) is False  # its own row is not counted twice


def test_a_threaded_stampede_cannot_pass_the_daily_number(tmp_path):
    path = tmp_path / "stampede.db"
    s = Store(path)
    confirmed(s.db, "github:7")
    s.close()
    out: list[str] = []

    def go(i: int) -> None:
        st = Store(path)
        try:
            run(extractor(st.db, openrouter(LOGR_LLM_USER_DAILY="3"),
                          Provider(*["openrouter_json_schema"] * 2)), LLM_TEXT + str(i), user_id="github:7")
            out.append("ok")
        except extract.ExtractorUnavailable:
            out.append("cap")
        finally:
            st.close()

    ts = [threading.Thread(target=go, args=(i,)) for i in range(10)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert out.count("ok") == 3 and out.count("cap") == 7, out


def test_a_threaded_stampede_cannot_pass_the_budget(tmp_path):
    path = tmp_path / "budget.db"
    s = Store(path)
    cfg0 = custom(LOGR_LLM_PRICE_IN_PER_M="10", LOGR_LLM_PRICE_OUT_PER_M="10", LOGR_LLM_USER_DAILY="100")
    one = llmextract.request_estimate(s.db, cfg0, NOW, pagetext.estimate_tokens(llmextract.SYSTEM_PROMPT) + 300)
    s.close()
    cfg = custom(LOGR_LLM_PRICE_IN_PER_M="10", LOGR_LLM_PRICE_OUT_PER_M="10", LOGR_LLM_USER_DAILY="100",
                 LOGR_LLM_BUDGET_USD=str(one * 2.5))
    out: list[str] = []
    gate = threading.Barrier(8)

    def slow(request: httpx.Request) -> httpx.Response:  # the answer takes a while: the requests overlap
        time.sleep(0.4)
        return httpx.Response(200, json=RESPONSES["openrouter_json_schema"]["body"])

    def go(i: int) -> None:
        st = Store(path)
        try:
            gate.wait(10)
            p = Provider()
            p.transport = httpx.MockTransport(slow)
            run(extractor(st.db, cfg, p), LLM_TEXT + str(i), user_id=None)
            out.append("ok")
        except extract.ExtractorUnavailable:
            out.append("budget")
        finally:
            st.close()

    ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert 1 <= out.count("ok") <= 3, out


def test_an_answer_without_usage_is_estimated_from_the_characters_and_the_prices(db):
    reply = json.loads(json.dumps(RESPONSES["openrouter_json_schema"]))
    reply["body"].pop("usage", None)
    p = Provider(reply)
    run(extractor(db, custom(LOGR_LLM_PRICE_IN_PER_M="3", LOGR_LLM_PRICE_OUT_PER_M="6"), p), user_id=None)
    (row,) = usage(db)
    sent = sum(len(m["content"]) for m in p.bodies[0]["messages"])
    answered = len(reply["body"]["choices"][0]["message"]["content"])
    assert row["input_tokens"] == -(-sent // 3) and row["output_tokens"] == -(-answered // 3)
    assert row["cost_usd"] == pytest.approx((row["input_tokens"] * 3 + row["output_tokens"] * 6) / 1e6)


def test_an_answer_without_usage_and_without_prices_is_charged_the_minimum_estimate(db):
    reply = json.loads(json.dumps(RESPONSES["openrouter_json_schema"]))
    reply["body"].pop("usage", None)
    run(extractor(db, openrouter(), Provider(reply)), user_id=None)
    assert usage(db)[0]["cost_usd"] == llm.UNKNOWN_COST_USD
    assert llmextract.month_spent(db, NOW) == llm.UNKNOWN_COST_USD


def test_an_answer_with_usage_is_still_taken_at_its_word(db):
    run(extractor(db, openrouter(), Provider("openrouter_json_schema")), user_id=None)
    assert usage(db)[0]["input_tokens"] == 4127


@pytest.mark.parametrize("form", ["plain", "urlencoded", "prefix"])
def test_the_key_is_gone_from_log_and_error_however_it_is_written_or_cut(db, caplog, form):
    confirmed(db, "github:7")
    shown = {"plain": KEY, "urlencoded": urllib.parse.quote(KEY, safe=""), "prefix": KEY[:12]}[form]
    p = Provider({"status": 401, "body": {"error": {"message": "x" * 295 + shown + " rest"}}})
    caplog.set_level(logging.WARNING)
    with pytest.raises(extract.ExtractorError) as err:
        run(extractor(db, openrouter(), p), user_id="github:7")
    assert KEY[:8] not in caplog.text and KEY[:8] not in str(err.value)
    assert urllib.parse.quote(KEY, safe="") not in caplog.text


def test_a_key_with_characters_that_get_encoded_is_removed_in_both_forms(db, caplog):
    key = "sk/or+v1=abc/DEF+ghi=0123456789"
    p = Provider({"status": 401, "body": {"error": {"message": f"bad {urllib.parse.quote(key, safe='')} and {key}"}}})
    caplog.set_level(logging.WARNING)
    with pytest.raises(extract.ExtractorError):
        run(extractor(db, openrouter(LOGR_LLM_API_KEY=key), p), user_id=None)
    assert "abc" not in caplog.text and "ghi" not in caplog.text and "[key]" in caplog.text


def test_scrub_replaces_the_key_before_cutting_and_cuts_after():
    c = llm.Client(openrouter(), None)  # type: ignore[arg-type]
    out = c.scrub("a " * 400 + KEY)
    assert KEY not in out and len(out) <= llm.ERROR_CHARS
    assert c.scrub("bad key " + KEY + " here") == "bad key [key] here"


# --- extract.quote_found ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("quote,found", [
    ("25 Sep", True), ("2026", True), ("online", True), ("free", True), ("2", False), ("a", False), ("25", False),
    ("Sep", False), (" \"25\" ", False), ("", False), (None, False),
])
def test_a_quote_needs_four_characters_to_be_evidence(quote, found):
    assert extract.quote_found(quote, extract.normalize("Deadline 25 Sep 2026, online and free")) is found


def test_a_quote_that_is_the_whole_text_counts_however_short():
    assert extract.quote_found("Zed", extract.normalize("zed")) is True
    assert extract.quote_found("Zed", extract.normalize("Zed Hack")) is False


def test_a_short_value_can_quote_its_word():
    d = to_draft(ex(mode={"value": "online", "confidence": "high", "evidence": "online"}),
                 "A hackathon, fully online.", "UTC", NOW)
    assert d.fields["mode"].evidence_found and d.fields["mode"].confidence == "high"


# --- ingest: dedupe by tz and prompt ---------------------------------------------------------------------------


class Versioned(FakeExtractor):
    prompt_version = "v1"


def _read(db, f, **kw):
    return ingest.create(db, ALICE, "Registration closes 20 December 2026. Zed Hack.", source_kind="text",
                         extractor=f, user_tz=kw.get("tz", "Asia/Kolkata"), now=NOW)


@pytest.fixture
def idb(db_path):  # noqa: F811
    s = Store(db_path)
    yield s.db
    s.close()


def _zed():
    return FakeExtractor({"Zed Hack": ex(title={"value": "Zed Hack", "confidence": "high", "evidence": "Zed Hack"})})


def test_the_same_text_in_the_same_zone_is_one_draft_and_the_fingerprint_ignores_the_zone(idb):
    f = _zed()
    a, new_a = _read(idb, f)
    b, new_b = _read(idb, f)
    c, new_c = _read(idb, f, tz="America/New_York")
    assert (new_a, new_b, new_c) == (True, False, True) and a.id == b.id != c.id
    assert a.draft.read_tz == "Asia/Kolkata" and c.draft.read_tz == "America/New_York"
    shas = {r[0] for r in idb.execute("SELECT input_sha256 FROM ingest_drafts")}
    assert len(shas) == 1  # the fingerprint is still the input's alone
    assert [r.id for r in ingest.mine(idb, ALICE, "pending")] == [c.id, a.id]


def test_a_draft_made_with_another_prompt_is_read_again_and_a_plain_extractor_never_mismatches(idb):
    old = Versioned({"Zed Hack": _zed().canned["Zed Hack"]})
    a, _ = _read(idb, old)
    same, new_same = _read(idb, old)
    assert not new_same and same.id == a.id and a.draft.prompt_version == "v1"
    newer = Versioned({"Zed Hack": _zed().canned["Zed Hack"]})
    newer.prompt_version = "v2"
    b, new_b = _read(idb, newer)
    assert new_b and b.draft.prompt_version == "v2"
    plain, new_plain = _read(idb, _zed())  # no prompt version: matches the newest draft read in this zone
    assert not new_plain and plain.id == b.id


# --- the API: source_url -----------------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["source_url", "url"])
@pytest.mark.parametrize("bad", ["https://alice:hunter2@intranet.example.org/p", "https://alice@intranet.example.org/",
                                 "https://:pw@intranet.example.org/"])
def test_an_address_with_a_user_name_or_password_is_refused(client, fake, field, bad):  # noqa: F811
    body = {"text": TEXT, "source_url": bad} if field == "source_url" else {"url": bad}
    r = client.post("/api/ingest", headers=as_("alice"), json=body)
    assert r.status_code == 422 and "user name or password" in r.text and "hunter2" not in r.text.replace(bad, "")


def test_the_fragment_is_dropped_and_an_at_sign_in_the_query_is_fine(client, fake, db_path):  # noqa: F811
    r = client.post("/api/ingest", headers=as_("alice"),
                    json={"text": TEXT, "source_url": "https://event.example.org/p?contact=a@b.org#token=abc"})
    assert r.status_code == 201, r.text
    assert r.json()["source_url"] == "https://event.example.org/p?contact=a@b.org"
    (call,) = [c for c in fake.calls if c["source_url"]]
    assert "token" not in call["source_url"]


# --- mail ------------------------------------------------------------------------------------------------------


def _wrap(inner: EmailMessage, depth: int = 1) -> EmailMessage:
    outer = EmailMessage()
    outer["Subject"] = f"level {depth}"
    outer.set_content(f"outer text {depth}")
    outer.add_attachment(inner)
    return outer


def test_attached_messages_are_read_to_a_bounded_depth_and_count():
    core = EmailMessage()
    core["Subject"] = "core"
    core.set_content("CORE-TEXT")
    two = _wrap(core, 2)
    one = _wrap(two, 1)
    top = _wrap(one, 0)
    text = mailingest.body_text(top)
    assert "outer text 0" in text and "outer text 1" in text and "outer text 2" in text  # depth 2 of attached
    assert "CORE-TEXT" not in text  # the third level down is not read
    many = EmailMessage()
    many.set_content("main")
    for i in range(mailingest.ATTACHED_MAX + 3):
        one_more = EmailMessage()
        one_more.set_content(f"ATTACHED-{i}")
        many.add_attachment(one_more)
    t = mailingest.body_text(many)
    assert f"ATTACHED-{mailingest.ATTACHED_MAX - 1}" in t and f"ATTACHED-{mailingest.ATTACHED_MAX}" not in t


def test_other_attachments_are_still_never_read():
    m = EmailMessage()
    m.set_content("main body")
    m.add_attachment(b"SECRET-FILE", maintype="application", subtype="octet-stream", filename="a.bin")
    m.add_attachment("SECRET-TEXT-FILE", subtype="plain", filename="a.txt")
    assert "SECRET" not in mailingest.body_text(m)


def test_an_email_with_no_text_at_all_is_one_unreadable_message_not_a_failure(maildb, config):  # noqa: F811
    m = EmailMessage()
    m["From"], m["To"], m["Message-ID"] = "alice@example.com", address(maildb, MAIL_ALICE, config), "<empty@x>"
    m.set_content("")
    m.add_attachment(b"\x89PNG", maintype="image", subtype="png", filename="screenshot.png")
    imap = FakeImap({1: m.as_bytes()})
    rep = poll(maildb, config, imap)
    assert (rep.unreadable, rep.failed, rep.drafts) == (1, 0, 0) and imap.moved == {} and not imap.messages
    (row,) = maildb.execute("SELECT message_id, draft_id FROM ingest_messages").fetchall()
    assert tuple(row) == ("<empty@x>", None)


class Flaky(FakeImap):
    """BAD for MOVE, then the given commands raise or answer NO."""

    def __init__(self, *a, raising=(), **kw):
        super().__init__(*a, **kw)
        self.raising = {c.upper() for c in raising}
        self.log: list[str] = []

    def uid(self, command, *args):
        c = command.upper()
        self.log.append(c)
        if c in self.raising:
            raise imaplib.IMAP4.error(f"{c} command error: BAD")
        if c == "COPY":
            return "OK", [b""]
        return super().uid(command, *args)


def test_a_server_without_move_gets_copy_then_delete_and_the_message_is_gone_after_the_expunge(maildb, config):  # noqa: F811
    from dataclasses import replace
    cfg = replace(config, done_folder="Logr/Done")
    imap = Flaky({5: mail(address(maildb, MAIL_ALICE, cfg))}, raising=("MOVE",))
    rep = poll(maildb, cfg, imap)
    assert (rep.failed, rep.drafts) == (0, 1)
    assert imap.log.count("COPY") == 1 and not imap.messages  # copied, flagged deleted, expunged


def test_an_unexpected_error_while_tidying_is_not_a_failed_message(maildb, config):  # noqa: F811
    class Odd(FakeImap):
        def uid(self, command, *args):
            if command.upper() == "STORE":
                raise RuntimeError("server hiccup")
            return super().uid(command, *args)
    rep = poll(maildb, config, Odd({5: mail(address(maildb, MAIL_ALICE, config))}))
    assert (rep.failed, rep.drafts) == (0, 1)


def test_a_server_that_can_neither_move_nor_copy_keeps_the_message_marked_read_and_never_deletes_it(maildb, config):  # noqa: F811
    from dataclasses import replace
    cfg = replace(config, done_folder="Logr/Done")
    imap = Flaky({5: mail(address(maildb, MAIL_ALICE, cfg))}, raising=("MOVE", "COPY"))
    rep = poll(maildb, cfg, imap)
    assert (rep.failed, rep.drafts) == (0, 1)
    assert imap.flags[5] == {"\\Seen"} and 5 in imap.messages  # not deleted: it was never copied
    assert maildb.execute("SELECT COUNT(*) FROM ingest_messages").fetchone()[0] == 1


def test_a_failing_store_after_the_draft_is_made_is_not_a_failed_message_and_is_never_read_twice(maildb, config):  # noqa: F811
    imap = Flaky({5: mail(address(maildb, MAIL_ALICE, config))}, raising=("STORE",))
    rep = poll(maildb, config, imap)
    assert (rep.failed, rep.drafts) == (0, 1)
    again = poll(maildb, config, Flaky({5: imap.messages[5]}))  # the same message shows up again
    assert (again.drafts, again.duplicates) == (0, 1)


def test_a_dropped_connection_while_tidying_still_ends_the_poll(maildb, config):  # noqa: F811
    class Gone(FakeImap):
        def uid(self, command, *args):
            if command.upper() == "STORE":
                raise imaplib.IMAP4.abort("socket error: EOF")
            return super().uid(command, *args)
    with pytest.raises(imaplib.IMAP4.abort):
        poll(maildb, config, Gone({5: mail(address(maildb, MAIL_ALICE, config))}))


# --- rounds.merge ----------------------------------------------------------------------------------------------

D = [datetime(2027, m, 10, tzinfo=UTC) for m in (1, 2, 3, 4)]


def R(name, d):
    return Round(name=name, ends_at=d)


def test_a_reworded_and_moved_round_keeps_its_old_name_and_only_the_new_date():
    merged = rounds.merge([R("Idea Submission", D[0])], [R("Idea Round Deadline", D[1])])
    assert [(r.name, r.ends_at) for r in merged] == [("Idea Submission", D[1])]


def test_reworded_and_moved_matches_by_shared_word_and_nearest_date_when_several_remain():
    late = datetime(2027, 5, 10, tzinfo=UTC)
    old = [R("Idea Submission", D[0]), R("Prototype Submission", D[2]), R("Grand Finale", late)]
    new = [R("Prototype Round Deadline", D[3]), R("Idea Stage", D[1])]
    merged = rounds.merge(old, new)
    assert {(r.name, r.ends_at) for r in merged} == {("Prototype Submission", D[3]), ("Idea Submission", D[1]),
                                                     ("Grand Finale", late)}


def test_one_unexplained_round_on_each_side_is_the_same_round():
    merged = rounds.merge([R("Finale", D[0]), R("Round 1", D[1])], [R("Round 1", D[1]), R("The Grand Final", D[2])])
    assert [(r.name, r.ends_at) for r in merged] == [("Round 1", D[1]), ("Finale", D[2])]


def test_two_unexplained_rounds_with_nothing_in_common_are_not_guessed_at():
    merged = rounds.merge([R("Alpha", D[0]), R("Beta", D[1])], [R("Gamma", D[2]), R("Delta", D[3])])
    assert len(merged) == 4


def test_the_earlier_rules_hold_same_name_renamed_with_same_dates_and_rounds_the_page_dropped():
    assert [r.name for r in rounds.merge([R("Idea Round", D[0])], [R("idea  round", D[1])])] == ["Idea Round"]
    assert [r.name for r in rounds.merge([R("Idea Round", D[0])], [R("Concept Phase", D[0])])] == ["Idea Round"]
    merged = rounds.merge([R("Idea Round", D[0]), R("Finale", D[2])], [R("Idea Round", D[0])])
    assert [r.name for r in merged] == ["Idea Round", "Finale"]


# --- the cheap suspicions --------------------------------------------------------------------------------------


@pytest.mark.parametrize("local,when", [
    ("2026-12-20T18:30Z", datetime(2026, 12, 20, 18, 30, tzinfo=UTC)),
    ("2026-12-20 18:30:00Z", datetime(2026, 12, 20, 18, 30, tzinfo=UTC)),
    ("2026-12-20T18:30+05:30", datetime(2026, 12, 20, 13, 0, tzinfo=UTC)),
    ("2026-12-20 18:30 -0400", datetime(2026, 12, 20, 22, 30, tzinfo=UTC)),
])
def test_a_local_time_with_z_or_an_offset_is_accepted_and_read_in_that_zone(local, when):
    e = ex(registration_closes={"local": local, "evidence": "closes 20 December"})
    d = to_draft(e, "Registration closes 20 December", "Asia/Kolkata", NOW)
    assert d.values.registration_closes_at == when
    assert not any("timezone" in w for w in d.warnings)


def test_a_stated_zone_beside_an_offset_in_local_wins_and_a_date_alone_is_not_changed():
    e = ex(registration_closes={"local": "2026-12-20T18:30Z", "tz": "Asia/Kolkata", "tz_source": "stated"})
    assert to_draft(e, "x", "UTC", NOW).values.registration_closes_at == datetime(2026, 12, 20, 13, 0, tzinfo=UTC)
    assert extract.DateValue(local="2026-12-20").local == "2026-12-20"
    with pytest.raises(ValueError):
        extract.DateValue(local="2026-12-20+05:30")  # an offset without a time isn't one


def test_a_round_with_an_offset_is_read_in_that_zone_too():
    e = ex(rounds=[{"name": "Idea Round", "ends": "2026-12-20 18:30Z", "evidence": "Idea Round 20 December"}])
    d = to_draft(e, "Idea Round 20 December", "Asia/Kolkata", NOW)
    assert d.rounds[0].ends_at == datetime(2026, 12, 20, 18, 30, tzinfo=UTC)


def test_the_warning_about_eligibility_survives_three_good_reasons():
    parts = [(2.0, "matches your skill: rust"), (1.5, "online, like most you track"), (1.0, "in your country"),
             (-1.0, "you may not be eligible")]
    out = recommend._reasons(parts)
    assert out == ["matches your skill: rust", "online, like most you track", "you may not be eligible"]
    assert recommend._reasons([(1.0, "a"), (-1.0, "w1"), (-0.9, "w2"), (-0.8, "w3")]) == ["a", "w1", "w2"]
    assert recommend._reasons([(2.0, "a"), (1.0, "b"), (0.9, "c")]) == ["a", "b", "c"]


def test_dates_without_a_zone_are_read_in_the_machines_zone_by_name_not_by_todays_offset(monkeypatch):
    from types import SimpleNamespace

    from logr import cli
    monkeypatch.setenv("TZ", "America/New_York")
    assert cli._zone_for_dates(SimpleNamespace(tz=None, tz_name=None)) == "America/New_York"
    monkeypatch.setenv("TZ", "Not/AZone")
    monkeypatch.setattr(cli.os.path, "realpath", lambda p: p)  # /etc/localtime is no link to a zone file
    assert cli._zone_for_dates(SimpleNamespace(tz=None, tz_name=None)).startswith("UTC")
    assert cli._zone_for_dates(SimpleNamespace(tz=object(), tz_name="Asia/Kolkata")) == "Asia/Kolkata"
