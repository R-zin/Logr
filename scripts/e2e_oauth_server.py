"""TEST HARNESS, never for real use: `logr serve` in OAuth mode with a fake
GitHub, for the browser test web/scripts/e2e-oauth.mjs. Listens on 127.0.0.1 only.

    python scripts/e2e_oauth_server.py DB STATIC_DIR PORT

The fake authorize page approves at once as the user named by the browser's
`fake_who` cookie ("admin", an admin, or "ada"); the token and profile calls
are answered in-process. Email goes to an in-memory outbox that
/api/fake-smtp/last shows. Nothing leaves the machine."""
import os
import sys
from urllib.parse import parse_qs

import httpx
import uvicorn
from fastapi import Request
from fastapi.responses import RedirectResponse

from logr import auth, notify
from logr.api import create_app, ratelimit
from logr.auth import AuthConfig

USERS = {"admin": {"id": 42, "login": "admin", "name": "Admin"}, "ada": {"id": 7, "login": "ada", "name": "Ada"}}


def handler(req: httpx.Request) -> httpx.Response:
    if str(req.url) == "https://github.com/login/oauth/access_token":
        return httpx.Response(200, json={"access_token": parse_qs(req.content.decode())["code"][0]})
    if str(req.url) == "https://api.github.com/user":
        return httpx.Response(200, json=USERS[req.headers["Authorization"].split()[1]])
    return httpx.Response(404)


auth._http_client = lambda: httpx.Client(transport=httpx.MockTransport(handler))
OUTBOX: list = []


class FakeSMTP:
    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, **kw):
        pass

    def login(self, *a):
        pass

    def send_message(self, em):
        OUTBOX.append(em)


notify.smtplib.SMTP = FakeSMTP  # type: ignore[misc]
db, static, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
# The browser test signs in about 20 times from one address; the real limit (30 per 10 minutes, so 15 sign-ins) is
# checked by its own tests, and would stop this script a few steps from the end.
ratelimit.AUTH = ratelimit.Limit("auth", 200, 600)
os.environ.setdefault("LOGR_WORKSPACES", "on")  # Phase 9.2: the two-user workspace steps
cfg = AuthConfig.from_env({"LOGR_AUTH": "oauth", "LOGR_SESSION_SECRET": "x" * 40, "LOGR_GITHUB_CLIENT_ID": "id",
                           "LOGR_GITHUB_CLIENT_SECRET": "s", "LOGR_ADMINS": "github:42",
                           "LOGR_BASE_URL": f"http://127.0.0.1:{port}"})
# GitHub's authorize page, played locally: approves at once as the user named by
# the test's "fake_who" cookie. Nothing leaves the machine.
cfg.providers["github"].authorize_url = f"http://127.0.0.1:{port}/api/fake-github/authorize"
app = create_app(db, auth=cfg, static_dir=static, notifier=notify.NotifierConfig(
    smtp_host="smtp.invalid", smtp_port=587, smtp_starttls=True, smtp_from="logr@example.com",
    base_url=f"http://127.0.0.1:{port}"))


@app.get("/api/fake-github/authorize")
def fake_authorize(request: Request, redirect_uri: str, state: str):
    who = request.cookies.get("fake_who", "admin")
    return RedirectResponse(f"{redirect_uri}?code={who}&state={state}", status_code=302)


@app.get("/api/fake-smtp/last")
def fake_smtp_last():
    em = OUTBOX[-1] if OUTBOX else None
    if em is None:
        return {"count": 0}
    body = em.get_body(("plain",))  # Phase 9.3: emails are text + HTML
    return {"count": len(OUTBOX), "to": em["To"], "subject": em["Subject"], "body": body.get_content() if body else ""}


# --- Phase 9.3 (agent p9a): the token an email's unsubscribe link would carry ---
@app.get("/api/fake-unsubscribe/token")
def fake_unsubscribe_token(user: str, kind: str):
    from logr import unsubscribe

    return {"token": unsubscribe.make(cfg.session_secret or "", user, kind)}


# --- Phase 10.1 (agent p10b): a fake extractor, so "From text or a link" shows and answers offline ---
def _install_fake_extractor() -> None:
    from datetime import UTC, datetime, timedelta

    from logr import extract, llmconfig

    closes = (datetime.now(UTC) + timedelta(days=20)).date()
    canned = extract.Extraction.model_validate({
        "is_hackathon": True, "reason": "a hackathon with a deadline",
        "title": {"value": "Pasted Hack", "confidence": "high", "evidence": "Pasted Hack 2027"},
        "url": {"value": "https://pasted.example.org/", "confidence": "medium",
                "evidence": "https://pasted.example.org/"},
        "prize": {"value": "$1,000", "confidence": "low", "evidence": "a thousand dollars in prizes"},
        "registration_closes": {"local": f"{closes} 18:00", "tz": "Asia/Kolkata", "tz_source": "stated",
                                "evidence": f"Register by {closes} 18:00 IST", "confidence": "high"},
    })
    fake = extract.FakeExtractor({"Pasted Hack": canned})
    extract.get_extractor = lambda db, config=None: fake  # the test harness only
    app.state.llm = llmconfig.LLMConfig(provider="custom", base_url="http://127.0.0.1:9/v1", model="fake")


_install_fake_extractor()
# --- end of Phase 10.1 (p10b) ---

uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
