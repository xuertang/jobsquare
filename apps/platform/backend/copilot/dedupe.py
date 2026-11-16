"""One job, listed more than once.

Boards repeat a job: once per office, again under a new id when it is
reposted, sometimes under a second title. Two listings at the same company
are the same job when their descriptions are identical, or when the titles
match and the descriptions are all but identical. A shared title alone is not
enough: "Senior Software Engineer" at one company is often three teams.

Each group keeps one listing and the others point at it (postings.dup_of).
The kept one is whichever you already acted on, so a job you dismissed or
applied to stays that way when a copy of it appears."""
from __future__ import annotations

import difflib
import hashlib
import re
from collections import defaultdict

from . import repo

ALIKE = 0.92          # same title: how alike two descriptions must be


def _title(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _body(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def alike(a: str, b: str) -> float:
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return matcher.ratio() if matcher.quick_ratio() >= ALIKE else 0.0


def groups(postings: list[dict]) -> list[list[dict]]:
    """Sets of postings that are one job. Postings need id, company_id, title
    and description; one without a description is never grouped."""
    parent = {p["id"]: p["id"] for p in postings}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def join(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    by_company = defaultdict(list)
    for p in postings:
        body = _body(p.get("description") or "")
        if body:
            by_company[p["company_id"]].append((p, _title(p["title"]), body,
                                                hashlib.sha1(body.encode()).digest()))
    for members in by_company.values():
        by_hash, by_title = defaultdict(list), defaultdict(list)
        for p, title, body, digest in members:
            by_hash[digest].append(p["id"])
            by_title[title].append((p["id"], body))
        for ids in by_hash.values():
            for other in ids[1:]:
                join(ids[0], other)
        for same in by_title.values():
            for i, (a, body_a) in enumerate(same):
                for b, body_b in same[i + 1:]:
                    if find(a) != find(b) and alike(body_a, body_b) >= ALIKE:
                        join(a, b)
    out = defaultdict(list)
    for p in postings:
        out[find(p["id"])].append(p)
    return [g for g in out.values() if len(g) > 1]


def _rank(p: dict) -> tuple:
    """Which listing stands for the group: one you applied to, then one you
    decided on, then one that is still open, then the oldest."""
    decided = {"approved": 0, "dismissed": 1, "snoozed": 1}.get(p["state"], 2)
    return (not p["submitted"], not p["has_application"], decided, bool(p["closed"]), p["id"])


def mark(conn) -> dict:
    """Recompute which listings repeat another. Cheap enough to run after
    every fetch: only listings that passed your filter are compared."""
    postings = repo.dedupe_rows(conn)
    target = {p["id"]: None for p in postings}
    found = groups(postings)
    for group in found:
        keep = min(group, key=_rank)
        for p in group:
            if p["id"] != keep["id"]:
                target[p["id"]] = keep["id"]
    current = {p["id"]: p["dup_of"] for p in postings}
    changed = [(pid, dup) for pid, dup in target.items() if current[pid] != dup]
    repo.set_dup_of(conn, changed)
    return {"groups": len(found), "duplicates": sum(1 for v in target.values() if v),
            "changed": len(changed)}
