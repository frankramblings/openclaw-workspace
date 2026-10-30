"""Runtime config for the OpenClaw Workspace bridge.

Secrets (the gateway password) are read from ~/.openclaw/openclaw.json at runtime
so they never live in this repo. Everything is overridable via environment vars.
"""
from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path

from . import fsutil

log = logging.getLogger(__name__)


# --- Numeric env vars: parse defensively, never crash -------------------------
# Most numeric env vars here (and in research.py / inbox/sources/*) are cast
# as plain module-level assignments, i.e. AT IMPORT TIME. A bare
# float(os.environ...) there means a finger-slip like WORKSPACE_STALL_CAP=24o
# kills the whole process with a raw ValueError during `import backend.app`,
# before any startup check can run. These helpers make a bad value degrade to
# the call site's default with a logged warning instead. config_check reuses
# parse_env_number as its single source of truth, so the same bad var is ALSO
# reported as a startup problem string (visible in the boot log) — degrade
# here, report there, one parse implementation.

def parse_env_number(name: str, caster):
    """Parse env var `name` with `caster` (int/float). Returns
    (value, problem): value is the parsed number or None (unset OR invalid);
    problem is a human-readable string only when the var is SET but does not
    parse. Never raises."""
    raw = os.environ.get(name)
    if raw is None:
        return None, None
    try:
        return caster(raw), None
    except (TypeError, ValueError):
        kind = "integer" if caster is int else "number"
        return None, f"env {name}={raw!r} is not a valid {kind}"


def _env_number(name: str, caster, default):
    value, problem = parse_env_number(name, caster)
    if problem is not None:
        log.warning("invalid %s=%r, using default %r",
                    name, os.environ.get(name), default)
    return default if value is None else value


def _env_int(name: str, default: int) -> int:
    return _env_number(name, int, default)


def _env_float(name: str, default: float) -> float:
    return _env_number(name, float, default)


OPENCLAW_HOME = Path(os.environ.get("OPENCLAW_HOME", Path.home() / ".openclaw"))
OPENCLAW_CONFIG = OPENCLAW_HOME / "openclaw.json"

# Repo layout
BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent
FRONTEND_DIR = Path(os.environ.get("WORKSPACE_FRONTEND_DIR", REPO_ROOT / "frontend"))
# (The /next parallel TS/Vite frontend was abandoned + deleted 2026-08-03; see app.py.)

# Optional base path for hosting the app under a subpath (e.g. behind a reverse
# proxy that mounts it at "/marissa"). Empty (default) = served at the origin
# root. The proxy MUST strip this prefix before forwarding (Tailscale funnel
# `--set-path` does), so backend routes stay at root; only the browser-facing
# URLs in the served HTML are rewritten to include the prefix. See _spa_html().
BASE_PATH = os.environ.get("WORKSPACE_BASE_PATH", "").rstrip("/")


@lru_cache(maxsize=1)
def _openclaw_json() -> dict:
    try:
        return json.loads(OPENCLAW_CONFIG.read_text())
    except FileNotFoundError:
        return {}


def gateway_port() -> int:
    fallback = _openclaw_json().get("gateway", {}).get("port", 18789)
    try:
        fallback = int(fallback)
    except (TypeError, ValueError):
        log.warning("invalid gateway.port %r in %s, using default 18789",
                    fallback, OPENCLAW_CONFIG)
        fallback = 18789
    return _env_int("OPENCLAW_GATEWAY_PORT", fallback)


def gateway_ws_url() -> str:
    return (os.environ.get("OPENCLAW_GATEWAY_WS")
            or load_connection().get("gateway_ws")
            or f"ws://127.0.0.1:{gateway_port()}")


def gateway_password() -> str | None:
    env = os.environ.get("OPENCLAW_GATEWAY_PASSWORD")
    if env:
        return env
    return _openclaw_json().get("gateway", {}).get("auth", {}).get("password")


