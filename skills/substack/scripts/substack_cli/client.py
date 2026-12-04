"""Substack CLI — HTTP client: transport, retries, rate limiting, errors."""
import json
import sys
import time
from typing import Any, Literal, Optional

import httpx
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from substack_cli.auth import (
    _REAUTH_TYPE,
    build_headers,
    cookie_expiry_hint,
    reauthentication_hint,
    redact,
)
from substack_cli.models import extract_list, extract_pagination_meta

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SUBSTACK_COM = "https://substack.com"  # host "A"
DEFAULT_TIMEOUT = 30.0
DEFAULT_MIN_INTERVAL = 1.0
DEFAULT_MAX_RETRIES = 3

# Methods safe to retry after a transport error (timeout/connection reset) —
# i.e. where re-sending cannot cause a duplicate server-side effect. POST is
# deliberately excluded: a transport error during POST means the outcome is
# unknown (the write may have already committed), so retrying could double it.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "DELETE"})

_console = Console(stderr=True)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SubstackApiError(Exception):
    """Raised when the Substack API returns an error response."""

    def __init__(
        self, message: str, status_code: Optional[int] = None, body: Any = None
    ):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


# ---------------------------------------------------------------------------
# SubstackClient
# ---------------------------------------------------------------------------


class SubstackClient:
    """HTTP transport for the Substack unofficial API.

    Handles two-host routing (publication subdomain vs substack.com),
    request throttling, retry with exponential backoff on 429,
    and cookie-value redaction in all error messages.
    """

    def __init__(
        self,
        cookies: str,
        publication_url: str,
        timeout: float = DEFAULT_TIMEOUT,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ):
        self._cookies = cookies
        # Ensure publication_url has https:// prefix
        if not publication_url.startswith("http"):
            publication_url = "https://" + publication_url
        self._publication_url = publication_url.rstrip("/")
        self._timeout = timeout
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._last_request_time: float = 0.0

        self._httpx_client = httpx.Client(
            headers=build_headers(cookies),
            timeout=timeout,
        )

    # -- private helpers ---------------------------------------------------

    def _base_url(self, host: str) -> str:
        if host == "A":
            return SUBSTACK_COM
        return self._publication_url

    def _throttle(self) -> None:
        """Sleep if we're within min_interval of the last request."""
        elapsed = time.time() - self._last_request_time
        if elapsed < self._min_interval:
            time.sleep(self._min_interval - elapsed)

    def _redact_message(self, message: str) -> str:
        """Scrub cookie values from an error message."""
        return redact(message, self._cookies)

    def _parse_error_body(self, response: httpx.Response) -> Any:
        """Try to parse the response body as JSON, fall back to raw text."""
        try:
            return response.json()
        except Exception:
            return response.text

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Raise SubstackApiError for non-2xx responses."""
        status = response.status_code
        if status < 400:
            return

        body = self._parse_error_body(response)
        body_str = body if isinstance(body, str) else json.dumps(body)
        # Build the base message
        message = f"Substack API error {status}: {body_str}"

        # Check for reauthentication_required BEFORE the generic 401/403 hint.
        # Substack returns HTTP 403 with {"type": "reauthentication_required"}
        # when a fresh browser sign-in is needed even though the session cookie
        # is otherwise valid for other endpoints.  Gracefully fall back when
        # the body is not JSON (body is a str in that case).
        _body_type = body.get("type") if isinstance(body, dict) else None
        if status == 403 and _body_type == _REAUTH_TYPE:
            message = f"{message}\n{reauthentication_hint()}"
        else:
            hint = cookie_expiry_hint(status)
            if hint:
                message = f"{message}\n{hint}"
            elif status == 404:
                message = f"Substack API error: {response.url.path} not found (404). {body_str}"

        # Redact any cookie values that may have leaked into the message
        message = self._redact_message(message)

        # Redact body too — API error responses can echo cookie values
        if isinstance(body, str):
            redacted_body: Any = self._redact_message(body)
        else:
            redacted_body_str = self._redact_message(json.dumps(body))
            try:
                redacted_body = json.loads(redacted_body_str)
            except Exception:
                redacted_body = redacted_body_str

        raise SubstackApiError(message, status_code=status, body=redacted_body)

    def _request(
        self,
        method: str,
        path: str,
        *,
        host: str = "P",
        json_body: Optional[dict] = None,
        **params: Any,
    ) -> Any:
        """Core request method with retry, throttle, and error handling."""
        base_url = self._base_url(host)
        url = f"{base_url}{path}"

        # Defensive copy — never mutate caller's dicts
        if json_body is not None:
            json_body = dict(json_body)

        attempts = 0
        max_attempts = self._max_retries + 1  # initial + retries

        while True:
            attempts += 1
            self._throttle()

            try:
                if method == "GET":
                    response = self._httpx_client.get(
                        url, params=params or None
                    )
                elif method == "POST":
                    response = self._httpx_client.post(
                        url, params=params or None, json=json_body
                    )
                elif method == "PUT":
                    response = self._httpx_client.put(
                        url, params=params or None, json=json_body
                    )
                elif method == "DELETE":
                    response = self._httpx_client.delete(
                        url, params=params or None
                    )
                else:
                    raise ValueError(f"Unsupported method: {method}")
            except httpx.HTTPError as exc:
                msg = self._redact_message(str(exc))
                # Never retry a transport error for non-idempotent methods
                # (POST, PUT) — the request may have already been committed by
                # the server, so re-sending risks a duplicate write.
                if method in _IDEMPOTENT_METHODS and attempts < max_attempts:
                    time.sleep(2 ** (attempts - 1))
                    continue
                if method not in _IDEMPOTENT_METHODS:
                    msg = f"{msg} (server may have committed this write)"
                raise SubstackApiError(msg, status_code=None) from exc

            self._last_request_time = time.time()

            # Retry on 429
            if response.status_code == 429 and attempts < max_attempts:
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        delay = 2 ** (attempts - 1)
                else:
                    delay = 2 ** (attempts - 1)
                time.sleep(delay)
                continue

            self._raise_for_status(response)

            # Success — parse JSON if content-type allows, else raw text
            content_type = response.headers.get("content-type", "")
            if "json" in content_type:
                return response.json()
            # Try JSON anyway (some endpoints don't set content-type correctly)
            try:
                return response.json()
            except Exception:
                return response.text

    # -- public verbs ------------------------------------------------------

    def get(
        self, path: str, *, host: Literal["A", "P"] = "P", **params: Any
    ) -> Any:
        return self._request("GET", path, host=host, **params)

    def post(
        self,
        path: str,
        *,
        host: Literal["A", "P"] = "P",
        json_body: Optional[dict] = None,
        **params: Any,
    ) -> Any:
        return self._request("POST", path, host=host, json_body=json_body, **params)

    def put(
        self,
        path: str,
        *,
        host: Literal["A", "P"] = "P",
        json_body: Optional[dict] = None,
        **params: Any,
    ) -> Any:
        return self._request("PUT", path, host=host, json_body=json_body, **params)

    def delete(
        self, path: str, *, host: Literal["A", "P"] = "P", **params: Any
    ) -> Any:
        return self._request("DELETE", path, host=host, **params)

    def download(self, url: str) -> bytes:
        """Fetch a file URL returned by an export job and return raw bytes.

        Handles two URL shapes observed in the wild:
        - Relative path (e.g. "/api/v1/publication_export/<id>/file"): resolved
          against the publication host; session cookies are sent (same origin).
        - Absolute URL on the publication host: cookies are sent.
        - Absolute URL on a DIFFERENT host (e.g. a pre-signed S3/GCS URL):
          fetched WITHOUT the Substack session cookie to avoid leaking it to a
          third-party storage host.  The URL itself is not logged (may contain
          a pre-signed query string).

        Not retried on transport errors — the simplest safe default is to
        surface the error and let the caller decide.
        Raises SubstackApiError on non-2xx or transport errors.

        NOTE: whether the file endpoint responds with raw CSV bytes or a
        redirect to a pre-signed storage URL has not been directly observed
        (2026-12-04).  httpx follows redirects by default; if the redirect
        target is a third-party host, we detect the host mismatch and re-fetch
        without cookies (see cross-host logic below).
        """
        from urllib.parse import urlparse, urljoin

        # Resolve relative URLs against the publication host.
        if not url.startswith("http://") and not url.startswith("https://"):
            url = urljoin(self._publication_url + "/", url.lstrip("/"))

        pub_host = urlparse(self._publication_url).netloc
        req_host = urlparse(url).netloc

        self._throttle()
        try:
            if req_host == pub_host:
                # Same-origin: use the cookie-bearing client (follows redirects).
                response = self._httpx_client.get(url)
            else:
                # Cross-origin (e.g. pre-signed S3): do NOT send Substack cookies.
                with httpx.Client(timeout=self._timeout) as anon_client:
                    response = anon_client.get(url)
        except httpx.HTTPError as exc:
            raise SubstackApiError(
                self._redact_message(f"Download failed: {exc}"), status_code=None
            ) from exc
        self._last_request_time = time.time()

        # If the cookie-bearing client followed a redirect to a third-party
        # host, re-fetch the final URL without cookies.  (httpx follows
        # redirects transparently; response.url reflects the final URL.)
        final_host = response.url.host if hasattr(response, "url") else pub_host
        if req_host == pub_host and final_host and final_host != pub_host:
            try:
                with httpx.Client(timeout=self._timeout) as anon_client:
                    response = anon_client.get(str(response.url))
            except httpx.HTTPError as exc:
                raise SubstackApiError(
                    self._redact_message(f"Download (redirect) failed: {exc}"),
                    status_code=None,
                ) from exc

        self._raise_for_status(response)
        return response.content


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def emit_error(
    message: str, *, status_code: Optional[int] = None, pretty: bool = False
) -> None:
    """Print a JSON error to stderr and exit 1.

    Under --pretty, also render a red Rich panel to stderr for human
    readability, but the machine-parseable JSON is always emitted.
    """
    err_obj = {"error": True, "message": message, "status_code": status_code}
    sys.stderr.write(json.dumps(err_obj, ensure_ascii=False) + "\n")

    if pretty:
        _console.print(
            Panel(
                f"[red]{message}[/red]"
                + (f"\nStatus: {status_code}" if status_code else ""),
                title="[red]Error[/red]",
                border_style="red",
            )
        )

    sys.exit(1)


def output(data: Any, pretty: bool) -> None:
    """Print data as compact JSON (default) or Rich panel (--pretty)."""
    if pretty:
        if isinstance(data, dict):
            _console.print(Panel(json.dumps(data, indent=2, ensure_ascii=False), title="Result"))
        elif isinstance(data, list):
            _console.print(Panel(json.dumps(data, indent=2, ensure_ascii=False), title="Result"))
        else:
            _console.print(Panel(str(data), title="Result"))
    else:
        print(json.dumps(data, ensure_ascii=False))


def output_list(data: Any, pretty: bool, title: str = "Results") -> None:
    """Normalize an envelope via extract_list, then output."""
    items = extract_list(data, "posts", "comments", "items", "results", "data")
    if pretty:
        if items and isinstance(items[0], dict):
            table = Table(title=title)
            # Use keys from the first item as columns
            for key in items[0]:
                table.add_column(key, overflow="fold")
            for row in items:
                table.add_row(*[Text(str(row.get(k, ""))) for k in items[0]])
            _console.print(table)
        else:
            _console.print(Panel(json.dumps(items, indent=2, ensure_ascii=False), title=title))
    else:
        print(json.dumps(items, ensure_ascii=False))
