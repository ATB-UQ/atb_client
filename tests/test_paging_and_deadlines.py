"""Paging, retry budgets and one-shot hand-outs, on the sync and the async client alike
(review 2026-10, findings F1 to F5)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from atb_client import (
    AsyncATBClient,
    ATBClient,
    ATBError,
    NetworkError,
    RateLimited,
    ServiceUnavailable,
    Timeout,
)

from .conftest import BASE, KEY, molecule, problem, status

#: How far past the caller's timeout an attempt may run (``_transport.DEADLINE_GRACE``).
GRACE = 10.0


class SyncDrive:
    """Runs a call, or a paged call to its end, on an ``ATBClient``."""

    def __init__(self, **options):
        self.options = dict({"api_key": KEY, "base_url": BASE}, **options)

    def call(self, fn):
        with ATBClient(**self.options) as client:
            return fn(client)

    def walk(self, fn, limit=20):
        out = []
        with ATBClient(**self.options) as client:
            for item in fn(client).all():
                out.append(item)
                if len(out) >= limit:  # an endless iterator fails the test, not the suite
                    break
        return out

    def stream(self, fn):
        with ATBClient(**self.options) as client:
            return list(fn(client))


class AsyncDrive(SyncDrive):
    """The same on an ``AsyncATBClient``."""

    def call(self, fn):
        async def main():
            async with AsyncATBClient(**self.options) as client:
                return await fn(client)

        return asyncio.run(main())

    def walk(self, fn, limit=20):
        async def main():
            out = []
            async with AsyncATBClient(**self.options) as client:
                async for item in (await fn(client)).all():
                    out.append(item)
                    if len(out) >= limit:
                        break
            return out

        return asyncio.run(main())

    def stream(self, fn):
        async def main():
            async with AsyncATBClient(**self.options) as client:
                return [item async for item in fn(client)]

        return asyncio.run(main())


@pytest.fixture(params=[SyncDrive, AsyncDrive], ids=["sync", "async"])
def drive(request, api):
    return request.param


def page(items, cursor=None, **extra):
    return httpx.Response(200, json=dict({"items": items, "next_cursor": cursor}, **extra))


# --------------------------------------------------------------------------- F1: the changes feed


def changes_feed(rows, page_size):
    """GET /molecules/changes as the server does it: ``since`` and ``limit`` only (any other
    parameter is ignored), and a cursor on every page, an empty one's being its own."""

    def answer(request):
        since = request.url.params.get("since")
        at = int(since[1:]) if since else 0
        chunk = rows[at : at + page_size]
        return page([{"molid": molid} for molid in chunk], f"c{at + len(chunk)}")

    return answer


def test_changes_all_reads_every_page_once_and_ends(api, drive):
    route = api.get("/molecules/changes")
    route.side_effect = changes_feed([11, 12, 13], 2)
    found = drive().walk(lambda c: c.molecules.changes(limit=2))
    assert [change.molid for change in found] == [11, 12, 13]
    assert [dict(call.request.url.params) for call in route.calls] == [
        {"limit": "2"},
        {"since": "c2", "limit": "2"},
        {"since": "c3", "limit": "2"},
    ]


def test_changes_all_replaces_the_callers_since(api, drive):
    route = api.get("/molecules/changes")
    route.side_effect = changes_feed([11, 12, 13], 2)
    found = drive().walk(lambda c: c.molecules.changes("c1"))
    assert [change.molid for change in found] == [12, 13]
    assert [call.request.url.params["since"] for call in route.calls] == ["c1", "c3"]


def test_changes_all_on_an_empty_feed_asks_once(api, drive):
    route = api.get("/molecules/changes")
    route.side_effect = changes_feed([], 2)
    assert drive().walk(lambda c: c.molecules.changes()) == []
    assert route.call_count == 1


# --------------------------------------------------------------------------- F2: empty pages


def test_all_reads_past_empty_pages_that_have_a_cursor(api, drive):
    stalled = {"molid": 7, "status": {"stage": "stalled"}}
    route = api.get("/admin/molecules/stalled")
    route.side_effect = [
        page([], "c1", scanned=2000),
        page([], "c2", scanned=2000),
        page([stalled], "c3", scanned=2000),
        page([], None, scanned=10),
    ]
    found = drive().walk(lambda c: c.admin.molecules.stalled(scan=2000))
    assert [item.molid for item in found] == [7]
    sent = [call.request.url.params.get("cursor") for call in route.calls]
    assert sent == [None, "c1", "c2", "c3"]


@pytest.mark.parametrize("items", [[], [{"molid": 1}]], ids=["empty", "full"])
def test_all_raises_on_a_cursor_that_does_not_move(api, drive, items):
    route = api.get("/molecules")
    route.side_effect = lambda request: page(items, "same")
    with pytest.raises(ATBError, match="twice"):
        drive().walk(lambda c: c.molecules.search(formula="CH4"))
    assert route.call_count == 2


