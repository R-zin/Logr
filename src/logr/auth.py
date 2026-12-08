"""Authentication for the web API: local single-user mode, or GitHub/Google OAuth.

CONTRACT (Phase 4). Signatures and semantics here are fixed; ``logr/api/`` is
written against them. Behaviour of the HTTP endpoints is specified in
docs/API.md ("Auth" section).

The FastAPI app stores an ``AuthConfig`` on ``app.state.auth`` and the SQLite
path on ``app.state.db_path``; the dependencies below read them from
``request.app.state``.
"""

from __future__ import annotations

import hmac
import os
import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, cast
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel

from logr import accounts, apitokens, migrations

SESSION_COOKIE = "logr_session"
STATE_COOKIE = "logr_oauth_state"
# The cookie lives as long as a session can (accounts.LIFETIME); the server ends
# it sooner after accounts.IDLE unused, at logout, or when the user is disabled.
SESSION_MAX_AGE = int(accounts.LIFETIME.total_seconds())
SignupPolicy = Literal["invite", "allowlist", "open", "closed"]
SIGNUP_POLICIES: tuple[SignupPolicy, ...] = ("invite", "allowlist", "open", "closed")
CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "logr"


class User(BaseModel):
    id: str  # "local", "github:<id>", "google:<sub>"
    provider: Literal["local", "github", "google"]
    login: str
    name: str
    avatar_url: str | None = None


LOCAL_USER = User(id="local", provider="local", login="local", name="Local user")

STATE_MAX_AGE = 10 * 60
_STATE_SALT = "logr-oauth-state"
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_HTTP_TIMEOUT = 10.0
_MISSING = object()

# (name, authorize_url, token_url, userinfo_url, scope)
_PROVIDER_ENDPOINTS: tuple[tuple[Any, str, str, str, str], ...] = (
    ("github", "https://github.com/login/oauth/authorize",
     "https://github.com/login/oauth/access_token", "https://api.github.com/user", "read:user"),
    ("google", "https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token",
     "https://openidconnect.googleapis.com/v1/userinfo", "openid email profile"),
)



LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def check_public_base_url(url: str) -> None:
    """A server where people sign in must know its own https address. Without ``LOGR_BASE_URL`` the default
    (``http://127.0.0.1:8000``) silently turned off the ``Secure`` flag on session cookies and pointed OAuth
    callbacks at the loopback address; the server started, and the fault showed up only as broken logins or
    cookies that could cross plain HTTP. ``http://`` is accepted for a loopback host only, so OAuth can still
    be tried on one's own machine. ValueError otherwise."""
    if not url:
        raise ValueError("LOGR_AUTH=oauth needs LOGR_BASE_URL, the public address people use, such as "
                         "https://logr.example.org (it sets the OAuth callback and the Secure flag of cookies)")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host or parts.scheme not in ("http", "https"):
        raise ValueError(f"LOGR_BASE_URL must be an address such as https://logr.example.org, not {url!r}")
    if parts.scheme != "https" and host not in LOOPBACK_HOSTS:
        raise ValueError("LOGR_BASE_URL must start with https:// when people sign in: session cookies are marked "
                         "Secure only for https (http:// is accepted for localhost, to try sign-in on one's machine)")


@dataclass
class OAuthProvider:
    name: Literal["github", "google"]
    client_id: str
    client_secret: str
    authorize_url: str
    token_url: str
    userinfo_url: str
    scope: str


