# Changelog

All notable changes to OpenClaw Workspace are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

---

## [Unreleased] — v2: installable on any OpenClaw

This milestone (branch `v2-installable`) makes the workspace a first-class
installable product that any OpenClaw user can run against their own gateway,
not just the original maintainer's setup.

### Test isolation and publish gate (2026-11-28)

- Four test modules no longer override the shared isolation fixture (they scanned
  real directories and wrote to the live session store); a guard test prevents it.
- `bin/approval` derives its inbox URL from this machine's tailnet name.

### Native steering on gateway 2026.11 (2026-11-28)

- Steering is detected as available when the gateway's Claude CLI runtime has its
  own input sink; no dist patch is needed on 2026.11+.

### Pillar A: Agent control loop (real steering, 2026-09)

- Chat: real steering. While Gary is working on a claude-cli chat, Enter injects your message into the running turn (Claude Code style); Alt+Enter or "Queue instead" keeps today's queue. Needs the `claude-cli-steer` gateway patch (deploy/gateway-patches).
- Usage: hover or tap an assistant message for its tokens; the thread's context pill shows session totals; Settings → Usage charts 7 or 30 days from the gateway ledger (dollars only when every entry was priced).
- Changes review: every turn ends with a "Changes · n files · +a −r" card; expand for per-file diffs, a companion Changes tab, and a guarded Revert. Works for edits made by any tool, including shell heredocs. Settings → Changes controls the watched folders.

### Gateway 2026.9.3 compatibility (2026-09-09)

- Model picker: Claude models are back. The gateway update retired `claude-cli` as a model *provider* (those models now report provider `anthropic` with `agentRuntime.id = claude-cli`), and `anthropic` is hidden as the raw per-token API row, so the picker had silently narrowed to OpenAI + Local. The catalog now folds the runtime back into the endpoint name, so existing threads, the preferred-model order and the steer gate keep working unchanged.
- Real steering: restored on the new gateway and verified end to end (`deploy/gateway-patches/claude-cli-steer2.py`). The v1 patch is a no-op on 2026.9.3+ — its anchor is gone because claude-cli became an agent runtime instead of a reply backend, which left the gateway acking steers it then silently dispatched as new runs. Two halves were needed: the workspace must send `queueMode: "steer"` on chat.send (the gateway reads the steer intent from the request, not from `messages.queue.mode`), and the patch must answer "injectable" for a live CLI turn in the reply-run registry. `/api/capabilities` accepts either bundle shape and requires the whole v2 patch before reporting steering available.
- Reply doubling: fixed. On 2026.9.3 the trailing `state:"final"` frame carries every assistant block of the turn joined together, not just the current one, so it fails the `startswith(msg_text)` check; when a tool call landed after the last text block, the relay committed the on-screen text and then appended the whole turn again, rendering and persisting the reply twice. The relay now treats a frame that *ends* with text already on screen as a re-delivery and resets instead of committing (`backend/bridge.py`), covered by a regression test in `backend/tests/test_bridge_relay.py`.
- Reply doubling, the real cause: fixed in the HISTORY mapper, not the live relay. The earlier relay fix above treated the right symptom in the wrong layer — the live SSE stream was already correct, which is why doubling survived it and kept coming back on reload. On 2026.9.3 the gateway closes a claude-cli turn with an EXTRA assistant message carrying every text block of that turn joined together. The gateway's own transcript stores the reply exactly once; `_map_history` was appending that snapshot to the last round, so `/api/history` returned the whole turn a second time and every reload rendered the reply twice, back to back, inside one response. It is now recognised as a re-delivery and dropped (`backend/bridge.py` `_is_turn_snapshot`), on both the tool-using and pure-text paths, matched on whitespace-squashed equality so the gateway's join separator isn't load-bearing. Regression tests in `backend/tests/test_map_history_turn_snapshot.py` are built from a captured real doubled turn.
- Frame tracing: `backend/bridge.py` can record the shape of every gateway chat frame plus the relay's branch decision, off unless `OPENCLAW_WS_FRAME_TRACE` is set or `.data/frame-trace.enabled` exists (checked per call, so it can be armed without a restart). Added because two rounds of reasoning about frame shapes produced a fix that passed its own test and still doubled on screen.
- Steering live-fire (`scripts/livefire-steer.sh`) now measures what it claims: it reconstructs the reply from its SSE deltas (a split `"NUMBER="`/`"42"` used to read as a failure), hands the model an explicitly permitted long-running command, and counts far enough that the turn is still open when the steer lands.

### Pillar B: Thread organization (OPEN shelf + Projects, 2026-09)

