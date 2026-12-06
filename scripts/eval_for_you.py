"""Offline evaluation of the "For you" order (docs/PLAN.md 10.4).

For each personal board with at least HOLDOUT + 1 tracked hackathons: hold
out the last HOLDOUT tracked (by when they were tracked), learn the taste from
the rest (their statuses and notes as they are now, the hidden listings, the
profile), and for each held-out hackathon rank the listings that were open
when it was tracked (minus the ones already tracked by then and the hidden
ones), once by deadline and once "For you". A hit: it lands in the top K.
"Open then" is judged with today's dates for each listing.

    PYTHONPATH=src python scripts/eval_for_you.py DB          # a copy, never the live file
    PYTHONPATH=src python scripts/eval_for_you.py --synthetic  # seeded users with clear tastes

Reads the database only (``--synthetic`` writes a new file in a temp dir).
"""

from __future__ import annotations

import argparse
import random
import sqlite3
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from logr import recommend
from logr.cli import select_listings
from logr.dedupe import Listing
from logr.discovery import NotInterested
from logr.models import Hackathon, Mode, Source
from logr.scopes import Scope
from logr.searches import Filter, Preferences
from logr.store import Store
from logr.tracking import Status, Tracker

HOLDOUT, K = 10, 10


@dataclass
class Result:
    user: str
    trained_on: int
    held_out: int
    hits_for_you: int
    hits_deadline: int
    candidates: float  # listings ranked per held-out hackathon, on average


def _users(db: sqlite3.Connection) -> list[str]:
    return [r[0][2:] for r in db.execute(
        "SELECT scope_id FROM tracked WHERE scope_id LIKE 'u:%' AND deleted_at IS NULL"
        " GROUP BY scope_id HAVING COUNT(*) > ? ORDER BY scope_id", (HOLDOUT,))]


def evaluate(store: Store, *, holdout: int = HOLDOUT, k: int = K) -> list[Result]:
    records = {h.uid: h for h in store.all(include_delisted=True)}
    out = []
    for user in _users(store.db):
        tracked = sorted(Tracker(store.db, Scope.user(user)).all(include_archived=True),
                         key=lambda t: (t.added_at, t.uid))
        train, test = tracked[:-holdout], tracked[-holdout:]
        hidden = NotInterested(store.db, user).uids()
        taste = recommend.taste_of(train, records.get, hidden, Preferences(store.db, user).all())
        hits_fy = hits_dl = 0
        sizes = []
        for i, t in enumerate(test):
            known = {x.uid for x in train} | {x.uid for x in test[:i]} | hidden
            pool = [Listing(h) for uid, h in records.items() if uid not in known]
            rows = select_listings(pool, now=t.added_at, filter=Filter(include_invite_only=True))
            sizes.append(len(rows))
            by_deadline = [lst.primary.uid for lst in rows[:k]]
            for_you = [lst.primary.uid for lst in recommend.rank(rows, taste, t.added_at).rows[:k]]
            hits_dl += t.uid in by_deadline
            hits_fy += t.uid in for_you
        out.append(Result(user, len(train), len(test), hits_fy, hits_dl, sum(sizes) / max(len(sizes), 1)))
    return out


# --- synthetic users with clear tastes ----------------------------------------------------------

THEMES = ["Web3", "AI", "Climate", "Health", "Robotics", "Fintech", "Gaming", "Education"]
WORDS = {"Web3": ["Chain", "Ledger", "Token"], "AI": ["Neural", "Agent", "Model"], "Climate": ["Green", "Carbon"],
         "Health": ["Care", "Med"], "Robotics": ["Bot", "Servo"], "Fintech": ["Pay", "Ledger"],
         "Gaming": ["Pixel", "Quest"], "Education": ["Learn", "Campus"]}


def seed_synthetic(path: Path, *, users: int = 8, seed: int = 1, listings: int = 400) -> None:
    """A catalog spread over a year and ``users`` people who each mostly track
    one or two themes (and say so in their skills, for half of them)."""
    rng = random.Random(seed)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    s = Store(path)
    items = []
    for i in range(listings):
        theme = rng.choice(THEMES)
        second = rng.choice(THEMES)
        due = start + timedelta(days=rng.uniform(20, 360))
        items.append(Hackathon(source=Source.DEVPOST, source_id=f"s{i}", title=f"{rng.choice(WORDS[theme])} {i}",
                               url=f"https://devpost.example/s{i}", themes=sorted({theme, second}),
                               mode=rng.choice([Mode.ONLINE, Mode.OFFLINE]), prize=f"${rng.randint(0, 20) * 500}",
                               registration_opens_at=due - timedelta(days=40), submission_deadline=due))
    s.upsert_many(items)
    for u in range(users):
        user = f"synthetic:{u}"
        likes = rng.sample(THEMES, rng.choice([1, 2]))
        liked = [h for h in items if set(h.themes) & set(likes)]
        other = [h for h in items if not set(h.themes) & set(likes)]
        picks = rng.sample(liked, 22) + rng.sample(other, 3)
        tr = Tracker(s.db, Scope.user(user))
        for h in picks:
            assert h.submission_deadline is not None
            added = h.submission_deadline - timedelta(days=rng.uniform(1, 35))
            tr.track(h.uid, rng.choice([Status.INTERESTED, Status.REGISTERED, Status.SUBMITTED]))
            with s.db:
                s.db.execute("UPDATE tracked SET added_at = ? WHERE scope_id = ? AND uid = ?",
                             (added.isoformat(), f"u:{user}", h.uid))
        if u % 2 == 0:
            Preferences(s.db, user).set("skills", ", ".join(t.lower() for t in likes))
    s.close()


def report(results: list[Result]) -> str:
    lines = [f"{'user':<24} {'trained':>7} {'held out':>8} {'for you':>8} {'deadline':>8} {'ranked':>7}"]
    for r in results:
        lines.append(f"{r.user[:24]:<24} {r.trained_on:>7} {r.held_out:>8} {r.hits_for_you:>8} {r.hits_deadline:>8}"
                     f" {r.candidates:>7.0f}")
    n = sum(r.held_out for r in results)
    fy, dl = sum(r.hits_for_you for r in results), sum(r.hits_deadline for r in results)
    lines.append(f"hits@{K}: for you {fy}/{n}, deadline {dl}/{n} over {len(results)} user(s)" if results else
                 f"no user has more than {HOLDOUT} tracked hackathons: nothing to evaluate")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("db", nargs="?", type=Path, help="a COPY of a Logr database")
    p.add_argument("--synthetic", action="store_true", help="evaluate on seeded synthetic users instead")
    args = p.parse_args(argv)
    if args.synthetic:
        path = Path(tempfile.mkdtemp()) / "synthetic.db"
        seed_synthetic(path)
    elif args.db is None:
        p.error("give a database copy, or --synthetic")
    else:
        path = args.db
    store = Store(path)
    try:
        print(report(evaluate(store)))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
