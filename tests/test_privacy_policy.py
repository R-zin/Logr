"""The privacy policy (web/app/privacy/page.tsx) must stay true for the code.

When someone adds a table of user data, a preference, a cookie or an outside
service, or changes a limit the page quotes, these tests fail until the page
says so. Retention periods aren't checked here: the page reads them from
GET /api/site (tests/test_site.py), so they can't drift.
"""

from __future__ import annotations

import html
import inspect
import re
from pathlib import Path

import pytest

from logr import accounts, auth, migrations, notify, tracking
from logr.api.site import RetentionOut
from logr.searches import PREF_KEYS

WEB = Path(__file__).resolve().parents[1] / "web"


def text(rel: str) -> str:
    """A TSX file's words as a reader sees them: JSX spacing and entities undone."""
    src = (WEB / rel).read_text()
    src = src.replace('{" "}', " ")
    return " ".join(html.unescape(src).split())


@pytest.fixture(scope="module")
def privacy() -> str:
    return text("app/privacy/page.tsx")


# Each table holding a user's data → words on the page that describe it.
TABLES = {
    "users": "Your GitHub or Google account id, login name, display name",
    "sessions": "For each browser you are signed in on",
    "tracked": "Hackathons you track.",
    "tracked_status_history": "your status for each and its history",
    "tracked_team": "the teammates' names you type in",
    "tracked_checklist": "your to-do list with due dates",
    "saved_searches": "Your saved filters",
    "preferences": "Saved searches and preferences.",
    "feed_tokens": "The secret token in your calendar-feed address",
    "notify_sent": "Which reminders and alerts went to which of your channels and when",
    "notify_state": "when your last reminder check ran",
    "notify_retry": "if a channel failed to deliver a \"deadline moved\" alert, its text",
    "email_addresses": "Email addresses you confirm.",
    "suggestions": "A hackathon you suggest for everyone waits for an administrator with your account noted",
    "not_interested": "Which listings you marked “Not interested”, and when.",
    "invites": "the invite record notes which account used it",
    # Phase 9: notes as entries, and workspaces
    "tracked_notes": "your notes",
    "workspace_members": "your membership and role",
    "tracked_mutes": "which of its hackathons you muted",
    # Phase 10: reading hackathons from text, forwarding email, access tokens, the AI provider's use
    "ingest_drafts": "Logr keeps a draft for you to check",
    "ingest_mailboxes": "a private address to forward announcements to and keeps its secret part",
    "ingest_messages": "it keeps the email's message id and when it came, so that no email is read twice",
    "api_tokens": "a fingerprint (hash) of the token, never the token itself",
    "llm_usage": "Each time Logr asks the AI provider (below) to read a text for you",
}

# Phase 9.2: what other members see, and what a workspace keeps
WORKSPACE_WORDS = (
    "Its other members see your GitHub user name, display name and profile picture, never your email address",
    "so does a hackathon you added by hand once it is on the workspace's board",
    "keeps an activity log of who changed a status, added a note or completed a to-do",
    "An invite keeps a fingerprint (hash) of its link, never the link itself",
    "keeps the address it went to until it is used or revoked, or until the clean-up after it expires",
    "the email shows the inviter's display name, never their address",
    "Your calendar feed includes your workspaces' hackathons unless you turn that off in Settings",
)

PREFS = {
    "tz": "timezone",
    "luma_near": "Luma places",
    "default_search": "default search",
    "notify_email": "an email address",
    "notify_telegram_chat": "a Telegram chat id",
    "notify_discord_webhook": "a Discord webhook address",
    "remind_offsets": "when to be reminded",
    # Phase 8.2-8.3: the profile and the last look at Discover
    "profile_student": "whether you are a student",
    "profile_country": "your country",
    "profile_age": "your age",
    "skills": "the skills you list",
    "discover_seen_at": "when you last looked at Discover",
    # Phase 9.3: controls and two more channels
    "quiet_hours": "your quiet hours",
    "notify_routes": "which channels get which messages",
    "notify_ntfy": "a ntfy topic address",
    "notify_webhook": "a webhook address with the format it gets",
    "notify_webhook_format": "the format it gets",
    # Phase 9.2
    "feed_workspaces": "whether your calendar feed includes your workspaces",
}