@dataclass
class AuthConfig:
    mode: Literal["local", "oauth"] = "local"
    session_secret: str | None = None
    base_url: str = "http://127.0.0.1:8000"
    providers: dict[str, OAuthProvider] = field(default_factory=dict)
    admins: frozenset[str] = frozenset()
    # Who may create an account (admins always can; existing users always sign in):
    # invite = with an admin's invite code; allowlist = ids, verified Google
    # emails or "@domain"s in signup_allow; open = anyone; closed = nobody new.
    signup: SignupPolicy = "invite"
    signup_allow: frozenset[str] = frozenset()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AuthConfig:
        """Read LOGR_AUTH, LOGR_SESSION_SECRET, LOGR_BASE_URL, LOGR_ADMINS,
        LOGR_SIGNUP, LOGR_SIGNUP_ALLOW and the LOGR_{GITHUB,GOOGLE}_CLIENT_{ID,SECRET}
        variables (``env`` defaults to ``os.environ``). A provider is configured
        only if both its id and secret are set. Raises ValueError for: unknown
        LOGR_AUTH or LOGR_SIGNUP; oauth mode without LOGR_SESSION_SECRET (or
        shorter than 32 chars); oauth mode with no provider configured;
        LOGR_SIGNUP=allowlist with an empty LOGR_SIGNUP_ALLOW."""
        if env is None:
            env = os.environ

        def get(key: str) -> str:
            return (env.get(key) or "").strip()

        mode = get("LOGR_AUTH").lower() or "local"
        if mode not in ("local", "oauth"):
            raise ValueError(f"LOGR_AUTH must be 'local' or 'oauth', not {mode!r}")
        base_url = (get("LOGR_BASE_URL") or cls.base_url).rstrip("/")
        secret = get("LOGR_SESSION_SECRET") or None
        admins = frozenset(a.strip() for a in get("LOGR_ADMINS").split(",") if a.strip())
        if mode == "local":
            # No login in local mode, so no providers are offered.
            return cls(mode="local", session_secret=secret, base_url=base_url, admins=admins)

        if not secret or len(secret) < 32:
            raise ValueError("LOGR_AUTH=oauth needs LOGR_SESSION_SECRET of at least 32 characters")
        signup = get("LOGR_SIGNUP").lower() or "invite"
        if signup not in SIGNUP_POLICIES:
            raise ValueError(f"LOGR_SIGNUP must be one of {', '.join(SIGNUP_POLICIES)}, not {signup!r}")
        allow = frozenset(a.strip().lower() for a in get("LOGR_SIGNUP_ALLOW").split(",") if a.strip())
        if signup == "allowlist" and not allow:
            raise ValueError("LOGR_SIGNUP=allowlist needs LOGR_SIGNUP_ALLOW (ids, emails or @domains)")
        providers: dict[str, OAuthProvider] = {}
        for name, authorize, token, userinfo, scope in _PROVIDER_ENDPOINTS:
            cid = get(f"LOGR_{name.upper()}_CLIENT_ID")
            csecret = get(f"LOGR_{name.upper()}_CLIENT_SECRET")
            if cid and csecret:
                providers[name] = OAuthProvider(
                    name=name, client_id=cid, client_secret=csecret, authorize_url=authorize,
                    token_url=token, userinfo_url=userinfo, scope=scope,
                )
        if not providers:
            raise ValueError(
                "LOGR_AUTH=oauth needs at least one provider: set LOGR_GITHUB_CLIENT_ID/SECRET "
                "and/or LOGR_GOOGLE_CLIENT_ID/SECRET"
            )
        return cls(mode="oauth", session_secret=secret, base_url=base_url,
                   providers=providers, admins=admins, signup=cast(SignupPolicy, signup), signup_allow=allow)

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")


def ensure_users_table(db_path: str) -> None:
    """Bring the database to the current schema (``logr.migrations``), which
    includes ``users``: id PK, provider, login, name, avatar_url, created_at,
    last_login_at. The app calls this once at startup."""
    with _connect(db_path) as db:
        migrations.migrate(db)


