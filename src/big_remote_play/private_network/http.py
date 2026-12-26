"""Minimal JSON-over-HTTPS client shared by the provider REST APIs.

Security properties:

* credentials travel only in request headers, never in the URL or argv;
* redirects are refused, so an ``Authorization`` header can never be replayed
  to another host;
* only ``https`` is accepted, except ``http`` to a loopback address when the
  caller explicitly allows it (a Headscale server on the same computer), and
  that one never goes through a proxy;
* every request has a timeout for the whole answer and a response-size limit;
* error details are redacted before they reach a caller.
"""

from __future__ import annotations

import http.client
import io
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from .redaction import redact, redact_values

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
DETAIL_LIMIT = 4000
DEFAULT_TIMEOUT = 10.0
USER_AGENT = "BigRemotePlay"


class ApiErrorKind(StrEnum):
    AUTH = "auth"  # 401: credential missing, wrong, expired or revoked
    FORBIDDEN = "forbidden"  # 403: credential valid, permission (scope) missing
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    BAD_REQUEST = "bad_request"
    UNAVAILABLE = "unavailable"  # DNS, refused connection, TLS failure, 5xx
    TIMEOUT = "timeout"
    INVALID_RESPONSE = "invalid_response"
    REDIRECT = "redirect"
    INSECURE_URL = "insecure_url"


def _beginning(detail: str) -> str:
    """What is redacted of a long error text, cut between words: half a credential is not recognized."""
    if len(detail) <= DETAIL_LIMIT:
        return detail
    words = re.match(r"(?s).*(?=\s)", detail[: DETAIL_LIMIT + 1])
    return words.group() if words else ""


@dataclass(frozen=True)
class ApiResult:
    ok: bool
    status: int = 0
    data: Any = None
    error: ApiErrorKind | None = None
    detail: str = ""

    @classmethod
    def failure(cls, error: ApiErrorKind, detail: str = "", status: int = 0) -> ApiResult:
        return cls(False, status=status, error=error, detail=redact(_beginning(detail))[:300])


class AuthLookupFailed(Exception):
    """Raised by ``auth_headers`` when asking for the credential failed; ``result`` says how."""

    def __init__(self, result: ApiResult) -> None:
        super().__init__(result.detail)
        self.result = result


class _TimedReader(io.RawIOBase):
    """Bytes of one answer, with one time limit for all of them."""

    def __init__(self, raw: io.RawIOBase, sock: socket.socket, seconds: float) -> None:
        self._raw = raw
        self._sock = sock
        self._seconds = seconds
        self._deadline = time.monotonic() + seconds

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int | None:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("the answer took too long")
        self._sock.settimeout(left)
        try:
            return self._raw.readinto(buffer)
        finally:
            self._sock.settimeout(self._seconds)

    def close(self) -> None:
        self._raw.close()
        super().close()


class TimedResponse(http.client.HTTPResponse):
    """A response whose whole answer, headers included, must arrive within the connection's timeout.

    The socket's own timeout starts again at every byte, so a server that
    sends one at a time would hold the caller for hours.
    """

    def __init__(self, sock: socket.socket, *args: Any, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(_TimedReader(self.fp.detach(), sock, sock.gettimeout() or DEFAULT_TIMEOUT))


class _HttpConnection(http.client.HTTPConnection):
    response_class = TimedResponse


class _HttpsConnection(http.client.HTTPSConnection):
    response_class = TimedResponse


class _HttpHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_HttpConnection, req)


class _HttpsHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_HttpsConnection, req)


# (method, url, headers, body, timeout) -> (status, body bytes)
Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status


_OPENER = urllib.request.build_opener(_HttpHandler, _HttpsHandler, _RefuseRedirects)
# A server on this computer is asked directly: a proxy would read the credential.
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _HttpHandler, _HttpsHandler, _RefuseRedirects)


def _default_transport(method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    opener = _LOOPBACK_OPENER if _is_loopback(urllib.parse.urlsplit(url).hostname or "") else _OPENER
    try:
        with opener.open(request, timeout=timeout) as response:  # nosec B310 - scheme validated by normalize_base_url
            return int(response.status), response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        try:
            payload = error.read(MAX_RESPONSE_BYTES + 1)
        except (OSError, http.client.HTTPException):
            payload = b""
        return int(error.code), payload


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalize_base_url(value: str, *, allow_http_loopback: bool = False) -> str:
    """Validate an API origin and return it without a trailing slash.

    Raises ``ValueError`` for anything that is not a plain https origin
    (optionally with a path prefix): credentials in the URL, a query string,
    whitespace, or an unencrypted scheme to a non-loopback host.
    """
    text = (value or "").strip()
    if not text or any(character.isspace() or ord(character) < 32 for character in text):
        raise ValueError("invalid URL")
    candidate = text if "://" in text else f"https://{text}"
    parsed = urllib.parse.urlsplit(candidate)
    host = parsed.hostname or ""
    if not host or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("invalid URL")
    if parsed.scheme == "http":
        if not (allow_http_loopback and _is_loopback(host)):
            raise ValueError("insecure URL")
    elif parsed.scheme != "https":
        raise ValueError("invalid URL")
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("invalid URL") from error
    if port is not None and not 1 <= port <= 65_535:
        raise ValueError("invalid URL")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), "", ""))


