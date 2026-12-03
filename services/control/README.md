# Jarvis control panel

Remote operator interface for a headless Jarvis box. A phone or laptop on the
LAN uses it to supervise and command the voice stack: start/stop services,
watch live state and transcript, issue typed or spoken commands, trigger the
camera, and pull recorded clips.

```
 phone / laptop (PWA)                 Jarvis box
┌────────────────────┐   HTTPS    ┌───────────────────────┐   MQTT (loopback)  ┌──────────────┐
│ status pills, state│ ─────────▶ │ server.py             │ ◀────────────────▶ │ brain, stt,  │
│ transcript, audit  │ ◀───────── │  • REST commands      │  jarvis/status/#   │ tts, wake,   │
│ hold-to-talk mic   │    SSE     │  • SSE event stream   │  jarvis/stt/text   │ clipper      │
└────────────────────┘            │  • auth / audit / ops │  jarvis/brain/...  └──────────────┘
                                  └───────────────────────┘
```

* **Command path:** browser → `POST /api/*` → MQTT publish (e.g. `jarvis/stt/text`)
  or a supervised `start.sh` / `stop.sh` run. Start/stop is serialized: a second
  request while one is in flight gets `409`, never a racing second run.
* **State path:** services publish on `jarvis/status/<svc>`; the panel folds those
  into a single `idle / listening / thinking / speaking` state and pushes it,
  plus transcript lines, to every browser over Server-Sent Events.
* **Request/response over pub/sub:** clip requests carry a correlation ID and
  the HTTP handler waits (with a timeout) for the matching `jarvis/clip/saved`
  reply.

Standard library HTTP server plus `paho-mqtt`; no web framework. The whole
service is three files: `server.py` (HTTP surface + MQTT bridge),
`security.py`, `observability.py`.

## Security model

The panel can start processes, use the camera and inject commands, so it is
treated as a privileged interface.

| Control | Implementation |
|---|---|
| Fail closed | Refuses to start on a non-loopback address without `JARVIS_CONTROL_PIN` (override: `JARVIS_CONTROL_ALLOW_OPEN=1`). |
| Sessions | Login mints a 256-bit random token held server-side with a 12 h expiry. The cookie is `HttpOnly; SameSite=Strict; Secure` and never contains the PIN. Logout revokes server-side. |
| Secret comparison | `hmac.compare_digest` everywhere (cookie-less `X-Jarvis-Pin` header for scripts too). |
| Brute force | Per-client lockout after 5 bad PINs, doubling to a 15 min cap; `429` + `Retry-After`. |
| CSRF | State-changing POSTs must carry a same-origin `Origin`/`Referer`, on top of `SameSite=Strict`. |
| Transport | Self-signed TLS (needed for browser mic access), TLS 1.2 minimum, HTTP → HTTPS redirect. |
| Browser hardening | CSP (`frame-ancestors 'none'`, `object-src 'none'`, `connect-src 'self'`), `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`. Transcript text is HTML-escaped; audit rendering uses `textContent`. |
| Input limits | 10 MB upload cap, 500-char command cap, strict filename allow-list for media (no path traversal), validated clip ranges, tolerant `Content-Length` parsing. |
| Availability | TLS sniffing/handshake happens on the per-connection worker with a 10 s deadline, and idle sockets time out after 45 s, so one stalled client can't freeze the accept loop. |
| Message bus | Mosquitto is published on `127.0.0.1` only, so LAN clients can't bypass the panel's auth by publishing to MQTT directly. |

Known limits: the self-signed certificate is trust-on-first-use; sessions are
in memory (a restart logs everyone out); the broker itself is anonymous and
relies on being loopback-only. For off-LAN access, put it behind Tailscale or
a tunnel with a real certificate rather than port-forwarding.

## Logging and monitoring

| Stream | Where | Purpose |
|---|---|---|
| Operational log | stdout + `logs/control.log` (rotating, 3×2 MB) | Levelled process log: requests with status and latency, MQTT link changes, STT fallbacks. |
| Audit trail | `logs/control-audit.jsonl` (rotating, 5×5 MB), `GET /api/audit`, "Operator audit" card | One JSON object per operator action: timestamp (UTC), action, client IP, success, duration, detail. Covers login/logout, failed auth, CSRF rejects, start/stop/restart, snapshots, clips and every injected command. |
| Health | `GET /healthz` (unauthenticated liveness), `GET /api/health` (authenticated) | Per-service up/down, broker reachability, MQTT link state with connect/disconnect counts, **age of the last message on each telemetry topic**, request counts by route and status, p50/p95/max latency, active sessions and SSE clients. `ok:false` plus a `degraded` list when anything is down. |

Example audit line:

```json
{"ts":"2026-12-03T19:03:17.611+00:00","action":"restart","client":"192.168.4.40","ok":true,"duration_ms":4120.3}
```

The MQTT client reconnects with exponential backoff (2 s → 30 s) and the UI
shows a separate **link** pill, so "service down" and "lost contact with the
bus" are visibly different states.

## API

| Method | Path | Auth | Notes |
|---|---|---|---|
| GET | `/healthz` | – | liveness |
| GET | `/api/status` | – | coarse status for the lock screen |
| POST | `/api/login`, `/api/logout` | – | session management |
| GET | `/api/health`, `/api/audit`, `/api/logs`, `/api/transcript`, `/api/clips` | ✓ | |
| GET | `/api/events` | ✓ | SSE: state, status, transcript, clips |
| POST | `/api/start`, `/api/stop`, `/api/restart` | ✓ | serialized, audited |
| POST | `/api/say` `{text}` | ✓ | inject a typed command |
| POST | `/api/voice` | ✓ | raw audio body → STT → command (`?preview=1` to dry-run) |
| POST | `/api/snap`, `/api/clip` `{seconds}` | ✓ | camera / dashcam |

## Tests

```bash
cd services/control
.venv/bin/python -m unittest -v test_server.py
```

The suite starts the real server on an ephemeral port and covers session
expiry/revocation, lockout escalation, CSRF rejection, header auth, the
"old PIN cookie no longer works" migration, malformed input, path traversal,
and a regression test for the stalled-TLS-client accept-loop hang.
