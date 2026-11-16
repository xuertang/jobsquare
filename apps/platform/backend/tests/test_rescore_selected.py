"""Rescoring the ticked matches against a chosen resume, and what follows
from a match being judged against a resume of its own."""
import pytest

from copilot import apply, db, pipeline, repo, scoring, tasks
from copilot.scoring import Score
from tests.conftest import add_posting

GENERAL = "Alex Rivera. Seven years building payment ledgers in Python."
ML = "Alex Rivera. Trained ranking models and ran feature pipelines."
NETWORK = "Alex Rivera. Operated BGP backbones and load balancers."


def resumes(conn):
    """General (default), ML and Network, the last two with keywords and a file."""
    general = repo.add_resume(conn, label="General", text=GENERAL, path="resumes/1-g.pdf",
                              is_default=True)
    ml = repo.add_resume(conn, label="ML", text=ML, keywords="AI, ML", path="resumes/2-ml.pdf")
    network = repo.add_resume(conn, label="Network", text=NETWORK, keywords="Network,Infra",
                              path="resumes/3-n.pdf")
    return general, ml, network


def by_resume(fake):
    """Echo which resume a call was scored against, as the score."""
    def parsed(kwargs):
        system = kwargs["system"][-1]["text"]
        score = 91 if "ranking models" in system else 72 if "BGP" in system else 55
        return Score(score=score, rationale="fits\ngap")
    return fake(parsed=parsed)


def matches(client, state="new"):
    return {m["title"]: m for m in client.get(f"/api/matches?state={state}").json()["matches"]}


@pytest.mark.parametrize("keywords, title, hits", [
    ("AI, ML", "Machine Learning Engineer, AI Platform", 1),
    ("AI, ML", "Senior Software Engineer, AI/ML", 2),
    ("AI, ML", "Senior Software Engineer, Retail Domain", 0),     # "ai" inside reTAIl, domAIn
    ("AI, ML", "Frontend Engineer (HTML, CSS)", 0),               # "ml" inside htML
    ("AI, ML", "Engineer, Email Claims Training", 0),
    ("Network,Infra", "Software Engineer, Infrastructure", 1),    # a longer keyword may start a word
    ("Network,Infra", "Networking Engineer", 1),
    ("Network,Infra", "Senior Engineer, Social Graph", 0),
    ("payments, fintech", "Staff Engineer, Payments", 1),
    ("", "Anything", 0),
])
def test_resume_keywords_match_words_not_fragments(keywords, title, hits):
    assert scoring.keyword_hits(keywords, {"title": title}) == hits
    assert scoring.keyword_hits(keywords, {"title": "Engineer", "department": title}) == hits