- Sidebar: an automatic OPEN shelf (threads you sent to in the last 48 h, running, queued, or active; cap 8) sits above PROJECTS and the date buckets, with live working/unseen pips, ⌥1..9 slot shortcuts, ⌥[ ] cycling, and a × on hover to leave the shelf. Sessions gain `opened` and `parent_id` (schema v2, migrates in place).
- Projects: threads file themselves into projects at title time via the local title model (precision over recall); a one-time backfill seeds the starter list and files the last 90 days by title. Corrections: row kebab → Move to, drag a row onto a project header, `New project…` inline. Header reads `Project › Thread`, forks show `↳ from <parent>`. Settings → Projects lists, renames, archives, deletes, and re-runs the backfill. Mobile drawer mirrors the sections and lands on the active project.
- Routes: `POST /api/session/{id}/close`, `POST /api/session/{id}/unfile`, `/api/projects` CRUD, `POST /api/projects/backfill`. Filing never counts as activity (`updated` untouched).

### Pillar D: Agent config backend (2026-09)

- MCP servers: `GET/POST /api/mcp/servers`, `DELETE /api/mcp/servers/{name}`, `POST /api/mcp/servers/{name}/enabled` now manage the gateway's own `mcp.servers` (openclaw.json) through `config.get` / `config.patch` with a base hash, an on-disk backup before every write, and a hot reload (no gateway restart). The mcporter-based routes, which read a different registry, are gone.
- Skill proposals: `GET /api/skill-proposals` (counts, pending first), `GET /api/skill-proposals/{id}`, `POST .../apply`, `POST .../reject`; apply backs up the current SKILL.md first, only pending proposals can be applied or rejected.
- Agent files: `GET/PUT /api/agent/files/{name}` for AGENTS.md, SOUL.md, TOOLS.md, IDENTITY.md, USER.md, HEARTBEAT.md, BOOTSTRAP.md, MEMORY.md with sha256 optimistic concurrency, a 512 KiB cap, a backup before every write, `GET .../backups` and `POST .../restore`.
- Gateway log tail: `GET /api/logs/tail?cursor&limit&max_bytes` (secret-scrubbed twice).
- Cross-cutting: backups and an audit log under `.data/agent-config` (0700/0600), `GET /api/agent-config/status` and `/audit`, the `agent_config` capability, and the `WORKSPACE_AGENT_CONFIG_WRITES=0` kill switch. No Settings UI yet; `scripts/livefire-agent-config.sh` exercises the routes.

### Pillar C1: @mention notes/documents, doc Q&A v1 (2026-09)

- Chat: type `@` at the start of the draft or right after a space to open a picker over your notes and documents (desktop and mobile composer); Enter, Tab, or a tap inserts `@[Title](note:id)` or `@[Title](doc:id)`. The mentioned note's or document's full text travels with the turn as a citation-tagged context block ("Cite them as [Title] when you use them"); documents get a `[Title › Heading]` anchor appended to every heading line (lines inside fenced code blocks are skipped). A sent mention shows as a chip in the bubble, and history shows your own typed text, not the injected block: the display strip now covers every wrap layer (terminal notes, draft mode, web search, the fork-context preamble), and chat search indexes and snippets the same stripped text, so a mentioned note body never surfaces as a chat result.
- Document Q&A v1: mentioning one or more notes/documents plus a question is the whole mechanism, no new endpoint and no vector index. A semantic v2 (chunked retrieval over notes and documents) is described in the design spec but not planned.
- `GET /api/palette` gained an optional `kinds=` filter (comma-separated subset of `session,note,document,email`; existing behavior unchanged when absent), the mention picker's only new backend surface (it always passes `kinds=note,document`).
- Fixed: mobile quick-capture notes saved with an empty body, the composer posted `body` while the backend only ever read `content`. The client now posts `content` and `backend/notes.py` also accepts `body` as a compatibility alias on `POST /api/notes` for any older caller.
- Fixed: an image sent together with a mention no longer disappears on reload, and a new thread opened with a mention is titled from your question instead of the injected block.
- Caps: 100 KB per mentioned item, 200 KB total per turn (the existing text-attachment caps, reused), 8 distinct mentions per turn.

### Pillar C2: In-document AI actions (2026-09)

- Document dock: Summarize / Rewrite / Continue / Ask buttons (a "✦" kebab on mobile, offering the three edit actions; Ask needs the desktop layout, where the composer and the dock are visible at once) run Gary against the open document over the existing draft-mode co-drafting loop: edits land in the vault file with the usual version snapshot, and the reply is a normal, steerable chat turn. Summarize and Ask are read-only prompts; Rewrite and Continue edit the file. A toolbar action while the current thread is busy, or while the composer holds an unsent draft, toasts instead of running; Rewrite with nothing selected toasts "Select some text in the document first."
- Composer: an "Editing: <title>" pill appears above the send row whenever a Library document is open in the dock, with an × to detach the next send only (it reattaches on the send after that). `active_doc_id`, and a selection hint for Rewrite, travel with any turn sent while attached, not just the toolbar buttons.
- Backend: a new optional `active_doc_selection` FormData field on `/api/chat_stream` (JSON `{from,to,text}`, 8 KB cap) lets `draft_mode.wrap_message` name the exact passage instead of the whole document; oversized or malformed input is silently ignored. No new routes.
- Unsaved edits are saved before any turn that carries the document, so Gary never reads a stale file and your pending autosave can no longer land on top of his edit mid-turn. If that save fails, the message is not sent: you get a toast and your text back.
- Conflict banner: the pending autosave is cancelled while the banner is up, and "Reload disk" writes the reloaded content back, so a document labelled "Saved" always matches what is on disk.
- Deploying this needs `scripts/sync-frontend.sh` for the frontend half and a service restart for the backend half.

