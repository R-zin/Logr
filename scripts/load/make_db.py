"""Build a synthetic database for the load test (docs/PERFORMANCE.md).

    PYTHONPATH=src python scripts/load/make_db.py load.db [--listings 1000] [--users 200] [--tracked 50]

Writes ``load.db`` and ``load.db.users.json`` (user ids and session tokens for
the k6 scripts, so they can send signed-in requests to a server running with
``LOGR_AUTH=oauth``). Nothing here touches the network.

The listings look like the real catalog: five sources with their own habits
(Devpost publishes submission deadlines, Unstop round timelines and rupee
prizes, Luma only event starts with an approximate registration close), most
open and some closed or delisted, a few with moved dates. About one event in
eight is also listed on a second source with the same name and dates, so
cross-source dedupe has real merging to do. Every user (and the local user)
tracks ``--tracked`` hackathons with history, teammates, to-dos and notes;
some have a default saved search, which changes what an unfiltered request
returns for them.

The data is random but repeatable (``--seed``), and dates are relative to the
moment the script runs, so build it shortly before a run.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from logr import accounts
from logr.dedupe import group
from logr.models import Hackathon, Mode, Round, Source
from logr.scopes import Scope
from logr.searches import Filter, Preferences, SavedSearches
from logr.store import Store
from logr.tracking import Status, Tracker

SOURCES = [Source.DEVPOST, Source.DEVFOLIO, Source.UNSTOP, Source.HACK2SKILL, Source.LUMA]
SOURCE_WEIGHTS = [30, 20, 25, 10, 15]
URLS = {
    Source.DEVPOST: "https://{slug}.devpost.com/",
    Source.DEVFOLIO: "https://{slug}.devfolio.co/",
    Source.UNSTOP: "https://unstop.com/hackathons/{slug}-{n}",
    Source.HACK2SKILL: "https://hack2skill.com/event/{slug}",
    Source.LUMA: "https://lu.ma/{slug}",
}
SYLLABLES = ["zen", "tri", "quo", "ra", "vex", "lo", "mi", "kar", "nu", "sol", "ty", "bri", "dax", "el", "or",
             "pha", "ri", "sen", "ka", "vo", "lu", "ne", "xi", "ga", "do", "ter", "mo", "fa", "jin", "qua"]
TOPICS = ["AI", "Web3", "Fintech", "Health", "Climate", "EdTech", "Open Innovation", "Blockchain", "IoT",
          "Gaming", "Cybersecurity", "AR/VR", "Agents", "Robotics", "Space", "Social Good"]
KINDS = ["Hackathon", "Hack", "Buildathon", "Challenge", "Sprint", "Jam", "Summit Hackathon", "Codefest"]
CITIES = ["Bengaluru", "Bangalore, Karnataka", "Mumbai", "New Delhi", "Hyderabad", "Pune", "Chennai", "Kolkata",
          "San Francisco", "New York", "London", "Berlin", "Singapore", "Toronto", "Dubai"]
ORGS = ["Google Developer Groups", "Microsoft Learn", "IIT Bombay", "IIIT Hyderabad", "MLH", "Polygon Labs",
        "AWS Community", "NASSCOM", "Ethereum Foundation", "Smart India", "Startup India", "OpenAI Devs", None]
PRIZES = ["$5,000", "$10,000 in prizes", "$1,500", "₹2,50,000", "₹50,000", "₹10 Lakh", "€3,000", "£2,000",
          "$25,000", "Swag and internships", None, None]
UNSTOP_ROUNDS = ["Idea Submission", "Prototype Round", "Grand Finale"]
STATUSES = list(Status)


def _brand(rng: random.Random, used: set[str]) -> str:
    """A made-up name ("Zentrix"), unique per event so unrelated titles don't merge."""
    while True:
        b = "".join(rng.choice(SYLLABLES) for _ in range(rng.choice((2, 3)))).capitalize()
        if b not in used:
            used.add(b)
            return b