def test_rescoring_the_ticked_matches_against_a_chosen_resume(client, db_path, fake_llm):
    with db.session(db_path) as conn:
        general, ml, network = resumes(conn)
        for ext, title in (("1", "Machine Learning Engineer"), ("2", "Backend Engineer"),
                           ("3", "Search Engineer")):
            match = repo.match_for_posting(conn, add_posting(conn, external_id=ext, title=title))
            repo.set_score(conn, match["id"], 55, "old\nold", "m",
                           scoring.current_basis(conn)["basis"])
    got = matches(client)
    assert all(m["resume_label"] is None and not m["score_outdated"] for m in got.values())
    picked = [got["Machine Learning Engineer"]["id"], got["Backend Engineer"]["id"]]

    assert client.post("/api/matches/rescore-selected",
                       json={"ids": picked, "resume": ml}).status_code == 409        # no LLM
    fake = by_resume(fake_llm)
    assert client.post("/api/matches/rescore-selected", json={"ids": []}).status_code == 422
    assert client.post("/api/matches/rescore-selected",
                       json={"ids": picked, "resume": 999}).status_code == 404
    assert client.post("/api/matches/rescore-selected",
                       json={"ids": [987654], "resume": ml}).status_code == 404

    out = client.post("/api/matches/rescore-selected", json={"ids": picked, "resume": ml}).json()
    assert (out["count"], out["against"]) == (2, {"ML": 2})
    assert out["task"]["payload"]["match_ids"] == sorted(picked)

    # Until the new scores arrive, the old ones stay and say they are on their way out.
    got = matches(client)
    assert [(got[t]["score"], got[t]["rescoring"], got[t]["score_outdated"])
            for t in ("Machine Learning Engineer", "Backend Engineer", "Search Engineer")] \
        == [(55, True, True), (55, True, True), (55, False, False)]
    state = client.get("/api/matches/rescore").json()
    assert (state["rescoring"], state["selected"], state["outdated"]) == (True, 2, 2)

    assert tasks.run_pending(db_path) == 1
    assert len(fake.calls) == 2 and all("ranking models" in c["system"][-1]["text"] for c in fake.calls)
    got = matches(client)
    assert [(got[t]["score"], got[t]["resume_label"], got[t]["rescoring"], got[t]["score_outdated"])
            for t in ("Machine Learning Engineer", "Backend Engineer", "Search Engineer")] \
        == [(91, "ML", False, False), (91, "ML", False, False), (55, None, False, False)]
    state = client.get("/api/matches/rescore").json()
    assert (state["rescoring"], state["selected"], state["outdated"]) == (False, 0, 0)

    # A bulk rescore keeps each match on its own resume: nothing flips back to General.
    client.post("/api/matches/rescore", json={"scope": "all"})
    assert tasks.run_pending(db_path) == 1
    got = matches(client)
    assert [got[t]["score"] for t in ("Machine Learning Engineer", "Backend Engineer",
                                      "Search Engineer")] == [91, 91, 55]

    # Editing that resume outdates only the scores made from it.
    client.patch(f"/api/settings/resumes/{ml}", json={"text": ML + " Also shipped LLM evals."})
    got = matches(client)
    assert [got[t]["score_outdated"] for t in ("Machine Learning Engineer", "Backend Engineer",
                                               "Search Engineer")] == [True, True, False]
    assert client.get("/api/matches/rescore").json()["outdated"] == 2

    # Deleting it hands its matches back to the default resume, to be rescored.
    client.delete(f"/api/settings/resumes/{ml}")
    got = matches(client)
    assert got["Backend Engineer"]["resume_label"] is None and got["Backend Engineer"]["score_outdated"]
    client.post("/api/matches/rescore", json={"scope": "outdated"})
    tasks.run_pending(db_path)
    assert matches(client)["Backend Engineer"]["score"] == 55


def test_auto_gives_each_match_the_resume_its_title_calls_for(client, db_path, fake_llm):
    with db.session(db_path) as conn:
        general, ml, network = resumes(conn)
        for ext, title in (("1", "Senior Engineer, AI Platform"), ("2", "Software Engineer, Infrastructure"),
                           ("3", "Senior Engineer, Retail Checkout"), ("4", "Unscored Role, ML")):
            match = repo.match_for_posting(conn, add_posting(conn, external_id=ext, title=title))
            if ext != "4":
                repo.set_score(conn, match["id"], 40, "old\nold", "m")
        # One judged against ML by hand earlier: auto follows the keywords, so it moves.
        retail = repo.match_for_posting(conn, 3)["id"]
        repo.set_match_resume(conn, retail, ml)
    by_resume(fake_llm)
    ids = [m["id"] for m in matches(client).values()]
    out = client.post("/api/matches/rescore-selected", json={"ids": ids}).json()
    assert out["against"] == {"ML": 2, "Network": 1, "General": 1}
    assert tasks.run_pending(db_path) == 1
    got = matches(client)
    assert {t: (m["score"], m["resume_label"]) for t, m in got.items()} == {
        "Senior Engineer, AI Platform": (91, "ML"),
        "Software Engineer, Infrastructure": (72, "Network"),
        "Senior Engineer, Retail Checkout": (55, None),
        "Unscored Role, ML": (91, "ML"),
    }


