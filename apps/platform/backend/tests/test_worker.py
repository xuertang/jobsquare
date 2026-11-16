"""The worker loop end to end: fill, pause, pick up the user's edits, notice
the confirmation page, record what was really submitted. The API is replaced
by an in-memory fake that uses the real planner; the form is a local page."""
import copy
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytest.importorskip("playwright.sync_api")

from copilot import apply, seed  # noqa: E402
from worker import form  # noqa: E402
from worker.runner import Worker  # noqa: E402

pytestmark = pytest.mark.browser
FLOW = Path(__file__).parent / "fixtures" / "flow"


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(FLOW)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


class FakeApi:
    """Records every call the worker makes."""

    def __init__(self, profile, resume_file):
        self.profile, self.resume_file = profile, resume_file
        self.filled_calls, self.snapshots, self.submitted_calls, self.released_calls = [], [], [], []
        self.task_state = "running"
        self.queue, self.limit, self.beats = [], None, []

    def claim(self):
        return (self.queue.pop(0) if self.queue else None), self.limit

    def heartbeat(self, task_id):
        self.beats.append(task_id)
        return self.task_state

    def plan(self, application_id, fields):
        return apply.plan(fields, profile=self.profile, bank=[], settings=dict(seed.DEFAULT_APP),
                          posting={"company": "Acme", "title": "Senior Software Engineer"},
                          resume={"id": 1, "label": "General", "path": "x.pdf"}, use_llm=False)

    def filled(self, application_id, decisions, results, report):
        self.filled_calls.append((decisions, results, report))
        return report

    def snapshot(self, application_id, values):
        self.snapshots.append(dict(values))

    def submitted(self, application_id, values, screenshot):
        self.submitted_calls.append((dict(values), screenshot))
        return {"bank_saved": 1}

    def released(self, application_id, task_id, reason, needs_manual=False):
        self.released_calls.append((reason, needs_manual))

    def download_resume(self, resume, into):
        return self.resume_file


@pytest.fixture
def worker(tmp_path, profile):
    resume = tmp_path / "alex-rivera.pdf"
    resume.write_bytes(b"%PDF-1.4")
    try:
        w = Worker("http://unused", tmp_path / "data", headless=True)
        w.api = FakeApi(copy.deepcopy(profile), resume)
        w._browser()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"Chromium is not installed: {e}")
    yield w
    w.sessions.clear()
    w._close_browser()
    if w._pw:
        w._pw.stop()


def task(site, page="apply.html", n=0):
    return {"id": 7 + n, "application_id": 3 + n,
            "resume": {"id": 1, "filename": "alex-rivera.pdf"},
            "posting": {"id": 1, "title": "Senior Software Engineer", "company": "Acme",
                        "ats_type": "greenhouse", "apply_url": f"{site}/{page}"}}


def tick_until(worker, done, tries=40):
    for _ in range(tries):
        for s in list(worker.sessions):
            worker._tick(s)
        if done():
            return
        if worker.sessions:
            worker.sessions[0].page.wait_for_timeout(100)
    raise AssertionError("worker did not reach the expected state")


def test_fill_pause_edit_submit(worker, site):
    api = worker.api
    worker._open(task(site))
    session = worker.sessions[0]
    tick_until(worker, lambda: session.state == "paused")
    page = session.page

    # Filled from the profile, then stopped. Still on the form: nothing submitted.
    assert page.url.endswith("/apply.html")
    assert page.input_value("#first_name") == "Alex"
    assert page.input_value("#email") == "alex@example.com"
    assert page.input_value("#auth") == "Yes"
    assert page.evaluate("() => document.getElementById('resume').files[0].name") == "alex-rivera.pdf"
    assert page.input_value("#why") == "", "no saved answer and no LLM: left empty"
    assert page.input_value("#gender") == "", "demographic question left for the user"
    assert not page.is_checked("#consent"), "consent is never ticked"
    decisions, results, report = api.filled_calls[0]
    assert report["blocked_submits"] == 0 and report["captcha"] is False
    assert all(r["ok"] for r in results.values())
    assert api.submitted_calls == []

    # The user reviews in the browser: answers the open question, corrects a
    # field, ticks consent, and submits.
    page.fill("#why", "I want to work on ledgers.")
    page.fill("#first_name", "Alexander")
    page.check("#consent")
    tick_until(worker, lambda: api.snapshots and api.snapshots[-1].get("textarea:why"))
    assert api.snapshots[-1]["text:first_name"] == "Alexander"
    page.fill("#why", "I want to work on ledgers and payments.")   # a last-second edit
    page.click("#go")
    page.wait_for_url("**/confirmation.html")
    tick_until(worker, lambda: api.submitted_calls)

    values, screenshot = api.submitted_calls[0]
    assert values["textarea:why"] == "I want to work on ledgers and payments.", \
        "the answers recorded are the ones on the form when submit was pressed"
    assert values["text:first_name"] == "Alexander"
    assert values["checkbox:consent"] == "yes"
    assert screenshot[:8] == b"\x89PNG\r\n\x1a\n", "confirmation screenshot captured"
    assert worker.sessions == [] and api.released_calls == []