def _event(rng: random.Random, n: int, src: Source, title: str, anchor: datetime) -> Hackathon:
    """One listing of an event whose main date is ``anchor``, shaped like ``src`` publishes it."""
    slug = title.lower().replace(" ", "-").replace("/", "")
    mode = rng.choice([Mode.ONLINE, Mode.ONLINE, Mode.OFFLINE, Mode.HYBRID])
    if src is Source.LUMA:
        mode = Mode.OFFLINE
    location = rng.choice(CITIES) if mode is not Mode.ONLINE else None
    common = dict(source=src, source_id=f"{slug}-{n}", title=title, url=URLS[src].format(slug=slug, n=n),
                  organizer=rng.choice(ORGS), mode=mode, location=location,
                  themes=rng.sample(TOPICS, rng.randint(0, 3)), prize=rng.choice(PRIZES),
                  participants=rng.choice([None, rng.randint(20, 5000)]),
                  image_url=f"https://img.example/{slug}.png" if rng.random() < 0.6 else None)
    starts = anchor + timedelta(days=rng.randint(1, 10), hours=rng.randint(0, 12))
    ends = starts + timedelta(days=rng.randint(1, 3))
    if src is Source.DEVPOST:
        approx = ["starts_at", "ends_at"] if rng.random() < 0.3 else []
        return Hackathon(**common, submission_deadline=anchor, starts_at=starts - timedelta(days=20),
                         ends_at=anchor, approx_fields=approx)
    if src is Source.LUMA:
        # Luma publishes when it starts; registration closing then is our guess
        return Hackathon(**common, registration_closes_at=anchor, starts_at=anchor,
                         ends_at=anchor + timedelta(hours=rng.randint(4, 48)),
                         approx_fields=["registration_closes_at"])
    rounds: list[Round] = []
    if src is Source.UNSTOP or (src is Source.HACK2SKILL and rng.random() < 0.5):
        t = anchor
        for name in UNSTOP_ROUNDS[: rng.randint(1, 3)]:
            rounds.append(Round(name=name, starts_at=t, ends_at=t + timedelta(days=rng.randint(2, 7))))
            t = t + timedelta(days=rng.randint(8, 15))
    lo = rng.randint(1, 2)
    return Hackathon(**common, registration_opens_at=anchor - timedelta(days=30), registration_closes_at=anchor,
                     starts_at=starts, ends_at=ends, rounds=rounds, team_size_min=lo,
                     team_size_max=lo + rng.randint(0, 4))


def _twin_title(rng: random.Random, title: str) -> str:
    """How another platform writes the same name: case, a year, "The"."""
    return rng.choice([title.upper(), f"{title} 2026", f"The {title}", title])


def make_listings(rng: random.Random, now: datetime, count: int) -> tuple[list[Hackathon], int]:
    """``count`` listings; returns them and how many are cross-source twins."""
    used: set[str] = set()
    items: list[Hackathon] = []
    twins = n = 0
    while len(items) < count:
        n += 1
        src = rng.choices(SOURCES, SOURCE_WEIGHTS)[0]
        title = f"{_brand(rng, used)} {rng.choice(TOPICS)} {rng.choice(KINDS)}"
        closed = rng.random() < 0.15
        anchor = (now - timedelta(days=rng.uniform(1, 60)) if closed
                  else now + timedelta(days=rng.uniform(0.05, 75)))
        anchor = anchor.replace(second=0, microsecond=0)
        items.append(_event(rng, n, src, title, anchor))
        if len(items) < count and rng.random() < 0.13:
            other = rng.choice([s for s in SOURCES if s is not src])
            # the same moment, give or take a few hours (time zones, rounding)
            shift = timedelta(hours=rng.choice((0, 0, 1, -3, 5)))
            twin = _event(rng, n, other, _twin_title(rng, title), anchor + shift)
            if twin.starts_at and items[-1].starts_at:
                twin = twin.model_copy(update={"starts_at": items[-1].starts_at + shift})
            items.append(twin)
            twins += 1
    return items, twins


