from types import SimpleNamespace

import pytest

from copilot import config, db, digest, llm, normalize, pipeline, repo, scoring, scraper, tasks
from copilot.scoring import Score
from tests.conftest import add_posting, add_resume

Job = scraper.modules().models.Job


def job(ext, title="Software Engineer", location="San Francisco, CA", source="greenhouse",
        **raw):
    return Job(source=source, company="acme", external_id=str(ext), title=title,
               url=f"https://example.com/{ext}", location=location, raw=raw)


def company(conn):
    return repo.get_company(conn, 1)


# ------------------------------------------------------------- normalize ---
def test_normalize_greenhouse_uses_hosted_board_for_apply():
    row = normalize.normalize(job(77, requisition_id="REQ-12"))
    assert row["apply_url"] == (
        "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=77")
    assert row["requisition_id"] == "REQ-12"
    assert row["ats_type"] == "greenhouse" and row["remote"] == 0


def test_requisition_placeholder_is_dropped():
    assert normalize.normalize(job(1, requisition_id="See Opening ID"))["requisition_id"] == ""


def test_normalize_lever_and_ashby_carry_description_and_apply_url():
    lever = Job(source="lever", company="acme", external_id="a", title="SWE",
                url="https://jobs.lever.co/acme/a", location="Remote",
                raw={"descriptionPlain": "Build things.", "workplaceType": "remote",
                     "lists": [{"text": "You have", "content": "<li>Python</li>"}]})
    row = normalize.normalize(lever)
    assert row["apply_url"] == "https://jobs.lever.co/acme/a/apply"
    assert "Build things." in row["description"] and "- Python" in row["description"]
    assert row["remote"] == 1

    ashby = Job(source="ashby", company="acme", external_id="b", title="SWE",
                url="https://jobs.ashbyhq.com/acme/b", location="San Francisco",
                raw={"descriptionPlain": "About the team", "isRemote": True,
                     "workplaceType": "Hybrid",
                     "secondaryLocations": [{"location": "New York"}]})
    row = normalize.normalize(ashby)
    assert row["apply_url"] == "https://jobs.ashbyhq.com/acme/b/application"
    assert row["location"] == "San Francisco; New York"
    assert row["remote"] == 0, "workplaceType wins over the unreliable isRemote flag"


def test_html_to_text():
    text = normalize.html_to_text("<p>Hello&nbsp;<b>world</b></p><ul><li>one</li><li>two</li></ul>"
                                  "<script>x()</script>")
    assert text == "Hello world\n\n- one\n- two"


def test_out_of_scope_sources_are_never_seeded():
    assert scraper.company_from_source({"ats": "linkedin", "company": "1337"}) is None
    assert scraper.company_from_source({"ats": "google", "query": "swe"}) is None
    wd = scraper.company_from_source({"ats": "workday", "company": "nvidia",
                                      "host": "nvidia.wd5.myworkdayjobs.com",
                                      "tenant": "nvidia", "site": "Ext"})
    assert wd["board_token"] == "https://nvidia.wd5.myworkdayjobs.com/en-US/Ext"
    assert scraper.source_for({"ats_type": "workday", "name": "Nvidia", **wd})["tenant"] == "nvidia"


# ------------------------------------------------------------ store_fetch ---
def test_store_fetch_dedups_and_closes(conn):
    out = pipeline.store_fetch(conn, company(conn), [job(1), job(2), job(2)], "")
    assert out == {"status": "ok", "new": 2, "closed": 0}
    out = pipeline.store_fetch(conn, company(conn), [job(2), job(3)], "")
    assert out == {"status": "ok", "new": 1, "closed": 1}
    rows = {r["external_id"]: r["closed"] for r in conn.execute("SELECT * FROM postings")}
    assert rows == {"1": 1, "2": 0, "3": 0}
    # A posting that comes back is reopened.
    pipeline.store_fetch(conn, company(conn), [job(1), job(2), job(3)], "")
    assert conn.execute("SELECT closed FROM postings WHERE external_id='1'").fetchone()[0] == 0


