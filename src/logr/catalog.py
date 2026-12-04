"""The listings cache: merged listing sets kept in memory between requests.

Building what ``GET /api/hackathons`` shows means parsing every stored record
and running cross-source dedupe over them: about 80 ms of CPU for 1,000
listings, on every request. Listings only change when a sync writes them, a
few times a day, so ``ListingsCache`` keeps each merged set and rebuilds it
only after the catalog has changed.

Knowing when it changed: the web server and the scheduler (``logr daemon``) are
different processes, and each request opens its own SQLite connection, so
neither an in-process signal nor ``PRAGMA data_version`` (per connection) can
tell. Instead every write that could change a set bumps ``catalog_version`` in
the writer's own transaction (triggers, migration 5), and a request reads that
one row (``Store.catalog_version``). A cached set is used only while the number
is the one it was built at, so a request never gets a set older than the
version it read, whichever process wrote last.

What's cached is the same for everyone: records and their groups. Per-user
data (tracked flags, saved searches, preferences, timezone) is applied on top
by each request (``api.deps.View``) and never stored here. The cached objects
are shared between threads: treat them as read-only. Filtering and sorting
make new lists; nothing in the API changes a Hackathon or a Listing in place.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from logr.dedupe import Listing, group
from logr.models import Hackathon, Source
from logr.store import Store

# Which set: the sources asked for (None: all) and whether delisted ones count.
Key = tuple[frozenset[Source] | None, bool]


def key(sources: Iterable[Source] | None, include_delisted: bool) -> Key:
    return (frozenset(sources) if sources else None, bool(include_delisted))


@dataclass(frozen=True)
class Listings:
    """One merged set: the records one ``Store.all`` call returns, in its
    order, and their cross-source groups (``dedupe.group``)."""

    records: tuple[Hackathon, ...]
    groups: tuple[Listing, ...]
    by_uid: Mapping[str, Listing]  # every record's uid -> its group
    # Phase 8.3: uid -> when Logr first saw it ("newest", "new since last visit")
    # (a factory: before 3.12 a mappingproxy is unhashable, so not a dataclass default)
    first_seen: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


def load_listings(store: Store, sources: frozenset[Source] | None = None,
                  include_delisted: bool = False) -> Listings:
    """The one place the API reads listings from the database: the store's
    listing query, merged. The cache keeps what this returns and the uncached
    path calls it directly, so both see the same rows; a filter that hides
    listings (a source switched off) belongs in ``Store.all`` or here."""
    records = tuple(store.all(sorted(sources) if sources else None, include_delisted=include_delisted))
    groups = tuple(group(list(records)))
    seen = store.first_seen()
    return Listings(records, groups, MappingProxyType({h.uid: lst for lst in groups for h in lst.all}),
                    MappingProxyType({h.uid: seen[h.uid] for h in records if h.uid in seen}))


class ListingsCache:
    """Merged sets for the current catalog version, a few keys at most (most
    requests use one or two: no source filter, with or without delisted).

    Thread safety: lookups and installs hold ``_lock``; builds run one at a
    time under ``_building``, so the requests that arrive together after a sync
    wait for one rebuild instead of each doing their own."""

    def __init__(self, max_sets: int = 16) -> None:
        self.max_sets = max_sets
        self.builds = 0  # sets built so far (tests and diagnostics)
        self._lock = threading.Lock()
        self._building = threading.Lock()
        self._version: int | None = None
        # keyed by (k, the store's enabled sources): LOGR_SOURCES is part of what a set holds
        self._sets: OrderedDict[tuple[Key, frozenset[Source]], Listings] = OrderedDict()

    def get(self, store: Store, k: Key, version: int) -> Listings:
        """The set for ``k`` as of ``version`` (``store.catalog_version()``,
        read by the caller) or newer."""
        full = (k, store.enabled)
        hit = self._lookup(full, version)
        if hit is not None:
            return hit
        with self._building:
            # Read again: another thread may have rebuilt while we waited, and a
            # write may have landed since the caller looked.
            current = store.catalog_version()
            hit = self._lookup(full, current)
            if hit is not None:
                return hit
            # The version is read before the rows, so the set is at least that
            # new; a write landing in between only causes one extra rebuild.
            built = load_listings(store, *k)
            with self._lock:
                if self._version != current:
                    self._sets.clear()
                    self._version = current
                self._sets[full] = built
                while len(self._sets) > self.max_sets:
                    self._sets.popitem(last=False)
                self.builds += 1
            return built

    def _lookup(self, k: tuple[Key, frozenset[Source]], version: int) -> Listings | None:
        with self._lock:
            if self._version != version:
                return None
            hit = self._sets.get(k)
            if hit is not None:
                self._sets.move_to_end(k)
            return hit
