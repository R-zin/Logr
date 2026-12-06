"""logr.pagetext: a fetched page (or pasted text) as the plain text the
extractor reads, and ``cap_input``, which shortens it without losing the dates
and always says when it did. The HTML fixture is invented for these tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from logr import pagetext
from logr.pagetext import CUT, cap_input, decode, estimate_tokens, html_to_text, page_text

PAGE = (Path(__file__).parent / "fixtures" / "ingest" / "event_page.html").read_text()


@pytest.fixture(scope="module")
def text() -> str:
    return html_to_text(PAGE, base_url="https://garage.example.org/hack")


# --- HTML to text ----------------------------------------------------------------------------------


def test_scripts_styles_navigation_and_widgets_are_dropped(text):
    for gone in ("secretScriptText", "script text", "font-family", "hidden-style-text", "All events", "Log in",
                 "Copyright", "enable JavaScript", "svg label text", "Afghanistan", "template text", "app.js"):
        assert gone not in text, gone


def test_the_words_people_read_are_kept_one_block_per_line(text):
    lines = text.splitlines()
    assert "Garage Hack 2026" in lines  # the h1, &nbsp; as a space
    assert ("A 36-hour build weekend by the Robotics Club, IIT Example. Hybrid: online and on campus in Pune."
            in lines)  # inline tags and line breaks inside a paragraph collapse
    assert "Key dates" in lines
    assert "Prizes worth ₹1,50,000 & internships. Teams of 2–4." in lines  # entities decoded
    assert all(line == " ".join(line.split()) and line for line in lines)  # no stray spaces or blank lines


def test_title_and_description_lead(text):
    lines = text.splitlines()
    assert lines[0] == "Title: Garage Hack 2026 · Robotics Club"
    assert "Description: A 36-hour build weekend for students in Pune." in lines


def test_json_ld_and_time_elements_keep_their_exact_dates(text):
    ld = next(line for line in text.splitlines() if line.startswith("Structured data: "))
    data = json.loads(ld.removeprefix("Structured data: "))
    assert data["startDate"] == "2026-12-26T09:00:00+05:30" and data["@type"] == "Event"
    assert "Registration closes: 20 Dec, midnight [datetime=2026-12-20T23:59:00+05:30]" in text
    assert "Prototype submission: 27 December [datetime=2026-12-27]" in text


def test_links_show_where_they_go_once_resolved_against_the_page(text):
    assert "Register now <https://garage.example.org/register>" in text
    assert "rules <https://garage.example.org/rules>" in text
    assert html_to_text('<p><a href="/rules">rules</a></p>') == "rules"  # no page address: no guessing
    assert html_to_text('<a href="javascript:alert(1)">x</a> <a href="mailto:a@b.c">mail</a>') == "x mail"
    once = html_to_text('<p><a href="https://a.example/x">A</a></p><p><a href="https://a.example/x">A again</a></p>')
    assert once.count("https://a.example/x") == 1


def test_hidden_elements_and_unclosed_tags():
    assert html_to_text("<div hidden><p>secret</p></div><p>shown</p>") == "shown"
    assert html_to_text('<div aria-hidden="true">icon</div><p>shown</p>') == "shown"
    # an inner element with the same name doesn't end the hidden one early
    assert html_to_text("<div hidden><div>a</div><p>still hidden</p></div><p>b</p>") == "b"
    assert html_to_text("<ul><li>one<li>two</ul><p>after</p>") == "one\ntwo\nafter"
    assert html_to_text("<p>a<br>b<br/>c</p>") == "a\nb\nc"
    assert html_to_text("<table><tr><td>Round 1</td><td>10 Jan</td></tr></table>") == "Round 1 10 Jan"


def test_invisible_and_styled_characters():
    assert html_to_text("<p>Dead\u200bline:\u00a0 20\u200d Dec</p>") == "Deadline: 20 Dec"


# --- bytes to text -----------------------------------------------------------------------------------


def test_decoding_follows_the_header_then_the_page_then_utf8():
    assert decode("₹ é".encode(), "text/html; charset=utf-8") == "₹ é"
    assert decode("é".encode("latin-1"), "text/plain; charset=ISO-8859-1") == "é"
    meta = '<meta charset="windows-1252"><p>caf\xe9</p>'.encode("cp1252")
    assert "café" in decode(meta, "text/html")
    equiv = b'<meta http-equiv="Content-Type" content="text/html; charset=iso-8859-1"><p>\xe9t\xe9</p>'
    assert "été" in decode(equiv, "text/html")
    assert decode(b"\xff\xfeh\x00i\x00", None) == "hi"  # a byte-order mark
    assert decode(b"ok \xff", "text/plain; charset=no-such-codec") == "ok �"


def test_page_text_by_content_type():
    assert page_text(b"<p>Hello <b>there</b></p>", "text/html; charset=utf-8") == "Hello there"
    assert page_text(b'{"name": "Hack",\n "startDate": "2026-12-26"}', "application/json") == \
        '{"name":"Hack","startDate":"2026-12-26"}'
    assert page_text(b"Line one   \n\n\n  line two", "text/plain") == "Line one\nline two"
    assert page_text(b"<p>x</p>", "application/xhtml+xml") == "x"
    assert page_text(b"{broken", "application/json") == "{broken"


# --- cap_input -----------------------------------------------------------------------------------


FILLER = "Our community has run many events, workshops and meetups for builders of every kind."


def long_page(*inserts: tuple[int, str], lines: int = 600) -> str:
    body = [f"{FILLER} ({i})" for i in range(lines)]
    for at, line in sorted(inserts, reverse=True):
        body.insert(at, line)
    return "\n".join(["Garage Hack 2026", *body])


def test_short_text_is_untouched():
    assert cap_input("Garage Hack\nDeadline 20 Dec", 1_000) == ("Garage Hack\nDeadline 20 Dec", False)


def test_long_text_keeps_the_start_and_every_date_and_says_it_was_shortened():
    page = long_page((300, "Registration closes on 20 December 2026 at 11:59 PM IST."),
                     (301, "Venue: the main auditorium."),
                     (580, "Final round: 2 Jan 2027, 10:00 AM"))
    assert estimate_tokens(page) > 5_000
    out, truncated = cap_input(page, 1_500)
    assert truncated is True and estimate_tokens(out) <= 1_500
    lines = out.splitlines()
    assert lines[0] == "Garage Hack 2026"
    for kept in ("Registration closes on 20 December 2026 at 11:59 PM IST.", "Venue: the main auditorium.",
                 "Final round: 2 Jan 2027, 10:00 AM"):
        assert kept in lines, kept
    assert CUT in lines  # where something was left out
    # in the page's order
    order = [page.splitlines().index(line) for line in lines if line != CUT]
    assert order == sorted(order)


@pytest.mark.parametrize("line", [
    "पंजीकरण की अंतिम तिथि: 20 दिसंबर 2026",  # Hindi: the last date to register
    "Submissions due 27/12/2026",
    "Kickoff at 9:30 am",
    'Structured data: {"startDate":"2026-12-26T09:00:00+05:30"}',
    "Results [datetime=2027-01-05]",
])
def test_date_like_lines_survive_in_any_form(line):
    out, truncated = cap_input(long_page((400, line)), 800)
    assert truncated and line in out.splitlines()


def test_one_huge_line_is_cut_into_pieces_not_dropped_whole():
    page = ("word " * 60_000) + "Deadline: 20 December 2026"
    out, truncated = cap_input(page, 1_000)
    assert truncated and estimate_tokens(out) <= 1_000
    assert out.startswith("word word") and "Deadline: 20 December 2026" in out


def test_more_dates_than_fit_still_stays_within_the_budget():
    page = "\n".join(f"Round {i}: {i % 28 + 1} January 2027, 10:00 AM to 6:00 PM IST, online" for i in range(3_000))
    out, truncated = cap_input(page, 2_000)
    assert truncated and estimate_tokens(out) <= 2_000 and out.startswith("Round 0:")


def test_estimates_err_on_the_high_side():
    assert 100 <= estimate_tokens("abcd" * 100) <= 120
    assert estimate_tokens("दिसंबर" * 20) >= 120  # scripts other than Latin cost more per character
    assert estimate_tokens("") == 0


def test_a_budget_too_small_to_mean_anything_is_refused():
    with pytest.raises(ValueError):
        cap_input("x", 10)
    assert pagetext.MIN_TOKENS <= 200
