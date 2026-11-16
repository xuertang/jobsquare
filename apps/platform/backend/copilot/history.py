"""Jobs you handled before this app existed.

The job-ops pipeline file (apps/job-ops/data/pipeline.md) is the record of
everything evaluated and applied to there. Importing it keeps this app from
offering a posting you already applied to. Only entries ticked off as handled
count: a tick with "(applied)" or "filled", or a plain tick on an evaluated
entry, which is how an application was recorded there. Entries closed with a
reason (low score, expired, not interested) are not imported: this app scores
and filters on its own terms.

A posting matches when its URL or its ATS job id is in the history. A new
listing with the same title at the same company is only flagged, because a
repost and a second team look alike from here."""
from __future__ import annotations

import re
import sys
from urllib.parse import parse_qsl, urlsplit

from . import db, repo

_TRACKING = re.compile(r"^(utm_.*|gh_src|src|source|ref|referrer|lever-source.*|trk|t)$", re.I)
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[a-z]{0,3}\d{5,}")
_LINE = re.compile(r"^- \[(?P<tick>[^\]]*)\]\s+(?P<rest>\S.*)$")
_EVAL = re.compile(r"\beval (?P<score>[0-9.]+)/5 (?P<on>\d{4}-\d{2}-\d{2})")
_DONE = re.compile(r"\| done\b ?(?P<on>\d{4}-\d{2}-\d{2})? ?(?:\((?P<why>[^)]*)\))?")
_FILLED = re.compile(r"\bfilled (?P<on>\d{4}-\d{2}-\d{2})")


def url_key(url: str) -> str:
    """A URL as an identity: no scheme, no www, no tracking, no trailing /apply."""
    parts = urlsplit((url or "").strip())
    host = parts.netloc.lower().removeprefix("www.")
    path = re.sub(r"/(apply|application)/?$", "", parts.path.rstrip("/"), flags=re.I).lower()
    query = "&".join(f"{k.lower()}={v.lower()}" for k, v in sorted(parse_qsl(parts.query))
                     if not _TRACKING.match(k))
    return host + path + ("?" + query if query else "")


def job_ids(url: str) -> set[str]:
    """The ids an ATS puts in a posting URL: a uuid, a long number, a JR code."""
    return set(_ID.findall((url or "").lower()))


def title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def parse_pipeline(text: str) -> list[dict]:
    """Every entry of a pipeline.md: url, company, title, and how it ended
    (kind: applied, closed or pending)."""
    out = []
    for line in text.splitlines():
        found = _LINE.match(line.strip())
        if not found:
            continue
        fields = [f.strip() for f in found["rest"].split(" | ")]
        if len(fields) < 3 or not fields[0].lower().startswith("http"):
            continue
        ticked = "x" in found["tick"].lower()         # the file is edited by hand: [x ], [X]
        scored, done, filled = _EVAL.search(line), _DONE.search(line), _FILLED.search(line)
        why = (done["why"] or "").strip() if done else ""
        if not ticked:
            kind, on, note = "pending", None, ""
        elif filled or "applied" in why.lower():
            kind, on = "applied", (filled or done)["on"]
            note = "Applied through job-ops"
        elif done or not scored:
            kind, on, note = "closed", done["on"] if done else None, why
        else:
            kind, on = "applied", scored["on"]
            note = f"Ticked off in job-ops (eval {scored['score']}/5), most likely applied"
        out.append({"url": fields[0], "company": fields[1], "title": fields[2], "kind": kind,
                    "on": on, "note": note})
    return out


class Index:
    """History arranged for lookup by company."""

    def __init__(self, rows: list[dict]) -> None:
        self.urls, self.ids, self.titles = {}, {}, {}
        for r in rows:
            self.urls[r["url_key"]] = r
            for job_id in r["job_ids"].split():
                self.ids[(r["company_key"], job_id)] = r
            self.titles.setdefault((r["company_key"], r["title_key"]), r)

    def lookup(self, posting: dict) -> dict | None:
        """{exact, on, title, note} when this posting, or one with its title at
        the same company, is in the history."""
        if not self.urls:
            return None
        for url in (posting.get("url"), posting.get("apply_url")):
            if url and url_key(url) in self.urls:
                return self._hit(self.urls[url_key(url)], True)
        keys = repo.company_keys({"name": posting["company"],
                                  "board_token": posting.get("board_token"),
                                  "aliases": posting.get("aliases")})
        external = (posting.get("external_id") or "").lower()
        for key in keys:
            if external and (key, external) in self.ids:
                return self._hit(self.ids[(key, external)], True)
        for key in keys:
            if (key, title_key(posting["title"])) in self.titles:
                return self._hit(self.titles[(key, title_key(posting["title"]))], False)
        return None

    @staticmethod
    def _hit(row: dict, exact: bool) -> dict:
        return {"exact": exact, "on": row["applied_on"], "title": row["title"],
                "note": row["note"], "url": row["url"]}


def index(conn) -> Index:
    return Index(repo.list_history(conn))


def describe(hit: dict) -> str:
    when = f" on {hit['on']}" if hit["on"] else ""
    return f"{hit['note'] or 'Handled in job-ops'}{when}."


def reconcile(conn, idx: Index | None = None) -> dict:
    """Move new matches that are in the history out of New, once. A match you
    move back stays where you put it: its note marks it as already handled."""
    idx = idx or index(conn)
    moved = 0
    for match in repo.unhandled_matches(conn):
        hit = idx.lookup(match)
        if hit and hit["exact"]:
            repo.set_match_state(conn, match["id"], "dismissed", note=describe(hit))
            moved += 1
    return {"dismissed": moved}


def import_pipeline(conn, text: str) -> dict:
    """Read a pipeline.md into the history and reconcile the matches with it."""
    entries = parse_pipeline(text)
    applied = [e for e in entries if e["kind"] == "applied"]
    rows = [{"company_key": repo.company_key(e["company"]), "title_key": title_key(e["title"]),
             "title": e["title"], "url": e["url"], "url_key": url_key(e["url"]),
             "job_ids": " ".join(sorted(job_ids(e["url"]))), "applied_on": e["on"],
             "note": e["note"]} for e in applied]
    added = repo.add_history(conn, rows)
    idx = index(conn)
    queued = []
    for app in repo.list_applications(conn, submitted=False):
        hit = idx.lookup(app)
        if hit and hit["exact"]:
            queued.append({"id": app["id"], "company": app["company"], "title": app["title"],
                           "when": hit["on"]})
    return {"entries": len(entries), "applied": len(applied), "added": added,
            "history": repo.history_count(conn), **reconcile(conn, idx), "queued": queued}


def main(argv: list[str]) -> int:
    """python -m copilot.history < pipeline.md   (or a path as the argument)"""
    text = open(argv[1], encoding="utf-8").read() if len(argv) > 1 else sys.stdin.read()
    with db.session() as conn:
        out = import_pipeline(conn, text)
    queued = out.pop("queued")
    print(out)
    for q in queued:
        print(f"  in the apply queue, handled before: {q['company']} | {q['title']} ({q['when']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