def default_model() -> tuple[str, str]:
    """The primary agent's configured model as (provider, model_id).

    Read from openclaw.json `agents.list[0].model`. That field is either a
    "provider/model" string (e.g. "openai/gpt-5.5") or a dict of the form
    {"primary": "provider/model", "fallbacks": [...]} — newer configs use the
    dict. Either way we resolve to the primary "provider/model" string. This is
    the model a fresh web chat lands on. Falls back to the known codex primary
    if the config can't be read.
    """
    raw = os.environ.get("OPENCLAW_DEFAULT_MODEL")
    if not raw:
        agents = _openclaw_json().get("agents", {})
        lst = agents.get("list") or []
        if lst and isinstance(lst[0], dict) and lst[0].get("model"):
            raw = lst[0]["model"]
        else:
            # Minimal configs (e.g. a fresh single-tenant install) carry no
            # agents.list and set the active model under agents.defaults.model.
            raw = agents.get("defaults", {}).get("model") or "openai/gpt-5.6-sol"
    if isinstance(raw, dict):  # {"primary": "...", "fallbacks": [...]}
        raw = raw.get("primary") or "openai/gpt-5.6-sol"
    provider, _, model = raw.partition("/")
    if not model:  # no provider prefix
        provider, model = "openai", provider
    return provider, model


# Gateway 2026.9.3 retired `claude-cli` as a model PROVIDER (the subscription
# Claude models are now provider "anthropic" on agentRuntime "claude-cli"), but
# the workspace still keys threads and the picker on endpoint_id "claude-cli"
# (see bridge._RUNTIME_PROVIDERS). The gateway only accepts the new prefix:
# sessions.patch rejects `claude-cli/<id>` with 'requires agent harness
# "claude-cli", but no enabled plugin provides it', so the pin silently failed
# and the turn ran on whatever model the session last had (2026-09-28).
_GATEWAY_PROVIDERS = {"claude-cli": "anthropic"}


def gateway_model_ref(provider: str, model: str) -> str:
    """The "provider/model" ref to send the gateway for a workspace
    endpoint_id + model id."""
    return f"{_GATEWAY_PROVIDERS.get(provider, provider)}/{model}"


def _agent_id_from_openclaw() -> str | None:
    """First agent id in the OpenClaw config, across both config shapes.

    Gateway 2026.9.3 replaced `agents.list` (an ARRAY of {id, ...}) with
    `agents.entries` (an OBJECT keyed by agent id). Reading only the old shape
    makes this fall through to the "main" guess -- correct by luck wherever the
    first agent happens to be called main, wrong everywhere else, and enough to
    make doctor report agent_id as guessed."""
    try:
        agents = _openclaw_json()["agents"]
    except (KeyError, TypeError):
        return None
    entries = agents.get("entries") if isinstance(agents, dict) else None
    if isinstance(entries, dict):
        # Insertion order is the gateway's own ordering; first wins, as the
        # list shape did. An entry may carry its own id, else the key IS the id.
        for key, value in entries.items():
            found = (value or {}).get("id") if isinstance(value, dict) else None
            if found or key:
                return found or key
    try:
        return agents["list"][0]["id"]
    except (KeyError, IndexError, TypeError):
        return None


def agent_allowed_models() -> set[str]:
    """The `provider/model` refs our agent is allowed to run, or an empty set
    when the config declares no allowlist (which means "no restriction").

    `models.list` is NOT agent-scoped: it serves the whole gateway catalog, so
    the picker can offer a model this agent will refuse on send. Reading the
    allowlist lets the picker show only what will actually run. Empty on any
    read failure, and callers treat empty as "allow everything" — a config move
    must never blank the picker.
    """
    try:
        agents = _openclaw_json()["agents"]
        entries = agents.get("entries")
        if isinstance(entries, dict):
            entry = entries.get(agent_id()) or {}
        else:  # legacy agents.list — an ARRAY of {id, ...}
            entry = next((a for a in (agents.get("list") or [])
                          if isinstance(a, dict) and a.get("id") == agent_id()), {})
        models = (entry or {}).get("models")
        return set(models) if isinstance(models, dict) else set(models or [])
    except (KeyError, TypeError, AttributeError):
        return set()


