"""Size limits per user. Generous for real use; they stop one account (or a
script with its cookie) from filling the server's disk. Checked in the domain
layer, so the CLI and the API share them; ``LimitReached`` is a ``ValueError``
that the API answers with 400 and the CLI with exit code 2."""

from __future__ import annotations

import os

TRACKED_MAX = 500  # hackathons tracked by one user
NOTE_CHARS = 2_000  # one note
NOTES_TOTAL = 50_000  # all notes on one tracked hackathon
TODOS_MAX = 100  # to-dos on one tracked hackathon
TODO_CHARS = 500
TEAM_MAX = 50  # teammates on one tracked hackathon
NAME_CHARS = 100  # a teammate's name
SEARCHES_MAX = 50  # saved searches per user
FILTER_CHARS = 4_000  # one saved search's filter, as JSON
URL_CHARS = 500  # project repo URL
STATUS_NOTE_CHARS = 500
PREF_CHARS = 1_000  # one preference value (an address, a webhook URL, Luma places)
HISTORY_MAX = 100  # status changes kept per tracked hackathon (the oldest go first)


class LimitReached(ValueError):
    pass


def check_text(what: str, text: str, limit: int) -> None:
    if len(text) > limit:
        raise LimitReached(f"{what} is too long: at most {limit} characters")


def check_count(n: int, limit: int, what: str) -> None:
    """``n`` already exist; adding one more must stay within ``limit``."""
    if n >= limit:
        raise LimitReached(f"at most {limit} {what}")

# Phase 8.4: listings added by hand, and suggestions for the public catalog
MANUAL_MAX = 200  # listings one user has added by hand
SUGGESTIONS_PENDING_MAX = 10  # one user's suggestions waiting for review
SUGGESTIONS_DAY_MAX = 20  # suggestions one user makes in any 24 hours (rejected ones count)

# Phase 8.2-8.3: the profile, and listings marked "not interested"
SKILLS_MAX = 20  # skills in one profile
SKILL_CHARS = 40  # one skill
NOT_INTERESTED_MAX = 2_000  # listings one user has hidden

# Phase 9.1 and 9.3: saved-search digests, mutes
DIGEST_ITEMS = 20  # new listings shown per saved search in one digest (the rest are counted)
MUTES_MAX = 1_000  # tracked hackathons one user has muted, over all their boards
# Phase 9.2: shared workspaces (docs/PLAN.md §4). The two counts can be changed
# per deployment (LOGR_WORKSPACES_PER_USER, LOGR_WORKSPACE_MEMBERS); they're read
# when used, and ``logr serve``/``logr daemon`` refuse a bad value at start.
WORKSPACES_PER_USER = 10  # workspaces one user is a member of
WORKSPACE_MEMBERS = 20  # members of one workspace
WORKSPACE_NAME_CHARS = 80
WORKSPACE_OPEN_INVITES = 50  # invites of one workspace that can still be used


# Phase 10: ingestion and the LLM extractor (docs/PLAN.md Phase 10 and §5). The
# money limits (monthly budget, extractions per user per day, input tokens) are
# deployment settings: logr.llmconfig.
INGEST_TEXT_CHARS = 100_000  # text one extraction starts from (pasted, emailed, or a fetched page as text)
INGEST_DRAFTS_MAX = 100  # drafts one user keeps, whatever their status; the oldest go first
INGEST_DRAFT_CHARS = 64_000  # one stored draft (extract.Draft as JSON)
INGEST_EMAIL_BYTES = 1_000_000  # one forwarded email, as received
API_TOKENS_MAX = 10  # personal access tokens one user has that still work
API_TOKEN_NAME_CHARS = 60
# How long Phase 10's records are kept: logr.retention prunes them after every
# scheduled sync, and GET /api/site gives them to the privacy page.
INGEST_DRAFT_DAYS = 30  # a draft, whatever its status (a confirmed one is a listing by then)
INGEST_MESSAGE_DAYS = 30  # the ids of forwarded emails already read, so none is read twice
LLM_CACHE_DAYS = 14  # an extraction's result, so the same input costs nothing again
LLM_USAGE_USER_DAYS = 35  # after this a usage record no longer says whose request it was
LLM_USAGE_DAYS = 400  # usage records (tokens and cost, never text): the budget and the admin's costs
API_TOKEN_GONE_DAYS = 30  # a revoked or expired access token's record (its name, dates)


def _setting(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"{name} must be a whole number of at least 1, not {raw!r}")
    return int(raw)


def workspaces_per_user() -> int:
    return _setting("LOGR_WORKSPACES_PER_USER", WORKSPACES_PER_USER)


def workspace_members() -> int:
    return _setting("LOGR_WORKSPACE_MEMBERS", WORKSPACE_MEMBERS)


# Phase 10.3: Hack2skill rounds (logr.rounds). Each event page read is one
# extraction, paid from the monthly LLM budget like any other.
ROUND_CHECKS_PER_RUN = 10  # event pages one round-check run reads at most
