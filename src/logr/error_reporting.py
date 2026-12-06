"""Optional error reporting to Sentry (or a Sentry-compatible service such as
GlitchTip), for ``logr serve`` and ``logr daemon``.

On when ``LOGR_SENTRY_DSN`` is set and the ``sentry-sdk`` package is installed
(``pip install 'logr[sentry]'``, or the image built with
``LOGR_EXTRAS=web,sentry``). With a DSN but without the package, Logr logs one
warning and runs without it: missing error reports must never stop reminders.

Nothing personal or secret is sent: no user details, no request bodies, no
local variables (they can hold passwords and user data), no cookies, no
credential headers, no client address, and every URL-borne credential (feed
tokens, OAuth codes, invite codes, bot and webhook tokens) is blanked in every
string of the event, breadcrumbs included. The SDK is told not to collect
these, and ``before_send`` removes them again in case it does.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

from logr import __version__
from logr.logging_config import redact

log = logging.getLogger(__name__)

# Request headers that carry credentials or say who the user is.
DROP_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "x-csrf-token",
    "x-forwarded-for", "x-real-ip", "forwarded", "cf-connecting-ip", "true-client-ip",
})
# Header-name fragments sentry-sdk 3 should blank (on top of its own list:
# auth, token, secret, session, csrf...).
HEADER_TERMS = ("cookie", "forwarded", "real-ip", "client-ip", "connecting-ip")
# Parts of Sentry's request record that hold user data.
DROP_REQUEST_KEYS = ("cookies", "data", "env")


def init(component: str, env: Mapping[str, str] | None = None) -> bool:
    """Turn on error reporting for ``component`` (``web`` or ``scheduler``) if
    configured; True when it's on."""
    env = os.environ if env is None else env
    dsn = (env.get("LOGR_SENTRY_DSN") or "").strip()
    if not dsn:
        return False
    try:
        import sentry_sdk  # pyright: ignore[reportMissingImports]  (optional: the [sentry] extra)
    except ImportError:
        log.warning("LOGR_SENTRY_DSN is set but the sentry-sdk package isn't installed "
                    "(pip install 'logr[sentry]'); error reporting is off")
        return False
    sentry_sdk.init(
        dsn=dsn,
        environment=(env.get("LOGR_SENTRY_ENVIRONMENT") or "").strip() or "production",
        release=f"logr@{__version__}",
        server_name=f"logr-{component}",  # not the host name
        before_send=scrub_event,
        before_breadcrumb=scrub_breadcrumb,
        **collection_options(str(getattr(sentry_sdk, "VERSION", ""))),
    )
    log.info("error reporting to Sentry is on (%s)", component)
    return True


def collection_options(sdk_version: str) -> dict[str, Any]:
    """What the SDK may collect, in the installed version's terms. sentry-sdk 3
    replaced ``send_default_pii`` and ``include_local_variables`` with
    ``data_collection`` (and refuses the old names), and by default collects
    user details, frame variables and request bodies."""
    major = sdk_version.split(".")[0]
    if major.isdecimal() and int(major) < 3:
        return {"send_default_pii": False, "include_local_variables": False, "max_request_body_size": "never"}
    return {
        "max_request_body_size": "never",
        "data_collection": {
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_headers": {"request": {"mode": "denylist", "terms": list(HEADER_TERMS)}},
            "http_bodies": [],
            "url_query_params": {"mode": "denylist", "terms": ["token", "code", "invite"]},
            "stack_frame_variables": False,
            "database_query_data": False,  # SQL parameters can be user data
            "gen_ai": {"inputs": False, "outputs": False},  # pasted posts, once Logr extracts with an LLM
        },
    }


def scrub_event(event: dict[str, Any], hint: Any = None) -> dict[str, Any]:
    """``before_send``: drop who the user is and what they sent, then blank
    credentials anywhere in the event."""
    event.pop("user", None)
    request = event.get("request")
    if isinstance(request, dict):
        for key in DROP_REQUEST_KEYS:
            request.pop(key, None)
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {k: v for k, v in headers.items() if str(k).lower() not in DROP_HEADERS}
        elif isinstance(headers, list):
            request["headers"] = [h for h in headers
                                  if not (isinstance(h, list | tuple) and h and str(h[0]).lower() in DROP_HEADERS)]
    return _scrub(event)


def scrub_breadcrumb(crumb: dict[str, Any], hint: Any = None) -> dict[str, Any]:
    """``before_breadcrumb``: breadcrumbs include log lines and outgoing request
    URLs (a Telegram API URL contains the bot token)."""
    return _scrub(crumb)


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub(v) for v in value]
    return value
