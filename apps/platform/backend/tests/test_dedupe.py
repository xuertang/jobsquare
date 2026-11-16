"""One job listed twice, and jobs already handled in job-ops."""
import pytest

from copilot import apply, db, dedupe, history, repo
from tests.conftest import add_posting

JD = ("Build the ledger that moves money for millions of people. You will own services in Python and Go, "
      "design for correctness under failure, and work with risk and compliance. " * 12)
OTHER_TEAM = ("Own the search ranking stack. You will train retrieval models, run online experiments and "
              "tune latency on a C++ serving path with the infrastructure group. " * 12)


def mid(conn, posting_id):
    return repo.match_for_posting(conn, posting_id)["id"]


def new_ids(conn):
    return [m["posting_id"] for m in repo.list_matches(conn)]


def dup_of(conn, posting_id):
    return repo.get_posting(conn, posting_id)["dup_of"]


# ------------------------------------------------------------- duplicates ---
def test_what_counts_as_the_same_job():
    def p(i, title, body, company=1):
        return {"id": i, "company_id": company, "title": title, "description": body}

    found = dedupe.groups([
        p(1, "Senior Software Engineer - Backend", JD),
        p(2, "Senior Software Engineer - Backend", JD),                          # second office
        p(3, "Senior Software Engineer, Platform", JD),                          # retitled, same text
        p(4, "Senior Software Engineer - Backend", JD + " Mountain View only."),  # one line differs
        p(5, "Senior Software Engineer - Backend", OTHER_TEAM),                  # same title, another team
        p(6, "Senior Software Engineer - Backend", JD, company=2),               # another company
        p(7, "Senior Software Engineer - Backend", ""),                          # description not fetched yet
    ])
    assert [sorted(x["id"] for x in g) for g in found] == [[1, 2, 3, 4]]


def test_a_repeat_listing_is_shown_once(client, db_path):
    with db.session(db_path) as conn:
        sf = add_posting(conn, external_id="1", title="Senior Software Engineer - Backend", description=JD,
                         location="San Francisco, California")
        mv = add_posting(conn, external_id="2", title="Senior Software Engineer - Backend", description=JD,
                         location="Mountain View, California")
        other = add_posting(conn, external_id="3", title="Senior Software Engineer - Backend",
                            description=OTHER_TEAM)
        assert dedupe.mark(conn) == {"groups": 1, "duplicates": 1, "changed": 1}
        assert dup_of(conn, mv) == sf and dup_of(conn, sf) is None and dup_of(conn, other) is None
        assert dedupe.mark(conn)["changed"] == 0, "marking again changes nothing"

    listed = client.get("/api/matches").json()
    assert [m["posting_id"] for m in listed["matches"]] == [other, sf] or \
        sorted(m["posting_id"] for m in listed["matches"]) == [sf, other]
    assert listed["counts"]["new"] == 2 and listed["counts"]["unscored"] == 2
    shown = next(m for m in listed["matches"] if m["posting_id"] == sf)
    assert [(d["posting_id"], d["location"]) for d in shown["also_listed"]] == [(mv, "Mountain View, California")]
    with db.session(db_path) as conn:
        assert [p["id"] for p in repo.unscored_matches(conn, 10)] != [], "the original is still scored"
        assert mv not in [p["id"] for p in repo.unscored_matches(conn, 10)], "the repeat costs no Claude call"

    # Dismissing the job dismisses it: its second listing does not take its place.
    client.post(f"/api/matches/{shown['id']}/dismiss")
    with db.session(db_path) as conn:
        dedupe.mark(conn)
        assert new_ids(conn) == [other]


def test_the_listing_you_acted_on_stands_for_the_job(conn):
    first = add_posting(conn, external_id="1", description=JD, location="San Francisco")
    second = add_posting(conn, external_id="2", description=JD, location="Mountain View")
    repo.set_match_state(conn, mid(conn, second), "dismissed")       # decided before the copy was noticed
    dedupe.mark(conn)
    assert dup_of(conn, first) == second and new_ids(conn) == [], "a dismissed job stays dismissed"

    # A listing that closed without a decision hands over to the copy that is still open.
    third = add_posting(conn, external_id="3", title="Staff Engineer", description=OTHER_TEAM)
    fourth = add_posting(conn, external_id="4", title="Staff Engineer", description=OTHER_TEAM)
    dedupe.mark(conn)
    assert dup_of(conn, fourth) == third
    conn.execute("UPDATE postings SET closed = 1 WHERE id = ?", (third,))
    dedupe.mark(conn)
    assert dup_of(conn, third) == fourth and new_ids(conn) == [fourth]


