"""Launching every waiting fill at once, and taking the queued ones back."""
from copilot import apply, db, dedupe, repo, seed, tasks
from tests.conftest import add_posting
from tests.test_dedupe import JD, PIPELINE, mid


def approve(conn, score, **kw):
    """A posting approved for apply, with a score. Returns the application id."""
    posting = add_posting(conn, **kw)
    match = mid(conn, posting)
    conn.execute("UPDATE matches SET score = ? WHERE id = ?", (score, match))
    return apply.approve(conn, match)["id"]


def queue(client):
    return {a["id"]: a for a in client.get("/api/applications").json()}


def claim(client):
    task = client.post("/api/worker/claim").json()["task"]
    return task and task["application_id"]


def set_cap(conn, cap):
    repo.set_config(conn, "criteria", "app", {**seed.DEFAULT_APP, "daily_apply_cap": cap})


def test_launch_all_queues_every_waiting_application_best_first(client, db_path):
    with db.session(db_path) as conn:
        low = approve(conn, 61, external_id="1", title="Backend Engineer")
        top = approve(conn, 93, external_id="2", title="Platform Engineer")
        mine = approve(conn, 88, external_id="3", title="Search Engineer")
        mid_ = approve(conn, 77, external_id="4", title="Data Engineer")
        workday = approve(conn, 99, external_id="5", title="Infra Engineer", ats_type="workday")
    # One I am filling in my own browser: a batch launch leaves it with me.
    client.post(f"/api/applications/{mine}/manual", json={"reason": "Opened in your own browser."})

    assert client.post("/api/worker/claim").json() == {"task": None, "open_at_once": 10}
    out = client.post("/api/applications/launch-all").json()
    assert out == {"queued": 3, "skipped": [], "held": 0, "cap": 0}
    apps = queue(client)
    assert {i for i, a in apps.items() if a["fill_task"]} == {low, top, mid_}
    assert apps[mine]["state"] == "needs_manual" and apps[workday]["state"] == "needs_manual"

    # Pressing it twice queues nothing twice.
    assert client.post("/api/applications/launch-all").json()["queued"] == 0

    # The worker gets them best score first, and only as fast as it asks.
    assert claim(client) == top
    assert queue(client)[top]["state"] == "filling"

    # Cancelling the queue leaves the form that is already open alone.
    assert client.post("/api/applications/cancel-queued").json() == {"cancelled": 2}
    apps = queue(client)
    assert apps[top]["fill_task"]["state"] == "running"
    assert apps[mid_]["fill_task"] is None and apps[low]["fill_task"] is None
    assert apps[mid_]["state"] == "waiting" and apps[low]["state"] == "waiting"
    assert claim(client) is None

    # Launching again picks up only what is not already with the worker.
    assert client.post("/api/applications/launch-all").json()["queued"] == 2
    assert [claim(client), claim(client), claim(client)] == [mid_, low, None]


def test_launch_all_leaves_out_what_you_may_have_applied_to(client, db_path):
    with db.session(db_path) as conn:
        fresh = approve(conn, 90, external_id="8042420", title="Something New",
                        description="Build the notifications service.")
        before = approve(conn, 85, external_id="8010050", title="Infra Engineer",
                         description="Run the build fleet.")                          # applied in job-ops
        first = approve(conn, 80, external_id="11", requisition_id="JR-1", description=JD,
                        title="Ledger Engineer")
        second = approve(conn, 70, external_id="12", requisition_id="JR-2", description=JD,
                         title="Ledger Engineer")                                     # the same job, listed again
        closed = approve(conn, 60, external_id="13", title="Closed Role",
                         description="Maintain the billing exports.")
        conn.execute("UPDATE postings SET closed = 1 WHERE external_id = '13'")
        dedupe.mark(conn)
    client.post("/api/settings/import-pipeline", json={"text": PIPELINE})

    out = client.post("/api/applications/launch-all").json()
    assert out["queued"] == 2 and out["held"] == 0
    reasons = {s["id"]: s["reason"] for s in out["skipped"]}
    assert set(reasons) == {before, second, closed}
    assert reasons[before].startswith("You handled this posting before, in job-ops (2026-08-03).")
    assert "already with the worker" in reasons[second] and "apply once" in reasons[second]
    assert reasons[closed] == "This posting has closed."
    assert out["skipped"][0] == {"id": before, "title": "Infra Engineer", "company": "Acme",
                                 "reason": reasons[before]}
    apps = queue(client)
    assert {i for i, a in apps.items() if a["fill_task"]} == {fresh, first}

    # A skipped one is still yours to launch on its own.
    assert client.post(f"/api/applications/{before}/launch").json()["fill_task"]["state"] == "queued"


def test_a_twin_in_the_manual_queue_holds_the_other_listing_back(client, db_path):
    with db.session(db_path) as conn:
        first = approve(conn, 80, external_id="11", requisition_id="JR-1", description=JD)
        second = approve(conn, 70, external_id="12", requisition_id="JR-2", description=JD)
        dedupe.mark(conn)
    client.post(f"/api/applications/{first}/manual", json={"reason": "Opened in your own browser."})
    out = client.post("/api/applications/launch-all").json()
    assert out["queued"] == 0
    assert [s["id"] for s in out["skipped"]] == [second]
    assert "already in the manual queue" in out["skipped"][0]["reason"]


