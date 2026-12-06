"""GET /api/site: who runs this server and what it does with data, read at run
time by the dashboard's privacy, terms and contact pages (a static export
can't read the server's environment when it is built)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from logr import accounts, emailconfirm, limits, notify, retention
from logr.api import create_app
from logr.auth import AuthConfig, OAuthProvider
from logr.notify import NotifierConfig

SITE_ENV = ("LOGR_OPERATOR_NAME", "LOGR_CONTACT_EMAIL", "LOGR_GRIEVANCE_NAME", "LOGR_GRIEVANCE_EMAIL",
            "LOGR_SOURCES")


@pytest.fixture
def env(monkeypatch):
    for k in SITE_ENV:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def site(tmp_path, auth: AuthConfig | None = None, notifier: NotifierConfig | None = None) -> dict:
    app = create_app(tmp_path / "s.db", auth=auth or AuthConfig(mode="local"),
                     notifier=notifier or NotifierConfig())
    r = TestClient(app).get("/api/site")
    assert r.status_code == 200
    return r.json()


def test_operator_details_come_from_the_environment(tmp_path, env):
    env.setenv("LOGR_OPERATOR_NAME", "  Asha Rao ")
    env.setenv("LOGR_CONTACT_EMAIL", "privacy@logr.example")
    assert site(tmp_path)["operator"] == {
        "name": "Asha Rao", "contact_email": "privacy@logr.example",
        # the grievance contact (India's DPDP Act) defaults to the operator
        "grievance_name": "Asha Rao", "grievance_email": "privacy@logr.example"}
    env.setenv("LOGR_GRIEVANCE_NAME", "Ravi Kumar")
    env.setenv("LOGR_GRIEVANCE_EMAIL", "grievance@logr.example")
    op = site(tmp_path)["operator"]
    assert (op["grievance_name"], op["grievance_email"]) == ("Ravi Kumar", "grievance@logr.example")


def test_unset_details_are_null_so_the_pages_can_say_so(tmp_path, env):
    assert site(tmp_path)["operator"] == {"name": None, "contact_email": None,
                                          "grievance_name": None, "grievance_email": None}


@pytest.mark.parametrize("var", ["LOGR_CONTACT_EMAIL", "LOGR_GRIEVANCE_EMAIL"])
def test_a_malformed_address_stops_the_server(tmp_path, env, var):
    env.setenv(var, "not an address")
    with pytest.raises(ValueError, match=var):
        create_app(tmp_path / "s.db", auth=AuthConfig(mode="local"))


def test_logr_serve_names_the_bad_setting_instead_of_a_traceback(tmp_path, env, capsys):
    from logr import api, cli

    started = []
    env.setattr(api, "run", lambda *a, **k: started.append(a))
    env.setenv("LOGR_CONTACT_EMAIL", "privacy at logr")
    assert cli.main(["--db", str(tmp_path / "s.db"), "serve", "--static", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "LOGR_CONTACT_EMAIL" in err and "Traceback" not in err and started == []


def test_enabled_sources_and_sign_in_providers(tmp_path, env):
    env.setenv("LOGR_SOURCES", "luma, unstop")
    gh = OAuthProvider(name="github", client_id="i", client_secret="s", authorize_url="a", token_url="t",
                       userinfo_url="u", scope="read:user")
    body = site(tmp_path, auth=AuthConfig(mode="oauth", session_secret="x" * 32, providers={"github": gh}))
    assert body["sources"] == ["unstop", "luma"]  # in Logr's order
    assert body["sign_in"] == ["github"]
    assert site(tmp_path)["sign_in"] == []  # local mode: nobody signs in


def test_reminder_channels_the_server_can_deliver(tmp_path, env):
    assert site(tmp_path)["channels"] == {"email": False, "telegram": False, "discord": True}
    cfg = NotifierConfig(smtp_host="smtp.example", smtp_from="logr@example.org", telegram_bot_token="1:x")
    assert site(tmp_path, notifier=cfg)["channels"] == {"email": True, "telegram": True, "discord": True}


def test_retention_periods_are_the_ones_the_code_uses(tmp_path, env):
    assert site(tmp_path)["retention"] == {
        "session_idle_days": accounts.IDLE.days, "session_max_days": accounts.LIFETIME.days,
        "sent_log_days": retention.SENT_DAYS, "detail_cache_days": retention.ENRICH_DAYS,
        "delisted_listing_days": retention.LISTING_DAYS,
        "email_link_hours": int(emailconfirm.LINK_TTL.total_seconds() // 3600),
        "retry_days": notify.RETRY_FOR.days, "invite_days": accounts.INVITE_DAYS,
        "trash_days": retention.TRASH_DAYS,  # Phase 9.4: untracked hackathons
        # Phase 10: drafts, forwarded emails' ids, the extraction cache, usage records, revoked tokens
        "draft_days": limits.INGEST_DRAFT_DAYS, "ingest_message_days": limits.INGEST_MESSAGE_DAYS,
        "llm_cache_days": limits.LLM_CACHE_DAYS, "llm_usage_user_days": limits.LLM_USAGE_USER_DAYS,
        "llm_usage_days": limits.LLM_USAGE_DAYS, "api_token_gone_days": limits.API_TOKEN_GONE_DAYS,
    }
    env.setattr(limits, "LLM_CACHE_DAYS", 3)
    assert site(tmp_path)["retention"]["llm_cache_days"] == 3
    # read from the code at request time, not copied into the page
    env.setattr(accounts, "IDLE", timedelta(days=30))
    env.setattr(retention, "SENT_DAYS", 60)
    env.setattr(retention, "TRASH_DAYS", 7)
    r = site(tmp_path)["retention"]
    assert (r["session_idle_days"], r["sent_log_days"], r["trash_days"]) == (30, 60, 7)
