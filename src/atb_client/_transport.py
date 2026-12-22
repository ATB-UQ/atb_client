"""HTTP transport: effects, the two drivers, and the one ``request()`` operation.

``request()`` owns retry, backoff and error mapping. It is a generator that yields
:class:`Send` and :class:`Sleep` effects; :class:`SyncDriver` performs them with an
``httpx.Client`` and ``time.sleep``, :class:`AsyncDriver` with an ``httpx.AsyncClient``
and ``asyncio.sleep``. Only the drivers know which one they are.

Retry policy (plan §8): retried with exponential backoff and jitter on 429, 502, 503,
504 and on ``httpx.TransportError`` (connection refused/reset, timeouts), at most
``max_attempts`` attempts in all; never on any other 4xx. A ``Retry-After`` header is
honoured as the delay; one longer than ``max_retry_after`` (default 60 s — e.g. a daily
limit that resets at midnight UTC) is not slept on, and the exception is raised at
once so the caller can decide.

A call with a ``deadline`` (every method with its own ``timeout=``) keeps its retries
inside it: a retry that could not start before the deadline is not slept for, and the
error it would have retried is raised. Each attempt's httpx timeouts are cut to the time
left plus :data:`DEADLINE_GRACE`, and a ``?wait=`` to the time left. The first attempt is
always sent, so a poll loop still gets its last look at the deadline itself.

Redirects (``301``/``302``/``303``/``307``/``308``) are followed for ``GET`` and
``HEAD`` only, at most :data:`MAX_REDIRECTS` in a row. The server answers ``301`` for a
merged duplicate molecule, rewriting ``Location`` to the canonical molid with the
sub-path and query kept. ``Authorization`` is sent on to the new location only when it
is on the same origin (scheme, host and port) as the request that was redirected, so a
key never leaves the host it was configured for. A redirect on any other method is not
followed: it raises the mapped exception (``MoleculeMoved`` for a merged molecule).
"""

from __future__ import annotations

import os
import random
import re
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Generator, Iterable, Optional, Type, Union

import httpx

from . import _clock
from .exceptions import NetworkError, NotFound, error_from_response, retry_after_seconds

PathLike = Union[str, "os.PathLike[str]"]

RETRY_STATUSES = frozenset({429, 502, 503, 504})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
REDIRECT_METHODS = frozenset({"GET", "HEAD"})
MAX_REDIRECTS = 5
#: Seconds an attempt may run past the caller's deadline: the server answers a ``?wait=``
#: that ends at the deadline just after it, and that answer (often a job) is wanted.
DEADLINE_GRACE = 10.0


# --------------------------------------------------------------------------- effects


@dataclass
class Send:
    """Send ``request``. With ``stream_to`` set, a 200 body is streamed to that path
    (or into that directory, named from ``Content-Disposition`` or ``default_name``)
    and ``written`` is set to the final path; any other body is read into memory."""

    request: httpx.Request
    stream_to: Optional[Path] = None
    default_name: Optional[str] = None
    written: Optional[Path] = field(default=None, init=False)


@dataclass
class Sleep:
    """Sleep for ``seconds`` before the next effect."""

    seconds: float


@dataclass
class Emit:
    """Yield ``value`` to the consumer of a stream operation."""

    value: Any


Op = Generator[Any, Any, Any]


# --------------------------------------------------------------------------- policy


@dataclass
class RetryPolicy:
    """How many attempts and how much delay a retried request gets."""

    max_attempts: int = 5
    backoff_base: float = 0.5
    backoff_max: float = 30.0
    max_retry_after: float = 60.0

    def backoff(self, attempt: int) -> float:
        """Delay before retry number ``attempt`` (1-based): exponential, equal jitter."""
        ceiling = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
        return ceiling / 2 + random.uniform(0, ceiling / 2)


# --------------------------------------------------------------------------- request op