def test_a_job_is_applied_to_once_however_often_it_is_listed(client, db_path):
    with db.session(db_path) as conn:
        a = add_posting(conn, external_id="1", requisition_id="JR-1", description=JD, location="San Francisco")
        b = add_posting(conn, external_id="2", requisition_id="JR-2", description=JD, location="San Francisco")
        ids = [mid(conn, a), mid(conn, b)]
        # Both were approved before duplicates were marked, as happened with real data.
        for match in ids:
            apply.approve(conn, match)
        dedupe.mark(conn)
    queue = client.get("/api/applications").json()
    assert len(queue) == 2
    assert all(app["duplicate_of"] and app["duplicate_of"]["state"] == "waiting" for app in queue), \
        "each is flagged as a second listing of the other"

    with db.session(db_path) as conn:
        c = add_posting(conn, external_id="3", requisition_id="JR-3", description=JD, location="Remote")
        dedupe.mark(conn)
        third = mid(conn, c)
    out = client.post("/api/matches/batch", json={"action": "approve", "ids": [third]}).json()
    assert out["done"] == 0 and "Already in your pipeline" in out["skipped"][0]["reason"]


# ---------------------------------------------------------------- history ---
PIPELINE = """# jobsquare offer pipeline

## Pending

- [ ] https://job-boards.greenhouse.io/acme/jobs/8050010 | acme | Pending Role | Remote US | first_seen 2026-11-09 | eval 4.2/5 2026-11-09 #2659

## Done

- [x] https://job-boards.greenhouse.io/acme/jobs/8010010 | acme | Senior Software Engineer, Backend | San Francisco, CA | first_seen 2026-09-12 | eval 4.2/5 2026-09-14 #1500
- [x ] https://www.acme.com/careers/job/3172?gh_jid=8010020&gh_src=abc | acme | Platform Engineer | United States | Remote | first_seen 2026-09-23 | eval 4.0/5 2026-09-23 #1785
- [x] https://job-boards.greenhouse.io/acme/jobs/8010030 | acme | Data Engineer | NYC | first_seen 2026-10-25 | eval 3.3/5 2026-10-25 #2397 | done 2026-10-26 (rejected: low score)
- [x] https://jobs.lever.co/acme/9925-95f2 | acme | Search Engineer | NYC | first_seen 2026-08-14 | eval 4.5/5 2026-08-15 #750 | filled 2026-08-16 — 11 fields
- [x] https://job-boards.greenhouse.io/acme/jobs/8010050 | acme | Infra Engineer | SF | first_seen 2026-08-01 | eval 4.1/5 2026-08-02 #600 | done 2026-08-03 (applied)
- [x] https://job-boards.greenhouse.io/acme/jobs/8010060 | acme | Never Evaluated | SF | first_seen 2026-08-01
- [x] https://job-boards.greenhouse.io/acme/jobs/8099990 | acme | Staff Engineer, Ledger | SF | first_seen 2026-07-01 | eval 4.4/5 2026-07-02 #100
- not an entry
"""


def test_reading_a_pipeline_file():
    got = {e["title"]: (e["kind"], e["on"]) for e in history.parse_pipeline(PIPELINE)}
    assert got == {
        "Pending Role": ("pending", None),
        "Senior Software Engineer, Backend": ("applied", "2026-09-14"),     # plain tick on an evaluated entry
        "Platform Engineer": ("applied", "2026-09-23"),                     # hand-typed "[x ]", pipe in the location
        "Data Engineer": ("closed", "2026-10-26"),                          # closed with a reason: not an application
        "Search Engineer": ("applied", "2026-08-16"),                       # filled by apply mode
        "Infra Engineer": ("applied", "2026-08-03"),
        "Never Evaluated": ("closed", None),
        "Staff Engineer, Ledger": ("applied", "2026-07-02"),
    }


