"""Operations shared by several resources and models (written once; see ``_base``).

The D8 ``wait`` convention lives here: :func:`call_with_wait` issues a request with
``?wait=`` and, on ``202 Accepted``, polls ``GET /jobs/{id}`` (backing off 1 s → 30 s,
which costs no quota) until the job is ``done`` or ``failed`` or the caller's
``timeout`` runs out.
"""

from __future__ import annotations

import builtins
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Type

import httpx

from ._clock import Deadline
from ._transport import Op, Sleep, json_of, request
from .exceptions import (
    JobFailed,
    MoleculeFailed,
    MoleculeNotFound,
    MoleculeRejected,
    NotFound,
    Timeout,
    error_from_problem,
)
from .models import Job, Molecule, MoleculeStatus, Page

#: The server caps ``?wait=`` at 120 s (D8); its default is 30 s.
SERVER_MAX_WAIT = 120
SERVER_DEFAULT_WAIT = 30
#: Seconds the ``?wait=`` ends before the client's read timeout, for the answer to arrive.
WAIT_MARGIN = 5
JOB_POLL_START = 1.0
JOB_POLL_MAX = 30.0
JOB_POLL_FACTOR = 2.0
MOLECULE_POLL_FACTOR = 1.5


def bind(model: Any, client: Any) -> Any:
    """Bind `model` to `client`, if it supports binding, and return it."""
    if hasattr(model, "_bind"):
        model._bind(client)
    return model


# --------------------------------------------------------------------------- molecules


def get_molecule(client: Any, molid: int, deadline: Optional[Deadline] = None) -> Op:
    """Fetch a molecule by id."""
    response = yield from request(
        client,
        "GET",
        f"molecules/{int(molid)}",
        not_found=MoleculeNotFound,
        deadline=deadline,
    )
    return bind(Molecule.model_validate(response.json()), client)


def get_status(client: Any, molid: int, deadline: Optional[Deadline] = None) -> Op:
    """Fetch a molecule's processing status."""
    response = yield from request(
        client,
        "GET",
        f"molecules/{int(molid)}/status",
        not_found=MoleculeNotFound,
        deadline=deadline,
    )
    return MoleculeStatus.model_validate(response.json())


def check_terminal(molid: int, status: MoleculeStatus) -> bool:
    """True on a successful terminal stage; raise on a negative one; False otherwise."""
    if status.stage == "failed":
        raise MoleculeFailed(molid, status)
    if status.stage == "rejected":
        raise MoleculeRejected(molid, status)
    return status.is_terminal


def wait_molecule(
    client: Any,
    molid: int,
    *,
    timeout: Optional[float],
    poll_interval: float = 15.0,
    max_interval: float = 300.0,
) -> Op:
    """Poll a molecule's status until it reaches a terminal stage, then fetch it."""
    deadline = Deadline(timeout)
    interval = poll_interval
    while True:
        status = yield from get_status(client, molid, deadline)
        if check_terminal(molid, status):
            return (yield from get_molecule(client, molid, deadline))
        if deadline.expired():
            raise Timeout(
                f"molecule {molid} still at stage {status.stage!r} after {timeout} s",
                status=status,
            )
        yield Sleep(deadline.clamp(interval))
        interval = min(max_interval, interval * MOLECULE_POLL_FACTOR)


# --------------------------------------------------------------------------- jobs


def get_job(client: Any, job_id: str, deadline: Optional[Deadline] = None) -> Op:
    """Fetch a job by id."""
    response = yield from request(client, "GET", f"jobs/{job_id}", deadline=deadline)
    return bind(Job.model_validate(response.json()), client)


def cancel_job(client: Any, job_id: str) -> Op:
    """Cancel a job by id."""
    response = yield from request(client, "DELETE", f"jobs/{job_id}")
    body = json_of(response)
    return bind(Job.model_validate(body), client) if isinstance(body, dict) else None


def raise_for_job(client: Any, job: Job) -> None:
    """Raise if ``job`` failed: the mapped problem exception if its error is a problem
    body (e.g. a duplicate found by a slow submission), else :class:`JobFailed`."""
    if job.state != "failed":
        return
    if isinstance(job.error, dict):
        exc = error_from_problem(job.error, client=client)
        if exc is not None:
            raise exc
    raise JobFailed(job)


