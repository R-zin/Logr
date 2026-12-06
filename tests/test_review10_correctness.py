"""Phase 10 correctness review (agent p10cor): each test pins one defect found by
reading the code. They are EXPECTED TO FAIL on the code they were written
against (df7e460); each asserts what the plan or the code's own docstring says
should happen."""

from __future__ import annotations

import copy
import imaplib
from datetime import UTC, datetime
from email.message import EmailMessage

import httpx
from test_ingest import ALICE, TEXT, USERS, as_, client, db_path, fake  # noqa: F401 - fixtures
from test_llm import RESPONSES, Provider, custom, db, extractor, run, usage  # noqa: F401 - fixtures
from test_mail_ingest import ALICE as MAIL_ALICE
from test_mail_ingest import FakeImap, address, config, mail, poll  # noqa: F401 - fixtures
from test_mail_ingest import db as maildb  # noqa: F401 - fixture
from test_netguard import PUBLIC, resolver
from test_netguard_fetch import Site, html

from logr import ingest, ingest_policy, mailingest, pagetext, rounds
from logr.extract import Extraction, FakeExtractor, to_draft
from logr.models import Round

NOW = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)


def ex(**f) -> Extraction:
    return Extraction.model_validate({"is_hackathon": True, "reason": "r", **f})


# 1. evidence: a one-character quote is "found" ---------------------------------------------------------
def test_a_one_character_quote_is_not_evidence():
    d = to_draft(ex(title={"value": "Anything", "confidence": "high", "evidence": "a"}),
                 "Registration closes 20 December 2026", "UTC", NOW)
    assert d.fields["title"].evidence_found is False
    assert d.fields["title"].confidence == "low"


# 2. cap_input: broad words crowd the real date line out ---------------------------------------------------
def test_cap_input_keeps_the_dates_line_when_earlier_lines_only_say_registration():
    filler = ["Registration is open to everyone, register now."] * 400
    text = "\n".join([*filler, "Last date to submit: 25 Sep 2026, 22:00 IST"])
    out = pagetext.cap_input(text, 300)
    assert out.truncated
    assert "25 Sep 2026" in out.text


# 3. robots.txt bigger than 500 KiB: RFC 9309 says parse the first 500 KiB, Logr refuses the site ---------
def test_a_robots_txt_over_500_kib_is_read_as_far_as_500_kib_not_a_refusal():
    ingest_policy.clear_robots_cache()
    big = "User-agent: *\nDisallow: /private\n" + "# pad\n" * 120_000  # ~ 700 KB
    site = Site({"event.example.org/robots.txt": httpx.Response(200, text=big, headers={"Content-Type": "text/plain"}),
                 "event.example.org/hack": html()})
    page = ingest_policy.fetch_page("https://event.example.org/hack", transport=site, resolver=resolver(PUBLIC))
    assert page.ok


# 4. dedupe fingerprint ignores the timezone the dates are read in -----------------------------------------------
def test_same_text_read_in_another_timezone_is_read_again_not_returned_stale(db_path):  # noqa: F811
    import sqlite3

    from logr.store import Store
    s = Store(db_path)
    text = "Registration closes 20 December 2026 at 18:00. Zed Hack."
    e = ex(title={"value": "Zed Hack", "confidence": "high", "evidence": "Zed Hack"},
           registration_closes={"local": "2026-12-20 18:00", "tz": None, "tz_source": "unknown",
                                "evidence": "Registration closes 20 December 2026 at 18:00"})
    f = FakeExtractor({"Zed Hack": e})
    a, new_a = ingest.create(s.db, ALICE, text, source_kind="text", extractor=f, user_tz="Asia/Kolkata", now=NOW)
    b, new_b = ingest.create(s.db, ALICE, text, source_kind="text", extractor=f, user_tz="America/New_York", now=NOW)
    assert new_b, "the user changed their timezone: the dates must be read again, not returned as read in Kolkata"
    assert a.draft.values.registration_closes_at != b.draft.values.registration_closes_at
    del sqlite3


# 5. a message forwarded as an attachment has no readable body ---------------------------------------------------
def test_an_email_forwarded_as_an_attachment_is_read(maildb, config):  # noqa: F811
    inner = EmailMessage()
    inner["Subject"] = "Hackathon"
    inner.set_content("Garage Hack 2026 closes registration on 10 January 2027 at 18:00 IST. MARKER-IN-ATTACHED-MAIL")
    outer = EmailMessage()
    outer["From"], outer["To"], outer["Message-ID"] = "alice@example.com", address(maildb, MAIL_ALICE, config), "<a@x>"
    outer["Subject"] = ""
    outer.set_content("")
    outer.add_attachment(inner)
    msg = mailingest.email.message_from_bytes(outer.as_bytes(), policy=mailingest.email.policy.default)
    assert "MARKER-IN-ATTACHED-MAIL" in mailingest.body_text(msg)


# 6. a server that answers BAD to MOVE: imaplib raises, the COPY fallback is never tried -----------------------
class BadMove(FakeImap):
    def uid(self, command, *args):
        if command.upper() == "MOVE":
            raise imaplib.IMAP4.error("MOVE command error: BAD [b'Unknown command']")  # what imaplib does for BAD
        if command.upper() == "COPY":
            self.moved[int(args[0])] = args[1]
            return "OK", [b""]
        return super().uid(command, *args)


def test_a_server_without_move_falls_back_to_copy_instead_of_failing_the_message(maildb, config):  # noqa: F811
    from dataclasses import replace
    cfg = replace(config, done_folder="Logr/Done")
    imap = BadMove({5: mail(address(maildb, MAIL_ALICE, cfg))})
    rep = poll(maildb, cfg, imap)
    assert rep.failed == 0 and rep.drafts == 1


# 7. source_url with credentials is accepted, stored and sent to the provider --------------------------------
def test_a_source_url_with_a_password_is_refused(client, fake):  # noqa: F811
    r = client.post("/api/ingest", headers=as_("alice"),
                    json={"text": TEXT, "source_url": "https://alice:hunter2@intranet.example.org/p?token=abc"})
    assert r.status_code in (400, 422), r.text


# 8. no `usage` in the answer: the request is counted as free although prices are set ----------------------------
def test_an_answer_without_usage_is_still_counted_by_the_prices(db):  # noqa: F811
    reply = copy.deepcopy(RESPONSES["openrouter_json_schema"])
    reply["body"].pop("usage", None)
    p = Provider(reply)
    cfg = custom(LOGR_LLM_PRICE_IN_PER_M="10", LOGR_LLM_PRICE_OUT_PER_M="10")
    run(extractor(db, cfg, p), user_id=None)
    assert usage(db)[0]["cost_usd"] > 0


# 9. rounds.merge: a round reworded AND moved leaves the stale one beside the new one -------------------------
def test_a_round_that_is_reworded_and_moved_does_not_leave_a_stale_copy():
    d1, d2 = datetime(2027, 1, 10, tzinfo=UTC), datetime(2027, 2, 10, tzinfo=UTC)
    old = [Round(name="Idea Submission", ends_at=d1)]
    new = [Round(name="Idea Round Deadline", ends_at=d2)]
    merged = rounds.merge(old, new)
    assert [r.ends_at for r in merged] == [d2]
