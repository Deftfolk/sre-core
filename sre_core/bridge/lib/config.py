"""The bridge's configuration: every environment variable and tunable, read once at import.

The only place configuration lives. Modules read it at call time as `cfg.NAME` (never copied into
their own globals), so a test patches it here and every module sees the change. Standard library only.

Product facts (repo, team, channels, routing, schedule, paging prop, label prefix, endpoints, budgets, the
action catalog) come from the product pack ($SRE_PACK_FILE, else <OPS_CONFIG_DIR>/sre-pack/pack.json); the
environment still overrides each one. No pack, or an invalid one, stops the bridge at import.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from ... import pack as sre_pack


def csv(value: str) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


# Mattermost account and object IDs: 26 lowercase alphanumerics.
MM_ID = re.compile(r"^[a-z0-9]{26}$")


def ids(value: str) -> frozenset[str]:
    """A comma-separated list of Mattermost account IDs; anything malformed is dropped."""
    return frozenset(v for v in csv(value) if MM_ID.match(v))


def _flag(name: str, default: str = "") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes")


CONFIG_DIR = Path(os.environ.get("OPS_CONFIG_DIR", "/etc/ops-agent"))        # read-only; kill switch


def _pack_file() -> str:
    """$SRE_PACK_FILE, else the copy the install mounts next to the rendered config."""
    if os.environ.get(sre_pack.ENV):
        return os.environ[sre_pack.ENV]
    f = CONFIG_DIR / "sre-pack" / "pack.json"
    return str(f) if f.is_file() else ""


_PACK_PATH = _pack_file()
PACK = sre_pack.load(_PACK_PATH)        # no pack: PackError "no pack file" (the bridge never starts without one)
PACK_FILE = Path(_PACK_PATH)
_V2 = PACK["schema"] == sre_pack.SCHEMA_V2
_IT = PACK["integrations"] if _V2 else {}
_CARDS = None


def proposals_on() -> bool:
    """HolmesGPT proposes through frontend tools and the actuator signs (pack actions.signer: actuator)."""
    return bool(_V2 and PACK["actions"]["signer"] == "actuator")


PROPOSAL_QUEUE = "proposals"           # under DATA_DIR: requests the actuator takes (--proposals-take)


def cards():
    """The product's actions (pack catalog.json), loaded on first use."""
    global _CARDS
    if _CARDS is None:
        from ..catalog import load
        _CARDS = load(PACK, PACK_FILE.parent)
    return _CARDS

# ── endpoints and paths ───────────────────────────────────────────────────────────
REPO = os.environ.get("SRE_INCIDENT_REPO", PACK["github"]["incident_repo"])
ALERTMANAGER = os.environ.get("ALERTMANAGER_URL", _IT["alertmanager"]["url"] if _V2 else "")
HOLMES_URL = os.environ.get("HOLMES_URL", "http://127.0.0.1:5050")
HOLMES_MODEL = os.environ.get("HOLMES_MODEL", "")       # override; else config.yaml `model:` (make eval)
HOLMES_TIMEOUT = int(os.environ.get("HOLMES_TIMEOUT_SECONDS", "900"))
# Startup race: the bridge container can start before HolmesGPT answers. Before the first run, wait
# up to this long for /healthz (the critical relay keeps running meanwhile); not ready = the runs
# wait for the next tick, no attempt is used up.
HOLMES_READY_WAIT = int(os.environ.get("HOLMES_READY_WAIT_SECONDS", "60"))
DATA_DIR = Path(os.environ.get("OPS_DATA_DIR", "/var/lib/ops-agent"))        # the agent's data volume
HOLMES_CONFIG = Path(os.environ.get("HOLMES_CONFIG_FILE", str(CONFIG_DIR / "holmes" / "config.yaml")))
GITHUB_SECRET_DIR = Path(os.environ.get("GITHUB_SECRET_DIR", "/run/secrets/github"))
# integrations.github.enabled (pack v2): false keeps incident and health issues in the data volume (LocalIssues) and puts
# the investigation itself in chat. v1 packs always use GitHub.
GITHUB_ON = bool((_IT.get("github") or {}).get("enabled", True)) if _V2 else True
METRICS_PORT = int(os.environ.get("OPS_METRICS_PORT", "9110"))     # inside the pod; published per the pack


ALERTMANAGER_BASIC_AUTH_FILE = os.environ.get("ALERTMANAGER_BASIC_AUTH_FILE", "")   # "user:password" (audit #11)
ALERTMANAGER_BEARER_TOKEN_FILE = os.environ.get("ALERTMANAGER_BEARER_TOKEN_FILE", "")  # a service-account token
ALERTMANAGER_ALERTNAME = os.environ.get("ALERTMANAGER_ALERTNAME", "").strip()  # optional: one alertname on a shared Alertmanager


