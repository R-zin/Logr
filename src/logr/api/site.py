"""GET /api/site (public): who runs this Logr server and what it does with data.

The dashboard is a static export, built before any server exists, so its
privacy, terms and contact pages can't have the operator's name baked in. They
read it from here at run time, together with facts that keep the privacy
policy true for this server: which sources are on, which sign-in providers and
reminder channels are configured, and the retention periods the code uses
(read from the code on every request, never copied into the page).

Everything here is printed on public pages, so nothing in it is secret.

Settings (environment, read once at start-up; ``SiteConfig.from_env``):
- ``LOGR_OPERATOR_NAME``: the person or organisation running the server, who
  is responsible for the data (the "data controller" or "data fiduciary").
- ``LOGR_CONTACT_EMAIL``: where people send privacy requests, questions and
  takedown requests.
- ``LOGR_GRIEVANCE_NAME`` / ``LOGR_GRIEVANCE_EMAIL``: the person who answers
  privacy questions and grievances (India's DPDP Act asks for one to be
  published); default: the operator and the contact address.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from fastapi import APIRouter, Request
from pydantic import BaseModel

from logr import accounts, emailconfirm, extract, limits, llmconfig, notify, retention
from logr.auth import AuthConfig
from logr.notify import NotifierConfig
from logr.sources import CONNECTORS

from .deps import StoreDep

router = APIRouter()

_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


@dataclass(frozen=True)
class SiteConfig:
    operator_name: str | None = None
    contact_email: str | None = None
    grievance_name: str | None = None
    grievance_email: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SiteConfig:
        """Raises ValueError for an address that isn't one: the pages would
        tell people to write to it."""
        env = os.environ if env is None else env

        def get(name: str) -> str | None:
            return (env.get(name) or "").strip() or None

        for var in ("LOGR_CONTACT_EMAIL", "LOGR_GRIEVANCE_EMAIL"):
            value = get(var)
            if value is not None and not _EMAIL.fullmatch(value):
                raise ValueError(f"{var} must be an email address, got {value!r}")
        name, email = get("LOGR_OPERATOR_NAME"), get("LOGR_CONTACT_EMAIL")
        return cls(operator_name=name, contact_email=email,
                   grievance_name=get("LOGR_GRIEVANCE_NAME") or name,
                   grievance_email=get("LOGR_GRIEVANCE_EMAIL") or email)


class OperatorOut(BaseModel):
    name: str | None
    contact_email: str | None
    grievance_name: str | None
    grievance_email: str | None


class ChannelsOut(BaseModel):
    email: bool
    telegram: bool
    discord: bool


class RetentionOut(BaseModel):
    session_idle_days: int
    session_max_days: int
    sent_log_days: int
    detail_cache_days: int
    delisted_listing_days: int
    email_link_hours: int
    retry_days: int
    invite_days: int
    trash_days: int  # Phase 9.4: an untracked hackathon stays in the trash this long
    # Phase 10 (logr.limits)
    draft_days: int
    ingest_message_days: int
    llm_cache_days: int
    llm_usage_user_days: int
    llm_usage_days: int
    api_token_gone_days: int


class ExtractionProviderOut(BaseModel):
    """Phase 10.1: who reads text for this server, for the privacy page."""

    preset: str  # openrouter, nim or custom (LOGR_LLM_PROVIDER)
    host: str | None  # the provider's host; None for a server on a private network (not named)


class SiteOut(BaseModel):
    operator: OperatorOut
    sources: list[str]
    sign_in: list[str]
    channels: ChannelsOut
    retention: RetentionOut
    extraction: bool  # Phase 10: whether reading hackathons from text (the LLM extractor) is set up here
    extraction_provider: ExtractionProviderOut | None = None  # never the model or the key


def retention_periods() -> RetentionOut:
    return RetentionOut(
        session_idle_days=accounts.IDLE.days, session_max_days=accounts.LIFETIME.days,
        sent_log_days=retention.SENT_DAYS, detail_cache_days=retention.ENRICH_DAYS,
        delisted_listing_days=retention.LISTING_DAYS,
        email_link_hours=int(emailconfirm.LINK_TTL.total_seconds() // 3600),
        retry_days=notify.RETRY_FOR.days, invite_days=accounts.INVITE_DAYS,
        trash_days=retention.TRASH_DAYS,
        draft_days=limits.INGEST_DRAFT_DAYS, ingest_message_days=limits.INGEST_MESSAGE_DAYS,
        llm_cache_days=limits.LLM_CACHE_DAYS, llm_usage_user_days=limits.LLM_USAGE_USER_DAYS,
        llm_usage_days=limits.LLM_USAGE_DAYS, api_token_gone_days=limits.API_TOKEN_GONE_DAYS,
    )


@router.get("/api/site", response_model=SiteOut)
def site_info(request: Request, store: StoreDep) -> SiteOut:
    cfg: SiteConfig = request.app.state.site
    auth: AuthConfig = request.app.state.auth
    notifier: NotifierConfig = request.app.state.notifier
    return SiteOut(
        operator=OperatorOut(name=cfg.operator_name, contact_email=cfg.contact_email,
                             grievance_name=cfg.grievance_name, grievance_email=cfg.grievance_email),
        sources=[s.value for s in CONNECTORS if store.is_enabled(s)],
        sign_in=sorted(auth.providers),  # none in local mode
        channels=ChannelsOut(email=notifier.email_enabled, telegram=notifier.telegram_enabled, discord=True),
        retention=retention_periods(),
        extraction=extract.available(request.app.state.llm),  # never the model or key
        extraction_provider=_provider(request.app.state.llm),
    )


def _provider(config: llmconfig.LLMConfig | None) -> ExtractionProviderOut | None:
    if config is None:
        return None
    return ExtractionProviderOut(preset=config.provider, host=config.public_host())
