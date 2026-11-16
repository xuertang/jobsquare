from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from .. import config, gmail, llm, mailtrack, repo
from ..deps import get_conn
from ..tasks import MAIL_KEY

router = APIRouter(prefix="/gmail", tags=["gmail"])


def _state(conn) -> dict:
    last = repo.last_task(conn, "mail")
    return {**gmail.status(), "llm": llm.available(),
            "syncing": repo.active_task(conn, MAIL_KEY) is not None,
            "last_sync": ({"at": last["finished_at"], "error": last["error"],
                           "result": last["result"]} if last else None),
            "tracked": len(repo.tracked_applications(conn)),
            "events": repo.mail_event_count(conn)}


@router.get("")
def state(conn=Depends(get_conn)):
    """Whether Gmail is set up and connected, and what the last sync did.
    The client secret and the tokens are never part of this."""
    return _state(conn)


class Client(BaseModel):
    client_id: str
    client_secret: str


@router.put("/client")
def put_client(body: Client, conn=Depends(get_conn)):
    """Save the Google OAuth client you created. Write only: it is not readable back."""
    try:
        gmail.set_client(body.client_id, body.client_secret)
    except gmail.GmailError as e:
        raise HTTPException(400, str(e))
    return _state(conn)


class Options(BaseModel):
    use_claude: bool


@router.patch("")
def patch(body: Options, conn=Depends(get_conn)):
    gmail.update(use_claude=body.use_claude)
    return _state(conn)


@router.post("/connect")
def connect():
    """Start the Google sign-in. The dashboard sends the browser to the URL."""
    try:
        return {"url": gmail.authorize_url()}
    except gmail.GmailError as e:
        raise HTTPException(409, str(e))


@router.get("/callback")
def callback(code: str = "", state: str = "", error: str = "", conn=Depends(get_conn)):
    """Where Google sends the browser back. Ends on the Gmail settings tab."""
    back = f"{config.DASHBOARD_URL}/settings?tab=gmail"
    try:
        if error or not code:
            raise gmail.GmailError("You declined access at Google." if error == "access_denied"
                                   else "Google did not complete the sign-in.")
        gmail.finish(code, state)
    except gmail.GmailError as e:
        # The reason is kept here and shown from the API, never taken from the URL.
        # A stale link replayed after a good sign-in changes nothing.
        if not gmail.status()["connected"]:
            gmail.update(error=f"Gmail was not connected. {e}")
        return RedirectResponse(f"{back}&gmail=failed", status_code=303)
    repo.enqueue(conn, "mail", dedupe_key=MAIL_KEY)
    return RedirectResponse(f"{back}&gmail=connected", status_code=303)


@router.post("/disconnect")
def disconnect(conn=Depends(get_conn)):
    """Revoke the grant at Google and forget it. Recorded emails stay."""
    repo.cancel_tasks(conn, MAIL_KEY)
    gmail.disconnect()
    return _state(conn)


@router.post("/sync")
def sync(conn=Depends(get_conn)):
    if not gmail.status()["connected"]:
        raise HTTPException(409, "Connect Gmail first.")
    task_id, created = repo.enqueue(conn, "mail", dedupe_key=MAIL_KEY)
    return {"task": repo.get_task(conn, task_id), "created": created}


@router.post("/events/{event_id}/undo")
def undo(event_id: int, conn=Depends(get_conn)):
    """Take back the status change an email made."""
    try:
        return mailtrack.undo(conn, event_id)
    except KeyError:
        raise HTTPException(404, "email not found")
    except ValueError as e:
        raise HTTPException(409, str(e))


@router.delete("/events/{event_id}")
def remove(event_id: int, conn=Depends(get_conn)):
    """This email is not about that application: remove it and undo its change."""
    try:
        mailtrack.remove(conn, event_id)
    except KeyError:
        raise HTTPException(404, "email not found")
    return {"removed": True}