def test_all_raises_on_cursors_that_go_round(api, drive):
    def answer(request):
        return page([], "b" if request.url.params.get("cursor") == "a" else "a")

    route = api.get("/molecules")
    route.side_effect = answer
    with pytest.raises(ATBError, match="twice"):
        drive().walk(lambda c: c.molecules.search(formula="CH4"))
    assert route.call_count == 3


# --------------------------------------------------------------------------- F4: retries end with
# the caller's timeout


def stalls(clock):
    """A server that accepts the connection and never answers: every attempt lasts its read
    timeout, on the fake clock. Records each attempt's (start, read timeout)."""
    attempts = []

    def answer(request):
        read = request.extensions["timeout"]["read"]
        attempts.append((clock.now, read))
        clock.now += read
        raise httpx.ReadTimeout("stalled", request=request)

    return answer, attempts


CALLS = {
    "download": (
        "GET",
        "/molecules/21/files/mtb_aa",
        lambda c, t: c.files.download(21, "mtb_aa", timeout=t),
    ),
    "submit": (
        "POST",
        "/molecules",
        lambda c, t: c.molecules.submit("ATOM", netcharge=0, timeout=t),
    ),
    "bundle": (
        "POST",
        "/bundles",
        lambda c, t: c.bundles.download([21], ["itp_aa"], timeout=t),
    ),
    "topology": (
        "POST",
        "/pipeline/molecules/21/topology:generate",
        lambda c, t: c.pipeline.molecules.generate_topology(21, timeout=t),
    ),
    "job": ("GET", "/jobs/01JOB", lambda c, t: c.jobs.wait("01JOB", timeout=t)),
    "rotamer job": ("GET", "/rotamer-jobs/3", lambda c, t: c.rotamer_jobs.wait(3, timeout=t)),
}


@pytest.mark.parametrize("name", CALLS)
def test_a_stalled_server_cannot_hold_a_call_past_its_timeout(api, drive, clock, name):
    method, path, call = CALLS[name]
    answer, attempts = stalls(clock)
    api.request(method, path).side_effect = answer
    start = clock.now
    with pytest.raises(NetworkError):
        drive(timeout=400).call(lambda c: call(c, 900))
    # two reads of 400 s, then one cut to what is left; unbounded it was 5 x 400 s
    assert [read for _, read in attempts[:2]] == [400, 400]
    assert len(attempts) == 3
    assert all(at < start + 900 for at, _ in attempts)
    assert clock.now - start <= 900 + GRACE


def test_wait_all_is_bounded_too(api, drive, clock):
    answer, attempts = stalls(clock)
    api.get("/molecules/7/status").side_effect = answer
    start = clock.now
    with pytest.raises(NetworkError):
        drive(timeout=400).stream(lambda c: c.molecules.wait_all([7], timeout=500))
    assert len(attempts) == 2
    assert clock.now - start <= 500 + GRACE


def test_a_retry_after_that_outlasts_the_timeout_is_raised_at_once(api, drive, clock):
    route = api.get("/molecules/21/files/mtb_aa").respond(
        429, json=problem("rate-limited", 429), headers={"Retry-After": "50"}
    )
    with pytest.raises(RateLimited) as info:
        drive().call(lambda c: c.files.download(21, "mtb_aa", timeout=120))
    assert route.call_count == 3  # at 0, 50 and 100 s; a fourth would start at 150 s
    assert clock.sleeps == [50.0, 50.0]
    assert info.value.retry_after == 50.0


def test_a_retry_asks_the_server_to_wait_only_for_the_time_left(api, drive, clock):
    sent = []

    def answer(request):
        sent.append((request.url.params["wait"], request.extensions["timeout"]["read"]))
        if len(sent) == 1:
            clock.now += 60
            return httpx.Response(503, headers={"Retry-After": "10"})
        return httpx.Response(200, content=b"mtb")

    api.get("/molecules/21/files/mtb_aa").side_effect = answer
    assert drive(timeout=400).call(lambda c: c.files.download(21, "mtb_aa", timeout=100)) == b"mtb"
    # each read outlasts the wait it asked for: an answer at the deadline is still received
    assert sent == [("100", 100 + GRACE), ("30", 30 + GRACE)]


def test_the_last_poll_at_the_deadline_is_still_sent(api, drive, clock):
    def answer(request):
        state = "done" if clock.now >= 1010 else "running"
        return httpx.Response(200, json={"id": "01JOB", "state": state, "result": {"n": 5}})

    api.get("/jobs/01JOB").side_effect = answer
    assert drive().call(lambda c: c.jobs.wait("01JOB", timeout=10)) == {"n": 5}
    assert clock.now == 1010


def test_a_job_that_outlives_the_timeout_is_still_a_timeout(api, drive, clock):
    api.get("/jobs/01JOB").respond(200, json={"id": "01JOB", "state": "running"})
    with pytest.raises(Timeout) as info:
        drive().call(lambda c: c.jobs.wait("01JOB", timeout=10))
    assert info.value.job.state == "running"


