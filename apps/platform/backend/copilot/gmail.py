"""Read-only Gmail access, used for one thing: noticing email about the
applications you submitted.

The only scope ever requested is gmail.readonly, so this code can list and
read messages and cannot send, delete, label or change anything. The Google
OAuth client, the refresh token and the sync cursor live in DATA_DIR/gmail.json
(mode 600), outside the database: they are in no export and no database
backup, and no API response carries the client secret or a token."""
from __future__ import annotations

import base64
import html
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr
from pathlib import Path
from urllib.parse import urlencode

import httpx

from . import config

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
STATE_TTL = 600          # a sign-in link is good for ten minutes, once
BODY_CHARS = 6000
EXPIRED = "Gmail access expired or was revoked. Connect again in Settings."

transport: httpx.BaseTransport | None = None      # test hook: no test reaches Google
_lock = threading.RLock()
_access = {"token": "", "expires": 0.0}


class GmailError(Exception):
    """Google refused something; the message is safe to show."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


class NotConnected(GmailError):
    """There is no usable grant: never connected, revoked, or expired."""


# ------------------------------------------------------------------ store ---
def _path() -> Path:
    return config.DATA_DIR / "gmail.json"


def load() -> dict:
    try:
        return json.loads(_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def update(**fields) -> dict:
    """Merge fields into the store; a value of None removes the key."""
    with _lock:
        data = load()
        for key, value in fields.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        _save(data)
        return data


def redirect_uri() -> str:
    return f"{config.DASHBOARD_URL}/api/gmail/callback"


def status() -> dict:
    """What the dashboard may know. Never the secret, never a token."""
    d = load()
    return {"configured": bool(d.get("client_id") and d.get("client_secret")),
            "client_id": d.get("client_id", ""),
            "connected": bool(d.get("refresh_token")),
            "email": d.get("email", ""),
            "connected_at": d.get("connected_at"),
            "error": d.get("error", ""),
            "use_claude": bool(d.get("use_claude", True)),
            "redirect_uri": redirect_uri()}


def set_client(client_id: str, client_secret: str) -> None:
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not client_id.endswith(".apps.googleusercontent.com"):
        raise GmailError("That does not look like a Google OAuth client ID. It ends in "
                         ".apps.googleusercontent.com.")
    if not client_secret:
        raise GmailError("Paste the client secret as well.")
    with _lock:
        changed = load().get("client_id") != client_id
        update(client_id=client_id, client_secret=client_secret, pending=None, error=None)
        if changed:      # a grant belongs to the client it was made with
            update(refresh_token=None, email=None, connected_at=None, cursor=None)
            _forget()


# ------------------------------------------------------------------ OAuth ---
def _http() -> httpx.Client:
    return httpx.Client(transport=transport, timeout=20)


def _forget() -> None:
    _access.update(token="", expires=0.0)


def _remember(tok: dict) -> None:
    _access.update(token=tok["access_token"],
                   expires=time.time() + int(tok.get("expires_in") or 3000))


def _token_request(params: dict, store: dict) -> dict:
    with _http() as http:
        r = http.post(TOKEN_URL, data={"client_id": store.get("client_id", ""),
                                       "client_secret": store.get("client_secret", ""),
                                       **params})
    if r.status_code != 200:
        try:
            body = r.json()
        except ValueError:
            body = {}
        code = str(body.get("error") or r.status_code)
        detail = body.get("error_description") or code
        raise GmailError(f"Google refused the sign-in: {detail}", code)
    return r.json()


def authorize_url() -> str:
    """The Google consent page for read-only Gmail, tied to a one-time state."""
    with _lock:
        d = load()
        if not (d.get("client_id") and d.get("client_secret")):
            raise GmailError("Save the Google OAuth client first.")
        state = secrets.token_urlsafe(24)
        pending = {s: exp for s, exp in (d.get("pending") or {}).items() if exp > time.time()}
        pending[state] = time.time() + STATE_TTL
        update(pending=pending)
    return AUTH_URL + "?" + urlencode({
        "client_id": d["client_id"], "redirect_uri": redirect_uri(), "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state})


def finish(code: str, state: str) -> str:
    """Second half of the sign-in: trade the code for a grant. Returns the address."""
    with _lock:
        d = load()
        pending = dict(d.get("pending") or {})
        expires = pending.pop(state, 0) if state else 0
        update(pending=pending or None)
    if expires < time.time():
        raise GmailError("That sign-in link expired or was already used. Start again "
                         "from Settings.")
    tok = _token_request({"grant_type": "authorization_code", "code": code,
                          "redirect_uri": redirect_uri()}, d)
    if SCOPE not in (tok.get("scope") or "").split():
        raise GmailError("Google did not grant read access to Gmail. Allow it on the "
                         "consent screen and try again.")
    if not tok.get("refresh_token"):
        raise GmailError("Google returned no long-lived grant. Remove this app at "
                         "myaccount.google.com/permissions, then connect again.")
    _remember(tok)
    email = _get("/profile").get("emailAddress", "")
    update(refresh_token=tok["refresh_token"], email=email, error=None,
           connected_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return email


def access_token() -> str:
    with _lock:
        if _access["token"] and _access["expires"] - 60 > time.time():
            return _access["token"]
        d = load()
        if not d.get("refresh_token"):
            raise NotConnected("Gmail is not connected.")
        try:
            tok = _token_request({"grant_type": "refresh_token",
                                  "refresh_token": d["refresh_token"]}, d)
        except GmailError as e:
            if e.code == "invalid_grant":
                update(refresh_token=None, error=EXPIRED)
                _forget()
                raise NotConnected(EXPIRED) from None
            raise
        _remember(tok)
        return tok["access_token"]


def disconnect() -> None:
    """Revoke the grant at Google (best effort) and forget it here."""
    with _lock:
        d = load()
        if d.get("refresh_token"):
            try:
                with _http() as http:
                    http.post(REVOKE_URL, data={"token": d["refresh_token"]})
            except httpx.HTTPError:
                pass
        update(refresh_token=None, email=None, connected_at=None, error=None, cursor=None,
               pending=None)
        _forget()


# -------------------------------------------------------------- Gmail API ---
def _get(path: str, params: list[tuple[str, str]] | None = None) -> dict:
    for attempt in range(4):
        with _http() as http:
            r = http.get(API + path, params=params,
                         headers={"Authorization": f"Bearer {access_token()}"})
        if r.status_code == 401 and attempt == 0:
            _forget()                      # the cached token died early: refresh once
            continue
        if r.status_code in (429, 500, 502, 503) and attempt < 3:
            time.sleep(0 if transport else 2 ** attempt)
            continue
        if r.status_code != 200:
            try:
                message = r.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = r.text[:200]
            raise GmailError(f"Gmail API error {r.status_code}: {message}", str(r.status_code))
        return r.json()
    raise GmailError("Gmail API kept failing; try again later.")


def list_ids(query: str, limit: int = 500) -> list[str]:
    """Message ids matching a Gmail search, newest first."""
    out: list[str] = []
    token = ""
    while len(out) < limit:
        params = [("q", query), ("maxResults", "100")]
        if token:
            params.append(("pageToken", token))
        page = _get("/messages", params)
        out += [m["id"] for m in page.get("messages") or []]
        token = page.get("nextPageToken") or ""
        if not token:
            break
    return out[:limit]


def get_message(gmail_id: str, full: bool = False) -> dict:
    """One message. Headers and Gmail's snippet only, unless `full` asks for the text."""
    params = [("format", "full")] if full else [
        ("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Subject")]
    return parse(_get(f"/messages/{gmail_id}", params))