def alertmanager_basic_token() -> str | None:
    """base64("user:password") for Alertmanager's basic auth, read per request from the mounted file
    (a secret: never kept in a global). No file configured = no header (a test stack); a configured
    file that cannot be read raises, so intake fails loudly instead of silently seeing no alerts."""
    if not ALERTMANAGER_BASIC_AUTH_FILE:
        return None
    import base64  # noqa: PLC0415
    cred = open(ALERTMANAGER_BASIC_AUTH_FILE, encoding="utf-8").read().strip()
    if ":" not in cred:
        raise ValueError("ALERTMANAGER_BASIC_AUTH_FILE must hold user:password")
    return base64.b64encode(cred.encode()).decode()


def alertmanager_auth() -> tuple[str | None, str]:
    """(token, scheme) for one Alertmanager read. A bearer file is a cluster that checks a
    service-account token. Otherwise the basic-auth file. Read on each call, never stored."""
    if ALERTMANAGER_BEARER_TOKEN_FILE:
        token = open(ALERTMANAGER_BEARER_TOKEN_FILE, encoding="utf-8").read().strip()
        if not token:
            raise ValueError("ALERTMANAGER_BEARER_TOKEN_FILE is empty")
        return token, "Bearer"
    return alertmanager_basic_token(), "Basic"


def holmes_api_key() -> str:
    """The HolmesGPT server's API key, read when a request is made (a secret: never kept in a global)."""
    return os.environ.get("HOLMES_API_KEY", "")


# State files on the data volume (DATA_DIR). Only history/ and investigations/ are mounted into
# HolmesGPT (read-only); the rest stays private to the bridge.
STATE_FILE = "state.json"
HISTORY_DIR = "history"
CHAT_STATE = "chatops.json"            # next to state.json; its own lock (the slash thread writes it)
ACTIONS_STATE = "actions.json"         # next to state.json; cross-process lock (exec'd CLI + server)

# ── budgets and loop tunables ─────────────────────────────────────────────────────
# Budgets (2026-12-20, founder: the shared 10/day cap blocked chat). Separate, so chat can never
# starve incident investigations. Loop guards, not rationing: one run at a time, the hourly chat
# limit and the kill switch stay.
_BUDGETS = PACK["budgets"] if _V2 else {"daily_cap": 50, "chat_daily_cap": 200}
DAILY_CAP = int(os.environ.get("SRE_DAILY_CAP", _BUDGETS["daily_cap"]))                 # incident + health runs / day
CHAT_DAILY_CAP = int(os.environ.get("SRE_CHAT_DAILY_CAP", _BUDGETS["chat_daily_cap"]))  # chat runs / day
LOOP_SECONDS = int(os.environ.get("OPS_LOOP_SECONDS", "120"))
MAX_RUNS_PER_TICK = int(os.environ.get("OPS_MAX_RUNS_PER_TICK", "2"))         # HolmesGPT runs per tick
MAX_GITHUB_STEPS_PER_TICK = 30                     # still-firing / resolve / reopen steps per tick
INVESTIGATION_ATTEMPTS = 3                         # a failed run is retried, then left to a human
RETRY_MINUTES = 10                                 # × attempt number
REINVESTIGATE_COOLDOWN_HOURS = float(os.environ.get("SRE_REINVESTIGATE_COOLDOWN_HOURS", "6"))
HEALTH_ATTEMPTS = 2                                # runs per health slot (one retry after a failure)
TIMEZONE = PACK["schedule"]["timezone"]                                       # the product's clock (pack)
HEALTH_SLOTS = {k: tuple(v) for k, v in PACK["schedule"]["health_slots"].items()}   # TIMEZONE, weekdays
ALERT_KEEP_DAYS = 30                               # resolved alerts kept in state.json (= records)
RECORD_KEEP_DAYS = 30                              # investigation / conversation records
MAX_COMMENT = 60_000                               # GitHub comment size cap (characters)
SEVERITIES = set(PACK["routing"]["severities"])    # incident severities this bridge investigates
# Alert `team` label: who investigates. Teams another agent owns (pack routing.delegated_teams) are never taken
# here; every other team is investigated by this bridge (the owner comes from the owners map).
HERMES_TEAMS = frozenset(PACK["routing"]["delegated_teams"])     # teams another agent owns (pack)
DELEGATED_TEAMS = HERMES_TEAMS
METRIC_PREFIX = PACK["namespace"].get("metric_prefix", "sre")     # <prefix>_bridge_* metrics, <prefix>_holmes post props
PROP_PREFIX = METRIC_PREFIX
PROPOSAL_PROP = PACK["chat"]["proposal_prop"] if _V2 else "sre_proposal_id"
AGENT_LABEL = (PACK["chat"].get("agent_label") if _V2 else None) or f"{PACK['id']} SRE agent"
SKILL_BY_ALERT = [tuple(r) for r in PACK["routing"].get("skill_by_alert", ())]       # [(alertname regex, skill)]
DEFAULT_SKILL = PACK["routing"].get("default_skill", "container-crashloop")
NEVER = set(PACK["routing"]["never_investigate"])  # never investigated, never paged
DEFAULT_OWNER = PACK["routing"]["default_owner"]   # owner when the owners map names none (the platform repo)
DEFAULT_TEAM = PACK["routing"]["default_team"]     # team label of the platform's own alerts
LABEL_PREFIX = PACK["namespace"]["label_prefix"]   # launchd labels of host jobs
PAGING_ACK_PROP = PACK["paging"]["ack_prop"]       # Mattermost post prop of a critical page
HTTP_HANDLER_TIMEOUT = 10                          # seconds a client may take per request (slowloris)

