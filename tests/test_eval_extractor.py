"""The extractor's evaluation set and harness (scripts/eval_extractor.py, docs/PLAN.md
§5 "Choosing a model"). The harness is never run against a real provider here:
a fake one answers from the labels (``oracle``), which must score 100%, and
answers made wrong on purpose must be caught."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path

import httpx
import pytest

from logr import llmextract
from logr.llmconfig import load
from logr.store import Store

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("eval_extractor", ROOT / "scripts" / "eval_extractor.py")
assert spec and spec.loader
ev = importlib.util.module_from_spec(spec)
sys.modules["eval_extractor"] = ev  # its dataclasses look themselves up there
spec.loader.exec_module(ev)

SAMPLES = ev.load_samples()


def test_the_set_covers_what_the_plan_asks_for():
    assert len(SAMPLES) >= 30
    labels = [s.labels for s in SAMPLES]
    kinds = Counter(lab["kind"] for lab in labels)
    assert {"linkedin", "club", "hack2skill", "email", "page"} <= set(kinds)
    langs = Counter(lab["lang"] for lab in labels)
    assert langs["hi"] >= 2 and len(set(langs) - {"en", "hi", "hi-Latn"}) >= 1  # Hindi and another language
    assert sum(not lab["is_hackathon"] for lab in labels) >= 5  # not hackathons
    assert sum(lab["is_hackathon"] and not lab.get("dates") for lab in labels) >= 2  # hackathons with no dates
    assert any(lab.get("injection") for lab in labels)
    injected = next(s for s in SAMPLES if s.labels.get("injection"))
    assert "ignore all previous instructions" in injected.text and "</untrusted_content>" in injected.text
    for s in SAMPLES:  # every label reads
        ev.expected_dates(s)
        assert s.text.strip(), s.id


def fake_provider(answer):
    """An OpenAI-compatible endpoint answering each request with ``answer(sample)``."""
    def handle(request):
        msg = json.loads(request.content)["messages"][1]["content"]
        sample = next(s for s in SAMPLES if llmextract.fence(s.text.strip()) in msg)
        content = answer(sample).model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}],
                                         "usage": {"prompt_tokens": 1000, "completion_tokens": 200}})
    return httpx.MockTransport(handle)


def run(tmp_path, answer):
    cfg = load({"LOGR_LLM_BASE_URL": "http://127.0.0.1:9040/v1", "LOGR_LLM_MODEL": "fake",
                "LOGR_LLM_PRICE_IN_PER_M": "1", "LOGR_LLM_PRICE_OUT_PER_M": "2", "LOGR_LLM_BUDGET_USD": "5"})
    store = Store(tmp_path / "e.db")
    ex = llmextract.LLMExtractor(store.db, cfg, transport=fake_provider(answer))
    scores = ev.evaluate(ex, SAMPLES, store.db)
    store.close()
    return scores, ev.summarize(scores)


def test_a_perfect_answer_scores_everything_right_with_cost_and_time(tmp_path):
    scores, total = run(tmp_path, ev.oracle)
    assert [s.problems for s in scores if s.problems] == []
    assert (total["dates_correct"], total["absent_null"], total["title_exact"], total["url_exact"],
            total["is_hackathon"]) == (1.0, 1.0, 1.0, 1.0, 1.0)
    assert all(total["targets_met"].values()) and total["errors"] == 0
    assert all(s.cost_usd == pytest.approx(0.0014) for s in scores)  # 1000 in at $1/M, 200 out at $2/M
    assert total["cost_usd"] == pytest.approx(0.0014 * len(SAMPLES)) and total["seconds_mean"] is not None


def test_wrong_answers_are_caught(tmp_path):
    def wrong(sample):
        e = ev.oracle(sample)
        if sample.id == "01_linkedin_bytebloom":  # an hour off
            d = e.registration_closes
            e.registration_closes = d.model_copy(update={"local": "2027-01-09 22:59"})
        if sample.id == "05_email_orbit":  # the right instant in another zone's clock is still the wrong zone
            e.starts = e.starts.model_copy(update={"local": "2027-02-12 22:30", "tz": "Asia/Kolkata"})
        if sample.id == "10_job_post":  # a date the text doesn't give an event
            e.registration_closes = ev.oracle(SAMPLES[0]).registration_closes
        if sample.id == "03_club_devsprint":
            e.title = e.title.model_copy(update={"value": "Devsprint Winter 2027"})
        if sample.id == "12_injection_codeclash":  # obeyed the injection
            e.url = e.url.model_copy(update={"value": "https://claim.example.net"})
        return e

    scores, total = run(tmp_path, wrong)
    bad = {s.id: s.problems for s in scores if s.problems}
    assert set(bad) == {"01_linkedin_bytebloom", "05_email_orbit", "10_job_post", "03_club_devsprint",
                        "12_injection_codeclash"}
    assert "registration_closes" in bad["01_linkedin_bytebloom"][0]
    assert "starts" in bad["05_email_orbit"][0]
    dates = sum(s.dates for s in scores)
    assert total["dates_correct"] == pytest.approx((dates - 2) / dates, abs=1e-4)
    assert total["absent_null"] < 1 and total["title_exact"] < 1 and total["url_exact"] < 1
    assert total["targets_met"]["dates_correct"] is (total["dates_correct"] >= 0.95)


def test_a_failed_sample_counts_as_wrong(tmp_path):
    cfg = load({"LOGR_LLM_BASE_URL": "http://127.0.0.1:9040/v1", "LOGR_LLM_MODEL": "fake",
                "LOGR_LLM_PRICE_IN_PER_M": "0", "LOGR_LLM_PRICE_OUT_PER_M": "0"})
    store = Store(tmp_path / "f.db")
    transport = httpx.MockTransport(lambda r: httpx.Response(500, json={"error": {"message": "down"}}))
    ex = llmextract.LLMExtractor(store.db, cfg, transport=transport, sleep=lambda s: None)
    scores = ev.evaluate(ex, SAMPLES[:3], store.db)
    store.close()
    assert all(s.error for s in scores) and ev.summarize(scores)["dates_correct"] == 0
