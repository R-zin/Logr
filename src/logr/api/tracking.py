"""Tracking (signed in): /api/tracked...

Phase 9.2: every route takes ``?workspace_id=`` for a workspace's board
instead of your own (``deps.tracking_scope``, a dependency of the router, so
a route added here is covered without saying so)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import TypeAdapter

from logr import limits
from logr.scopes import Forbidden
from logr.tracking import LINK_FIELDS, OUTCOME_FIELDS, Status, Tracked

from . import etag
from .deps import RowId, TrackingScope, UserViewDep, View, bad_request, not_found
from .schemas import (
    ArchivedOut,
    AssigneeIn,
    NoteIn,
    TeamIn,
    TodoIn,
    TodoPatch,
    TrackedOut,
    TrackedPatch,
    TrackIn,
)

router = APIRouter(prefix="/api/tracked", dependencies=[TrackingScope])
_TRACKED_LIST = TypeAdapter(list[TrackedOut])


def _require(view: View, uid: str) -> Tracked:
    t = view.tracker.get(uid)
    if t is None:
        raise not_found(f"not tracking {uid!r}")
    return t


@router.get("", response_model=list[TrackedOut])
def list_tracked(request: Request, view: UserViewDep,
                 status: Annotated[list[Status] | None, Query()] = None,
                 archived: bool = False, trash: bool = False) -> Response:
    out = view.tracked_list(status or None, archived=archived, trash=trash)
    if not trash:  # the trash keeps its order: most recently untracked first
        far = datetime.max.replace(tzinfo=UTC)
        out.sort(key=lambda o: (o.next_action is None, o.next_action.at if o.next_action else far))
    return etag.json_response(request, _TRACKED_LIST.dump_json(out), private=True)


@router.post("", response_model=TrackedOut, status_code=201)
def track(body: TrackIn, view: UserViewDep, response: Response) -> TrackedOut:
    h = view.store.get(body.uid)
    existing = view.tracker.get(body.uid)
    if h is None or not view.visible(h):  # someone else's, or a source turned off that you don't track
        raise not_found(f"no hackathon {body.uid!r}")
    if existing is None and h.owner is not None and not view.owns(h) and \
            (view.scope is None or h.owner != view.scope.key):
        # one added by hand that a workspace shares with you: only its owner puts it on another board (a
        # workspace's own goes back on its board only: restored from its trash)
        raise not_found(f"no hackathon {body.uid!r}")
    if existing is not None:
        response.status_code = 200
        return view.tracked_out(existing)
    if view.tracker.in_trash(body.uid):  # Phase 9.4: tracking it again brings it back as it was
        response.status_code = 200
        return view.tracked_out(view.tracker.restore(body.uid))
    return view.tracked_out(view.tracker.track(body.uid, body.status or Status.INTERESTED))


@router.patch("/{uid}", response_model=TrackedOut)
def update_tracked(uid: str, body: TrackedPatch, view: UserViewDep) -> TrackedOut:
    t = _require(view, uid)
    given = body.model_fields_set
    note = (body.status_note or "").strip() or None
    # Phase 9.4: everything is checked before anything is written, so a bad field changes nothing
    limits.check_text("the status note", note or "", limits.STATUS_NOTE_CHARS)
    limits.check_text("the repo URL", (body.repo_url or "").strip(), limits.URL_CHARS)
    depth = {f: getattr(body, f) for f in (*LINK_FIELDS, *OUTCOME_FIELDS) if f in given}
    if depth:
        try:
            t = view.tracker.update(uid, depth)  # all checked, then written
        except ValueError as exc:
            raise bad_request(str(exc)) from None
    if body.status is not None:
        t = view.tracker.set_status(uid, body.status, note)
    if "repo_url" in given:
        t = view.tracker.set_repo(uid, body.repo_url)
    if body.archived is not None:
        t = view.tracker.archive(uid) if body.archived else view.tracker.unarchive(uid)
    return view.tracked_out(t)


@router.delete("/{uid}", status_code=204)
def untrack(uid: str, view: UserViewDep, forever: bool = False) -> Response:
    """Into the trash (Phase 9.4; ``POST /{uid}/restore`` undoes it), or with
    ``forever`` deleted now, from the trash too."""
    done = view.tracker.purge(uid) if forever else view.tracker.untrack(uid)
    if not done:
        raise not_found(f"not tracking {uid!r}")
    return Response(status_code=204)


@router.post("/{uid}/notes", response_model=TrackedOut)
def add_note(uid: str, body: NoteIn, view: UserViewDep) -> TrackedOut:
    _require(view, uid)
    if not body.text.strip():
        raise bad_request("note text is empty")
    return view.tracked_out(view.tracker.append_note(uid, body.text))


@router.post("/{uid}/team", response_model=TrackedOut)
def add_member(uid: str, body: TeamIn, view: UserViewDep) -> TrackedOut:
    _require(view, uid)
    try:
        return view.tracked_out(view.tracker.add_member(uid, body.name))
    except ValueError as exc:
        raise bad_request(str(exc)) from None


@router.delete("/{uid}/team/{name:path}", response_model=TrackedOut)
def remove_member(uid: str, name: str, view: UserViewDep) -> TrackedOut:
    # ``:path``: a name with "/" in it matched no route at all before Phase 9.4
    return _remove_member(uid, name, view)


@router.post("/{uid}/todos", response_model=TrackedOut, status_code=201)
def add_todo(uid: str, body: TodoIn, view: UserViewDep) -> TrackedOut:
    _require(view, uid)
    try:
        view.tracker.add_todo(uid, body.text, body.due_at, assignee_id=body.assignee_id)
    except ValueError as exc:
        raise bad_request(str(exc)) from None
    return view.tracked_out(_require(view, uid))


@router.patch("/{uid}/todos/{item_id}", response_model=TrackedOut)
def set_todo(uid: str, item_id: RowId, body: TodoPatch, view: UserViewDep) -> TrackedOut:
    t = _require(view, uid)
    edits = {k: getattr(body, k) for k in ("text", "due_at") if k in body.model_fields_set}
    try:
        if edits or body.done is None:  # Phase 9.4: text and due date (none given: just checks it's there)
            t = view.tracker.edit_todo(uid, item_id, **edits)
        if body.done is not None:
            t = view.tracker.set_todo_done(uid, item_id, body.done)
        return view.tracked_out(t)
    except KeyError:
        raise not_found(f"no todo #{item_id} on {uid}") from None
    except ValueError as exc:
        raise bad_request(str(exc)) from None


@router.delete("/{uid}/todos/{item_id}", response_model=TrackedOut)
def remove_todo(uid: str, item_id: RowId, view: UserViewDep) -> TrackedOut:
    _require(view, uid)
    try:
        return view.tracked_out(view.tracker.remove_todo(uid, item_id))
    except KeyError:
        raise not_found(f"no todo #{item_id} on {uid}") from None


# --- Phase 9.4: trash, archive, editing notes, any teammate's name ---------------------------------


@router.post("/archive-finished", response_model=ArchivedOut)
def archive_finished(view: UserViewDep) -> ArchivedOut:
    """Archive every active hackathon that's finished (``tracking.finished``,
    judged by the merged group's best record)."""
    return ArchivedOut(archived=view.tracker.archive_finished(view.best, view.now))