def _clean_params(params: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Drop ``None`` values and stringify bools/dates/collections for the query string."""
    if not params:
        return None
    out: Dict[str, Any] = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        elif isinstance(value, (datetime, date)):
            value = value.isoformat()
        elif isinstance(value, (list, tuple, set, frozenset)):
            value = ",".join(str(v) for v in value)
        out[key] = value
    return out or None


def _attempt_timeout(client: Any, deadline: _clock.Deadline) -> httpx.Timeout:
    """The client's httpx timeouts, none longer than the deadline and its grace allow."""
    ceiling = max(0.0, deadline.remaining() or 0.0) + DEADLINE_GRACE
    base = client._http.timeout

    def cut(value: Optional[float]) -> float:
        """`value` (``None``: unlimited) or the ceiling, whichever is shorter."""
        return ceiling if value is None else min(value, ceiling)

    return httpx.Timeout(
        connect=cut(base.connect), read=cut(base.read), write=cut(base.write), pool=cut(base.pool)
    )


def request(
    client: Any,
    method: str,
    path: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    json: Any = None,
    content: Optional[Union[bytes, str]] = None,
    headers: Optional[Dict[str, str]] = None,
    stream_to: Optional[Path] = None,
    default_name: Optional[str] = None,
    not_found: Type[NotFound] = NotFound,
    retry: bool = True,
    deadline: Optional[_clock.Deadline] = None,
) -> Op:
    """Send one API request with retries; return the ``httpx.Response`` (status < 400).

    Error responses raise the mapped :mod:`atb_client.exceptions` class. When the
    request streamed to a file, ``response.extensions['atb_written']`` is the path.
    ``retry=False`` sends it once whatever the policy: for a call that is not
    idempotent (``pipeline.qm.accept``), where a retry after a lost answer would be
    refused for the success it cannot see. ``deadline`` bounds the retries, their delays
    and each attempt's timeouts (see the module docstring).
    """
    if deadline is not None and deadline.at is None:
        deadline = None
    policy: RetryPolicy = client._retry
    if not retry:
        policy = RetryPolicy(
            max_attempts=1,
            backoff_base=policy.backoff_base,
            backoff_max=policy.backoff_max,
            max_retry_after=policy.max_retry_after,
        )
    url: Union[str, httpx.URL] = f"{client.base_url}/{path.lstrip('/')}"
    cleaned = _clean_params(params)
    strip_auth = False
    attempt = 0
    redirects = 0
    while True:
        attempt += 1
        options: Dict[str, Any] = {}
        if deadline is not None:
            options["timeout"] = _attempt_timeout(client, deadline)
            if cleaned and "wait" in cleaned:  # a retry has less time left than the first try
                left = int(max(0.0, deadline.remaining() or 0.0))
                cleaned["wait"] = min(cleaned["wait"], left)
        req = client._http.build_request(
            method,
            url,
            params=cleaned,
            json=json,
            content=content,
            headers=headers,
            **options,
        )
        if strip_auth:
            req.headers.pop("Authorization", None)
        effect = Send(req, stream_to=stream_to, default_name=default_name)
        try:
            response = yield effect
        except httpx.TransportError as exc:
            delay = policy.backoff(attempt)
            if attempt >= policy.max_attempts or not _fits(delay, deadline):
                raise NetworkError(
                    f"{method} {req.url} failed after {attempt} attempts: {exc!r}"
                ) from exc
            yield Sleep(delay)
            continue

        status = response.status_code
        location = response.headers.get("Location")
        if (
            status in REDIRECT_STATUSES
            and method.upper() in REDIRECT_METHODS
            and location
            and redirects < MAX_REDIRECTS
        ):
            redirects += 1
            target = req.url.join(location)
            # Once a redirect has left the origin the key was sent to, it stays off.
            strip_auth = strip_auth or not _same_origin(req.url, target)
            url, cleaned = target, None  # the query travels in Location
            attempt -= 1  # a redirect is not a failed attempt
            continue
        if status in REDIRECT_STATUSES:
            raise error_from_response(response, not_found=not_found, client=client)
        if status in RETRY_STATUSES and attempt < policy.max_attempts:
            delay = retry_after_seconds(response)
            if delay is None:
                delay = policy.backoff(attempt)
            if delay <= policy.max_retry_after and _fits(delay, deadline):
                yield Sleep(delay)
                continue
        if status >= 400:
            raise error_from_response(response, not_found=not_found, client=client)
        if effect.written is not None:
            response.extensions["atb_written"] = effect.written
        return response


def _fits(delay: float, deadline: Optional[_clock.Deadline]) -> bool:
    """True when a retry after ``delay`` seconds would still start before ``deadline``."""
    remaining = None if deadline is None else deadline.remaining()
    return remaining is None or delay < remaining


def _same_origin(a: httpx.URL, b: httpx.URL) -> bool:
    """True when ``a`` and ``b`` share scheme, host and port."""
    return (a.scheme, a.host, a.port) == (b.scheme, b.host, b.port)


def json_of(response: httpx.Response) -> Any:
    """Parse ``response`` as JSON, or ``None`` for an empty body."""
    if not response.content:
        return None
    return response.json()


# --------------------------------------------------------------------------- file writing

_CD_FILENAME = re.compile(r"""filename\*?=(?:UTF-8'')?"?([^";]+)"?""", re.IGNORECASE)


def _target_path(effect: Send, response: httpx.Response) -> Path:
    """Resolve the file path to write a streamed response to."""
    target = Path(effect.stream_to)  # type: ignore[arg-type]
    if target.is_dir():
        name = None
        match = _CD_FILENAME.search(response.headers.get("Content-Disposition", ""))
        if match:
            name = os.path.basename(match.group(1).strip())
        target = target / (name or effect.default_name or "download")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _open_partial(target: Path) -> Any:
    """Open a temporary ``.part`` file next to ``target`` for a streamed download."""
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".part", dir=str(target.parent))
    return os.fdopen(fd, "wb"), tmp


