"""The portfolio (Phase 9.5, signed in): GET /api/portfolio, the data the Stats
page and ``logr portfolio`` show (``logr.portfolio``).

Per board, like the Stats page: your own, or with ``?workspace_id=`` a
workspace's (any member may read it; ``deps.tracking_scope`` decides, so a
workspace you can't see is the same 404 as on every tracking route). A team
that entered together has its results on the workspace's board."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Response

from logr import portfolio

from .deps import TrackingScope, UserViewDep
from .schemas import PortfolioOut

router = APIRouter()


@router.get("/api/portfolio", response_model=PortfolioOut, dependencies=[TrackingScope])
def get_portfolio(view: UserViewDep, format: Literal["json", "md"] = "json") -> Response:
    """The board's finished hackathons with their outcome, links and team,
    most recent first. ``format=md``: the same as a Markdown table, safe to
    paste into a README."""
    entries = portfolio.build(view.tracker, view.best, view.now)
    if format == "md":
        return Response(portfolio.to_markdown(entries), media_type="text/markdown; charset=utf-8",
                        headers={"Cache-Control": "private, no-store"})
    body = PortfolioOut.model_validate({"items": portfolio.to_json(entries)})
    return Response(body.model_dump_json(), media_type="application/json",
                    headers={"Cache-Control": "private, no-store"})