def test_empty_board_is_flagged_not_closed(conn):
    """A quiet zero looks exactly like a migrated or throttled board."""
    pipeline.store_fetch(conn, company(conn), [job(i) for i in range(5)], "")
    out = pipeline.store_fetch(conn, company(conn), [], "")
    assert out["status"] == "empty"
    assert conn.execute("SELECT COUNT(*) FROM postings WHERE closed = 0").fetchone()[0] == 5
    c = company(conn)
    assert c["last_status"] == "empty" and c["failures"] == 1 and "moved" in c["last_error"]


def test_shrunken_board_defers_closures_until_confirmed(conn):
    pipeline.store_fetch(conn, company(conn), [job(i) for i in range(20)], "")
    out = pipeline.store_fetch(conn, company(conn), [job(i) for i in range(3)], "")
    assert out["status"] == "suspect" and out["closed"] == 0
    out = pipeline.store_fetch(conn, company(conn), [job(i) for i in range(3)], "")
    assert out == {"status": "ok", "new": 0, "closed": 17}


def test_failed_fetch_is_recorded(conn):
    pipeline.store_fetch(conn, company(conn), [], "HTTPStatusError: 404")
    c = company(conn)
    assert c["last_status"] == "failed" and "404" in c["last_error"]


def test_refilter_creates_and_hides_matches(conn):
    pipeline.store_fetch(conn, company(conn), [
        job(1, "Senior Software Engineer"), job(2, "Account Executive"),
        job(3, "Software Engineer", "Berlin")], "")
    stats = pipeline.refilter(conn)
    assert stats["passed"] == 1 and stats["new_matches"] == 1
    assert stats["rejected_title"] == 1 and stats["rejected_location"] == 1
    assert [m["title"] for m in repo.list_matches(conn)] == ["Senior Software Engineer"]
    # Tighten the criteria: the match is hidden, not deleted, so a cached
    # score survives if the criteria are loosened again.
    repo.set_config(conn, "criteria", "search", {"levels": ["mid"]})
    pipeline.refilter(conn)
    assert repo.list_matches(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 1


# ---------------------------------------------------------------- scoring ---
def test_scoring_is_skipped_without_credentials(db_path, conn):
    add_posting(conn)
    conn.commit()
    out = pipeline.run_score(db_path)
    assert out["scored"] == 0 and "unscored" in out["skipped"]


def test_score_is_cached_per_posting(db_path, fake_llm):
    with db.session(db_path) as conn:
        add_resume(conn)
        add_posting(conn, external_id="1")
        add_posting(conn, external_id="2", title="Backend Engineer")
    fake = fake_llm(parsed=Score(score=140, rationale="Strong — fit\nGap: Go\nextra"))
    assert pipeline.run_score(db_path) == {"scored": 2, "failed": 0, "remaining": 0}
    with db.session(db_path) as conn:
        m = repo.list_matches(conn)[0]
    assert m["score"] == 100, "scores are clamped to 0-100"
    assert m["rationale"] == "Strong, fit\nGap: Go", "two lines, no em dashes"
    assert m["score_model"] == config.MODEL
    assert len(fake.calls) == 2
    assert pipeline.run_score(db_path)["scored"] == 0
    assert len(fake.calls) == 2, "a scored posting is never sent again"


def test_score_cap_limits_a_run(db_path, fake_llm):
    with db.session(db_path) as conn:
        add_resume(conn)
        for i in range(5):
            add_posting(conn, external_id=str(i))
    fake_llm(parsed=Score(score=70, rationale="a\nb"))
    out = pipeline.run_score(db_path, limit=2)
    assert out["scored"] == 2 and out["remaining"] == 3


def test_refusal_is_recorded_and_does_not_stop_the_run(db_path, fake_llm):
    with db.session(db_path) as conn:
        add_resume(conn)
        add_posting(conn)
    fake_llm(parsed=None, stop_reason="refusal")
    out = pipeline.run_score(db_path)
    assert out["scored"] == 0 and out["failed"] == 1
    with db.session(db_path) as conn:
        assert "declined" in repo.list_matches(conn)[0]["score_error"]


def test_nothing_is_scored_until_there_is_a_resume(db_path, fake_llm, profile):
    with db.session(db_path) as conn:
        add_posting(conn)
    fake = fake_llm(parsed=Score(score=70, rationale="a\nb"))
    out = pipeline.run_score(db_path)
    assert out["scored"] == 0 and "no resume" in out["skipped"]
    assert fake.calls == [], "a score with nothing to judge against is not worth a call"
    with db.session(db_path) as conn:
        assert repo.list_matches(conn)[0]["score"] is None
        # A work history in the profile is enough background to score against.
        repo.set_config(conn, "profile", "work_history", profile["work_history"])
    assert pipeline.run_score(db_path)["scored"] == 1


# ---------------------------------------------------------------- rescore ---
def scored_matches(db_path, n=3):
    """n postings scored against a first resume. Returns the resume id."""
    with db.session(db_path) as conn:
        resume_id = add_resume(conn, text="First draft. Python.")
        for i in range(n):
            add_posting(conn, external_id=str(i), title=f"Engineer {i}")
    return resume_id


def counts(db_path):
    with db.session(db_path) as conn:
        cur = scoring.current_basis(conn)
        return repo.rescore_counts(conn, cur["basis"], cur["resume_at"])


def test_rescore_replaces_scores_made_from_an_earlier_resume(db_path, fake_llm):
    resume_id = scored_matches(db_path)
    fake = fake_llm(parsed=Score(score=40, rationale="old\nold"))
    assert pipeline.run_score(db_path)["scored"] == 3
    assert counts(db_path) == {"scored": 3, "outdated": 0}
    assert pipeline.run_score(db_path, rescore="outdated") == {"scored": 0, "remaining": 0}

    with db.session(db_path) as conn:
        repo.update_resume(conn, resume_id, {"text": "Final resume. Payments, ledgers, Go."})
    assert counts(db_path) == {"scored": 3, "outdated": 3}
    with db.session(db_path) as conn:
        cur = scoring.current_basis(conn)
        rows = repo.list_matches(conn)
        assert all(scoring.outdated(m, cur) for m in rows), "the row rule matches the SQL rule"

    fake.parsed = Score(score=88, rationale="new\nnew")
    out = pipeline.run_score(db_path, rescore="outdated")
    assert out == {"scored": 3, "failed": 0, "remaining": 0}
    assert len(fake.calls) == 6
    assert "Final resume" in fake.calls[-1]["system"][-1]["text"]
    assert counts(db_path) == {"scored": 3, "outdated": 0}
    with db.session(db_path) as conn:
        rows = repo.list_matches(conn)
        assert {m["score"] for m in rows} == {88} and rows[0]["rationale"] == "new\nnew"
        assert not any(scoring.outdated(m, scoring.current_basis(conn)) for m in rows)
    assert pipeline.run_score(db_path, rescore="outdated")["scored"] == 0, "nothing left to redo"


def test_changed_preferences_also_outdate_a_score(db_path, fake_llm):
    scored_matches(db_path, n=1)
    fake_llm(parsed=Score(score=60, rationale="a\nb"))
    pipeline.run_score(db_path)
    with db.session(db_path) as conn:
        search = dict(repo.get_config(conn, "criteria", "search"))
        repo.set_config(conn, "criteria", "search", {**search, "max_age_days": 30})
    assert counts(db_path)["outdated"] == 0, "a filter change does not touch what a score is based on"
    with db.session(db_path) as conn:
        repo.set_config(conn, "criteria", "search", {**search, "preferences": "Remote only."})
    assert counts(db_path)["outdated"] == 1


def test_scores_from_before_the_fingerprint_are_dated_by_the_resume(db_path, fake_llm):
    """The case this was built for: matches scored on an empty profile, resume
    uploaded afterwards. Those rows carry no fingerprint."""
    with db.session(db_path) as conn:
        before = repo.match_for_posting(conn, add_posting(conn, external_id="1"))["id"]
        after = repo.match_for_posting(conn, add_posting(conn, external_id="2"))["id"]
        repo.set_score(conn, before, 55, "a\nb", "m")
        repo.set_score(conn, after, 66, "a\nb", "m")
        assert repo.rescore_counts(conn, "x", None) == {"scored": 2, "outdated": 0}, \
            "with no resume there is nothing newer to compare against"
        add_resume(conn)
        conn.execute("UPDATE matches SET scored_at = '2026-11-01T00:00:00+00:00' WHERE id = ?", (before,))
        conn.execute("UPDATE matches SET scored_at = '2099-01-01T00:00:00+00:00' WHERE id = ?", (after,))
        cur = scoring.current_basis(conn)
        flags = {m["id"]: scoring.outdated(m, cur) for m in repo.list_matches(conn)}
    assert flags == {before: True, after: False}
    assert counts(db_path) == {"scored": 2, "outdated": 1}
    fake = fake_llm(parsed=Score(score=90, rationale="a\nb"))
    assert pipeline.run_score(db_path, rescore="outdated")["scored"] == 1
    assert len(fake.calls) == 1
    with db.session(db_path) as conn:
        assert repo.get_match(conn, before)["score"] == 90
        assert repo.get_match(conn, after)["score"] == 66
    assert counts(db_path)["outdated"] == 0


def test_rescore_all_skips_what_no_longer_matters(db_path, fake_llm):
    scored_matches(db_path, n=5)
    fake = fake_llm(parsed=Score(score=50, rationale="a\nb"))
    pipeline.run_score(db_path)
    with db.session(db_path) as conn:
        ids = [m["id"] for m in repo.list_matches(conn)]
        repo.set_match_state(conn, ids[0], "dismissed")
        conn.execute("UPDATE postings SET closed = 1 WHERE id = "
                     "(SELECT posting_id FROM matches WHERE id = ?)", (ids[1],))
        conn.execute("UPDATE matches SET passes_filter = 0 WHERE id = ?", (ids[2],))
        submitted = repo.get_match(conn, ids[3])["posting_id"]
        conn.execute("INSERT INTO applications(posting_id, state, created_at, updated_at) "
                     "VALUES (?, 'submitted', ?, ?)", (submitted, db.now(), db.now()))
        repo.set_match_state(conn, ids[3], "approved")
    assert counts(db_path) == {"scored": 1, "outdated": 0}
    fake.calls.clear()
    fake.parsed = Score(score=77, rationale="a\nb")
    assert pipeline.run_score(db_path, rescore="all")["scored"] == 1
    assert len(fake.calls) == 1
    with db.session(db_path) as conn:
        assert [repo.get_match(conn, i)["score"] for i in ids] == [50, 50, 50, 50, 77]


def test_a_failed_rescore_keeps_the_old_score(db_path, fake_llm):
    resume_id = scored_matches(db_path, n=1)
    fake = fake_llm(parsed=Score(score=64, rationale="keep\nme"))
    pipeline.run_score(db_path)
    with db.session(db_path) as conn:
        repo.update_resume(conn, resume_id, {"text": "Changed."})
    fake.parsed, fake.stop_reason = None, "refusal"
    out = pipeline.run_score(db_path, rescore="outdated")
    assert out == {"scored": 0, "failed": 1, "remaining": 0}
    with db.session(db_path) as conn:
        m = repo.list_matches(conn)[0]
    assert (m["score"], m["rationale"], m["score_error"]) == (64, "keep\nme", None)
    assert counts(db_path)["outdated"] == 1, "still owed, so the next rescore retries it"


def test_scores_are_saved_chunk_by_chunk_and_a_rescore_can_be_stopped(db_path, fake_llm, monkeypatch):
    monkeypatch.setattr(pipeline, "SCORE_CHUNK", 2)
    resume_id = scored_matches(db_path, n=5)
    fake_llm(parsed=Score(score=30, rationale="a\nb"))
    assert pipeline.run_score(db_path) == {"scored": 5, "failed": 0, "remaining": 0}
    with db.session(db_path) as conn:
        repo.update_resume(conn, resume_id, {"text": "Changed."})
    fake_llm(parsed=Score(score=80, rationale="a\nb"))
    asked = []

    def stop_after_first_chunk():
        asked.append(counts(db_path)["outdated"])
        return len(asked) > 1

    out = pipeline.run_score(db_path, rescore="outdated", should_stop=stop_after_first_chunk)
    assert out == {"scored": 2, "failed": 0, "remaining": 3, "stopped": True}
    assert asked == [5, 3], "the first chunk was already saved when the stop was checked"
    assert counts(db_path) == {"scored": 5, "outdated": 3}


def test_bulk_rescore_runs_as_a_task_and_stops_when_cancelled(db_path, fake_llm, monkeypatch):
    monkeypatch.setattr(pipeline, "SCORE_CHUNK", 1)
    resume_id = scored_matches(db_path, n=3)
    fake_llm(parsed=Score(score=30, rationale="a\nb"))
    pipeline.run_score(db_path)
    with db.session(db_path) as conn:
        repo.update_resume(conn, resume_id, {"text": "Changed."})

    def cancel_after_one(kwargs):
        with db.session(db_path) as conn:
            repo.cancel_tasks(conn, tasks.RESCORE_KEY)   # what the Stop button does
        return Score(score=95, rationale="a\nb")

    fake_llm(parsed=cancel_after_one)
    with db.session(db_path) as conn:
        tid, created = repo.enqueue(conn, "score", {"rescore": "outdated"},
                                    dedupe_key=tasks.RESCORE_KEY)
        assert created and not repo.enqueue(conn, "score", {"rescore": "all"},
                                            dedupe_key=tasks.RESCORE_KEY)[1], "one at a time"
    assert tasks.run_pending(db_path) == 1
    with db.session(db_path) as conn:
        assert repo.get_task(conn, tid)["result"] == {
            "scored": 1, "failed": 0, "remaining": 2, "stopped": True}
    assert counts(db_path) == {"scored": 3, "outdated": 2}


def test_existing_database_gains_the_fingerprint_column(tmp_path):
    """A database created before this release has no score_basis column."""
    import sqlite3
    path = tmp_path / "old.db"
    old = db.SCHEMA.read_text().replace(
        "  score_basis   TEXT,                       -- fingerprint of the resume and "
        "preferences scored against\n", "")
    assert "score_basis" not in old
    raw = sqlite3.connect(path)
    raw.executescript(old)
    raw.execute("INSERT INTO companies(name, ats_type, board_token, created_at) "
                "VALUES ('Acme', 'greenhouse', 'acme', '2026-01-01')")
    raw.execute("INSERT INTO postings(company_id, external_id, title, url, ats_type, first_seen, "
                "last_seen) VALUES (1, '1', 'Engineer', 'u', 'greenhouse', '2026-01-01', '2026-01-01')")
    raw.execute("INSERT INTO matches(posting_id, score, rationale, scored_at, created_at, updated_at) "
                "VALUES (1, 71, 'a', '2026-01-02', '2026-01-01', '2026-01-01')")
    raw.commit()
    raw.close()
    db.init(path)
    db.init(path)   # and starting again is a no-op
    with db.session(path) as conn:
        m = repo.list_matches(conn)[0]
        assert (m["score"], m["score_basis"]) == (71, None), "old scores survive, unfingerprinted"
        repo.set_score(conn, m["id"], 80, "b", "m", "abc")
        assert repo.get_match(conn, m["id"])["score_basis"] == "abc"


# ----------------------------------------------------------------- digest ---
def test_digest_links_into_the_dashboard(db_path, monkeypatch):
    with db.session(db_path) as conn:
        hi = add_posting(conn, external_id="1")
        lo = add_posting(conn, external_id="2", title="Backend Engineer")
        repo.set_score(conn, repo.match_for_posting(conn, hi)["id"], 91, "a\nb", "m")
        repo.set_score(conn, repo.match_for_posting(conn, lo)["id"], 40, "a\nb", "m")
    sent = []
    monkeypatch.setattr(scraper.modules().notify, "dispatch",
                        lambda new, changed: sent.append((new, changed)))
    assert digest.run_digest(db_path) == {"sent": 1}
    (new, changed), = sent
    assert changed == [] and new[0].title.startswith("[91] ")
    assert new[0].url == f"{config.DASHBOARD_URL}/postings/{hi}"
    assert digest.run_digest(db_path) == {"sent": 0}, "a match is only announced once"


# ------------------------------------------------------------------ tasks ---
def test_task_queue_dedupes_runs_and_recovers(db_path, monkeypatch):
    monkeypatch.setitem(tasks.HANDLERS, "fetch", lambda p, payload: {"ran": payload})
    with db.session(db_path) as conn:
        first, created = repo.enqueue(conn, "fetch", {"company_ids": [1]}, dedupe_key="fetch")
        again, created_again = repo.enqueue(conn, "fetch", dedupe_key="fetch")
        assert created and not created_again and first == again
    assert tasks.run_pending(db_path) == 1
    with db.session(db_path) as conn:
        t = repo.get_task(conn, first)
        assert t["state"] == "done" and t["result"] == {"ran": {"company_ids": [1]}}
        # A task left 'running' by a crash goes back on the queue at startup.
        tid, _ = repo.enqueue(conn, "fetch")
        repo.claim_task(conn, ["fetch"])
        assert repo.recover_tasks(conn, tasks.IN_PROCESS) == 1
        assert repo.get_task(conn, tid)["state"] == "queued"


def test_failing_task_is_recorded_not_raised(db_path, monkeypatch):
    def boom(p, payload):
        raise RuntimeError("board exploded")
    monkeypatch.setitem(tasks.HANDLERS, "fetch", boom)
    with db.session(db_path) as conn:
        tid, _ = repo.enqueue(conn, "fetch")
    tasks.run_pending(db_path)
    with db.session(db_path) as conn:
        t = repo.get_task(conn, tid)
    assert t["state"] == "failed" and "board exploded" in t["error"]


# -------------------------------------------------------------------- llm ---
def test_llm_request_shape(fake_llm):
    fake = fake_llm(parsed=Score(score=1, rationale="x"))
    system = llm.system_blocks("instructions", "<resume>stable</resume>")
    llm.structured(system, "posting", Score, effort="low")
    call = fake.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["fallbacks"] == "default"
    assert call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["output_config"] == {"effort": "low"}
    assert call["thinking"] == {"type": "adaptive"}
    assert call["output_format"] is Score
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "temperature" not in call
    # The per-posting part is the user turn, after the cached prefix.
    assert call["messages"] == [{"role": "user", "content": "posting"}]


def test_llm_refusal_and_unavailable(fake_llm, monkeypatch):
    fake_llm(parsed=None, stop_reason="refusal")
    with pytest.raises(llm.LLMRefused):
        llm.structured([], "x", Score)
    monkeypatch.setenv("COPILOT_LLM", "off")
    with pytest.raises(llm.LLMUnavailable):
        llm.client()


def test_redact_and_plain():
    text = llm.redact("Alex Rivera | alex.r+jobs@example.com | +1 (415) 555-0199 | 7 years")
    assert "example.com" not in text and "555" not in text and "7 years" in text
    assert llm.plain("Great team — strong fit – really") == "Great team, strong fit, really"


# ------------------------------------------------------------ display names ---
def test_slug_names_are_replaced_once_and_hand_edits_survive(db_path, monkeypatch):
    """'janestreet' becomes 'Jane Street' on the first fetch. A name set in
    Settings carries no auto flag, so it is never overwritten."""
    with db.session(db_path) as conn:
        fields = scraper.company_from_source({"ats": "greenhouse", "company": "janestreet"})
        assert fields["name"] == "Janestreet" and fields["board_config"]["_auto_name"]
        auto, _ = repo.upsert_company(conn, **fields)
        manual, _ = repo.upsert_company(conn, name="My Name", ats_type="lever", board_token="acme2")
        companies = repo.list_companies(conn)
    asked = []

    async def fake_names(todo):
        asked.extend(c["board_token"] for c in todo)
        return {auto: "Jane Street"}
    monkeypatch.setattr(pipeline, "_resolve_names", fake_names)
    assert pipeline.resolve_names(db_path, companies) == 1
    assert asked == ["janestreet"], "only auto-named boards are looked up"
    with db.session(db_path) as conn:
        c = repo.get_company(conn, auto)
        assert c["name"] == "Jane Street" and "_auto_name" not in c["board_config"]
        assert repo.get_company(conn, manual)["name"] == "My Name"
        assert "_auto_name" not in scraper.source_for(c)
        assert pipeline.resolve_names(db_path, repo.list_companies(conn)) == 0