def test_launch_all_stops_at_the_daily_cap(client, db_path):
    with db.session(db_path) as conn:
        done = approve(conn, 95, external_id="1")
        open_ = approve(conn, 90, external_id="2")
        ids = [approve(conn, 80 - i, external_id=str(10 + i)) for i in range(4)]
        apply.finalize(conn, done)                      # one submitted today
        apply.launch(conn, open_)
        set_cap(conn, 4)
    assert claim(client) == open_                       # one form already open in the worker

    # Cap 4, one submitted, one open: room for two more.
    out = client.post("/api/applications/launch-all").json()
    assert (out["queued"], out["held"], out["cap"], out["skipped"]) == (2, 2, 4, [])
    apps = queue(client)
    assert [i for i in ids if apps[i]["fill_task"]] == ids[:2], "the best two"

    # A queue that outlives the cap is not opened: the cap is checked again at the door.
    with db.session(db_path) as conn:
        set_cap(conn, 1)
    assert claim(client) is None
    apps = queue(client)
    for i in ids[:2]:
        assert apps[i]["fill_task"] is None and apps[i]["state"] == "waiting"
        assert "daily cap of 1" in apps[i]["manual_reason"]
    assert client.post("/api/applications/launch-all").json() == {
        "queued": 0, "skipped": [], "held": 4, "cap": 1}


def test_the_worker_is_told_how_many_forms_to_open_together(client, db_path):
    assert client.get("/api/status").json()["worker"]["open_at_once"] == 10
    saved = client.put("/api/settings/criteria", json={"app": {"open_at_once": 6}})
    assert saved.json()["app"]["open_at_once"] == 6
    assert client.post("/api/worker/claim").json() == {"task": None, "open_at_once": 6}
    assert client.get("/api/status").json()["worker"]["open_at_once"] == 6

    with db.session(db_path) as conn:
        app = approve(conn, 80, external_id="1")
    client.post(f"/api/applications/{app}/launch")
    out = client.post("/api/worker/claim").json()
    assert out["open_at_once"] == 6 and out["task"]["application_id"] == app

    # A typo must not open the whole queue, and zero forms is not a batch.
    for bad in (0, 31, 500):
        r = client.put("/api/settings/criteria", json={"app": {"open_at_once": bad}})
        assert r.status_code == 400 and "between 1 and 30" in r.json()["detail"]
    assert client.post("/api/worker/claim").json()["open_at_once"] == 6


def test_a_form_the_worker_dropped_is_not_left_open(client, db_path):
    """The worker was killed with a filled form open. The queue must not go on
    saying a form is open, and Launch all must be able to pick it up again."""
    with db.session(db_path) as conn:
        gone = approve(conn, 90, external_id="1", description="Run the build fleet.")
        live = approve(conn, 80, external_id="2", description="Build the notifications service.")
    client.post("/api/applications/launch-all")
    assert [claim(client), claim(client)] == [gone, live]
    with db.session(db_path) as conn:
        for app in (gone, live):
            repo.update_application(conn, app, {"state": "paused"})     # filled, with you
        # The worker holding the first one died: no heartbeat for a long time.
        conn.execute("UPDATE tasks SET heartbeat = '2020-01-01T00:00:00+00:00' "
                     "WHERE dedupe_key = ?", (f"fill:{gone}",))

    assert tasks.release_stale_fills(db_path) == 2      # the task, then its form
    apps = queue(client)
    assert apps[gone]["state"] == "waiting" and apps[gone]["fill_task"] is None
    assert "let go of this form" in apps[gone]["manual_reason"]
    assert apps[live]["state"] == "paused" and apps[live]["fill_task"]["state"] == "running"
    assert tasks.release_stale_fills(db_path) == 0, "a form with a live worker is left alone"
    assert client.post("/api/applications/launch-all").json()["queued"] == 1
    assert queue(client)[gone]["fill_task"]["state"] == "queued"


def test_the_worker_is_told_how_fast_to_fill(client, db_path):
    with db.session(db_path) as conn:
        one = approve(conn, 90, external_id="1", description="Run the build fleet.")
        two = approve(conn, 80, external_id="2", description="Build the notifications service.")
    client.post("/api/applications/launch-all")
    task = client.post("/api/worker/claim").json()["task"]
    assert task["application_id"] == one
    assert task["pace"] == {"key_ms": 80, "field_ms": 400}, "typed, by default"

    saved = client.put("/api/settings/criteria", json={"app": {"type_delay_ms": 0,
                                                               "field_pause_ms": 0}})
    assert saved.status_code == 200
    task = client.post("/api/worker/claim").json()["task"]
    assert task["application_id"] == two and task["pace"] == {"key_ms": 0, "field_ms": 0}

    for bad in ({"type_delay_ms": -1}, {"type_delay_ms": 501},
                {"field_pause_ms": -1}, {"field_pause_ms": 5001}):
        r = client.put("/api/settings/criteria", json={"app": bad})
        assert r.status_code == 400 and "between 0 and" in r.json()["detail"]
