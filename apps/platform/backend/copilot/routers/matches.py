from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import apply, history, llm, referrals, repo, scoring, seed
from ..deps import found, get_conn
from ..tasks import RESCORE_KEY

router = APIRouter(tags=["matches"])
LOW_SCORE = 50  # the scoring prompt's own line: below 50 is a poor fit


def _with_contacts(conn, matches: list[dict]) -> list[dict]:
    """Attach how many known contacts each match's company has."""
    counts = repo.contact_counts(conn)
    for m in matches:
        keys = repo.company_keys({"name": m["company"], "board_token": m["board_token"],
                                  "aliases": m["aliases"]})
        m["contacts"] = sum(counts.get(k, 0) for k in keys)
    return matches


def _with_duplicates(conn, matches: list[dict]) -> list[dict]:
    """Say where else each job is listed, and whether it was handled before
    this app existed (a posting, or the same title, in the job-ops history)."""
    repeats = repo.duplicates(conn)
    past = history.index(conn)
    for m in matches:
        m["also_listed"] = repeats.get(m["posting_id"], [])
        m["handled_before"] = past.lookup(m)
    return matches


def _mark_outdated(conn, matches: list[dict], current: dict | None = None) -> list[dict]:
    """Flag scores made from an earlier resume or preferences, and the
    matches a hand-picked rescore has not reached yet."""
    current = current or scoring.current_basis(conn)
    waiting = repo.rescoring_ids(conn)
    for m in matches:
        m["score_outdated"] = scoring.outdated(m, current)
        m["rescoring"] = m["id"] in waiting
    return matches


@router.get("/matches")
def list_matches(state: str = "new", q: str = "", min_score: int | None = None,
                 conn=Depends(get_conn)):
    if state not in ("new", "approved", "dismissed", "snoozed"):
        raise HTTPException(400, "unknown state")
    repo.wake_snoozed(conn)
    rows = repo.list_matches(conn, state=state, query=q.strip(), min_score=min_score)
    current = scoring.current_basis(conn)
    rows = _with_duplicates(conn, _with_contacts(conn, rows))
    return {"matches": _mark_outdated(conn, rows, current),
            "counts": repo.match_counts(conn),
            "low": repo.low_score_counts(conn, LOW_SCORE, current["basis"],
                                         current["resume_at"], current["pinned"])}


class DismissLow(BaseModel):
    below: int = Field(LOW_SCORE, ge=1, le=100)


@router.post("/matches/dismiss-low")
def dismiss_low(body: DismissLow, conn=Depends(get_conn)):
    """Dismiss every new match that scored under the bar. Unscored matches and
    outdated scores are left alone; a dismissed match can be moved back."""
    current = scoring.current_basis(conn)
    counts = repo.low_score_counts(conn, body.below, current["basis"], current["resume_at"],
                                   current["pinned"])
    dismissed = repo.dismiss_low_scores(conn, body.below, current["basis"],
                                        current["resume_at"], current["pinned"])
    return {"dismissed": dismissed, "held": counts["held"], "below": body.below}


# ------------------------------------------------------------------ batch ---
class Batch(BaseModel):
    action: Literal["approve", "dismiss", "restore"]
    ids: list[int] = Field(min_length=1, max_length=2000)


def _batch_one(conn, action: str, match: dict | None) -> str:
    """Do one match of a batch. Returns why it was skipped, or "" when done."""
    if match is None:
        return "This match no longer exists."
    if action == "restore":
        if match["state"] not in ("dismissed", "snoozed"):
            return "It is no longer dismissed or snoozed."
        if match["application_state"] == "submitted":
            return "You already applied to this posting."
        repo.set_match_state(conn, match["id"], "new")
        return ""
    if match["state"] != "new":
        return "It is no longer in New."
    if action == "dismiss":
        repo.set_match_state(conn, match["id"], "dismissed")
        return ""
    if match["closed"]:
        return "This posting has closed."
    try:
        apply.approve(conn, match["id"])
    except apply.ApplyError as e:
        return str(e)
    return ""