def test_every_table_of_user_data_is_described(privacy):
    tables = set(migrations.USER_TABLES) | set(migrations.SCOPE_TABLES) | {"users", "invites"}
    missing = sorted(tables - set(TABLES))
    assert missing == [], f"describe these tables on the privacy page, then add them to TABLES: {missing}"
    for table, words in TABLES.items():
        assert words in privacy, f"{table}: {words!r} not on the privacy page"


def test_every_preference_is_described(privacy):
    assert set(PREF_KEYS) == set(PREFS), "describe new preferences on the privacy page, then add them to PREFS"
    for key, words in PREFS.items():
        assert words in privacy, f"pref {key}: {words!r} not on the privacy page"


def test_sign_in_providers_and_the_permissions_asked_for(privacy):
    for name, *_, scope in auth._PROVIDER_ENDPOINTS:
        assert {"github": "GitHub", "google": "Google"}[name] in privacy
        assert f"<code>{scope}</code>" in privacy.replace("( <code>", "(<code>"), f"{name} scope {scope!r}"
    assert "access token they return is used once" in privacy


def test_every_outside_service_is_named(privacy):
    section = privacy.split('<Section id="third-parties"', 1)[1].split("<Section ", 1)[0]
    for service in ("GitHub or Google", "The operator's email provider", "Telegram", "Discord", "ntfy", "Your webhook",
                    "Hosting and backups:", "An AI (LLM) provider", "Pages you ask Logr to read:"):
        assert f"<strong>{service}</strong>" in section, service


def test_cookies_and_browser_storage(privacy):
    assert f"<code>{auth.SESSION_COOKIE}</code>" in privacy
    assert f"<code>{auth.STATE_COOKIE}</code> exists for {auth.STATE_MAX_AGE // 60} minutes" in privacy
    session_js = (WEB / "lib/session.tsx").read_text()
    assert "sessionStorage" in session_js and "session storage" in privacy
    assert "localStorage" not in session_js and "no analytics" in privacy.lower()


def test_the_offline_copy_is_described(privacy):
    # Phase 9.5: the installable app's service worker keeps a copy of the
    # tracked list in the browser. The page says what it holds, that it stays
    # there, when it goes, and how to clear it; and that is all the API data kept.
    sw = (WEB / "sw" / "sw.js").read_text()
    assert set(re.findall(r'"(/api/[\w.-][\w./-]*)"', sw)) == {"/api/me", "/api/tracked"}  # endpoints it names
    assert "logr-tracked-" in sw and "logr-tracked-" in (WEB / "lib" / "offline.ts").read_text()
    for words in ("<strong>The offline copy.</strong>",
                  "a copy of your “My hackathons” list",
                  "the hackathons you track, with your notes, teammates and to-dos, as it last loaded",
                  "It stays in this browser and is never sent anywhere",
                  "It is deleted when you sign out, sign out everywhere or delete your account",
                  "when someone else signs in on this browser",
                  "Nothing else from your account is kept this way",
                  "clear this site's data in your browser's settings"):
        assert words in privacy, words
    # every way a session ends in the dashboard deletes it before leaving the page
    ends = {"components/Nav.tsx": ["api.logout()"],
            "components/AccountSettings.tsx": ["api.logoutEverywhere()", "api.deleteAccount()"]}
    for path, calls in ends.items():
        src = (WEB / path).read_text()
        for call in calls:
            assert src.count(call) == 1, (path, call)
            after = src.split(call, 1)[1].split("window.location.href", 1)[0]
            assert "await clearOfflineData();" in after, f"{path}: {call} must clear the offline copy"


def test_numbers_the_page_quotes_match_the_code(privacy):
    assert f"user-agent text (first {accounts._UA_MAX} characters)" in privacy
    assert f"updated at most every {int(accounts.SEEN_EVERY.total_seconds() // 60)} minutes" in privacy
    assert f"At most {notify.DAILY_CAP} messages a day" in privacy


def test_retention_periods_come_from_the_server(privacy):
    used = set(re.findall(r'<Period k="(\w+)"', privacy))
    assert used and used <= set(RetentionOut.model_fields), used - set(RetentionOut.model_fields)
    # no period typed in by hand
    assert not re.search(r"\b\d+ (days|hours)\b", privacy)