def current_user(request: Request) -> User | None:
    """FastAPI dependency. ``LOCAL_USER`` in local mode; in oauth mode the user
    from a valid session cookie (looked up in the users table), else None.
    A tampered/expired cookie counts as no session. Phase 10.2: a request with
    ``Authorization: Bearer`` is the token's user alone, in either mode, and
    cookies aren't read; a token that doesn't work is 401, never a fallback."""
    cached = getattr(request.state, "logr_user", _MISSING)
    if cached is not _MISSING:
        return cast("User | None", cached)
    user = _resolve_user(request)
    request.state.logr_user = user
    return user


def require_user(request: Request) -> User:
    """FastAPI dependency: ``current_user`` or HTTP 401 {"detail": "login required"}."""
    user = current_user(request)
    if user is None:
        raise HTTPException(401, "login required")
    return user


def require_admin(request: Request) -> User:
    """FastAPI dependency: 401 if no user, 403 unless the user is an admin
    (local user in local mode; ids in ``AuthConfig.admins`` in oauth mode)."""
    user = require_user(request)
    if not is_admin(user, request.app.state.auth):
        raise HTTPException(403, "admin only")
    return user


def is_admin(user: User | None, config: AuthConfig) -> bool:
    if user is None:
        return False
    if config.mode == "local":
        return user.id == LOCAL_USER.id
    return user.id in config.admins


def require_csrf(request: Request) -> None:
    """FastAPI dependency for every non-GET route: HTTP 403 unless the request
    carries ``X-Requested-With: logr``. (Applied app-wide by the API.)"""
    if request.method in _SAFE_METHODS:
        return
    if request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        raise HTTPException(403, f"missing {CSRF_HEADER}: {CSRF_VALUE} header")


# ---------------------------------------------------------------- internals


def _now_iso() -> str:
    return accounts.iso(accounts.utcnow())


class _Conn:
    """sqlite3 connection as a context manager that commits and always closes."""

    def __init__(self, db_path: str) -> None:
        self.db = sqlite3.connect(str(db_path), timeout=30)
        self.db.row_factory = sqlite3.Row

    def __enter__(self) -> sqlite3.Connection:
        return self.db

    def __exit__(self, exc_type: Any, *_: Any) -> None:
        try:
            if exc_type is None:
                self.db.commit()
        finally:
            self.db.close()


def _connect(db_path: str) -> _Conn:
    return _Conn(db_path)


def _serializer(config: AuthConfig, salt: str) -> URLSafeTimedSerializer:
    if not config.session_secret:
        raise RuntimeError("session_secret is not configured")
    return URLSafeTimedSerializer(config.session_secret, salt=salt)


def _resolve_user(request: Request) -> User | None:
    config: AuthConfig = request.app.state.auth
    token = bearer_token(request)
    if token is not None:
        return _token_user(request, token)
    if config.mode == "local":
        return LOCAL_USER
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        return None
    with _connect(request.app.state.db_path) as db:
        found = accounts.session_user(db, raw, migrate=False)  # ensure_users_table ran at startup
    if found is None:
        return None
    sid, row = found
    request.state.logr_session_id = sid
    return User(id=row["id"], provider=row["provider"], login=row["login"], name=row["name"],
                avatar_url=row["avatar_url"])


# --- Phase 10.2: personal access tokens (logr.apitokens) ---------------------------------

TOKEN_REFUSED = "an access token can't be used for this: sign in to Logr in your browser instead"


def bearer_of(authorization: str | None) -> str | None:
    """The token of an ``Authorization: Bearer <token>`` header value ("" for
    a Bearer header without one), else None. Another scheme (say a reverse
    proxy's Basic auth, which browsers send with every request) isn't Logr's."""
    if authorization is None:
        return None
    scheme, _, rest = authorization.strip().partition(" ")
    return rest.strip() if scheme.lower() == "bearer" else None


def bearer_token(request: Request) -> str | None:
    return bearer_of(request.headers.get("authorization"))


def via_token(request: Request) -> bool:
    """Whether this request signs in with an access token (the browser
    extension, or a script) rather than a session."""
    return bearer_token(request) is not None