def agent_id() -> str:
    """The OpenClaw agent id the workspace talks to. Env > connection.json >
    OpenClaw config (agents.entries, or legacy agents.list) > 'main'. v1
    hardcoded 'main'; other installs differ."""
    env = os.environ.get("OPENCLAW_AGENT_ID")
    if env:
        return env
    conn = load_connection().get("agent_id")
    if conn:
        return conn
    return _agent_id_from_openclaw() or "main"


def session_key() -> str:
    return os.environ.get("OPENCLAW_SESSION_KEY") or f"agent:{agent_id()}:main"


def web_session_key() -> str:
    return os.environ.get("OPENCLAW_WEB_SESSION_KEY") or f"agent:{agent_id()}:web"


def web_session_prefix() -> str:
    return os.environ.get("OPENCLAW_WEB_SESSION_PREFIX") or f"agent:{agent_id()}:web"


def inbox_triage_session_key() -> str:
    return (os.environ.get("OPENCLAW_INBOX_TRIAGE_SESSION_KEY")
            or f"agent:{agent_id()}:inbox-triage")


def inbox_triage_model() -> str:
    """Model for the inbox triage pass. Triage is fast JSON tagging over the
    whole feed — the heavy shared `main` model stalls/throttles on the full
    prompt, so pin a cheap fast model (like auto-titles do). Overridable."""
    return (os.environ.get("OPENCLAW_INBOX_TRIAGE_MODEL")
            or "openai/gpt-5.4-mini")


# Where the workspace persists its own lightweight session METADATA (id↔gateway
# sessionKey, name, model, flags). Message CONTENT is never stored here — it
# lives in the brain and is read back via chat.history. Gitignored.
DATA_DIR = Path(os.environ.get("WORKSPACE_DATA_DIR", REPO_ROOT / ".data"))

# How long to wait on a single chat turn before giving up.
TURN_TIMEOUT_S = _env_float("WORKSPACE_TURN_TIMEOUT_S", 180.0)

# Stall watchdog (workspace chat): run-silence thresholds for the bridge's
# WS relay. Notice → SSE "stall" frames; cap → abort + retry-once.
STALL_NOTICE_S = _env_float("WORKSPACE_STALL_NOTICE", 45.0)
STALL_CAP_S = _env_float("WORKSPACE_STALL_CAP", 240.0)

# Promise self-wake (promise_guard). DEFAULT OFF: a promised ping that only
# sometimes arrives is worse than no ping — the task row is the honest channel
# and does not depend on the agent remembering anything. Set
# WORKSPACE_PROMISE_WAKE=1 to restore the old behavior. DELAY is how long after
# the turn to wake; COOLDOWN bounds how often a single session can self-wake.
PROMISE_WAKE_ENABLED = os.environ.get("WORKSPACE_PROMISE_WAKE", "0") not in ("0", "false", "no", "")
PROMISE_WAKE_DELAY_S = _env_int("WORKSPACE_PROMISE_WAKE_DELAY_S", 90)
PROMISE_WAKE_COOLDOWN_S = _env_int("WORKSPACE_PROMISE_WAKE_COOLDOWN_S", 600)
# Follow-up completions used to drive a real chat turn ("⚙️ Background task · …").
# DEFAULT OFF for the same reason as PROMISE_WAKE: the turn only arrived when the
# promise and its watcher both survived, which is exactly what was failing. The
# task row reports completion now, and task_push sends one notification off the
# observed terminal state. Set WORKSPACE_FOLLOWUP_TURNS=1 to restore.
FOLLOWUP_TURNS_ENABLED = os.environ.get("WORKSPACE_FOLLOWUP_TURNS", "0") not in ("0", "false", "no", "")
# Honest-progress wave 2: the observer. Rows that exist because a process was
# SEEN, not because a producer wrote a file. OFF switches both observers off
# and leaves the terminal exactly as it was.
OBSERVER_ENABLED = os.environ.get("WORKSPACE_OBSERVER", "1") not in ("0", "false", "no", "")
# No row is created for work below this age. Every exec is tracked; few are
# surfaced. Without it a DEBUG trap firing per command would put a row on
# screen for every `ls`.
OBSERVE_THRESHOLD_S = _env_int("WORKSPACE_OBSERVE_THRESHOLD_S", 6)
# A full /proc walk measured 4.5 ms over 256 processes, so 1 Hz costs ~0.45%
# of a core.
OBSERVER_POLL_S = _env_int("WORKSPACE_OBSERVER_POLL_S", 1)
# Observer 3: the systemd unit follower. The two long-running workloads on
# this box -- podcast renders (`bwg` launches each with `systemd-run --user
# --unit=...`) and podcast migrations (`run-show.sh`, fired by a 05:00 timer)
# -- run as transient user units, which no shell ever sees and no descendant
# scan can reach, because their parent is `systemd --user`.
UNIT_FOLLOWER_ENABLED = os.environ.get("WORKSPACE_UNIT_FOLLOWER", "1") not in ("0", "false", "no", "")
# Slower than the /proc walk on purpose: each pass forks systemctl twice
# (one list-units, one batched show), where the descendant scan forks nothing.
UNIT_POLL_S = _env_int("WORKSPACE_UNIT_POLL_S", 5)
# Where bin/unit-exit-marker (ExecStopPost, installed for every transient user
# unit by ~/.config/systemd/user/service.d/10-exit-marker.conf) records how a
# unit ended, keyed by InvocationID. systemd garbage-collects a transient unit
# on exit and takes Result/ExecMainStatus with it, so without these files every
# SUCCESSFUL job reads "interrupted / outcome unknown".
UNIT_EXIT_DIR = Path(os.environ.get("WORKSPACE_UNIT_EXIT_DIR")
                     or os.path.expanduser("~/.local/state/unit-exits"))
