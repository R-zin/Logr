# Sources: what Logr reads, and how politely

This page records how Logr gets its data from each platform, what each site's `robots.txt` says about it (checked 29 Nov 2026), and the practices Logr follows. It is an engineering record, not legal advice. Before running Logr as a public service, read each platform's current terms yourself.

## What Logr does everywhere
- **Public data only.** Logr reads public, unauthenticated endpoints, the ones each site's own pages call. It never signs in, never uses anyone's account, and never sends a browser user agent.
- **Honest user agent.** Every request says `Logr/0.1 (hackathon deadline tracker; +https://github.com/r-zin/logr)`, so a site can identify and contact or block it.
- **Gentle pacing.** Requests are spaced at least 0.5 s apart (1 s in the weekly live checks). 429 and 5xx responses are retried with backoff and respect `Retry-After`.
- **Bounded requests.** Each sync may send at most 400 requests to any one site, counting retries and grouping subdomains (`budget_per_site`). Detail pages are fetched only for open listings, at most 150 per source per sync, and cached for 12 hours.
- **Infrequent.** The scheduler syncs every 6 hours.
- **No personal data.** Logr stores hackathon listings. Participant lists that some endpoints return, such as Devfolio's `participants_details`, are not kept.

## Per source

| Source | Endpoints Logr reads | robots.txt (`User-agent: *`) | Notes |
|---|---|---|---|
| Devpost | `devpost.com/api/hackathons`, `<hackathon>.devpost.com/details/dates` | `Disallow:` (empty, so everything is allowed) | Detail pages need `Accept: */*`; see the ROADMAP Phase 2 notes. |
| Devfolio | `api.devfolio.co/api/search/hackathons` | `Disallow:` (empty) | The listing endpoint is all Logr needs. |
| Unstop | `unstop.com/api/public/opportunity/search-result`, `unstop.com/api/public/competition/<id>` | `Allow: /api/public/*`, alongside `Disallow: /api/*` | The more specific `Allow` covers exactly the paths Logr uses. |
| Hack2skill | `hack2skill.com/api/v1/innovator/public/event/list` | `Allow: /`; only dashboards and error pages are disallowed | The event-detail API needs a login, so Logr doesn't use it. Dates come from the public list, or from text you paste (`logr add --attach`). |
| Luma | `api.lu.ma/discover/get-paginated-events` | Only `/insights/` is disallowed | Luma's official API (Luma Plus) only covers calendars you manage. |
| LinkedIn | **nothing** | `Disallow: /` | LinkedIn's terms forbid scraping, and its pages need a sign-in. Logr never fetches a LinkedIn URL, even when you give one. You paste a post's text instead (`logr add`, or Add in the dashboard), and the link is only stored. |

## Hand-added hackathons (Phase 6)
- **What gets fetched.** When you give `logr add` (or the dashboard) a non-LinkedIn link, Logr fetches that one page, once, because you asked for it. Pasted text isn't fetched from anywhere.
- **What the AI receives.** Pasted text and fetched pages are sent to Anthropic's API for extraction, and nothing else is sent. The text is treated as data, never as instructions.
- **Validation.** A date the model returns is kept only if its source quote appears verbatim in the text.
- **Cost control.** Each user gets 30 AI reads per hour.

## When a source changes
`tests/live/` checks every real endpoint. CI runs it every Monday (`.github/workflows/live.yml`), and you can run it any time with `LOGR_LIVE=1 pytest tests/live`. Between those runs, the scheduler's health alerts catch a source that errors or suddenly returns nothing (Phase 5).