@router.post("/matches/batch")
def batch(body: Batch, conn=Depends(get_conn)):
    """One action on every ticked match: approve for apply, dismiss, or move
    back to New. A match that moved on since it was ticked is skipped, and so
    is one a guardrail refuses (a duplicate requisition); the rest go through
    and every skipped one comes back with its reason."""
    done, skipped = 0, []
    for match_id in dict.fromkeys(body.ids):
        match = repo.get_match(conn, match_id)
        reason = _batch_one(conn, body.action, match)
        if reason:
            skipped.append({"id": match_id, "title": (match or {}).get("title", ""),
                            "company": (match or {}).get("company", ""), "reason": reason})
        else:
            done += 1
    return {"action": body.action, "done": done, "skipped": skipped}


# ---------------------------------------------------------------- rescore ---
@router.get("/matches/rescore")
def rescore_state(conn=Depends(get_conn)):
    """What a rescore would do: how many scores exist, how many were made
    from an earlier resume or preferences, and what they would be based on."""
    current = scoring.current_basis(conn)
    counts = repo.rescore_counts(conn, current["basis"], current["resume_at"], current["pinned"])
    return {"llm": llm.available(), "resume": current["resume"],
            "has_background": current["has_background"], **counts,
            "rescoring": bool(repo.active_rescores(conn)),
            "selected": len(repo.rescoring_ids(conn))}


class Rescore(BaseModel):
    scope: Literal["outdated", "all"] = "outdated"


@router.post("/matches/rescore")
def rescore_many(body: Rescore, conn=Depends(get_conn)):
    """Score again in the background: the outdated scores, or all of them.
    Each match keeps its old score until the new one is in."""
    if not llm.available():
        raise HTTPException(409, "No Claude API credentials: scoring is unavailable.")
    current = scoring.current_basis(conn)
    if not current["has_background"]:
        raise HTTPException(409, "Add a resume in Settings first: there is nothing to "
                                 "score against.")
    counts = repo.rescore_counts(conn, current["basis"], current["resume_at"], current["pinned"])
    count = counts["outdated"] if body.scope == "outdated" else counts["scored"]
    if not count:
        return {"count": 0, "task": None, "created": False}
    task_id, created = repo.enqueue(conn, "score", {"rescore": body.scope},
                                    dedupe_key=RESCORE_KEY)
    return {"count": count, "task": repo.get_task(conn, task_id), "created": created}


@router.post("/matches/rescore/stop")
def rescore_stop(conn=Depends(get_conn)):
    """Stop rescoring: the bulk run and any hand-picked batches. Scores
    already replaced are kept."""
    return {"stopped": repo.cancel_rescores(conn) > 0}


class RescoreSelected(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=2000)
    resume: int | Literal["auto"] = "auto"


@router.post("/matches/rescore-selected")
def rescore_selected(body: RescoreSelected, conn=Depends(get_conn)):
    """Score the ticked matches again, against one resume or, with "auto",
    against the resume whose keywords each title mentions (the default when
    none does). Each match remembers the resume it was given, so later
    rescores keep it and approving it sends that resume. Scores stay in place
    until their replacements arrive."""
    if not llm.available():
        raise HTTPException(409, "No Claude API credentials: scoring is unavailable.")
    current = scoring.current_basis(conn)
    if not current["has_background"]:
        raise HTTPException(409, "Add a resume in Settings first: there is nothing to "
                                 "score against.")
    resumes = repo.list_resumes(conn)
    chosen = None
    if body.resume != "auto":
        chosen = found(repo.get_resume(conn, body.resume), "resume")
        if chosen["id"] not in current["by_resume"]:
            raise HTTPException(409, f"The resume “{chosen['label']}” has no text to score "
                                     "against. Open it in Settings and paste its text.")
    rows = repo.scoring_rows(conn, body.ids)
    if not rows:
        raise HTTPException(404, "none of those matches exist any more")
    against: Counter = Counter()
    for p in rows:
        fit = chosen or scoring.pick_resume(p, resumes)
        repo.set_match_resume(conn, p["match_id"], fit["id"] if fit else None)
        against[fit["label"] if fit else current["resume"] or "your work history"] += 1
    ids = [p["match_id"] for p in rows]
    key = f"{RESCORE_KEY}:{uuid4().hex[:10]}"
    task_id, _ = repo.enqueue(conn, "score", {"rescore": "selected", "match_ids": ids,
                                              "key": key}, dedupe_key=key)
    return {"count": len(ids), "against": dict(against), "task": repo.get_task(conn, task_id)}