# Chat auto-titles run on a cheap model so they never race the user's real
# turn through codex on the big one. NOT openai/* (and NOT gemini/*): those
# stream only the first token then [DONE] through this gateway, so every new
# thread collapsed to a one-word title (e.g. "Lex", "Casino"). anthropic/claude-*
# (claude-cli runtime) is plan-billed and returns full titles. The dated haiku
# id this used to name is not in the gateway allowlist (82 "model not allowed" rejections on
# 2026-08-26); Sonnet 5 is allowed, cheap, and always 1M. Frank's unit
# overrides this with a kamino model via WORKSPACE_TITLE_MODEL.
TITLE_MODEL = os.environ.get("WORKSPACE_TITLE_MODEL",
                             "anthropic/claude-sonnet-5")
# Composer ghost-text suggestions run on a cheap model, same rationale as
# titles. NOT openai/*: those return empty through this gateway.
SUGGEST_MODEL = os.environ.get("WORKSPACE_SUGGEST_MODEL",
                               "anthropic/claude-sonnet-5")

# Auto-file new threads into projects at title time (spec 6.1). Runs only on
# the local title model; off = threads stay unfiled until moved by hand.
PROJECT_CLASSIFY_ENABLED = os.environ.get("WORKSPACE_PROJECT_CLASSIFY", "1").strip().lower() not in ("0", "false", "no", "off")

# Titles + suggestions are stateless one-shot completions: no agent persona,
# no sessions, no tools. Routing them through the gateway forces the FULL
# ~27k-token Gary bootstrap into every request — wasteful on cloud, and on a
# local 7B the prefill blows past the utility-turn timeout. So when the model
# is served by a local OpenAI-compatible provider (LM Studio / mlx_lm on
# kamino), call that endpoint DIRECTLY and skip the agent runtime entirely.
# Any provider in openclaw.json models.providers.* with api "openai-completions"
# and a non-loopback baseUrl qualifies; we match on the "<provider>/" prefix.
def _local_openai_providers() -> dict[str, str]:
    """provider-id -> baseUrl for every openai-completions provider we can
    reach directly (used to bypass the gateway for utility completions)."""
    out: dict[str, str] = {}
    provs = (_openclaw_json().get("models", {}) or {}).get("providers", {}) or {}
    for pid, p in provs.items():
        if not isinstance(p, dict):
            continue
        base = p.get("baseUrl")
        if base and p.get("api") == "openai-completions":
            out[pid] = base
    return out


