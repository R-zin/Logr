# Sources: what Logr reads, what it keeps, and permission

Logr lists hackathons from other sites. This page says, for each source, what
Logr fetches, how often, what it stores, what the site's terms say, and whether
the site has agreed. It also has a draft permission request and the takedown
procedure. It is for whoever runs a Logr server: **you** are the one making
requests to these sites, and you are the one who should ask them.

## How Logr fetches (every source)

- **How often:** one sync every 6 hours by default (`logr serve` / `logr
  daemon`; `DEFAULT_SYNC_EVERY` in `logr/scheduler.py`), plus any `logr sync`
  or admin "Sync now". One sync serves every user of the server: users' visits
  never cause a request to a source.
- **How politely** (`logr/http.py`): at least 0.5 s between requests; at most
  30 listing pages per source per sync; on 429 or 5xx it waits (honouring
  `Retry-After`, up to 30 s) and retries at most 3 times. Every request says who
  it is: `User-Agent: Logr/0.1 (hackathon deadline tracker; +https://github.com/r-zin/logr)`.
- **Detail pages** (Devpost and Unstop only): for open listings whose cached
  dates are older than 12 hours, soonest deadline first, at most 150 per source
  per sync. Logr keeps only the dates it reads there.
- **Public data only.** No login, no cookies, no getting around bot checks.
  The endpoints are the ones the sites' own pages load, or (MLH, HackQuest) the
  pages themselves as the server renders them. Logr never fetches a path the
  site's robots.txt disallows (HackQuest disallows `/api/`, so Logr reads only
  its `/hackathons` page).

## What Logr stores (every source)

**Facts and a link back, never copied prose.** For each listing: title,
link to the source page, organiser name, mode and place, prize (as written,
e.g. "₹250,000"), number of participants, team size, themes, registration,
submission and event dates, round names and dates, and which of those dates
are approximate. Logr also keeps when it first and last saw the listing and a
history of date changes. It never stores descriptions, rules, FAQs, sponsor
text or anyone's contact details.

Since Phase 8.1 it also keeps these facts where a source gives them: the kind
of event (hackathon, ideathon, quiz, case study), who may enter (students only,
stage of study, age range, invite only), the entry fee, the city, region and
country, the organiser's time zone, the prizes one by one, the submission and
project-gallery links, and whether winners are announced. A few of these are
the source's own short words: an eligibility label (Unstop's filter names,
or Devpost's statement of who is invited to an invite-only event), a prize's
name and its non-cash reward. The model keeps each as one line of at most 200
characters, and so every text field copied from a source: title, organiser,
place, prize, each theme (at most 20 kept) and each round's name. A fact the
source doesn't send stays unknown; Logr never guesses one.

**One odd event never stops a source.** A value of an unexpected type or out of
range becomes unknown (a country that isn't an ISO code, a number too large, a
date at either end of the calendar, a time zone the machine doesn't know; an
old zone name such as `Canada/Pacific` is stored by its current one). An event
that still can't be read is skipped: the connectors read events one at a time
(`sources.base.each_event`), log a warning naming only the source and the
event's id, and `logr sync` reports how many were skipped. If every event is
skipped, the sync fetched nothing and the admins get the usual "returned
nothing" alert. HackerEarth's feed often has no hackathon at all, so for it an
empty result is normal and the alert comes instead when the feed itself is
empty or unreadable (a failed sync).

**Size:** Logr reads at most 10 MB of any one response (`logr.http.MAX_RESPONSE_BYTES`;
the largest real page is a few hundred KB); a larger one fails that source's sync.
Pages are scanned in linear time: no pattern that rescans the page from every tag.

`tests/test_facts_only.py` enforces this: it runs every recorded fixture,
with long text planted in each source's description-like fields, through the
real sync, and fails if anything longer than 200 characters, any multi-line
text, or any field outside the allow-list reaches the database.