@router.post("/matches/{match_id}/approve")
def approve(match_id: int, conn=Depends(get_conn)):
    try:
        return apply.approve(conn, match_id)
    except KeyError:
        raise HTTPException(404, "match not found")
    except apply.ApplyError as e:
        raise HTTPException(409, str(e))


@router.post("/matches/{match_id}/dismiss")
def dismiss(match_id: int, conn=Depends(get_conn)):
    found(repo.get_match(conn, match_id), "match")
    repo.set_match_state(conn, match_id, "dismissed")
    return repo.get_match(conn, match_id)


class Snooze(BaseModel):
    days: int = 7


@router.post("/matches/{match_id}/snooze")
def snooze(match_id: int, body: Snooze, conn=Depends(get_conn)):
    found(repo.get_match(conn, match_id), "match")
    until = (date.today() + timedelta(days=max(1, min(body.days, 365)))).isoformat()
    repo.set_match_state(conn, match_id, "snoozed", snoozed_until=until)
    return repo.get_match(conn, match_id)


@router.post("/matches/{match_id}/restore")
def restore(match_id: int, conn=Depends(get_conn)):
    match = found(repo.get_match(conn, match_id), "match")
    if match["application_state"] == "submitted":
        raise HTTPException(409, "already applied to this posting")
    repo.set_match_state(conn, match_id, "new")
    return repo.get_match(conn, match_id)


@router.post("/matches/{match_id}/rescore")
def rescore(match_id: int, conn=Depends(get_conn)):
    found(repo.get_match(conn, match_id), "match")
    if not llm.available():
        raise HTTPException(409, "No Claude API credentials: scoring is unavailable.")
    if not scoring.current_basis(conn)["has_background"]:
        raise HTTPException(409, "Add a resume in Settings first: there is nothing to "
                                 "score against.")
    repo.clear_score(conn, match_id)
    task_id, _ = repo.enqueue(conn, "score", {"match_ids": [match_id]},
                              dedupe_key=f"score:{match_id}")
    return {"task": repo.get_task(conn, task_id)}


@router.get("/postings/{posting_id}")
def posting_detail(posting_id: int, conn=Depends(get_conn)):
    """Everything about one posting: description, score, application state,
    and every contact and message for that company."""
    posting = found(repo.get_posting(conn, posting_id), "posting")
    company = found(repo.get_company(conn, posting["company_id"]), "company")
    application = repo.application_for_posting(conn, posting_id)
    if application:
        application["answers"] = repo.list_answers(conn, application["id"])
    contacts = referrals.contacts_for_company(conn, company, posting)
    for c in contacts:
        referrals.decorate(conn, c["messages"])
    duplicate = repo.find_duplicate(conn, posting)
    match = repo.match_for_posting(conn, posting_id)
    if match:
        _mark_outdated(conn, [match])
    return {
        "posting": posting,
        "match": match,
        "application": application,
        "contacts": contacts,
        "search_links": referrals.search_links(posting, seed.load_profile(conn)),
        "duplicate": ({"id": duplicate["id"], "posting_id": duplicate["posting_id"],
                       "title": duplicate["title"], "state": duplicate["state"]}
                      if duplicate else None),
    }
