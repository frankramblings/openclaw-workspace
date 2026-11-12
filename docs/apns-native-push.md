# Native push (APNs) for the Gary iOS app

Backend module: `backend/apns.py`. Browser Web Push (`backend/push.py`) is unchanged; `push.send()` fires both transports concurrently, so every place that sends web push also sends native push, even when pywebpush is not installed.

## Config

JSON file, default `~/.config/openclaw/apns/config.json`, override with env `OPENCLAW_APNS_CONFIG`:

```json
{"key_id": "ABC123DEFG", "team_id": "TEAM123456", "key_path": "/path/to/AuthKey_ABC123DEFG.p8", "bundle_id": "com.example.app"}
```

All four keys are required. The `.p8` (Apple "APNs Auth Key") stays wherever `key_path` points; it is never copied, logged or committed. The status route only checks that the file exists; it does not read it.

Test-only env: `OPENCLAW_APNS_SANDBOX_HOST`, `OPENCLAW_APNS_PRODUCTION_HOST` (replace the Apple hosts), `OPENCLAW_APNS_CA_BUNDLE` (PEM that curl should trust, for a loopback mock).

## Routes

| Method | Path | Body | Notes |
|---|---|---|---|
| POST | `/api/push/apns/device` | `{token, environment, bundle_id?, device_name?}` | token: 64 to 200 hex chars (case-insensitive, stored lowercase). environment: `sandbox` or `production`. Extra fields ignored. Returns `{"ok": true}`. |
| DELETE | `/api/push/apns/device` | `{token, environment?}` | Returns `{"ok": true, "removed": bool}`. If `environment` is given it must match the stored row, so a late DELETE for an old environment cannot drop a fresh registration. |
| GET | `/api/push/apns/status` | | `{"configured": bool, "devices": n, "reason"?: str}` |

(`/api/push/devices` is an alias for all three.)

One row per token. Re-registering a token under another environment replaces the old row. Storage: `<DATA_DIR>/push/apns-devices.json`, mode 0600, atomic writes.

## Sending

- Host per token: `sandbox` -> `api.sandbox.push.apple.com`, `production` -> `api.push.apple.com`. Debug/Xcode builds register `sandbox`; TestFlight and App Store builds register `production`.
- HTTP/2 via `curl --http2`. URL and headers (including the bearer JWT) go through `curl --config -` on stdin, so nothing secret is in the process list.
- Headers: `authorization: bearer <jwt>`, `apns-topic` (bundle id), `apns-push-type: alert`, `apns-priority: 10`, `apns-collapse-id`.
- JWT (ES256, `kid` = key id, `iss` = team id, `iat`) is cached and re-minted after 45 minutes, or at once when key id, team id, key path or key file mtime changes, or after an Expired/InvalidProviderToken reply.
- Devices are sent to concurrently (max 8 in flight, 15 s each).
- Pruned only on HTTP 410, or 400/403 with reason `BadDeviceToken` or `DeviceTokenNotForTopic`. Other failures are logged and the device is kept.

Collapse id: `turn-<session_id>`, `approval-<approval_id>`, `approval-batch`, `task-<task_id>`; falls back to `<kind>-<sha256[:40]>` when the id is longer than 64 bytes total or not header-safe.

## Check it

```
curl -s http://127.0.0.1:8800/api/push/apns/status
```

`configured: false` carries a `reason` (config file missing, incomplete config, key file missing).

## Log lines (logger `backend.apns`)

- `APNs configured (key_id=..., bundle=...)` at boot; `APNs not configured: <reason> (native push disabled)` at boot, on status calls and on each send attempt.
- `APNs rejected <token prefix>...: status=<n> reason=<reason>` for non-pruning failures.
- `APNs pruning <token prefix>... (<status> <reason>)` when a device is dropped.
- `APNs delivery to <token prefix>... failed: ...` for transport errors (curl missing, timeout).

Tokens are logged as the first 6 characters only; the JWT is never logged.

## Tests

`python -m pytest backend/tests/test_apns.py` (needs `node` for the loopback HTTP/2 mock server, which has no HTTP/1 fallback; the tests generate a throwaway P-256 key and never touch the real `.p8` or Apple).