def test_closing_the_tab_releases_the_application(worker, site):
    worker._open(task(site))
    session = worker.sessions[0]
    tick_until(worker, lambda: session.state == "paused")
    session.page.close()
    tick_until(worker, lambda: worker.api.released_calls)
    reason, needs_manual = worker.api.released_calls[0]
    assert "closed before the application was submitted" in reason and not needs_manual
    assert worker.api.submitted_calls == [] and worker.sessions == []


def test_dead_posting_goes_to_the_manual_queue(worker, site):
    worker._open(task(site, "closed.html"))
    tick_until(worker, lambda: worker.api.released_calls)
    reason, needs_manual = worker.api.released_calls[0]
    assert needs_manual and "closed" in reason
    assert worker.api.filled_calls == []


def test_http_error_goes_to_the_manual_queue(worker, site):
    worker._open(task(site, "missing.html"))
    assert worker.api.released_calls == [("The application page returned HTTP 404.", True)]
    assert worker.sessions == []


def test_cancel_from_the_dashboard_stops_the_session(worker, site):
    worker._open(task(site))
    session = worker.sessions[0]
    tick_until(worker, lambda: session.state == "paused")
    worker.api.task_state = "cancelled"
    session.last_beat = 0
    worker._tick(session)
    assert worker.sessions == [] and session.page.is_closed()
    assert worker.api.submitted_calls == []


def test_unsupported_ats_is_never_opened(worker, site):
    t = task(site)
    t["posting"]["ats_type"] = "workday"
    worker._open(t)
    assert worker.sessions == []
    assert worker.api.released_calls == [("No apply adapter for workday.", True)]


# ----------------------------------------------------------------- batches ---
def take_all(worker):
    """What the loop does while a batch is being opened: take, then tick."""
    for _ in range(20):
        took = worker._take()
        for s in list(worker.sessions):
            worker._tick(s)
        if not took:
            return
    raise AssertionError("the worker never stopped taking fills")


def finish(worker, session):
    """You close a form (or submit it): either way it is no longer open."""
    session.page.close()
    tick_until(worker, lambda: session not in worker.sessions)


def test_forms_open_as_a_batch_and_the_next_waits_for_all_of_it(worker, site):
    api = worker.api
    api.limit = 2                                    # "Forms open at once" in the dashboard
    api.queue = [task(site, n=n) for n in range(5)]
    take_all(worker)
    assert [s.task["id"] for s in worker.sessions] == [7, 8], "two together, best first"
    assert len(api.queue) == 3 and worker.sealed

    # Finishing one form does not bring up another: the batch is still open.
    first, second = worker.sessions
    finish(worker, first)
    assert not worker._take() and len(api.queue) == 3
    assert worker.sessions == [second]

    # Only when the last one is gone does the next batch open, again two.
    finish(worker, second)
    take_all(worker)
    assert [s.task["id"] for s in worker.sessions] == [9, 10]
    assert len(api.queue) == 1 and worker.sealed


def test_a_fill_launched_while_forms_are_open_waits_for_them(worker, site):
    api = worker.api
    api.limit = 5
    api.queue = [task(site)]
    take_all(worker)                                 # one form, and the queue ran dry
    assert len(worker.sessions) == 1 and worker.sealed

    api.queue.append(task(site, n=1))                # launched from the dashboard afterwards
    assert not worker._take() and len(api.queue) == 1, "not claimed: it stays queued"
    finish(worker, worker.sessions[0])
    take_all(worker)
    assert [s.task["id"] for s in worker.sessions] == [8]


def test_a_form_that_fails_to_open_is_made_up_for(worker, site):
    api = worker.api
    api.limit = 2
    api.queue = [task(site, "missing.html"), task(site, "closed.html", n=1),
                 task(site, n=2), task(site, n=3), task(site, n=4)]
    take_all(worker)
    assert [s.task["id"] for s in worker.sessions] == [9, 10], "two real forms to review"
    assert [manual for _, manual in api.released_calls] == [True, True]
    assert len(api.queue) == 1


def test_max_tabs_on_the_command_line_wins_over_the_dashboard(worker, site):
    worker.max_tabs = worker.limit = 1
    worker.api.limit = 5
    worker.api.queue = [task(site, n=n) for n in range(3)]
    take_all(worker)
    assert len(worker.sessions) == 1 and len(worker.api.queue) == 2


def test_every_open_form_keeps_its_heartbeat(worker, site):
    api = worker.api
    api.limit = 3
    api.queue = [task(site, n=n) for n in range(3)]
    take_all(worker)
    api.beats.clear()
    for s in worker.sessions:
        s.last_beat = 0                              # all due
    worker._beat_all()
    assert api.beats == [7, 8, 9]
    worker._beat_all()
    assert api.beats == [7, 8, 9], "not again until it is due"


# -------------------------------------------------------------------- pace ---
PACE = {"key_ms": 5, "field_ms": 0}
KEYS = """() => { window.__keys = []; document.addEventListener(
    'keydown', (e) => window.__keys.push([e.target.id, e.key]), true); }"""