**Images:** listings carry an image address (the source's banner or logo), but
the API returns it as `null` and the dashboard shows no listing images, because
no source has agreed to hotlinking. To allow it for a source that agrees, set
`images_allowed = True` on its connector class (`logr/sources/<source>.py`).

**Organiser names:** on Luma the organiser is the event's host, which can be a
person's name. It's shown as the source shows it; a person can ask for it to be removed
(see Takedown).

Untracked listings that a source stops showing are kept for a year after they
disappear (`retention.LISTING_DAYS`); their cached details for 30 days
(`retention.ENRICH_DAYS`). The prune after every scheduled sync (or `logr
prune`) deletes older ones.

## Per source

Status is the state of permission. **Nobody has been asked yet.** Terms were
read on 2026-12-04; they change, so read them again before you ask.

| Source | What Logr reads | Fields it fills | Image field (not shown) | Terms | Status |
|---|---|---|---|---|---|
| **Devpost** | `GET https://devpost.com/api/hackathons?status[]=open&status[]=upcoming&page=N` (9 per page). Detail: each open hackathon's `<url>/details/dates` page (an HTML table of periods). | title, url, organizer, mode, location, themes, prize, participants, starts_at, submission_deadline; rounds from the dates page. Model v3: kind, eligibility (`invite_only`, and for invite-only events the statement of who is invited), winners_announced, links (submission, gallery). Invite-only events are kept and flagged | `thumbnail_url` | [Terms of Service](https://info.devpost.com/terms) (updated 5 Dec 2025). Section 4 forbids using "automated software, devices, scripts robots" to access, scrape or crawl the site; section 7(A) forbids copying or using "Devpost Content" without express written consent. | not yet asked |
| **Devfolio** | `POST https://api.devfolio.co/api/search/hackathons` with `{"type": "application_open" \| "upcoming", "from", "size": 50}`. No detail requests. | title, url, mode, location, themes, prize, participants, team_size_max, registration_opens_at, registration_closes_at, starts_at, ends_at, submission_deadline (= ends_at, approximate). Model v3: kind (`type`), event_tz (`timezone`), place (city, state, country), prizes by name. Not sent: sponsor names, whether applications are reviewed | `cover_img` | [Terms of Use](https://devfolio.co/terms-of-use). Nothing about automated access or reuse; users must not disrupt access to the platform. | not yet asked |
| **Unstop** | `GET https://unstop.com/api/public/opportunity/search-result?opportunity=hackathons&oppstatus=open&page=N&per_page=30`. Detail: `GET https://unstop.com/api/public/competition/<id>` for round dates. | title, url, organizer, mode, location, themes, prize, participants, team_size_min, team_size_max, registration_opens_at, registration_closes_at, ends_at; rounds from the detail call. Model v3: kind (`subtype`), eligibility (`filters` of type eligible, `regnRequirements.eligibility` sectors), entry fee (`isPaid`, `payment_services`, rupees), prizes per rank (`prizes[]`), place (`address_with_country_logo`). Not sent: a time zone (only UTC offsets) | `logoUrl2` | Not found: the site's legal pages need a browser with JavaScript and cookies. Read them from the site's footer before asking. | not yet asked |
| **Hack2skill** | `GET https://hack2skill.com/api/v1/innovator/public/event/list?page=1&records=100` (returns every event at once). Event pages only for round checks (below). | title, url, organizer, mode, themes, team_size_min, team_size_max, registration_opens_at, registration_closes_at. Model v3: participants (`tags.registrations`), eligibility age range (`tags.age`), entry fee when `tags.ticket` is "FREE". Not sent: place, time zone, kind, prize breakdown | `thumbnail` | Not found: the site needs JavaScript. Read the terms from its footer before asking. | not yet asked |
| **Luma** | `GET https://api.lu.ma/discover/get-paginated-events?query=hackathon\|buildathon&pagination_limit=50`, once globally and once per place in `LOGR_LUMA_NEAR` / the `luma_near` pref. Keeps only titles that look like hackathons. No detail requests. | title, url, organizer (the host, can be a person), mode, location, participants, starts_at, ends_at, registration_closes_at (= starts_at, approximate). Model v3: event_tz (`timezone`), place (`geo_address_info` city, region, country code) for in-person events | `cover_url` | [Terms of Use](https://luma.com/terms). Users must not "access the Service by any means other than our publicly supported interfaces" (this endpoint is the website's own, not Luma's documented API, which needs a Luma Plus key and covers only your own calendars), must not reproduce or republish "Site Content", and must not download or republish images. | not yet asked |

### Sources that start off

These four connectors are built and tested but **off unless `LOGR_SOURCES`
names them** (`DEFAULT_OFF` in `logr/sources/__init__.py`): with
`LOGR_SOURCES` unset, Logr sends them no request and shows none of their
listings. To turn one on, list it with the others you want, e.g.
`LOGR_SOURCES=devpost,devfolio,unstop,hack2skill,luma,hackclub`. Robots.txt was
checked for each on 2026-12-04, and the paths below are allowed.

| Source | What Logr reads | Fields it fills | Image field (not shown) | Terms | Status |
|---|---|---|---|---|---|
| **Hack Club** | `GET https://hackathons.hackclub.com/api/events/upcoming/` (one JSON list of every upcoming event, no paging). No detail requests. | title, url (the event's own website), organizer ("Hack Club" for its own events, otherwise none), kind, mode, location, place (city, region, country code, coordinates), eligibility (high school: the site lists "high school hackathons"), starts_at, ends_at, registration_closes_at (= starts_at, approximate) | `banner` (else `logo`) | Open source ([github.com/hackclub/hackathons](https://github.com/hackclub/hackathons)), a public JSON API; the host has no robots.txt. Any separate terms for the listing weren't reviewed. | off by default; not yet asked. Likely the easiest yes |
| **MLH** | `GET https://www.mlh.com/seasons/<season>/events?region=AMER\|EMEA\|APAC`, then `&upcoming_page=N` while the page says there is a next one (24 per page). The listing is the JSON in the page's `<script data-page="app">`. The season is the year the August–July season ends in. No detail requests. | title, url (MLH's event page), kind, mode, location, place (city, region, country code), themes (MLH's focus labels), eligibility (only where MLH says "… Only": the label is kept, and "Students Only" sets students-only and the level it names), starts_at, ends_at, registration_closes_at (= starts_at, approximate). A `01:11:11Z` start or `23:59:59Z` end means MLH has only the day: stored as 00:00 UTC that day, approximate | `backgroundUrl` (else `logoUrl`) | [Terms of Use](https://www.mlh.com/terms) (last updated 16 June 2021). Use of the site is granted "solely for your personal purposes and non-commercial use"; users must not "Use the Service or Site commercially", nor publish, distribute or publicly display its content "other than as necessary for your own personal non-commercial use, without our written consent". | off by default; **ask first**, and say whether your Logr is commercial |
| **HackQuest** (BuidlBox merged into it) | `GET https://www.hackquest.io/hackathons`: the server-rendered page. Its data is a React stream in the page's scripts; Logr reads the "All Hackathon" list (first 9 open hackathons) and skips "Past Hackathon". Never its `/api/`, which robots.txt disallows, so hackathons past the first 9 aren't seen. No detail requests. | title, url, organizer (the host), kind, mode (no venue: in-person events get no place), themes (tech stack), prize (summed per currency, e.g. "100,000 USDG"), participants, event_tz, registration_opens_at, registration_closes_at, starts_at (= submissions open), submission_deadline; rounds: Registration, Submission, Winners announced | `info.image` | Not yet reviewed: the terms couldn't be read automatically. Review them before turning it on. | off by default; not yet asked |
| **HackerEarth** (optional) | `GET https://www.hackerearth.com/chrome-extension/events/` (the list its browser extension reads; no paging). Keeps only `/challenges/hackathon/` entries, usually one or two; the rest are hiring and coding challenges. No detail requests. | title, url, kind, event_tz, starts_at, ends_at, submission_deadline (= ends_at, approximate) | `cover_image` (else `thumbnail`) | Not yet reviewed. | off by default; not yet asked. Low value: turn on only if wanted |

### Hack2skill round checks (Phase 10.3)

Hack2skill's list has only the registration window; the rounds are prose on
each event's page. When the LLM extractor is set up (`LOGR_LLM_*`), Logr reads
the page (the listing's link) of each Hack2skill event **someone tracks** (not
archived, not in the trash), at once and then weekly, and stops when nobody
tracks it, when the event ended more than a week ago, or when Hack2skill is
turned off (`LOGR_SOURCES`). At most 10 pages a run (`limits.ROUND_CHECKS_PER_RUN`,
the job runs hourly). Every request goes through `ingest_policy` (SSRF guard,
robots.txt, 2 MB and 10 s caps); a refusal (robots.txt, 401/403/429, a bot
check) is never worked around: the next try waits a week, then two, up to 28
days; an error waits 6 hours, doubling. The page's text goes to the configured
LLM provider (paid from the monthly budget, recorded with no user) and is not
stored; Logr keeps only the round names and dates whose name and quote it finds
in the page (`logr/rounds.py`). A round that moves raises the usual "deadline
moved" alert.

LinkedIn is in the code's list of source names, reserved for posts users add
themselves in a later phase. Logr never fetches from it.

**Read this before opening a server to the public.** Devpost's and Luma's terms,
read literally, don't allow what Logr does without their permission, and
MLH's allow only personal, non-commercial use. Until they agree, an operator
running Logr for other people should either ask first or leave them out
(`LOGR_SOURCES=devfolio,unstop,hack2skill`; MLH is already off unless named).
This is a decision for the operator, not legal advice.

## Draft permission request

Send from the address in `LOGR_CONTACT_EMAIL`, to the site's partnerships,
API or legal contact. Fill in the brackets; keep it short.

> Subject: Permission to list [Site] hackathons in Logr, a free deadline tracker
>
> Hello [Site] team,
>
> I run Logr ([LOGR_BASE_URL]), a free, open-source tool that helps students
> and developers keep track of hackathon deadlines across several sites. I'd
> like your permission to include hackathons listed on [Site].
>
> What it would do:
> - Read your public hackathon listing ([endpoint]) a few times a day, every 6
>   hours by default. One sync serves all of Logr's users; their visits never
>   reach your servers. Requests are spaced out and identify Logr in the
>   User-Agent.
> - Keep only facts (title, dates, mode, place, prize, team size, themes) and
>   a link to the hackathon's page on [Site]. Every listing links back to you,
>   and registration happens on your site. Logr copies no descriptions and shows
>   no images unless you allow it.
> - Stop at once if you ask, and delete what it holds.
>
> Is this acceptable? If you have an official API or feed, or conditions
> (rate, attribution, logo use), I'm glad to follow them.
>
> Thank you,
> [Name], [LOGR_OPERATOR_NAME]

When a site answers, record it here: change the Status column to "allowed
(date, conditions)" or "refused (date)", keep the email, and if images are
allowed, set `images_allowed = True` on that connector.

## Takedown: when a source asks Logr to stop

The contact page (`/contact/`) tells sites to write to `LOGR_CONTACT_EMAIL`.
When one does:

1. **Turn it off.** Set `LOGR_SOURCES` to the other sources, e.g.
   `LOGR_SOURCES=devfolio,unstop,hack2skill,luma`, and restart Logr. (`none`
   turns every source off. A misspelled name stops start-up with a message, so
   nothing is turned off by accident.)
2. **What happens at once:** no more requests to the site (the scheduler,
   `logr sync` and `logr check-sources` skip it); its listings vanish from
   every public list, search and calendar on the API and CLI; `GET
   /api/hackathons/<uid>` returns 404 for them; a hackathon also listed on an
   enabled source shows only that source's data and link; health checks and
   sync alerts stop counting it.
3. **Delete what's stored:** run `logr prune` (or wait for the prune after the
   next scheduled sync). It deletes every listing of the turned-off source that
   no user tracks, with its date history and cached details. `logr prune
   --dry-run` shows the count first.
4. **Tracked listings:** a listing a user already tracks is kept for that user
   only (title, dates, link), so their reminders don't silently stop. If the
   source wants those gone too, delete them by hand and tell the users
   affected.
5. **Record it** in the table above ("refused (date)") and answer the sender
   saying what was done.

A person named in a listing (usually as organiser) who wants it removed is
handled the same way for that one listing: ask them to correct it on the
source if they can (Logr follows at the next sync). Logr has no per-listing
block list yet, so a row deleted by hand comes back at the next sync while the
source still shows it; if the source won't change it, the only complete fix
today is turning that source off.