def _token_user(request: Request, token: str) -> User:
    config: AuthConfig = request.app.state.auth
    with _connect(request.app.state.db_path) as db:
        row = apitokens.user_of(db, token, local_mode=config.mode == "local")
    if row is None:  # unknown, revoked, expired, or its account is disabled: never a fallback to a cookie
        raise HTTPException(401, "this access token doesn't work: it was revoked or has expired, or isn't one",
                            headers={"WWW-Authenticate": "Bearer"})
    if config.mode == "local":
        return LOCAL_USER
    return User(id=row["id"], provider=row["provider"], login=row["login"], name=row["name"],
                avatar_url=row["avatar_url"])


def check_token(request: Request) -> bool:
    """App-wide, with the CSRF check (``logr.api.deps.csrf``): False when the
    request has no ``Authorization: Bearer``. Else the token must work (401)
    and the route must be one a token may call, ``apitokens.TOKEN_ROUTES``
    (403); then True, and the request needs no CSRF header: it carries its
    credential in a header no other site can make a browser send, and no
    cookie is read."""
    if not via_token(request):
        return False
    current_user(request)  # 401 for a token that doesn't work
    route = request.scope.get("route")
    method = "GET" if request.method == "HEAD" else request.method
    if (method, getattr(route, "path", None)) not in apitokens.TOKEN_ROUTES:
        raise HTTPException(403, TOKEN_REFUSED)
    return True


def current_session_id(request: Request) -> int | None:
    """The id of the session this request was signed in with, if any."""
    current_user(request)
    return getattr(request.state, "logr_session_id", None)


# Why a sign-in was refused; the dashboard shows a message for each.
LoginRefusal = Literal["account_disabled", "invite_required", "invite_invalid", "not_allowed", "signup_closed"]


def _allowed(user: User, email: str | None, allow: frozenset[str]) -> bool:
    """LOGR_SIGNUP_ALLOW entries: a user id (``github:12345``, ``google:<sub>``),
    a verified Google email, or ``@domain`` for any verified email there."""
    if user.id.lower() in allow:
        return True
    if email:
        email = email.lower()
        return email in allow or "@" + email.rsplit("@", 1)[-1] in allow
    return False


def _admit(db_path: str, user: User, config: AuthConfig, *, email: str | None,
           invite: str | None) -> LoginRefusal | None:
    """Create or update the user if the sign-up policy lets them in; else the
    reason not. One write transaction, so an invite code makes one account."""
    now = _now_iso()
    with _connect(db_path) as db:
        migrations.migrate(db)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT disabled_at FROM users WHERE id = ?", (user.id,)).fetchone()
        refusal: LoginRefusal | None = None
        if row is not None:
            if row["disabled_at"]:
                refusal = "account_disabled"
        elif user.id not in config.admins:
            if config.signup == "closed":
                refusal = "signup_closed"
            elif config.signup == "allowlist" and not _allowed(user, email, config.signup_allow):
                refusal = "not_allowed"
            elif config.signup == "invite":
                if not invite:
                    refusal = "invite_required"
                elif not accounts.consume_invite(db, invite, user.id):
                    refusal = "invite_invalid"
        if refusal is not None:
            db.rollback()
            return refusal
        db.execute(
            "INSERT INTO users (id, provider, login, name, avatar_url, created_at, last_login_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
            "login = excluded.login, name = excluded.name, avatar_url = excluded.avatar_url, "
            "last_login_at = excluded.last_login_at",
            (user.id, user.provider, user.login, user.name, user.avatar_url, now, now),
        )
    return None