def _finish_partial(tmp: str, target: Path, ok: bool) -> None:
    """Rename the partial file into place on success, else discard it."""
    if ok:
        os.replace(tmp, target)
    else:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# --------------------------------------------------------------------------- drivers


class SyncDriver:
    """Runs operations against a real ``httpx.Client``, synchronously."""

    is_async = False

    def __init__(self, http: httpx.Client) -> None:
        self.http = http

    def _send(self, effect: Send) -> httpx.Response:
        """Perform a ``Send`` effect, streaming to disk if requested."""
        if effect.stream_to is None:
            return self.http.send(effect.request)
        response = self.http.send(effect.request, stream=True)
        try:
            if response.status_code == 200:
                target = _target_path(effect, response)
                fh, tmp = _open_partial(target)
                ok = False
                try:
                    with fh:
                        for chunk in response.iter_bytes():
                            fh.write(chunk)
                    ok = True
                finally:
                    _finish_partial(tmp, target, ok)
                effect.written = target
            else:
                response.read()
        finally:
            response.close()
        return response

    def _perform(self, effect: Any) -> Any:
        """Dispatch one effect to the matching handler."""
        if isinstance(effect, Send):
            return self._send(effect)
        if isinstance(effect, Sleep):
            _clock.sleep(effect.seconds)
            return None
        raise TypeError(f"unexpected effect {effect!r}")

    def run(self, gen: Op) -> Any:
        """Drive `gen` to completion, performing its effects, and return its result."""
        value: Any = None
        error: Optional[BaseException] = None
        while True:
            try:
                effect = gen.throw(error) if error is not None else gen.send(value)
            except StopIteration as stop:
                return stop.value
            value, error = None, None
            if isinstance(effect, Emit):
                raise TypeError("Emit from a non-stream operation")
            try:
                value = self._perform(effect)
            except httpx.TransportError as exc:
                error = exc

    def iterate(self, gen: Op) -> Iterable[Any]:
        """Drive `gen`, yielding each value it ``Emit``s."""
        value: Any = None
        error: Optional[BaseException] = None
        while True:
            try:
                effect = gen.throw(error) if error is not None else gen.send(value)
            except StopIteration:
                return
            value, error = None, None
            if isinstance(effect, Emit):
                yield effect.value
                continue
            try:
                value = self._perform(effect)
            except httpx.TransportError as exc:
                error = exc


class AsyncDriver:
    """Runs operations against a real ``httpx.AsyncClient``, asynchronously."""

    is_async = True

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def _send(self, effect: Send) -> httpx.Response:
        """Perform a ``Send`` effect, streaming to disk if requested."""
        if effect.stream_to is None:
            return await self.http.send(effect.request)
        response = await self.http.send(effect.request, stream=True)
        try:
            if response.status_code == 200:
                target = _target_path(effect, response)
                fh, tmp = _open_partial(target)
                ok = False
                try:
                    with fh:
                        async for chunk in response.aiter_bytes():
                            fh.write(chunk)
                    ok = True
                finally:
                    _finish_partial(tmp, target, ok)
                effect.written = target
            else:
                await response.aread()
        finally:
            await response.aclose()
        return response

    async def _perform(self, effect: Any) -> Any:
        """Dispatch one effect to the matching handler."""
        if isinstance(effect, Send):
            return await self._send(effect)
        if isinstance(effect, Sleep):
            await _clock.async_sleep(effect.seconds)
            return None
        raise TypeError(f"unexpected effect {effect!r}")

    async def run(self, gen: Op) -> Any:
        """Drive `gen` to completion, performing its effects, and return its result."""
        value: Any = None
        error: Optional[BaseException] = None
        while True:
            try:
                effect = gen.throw(error) if error is not None else gen.send(value)
            except StopIteration as stop:
                return stop.value
            value, error = None, None
            if isinstance(effect, Emit):
                raise TypeError("Emit from a non-stream operation")
            try:
                value = await self._perform(effect)
            except httpx.TransportError as exc:
                error = exc

    async def iterate(self, gen: Op) -> Any:
        """Drive `gen`, yielding each value it ``Emit``s."""
        value: Any = None
        error: Optional[BaseException] = None
        while True:
            try:
                effect = gen.throw(error) if error is not None else gen.send(value)
            except StopIteration:
                return
            value, error = None, None
            if isinstance(effect, Emit):
                yield effect.value
                continue
            try:
                value = await self._perform(effect)
            except httpx.TransportError as exc:
                error = exc