def wait_for_job(
    client: Any,
    job_id: Optional[str],
    *,
    timeout: Optional[float] = None,
    deadline: Optional[Deadline] = None,
) -> Op:
    """Poll ``GET /jobs/{id}`` until the job ends; return it (not raising on failure)."""
    if job_id is None:
        raise ValueError("job has no id")
    deadline = deadline or Deadline(timeout)
    interval = JOB_POLL_START
    while True:
        job = yield from get_job(client, job_id, deadline)
        if job.done:
            return job
        if deadline.expired():
            raise Timeout(f"job {job_id} still {job.state} at the deadline", job=job)
        yield Sleep(deadline.clamp(interval))
        interval = min(JOB_POLL_MAX, interval * JOB_POLL_FACTOR)


def job_from_accepted(client: Any, response: httpx.Response) -> Job:
    """The job a ``202 Accepted`` refers to: its body if it is a job, else ``Location``."""
    body: Any = None
    try:
        body = json_of(response)
    except ValueError:
        body = None
    if isinstance(body, dict) and body.get("id"):
        return bind(Job.model_validate(body), client)
    location = response.headers.get("Location", "")
    if "/jobs/" not in location:
        raise ValueError(f"202 Accepted without a job reference (Location: {location!r})")
    job_id = location.split("/jobs/", 1)[1].split("?", 1)[0].strip("/")
    return bind(Job(id=job_id, state="queued"), client)


def server_wait(client: Any, deadline: Deadline, wait: Optional[float] = None) -> int:
    """The ``?wait=`` to ask for: the caller's remaining time, within the server's cap and
    :data:`WAIT_MARGIN` below the client's read timeout. A longer one would end in a read
    timeout and a second request, where the server's ``202`` gives a job to poll."""
    if wait is None:
        remaining = deadline.remaining()
        wait = SERVER_DEFAULT_WAIT if remaining is None else remaining
    read = client._http.timeout.read
    if read is not None:
        wait = min(wait, read - WAIT_MARGIN)
    return int(max(0, min(SERVER_MAX_WAIT, wait)))


def call_with_wait(
    client: Any,
    method: str,
    path: str,
    *,
    deadline: Deadline,
    params: Optional[Dict[str, Any]] = None,
    json: Any = None,
    content: Any = None,
    headers: Optional[Dict[str, str]] = None,
    stream_to: Optional[Path] = None,
    default_name: Optional[str] = None,
    not_found: Type[NotFound] = NotFound,
    wait: Optional[float] = None,
    follow_job: bool = True,
) -> Op:
    """Issue a maybe-slow request (D8). Returns ``("response", httpx.Response)`` when the
    server answered within ``wait``, or ``("job", Job)`` — the finished job when
    ``follow_job``, the pending one otherwise. A failed job raises."""
    query = dict(params or {})
    query["wait"] = server_wait(client, deadline, wait)
    response = yield from request(
        client,
        method,
        path,
        params=query,
        json=json,
        content=content,
        headers=headers,
        stream_to=stream_to,
        default_name=default_name,
        not_found=not_found,
        deadline=deadline,
    )
    if response.status_code != 202:
        return ("response", response)
    job = job_from_accepted(client, response)
    if not follow_job:
        return ("job", job)
    if not job.done:
        job = yield from wait_for_job(client, job.id, deadline=deadline)
    raise_for_job(client, job)
    return ("job", job)


# --------------------------------------------------------------------------- files


def download(
    client: Any,
    path: str,
    *,
    target: Optional[Any],
    default_name: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: Optional[float] = None,
    not_found: Type[NotFound] = NotFound,
) -> Op:
    """GET a file that may need generating first. With ``target`` (a file or a
    directory) stream it there and return the :class:`~pathlib.Path`; without, return
    the bytes."""
    deadline = Deadline(timeout)
    stream_to = Path(target) if target is not None else None
    for _ in range(3):
        kind, value = yield from call_with_wait(
            client,
            "GET",
            path,
            deadline=deadline,
            params=params,
            stream_to=stream_to,
            default_name=default_name,
            not_found=not_found,
        )
        if kind == "response":
            return _download_result(value, stream_to)
        # The job generated the file; it is cached now, so fetch it.
        if deadline.expired():
            raise Timeout(f"{path}: generated, but no time left to download it", job=value)
    raise Timeout(f"{path}: the server kept answering 202 after its job finished")