def test_a_new_posting_is_scored_against_the_resume_its_title_calls_for(db_path, fake_llm):
    with db.session(db_path) as conn:
        general, ml, network = resumes(conn)
        add_posting(conn, external_id="1", title="Machine Learning Engineer, ML Platform")
        add_posting(conn, external_id="2", title="Backend Engineer")
    fake = by_resume(fake_llm)
    assert pipeline.run_score(db_path)["scored"] == 2
    with db.session(db_path) as conn:
        got = {m["title"]: m for m in repo.list_matches(conn)}
        cur = scoring.current_basis(conn)
        assert got["Machine Learning Engineer, ML Platform"]["resume_label"] == "ML"
        assert got["Machine Learning Engineer, ML Platform"]["score"] == 91
        assert got["Backend Engineer"]["resume_id"] is None and got["Backend Engineer"]["score"] == 55
        assert not any(scoring.outdated(m, cur) for m in got.values())
        assert repo.rescore_counts(conn, cur["basis"], cur["resume_at"], cur["pinned"]) == {
            "scored": 2, "outdated": 0}
    # A second run scores nothing again.
    assert pipeline.run_score(db_path)["scored"] == 0 and len(fake.calls) == 2


def test_approving_sends_the_resume_the_match_was_scored_against(conn):
    general, ml, network = resumes(conn)
    plain = repo.match_for_posting(conn, add_posting(conn, external_id="1", title="Backend Engineer"))
    keyed = repo.match_for_posting(conn, add_posting(conn, external_id="2", title="Network Engineer"))
    chosen = repo.match_for_posting(conn, add_posting(conn, external_id="3", title="Backend Engineer II"))
    repo.set_match_resume(conn, chosen["id"], ml)
    assert apply.approve(conn, plain["id"])["resume_variant"] == "General"
    assert apply.approve(conn, keyed["id"])["resume_variant"] == "Network"     # by its keywords, as before
    assert apply.approve(conn, chosen["id"])["resume_variant"] == "ML"         # the one it was judged against


def test_a_resume_without_text_cannot_be_scored_against(client, db_path, fake_llm):
    with db.session(db_path) as conn:
        resumes(conn)
        empty = repo.add_resume(conn, label="Scan", text="", path="resumes/4-scan.pdf")
        match = repo.match_for_posting(conn, add_posting(conn))
    by_resume(fake_llm)
    r = client.post("/api/matches/rescore-selected", json={"ids": [match["id"]], "resume": empty})
    assert r.status_code == 409 and "no text" in r.json()["detail"]
    assert client.get("/api/matches/rescore").json()["rescoring"] is False


def test_stop_cancels_a_hand_picked_rescore(client, db_path, fake_llm):
    with db.session(db_path) as conn:
        general, ml, network = resumes(conn)
        ids = [repo.match_for_posting(conn, add_posting(conn, external_id=str(i)))["id"] for i in range(3)]
    fake = by_resume(fake_llm)
    client.post("/api/matches/rescore-selected", json={"ids": ids[:2], "resume": ml})
    client.post("/api/matches/rescore-selected", json={"ids": ids[2:], "resume": network})   # a second batch queues too
    assert client.get("/api/matches/rescore").json()["selected"] == 3
    assert client.post("/api/matches/rescore/stop").json() == {"stopped": True}
    assert tasks.run_pending(db_path) == 0 and fake.calls == []
    state = client.get("/api/matches/rescore").json()
    assert (state["rescoring"], state["selected"]) == (False, 0)


def test_existing_database_gains_the_resume_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db.init(path)
    raw = sqlite3.connect(path)
    raw.execute("ALTER TABLE matches DROP COLUMN resume_id")
    raw.commit()
    raw.close()
    db.init(path)
    with db.session(path) as conn:
        assert "resume_id" in {r["name"] for r in conn.execute("PRAGMA table_info(matches)")}