def track_for(rng: random.Random, store: Store, user_id: str, uids: list[str], k: int, now: datetime) -> None:
    tr = Tracker(store.db, Scope.user(user_id))
    for uid in rng.sample(uids, k):
        tr.track(uid, Status.INTERESTED)
        for _ in range(rng.randint(0, 2)):
            tr.set_status(uid, rng.choice(STATUSES))
        for _ in range(rng.randint(0, 3)):
            tr.add_member(uid, rng.choice(["Asha", "Ben", "Chen", "Dev", "Eli", "Farah", "Gita", "Hiro"]))
        for i in range(rng.randint(0, 3)):
            due = now + timedelta(days=rng.uniform(-3, 30)) if rng.random() < 0.7 else None
            tr.add_todo(uid, rng.choice(["deck", "demo video", "README", "pitch", "deploy"]) + f" {i}", due)
        if rng.random() < 0.3:
            tr.append_note(uid, "talked to the organizers about the theme")
        if rng.random() < 0.2:
            tr.set_repo(uid, f"https://github.com/example/{uid.replace(':', '-')}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("db", type=Path)
    ap.add_argument("--listings", type=int, default=1000)
    ap.add_argument("--users", type=int, default=200)
    ap.add_argument("--tracked", type=int, default=50, help="hackathons each user tracks")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args(argv)
    if args.db.exists():
        print(f"error: {args.db} exists; pick a new path", file=sys.stderr)
        return 2

    rng = random.Random(args.seed)
    now = datetime.now(UTC)
    items, twins = make_listings(rng, now, args.listings)
    store = Store(args.db)
    store.db.execute("PRAGMA synchronous=OFF")  # a scratch database: build it fast
    store.upsert_many(items)
    # some organizers moved a date since: date_changes history, as after real syncs
    moved = [h.model_copy(update={"registration_closes_at": h.registration_closes_at + timedelta(days=3)})
             for h in rng.sample(items, len(items) // 20) if h.registration_closes_at]
    store.upsert_many(moved)
    for h in rng.sample(items, len(items) // 3):  # detail pages already fetched
        store.save_enrichment(h.uid, {"prize": h.prize} if h.prize else None)
    # ~4% gone from their source (delisted), as after three syncs without them
    gone = {h.uid for h in rng.sample(items, len(items) // 25)}
    for src in SOURCES:
        store.mark_seen(src, {h.uid for h in items if h.source is src and h.uid not in gone}, delist_after=1)

    uids = [h.uid for h in items if h.uid not in gone]
    users = [{"id": "local", "token": None}]
    track_for(rng, store, "local", uids, min(args.tracked, len(uids)), now)
    for i in range(args.users):
        uid = f"github:{100000 + i}"
        with store.db:
            store.db.execute("INSERT INTO users (id, provider, login, name, avatar_url, created_at, last_login_at)"
                             " VALUES (?,?,?,?,NULL,?,?)", (uid, "github", f"user{i}", f"User {i}",
                                                           accounts.iso(now), accounts.iso(now)))
        track_for(rng, store, uid, uids, min(args.tracked, len(uids)), now)
        if rng.random() < 0.2:  # their dashboard opens on a saved search
            SavedSearches(store.db, uid).save("mine", Filter(modes=[Mode.ONLINE], within_days=30))
            Preferences(store.db, uid).set("default_search", "mine")
        if rng.random() < 0.5:
            Preferences(store.db, uid).set("tz", rng.choice(["Asia/Kolkata", "America/New_York", "Europe/Berlin"]))
        users.append({"id": uid, "token": accounts.start_session(store.db, uid, "k6 load test")})
    merged = len(group(store.all()))
    open_now = len(store.all())
    store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.close()
    out = Path(f"{args.db}.users.json")
    out.write_text(json.dumps({"users": users}, indent=1))
    print(f"{args.db}: {len(items)} listings ({twins} cross-source twins, {len(gone)} delisted, "
          f"{len(moved)} with moved dates); {open_now} listed show as {merged} after dedupe; "
          f"{args.users} users + local tracking {args.tracked} each; sessions in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