def fetch_file(
    client: Any,
    path: str,
    *,
    target: Optional[Any],
    default_name: str,
    params: Optional[Dict[str, Any]] = None,
    not_found: Type[NotFound] = NotFound,
) -> Op:
    """GET a file that is never generated on demand (reference data): no ``?wait=``,
    no job. With ``target`` stream it there and return the path; else the bytes."""
    stream_to = Path(target) if target is not None else None
    response = yield from request(
        client,
        "GET",
        path,
        params=params,
        stream_to=stream_to,
        default_name=default_name,
        not_found=not_found,
    )
    return _download_result(response, stream_to)


def model_call(
    client: Any,
    model: Type[Any],
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json: Any = None,
    not_found: Type[NotFound] = NotFound,
) -> Op:
    """A plain call whose JSON body is parsed into ``model``."""
    response = yield from request(
        client, method, path, params=params, json=json, not_found=not_found
    )
    return bind(model.model_validate(response.json()), client)


def _download_result(response: httpx.Response, stream_to: Optional[Path]) -> Any:
    """Return the downloaded bytes, or the path written to when `stream_to` was given."""
    if stream_to is None:
        return response.content
    written = response.extensions.get("atb_written")
    if written is None:  # a 2xx that was not 200 — write what came back
        target = stream_to / "download" if stream_to.is_dir() else stream_to
        target.write_bytes(response.content)
        return target
    return written


def page_of(
    client: Any,
    model: Type[Any],
    path: str,
    params: Dict[str, Any],
    *,
    method: str = "GET",
    page_cls: Optional[Type[Any]] = None,
    not_found: Type[NotFound] = NotFound,
    cursor_param: str = "cursor",
    empty_is_end: bool = False,
) -> Op:
    """Fetch one page and wire its ``.all()`` to fetch the next. ``page_cls`` is a
    :class:`Page` subclass for lists that carry more than ``items``/``next_cursor``/
    ``total``; the default is ``Page[model]``. ``cursor_param`` is the query parameter
    the endpoint takes ``next_cursor`` back in. ``empty_is_end`` is for a feed that
    returns a cursor on every page: ``.all()`` then stops at an empty one."""
    response = yield from request(client, method, path, params=params, not_found=not_found)
    body = response.json()
    if isinstance(body, builtins.list):  # a bare list is one complete page
        body = {"items": body}
    cls = page_cls or Page[model]  # type: ignore[valid-type]
    page = cls.model_validate(body)
    for item in page.items:
        bind(item, client)
    bind(page, client)
    page._empty_is_end = empty_is_end

    def fetch(cursor: str) -> Op:
        """Fetch the page at `cursor`, wired the same way as the page it came from."""
        return page_of(
            client,
            model,
            path,
            {**params, cursor_param: cursor},
            method=method,
            page_cls=page_cls,
            not_found=not_found,
            cursor_param=cursor_param,
            empty_is_end=empty_is_end,
        )

    page._fetch = fetch
    return page


def offset_page_of(
    client: Any,
    page_cls: Type[Any],
    path: str,
    params: Dict[str, Any],
    *,
    not_found: Type[NotFound] = NotFound,
) -> Op:
    """Fetch one page of an ``offset``/``limit`` list as ``page_cls`` (an ``_OffsetPage``,
    which turns the next offset into ``next_cursor``) and wire ``.all()`` to fetch the
    page at that offset."""
    response = yield from request(client, "GET", path, params=params, not_found=not_found)
    page = page_cls.model_validate(response.json())
    for item in page.items:
        bind(item, client)
    bind(page, client)

    def fetch(cursor: str) -> Op:
        """Fetch the page starting at offset `cursor`."""
        return offset_page_of(
            client, page_cls, path, {**params, "offset": int(cursor)}, not_found=not_found
        )

    page._fetch = fetch
    return page


def items_of(body: Any) -> Tuple[Any, ...]:
    """Normalize a response body — a page dict, a bare list, or a single item — to a tuple."""
    if isinstance(body, dict) and "items" in body:
        return tuple(body["items"])
    if isinstance(body, builtins.list):
        return tuple(body)
    return (body,)


def json_call(
    client: Any,
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json: Any = None,
    content: Any = None,
    headers: Optional[Dict[str, str]] = None,
    retry: bool = True,
) -> Op:
    """A plain synchronous call whose JSON body (or ``None``) is the result."""
    if isinstance(json, dict):
        json = {k: v for k, v in json.items() if v is not None}
    response = yield from request(
        client,
        method,
        path,
        params=params,
        json=json,
        content=content,
        headers=headers,
        retry=retry,
    )
    try:
        return json_of(response)
    except ValueError:
        return response.text
