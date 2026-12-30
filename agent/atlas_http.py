"""Keep-alive HTTPS session with Digest authentication, and the retries of the metrics APIs.

urllib opens two connections per Atlas call (401 challenge, then the answer). A session keeps one connection per
thread and reuses the challenge, so a call is normally one request on an open connection. Standard library only.
"""
from __future__ import annotations

import http.client
import io
import json
import random
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import (HTTPDigestAuthHandler, HTTPPasswordMgrWithDefaultRealm, build_opener, getproxies,
                            parse_http_list, parse_keqv_list, proxy_bypass)

from .common import logger

RETRY_STATUSES = {500, 502, 503, 504}
MAX_THROTTLED = 8  # attempts of one call answered 429: Atlas refills its bucket every minute
_DROPPED = (http.client.RemoteDisconnected, http.client.CannotSendRequest, BrokenPipeError, ConnectionResetError)


class Session:
    """``open(request, timeout)`` like a urllib opener, for GET requests of one HTTPS origin and one thread."""

    def __init__(self, origins, username: str, password: str):
        manager = HTTPPasswordMgrWithDefaultRealm()
        for origin in origins:
            manager.add_password(None, origin, username, password)
        self._digest = HTTPDigestAuthHandler(manager)
        self._fallback = build_opener(HTTPDigestAuthHandler(manager))
        self._conn, self._host, self._challenge = None, None, None

    def close(self):
        if self._conn is not None:
            self._conn.close()
        self._conn = None

    def _send(self, request, timeout):
        headers = {**dict(request.header_items()), "Host": request.host}
        if self._challenge:
            answer = self._digest.get_authorization(request, self._challenge)
            if answer:
                headers["Authorization"] = "Digest " + answer
        for attempt in (1, 2):
            reused = self._conn is not None and self._host == request.host
            if not reused:
                self.close()
                self._conn, self._host = http.client.HTTPSConnection(request.host, timeout=timeout), request.host
            try:
                self._conn.request("GET", request.selector, headers=headers)
                response = self._conn.getresponse()
                body = response.read()
            except _DROPPED:
                self.close()
                if not reused or attempt == 2:  # an idle connection closed by the server is opened again, once
                    raise
                continue
            except BaseException:
                self.close()  # never reuse a connection left in the middle of an answer
                raise
            if response.will_close:
                self.close()
            return response, body

    def open(self, request, timeout=None):
        proxied = getproxies().get("https") and not proxy_bypass(request.host)
        if request.type != "https" or proxied or request.get_method() != "GET":
            return self._fallback.open(request, timeout=timeout)
        response, body = self._send(request, timeout)
        if response.status == 401:
            scheme, _, fields = (response.headers.get("WWW-Authenticate") or "").partition(" ")
            if scheme.lower() == "digest":  # first call, or an expired nonce
                self._challenge = parse_keqv_list(parse_http_list(fields))
                response, body = self._send(request, timeout)
        if not 200 <= response.status < 300:
            raise HTTPError(request.full_url, response.status, response.reason, response.headers, io.BytesIO(body))
        return io.BytesIO(body)


_local = threading.local()


def session(origins, username: str, password: str) -> Session:
    """The session of this thread for these credentials."""
    cache = _local.__dict__.setdefault("sessions", {})
    key = (tuple(origins), username, password)
    if key not in cache:
        cache[key] = Session(origins, username, password)
    return cache[key]


class _Pause:
    """One 429 makes every thread wait: they share the same Atlas limit."""

    def __init__(self):
        self._lock, self._until = threading.Lock(), 0.0

    def extend(self, seconds: float):
        with self._lock:
            self._until = max(self._until, time.monotonic() + seconds)

    def wait(self):
        while (left := self._until - time.monotonic()) > 0:
            time.sleep(min(left, 5) + random.uniform(0, 0.2))


_pause = _Pause()


def _retry_after(error) -> float:
    try:
        return max(0.0, float((error.headers or {}).get("Retry-After")))
    except (TypeError, ValueError, AttributeError):
        return 0.0


def get_json(opener, request, config: dict):
    """GET with retries: 429 waits as long as Atlas asks (at least 5, 10, 20... s, at most 60 s more), 5xx and network
    errors are retried ``max_retries`` times (default 3 here). Other HTTP errors are raised at once."""
    attempts = max(1, int(config.get("max_retries", 3)))
    failures = throttled = 0
    while True:
        _pause.wait()
        try:
            with opener.open(request, timeout=int(config.get("http_timeout_seconds", 120))) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code == 429 and throttled + 1 < MAX_THROTTLED:
                throttled += 1
                delay = max(_retry_after(error), min(5 * 2 ** (throttled - 1), 60))
                logger.warning("Atlas API rate limit reached: waiting %.0f s (attempt %d)", delay, throttled)
                _pause.extend(delay)
                continue
            failures += 1
            if error.code not in RETRY_STATUSES or failures >= attempts:
                raise
            reason = f"HTTP {error.code}"
        except (URLError, TimeoutError, ConnectionError, http.client.HTTPException) as error:
            failures += 1
            if failures >= attempts:
                raise
            reason = type(error).__name__
        logger.warning("Atlas API call failed (%s), retrying attempt=%d/%d", reason, failures + 1, attempts)
        time.sleep(min(2 ** (failures - 1), 30))