def _safe_next(value: str | None) -> str:
    """Only same-site relative paths: "/x" yes; "//evil", "/\\evil", "https://..." no."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        return "/"
    return value


def _set_cookie(response: Response, config: AuthConfig, name: str, value: str, max_age: int) -> None:
    response.set_cookie(name, value, max_age=max_age, path="/", httponly=True,
                        samesite="lax", secure=config.secure_cookies)


def end_session(response: Response, config: AuthConfig) -> None:
    """Clear the session cookie on ``response`` (the caller ends the session itself)."""
    _delete_cookie(response, config, SESSION_COOKIE)


def _delete_cookie(response: Response, config: AuthConfig, name: str) -> None:
    response.delete_cookie(name, path="/", httponly=True, samesite="lax",
                           secure=config.secure_cookies)


def _redirect_uri(config: AuthConfig, provider: str) -> str:
    return f"{config.base_url}/api/auth/{provider}/callback"


def _get_provider(config: AuthConfig, provider: str) -> OAuthProvider:
    if config.mode != "oauth" or provider not in config.providers:
        raise HTTPException(404, f"unknown auth provider: {provider}")
    return config.providers[provider]


def _http_client() -> httpx.Client:
    """The client used for provider calls; tests monkeypatch this."""
    return httpx.Client(timeout=_HTTP_TIMEOUT, headers={"User-Agent": "logr"})


def _fetch_profile(provider: OAuthProvider, code: str, redirect_uri: str) -> dict[str, Any]:
    """Exchange ``code`` for an access token and return the raw profile JSON.
    Raises HTTPException(400) on any provider/transport failure."""
    try:
        with _http_client() as client:
            resp = client.post(
                provider.token_url,
                data={
                    "client_id": provider.client_id,
                    "client_secret": provider.client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
                headers={"Accept": "application/json"},
            )
            token_data = resp.json() if resp.status_code == 200 else {}
            token = token_data.get("access_token") if isinstance(token_data, dict) else None
            if not token:
                raise HTTPException(400, "could not exchange the authorization code")
            resp = client.get(provider.userinfo_url, headers={
                "Authorization": f"Bearer {token}", "Accept": "application/json",
            })
            if resp.status_code != 200:
                raise HTTPException(400, "could not fetch the user profile")
            profile = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(400, "could not reach the login provider") from e
    if not isinstance(profile, dict):
        raise HTTPException(400, "unexpected user profile")
    return profile


def _user_from_profile(provider: str, profile: dict[str, Any]) -> User:
    def text(key: str) -> str | None:
        v = profile.get(key)
        return str(v) if v not in (None, "") else None

    if provider == "github":
        pid, login = profile.get("id"), text("login")
        if pid is None or isinstance(pid, bool) or not str(pid).isdigit() or not login:
            raise HTTPException(400, "unexpected GitHub profile")
        return User(id=f"github:{pid}", provider="github", login=login,
                    name=text("name") or login, avatar_url=text("avatar_url"))
    sub, email = text("sub"), text("email")
    if not sub:
        raise HTTPException(400, "unexpected Google profile")
    login = email or sub
    return User(id=f"google:{sub}", provider="google", login=login,
                name=text("name") or login, avatar_url=text("picture"))


def _verified_email(provider: str, profile: dict[str, Any]) -> str | None:
    """An email the provider vouches for (Google only: GitHub's read:user scope
    gives no verified address)."""
    email = profile.get("email")
    if provider == "google" and profile.get("email_verified") is True and isinstance(email, str) and "@" in email:
        return email
    return None


# ------------------------------------------------------------------- routes

# Routes: GET /api/me, GET /api/auth/{provider}/login, GET /api/auth/{provider}/callback,
# POST /api/auth/logout — see docs/API.md. The app includes this router as-is.
router = APIRouter()


@router.get("/api/me")
def me(request: Request) -> dict[str, Any]:
    config: AuthConfig = request.app.state.auth
    user = current_user(request)
    return {
        "user": user.model_dump() if user else None,
        "auth_mode": config.mode,
        "providers": sorted(config.providers),
        "is_admin": is_admin(user, config),
        "signup": config.signup if config.mode == "oauth" else None,
    }


@router.get("/api/auth/{provider}/login")
def login(request: Request, provider: str, next: str | None = None,
          invite: str | None = None) -> RedirectResponse:
    config: AuthConfig = request.app.state.auth
    p = _get_provider(config, provider)
    state = secrets.token_urlsafe(32)
    params = {
        "client_id": p.client_id,
        "redirect_uri": _redirect_uri(config, provider),
        "scope": p.scope,
        "state": state,
        "response_type": "code",
    }
    if provider == "google":
        params["prompt"] = "select_account"
    response = RedirectResponse(f"{p.authorize_url}?{urlencode(params)}", status_code=302)
    cookie = _serializer(config, _STATE_SALT).dumps(
        {"state": state, "next": _safe_next(next), "provider": provider,
         "invite": invite.strip()[:64] if invite and invite.strip() else None}
    )
    _set_cookie(response, config, STATE_COOKIE, cookie, STATE_MAX_AGE)
    return response


@router.get("/api/auth/{provider}/callback")
def callback(request: Request, provider: str, code: str | None = None, state: str | None = None,
             error: str | None = None) -> RedirectResponse:
    config: AuthConfig = request.app.state.auth
    p = _get_provider(config, provider)
    if error:
        raise HTTPException(400, f"login failed: {error[:200]}")
    raw = request.cookies.get(STATE_COOKIE)
    if not raw:
        raise HTTPException(400, "missing login state (cookie expired?); please try again")
    try:
        saved = _serializer(config, _STATE_SALT).loads(raw, max_age=STATE_MAX_AGE)
    except BadSignature:
        raise HTTPException(400, "invalid or expired login state; please try again") from None
    if (
        not isinstance(saved, dict)
        or not state
        or saved.get("provider") != provider
        or not isinstance(saved.get("state"), str)
        or not hmac.compare_digest(saved["state"].encode(), state.encode())
    ):
        raise HTTPException(400, "login state mismatch; please try again")
    if not code:
        raise HTTPException(400, "missing authorization code")

    profile = _fetch_profile(p, code, _redirect_uri(config, provider))
    user = _user_from_profile(provider, profile)
    db_path = request.app.state.db_path
    invite = saved.get("invite") if isinstance(saved.get("invite"), str) else None
    refusal = _admit(db_path, user, config, email=_verified_email(provider, profile), invite=invite)
    if refusal is not None:
        response = RedirectResponse(f"/?login_error={refusal}", status_code=302)
        _delete_cookie(response, config, STATE_COOKIE)
        return response

    with _connect(db_path) as db:
        old = request.cookies.get(SESSION_COOKIE)
        if old:  # a new id at every sign-in: a session fixed before login dies here
            accounts.end_session(db, old)
        token = accounts.start_session(db, user.id, request.headers.get("user-agent"))
    response = RedirectResponse(_safe_next(saved.get("next")), status_code=302)
    _delete_cookie(response, config, STATE_COOKIE)
    _set_cookie(response, config, SESSION_COOKIE, token, SESSION_MAX_AGE)
    return response


@router.post("/api/auth/logout", status_code=204, dependencies=[Depends(require_csrf)])
def logout(request: Request) -> Response:
    raw = request.cookies.get(SESSION_COOKIE)
    if raw and request.app.state.auth.mode == "oauth":
        with _connect(request.app.state.db_path) as db:
            accounts.end_session(db, raw)
    response = Response(status_code=204)
    end_session(response, request.app.state.auth)
    return response


@router.post("/api/auth/logout-everywhere", status_code=204, dependencies=[Depends(require_csrf)])
def logout_everywhere(request: Request) -> Response:
    """End every session of the signed-in user, this one included."""
    user = require_user(request)
    if request.app.state.auth.mode == "oauth":
        with _connect(request.app.state.db_path) as db:
            accounts.revoke_all(db, user.id)
    response = Response(status_code=204)
    end_session(response, request.app.state.auth)
    return response