def direct_completion_base(model_ref: str | None) -> str | None:
    """If `model_ref` (`<provider>/<model_id>`) names a local OpenAI-compatible
    provider, return its baseUrl so the caller can POST /chat/completions
    directly. Otherwise None → route through the gateway as usual."""
    if not model_ref or "/" not in model_ref:
        return None
    provider = model_ref.split("/", 1)[0]
    return _local_openai_providers().get(provider)


def direct_completion_model(model_ref: str) -> str:
    """The bare model id the local endpoint expects (strip the provider prefix)."""
    return model_ref.split("/", 1)[1] if "/" in model_ref else model_ref


# --- Branding (the agent's name + theme accent) ------------------------------
# The agent name is WORKSPACE branding, not OpenClaw config: OpenClaw's
# agents.list[0] has no `name`. One source of truth, in priority order:
#   1. env WORKSPACE_AGENT_NAME
#   2. .data/branding.json  {"agent_name": "..."}   (written by scripts/setup.sh)
#   3. the default below
# .data/ is gitignored, so a user's chosen name never lands in the public repo.
DEFAULT_AGENT_NAME = "Claw"
DEFAULT_ACCENT = "#4fe3d1"  # the maskable-icon / theme cyan the UI ships with
# AGPL-3.0 §13: the UI shows a "Source" link offering this running version's
# source. A fork that modifies the app MUST set WORKSPACE_SOURCE_URL to its own
# repository so network users get the *corresponding* (modified) source.
DEFAULT_SOURCE_URL = "https://github.com/frankramblings/openclaw-workspace"
BRANDING_PATH = DATA_DIR / "branding.json"


def load_branding() -> dict:
    """Read .data/branding.json (best-effort). Never raises. A corrupt file
    is quarantined aside rather than silently treated as absent — see
    fsutil.load_json_guarded."""
    return fsutil.load_json_guarded(BRANDING_PATH, {}, logger=log)


def save_branding(**fields) -> dict:
    """Merge `fields` into branding.json and write it atomically. Returns the
    merged dict. Used by the setup wizard; safe to call repeatedly."""
    current = load_branding()
    current.update({k: v for k, v in fields.items() if v is not None})
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = BRANDING_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, indent=2) + "\n")
    tmp.replace(BRANDING_PATH)
    return current


def agent_name() -> str:
    """The agent's display name (e.g. 'Gary'). Env > branding.json > default."""
    return (
        os.environ.get("WORKSPACE_AGENT_NAME")
        or load_branding().get("agent_name")
        or DEFAULT_AGENT_NAME
    ).strip() or DEFAULT_AGENT_NAME


def accent_color() -> str:
    """Theme accent hex (e.g. '#4fe3d1'). Env > branding.json > default."""
    return (
        os.environ.get("WORKSPACE_ACCENT")
        or load_branding().get("accent")
        or DEFAULT_ACCENT
    )


# The owner's display name, used wherever a prompt or a transcript label
# addresses the person (branch preambles, follow-through nudges). Same
# precedence as the agent name: env > branding.json > default. Never a real
# name in code: the public tree must not know who runs it.
DEFAULT_USER_NAME = "the user"
# Host of the operator's local model box (embeddings on :11434, Whisper on
# :9000). Consumers build their URLs from this unless their own env override
# is set. The default is the maintainer's tailnet host; a fresh tenant with no
# local box fails closed exactly as before (connection refused = feature off).
DEFAULT_LOCAL_HOST = "100.97.60.15"


def user_name() -> str:
    """The owner's display name. Env > branding.json > default."""
    return (
        (os.environ.get("WORKSPACE_USER_NAME") or "").strip()
        or str(load_branding().get("user_name") or "").strip()
        or DEFAULT_USER_NAME
    )


def local_host() -> str:
    """Host (no scheme, no port) of the local model box. Env > branding.json > default."""
    return (
        (os.environ.get("WORKSPACE_LOCAL_HOST") or "").strip()
        or str(load_branding().get("local_host") or "").strip()
        or DEFAULT_LOCAL_HOST
    )