def test_listings_you_add_or_suggest_are_described(privacy):
    # Phase 8.4: who sees them, the credit choice, what an admin may do, what a deletion clears
    for words in ("seen only by you, never by other users or in the public list",
                  "it is in your data download",
                  "they can correct its details before deciding",
                  "showing your GitHub user name only if you ticked “Credit me” (it starts unticked)",
                  "A Google account can't be credited: its login is your email address, and Logr never shows that.",
                  "You can take your name off at any time, also after approval",
                  "it is removed if you delete your account",
                  "If they reject it or take it down, the reason is kept with your suggestion",
                  "show the suggester's GitHub user name only if they asked for credit; never an email address"):
        assert words in privacy, words


def test_hidden_listings_are_in_the_download(privacy):
    from logr import userdata
    assert "not_interested" in userdata.EXPORT_TABLES
    assert "Kept until you undo it or delete your account; they are in your data download." in privacy


def test_tracking_depth_is_described(privacy):
    # Phase 9.4: links and outcome kept, archive deletes nothing, untrack goes to the trash
    for words in ("links to your demo, slide deck and submission",
                  "the outcome you record (your placement, the prize you won, whether it has been paid out and "
                  "when the results came out)",
                  'stopping moves it to the trash, where you can restore it for <Period k="trash_days" />',
                  "Archiving a hackathon only takes it out of your lists, reminders and calendar feed; nothing is "
                  "deleted.",
                  "the record that a prize reminder went out is kept while you track that hackathon, so it is "
                  "sent once"):
        assert words in privacy, words
    assert "which deletes its notes, team and to-dos) or delete" not in privacy  # untrack no longer deletes at once


def test_reminders_are_opt_in_is_stated(privacy):
    assert "Reminders and digests are opt-in." in privacy
    assert "Logr sends you nothing until you add a destination" in privacy


def test_one_click_unsubscribe_and_saved_search_alerts_are_described(privacy):
    # Phase 9.1 and 9.3
    assert "the link holds an encrypted code, not your account id" in privacy
    assert "whether each sends you alerts of new matches, and when it last did" in privacy
    assert "The same holds a saved-search digest until it is delivered" in privacy


@pytest.mark.parametrize("page", ["privacy", "terms", "contact"])
def test_each_legal_page_carries_the_draft_notice(page):
    assert "<LegalPage" in text(f"app/{page}/page.tsx")
    assert "Draft: the operator must review this; not legal advice." in text("components/Legal.tsx")


def test_the_footer_links_all_three_and_sign_in_mentions_them():
    footer = text("components/Footer.tsx")
    for href in ("/privacy/", "/terms/", "/contact/"):
        assert f'href="{href}"' in footer
    assert "<Footer />" in text("app/layout.tsx")
    ui = text("components/ui.tsx")
    assert "By signing in you agree to the" in ui and 'href="/terms/"' in ui and 'href="/privacy/"' in ui


def test_workspaces_are_described(privacy):
    for words in WORKSPACE_WORDS:
        assert words in privacy, words


def test_the_four_parts_of_phase_9_together_are_described(privacy):
    # A workspace's trash and archive (9.2 with 9.4), mutes per board in the
    # download (9.3), the offline copy per board (9.5): what the merged code does.
    from logr import userdata
    from logr.workspaces import EventKind
    assert {"restored", "deleted", "archived"} <= set(EventKind.__args__)
    assert "muted" in userdata._memberships.__doc__
    offline_ts = (WEB / "lib" / "offline.ts").read_text()
    assert "withWorkspace" in offline_ts and "forgetOtherBoards" in (WEB / "lib" / "workspace.tsx").read_text()
    # Phase 9 review: deleting for good from a workspace's board needs its owner (it was any editor)
    assert "owner role" in inspect.getsource(tracking.Tracker.purge)
    for words in ("On a workspace's board, stopping moves it to the workspace's trash, which its members see and "
                  "its editors can restore; only its owner can delete one for good",
                  "from then on it is the workspace's (its editors can change it, its owner delete it), it stays with "
                  "the workspace if you leave or delete your account",
                  "moved a hackathon to the trash, restored, archived or deleted it",
                  "your data download lists your workspaces and what you muted on each",
                  "and of each workspace board you open on it (with what its members added)",
                  "the copy of a workspace's board goes once you are no longer in that workspace"):
        assert words in privacy, words