def _decode(value: str) -> str:
    try:
        return str(make_header(decode_header(value or "")))
    except (ValueError, LookupError):
        return value or ""


def _b64(data: str) -> str:
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
    except ValueError:
        return ""


_TAGS = re.compile(r"(?is)<(script|style)\b.*?</\1>|<[^>]+>")


def _body(payload: dict) -> str:
    """The readable text of a message: text/plain parts, else HTML with tags removed."""
    plain, rich = [], []

    def walk(part: dict) -> None:
        mime, data = part.get("mimeType", ""), (part.get("body") or {}).get("data")
        if data and not part.get("filename"):
            if mime == "text/plain":
                plain.append(_b64(data))
            elif mime == "text/html":
                rich.append(html.unescape(_TAGS.sub(" ", _b64(data))))
        for child in part.get("parts") or []:
            walk(child)

    walk(payload)
    text = "\n".join(plain) if any(t.strip() for t in plain) else "\n".join(rich)
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()


def parse(raw: dict) -> dict:
    payload = raw.get("payload") or {}
    headers = {h.get("name", "").lower(): h.get("value", "") for h in payload.get("headers") or []}
    name, address = parseaddr(_decode(headers.get("from", "")))
    stamp = int(raw.get("internalDate") or 0) / 1000
    return {"id": raw["id"], "thread_id": raw.get("threadId", ""),
            "from_name": name, "from_email": address.lower(),
            "subject": _decode(headers.get("subject", "")),
            "snippet": html.unescape(raw.get("snippet", "")),
            "labels": raw.get("labelIds") or [],
            "received_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="seconds"),
            "text": _body(payload)[:BODY_CHARS]}