@pytest.mark.parametrize("url, key, ids", [
    ("https://job-boards.greenhouse.io/acme/jobs/8010010", "job-boards.greenhouse.io/acme/jobs/8010010", {"8010010"}),
    ("https://www.acme.com/careers/job/3172?gh_jid=8163172&gh_src=x", "acme.com/careers/job/3172?gh_jid=8163172",
     {"8163172"}),
    ("https://acme.wd5.myworkdayjobs.com/Careers/job/Santa-Clara/Engineer_JR2027101-1/apply?source=li",
     "acme.wd5.myworkdayjobs.com/careers/job/santa-clara/engineer_jr2027101-1", {"jr2027101"}),
    ("https://jobs.ashbyhq.com/acme/3c9a9729-7ff1-49e3-a388-f108745e4b41/application",
     "jobs.ashbyhq.com/acme/3c9a9729-7ff1-49e3-a388-f108745e4b41", {"3c9a9729-7ff1-49e3-a388-f108745e4b41"}),
])
def test_urls_are_compared_by_what_identifies_the_job(url, key, ids):
    assert history.url_key(url) == key
    assert ids <= history.job_ids(url)


def test_importing_history_stops_offering_jobs_already_applied_to(client, db_path):
    with db.session(db_path) as conn:
        by_url = add_posting(conn, external_id="8010010", title="Senior Software Engineer, Backend")
        by_id = add_posting(conn, external_id="8010020", title="Platform Engineer")          # history has a careers-site URL
        rejected = add_posting(conn, external_id="8010030", title="Data Engineer")           # closed there for a low score
        repost = add_posting(conn, external_id="8077770", title="Staff Engineer, Ledger")    # same title, new id
        fresh = add_posting(conn, external_id="8042420", title="Something New")
        queued = add_posting(conn, external_id="8010050", title="Infra Engineer")
        queued_app = apply.approve(conn, mid(conn, queued))["id"]

    out = client.post("/api/settings/import-pipeline", json={"text": PIPELINE}).json()
    assert (out["entries"], out["applied"], out["added"], out["dismissed"]) == (8, 5, 5, 2)
    assert out["queued"] == [{"id": queued_app, "company": "Acme", "title": "Infra Engineer", "when": "2026-08-03"}]
    assert client.get("/api/settings/history").json() == {"count": 5}

    new = {m["posting_id"]: m for m in client.get("/api/matches").json()["matches"]}
    assert set(new) == {rejected, repost, fresh}, "only the two postings applied to before left New"
    assert new[fresh]["handled_before"] is None and new[rejected]["handled_before"] is None
    assert new[repost]["handled_before"]["exact"] is False, "a new id with the same title is flagged, not hidden"
    assert new[repost]["handled_before"]["on"] == "2026-07-02"

    gone = {m["posting_id"]: m for m in client.get("/api/matches?state=dismissed").json()["matches"]}
    assert set(gone) == {by_url, by_id}
    assert "Ticked off in job-ops (eval 4.2/5), most likely applied on 2026-09-14." == gone[by_url]["note"]

    [app] = client.get("/api/applications").json()
    assert app["handled_before"]["on"] == "2026-08-03", "what is already queued is flagged, never removed"

    # Importing again adds and moves nothing.
    again = client.post("/api/settings/import-pipeline", json={"text": PIPELINE}).json()
    assert (again["added"], again["dismissed"]) == (0, 0)

    # A match you move back stays: it is not dismissed again by the next fetch.
    client.post(f"/api/matches/{gone[by_url]['id']}/restore")
    with db.session(db_path) as conn:
        assert history.reconcile(conn) == {"dismissed": 0}
        assert repo.get_match(conn, gone[by_url]["id"])["state"] == "new"
        # A posting fetched later that is in the history never reaches New.
        later = add_posting(conn, external_id="8099990", title="Staff Engineer, Ledger")
        assert history.reconcile(conn) == {"dismissed": 1}
        assert repo.match_for_posting(conn, later)["state"] == "dismissed"


def test_history_from_another_company_never_matches(conn):
    other = repo.upsert_company(conn, name="Globex", ats_type="greenhouse", board_token="globex")[0]
    same_title = add_posting(conn, external_id="1", company_id=other, title="Senior Software Engineer, Backend")
    same_id = add_posting(conn, external_id="8010020", company_id=other, title="Unrelated")
    conn.execute("UPDATE postings SET url = 'https://globex.example/a', apply_url = 'https://globex.example/b'")
    out = history.import_pipeline(conn, PIPELINE)
    assert out["dismissed"] == 0
    idx = history.index(conn)
    assert idx.lookup(repo.match_for_posting(conn, same_title)) is None
    assert idx.lookup(repo.match_for_posting(conn, same_id)) is None