def test_reading_hackathons_from_text_is_described(privacy, tmp_path):
    # Phase 10: what an extraction keeps, what the provider gets, and what an account deletion leaves
    from logr import ingest_policy, userdata
    from logr.store import Store

    db = Store(tmp_path / "p.db").db
    columns = {t: {r[1] for r in db.execute(f"PRAGMA table_info({t})")} for t in ("ingest_drafts", "llm_cache")}
    assert not {"text", "input", "input_text"} & columns["ingest_drafts"]  # only a fingerprint of the text
    assert "user_id" not in columns["llm_cache"]  # the cache doesn't say who sent it
    assert migrations.USER_FORGOTTEN == ("llm_usage",)
    export = userdata.export_user(db, "nobody")
    assert {"ingest_drafts", "api_tokens"} <= set(export) and "llm_usage" not in export
    assert "linkedin.com" in ingest_policy.NEVER_FETCH
    for words in ("The text you send is not kept, only those quoted words.",
                  "Nothing becomes a hackathon until you confirm it",
                  "they no longer say whose they were",
                  "the provider's answer for a text (the details read and their quoted words, not the text and not who "
                  "sent it)",
                  "Token names are in your data download, never the fingerprints.",
                  "drafts read from text and the names of your access tokens",
                  "except that records of the AI provider's use stay, no longer saying whose they were",
                  "Session tokens, access tokens, confirmation links and invite codes are stored only as fingerprints.",
                  "with that address, today's date and your timezone",
                  "Nothing else that identifies you is sent (not your name, email address or account)",
                  "Logr reads no LinkedIn pages and none whose site asks automated programs to stay away"):
        assert words in privacy, words
    # whether it is on, and who it goes to, come from the server (GET /api/site: extraction, extraction_provider)
    site_ts = (WEB / "lib" / "site.ts").read_text()
    assert "<ExtractionState />" in privacy and "extraction: boolean" in site_ts
    section = privacy.split("<strong>An AI (LLM) provider</strong>", 1)[1].split("</li>", 1)[0]
    assert "PHASE 10" not in section  # Phase 10.1 (a) filled it in
    assert "This server sends it to <ExtractionProvider />." in section and "extraction_provider" in site_ts
    assert "Logr itself keeps only a fingerprint (hash) of the text and the draft read from it, never the text." \
        in section
    assert "<ForOperator> name the company behind that address" in section  # the country and their terms
    legal = text("components/Legal.tsx")
    for words in ("OpenRouter (",
                  "Logr asks OpenRouter to use only hosts that don't keep or train on what they are sent",
                  "a model server that the operator runs on their own network, so the text doesn't leave it",
                  "reading text is off on this server"):
        assert words in legal, words
    # and what OpenRouter is promised there is what Logr asks it for
    from logr.llmconfig import load
    assert load({"LOGR_LLM_PROVIDER": "openrouter", "LOGR_LLM_API_KEY": "k", "LOGR_LLM_MODEL": "m"}
                ).extra_body["provider"]["data_collection"] == "deny"


def test_forwarded_email_tokens_and_the_extension_are_described(privacy):
    # Phase 10.2 (c): what a token can do, whose mail is read, what the mailbox and
    # the logs keep, and what the extension keeps in the browser
    from logr import apitokens, logging_config, mailingest
    assert apitokens.TOKEN_ROUTES == {("GET", "/api/me"), ("POST", "/api/ingest"), ("GET", "/api/ingest/drafts"),
                                      ("GET", "/api/ingest/drafts/{draft_id}")}
    assert "confirmed_at IS NOT NULL" in inspect.getsource(mailingest.senders)
    assert "\\Deleted" in inspect.getsource(mailingest._done)
    assert "logr_pat_" in logging_config.SECRET_WORDS.pattern
    ext = Path(__file__).resolve().parents[1] / "extension"
    assert "chrome.storage.local" in (ext / "options.js").read_text()
    assert "localStorage" not in "".join(p.read_text() for p in ext.glob("*.js"))
    for words in ("A token can only send text or a page to Logr, read the drafts that makes and see who it belongs to",
                  "it can't read your tracked hackathons, change your settings or delete anything",
                  "Logr reads only mail sent from one of your confirmed email addresses",
                  "Attachments are never read, and each email is deleted from the server's mailbox once it has "
                  "been read",
                  "and so are access tokens and the secret part of your forwarding address",
                  "<strong>The browser extension.</strong>",
                  "<code>chrome.storage.local</code>), and nothing else",
                  "on LinkedIn it sends only text you selected, never the page's address",
                  "It has no analytics and sends nothing anywhere but your Logr server"):
        assert words in privacy, words