@router.post("/{uid}/restore", response_model=TrackedOut)
def restore(uid: str, view: UserViewDep) -> TrackedOut:
    """Take it out of the trash, as it was."""
    try:
        return view.tracked_out(view.tracker.restore(uid))
    except KeyError:
        raise not_found(f"{uid!r} isn't in the trash") from None


@router.patch("/{uid}/notes/{note_id}", response_model=TrackedOut)
def edit_note(uid: str, note_id: RowId, body: NoteIn, view: UserViewDep) -> TrackedOut:
    """In a workspace only the note's author or an owner may (403 otherwise)."""
    _require(view, uid)
    try:
        return view.tracked_out(view.tracker.edit_note(uid, note_id, body.text, others=view.owns_board))
    except KeyError:
        raise not_found(f"no note #{note_id} on {uid}") from None
    except Forbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise bad_request(str(exc)) from None


@router.delete("/{uid}/notes/{note_id}", response_model=TrackedOut)
def delete_note(uid: str, note_id: RowId, view: UserViewDep) -> TrackedOut:
    _require(view, uid)
    try:
        return view.tracked_out(view.tracker.delete_note(uid, note_id, others=view.owns_board))
    except KeyError:
        raise not_found(f"no note #{note_id} on {uid}") from None
    except Forbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None


@router.delete("/{uid}/team", response_model=TrackedOut)
def remove_member_by_query(uid: str, name: str, view: UserViewDep) -> TrackedOut:
    """The name as a query parameter, so any name works ("AC/DC", "..", "100%")."""
    return _remove_member(uid, name, view)


def _remove_member(uid: str, name: str, view: View) -> TrackedOut:
    _require(view, uid)
    try:
        return view.tracked_out(view.tracker.remove_member(uid, name))
    except ValueError as exc:
        raise not_found(str(exc)) from None


# --- Phase 9.2: who a to-do is for ------------------------------------------------------------------


@router.put("/{uid}/todos/{item_id}/assignee", response_model=TrackedOut)
def assign_todo(uid: str, item_id: RowId, body: AssigneeIn, view: UserViewDep) -> TrackedOut:
    """Phase 9.2: who a to-do on a workspace's board is for (null: everyone)."""
    _require(view, uid)
    try:
        return view.tracked_out(view.tracker.set_todo_assignee(uid, item_id, body.assignee_id))
    except KeyError:
        raise not_found(f"no todo #{item_id} on {uid}") from None
    except ValueError as exc:
        raise bad_request(str(exc)) from None
