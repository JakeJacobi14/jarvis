"""Authentication, session and request-hardening primitives for the control panel.

Threat model: the panel is reachable by anything on the LAN and can start and
stop processes, trigger the camera and inject spoken commands. So:

* The PIN never leaves the login request. A successful login mints a random,
  server-side session token with an absolute expiry; the cookie carries only
  that token.
* Secrets are compared in constant time.
* Failed logins are throttled per client address with an escalating lockout.
* State-changing requests must come from the panel's own origin (CSRF guard on
  top of SameSite=Strict cookies).
* Every response carries a restrictive set of browser security headers.
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

SESSION_COOKIE = "jarvis_session"
SESSION_TTL_SEC = 12 * 60 * 60

# Inline <script>/<style> blocks exist in the panel pages, so 'unsafe-inline'
# is still needed there; everything else is locked to this origin.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=(self)",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def secret_matches(supplied: str, expected: str) -> bool:
    """Constant-time comparison; an empty expected secret never matches."""
    if not expected:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def is_loopback(host: str) -> bool:
    return host in {"127.0.0.1", "::1", "localhost"}


def same_origin(origin: str | None, referer: str | None, host: str | None) -> bool:
    """True when the request was issued by a page served from this host.

    Browsers always send Origin on cross-origin POSTs, so a missing Origin with
    a missing Referer means a non-browser client (curl, scripts) — those can't
    ride a victim's cookie, so they're allowed through to the auth check.
    """
    if not host:
        return False
    source = origin or referer
    if not source:
        return True
    if source == "null":
        return False
    return urlparse(source).netloc.lower() == host.lower()


@dataclass
class _Session:
    client: str
    expires_at: float


class SessionStore:
    """In-memory session tokens. Restarting the panel logs everyone out."""

    def __init__(self, ttl_sec: float = SESSION_TTL_SEC, clock=time.monotonic):
        self._ttl = ttl_sec
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, _Session] = {}

    def create(self, client: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._purge_locked()
            self._sessions[token] = _Session(client, self._clock() + self._ttl)
        return token

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            session = self._sessions.get(token)
            if session is None:
                return False
            if session.expires_at <= self._clock():
                del self._sessions[token]
                return False
            return True

    def revoke(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._sessions.pop(token, None)

    def count(self) -> int:
        with self._lock:
            self._purge_locked()
            return len(self._sessions)

    def _purge_locked(self) -> None:
        now = self._clock()
        for token in [t for t, s in self._sessions.items() if s.expires_at <= now]:
            del self._sessions[token]


@dataclass
class _Attempts:
    failures: int = 0
    locked_until: float = 0.0
    last_failure: float = field(default=0.0)


class LoginThrottle:
    """Per-client brute-force protection for the PIN.

    After `free_attempts` failures the client is locked out, and each further
    failure doubles the lockout up to `max_lockout_sec`. A quiet period of
    `reset_after_sec` forgives the history.
    """

    def __init__(
        self,
        free_attempts: int = 5,
        base_lockout_sec: float = 30.0,
        max_lockout_sec: float = 15 * 60.0,
        reset_after_sec: float = 60 * 60.0,
        clock=time.monotonic,
    ):
        self._free = free_attempts
        self._base = base_lockout_sec
        self._max = max_lockout_sec
        self._reset_after = reset_after_sec
        self._clock = clock
        self._lock = threading.Lock()
        self._by_client: dict[str, _Attempts] = {}

    def retry_after(self, client: str) -> float:
        """Seconds until this client may try again (0 when allowed)."""
        with self._lock:
            state = self._by_client.get(client)
            if state is None:
                return 0.0
            return max(0.0, state.locked_until - self._clock())

    def record_failure(self, client: str) -> float:
        """Register a bad PIN; returns the lockout now in force (seconds)."""
        now = self._clock()
        with self._lock:
            state = self._by_client.setdefault(client, _Attempts())
            if state.last_failure and now - state.last_failure > self._reset_after:
                state.failures = 0
            state.failures += 1
            state.last_failure = now
            over = state.failures - self._free
            if over >= 0:
                lockout = min(self._max, self._base * (2 ** over))
                state.locked_until = now + lockout
                return lockout
            return 0.0

    def record_success(self, client: str) -> None:
        with self._lock:
            self._by_client.pop(client, None)
