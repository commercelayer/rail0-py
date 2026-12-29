from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any
from urllib.parse import parse_qs

import httpx

from .backoff import throttle_delay
from .error import Rail0ApiError, UnexpectedResponseError


@dataclass
class LogEntry:
    """One log record emitted by the HTTP client per request attempt.

    The bodies are the real ones: a login answer carries the token and a submit the signed
    transaction. Leave them out of any log you keep. The ``repr`` has no bodies.
    """

    method: str
    url: str
    duration_ms: float
    request_body: Any = field(default=None, repr=False)
    status: int | None = None
    """HTTP status. None when no answer arrived."""

    response_body: Any = field(default=None, repr=False)
    error: BaseException | None = None
    """The network error, the Rail0ApiError of a non-2xx answer, or the UnexpectedResponseError
    of a 2xx the call cannot use."""

    attempt: int | None = None
    """1-based attempt number. Set only when retries are on."""

    will_retry: bool | None = None


Logger = Callable[[LogEntry], None]

_ADDRESS = re.compile("0x[0-9a-fA-F]{40}")
_SECRETS = {"token", "shared_secret", "signature", "signed_transaction", "message", "private_key"}


def _is_token_address(key: str, value: Any) -> bool:
    """A payment's ``token`` is a public address, not a secret."""
    return key == "token" and isinstance(value, str) and _ADDRESS.fullmatch(value) is not None


