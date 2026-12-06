"""Phase 10 security review (p10sec): each test fails on df7e460 because of the bug it names."""
from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_llm import KEY, TEXT, Provider, confirmed, extractor, openrouter, run

from logr import extract, llmextract, pagetext
from logr.extract import ExtractorError
from logr.store import Store

SRC = str(Path(__file__).resolve().parents[1] / "src")


@pytest.fixture
def db(tmp_path):
    store = Store(tmp_path / "s.db")
    yield store.db
    store.close()


def test_html_parser_is_not_quadratic_in_unclosed_tags():
    """open-tag stack scanned on every stray end tag: a 2 MB page is hours of CPU in a request thread."""
    html = "<a>" * 8000 + "</b>" * 8000  # only 56 KB
    t = time.monotonic()
    pagetext.html_to_text(html)
    assert time.monotonic() - t < 0.5


def test_robots_pattern_with_many_wildcards_cannot_hang_the_process():
    """a site's robots.txt with `*a*a*a*a*b` against a 300-char path: a catastrophic regex that holds the GIL."""
    # -I ignores PYTHONPATH (and would import another checkout's logr): put this tree's src first by hand
    code = (f"import sys; sys.path.insert(0, {SRC!r}); from logr import ingest_policy as p;"
            "p.allowed_by_robots('User-agent: *\\nDisallow: /' + '*a'*4 + '*b\\n', '/' + 'a'*300)")
    try:
        subprocess.run([sys.executable, "-I", "-c", code], env={"PYTHONPATH": SRC}, timeout=5, check=True)
    except subprocess.TimeoutExpired:
        pytest.fail("allowed_by_robots still running after 5 s")


def test_deeply_nested_json_ld_in_a_page_is_not_a_500():
    html = '<script type="application/ld+json">' + "[" * 200_000 + "</script><p>hi</p>"
    pagetext.html_to_text(html)  # RecursionError escapes (only ValueError is caught)


def test_a_model_answer_nested_too_deep_is_an_extractor_error_not_a_crash(db):
    confirmed(db, "github:7")
    body = {"choices": [{"message": {"content": "[" * 300_000}}]}
    p = Provider({"status": 200, "body": body}, {"status": 200, "body": body})
    with pytest.raises(ExtractorError):
        run(extractor(db, openrouter(), p), user_id="github:7")


def test_daily_cap_cannot_be_beaten_by_concurrent_requests(tmp_path, monkeypatch):
    path = tmp_path / "race.db"
    s = Store(path)
    confirmed(s.db, "github:7")
    s.close()
    barrier = threading.Barrier(2)
    real = llmextract.used_today

    def slow(*a, **k):
        n = real(*a, **k)
        try:
            barrier.wait(5)
        except threading.BrokenBarrierError:
            pass
        return n

    monkeypatch.setattr(llmextract, "used_today", slow)
    p = Provider("openrouter_json_schema", "openrouter_json_schema")
    results: list[str] = []

    def go(text):
        st = Store(path)
        try:
            run(extractor(st.db, openrouter(LOGR_LLM_USER_DAILY="1"), p), text, user_id="github:7")
            results.append("ok")
        except extract.ExtractorUnavailable:
            results.append("cap")
        finally:
            st.close()

    ts = [threading.Thread(target=go, args=(TEXT + str(i),)) for i in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert results.count("ok") == 1, results  # the daily number is 1


def test_a_one_character_quote_counts_as_evidence():
    """quote_found demands 8 chars per part only when a quote has several parts: "2" verifies anything."""
    assert not extract.quote_found("2", extract.normalize("Deadline 25 Sep"))


def test_a_key_in_a_provider_error_is_never_logged_even_cut_in_half(db, caplog):
    confirmed(db, "github:7")
    p = Provider({"status": 401, "body": {"error": {"message": "x" * 290 + KEY}}})
    caplog.set_level(logging.WARNING)
    with pytest.raises(ExtractorError):
        run(extractor(db, openrouter(), p), user_id="github:7")
    assert KEY[:8] not in caplog.text