def source_url() -> str:
    """Public URL to the source of THIS running version (AGPL-3.0 §13).
    Forks that modify the app should point this at their own repository.
    Env > branding.json > default."""
    return (
        os.environ.get("WORKSPACE_SOURCE_URL")
        or load_branding().get("source_url")
        or DEFAULT_SOURCE_URL
    ).strip() or DEFAULT_SOURCE_URL


# --- Connection (non-secret gateway address / agent id for remote installs) --
# Allows a user whose OpenClaw runs on another machine to set gateway_ws and
# agent_id without modifying ~/.openclaw/openclaw.json. The password MUST NOT
# be stored here — a copied .data/ must not leak a credential.
CONNECTION_PATH = DATA_DIR / "connection.json"

# Only these NON-SECRET fields may be persisted to connection.json. An allowlist
# (not a password denylist) so a future caller can't accidentally write a token/
# secret to disk. Passwords stay in env / openclaw.json, never here.
CONNECTION_FIELDS = frozenset({"gateway_ws", "agent_id", "integrations"})


def load_connection() -> dict:
    """Read .data/connection.json (non-secret connection info). Never raises.
    A corrupt file is quarantined aside rather than silently treated as
    absent — see fsutil.load_json_guarded."""
    return fsutil.load_json_guarded(CONNECTION_PATH, {}, logger=log)


def save_connection(**fields) -> dict:
    """Merge non-secret connection fields into connection.json, atomically.
    Only CONNECTION_FIELDS are persisted — secrets never land here."""
    current = load_connection()
    current.update({k: v for k, v in fields.items()
                    if v is not None and k in CONNECTION_FIELDS})
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONNECTION_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, indent=2) + "\n")
    tmp.replace(CONNECTION_PATH)
    return current


# --- Optional auth gate -------------------------------------------------------
# WORKSPACE_AUTH_TOKEN gates every non-allowlisted request when set. Unset
# (the default) means zero behavior change — the auth gate is not loaded at all.
# Single source of truth: call auth_token() everywhere (reads env at call time
# so tests can monkeypatch between cases).

def auth_token() -> str | None:
    """Return the configured auth token, or None when unset (auth gate off)."""
    return os.environ.get("WORKSPACE_AUTH_TOKEN") or None


def auth_session_secret() -> bytes | None:
    """HMAC key for validating a browser session cookie minted by an external
    password/passkey login on the SAME origin (e.g. the media-share wall). When
    set, the auth gate also accepts a valid signed session cookie — so a public
    deploy can sit behind a Face-ID/password wall instead of a bare token URL.
    Falls back to SHARE_SECRET so it can share one login with that wall."""
    val = os.environ.get("WORKSPACE_AUTH_SECRET") or os.environ.get("SHARE_SECRET")
    return val.encode() if val else None


def auth_session_cookie() -> str:
    """Name of the shared session cookie to honor (default matches the media
    share so one login covers both)."""
    return os.environ.get("WORKSPACE_AUTH_SESSION_COOKIE") or "share_session"


def auth_session_max_age() -> int:
    return _env_int("SHARE_SESSION_DAYS", 30) * 86400


def auth_login_url() -> str | None:
    """If set, unauthenticated HTML navigations are 302-redirected here (with a
    ?next= back-link) instead of getting a bare 401 — routes browsers to the
    login wall. API/JSON and WebSocket requests still get 401 / handshake-close."""
    return os.environ.get("WORKSPACE_AUTH_LOGIN_URL") or None


def auth_active() -> bool:
    """The gate engages when either a token OR a session secret is configured."""
    return bool(auth_token() or auth_session_secret())


def followup_token() -> str | None:
    """Token bin/followup must present to register/complete promises. Falls
    back to the workspace auth token so a token-gated deploy is closed by
    default; unset both → open (local single-user default)."""
    return os.environ.get("FOLLOWUP_TOKEN") or auth_token()


# --- Workspace user (human, not the agent) ------------------------------------
# Used by /api/auth/status.  Env > "admin" (the default neutral value).
# Set WORKSPACE_USER to your chosen display name (e.g. "alex") if you wish.

def workspace_user() -> str:
    """The human user's display name for /api/auth/status."""
    return os.environ.get("WORKSPACE_USER") or "admin"