# ── paging: the product's paging mode ─────
# mac-only: the founder reads Mattermost on the Mac only (no phone push, no dead-man switch); the
#           risk is shown in the daily digest and OffHostPagingNotConfigured stays quiet.
# off-host: ntfy + the dead-man ping are required; OffHostPagingNotConfigured fires while missing.
# Unset or unknown = off-host (the strict reading: a missing decision is not a decision).
PAGING_MODES = ("mac-only", "off-host")
PAGING_MODE = os.environ.get("PAGING_MODE", "").strip().lower()
PAGING_MODE = PAGING_MODE if PAGING_MODE in PAGING_MODES else "off-host"

# ── people (decision D7): Mattermost account IDs resolved at deploy ───────────────
# From the pack's people (usernames resolved to account IDs at install), rendered into this
# container's env. Never usernames (a username can be renamed and taken), never trust-on-first-use.
# Empty or malformed = nobody (fail closed).
OWNER_IDS = ids(os.environ.get("CHATOPS_OWNER_IDS", ""))
OPERATOR_IDS = ids(os.environ.get("CHATOPS_OPERATOR_IDS", ""))
VIEWER_IDS = ids(os.environ.get("CHATOPS_VIEWER_IDS", ""))
ALLOWED_IDS = (OWNER_IDS | OPERATOR_IDS) - VIEWER_IDS      # may ask agents; viewers read only

# ── Mattermost (every chat feature is off unless its variable is set) ─────────────
MM_URL = os.environ.get("MATTERMOST_URL", _IT["chat"]["url"] if _V2 else "").rstrip("/")   # as the bridge reaches it
MM_WEBHOOK = os.environ.get("MATTERMOST_WEBHOOK_URL", "")              # incoming webhook (ops channel)
DIGEST = os.environ.get("CHATOPS_DIGEST", "1") != "0"                  # the weekday decisions-channel digest (off while I2 is on)
MM_SLASH_TOKEN = os.environ.get("MATTERMOST_SLASH_TOKEN", "")          # /holmes slash command token
MM_BOT_TOKEN = os.environ.get("MATTERMOST_BOT_TOKEN", "")              # bot `holmes` (fallback poster)
_CH = PACK["mattermost"]["channels"]
TEAM = os.environ.get("CHATOPS_TEAM") or PACK["mattermost"]["team"]
CRITICAL_CHANNEL = os.environ.get("CHATOPS_CRITICAL_CHANNEL") or _CH["critical"]
DECISIONS_CHANNEL = os.environ.get("CHATOPS_DECISIONS_CHANNEL") or _CH["decisions"]   # approvals + digest
ENGINEERING_CHANNEL = os.environ.get("CHATOPS_ENGINEERING_CHANNEL") or _CH["engineering"]
SLASH_PORT = int(os.environ.get("CHATOPS_SLASH_PORT", _IT["bridge"]["slash_port"] if _V2 else 0))
SLASH_PER_HOUR = int(os.environ.get("CHATOPS_SLASH_PER_HOUR", "30"))

# Conversations: DM @sre, or @sre in CONV_CHANNELS. Channels where every message from an allowed
# person is a question (no @sre needed; 2026-12-20, founder): CONV_FREE. One agent per such
# channel, bots always ignored, so two agents never answer one message.
CONVERSATIONS = _flag("CHATOPS_CONVERSATIONS")
CONV_FREE = frozenset(csv(os.environ.get("CHATOPS_FREE_CHANNELS") or ""))
CONV_CHANNELS = frozenset(csv(os.environ.get("CHATOPS_CHANNELS") or ",".join(_CH["conversations"]))) | CONV_FREE
CONV_DIRECT = _flag("CHATOPS_DIRECT_MESSAGES", "1")
CONV_EPOCH = os.environ.get("CONVERSATION_EPOCH", "").strip()

# ── guarded actions (Step 8, decision D6) ─────────────────────────────────────────
ACTIONS_KEY = os.environ.get("ACTIONS_HMAC_KEY", "").encode()          # proposal integrity only
APPROVER_IDS = ids(os.environ.get("ACTIONS_APPROVER_IDS", ""))          # Mattermost account IDs (D7)