### Pillar C3: URL clip (2026-09)

- Clip any public URL into a readable markdown Library document: paste a link into the Library's "Clip URL" prompt, tap the composer's Clip chip when the draft is a bare URL, or hand a URL to the `?action=clip` iOS Shortcut. Re-clipping the same URL updates the existing document in place, with a version snapshot of the previous body, instead of creating a duplicate.
- Safety: a purpose-built SSRF guard, the first in this codebase to fetch an arbitrary user-supplied URL. Only http(s) URLs with a public hostname are fetchable; no localhost, private/link-local/reserved/CGNAT ranges, or `.local`/`.internal`/`.lan`/`.localhost` hosts, checked on the literal host and again on every resolved address and every redirect hop (up to 3), under one wall-clock budget (default 15 s) covering the whole fetch including the body read, with a 5 MB size cap enforced mid-stream and a content-type allow-list (HTML, plain text, markdown, PDF). Compressed responses are refused rather than decompressed, so the size cap always counts real wire bytes.
- Extraction: readable article text via `trafilatura`, with a plain-text fallback when it is not installed; PDF and plain-text/markdown URLs are also supported. Deploying this needs `pip install -r backend/requirements.txt` to pick up `trafilatura`; without it, clip still works, just with the plainer fallback extractor.

### Tenant portability (2026-09)

- Tenant portability: per-tenant names, roots, and project seeds; project discovery with accept/dismiss; shared publish scan in the test suite; scripts/deploy.sh deploys both tenants.

### Phase 1 — Genericization (already merged to main)

- All maintainer-specific identifiers removed from source and committed assets.
- Agent name driven by `WORKSPACE_AGENT_NAME` env / `.data/branding.json`;
  default name changed to `Claw`.
- `scripts/setup.sh` wizard: interactive first-run setup with `--name`, `--yes`,
  `--skip-connect`, email/calendar sub-commands, and `--enable` for integrations.
- `scripts/sync-frontend.sh`: bakes the agent name and workspace overrides into
  `frontend/` from the vendored neutral base (`frontend-vendor/`).
- `frontend-vendor/` committed: the neutral SPA base (replaces the external
  Odysseus checkout dependency).
- `scripts/dev.sh`: one-command local bring-up (venv → deps → frontend → uvicorn).
- Email and Calendar wired as BYO-config optional tabs (IMAP/Gmail, CalDAV/Google).
- Inbox collectors made configurable via `.data/inbox.json` and env overrides.
- `backend/capabilities.py`: `/api/capabilities` endpoint drives UI tab gating.
- `scripts/prepare-public.sh`: produces a clean single-commit `public` branch
  for distribution.
- `CONTRIBUTING.md`, `LICENSE`, README overhauled for general audience.

### Phase 3 — Docker packaging (this branch)

- `Dockerfile` (multi-stage, Python 3.11-slim): installs deps, builds the
  frontend at image-build time with the default name `Claw`.
- `deploy/docker-entrypoint.sh`: re-bakes the frontend at container start if
  `WORKSPACE_AGENT_NAME` differs from the baked name; then execs uvicorn.
- `docker-compose.yml`: one-service compose; port bound to `127.0.0.1:8800` by
  default (not exposed on the LAN); `.data` volume for persistence; env-file
  passthrough; commented same-host `~/.openclaw` volume option.
- `.dockerignore`: excludes `.git`, `.venv`, `.data`, `frontend/` (rebuilt in
  image), `tmp`, `__pycache__`, `*.pyc`, `node_modules`, screenshots.

### Phase 4 slice — Optional auth gate

- `WORKSPACE_AUTH_TOKEN` env var: when unset (the default) the auth gate is a
  complete no-op — existing deploys are byte-for-byte unaffected. When set,
  every non-allowlisted request must present the token via Bearer header,
  `X-Workspace-Token` header, `?token=` query param, or `workspace_auth` cookie.
  Comparisons use `hmac.compare_digest` (constant-time).
- `?token=` auth sets an HttpOnly / SameSite=Lax `workspace_auth` cookie so
  subsequent browser requests work without repeating the query string.
- `/api/health` is always open (container health check allowlist).
- `/api/auth/features` now reports `auth_required: true` when a token is
  configured, so the SPA can reflect it.
- `/api/auth/status` username default changed from a hardcoded name to
  `WORKSPACE_USER` env var (else `"admin"`).
- `backend/config.py`: `auth_token()` and `workspace_user()` accessors added.
- `backend/auth_gate.py`: `AuthGateMiddleware`, a pure-ASGI middleware (not
  `BaseHTTPMiddleware`) so the chat SSE stream is never buffered; it is a complete
  no-op unless `WORKSPACE_AUTH_TOKEN` is set.
- 19 new tests in `backend/tests/test_auth_gate.py` (incl. an SSE-not-buffered guard).