def _masked(value: Any) -> Any:
    """A copy of a body with the values of the secret keys masked, at any depth."""
    if isinstance(value, Mapping):
        return {
            k: "[redacted]" if k in _SECRETS and not _is_token_address(k, v) else _masked(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_masked(item) for item in value]
    return value


def debug_logger(entry: LogEntry) -> None:
    """Built-in logger that prints one line per attempt, bodies included. For development only.

    Tokens, secrets, signatures and signed messages and transactions are masked, by field
    name. A ``token`` that is an address is not a secret, and is shown. Pass to Rail0Client
    as ``logger=debug_logger``.
    """
    status = f" {entry.status}" if entry.status is not None else ""
    flag = " ERROR" if entry.error is not None else ""
    attempt = ""
    if entry.attempt is not None:
        attempt = f" [attempt {entry.attempt}{', retrying' if entry.will_retry else ''}]"
    parts = [f"[rail0]{flag}{attempt} {entry.method}{status} {entry.url} {entry.duration_ms:.0f}ms"]
    if entry.request_body is not None:
        parts.append(f"→ {_masked(entry.request_body)}")
    if entry.response_body is not None:
        parts.append(f"← {_masked(entry.response_body)}")
    if entry.error is not None:
        parts.append(f"! {entry.error}")
    print(" ".join(parts))


#: A longer Retry-After, in seconds, is a mistake and not an instruction.
_LONGEST_RETRY_AFTER = 86_400

#: The failures after which a read is asked again. RemoteProtocolError is what httpx raises
#: for a connection dropped before or inside the answer.
RETRYABLE = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


class HttpClient:
    """The transport shared by every resource. Built by Rail0Client."""

    def __init__(
        self,
        base_url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 30.0,
        logger: Logger | None = None,
        max_retries: int = 0,
        retry_delay: float = 0.2,
        retry_on_429: bool = False,
        retry_after_cap: float = 60.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {"Content-Type": "application/json", **(headers or {})}
        self._timeout = timeout
        self._logger = logger
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._retry_on_429 = retry_on_429
        self._retry_after_cap = retry_after_cap
        self._client = httpx.Client(timeout=timeout)

    def close(self) -> None:
        """Close the pooled connections."""
        self._client.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def set_auth_token(self, token: str | None) -> None:
        """Set the Bearer token of every later request, or clear it with None."""
        headers = _without_authorization(self._headers)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._headers = headers

    # `expect` is the JSON type the answer must have, None when only the success matters. `key`
    # is the field an object is useless without. Anything else is an UnexpectedResponseError.

    def get(
        self,
        path: str,
        *,
        expect: type | None = dict,
        key: str | None = None,
        only_within: float | None = None,
    ) -> Any:
        """``only_within`` makes it one attempt, of at most those seconds."""
        return self._send("GET", path, expect=expect, key=key, only_within=only_within)[0]

    def post(
        self,
        path: str,
        body: Any = None,
        headers: Mapping[str, str] | None = None,
        *,
        expect: type | None = dict,
        key: str | None = None,
        anonymous: bool = False,
    ) -> Any:
        """``anonymous`` leaves the Authorization header out, whatever session is held."""
        return self._send("POST", path, body, headers, expect=expect, key=key, anonymous=anonymous)[
            0
        ]

    def put(self, path: str, body: Any = None, *, key: str | None = None) -> Any:
        return self._send("PUT", path, body, key=key)[0]

    def patch(self, path: str, body: Any = None, *, key: str | None = None) -> Any:
        return self._send("PATCH", path, body, key=key)[0]

    def delete(self, path: str, *, expect: type | None = None, key: str | None = None) -> Any:
        return self._send("DELETE", path, expect=expect, key=key)[0]

    def get_paginated(self, path: str) -> Any:
        """GET a list into ``{"data": [...], "meta": {...}}``.

        The gateway answers a bare JSON array and pages in its headers.
        """
        data, headers = self._send("GET", path, expect=list)

        def num(name: str, fallback: int) -> int:
            try:
                return int(headers.get(name, ""))
            except ValueError:
                return fallback

        links = _parse_link_header(headers.get("link", ""))
        meta: dict[str, Any] = {
            "page": num("x-page", 1),
            "per_page": num("x-per-page", len(data)),
            "total": num("x-total-count", len(data)),
            "total_pages": num("x-total-pages", 1),
            "links": links,
        }
        cursor = headers.get("x-next-cursor") or _cursor_from_link(links.get("next"))
        if cursor:
            meta["next_cursor"] = cursor
        return {"data": data, "meta": meta}

    def _send(
        self,
        method: str,
        path: str,
        body: Any = None,
        extra_headers: Mapping[str, str] | None = None,
        *,
        expect: type | None = dict,
        key: str | None = None,
        anonymous: bool = False,
        only_within: float | None = None,
    ) -> tuple[Any, httpx.Headers]:
        url = f"{self._base_url}{path}"
        session = _without_authorization(self._headers) if anonymous else self._headers
        headers = {**session, **(extra_headers or {})}
        timeout = self._timeout if only_within is None else min(self._timeout, only_within)
        # retry_on_429 allows one retry on its own: needing max_retries as well would make
        # the flag a silent no-op.
        budget = max(self._max_retries, 1) if self._retry_on_429 else self._max_retries
        if only_within is not None:
            budget = 0
        attempts = budget + 1
        content = None if body is None else json.dumps(body).encode()

        for attempt in range(1, attempts + 1):
            last = attempt == attempts
            entry = LogEntry(method=method, url=url, duration_ms=0, request_body=body)
            if budget > 0:
                entry.attempt = attempt
            start = time.monotonic()

            try:
                response = self._exchange(method, url, content, headers, timeout, entry)
            except httpx.TransportError as err:
                # Only a read is asked again. A write that got no answer may have been carried
                # out all the same, and repeating it can do the work twice.
                retry = method == "GET" and not last and isinstance(err, RETRYABLE)
                self._log(entry, start, error=err, will_retry=retry)
                if not retry:
                    raise
                time.sleep(self._retry_delay * 2 ** (attempt - 1))
                continue

            if response.is_success:
                data, problem = _read(response, expect, key)
                if problem is None:
                    self._log(entry, start, response_body=data)
                    return data, response.headers
                unexpected = UnexpectedResponseError(
                    response.status_code, method, path.partition("?")[0], problem
                )
                self._log(entry, start, response_body=data, error=unexpected)
                raise unexpected

            error_body = _json(response)
            retry_after = _retry_after(response)
            error = Rail0ApiError(response.status_code, error_body, retry_after)
            # The one retryable status, whatever the method: the gateway refuses it before
            # the request reaches the application, so nothing ran and nothing can run twice.
            retry = response.status_code == 429 and self._retry_on_429 and not last
            self._log(entry, start, response_body=error_body, error=error, will_retry=retry)
            if not retry:
                raise error
            time.sleep(
                throttle_delay(
                    retry_after=retry_after,
                    attempt=attempt,
                    base=self._retry_delay,
                    cap=self._retry_after_cap,
                )
            )

        raise RuntimeError("unreachable")

    def _exchange(
        self,
        method: str,
        url: str,
        content: bytes | None,
        headers: Mapping[str, str],
        timeout: float,
        entry: LogEntry,
    ) -> httpx.Response:
        """Send one request and read its whole body within the timeout.

        httpx bounds each read, not their sum: a body trickling in would hold the call for as
        long as it likes, so the total is checked at every chunk.

        Raises httpx.RemoteProtocolError for a success that arrives empty. Only a 204 has
        nothing to say: any other success carries JSON, and returning None would read as
        "done" on a submit and as "no results" on a list.
        """
        deadline = time.monotonic() + timeout
        request = self._client.build_request(
            method, url, content=content, headers=headers, timeout=timeout
        )
        response = self._client.send(request, stream=True)
        entry.status = response.status_code
        chunks = []
        try:
            for chunk in response.iter_bytes():
                chunks.append(chunk)
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("the response took too long", request=request)
        except httpx.TransportError:
            # An error status keeps its meaning even when its body is lost.
            if response.is_success:
                raise
            chunks = []
        finally:
            response.close()
        full = b"".join(chunks)
        if response.is_success and response.status_code != 204 and not full:
            raise httpx.RemoteProtocolError(
                f"the response body was lost after HTTP {response.status_code}", request=request
            )
        # iter_bytes has already decoded the content.
        kept = [(k, v) for k, v in response.headers.multi_items() if k != "content-encoding"]
        return httpx.Response(response.status_code, headers=kept, content=full, request=request)

    def _log(
        self,
        entry: LogEntry,
        start: float,
        *,
        response_body: Any = None,
        error: BaseException | None = None,
        will_retry: bool = False,
    ) -> None:
        if self._logger is None:
            return
        entry.duration_ms = (time.monotonic() - start) * 1000
        entry.response_body = response_body
        entry.error = error
        if entry.attempt is not None:
            entry.will_retry = will_retry
        try:
            self._logger(entry)
        except Exception:
            # The request is over: a log that fails must not turn a payment that was submitted
            # into an error, nor hide the error of one that was refused.
            pass


def _without_authorization(headers: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() != "authorization"}


def _json(response: httpx.Response) -> Any:
    """The parsed body, None when it is not JSON (a proxy's HTML page)."""
    try:
        return json.loads(response.content)
    except ValueError:
        return None


def _read(response: httpx.Response, expect: type | None, key: str | None) -> tuple[Any, str | None]:
    """The parsed body of a success, and what is wrong with it for the call that was made."""
    data = None
    if response.content:
        try:
            data = json.loads(response.content)
        except ValueError:
            return None, "the body is not JSON"
    if expect is not None and not isinstance(data, expect):
        return data, f"the body is not {'an array' if expect is list else 'an object'}"
    if key is not None:
        value = data.get(key) if isinstance(data, dict) else None
        if not isinstance(value, str) or not value:
            return data, f"the body has no {key}"
    return data, None


def _retry_after(response: httpx.Response) -> float | None:
    """``Retry-After`` in seconds. The gateway never sends the date form."""
    try:
        seconds = float(response.headers.get("retry-after", ""))
    except ValueError:
        return None
    return seconds if 0 <= seconds <= _LONGEST_RETRY_AFTER else None


def _parse_link_header(raw: str) -> dict[str, str]:
    """RFC 8288 ``Link`` into ``{rel: uri}``. The URIs are relative to the requested URL."""
    out = {}
    for part in raw.split(","):
        uri, _, params = part.partition(";")
        rel = params.strip().removeprefix("rel=").strip('"')
        uri = uri.strip()
        if uri.startswith("<") and uri.endswith(">") and rel:
            out[rel] = uri[1:-1]
    return out


def _cursor_from_link(uri: str | None) -> str | None:
    """The ``after`` of a ``next`` link. None for a page-number link, which has none."""
    if not uri or "?" not in uri:
        return None
    return parse_qs(uri.split("?", 1)[1]).get("after", [None])[0]
