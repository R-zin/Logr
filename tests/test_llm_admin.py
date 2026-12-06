"""Phase 10.1 (a): what the operator and the users see of the AI provider:
``GET /api/admin/llm``, ``logr llm status`` / ``logr llm test``, and the
provider named on ``GET /api/site`` for the privacy page. Never the key."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from test_llm import KEY, RESPONSES

from logr import accounts, cli, llm, llmextract
from logr.api import create_app
from logr.auth import AuthConfig
from logr.llmconfig import load
from logr.store import Store

LLM_VARS = ("LOGR_LLM_PROVIDER", "LOGR_LLM_BASE_URL", "LOGR_LLM_API_KEY", "LOGR_LLM_MODEL", "LOGR_LLM_FALLBACK_MODEL",
            "LOGR_LLM_JSON_MODE", "LOGR_LLM_EXTRA_BODY", "LOGR_LLM_PRICE_IN_PER_M", "LOGR_LLM_PRICE_OUT_PER_M",
            "LOGR_LLM_BUDGET_USD", "LOGR_LLM_USER_DAILY", "LOGR_LLM_MAX_INPUT_TOKENS", "LOGR_LLM_MAX_OUTPUT_TOKENS")
NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)


@pytest.fixture
def env(monkeypatch):
    for var in LLM_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(accounts, "utcnow", lambda: NOW)
    return monkeypatch


def openrouter_env(env, **more):
    for k, v in {"LOGR_LLM_PROVIDER": "openrouter", "LOGR_LLM_API_KEY": KEY,
                 "LOGR_LLM_MODEL": "meta-llama/llama-3.3-70b-instruct", "LOGR_LLM_BUDGET_USD": "5", **more}.items():
        env.setenv(k, v)


def record(db, at, cost, *, model="meta-llama/llama-3.3-70b-instruct", cached=0, outcome="ok", mode="json_schema"):
    with db:
        db.execute("INSERT INTO llm_usage (user_id, at, purpose, base_url, model, json_mode, input_tokens,"
                   " output_tokens, cost_usd, cached, outcome) VALUES ('github:1',?,?,?,?,?,?,?,?,?,?)",
                   (accounts.iso(at), "ingest", "https://openrouter.ai/api/v1", model, None if cached else mode,
                    0 if cached or outcome == "paused" else 4000, 0 if cached or outcome == "paused" else 600,
                    cost, cached, outcome))


def client(tmp_path):
    return TestClient(create_app(tmp_path / "a.db", auth=AuthConfig(mode="local")))


def test_admin_llm_when_extraction_is_off(tmp_path, env):
    r = client(tmp_path).get("/api/admin/llm")
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is False and body["settings"] is None and body["days"] == []
    assert body["month"]["spent_usd"] == 0 and body["month"]["paused"] is False


def test_admin_llm_shows_settings_costs_usage_and_formats_never_the_key(tmp_path, env):
    openrouter_env(env, LOGR_LLM_FALLBACK_MODEL="mistralai/mistral-small")
    store = Store(tmp_path / "a.db")
    record(store.db, NOW - timedelta(hours=1), 0.25)
    record(store.db, NOW - timedelta(hours=2), 0.0, cached=1)
    record(store.db, NOW - timedelta(hours=3), 0.0, outcome="paused")  # a note, not a request
    record(store.db, NOW - timedelta(days=1), 0.5, outcome="invalid")
    record(store.db, NOW - timedelta(days=1), 0.75, model="mistralai/mistral-small")
    record(store.db, NOW - timedelta(days=8), 3.0)  # last month: not in this month's cost
    llm.record_format(store.db, "https://openrouter.ai/api/v1", "meta-llama/llama-3.3-70b-instruct",
                      "json_schema", NOW)
    store.close()
    r = client(tmp_path).get("/api/admin/llm")
    assert r.status_code == 200 and KEY not in r.text
    body = r.json()
    st = body["settings"]
    assert (st["provider"], st["host"], st["model"], st["fallback_model"], st["api_key"]) == (
        "openrouter", "openrouter.ai", "meta-llama/llama-3.3-70b-instruct", "mistralai/mistral-small", "set")
    assert body["month"] == {"start": "2026-12-01T00:00:00Z", "spent_usd": 1.5, "budget_usd": 5.0,
                             "paused": False, "stopped_this_month": True}  # stopped once, budget raised since
    assert body["days"][0] == {"day": "2026-12-06", "requests": 2, "cached": 1, "failed": 0,
                               "input_tokens": 4000, "output_tokens": 600, "cost_usd": 0.25}
    assert (body["days"][1]["day"], body["days"][1]["failed"], body["days"][1]["cost_usd"]) == ("2026-12-05", 1, 1.25)
    assert body["models"] == [  # this month, dearest first (a tie by name); cache hits aren't requests
        {"model": "meta-llama/llama-3.3-70b-instruct", "requests": 2, "cost_usd": 0.75},
        {"model": "mistralai/mistral-small", "requests": 1, "cost_usd": 0.75}]
    assert [(f["model"], f["json_mode"]) for f in body["formats"]] == [
        ("meta-llama/llama-3.3-70b-instruct", "json_schema")]


def test_admin_llm_says_paused_once_the_budget_is_spent(tmp_path, env):
    openrouter_env(env, LOGR_LLM_BUDGET_USD="1")
    store = Store(tmp_path / "a.db")
    record(store.db, NOW - timedelta(hours=1), 1.0)
    store.close()
    assert client(tmp_path).get("/api/admin/llm").json()["month"]["paused"] is True


def test_admin_llm_is_for_admins_only(tmp_path, env):
    app = create_app(tmp_path / "o.db", auth=AuthConfig(mode="oauth", session_secret="s" * 40,
                                                         providers={}, admins=frozenset({"github:42"})))
    assert TestClient(app).get("/api/admin/llm").status_code == 401


# --- the privacy page names the provider -----------------------------------------------------------------


@pytest.mark.parametrize(("settings", "expected"), [
    ({}, None),
    ({"LOGR_LLM_PROVIDER": "openrouter", "LOGR_LLM_API_KEY": KEY, "LOGR_LLM_MODEL": "m"},
     {"preset": "openrouter", "host": "openrouter.ai"}),
    ({"LOGR_LLM_PROVIDER": "nim", "LOGR_LLM_API_KEY": "nvapi-x", "LOGR_LLM_MODEL": "m",
      "LOGR_LLM_PRICE_IN_PER_M": "0", "LOGR_LLM_PRICE_OUT_PER_M": "0"},
     {"preset": "nim", "host": "integrate.api.nvidia.com"}),
    ({"LOGR_LLM_BASE_URL": "http://10.0.0.7:8000/v1", "LOGR_LLM_MODEL": "m",
      "LOGR_LLM_PRICE_IN_PER_M": "0", "LOGR_LLM_PRICE_OUT_PER_M": "0"},
     {"preset": "custom", "host": None}),  # a private address isn't published
    ({"LOGR_LLM_BASE_URL": "http://vllm:8000/v1", "LOGR_LLM_MODEL": "m",
      "LOGR_LLM_PRICE_IN_PER_M": "0", "LOGR_LLM_PRICE_OUT_PER_M": "0"},
     {"preset": "custom", "host": None}),  # nor a container's name
    ({"LOGR_LLM_BASE_URL": "https://llm.example.org/v1", "LOGR_LLM_MODEL": "secret-model-name",
      "LOGR_LLM_API_KEY": KEY, "LOGR_LLM_PRICE_IN_PER_M": "1", "LOGR_LLM_PRICE_OUT_PER_M": "1"},
     {"preset": "custom", "host": "llm.example.org"}),
])
def test_site_names_the_provider_host_never_the_model_or_key(tmp_path, env, settings, expected):
    for k, v in settings.items():
        env.setenv(k, v)
    r = client(tmp_path).get("/api/site")
    assert r.json()["extraction_provider"] == expected
    assert r.json()["extraction"] is (expected is not None)
    assert KEY not in r.text and "secret-model-name" not in r.text and "10.0.0.7" not in r.text


# --- the CLI ------------------------------------------------------------------------------------------------


def test_logr_llm_status(tmp_path, env, capsys):
    db_path = tmp_path / "c.db"
    assert cli.main(["--db", str(db_path), "llm", "status"]) == 0
    assert "is off" in capsys.readouterr().out
    openrouter_env(env)
    store = Store(db_path)
    record(store.db, NOW - timedelta(hours=1), 0.25)
    store.close()
    assert cli.main(["--db", str(db_path), "llm", "status"]) == 0
    out = capsys.readouterr().out
    assert "openrouter at https://openrouter.ai/api/v1" in out and "API key set" in out
    assert "This month 0.2500 of 5.00 USD" in out and "2026-12-06" in out and KEY not in out
    assert cli.main(["--db", str(db_path), "llm", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["month"]["spent_usd"] == 0.25


def test_logr_llm_test_sends_one_canned_extraction(tmp_path, env, capsys):
    db_path = tmp_path / "c.db"
    assert cli.main(["--db", str(db_path), "llm", "test"]) == 2  # off
    capsys.readouterr()
    openrouter_env(env)
    sent: list[httpx.Request] = []
    answer = {"is_hackathon": True, "reason": "a hackathon",
              "title": {"value": "Quillon Hack 2027", "confidence": "high", "evidence": "Quillon Hack 2027"},
              "registration_closes": {"local": "2027-03-14 18:00", "date_only": False, "tz": "UTC",
                                      "tz_source": "stated", "evidence": "Register by 14 March 2027, 18:00 UTC",
                                      "confidence": "high"}}
    reply = json.loads(json.dumps(RESPONSES["openrouter_json_schema"]["body"]))
    reply["choices"][0]["message"]["content"] = json.dumps(answer)

    def handle(request):
        sent.append(request)
        return httpx.Response(200, json=reply)

    env.setattr(llm, "_transport", lambda: httpx.MockTransport(handle))
    for _ in range(2):  # never from the cache: each test reaches the provider
        assert cli.main(["--db", str(db_path), "llm", "test"]) == 0
    out = capsys.readouterr().out
    assert "OK in" in out and "format json_schema" in out and "4127 + 612 tokens" in out
    assert "title: Quillon Hack 2027" in out and "registration closes: 2027-03-14T18:00:00+00:00" in out
    assert len(sent) == 2 and llmextract.TEST_TEXT in json.loads(sent[0].content)["messages"][1]["content"]
    store = Store(db_path)
    assert tuple(store.db.execute("SELECT COUNT(*), SUM(cost_usd) FROM llm_usage WHERE purpose='test'"
                                  " AND user_id IS NULL").fetchone()) == (2, pytest.approx(0.00104))  # in the budget
    assert store.db.execute("SELECT COUNT(*) FROM llm_cache").fetchone()[0] == 0
    store.close()
    env.setattr(llm, "_transport", lambda: httpx.MockTransport(lambda r: httpx.Response(
        401, json=RESPONSES["error_401_echoes_key"]["body"])))
    assert cli.main(["--db", str(db_path), "llm", "test"]) == 1
    captured = capsys.readouterr()
    assert "couldn't reach" in captured.err and KEY not in captured.out + captured.err


def test_load_is_the_same_config_the_cli_reads(env):
    openrouter_env(env)
    assert load() is not None
