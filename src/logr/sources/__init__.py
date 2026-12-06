from logr.models import Source
from logr.sources.base import Connector
from logr.sources.devfolio import DevfolioConnector
from logr.sources.devpost import DevpostConnector
from logr.sources.hack2skill import Hack2skillConnector
from logr.sources.hackclub import HackClubConnector
from logr.sources.hackerearth import HackerEarthConnector
from logr.sources.hackquest import HackQuestConnector
from logr.sources.luma import LumaConnector
from logr.sources.mlh import MLHConnector
from logr.sources.unstop import UnstopConnector

# LinkedIn is intentionally absent: it has no public listings API and its terms
# forbid scraping. It arrives in Phase 6 as user-submitted posts.
CONNECTORS: dict[Source, type[Connector]] = {
    Source.DEVPOST: DevpostConnector,
    Source.DEVFOLIO: DevfolioConnector,
    Source.UNSTOP: UnstopConnector,
    Source.HACK2SKILL: Hack2skillConnector,
    Source.LUMA: LumaConnector,
    # Phase 8.5: registered, but off unless LOGR_SOURCES names them (DEFAULT_OFF below)
    Source.HACKCLUB: HackClubConnector,
    Source.MLH: MLHConnector,
    Source.HACKQUEST: HackQuestConnector,
    Source.HACKEREARTH: HackerEarthConnector,
}

# Connectors left off unless LOGR_SOURCES names them: their owners' permission
# is pending (docs/SOURCES.md, PLAN.md 1.5). Registering one in CONNECTORS
# doesn't turn it on.
DEFAULT_OFF: frozenset[Source] = frozenset({Source.MLH, Source.HACKCLUB, Source.HACKQUEST, Source.HACKEREARTH})


def images_allowed(source: Source) -> bool:
    """May Logr show this source's banner images (``Connector.images_allowed``)?"""
    conn = CONNECTORS.get(source)
    return conn is not None and conn.images_allowed


__all__ = ["CONNECTORS", "DEFAULT_OFF", "Connector", "images_allowed"]