def paced(site, n=0):
    return {**task(site, n=n), "pace": PACE}


def keys(page, field=None):
    return [k for f, k in page.evaluate("window.__keys") if field in (None, f)]


def test_a_paced_fill_types_key_by_key_one_field_per_pass(worker, site):
    worker._open(paced(site))
    session = worker.sessions[0]
    page = session.page
    page.evaluate(KEYS)

    worker._tick(session)                            # one pass of the loop: one field
    assert session.state == "loading" and session.filler is not None
    assert page.input_value("#first_name") == "Alex" and page.input_value("#last_name") == ""
    assert keys(page) == ["A", "l", "e", "x"], "typed, not set"
    assert page.evaluate("window.__copilotFilling") is True, "a submit is refused mid-fill"
    worker._tick(session)
    assert page.input_value("#last_name") == "Rivera" and page.input_value("#email") == ""

    tick_until(worker, lambda: session.state == "paused")
    assert page.input_value("#email") == "alex@example.com"
    assert keys(page, "email") == list("alex@example.com")
    assert page.input_value("#auth") == "Yes"
    assert page.evaluate("() => document.getElementById('resume').files[0].name") == "alex-rivera.pdf"
    assert "Enter" not in keys(page) and page.url.endswith("/apply.html")
    assert page.evaluate("window.__copilotFilling") is False and session.filler is None
    assert len(worker.api.filled_calls) == 1, "reported once, when the whole form is done"


def test_long_text_and_line_breaks_are_never_typed(worker, site):
    worker._open(task(site))
    page = worker.sessions[0].page
    form.extract(page, "#application-form")          # tags the fields with their keys
    page.evaluate(KEYS)

    def write(value, key="textarea:why", ftype="textarea"):
        out = form.fill(page, {"key": key, "field_type": ftype, "value": value}, None, key_ms=5)
        assert out == {"ok": True, "error": ""}

    write("Two lines.\nThe second one.")              # Enter must never be a key press
    assert page.input_value("#why") == "Two lines.\nThe second one." and keys(page) == []
    paragraph = "I build ledgers. " * 20
    write(paragraph)                                 # a prepared answer goes in at once
    assert page.input_value("#why") == paragraph and keys(page) == []
    write("Ledgers and payments.")                   # a short one is typed over it
    assert page.input_value("#why") == "Ledgers and payments."
    assert keys(page) == ["Delete", *"Ledgers and payments."]
    assert page.url.endswith("/apply.html")


def test_typing_that_goes_astray_is_put_right(worker, site):
    """Key presses go to whatever holds the focus. A page that moves the focus
    mid-word must not leave half a name in the field."""
    worker._open(task(site))
    page = worker.sessions[0].page
    form.extract(page, "#application-form")
    page.evaluate("""() => document.getElementById('first_name').addEventListener(
        'keydown', () => document.getElementById('last_name').focus(), { once: true })""")
    out = form.fill(page, {"key": "text:first_name", "field_type": "text", "value": "Alexander"},
                    None, key_ms=5)
    assert out["ok"] and page.input_value("#first_name") == "Alexander"


def test_forms_are_typed_one_at_a_time_and_the_rest_stay_watched(worker, site):
    api = worker.api
    api.limit = 3
    api.queue = [paced(site, n=0), paced(site, n=1)]
    assert worker._take() and worker._take() and not worker._take()
    first, second = worker.sessions

    worker._tick(first)
    worker._tick(second)
    assert first.filler is not None, "the first form opened is typed first"
    assert second.filler is None and second.state == "loading"
    assert second.page.input_value("#first_name") == "", "the second waits its turn"

    tick_until(worker, lambda: first.state == "paused" and second.filler is not None)
    assert second.state == "loading" and second.page.input_value("#first_name") == "Alex"

    # While the second form is still being typed, you submit the first: it is
    # noticed on the next pass, not when the typing ends.
    first.page.fill("#why", "Ledgers.")
    first.page.check("#consent")
    first.page.click("#go")
    first.page.wait_for_url("**/confirmation.html")
    worker._tick(first)
    assert len(api.submitted_calls) == 1 and api.submitted_calls[0][0]["textarea:why"] == "Ledgers."
    assert second.state == "loading" and second.filler is not None
    tick_until(worker, lambda: second.state == "paused")
    assert worker.sessions == [second]


def test_cancelling_a_form_mid_fill_lets_the_next_one_start(worker, site):
    api = worker.api
    api.limit = 3
    api.queue = [paced(site, n=0), paced(site, n=1)]
    assert worker._take() and worker._take()
    first, second = worker.sessions
    worker._tick(first)
    assert first.filler is not None

    api.task_state = "cancelled"                     # cancelled from the dashboard
    first.last_beat = 0
    worker._tick(first)
    assert first.filler is None and first.page.is_closed() and worker.sessions == [second]
    api.task_state = "running"
    tick_until(worker, lambda: second.state == "paused")
    assert second.page.input_value("#email") == "alex@example.com"