def test_without_a_timeout_the_retry_policy_is_unchanged(api, drive, clock):
    answer, attempts = stalls(clock)
    api.get("/jobs/01JOB").side_effect = answer
    with pytest.raises(NetworkError):
        drive().call(lambda c: c.jobs.wait("01JOB"))
    assert [read for _, read in attempts] == [30.0] * 5


def test_an_unlimited_client_timeout_is_cut_to_the_deadline(api, drive):
    route = api.get("/jobs/01JOB").respond(200, json={"id": "01JOB", "state": "done"})
    drive(timeout=httpx.Timeout(None)).call(lambda c: c.jobs.wait("01JOB", timeout=50))
    limits = route.calls.last.request.extensions["timeout"]
    assert set(limits.values()) == {50 + GRACE}


def test_wait_all_rides_over_a_short_outage(api, drive, clock):
    api.get("/molecules/7/status").side_effect = [
        httpx.Response(503),
        httpx.Response(200, json=status("finished")),
    ]
    api.get("/molecules/7").respond(200, json=molecule(7))
    found = drive().stream(lambda c: c.molecules.wait_all([7], timeout=600))
    assert [(molid, state.stage) for molid, state in found] == [(7, "finished")]
    assert len(clock.sleeps) == 1


# --------------------------------------------------------------------------- F3: ?wait= and the
# client's read timeout


def holds(clock, seconds):
    """A server whose work takes ``seconds``: it holds a request for its ``?wait=`` and then
    answers 202 with the job. A client that reads for less than that times out."""
    start, posts = clock.now, []

    def submit(request):
        wait, read = int(request.url.params["wait"]), request.extensions["timeout"]["read"]
        posts.append(wait)
        if read is not None and read < wait:
            clock.now += read
            raise httpx.ReadTimeout("held", request=request)
        clock.now += wait
        return httpx.Response(202, json={"id": "01JOB", "state": "running"})

    def job(request):
        done = clock.now >= start + seconds
        state = {"state": "done", "result": {"built": True}} if done else {"state": "running"}
        return httpx.Response(200, json=dict({"id": "01JOB"}, **state))

    return submit, job, posts


@pytest.mark.parametrize(
    "timeout,asked",
    [(None, 25), (60, 55), (120, 115), (400, 120), (3, 0), (httpx.Timeout(None), 120)],
    ids=["default", "60", "120", "400", "3", "unlimited"],
)
def test_a_slow_call_is_sent_once_and_its_job_polled(api, drive, clock, timeout, asked):
    submit, job, posts = holds(clock, 200)
    api.post("/pipeline/molecules/21/topology:generate").side_effect = submit
    api.get("/jobs/01JOB").side_effect = job
    d = drive(timeout=timeout)
    result = d.call(lambda c: c.pipeline.molecules.generate_topology(21, timeout=600))
    assert result == {"built": True}
    assert posts == [asked]


def test_a_wait_without_a_timeout_stays_below_the_read_timeout(api, drive):
    route = api.post("/admin/molecules/21/cache:invalidate").respond(200, json={"molid": 21})
    assert drive().call(lambda c: c.admin.molecules.cache_invalidate(21)) == {"molid": 21}
    assert route.calls.last.request.url.params["wait"] == "25"


# --------------------------------------------------------------------------- F5: job hand-outs

HAND_OUTS = {
    "local": ("/pipeline/qm/local-jobs", lambda c, **k: c.pipeline.qm.local_job(21, "xtb", **k)),
    "gamess": ("/pipeline/qm/jobs", lambda c, **k: c.pipeline.qm.gamess_job(21, "dft", **k)),
}


def ledger(lose_first):
    """The server's hand-out: 409 already-run on an open row without ``rerun``. The first
    request opens the row and its answer is lost, as a 503 or as a dropped connection."""
    seen = []

    def answer(request):
        body = json.loads(request.content)
        seen.append(body)
        if len(seen) == 1:
            if isinstance(lose_first, Exception):
                raise lose_first
            return httpx.Response(lose_first)
        if not body["rerun"]:
            return httpx.Response(409, json=problem("already-run", 409))
        return httpx.Response(200, json={"molid": body["molid"]})

    return answer, seen


@pytest.mark.parametrize("name", HAND_OUTS)
@pytest.mark.parametrize(
    "lost,error",
    [(503, ServiceUnavailable), (httpx.ReadError("reset"), NetworkError)],
    ids=["503", "reset"],
)
def test_a_hand_out_is_sent_once(api, drive, clock, name, lost, error):
    path, call = HAND_OUTS[name]
    answer, seen = ledger(lost)
    api.post(path).side_effect = answer
    with pytest.raises(error):  # not Conflict: the caller must see that the answer was lost
        drive().call(call)
    assert len(seen) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize("name", HAND_OUTS)
def test_a_rerun_hand_out_is_retried(api, drive, name):
    path, call = HAND_OUTS[name]
    answer, seen = ledger(503)
    api.post(path).side_effect = answer
    assert drive().call(lambda c: call(c, rerun=True)) == {"molid": 21}
    assert [body["rerun"] for body in seen] == [True, True]
