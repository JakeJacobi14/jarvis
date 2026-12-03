"""Logging, operator audit trail and health metrics for the control panel.

Three separate streams, because they answer different questions:

* Operational log (stdout + rotating ``logs/control.log``): what the process is
  doing. Human-readable, levelled.
* Audit log (rotating ``logs/control-audit.jsonl``): who issued which command,
  from where, and whether it worked. One JSON object per line so it can be
  grepped, tailed or shipped to a log pipeline without parsing prose.
* Metrics (in memory, exposed on ``/api/health``): request counts and latency,
  message-bus link state, and how stale each service's telemetry is.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "[%(asctime)s.%(msecs)03d] CTRL %(levelname)-5s | %(message)s"
LOG_DATEFMT = "%H:%M:%S"


def setup_logging(log_dir: Path, level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger("jarvis.control")
    if logger.handlers:
        return logger
    logger.setLevel(level.upper() if level else "INFO")
    logger.propagate = False
    fmt = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATEFMT)

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    logger.addHandler(console)

    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        rotating = RotatingFileHandler(
            log_dir / "control.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        rotating.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z"
            )
        )
        logger.addHandler(rotating)
    except OSError as e:
        logger.warning("file logging disabled: %s", e)
    return logger


class AuditLog:
    """Append-only JSONL record of operator actions, with size-based rotation."""

    def __init__(self, path: Path | None, recent: int = 200):
        self._recent: deque[dict] = deque(maxlen=recent)
        self._lock = threading.Lock()
        self._logger = logging.getLogger("jarvis.control.audit")
        self._logger.propagate = False
        self._logger.setLevel(logging.INFO)
        if path is not None and not self._logger.handlers:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                handler = RotatingFileHandler(
                    path, maxBytes=5_000_000, backupCount=5, encoding="utf-8"
                )
                handler.setFormatter(logging.Formatter("%(message)s"))
                self._logger.addHandler(handler)
            except OSError as e:
                logging.getLogger("jarvis.control").warning("audit file disabled: %s", e)

    def record(
        self,
        action: str,
        *,
        client: str,
        ok: bool,
        detail: str = "",
        duration_ms: float | None = None,
        **fields,
    ) -> dict:
        event = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "action": action,
            "client": client,
            "ok": ok,
        }
        if detail:
            event["detail"] = detail[:300]
        if duration_ms is not None:
            event["duration_ms"] = round(duration_ms, 1)
        event.update(fields)
        with self._lock:
            self._recent.append(event)
        self._logger.info(json.dumps(event, separators=(",", ":")))
        return event

    def recent(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._recent)[-limit:]


class Metrics:
    """Thread-safe counters and link/telemetry health for /api/health."""

    def __init__(self, latency_window: int = 500, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self.started_at = clock()
        self._requests: Counter[str] = Counter()
        self._statuses: Counter[int] = Counter()
        self._latencies: deque[float] = deque(maxlen=latency_window)
        self._auth_failures = 0
        self._mqtt_connected = False
        self._mqtt_connects = 0
        self._mqtt_disconnects = 0
        self._mqtt_messages = 0
        self._mqtt_last_message: float | None = None
        self._topic_last_seen: dict[str, float] = {}

    # ── http ──
    def observe_request(self, route: str, status: int, duration_ms: float) -> None:
        with self._lock:
            self._requests[route] += 1
            self._statuses[status] += 1
            self._latencies.append(duration_ms)

    def auth_failure(self) -> None:
        with self._lock:
            self._auth_failures += 1

    # ── message bus ──
    def mqtt_connected(self) -> None:
        with self._lock:
            self._mqtt_connected = True
            self._mqtt_connects += 1

    def mqtt_disconnected(self) -> None:
        with self._lock:
            if self._mqtt_connected:
                self._mqtt_disconnects += 1
            self._mqtt_connected = False

    def mqtt_message(self, topic: str) -> None:
        now = self._clock()
        with self._lock:
            self._mqtt_messages += 1
            self._mqtt_last_message = now
            self._topic_last_seen[topic] = now

    @property
    def mqtt_ok(self) -> bool:
        with self._lock:
            return self._mqtt_connected

    # ── report ──
    def snapshot(self) -> dict:
        now = self._clock()
        with self._lock:
            lat = sorted(self._latencies)
            return {
                "uptime_sec": round(now - self.started_at, 1),
                "http": {
                    "requests_total": sum(self._requests.values()),
                    "by_route": dict(self._requests),
                    "by_status": {str(k): v for k, v in sorted(self._statuses.items())},
                    "auth_failures": self._auth_failures,
                    "latency_ms": {
                        "p50": _percentile(lat, 0.50),
                        "p95": _percentile(lat, 0.95),
                        "max": round(lat[-1], 1) if lat else None,
                        "samples": len(lat),
                    },
                },
                "mqtt": {
                    "connected": self._mqtt_connected,
                    "connects": self._mqtt_connects,
                    "disconnects": self._mqtt_disconnects,
                    "messages": self._mqtt_messages,
                    "last_message_age_sec": _age(now, self._mqtt_last_message),
                },
                "telemetry_age_sec": {
                    topic: _age(now, seen)
                    for topic, seen in sorted(self._topic_last_seen.items())
                },
            }


def _age(now: float, then: float | None) -> float | None:
    return None if then is None else round(now - then, 1)


def _percentile(sorted_values: list[float], q: float) -> float | None:
    if not sorted_values:
        return None
    idx = min(len(sorted_values) - 1, int(round(q * (len(sorted_values) - 1))))
    return round(sorted_values[idx], 1)
