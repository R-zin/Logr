"""Phase 6: add hackathons from pasted posts or links (/api/imports) and
suggestions (/api/recommendations)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Request, Response

from logr import extract
from logr.dedupe import best_records
from logr.http import Http
from logr.imports import HOURLY_LIMIT, Import, ImportProblem, Imports
from logr.recommend import recommend

from .deps import UserViewDep, View, bad_request, not_found
from .schemas import (
    CandidateOut, ConfirmIn, ConfirmOut, ExtractStatusOut, ImportIn, ImportOut, ManualIn,
    RecommendationsOut, RoundOut, SuggestionOut,
)

router = APIRouter(prefix="/api")


def extractor(request: Request) -> extract.Extractor:
    return request.app.state.extractor


def _out(imp: Import) -> ImportOut:
    c, h = imp.candidate, imp.candidate.hackathon
    return ImportOut(
        id=imp.id, status=imp.status, created_at=imp.created_at, confidence=c.confidence,
        warnings=c.warnings, evidence=c.evidence, notes=c.notes, saved_uid=imp.saved_uid,
        candidate=CandidateOut(
            title=h.title, url=h.url, source=h.source.value, organizer=h.organizer, mode=h.mode.value,
            location=h.location, prize=h.prize, themes=list(h.themes), team_size_min=h.team_size_min,
            team_size_max=h.team_size_max, registration_opens_at=h.registration_opens_at,
            registration_closes_at=h.registration_closes_at, submission_deadline=h.submission_deadline,
            starts_at=h.starts_at, ends_at=h.ends_at, approx_fields=list(h.approx_fields),
            rounds=[RoundOut(name=r.name, kind=r.kind.value, starts_at=r.starts_at, ends_at=r.ends_at)
                    for r in h.rounds]),
    )


def _imports(view: View) -> Imports:
    return Imports(view.store.db, view.user.id)


@router.get("/extract/status", response_model=ExtractStatusOut)
def extract_status(request: Request, view: UserViewDep) -> ExtractStatusOut:
    injected = getattr(extractor(request), "_client", None) is not None
    ok, reason = (True, None) if injected else extract.availability()
    return ExtractStatusOut(available=ok, reason=reason, hourly_limit=HOURLY_LIMIT,
                            used_last_hour=_imports(view).ai_calls_last_hour(view.now))


@router.post("/imports", response_model=ImportOut, status_code=201)
def create_import(body: ImportIn, request: Request, view: UserViewDep) -> ImportOut:
    imps = _imports(view)
    if imps.ai_calls_last_hour(view.now) >= HOURLY_LIMIT:
        raise _status(429, f"you've reached {HOURLY_LIMIT} AI reads in the last hour; try again later")
    try:
        if body.text and body.text.strip():
            st = extract.prepare_text(body.text, url=body.url or None)
        elif body.url:
            http = Http()
            try:
                st = extract.fetch_page(body.url, http)
            finally:
                http.close()
        else:
            raise bad_request("paste the post's text, or give a link")
        cand = extractor(request).extract(st, now=view.now, default_tz=view.prefs.get("tz"))
    except extract.ExtractionUnavailable as exc:
        raise _status(503, str(exc)) from None
    except extract.ExtractionError as exc:
        raise bad_request(str(exc)) from None
    except ImportError:  # anthropic not installed
        raise _status(503, "the server doesn't have the AI extra installed") from None
    return _out(imps.add(cand, used_ai=True, now=view.now))


@router.post("/imports/manual", response_model=ImportOut, status_code=201)
def create_manual(body: ManualIn, view: UserViewDep) -> ImportOut:
    if not body.title.strip():
        raise bad_request("a title is required")
    if body.deadline is not None and body.deadline.tzinfo is None:
        raise bad_request("deadline needs a timezone (e.g. 2026-12-20T23:59:00+05:30)")
    try:
        cand = extract.manual_candidate(title=body.title, url=body.url or None, deadline=None,
                                        tz_name=None, field_name=body.deadline_field, now=view.now)
    except extract.ExtractionError as exc:
        raise bad_request(str(exc)) from None
    if body.deadline is not None:
        cand.hackathon = cand.hackathon.model_copy(update={body.deadline_field: body.deadline})
        cand.hackathon = type(cand.hackathon).model_validate(cand.hackathon.model_dump())  # normalize to UTC
    return _out(_imports(view).add(cand, used_ai=False, now=view.now))


@router.get("/imports", response_model=list[ImportOut])
def list_imports(view: UserViewDep, status: Literal["pending", "all"] = "pending") -> list[ImportOut]:
    return [_out(i) for i in _imports(view).list(None if status == "all" else "pending")]


@router.get("/imports/{import_id}", response_model=ImportOut)
def get_import(import_id: int, view: UserViewDep) -> ImportOut:
    imp = _imports(view).get(import_id)
    if imp is None:
        raise not_found(f"no import #{import_id}")
    return _out(imp)


@router.post("/imports/{import_id}/confirm", response_model=ConfirmOut)
def confirm_import(import_id: int, body: ConfirmIn, view: UserViewDep) -> ConfirmOut:
    try:
        uid = _imports(view).confirm(view.store, import_id, edits=body.edits, track=body.track,
                                     attach_to=body.attach_to or None)
    except KeyError:
        raise not_found(f"no import #{import_id}") from None
    except ImportProblem as exc:
        raise bad_request(str(exc)) from None
    view.__dict__.pop("tracked_map", None)
    view.__dict__.pop("_group_by_uid", None)
    return ConfirmOut(uid=uid, listing=view.listing_for(uid))


@router.delete("/imports/{import_id}", status_code=204, response_class=Response)
def discard_import(import_id: int, view: UserViewDep) -> Response:
    if not _imports(view).discard(import_id):
        raise not_found(f"no pending import #{import_id}")
    return Response(status_code=204)


@router.get("/recommendations", response_model=RecommendationsOut)
def recommendations(view: UserViewDep, limit: int = 10) -> RecommendationsOut:
    limit = max(1, min(limit, 50))
    every = view.store.all(include_delisted=True)
    sugs, profile = recommend(view.store.all(), view.tracker.all(), now=view.now,
                              skills=view.prefs.get("skills"), limit=limit, best_records=best_records(every))
    items = [SuggestionOut(listing=view.listing_out(sg.listing.primary, sg.listing.others),
                           score=sg.score, reasons=sg.reasons) for sg in sugs]
    return RecommendationsOut(items=items, skills=profile.skills, history=profile.history,
                              needs_skills=not profile.skills)


def _status(code: int, msg: str):
    from fastapi import HTTPException
    return HTTPException(code, msg)