def path_segment(value: object) -> str:
    """Percent-encode one URL path segment (``/`` and ``..`` cannot escape)."""
    text = str(value)
    if text in {"", ".", ".."}:
        raise ValueError("invalid path segment")
    return urllib.parse.quote(text, safe="")


def json_list(data: Any, key: str) -> list:
    """A JSON list, whether returned bare or wrapped as ``{key: [...]}``; empty for anything else."""
    if isinstance(data, dict):
        data = data.get(key)
    return data if isinstance(data, list) else []


def parse_timestamp(value: object) -> float | None:
    """Epoch seconds of an RFC 3339 time (``2026-10-06T12:00:00.123456789Z``), else ``None``."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.strip()).timestamp()
    except ValueError:
        return None


class JsonHttpClient:
    """Send JSON requests to one API origin with caller-supplied auth headers."""

    def __init__(
        self,
        base_url: str,
        *,
        auth_headers: Callable[[], Mapping[str, str]] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        transport: Transport | None = None,
        allow_http_loopback: bool = False,
    ) -> None:
        self.base_url = normalize_base_url(base_url, allow_http_loopback=allow_http_loopback)
        self._auth_headers = auth_headers or dict
        self.timeout = timeout
        self._transport = transport or _default_transport

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, object] | None = None,
        json_body: Any = None,
        form: Mapping[str, str] | None = None,
        authenticated: bool = True,
    ) -> ApiResult:
        if not path.startswith("/"):
            path = "/" + path
        url = self.base_url + path
        if query:
            pairs = [(key, str(value)) for key, value in query.items() if value is not None]
            url += "?" + urllib.parse.urlencode(pairs)
        headers: dict[str, str] = {"Accept": "application/json", "User-Agent": USER_AGENT}
        body: bytes | None = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif form is not None:
            body = urllib.parse.urlencode(dict(form)).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        secrets: list[str] = []
        if authenticated:
            try:
                auth = dict(self._auth_headers())
            except AuthLookupFailed as failure:
                return failure.result
            except Exception as error:  # noqa: BLE001 - a credential lookup failure is an auth problem
                return ApiResult.failure(ApiErrorKind.AUTH, str(error))
            headers.update(auth)
            # Servers sometimes quote what they rejected; never pass it on.
            secrets = [part for value in auth.values() for part in str(value).split()]
        if form is not None:
            secrets.extend(str(value) for value in form.values())
        try:
            status, payload = self._transport(method, url, headers, body, self.timeout)
        except TimeoutError:
            return ApiResult.failure(ApiErrorKind.TIMEOUT)
        except urllib.error.URLError as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return ApiResult.failure(ApiErrorKind.TIMEOUT)
            return ApiResult.failure(ApiErrorKind.UNAVAILABLE, str(reason))
        except OSError as error:
            return ApiResult.failure(ApiErrorKind.UNAVAILABLE, str(error))
        except UnicodeEncodeError:  # only a credential can hold text that no header takes
            return ApiResult.failure(ApiErrorKind.AUTH)
        except (http.client.HTTPException, ValueError) as error:  # its message can quote a header
            return ApiResult.failure(ApiErrorKind.INVALID_RESPONSE, type(error).__name__)
        return self._interpret(status, payload, secrets)

    def get(self, path: str, **kwargs: Any) -> ApiResult:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> ApiResult:
        return self.request("POST", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> ApiResult:
        return self.request("DELETE", path, **kwargs)

    @staticmethod
    def _interpret(status: int, payload: bytes, secrets: Iterable[str]) -> ApiResult:
        if len(payload) > MAX_RESPONSE_BYTES:
            return ApiResult.failure(ApiErrorKind.INVALID_RESPONSE, "response too large", status)
        data: Any = None
        is_json = True
        text = payload.decode("utf-8", errors="replace").strip()
        if text:
            try:
                data = json.loads(text)
            except (ValueError, RecursionError):
                is_json = False
        if 200 <= status < 300:
            if not is_json:
                return ApiResult.failure(ApiErrorKind.INVALID_RESPONSE, "response is not JSON", status)
            return ApiResult(True, status=status, data=data)
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("message") or data.get("error") or data.get("detail") or "")
        kind = {
            401: ApiErrorKind.AUTH,
            403: ApiErrorKind.FORBIDDEN,
            404: ApiErrorKind.NOT_FOUND,
            429: ApiErrorKind.RATE_LIMITED,
        }.get(status)
        if kind is None:
            if 300 <= status < 400:
                kind = ApiErrorKind.REDIRECT
            elif 400 <= status < 500:
                kind = ApiErrorKind.BAD_REQUEST
            else:
                kind = ApiErrorKind.UNAVAILABLE
        # Removed before failure() shortens the text, which could keep the first part of one.
        return ApiResult.failure(kind, redact_values(_beginning(detail), secrets), status)
