"""The SRE core's product pack loader (README.md): a product's facts — namespaces, GitHub and
Mattermost names, alert routing, schedules, paging, observer scope — read from one JSON file instead of
being hard-coded in the core.

Standard library only (a chat bridge in a container and host jobs both import it). A pack
that does not validate is refused as a whole with every problem listed: the core never runs on a partial or
guessed product definition. The result is read-only.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA = "sre-pack/v1"
SCHEMA_V2 = "sre-pack/v2"
SCHEMAS = (SCHEMA, SCHEMA_V2)
ENV = "SRE_PACK_FILE"

_ID = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
_LABEL_PREFIX = re.compile(r"^[a-z0-9]+(?:\.[a-z0-9-]+)+\.$")
_REPO = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")          # Mattermost channel/team, pod, label value
_PROP = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_STATE_ROOT = re.compile(r"^~/[A-Za-z0-9._-]+$")

TOP = {"_doc", "schema", "id", "namespace", "github", "mattermost", "routing", "schedule", "paging", "observer",
       "integrations"}
_LOOPBACK_URL = re.compile(r"^https?://(?:127\.0\.0\.1|localhost):[0-9]{1,5}$")
_URL = re.compile(r"^https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~/-]*)?$")
_METRIC_PREFIX = re.compile(r"^[a-z][a-z0-9_]{0,20}$")
_REL = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/-]{1,200}$")      # relative, no ..
_USER = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SKILL = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
TOP_V2 = TOP | {"install", "holmes", "budgets", "chat", "people", "eval", "sandbox", "paths", "settings"}
OPTIONAL_V2 = frozenset({"_doc", "sandbox", "settings"})
TARGETS = ("podman", "openshift", "kubernetes")
# The targets that install into a cluster namespace: OpenShift, and the Kubernetes (k3s) cluster in Podman Desktop
CLUSTER_TARGETS = ("openshift", "kubernetes")
_K8S_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_QUANTITY = re.compile(r"^[0-9]+(\.[0-9]+)?(Ki|Mi|Gi|Ti|k|M|G|T)?$")
_CPU = re.compile(r"^[0-9]+(\.[0-9]+)?m?$")
_SECRET_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")       # a file name in the secrets directory

# The bridge's operating values (pack settings): name -> (default, minimum, maximum). The environment variable in
# SETTING_ENV overrides the pack, which overrides the default.
SETTINGS: dict[str, tuple[float, float, float]] = {
    "loop_seconds": (120, 10, 3600),
    "max_runs_per_tick": (4, 1, 50),
    "github_steps_per_tick": (30, 1, 500),
    "investigation_attempts": (3, 1, 10),
    "retry_minutes": (10, 1, 1440),
    "reinvestigate_cooldown_hours": (6, 0, 720),
    "health_attempts": (2, 1, 10),
    "alert_keep_days": (30, 1, 3650),
    "record_keep_days": (30, 1, 3650),
    "holmes_timeout_seconds": (900, 30, 7200),
    "holmes_ready_wait_seconds": (60, 0, 3600),
    "max_write_rounds": (5, 1, 20),
    "conversation_max_turns": (6, 1, 50),
    "conversation_turn_chars": (4000, 200, 100000),
    "conversation_seed_chars": (8000, 200, 200000),
    "conversation_queue": (3, 1, 50),
    "conversations": (1, 0, 1),
    "direct_messages": (1, 0, 1),                  # 1: a direct message to the bot is a question (conversations on)
    "digest": (1, 0, 1),                           # 1: the weekday digest in the decisions channel
    "max_parallel_investigations": (4, 1, 32),     # HolmesGPT runs in flight at once within one loop
    "alert_for_minutes_critical": (2, 1, 120),      # how long a condition holds before a critical alert fires
    "alert_for_minutes_warning": (5, 1, 240),       # ... before a warning fires
    "alert_for_minutes_sustained": (15, 1, 1440),   # ... for slow conditions (a pod Pending, a volume filling)                    # 1: answer DMs and @-mentions; 0: alerts and write approvals only
}
SETTING_ENV = {"loop_seconds": "OPS_LOOP_SECONDS", "max_runs_per_tick": "OPS_MAX_RUNS_PER_TICK",
               "reinvestigate_cooldown_hours": "SRE_REINVESTIGATE_COOLDOWN_HOURS",
               "holmes_timeout_seconds": "HOLMES_TIMEOUT_SECONDS", "holmes_ready_wait_seconds": "HOLMES_READY_WAIT_SECONDS"}


def setting(pack: Any, name: str) -> float:
    """One operating value: its environment variable, else the pack's settings, else the default."""
    default, low, high = SETTINGS[name]
    env = SETTING_ENV.get(name)
    if env and os.environ.get(env, "").strip():
        return type(default)(float(os.environ[env]))
    sec = pack.get("settings") if isinstance(pack, Mapping) else None
    if isinstance(sec, Mapping) and name in sec:
        return type(default)(sec[name])
    return default


# mac-only: people read chat on one machine (no phone push, no dead-man switch); off-host: ntfy and the dead-man ping
PAGING_MODES = ("mac-only", "off-host")

# One Alertmanager matcher (its API's `filter` parameter): label, operator, a double-quoted value.
ALERT_MATCHER = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}(=|!=|=~|!~)"[^"\\\n]{0,500}"$')


class PackError(ValueError):
    """The pack is invalid; str() lists every problem."""


def _freeze(v: Any) -> Any:
    if isinstance(v, dict):
        return MappingProxyType({k: _freeze(x) for k, x in v.items()})
    if isinstance(v, list):
        return tuple(_freeze(x) for x in v)
    return v


def _platform(problems: list[str], value: Any) -> None:
    """The OpenShell platform the observer may read: sandbox namespaces, sandbox names, and the
    deployments that must be ready (the gateway and the sandbox controller)."""
    if not isinstance(value, dict):
        problems.append("observer.platform: {namespaces, sandboxes, deployments}")
        return
    extra = set(value) - {"namespaces", "sandboxes", "deployments"}
    if extra:
        problems.append(f"observer.platform: unknown {', '.join(sorted(extra))}")
    _names(problems, "observer.platform.namespaces", value.get("namespaces"))
    _names(problems, "observer.platform.sandboxes", value.get("sandboxes"))
    deps = value.get("deployments")
    if not isinstance(deps, list) or not deps:
        problems.append("observer.platform.deployments: a list of {namespace, name, role}")
        return
    for i, dep in enumerate(deps):
        if not isinstance(dep, dict) or set(dep) != {"namespace", "name", "role"} or not all(
                isinstance(dep.get(k), str) and _NAME.match(dep[k]) for k in ("namespace", "name", "role")):
            problems.append(f"observer.platform.deployments[{i}]: namespace, name and role")


def _names(problems: list[str], where: str, value: Any, min_len: int = 1) -> None:
    if not isinstance(value, list) or len(value) < min_len or not all(isinstance(x, str) and _NAME.match(x) for x in value):
        problems.append(f"{where}: a list of at least {min_len} names ([a-z0-9][a-z0-9_.-]*)")
    elif len(set(value)) != len(value):
        problems.append(f"{where}: duplicates")


def _keys(problems: list[str], where: str, value: Any, required: set[str], optional: frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        problems.append(f"{where}: an object")
        return {}
    missing, extra = required - set(value), set(value) - required - optional
    if missing:
        problems.append(f"{where}: missing {', '.join(sorted(missing))}")
    if extra:
        problems.append(f"{where}: unknown {', '.join(sorted(extra))}")
    return value


def validate(data: Any) -> list[str]:
    """Every problem with a pack document; [] = valid."""
    p: list[str] = []
    v2 = isinstance(data, dict) and data.get("schema") == SCHEMA_V2
    if v2:
        d = _keys(p, "pack", data, TOP_V2 - OPTIONAL_V2, OPTIONAL_V2)
    else:
        d = _keys(p, "pack", data, TOP - {"_doc"}, frozenset({"_doc"}))
    if d.get("schema") not in SCHEMAS:
        p.append(f"schema: must be one of {', '.join(SCHEMAS)}")
    if not isinstance(d.get("id"), str) or not _ID.match(d["id"]):
        p.append("id: lowercase letters, digits and dashes")

    ns = _keys(p, "namespace", d.get("namespace"), {"label_prefix", "state_root"} | ({"metric_prefix"} if v2 else set()))
    if v2 and ns and not (isinstance(ns.get("metric_prefix"), str) and _METRIC_PREFIX.match(ns["metric_prefix"])):
        p.append("namespace.metric_prefix: lowercase letters, digits, underscores (the <prefix>_ of every metric)")
    if ns and not (isinstance(ns.get("label_prefix"), str) and _LABEL_PREFIX.match(ns["label_prefix"])):
        p.append("namespace.label_prefix: a reverse-DNS prefix ending in a dot (com.example.)")
    if ns and not (isinstance(ns.get("state_root"), str) and _STATE_ROOT.match(ns["state_root"])):
        p.append("namespace.state_root: ~/<one directory>")

    gh = _keys(p, "github", d.get("github"), {"incident_repo", "incident_app"})
    if gh and not (isinstance(gh.get("incident_repo"), str) and _REPO.match(gh["incident_repo"])):
        p.append("github.incident_repo: owner/name")
    if gh and not (isinstance(gh.get("incident_app"), str) and _NAME.match(gh["incident_app"])):
        p.append("github.incident_app: an App slug")

    mm = _keys(p, "mattermost", d.get("mattermost"), {"team", "channels"})
    if mm and not (isinstance(mm.get("team"), str) and _NAME.match(mm["team"])):
        p.append("mattermost.team: a team name")
    ch = _keys(p, "mattermost.channels", mm.get("channels"), {"critical", "decisions", "engineering", "conversations"},
               frozenset({"free", "non_critical"})) if mm else {}
    for k in ("critical", "decisions", "engineering") + (("non_critical",) if "non_critical" in ch else ()):
        if ch and not (isinstance(ch.get(k), str) and _NAME.match(ch[k])):
            p.append(f"mattermost.channels.{k}: a channel name")
    if ch:
        _names(p, "mattermost.channels.conversations", ch.get("conversations"), 0)
        if "free" in ch:        # answered without a mention: every message from an allowed person is a question
            _names(p, "mattermost.channels.free", ch.get("free"), 0)

    rt = _keys(p, "routing", d.get("routing"), {"severities", "delegated_teams", "never_investigate",
                                                "default_owner", "default_team"},
               frozenset({"skill_by_alert", "default_skill", "owners_file", "alert_selector"}) if v2 else frozenset())
    if rt:
        if not isinstance(rt.get("severities"), list) or not rt["severities"] or \
                not set(rt["severities"]) <= {"critical", "warning", "info"}:
            p.append("routing.severities: a non-empty subset of critical, warning, info")
        _names(p, "routing.delegated_teams", rt.get("delegated_teams"), 0)
        if not isinstance(rt.get("never_investigate"), list) or \
                not all(isinstance(x, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,80}", x) for x in rt["never_investigate"]):
            p.append("routing.never_investigate: alert names")
        for k in ("default_owner", "default_team"):
            if not (isinstance(rt.get(k), str) and _NAME.match(rt[k])):
                p.append(f"routing.{k}: a name")
        sel = rt.get("alert_selector", [])
        if not (isinstance(sel, list) and all(isinstance(m, str) and ALERT_MATCHER.match(m) for m in sel)):
            p.append('routing.alert_selector: Alertmanager matchers, each like namespace=~"a|b" or component="x" '
                     "(Alertmanager's own filter; an alert must match all of them)")

    sc = _keys(p, "schedule", d.get("schedule"), {"timezone", "health_slots"})
    if sc:
        try:
            ZoneInfo(str(sc.get("timezone")))
        except (ZoneInfoNotFoundError, ValueError):
            p.append("schedule.timezone: an IANA time zone")
        slots = sc.get("health_slots")
        if not isinstance(slots, dict) or not all(
                isinstance(k, str) and _NAME.match(k) and isinstance(v, list) and len(v) == 2
                and all(isinstance(x, int) and not isinstance(x, bool) for x in v) and 0 <= v[0] <= 23 and 0 <= v[1] <= 59
                for k, v in slots.items()):
            p.append("schedule.health_slots: {name: [hour 0-23, minute 0-59]}")

    pg = _keys(p, "paging", d.get("paging"), {"ack_prop"}, frozenset({"mode"}))
    if pg and not (isinstance(pg.get("ack_prop"), str) and _PROP.match(pg["ack_prop"])):
        p.append("paging.ack_prop: a Mattermost post prop name")
    if pg and "mode" in pg and pg["mode"] not in PAGING_MODES:
        p.append(f"paging.mode: one of {', '.join(PAGING_MODES)}")

    ob = _keys(p, "observer", d.get("observer"), {"pods"},
               frozenset({"redact", "deploy_history", "test_report", "textfile_dir", "namespaces", "platform", "plugins",
                          "config_maps", "env"})
               if v2 else frozenset())
    if ob:
        _names(p, "observer.pods", ob.get("pods"))
        if v2 and "namespaces" in ob:
            _names(p, "observer.namespaces", ob.get("namespaces"))
        if v2 and "platform" in ob:
            _platform(p, ob.get("platform"))
        if v2 and "plugins" in ob:
            _rel(p, "observer.plugins", ob["plugins"])

    if not v2:
        it = _keys(p, "integrations", d.get("integrations"), {"prometheus"})
        if it and not (isinstance(it.get("prometheus"), str) and _LOOPBACK_URL.match(it["prometheus"])):
            p.append("integrations.prometheus: the host's loopback URL (http://127.0.0.1:<port>)")
        return p
    _validate_v2(p, d, rt, ob)
    return p


def _port(p: list[str], where: str, v: Any) -> None:
    if not (isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 65535):
        p.append(f"{where}: a port 1-65535")


def _rel(p: list[str], where: str, v: Any) -> None:
    if not (isinstance(v, str) and _REL.match(v)):
        p.append(f"{where}: a path relative to the pack directory (no /, no ..)")


# HolmesGPT runs as upstream ships it: every toolset, MCP server and setting is upstream's own config (holmes.config,
# passed through as it is). The core does not choose tools. It supplies credentials (OpenShell placeholders) and the
# sandbox's network policy (sandbox.egress, read methods only), and it refuses the few things invariant 1 forbids.
DENIED_TOOLSETS = {"bash": "runs arbitrary commands (invariant 1: the agent never executes; its allow-list matches "
                           "prefixes, so it is not a read-only boundary)"}
CORE_OWNED_KEYS = frozenset({"model", "custom_toolsets", "custom_skill_paths"})   # rendered by the core from the pack
SECRET_KEYS = frozenset({"api_key", "app_key", "password", "bearer_token", "client_key", "username", "additional_headers",
                         "headers", "token", "client_secret", "secret", "api_token", "authorization"})
TOOLSET_ENV = re.compile(r"^\{\{ env\.(SRE_TOOLSET_[A-Z0-9_]{1,40}) \}\}$")
TOOLSET_REF = re.compile(r"\{\{ env\.(SRE_TOOLSET_[A-Z0-9_]{1,40}) \}\}")       # inside a value: "Bearer {{ env.X }}"
SECRET_REF = re.compile(r"\{\{ env\.(SRE_SECRET_[A-Z0-9_]{1,40}) \}\}")        # a real value from holmes.secret_env
CRED_REF = re.compile(r"\{\{ env\.(SRE_(?:TOOLSET|SECRET)_[A-Z0-9_]{1,40}) \}\}")
_SECRET_ENV = re.compile(r"^SRE_SECRET_[A-Z0-9_]{1,40}$")
_CIDR = re.compile(r"^(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)/(?:3[0-2]|[12]?\d)$")
_AUTH_PREFIX = re.compile(r"^(?:(?:Bearer|Basic|Token|ApiKey) )?$")
EGRESS_METHODS = frozenset({"GET", "HEAD", "POST"})        # POST only for reads that need it: search, PromQL, MCP
AUTH_STYLES = frozenset({"bearer", "header"})
DEFAULT_EGRESS_BINARIES = ("/usr/local/bin/python3*", "/venv/bin/python*")
_EGRESS_PATH = re.compile(r"^/[A-Za-z0-9._~/*:@%+=-]{0,200}$")      # placed in the policy YAML: one plain path
_EGRESS_BINARY = re.compile(r"^/[A-Za-z0-9._/*+-]{1,200}$")


# Convenience defaults, not a gate: how some upstream toolsets reach their backend from the OpenShell sandbox, so a pack
# need not spell out sandbox.egress for them. Where each credential goes (the supervisor swaps the placeholder in that header only, on these endpoints only), the read
# paths beyond GET (their search APIs are POSTs) and a default host when the toolset has one. New Relic's NerdGraph
# is GraphQL, which can mutate: queries only (OpenShell's graphql protocol with the read-only preset).
KNOWN_SOURCES: dict[str, dict[str, Any]] = {
    "grafana/loki": {"creds": {"api_key": ("bearer", "authorization")}},
    "grafana/tempo": {"creds": {"api_key": ("bearer", "authorization")}},
    "grafana/dashboards": {"creds": {"api_key": ("bearer", "authorization")}},
    "victorialogs": {"creds": {"bearer_token": ("bearer", "authorization")}, "post": ["/select/logsql/**"]},
    "elasticsearch/data": {"creds": {"api_key": ("header", "authorization")}, "post": ["/_search", "/**/_search", "/**/_count"]},
    "elasticsearch/cluster": {"creds": {"api_key": ("header", "authorization")}},
    "datadog/logs": {"creds": {"api_key": ("header", "dd-api-key"), "app_key": ("header", "dd-application-key")},
                     "post": ["/api/v2/logs/events/search"], "default": "https://api.datadoghq.com"},
    "datadog/metrics": {"creds": {"api_key": ("header", "dd-api-key"), "app_key": ("header", "dd-application-key")},
                        "default": "https://api.datadoghq.com"},
    "datadog/traces": {"creds": {"api_key": ("header", "dd-api-key"), "app_key": ("header", "dd-application-key")},
                       "post": ["/api/v2/spans/events/search", "/api/v2/spans/analytics/aggregate"],
                       "default": "https://api.datadoghq.com"},
    "newrelic": {"creds": {"api_key": ("header", "api-key")}, "graphql": "/graphql"},
}


SRE_WORKSPACE = "sre"          # the OpenShell workspace the SRE agent's sandbox, providers and profiles live in


def openshell_ca(pack: Any, state_root: Path | None = None) -> Path | None:
    """The product gateway's CA (mode bundled: the bundle the core installs; external: the pack's ca_file)."""
    osh = (pack.get("integrations") or {}).get("openshell") or {}
    root = state_root or Path(pack["namespace"]["state_root"]).expanduser()
    if osh.get("mode") == "bundled":
        return root / "sre" / "openshell" / "tls" / "ca.crt"
    return root / osh["ca_file"] if osh.get("ca_file") else None


def openshell_cli(pack: Any, state_root: Path | None = None) -> Path | None:
    """The product's OpenShell CLI wrapper: the one the core installs (mode bundled: <state_root>/sre/openshell/os),
    else the pack's integrations.openshell.cli (relative to the state root), else None."""
    osh = (pack.get("integrations") or {}).get("openshell") or {}
    root = state_root or Path(pack["namespace"]["state_root"]).expanduser()
    if osh.get("mode") == "bundled":
        return root / "sre" / "openshell" / "os"
    return root / osh["cli"] if osh.get("cli") else None


def holmes_toolsets(holmes: Any) -> dict[str, Any]:
    """The pack's upstream toolset config (holmes.config.toolsets) as plain dicts, also from a loaded (frozen) pack."""
    holmes = holmes if isinstance(holmes, Mapping) else {}
    cfg = holmes.get("config") if isinstance(holmes.get("config"), Mapping) else {}
    ts = cfg.get("toolsets") if isinstance(cfg.get("toolsets"), Mapping) else {}
    return {k: plain(v) for k, v in ts.items()}


def plain(v: Any) -> Any:
    """Plain JSON values from a frozen pack value."""
    if isinstance(v, Mapping):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    return v


def toolset_env(data: Any) -> list[str]:
    """The environment variables holding the credentials HolmesGPT's data sources use (sorted, unique): every
    `{{ env.SRE_TOOLSET_<NAME> }}` in holmes.config, and each sandbox.egress credential. Each is a 0600 file of that
    name in the secrets directory; the sandbox holds only a placeholder."""
    out: set[str] = set()

    def walk(v: Any) -> None:
        if isinstance(v, str):
            out.update(TOOLSET_REF.findall(v))
        elif isinstance(v, Mapping):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)
    data = data if isinstance(data, Mapping) else {}
    holmes = data.get("holmes") if isinstance(data.get("holmes"), Mapping) else {}
    walk(holmes.get("config"))
    sandbox = data.get("sandbox") if isinstance(data.get("sandbox"), Mapping) else {}
    for e in sandbox.get("egress") or ():
        cred = e.get("credential") if isinstance(e, Mapping) else None
        if isinstance(cred, Mapping) and isinstance(cred.get("env"), str) \
                and re.fullmatch(r"SRE_TOOLSET_[A-Z0-9_]{1,40}", cred["env"]):
            out.add(cred["env"])
    rm = (data.get("integrations") or {}).get("remediation") if isinstance(data.get("integrations"), Mapping) else None
    if isinstance(rm, Mapping) and rm.get("enabled") is True:
        out.add(REMEDIATION_TOKEN_ENV)
    return sorted(out)


def _enabled(spec: Any) -> bool:
    return isinstance(spec, Mapping) and spec.get("enabled") is not False


def source_endpoints(data: Any) -> list[dict[str, Any]]:
    """Where the sandboxed HolmesGPT connects for its data sources: [{name, host, port, rules, graphql, creds:
    [(env var, auth_style, header)], binaries}] from the enabled toolsets the core knows how to reach (KNOWN_SOURCES)
    and from sandbox.egress. Hosts that cannot be known are left out (validate() names them)."""
    out: list[dict[str, Any]] = []
    for name, spec in sorted(holmes_toolsets(data.get("holmes")).items()):
        how = KNOWN_SOURCES.get(name)
        if not how or not _enabled(spec):
            continue
        cfg = spec.get("config") if isinstance(spec.get("config"), Mapping) else {}
        if name == "newrelic":
            url = urlparse("https://api.eu.newrelic.com" if cfg.get("is_eu_datacenter") else "https://api.newrelic.com")
        else:
            url = urlparse(str(cfg.get("api_url") or how.get("default") or ""))
        if not url.hostname:
            continue
        creds = []
        for key, (style, header) in how["creds"].items():
            m = TOOLSET_ENV.match(str(cfg.get(key) or ""))
            if m:
                creds.append((m.group(1), style, header))
        out.append({"name": name, "host": url.hostname, "port": url.port or (443 if url.scheme == "https" else 80),
                    "rules": [("GET", "/**")] + [("POST", x) for x in how.get("post", [])],
                    "graphql": how.get("graphql"), "creds": creds, "binaries": list(DEFAULT_EGRESS_BINARIES)})
    try:
        rem = remediation(data) if on_cluster(data) else None
    except (KeyError, TypeError):
        rem = None
    if rem:                                         # upstream's remediation server: the core wires it
        out.append({"name": "remediation", "host": rem["host"], "port": rem["port"],
                    "rules": [("POST", "/mcp"), ("GET", "/mcp")], "graphql": None,
                    "creds": [(rem["token_env"], "bearer", "authorization")], "binaries": list(DEFAULT_EGRESS_BINARIES)})
    otel = ((data.get("holmes") or {}).get("otel") or {}) if isinstance(data.get("holmes"), Mapping) else {}
    if otel.get("endpoint"):
        u = urlparse(str(otel["endpoint"]))
        if u.hostname:
            path = "/**"
            out.append({"name": "otel", "host": u.hostname, "port": u.port or (443 if u.scheme == "https" else 80),
                        "rules": [("POST", path)], "graphql": None, "creds": [],
                        "binaries": list(DEFAULT_EGRESS_BINARIES), "protocol": "tcp" if otel.get("protocol", "grpc") == "grpc" else "rest"})
    sandbox = data.get("sandbox") if isinstance(data.get("sandbox"), Mapping) else {}
    for i, e in enumerate(sandbox.get("egress") or ()):
        cred = e.get("credential")
        out.append({"name": f"egress-{i}", "host": e["host"], "port": int(e["port"]),
                    "tls": e.get("tls"), "allowed_ips": list(e.get("allowed_ips") or ()),
                    "rules": [(r["method"], r["path"]) for r in e.get("rules") or ({"method": "GET", "path": "/**"},)],
                    "graphql": e.get("path") if e.get("protocol") == "graphql" else None,
                    "creds": [(cred["env"], cred["auth_style"], cred["header_name"])] if cred else [],
                    "binaries": list(e.get("binaries") or DEFAULT_EGRESS_BINARIES)})
    return out


def _placed(p: list[str], d: dict) -> None:
    """Every credential reference has a place: a known toolset's header on its host, or a sandbox.egress credential.
    A reference with no place would leave HolmesGPT a placeholder the supervisor never swaps."""
    try:
        eps = source_endpoints(d)
    except (KeyError, TypeError, ValueError):
        return                                      # the shape problems are reported elsewhere
    placed = {c[0] for e in eps for c in e["creds"]}
    for name, spec in sorted(holmes_toolsets(d.get("holmes")).items()):
        if name in KNOWN_SOURCES and _enabled(spec) and not any(e["name"] == name for e in eps):
            p.append(f"holmes.config.toolsets.{name}.config.api_url: an http(s) URL (the sandbox's egress rule is its "
                     "host and port)")
    for env in toolset_env(d):
        if env not in placed:
            p.append(f"{env}: nowhere to place it: add a sandbox.egress entry with credential {{env: {env}, auth_style, "
                     "header_name}} for the host that reads it")


def _credential_value(v: str) -> bool:
    """The whole value is one credential reference, optionally after an auth scheme ("Bearer {{ env.X }}")."""
    m = CRED_REF.search(v)
    return bool(m and m.end() == len(v) and _AUTH_PREFIX.match(v[:m.start()]) and len(CRED_REF.findall(v)) == 1)


def _credentials_only_by_reference(p: list[str], where: str, v: Any, key: str = "") -> None:
    """A credential is never in the pack: a secret-named key holds `{{ env.SRE_TOOLSET_<NAME> }}`, and no other value
    may reference the environment."""
    if isinstance(v, dict):
        for k, x in v.items():
            _credentials_only_by_reference(p, f"{where}.{k}", x, str(k).lower())
    elif isinstance(v, (list, tuple)):
        for i, x in enumerate(v):
            _credentials_only_by_reference(p, f"{where}[{i}]", x, key)
    elif isinstance(v, str):
        ref = _credential_value(v)
        if "{{" in v and not ref:
            p.append(f"{where}: only \"{{{{ env.SRE_TOOLSET_<NAME> }}}}\" (a placeholder) or \"{{{{ env.SRE_SECRET_<NAME> }}}}\" "
                     "(a real value from holmes.secret_env), alone or after an auth scheme, may reference the environment")
        elif key in SECRET_KEYS and not ref:
            p.append(f"{where}: a credential, so \"{{{{ env.SRE_TOOLSET_<NAME> }}}}\" (its value is a 0600 file of that "
                     "name in the secrets directory, never the pack)")


def _holmes_config(p: list[str], hm: dict) -> None:
    """holmes.config is upstream HolmesGPT config, passed through. The core refuses only what it owns, what invariant 1
    forbids, and credentials written into the pack."""
    cfg = hm.get("config", {})
    if not isinstance(cfg, dict):
        p.append("holmes.config: an object (upstream HolmesGPT config: toolsets, mcp_servers, max_steps, ...)")
        return
    for k in sorted(CORE_OWNED_KEYS & set(cfg)):
        p.append(f"holmes.config.{k}: set by the core from the pack (holmes.model, holmes.toolsets, paths.skills)")
    for k in ("toolsets", "mcp_servers"):
        if k in cfg and not (isinstance(cfg[k], dict) and all(isinstance(x, dict) for x in cfg[k].values())):
            p.append(f"holmes.config.{k}: an object {{name: {{...}}}}")
    for name, why in DENIED_TOOLSETS.items():
        spec = holmes_toolsets(hm).get(name)
        if isinstance(spec, dict) and spec.get("enabled") is not False:
            p.append(f"holmes.config.toolsets.{name}: cannot be enabled: it {why}")
    _credentials_only_by_reference(p, "holmes.config", cfg)


def _egress(p: list[str], eps: Any) -> None:
    """sandbox.egress: where the sandboxed HolmesGPT may connect, with read methods only, from which executables, and the
    credential the supervisor adds there (the agent holds a placeholder)."""
    if not isinstance(eps, list):
        p.append("sandbox.egress: a list of {host, port, rules?, binaries?, protocol?, credential?}")
        return
    for i, e in enumerate(eps):
        where = f"sandbox.egress[{i}]"
        if not isinstance(e, dict):
            p.append(f"{where}: an object")
            continue
        extra = set(e) - {"host", "port", "rules", "binaries", "protocol", "path", "credential", "tls", "allowed_ips"}
        if extra:
            p.append(f"{where}: unknown {', '.join(sorted(extra))}")
        if not (isinstance(e.get("host"), str) and re.fullmatch(r"[A-Za-z0-9.*-]{1,253}", e["host"])):
            p.append(f"{where}.host: a host name or IP")
        _port(p, f"{where}.port", e.get("port"))
        proto = e.get("protocol", "rest")
        if proto not in ("rest", "graphql"):
            p.append(f"{where}.protocol: rest or graphql (graphql is read-only: queries, never mutations)")
        if proto == "graphql" and not (isinstance(e.get("path"), str) and _EGRESS_PATH.match(e["path"])):
            p.append(f"{where}.path: the GraphQL endpoint's path")
        if "tls" in e and e["tls"] != "passthrough":
            p.append(f"{where}.tls: passthrough (a raw tunnel for an HTTPS host whose certificate the supervisor cannot "
                     "verify, such as a private CA; omit it for inspected read rules)")
        if e.get("tls") == "passthrough" and ({"credential", "rules", "protocol", "path"} & set(e)):
            p.append(f"{where}: tls passthrough is a raw tunnel: no credential (the client sends a real one from "
                     "holmes.secret_env), no rules, no protocol")
        if "allowed_ips" in e and not (isinstance(e["allowed_ips"], list) and e["allowed_ips"] and all(
                isinstance(x, str) and _CIDR.match(x) for x in e["allowed_ips"])):
            p.append(f"{where}.allowed_ips: IPv4 CIDRs the host may resolve to (a private destination)")
        rules = e.get("rules", [{"method": "GET", "path": "/**"}])
        if not (isinstance(rules, list) and rules and all(
                isinstance(r, dict) and set(r) == {"method", "path"} and r["method"] in EGRESS_METHODS
                and isinstance(r["path"], str) and _EGRESS_PATH.match(r["path"]) for r in rules)):
            p.append(f"{where}.rules: [{{method: GET|HEAD|POST, path: /...}}] (reads only; POST for search, PromQL "
                     "and MCP calls)")
        bins = e.get("binaries", list(DEFAULT_EGRESS_BINARIES))
        if not (isinstance(bins, list) and bins and all(isinstance(b, str) and _EGRESS_BINARY.match(b) for b in bins)):
            p.append(f"{where}.binaries: absolute executable paths (globs allowed in one component)")
        cred = e.get("credential")
        if cred is not None and not (isinstance(cred, dict) and set(cred) == {"env", "auth_style", "header_name"}
                                     and isinstance(cred["env"], str)
                                     and re.fullmatch(r"SRE_TOOLSET_[A-Z0-9_]{1,40}", cred["env"])
                                     and cred["auth_style"] in AUTH_STYLES
                                     and isinstance(cred["header_name"], str)
                                     and re.fullmatch(r"[A-Za-z0-9-]{1,64}", cred["header_name"])):
            p.append(f"{where}.credential: {{env: SRE_TOOLSET_<NAME>, auth_style: bearer|header, header_name}}")


def _resources(p: list[str], where: str, v: Any, parts: set[str]) -> None:
    """{part: {cpu, memory}} requests (limits are the same values)."""
    res = _keys(p, where, v, set(), frozenset(parts))
    for part, spec in (res or {}).items():
        r = _keys(p, f"{where}.{part}", spec, set(), frozenset({"cpu", "memory"}))
        for k, rx in (("cpu", _CPU), ("memory", _QUANTITY)):
            if r and k in r and not (isinstance(r[k], str) and rx.match(r[k])):
                p.append(f"{where}.{part}.{k}: a Kubernetes quantity")


def _openshell_cluster(p: list[str], v: Any, target: str = "openshift") -> None:
    """The cluster's own OpenShell gateway (install.target openshift or kubernetes): where the CLI reaches it, how the
    install logs in, and the gateway's Service the bridge reaches HolmesGPT through. On openshift the install logs in
    as an OIDC client (client credentials; the secret is a file in the secrets directory). On kubernetes it logs in
    either way: oidc, or mtls with the client certificate OpenShell's chart writes into a Secret of the gateway's
    namespace (openshell-client-tls unless mtls.secret names another)."""
    required = {"mode", "endpoint", "gateway", "service", "ca_file"} | ({"oidc"} if target == "openshift" else set())
    osh = _keys(p, "integrations.openshell", v, required,
                frozenset({"workspace", "insecure", "supervisor_labels", "cli_version", "ca_secret", "monitor"}
                          | ({"oidc", "mtls"} if target == "kubernetes" else set())))
    if not osh:
        return
    if target == "kubernetes" and ("oidc" in osh) == ("mtls" in osh):
        p.append("integrations.openshell: oidc or mtls on kubernetes (how the install logs in to the gateway), not both")
    if "mtls" in osh:
        mt = _keys(p, "integrations.openshell.mtls", osh["mtls"], set(), frozenset({"secret"}))
        if mt and "secret" in mt and not (isinstance(mt["secret"], str) and _K8S_NAME.match(mt["secret"])):
            p.append("integrations.openshell.mtls.secret: the gateway's client TLS Secret (ca.crt, tls.crt, tls.key)")
    if not (isinstance(osh.get("endpoint"), str) and _URL.match(osh["endpoint"])):
        p.append("integrations.openshell.endpoint: the gateway's https URL as the install host reaches it")
    if "cli_version" in osh and not (isinstance(osh["cli_version"], str) and re.fullmatch(r"\d+\.\d+\.\d+", osh["cli_version"])):
        p.append("integrations.openshell.cli_version: the gateway's OpenShell version (x.y.z), pinned in openshell.json")
    for k in ("gateway", "workspace"):
        if k in osh and not (isinstance(osh[k], str) and _K8S_NAME.match(osh[k])):
            p.append(f"integrations.openshell.{k}: a name")
    if "ca_secret" in osh and not (isinstance(osh["ca_secret"], str) and _K8S_NAME.match(osh["ca_secret"])):
        p.append("integrations.openshell.ca_secret: the gateway's TLS Secret (its ca.crt builds ca_file when missing)")
    if "monitor" in osh and not isinstance(osh["monitor"], bool):
        p.append("integrations.openshell.monitor: true or false (scrape the gateway's metrics and apply OpenShell alerts)")
    if "insecure" in osh and not isinstance(osh["insecure"], bool):
        p.append("integrations.openshell.insecure: true or false (true skips the gateway's TLS check)")
    if "ca_file" in osh and not (isinstance(osh["ca_file"], str) and _SECRET_FILE.match(osh["ca_file"])):
        p.append("integrations.openshell.ca_file: a file name in the secrets directory (the gateway's CA)")
    svc = _keys(p, "integrations.openshell.service", osh.get("service"), {"namespace", "name", "port"},
                frozenset({"labels"}))
    if svc and "labels" in svc and not (isinstance(svc["labels"], dict) and svc["labels"] and all(
            isinstance(k, str) and isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9./_-]{1,253}", k)
            and re.fullmatch(r"[A-Za-z0-9._-]{0,63}", x) for k, x in svc["labels"].items())):
        p.append("integrations.openshell.service.labels: the gateway Service's labels {name: value}")
    if osh.get("monitor") is True and not (svc or {}).get("labels"):
        p.append("integrations.openshell.monitor needs integrations.openshell.service.labels (a ServiceMonitor selects "
                 "the gateway Service by its labels)")
    for k in ("namespace", "name"):
        if svc and not (isinstance(svc.get(k), str) and _K8S_NAME.match(svc[k])):
            p.append(f"integrations.openshell.service.{k}: a Kubernetes name")
    if svc:
        _port(p, "integrations.openshell.service.port", svc.get("port"))
    oi = _keys(p, "integrations.openshell.oidc", osh.get("oidc"), {"issuer", "client_id", "secret_file"},
               frozenset({"audience"})) if "oidc" in osh else {}
    if oi and not (isinstance(oi.get("issuer"), str) and _URL.match(oi["issuer"])):
        p.append("integrations.openshell.oidc.issuer: an https URL")
    for k in ("client_id", "audience"):
        if oi and k in oi and not (isinstance(oi[k], str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,200}", oi[k])):
            p.append(f"integrations.openshell.oidc.{k}: a client identifier")
    if oi and not (isinstance(oi.get("secret_file"), str) and _SECRET_FILE.match(oi["secret_file"])):
        p.append("integrations.openshell.oidc.secret_file: a file name in the secrets directory")
    lab = osh.get("supervisor_labels", {"openshell.ai/boundary-role": "supervisor"})
    if not (isinstance(lab, dict) and lab and all(isinstance(k, str) and isinstance(x, str) and re.fullmatch(
            r"[A-Za-z0-9./_-]{1,120}", k) and re.fullmatch(r"[A-Za-z0-9._-]{0,63}", x) for k, x in lab.items())):
        p.append("integrations.openshell.supervisor_labels: {label: value} of the gateway's supervisor pods")


def _remediation(p: list[str], v: Any, target: str) -> None:
    """Upstream HolmesGPT's Kubernetes Remediation MCP server, deployed by the install from upstream's chart."""
    rm = _keys(p, "integrations.remediation", v, {"enabled"}, frozenset({"namespace", "release", "namespaces"}))
    if rm and not isinstance(rm.get("enabled"), bool):
        p.append("integrations.remediation.enabled: true or false")
    if rm and rm.get("enabled") and target not in CLUSTER_TARGETS:
        p.append("integrations.remediation: only on a cluster, openshift or kubernetes (upstream remediation acts on "
                 "Kubernetes; a Podman product investigates only)")
    for k in ("namespace", "release"):
        if rm and k in rm and not (isinstance(rm[k], str) and _K8S_NAME.match(rm[k])):
            p.append(f"integrations.remediation.{k}: a Kubernetes name")
    if rm and "namespaces" in rm:
        if not (isinstance(rm["namespaces"], list) and rm["namespaces"] and all(
                isinstance(x, str) and _K8S_NAME.match(x) for x in rm["namespaces"])):
            p.append("integrations.remediation.namespaces: the namespaces writes may reach (narrows upstream's "
                     "ClusterRole to one Role per namespace)")


_LABELS = re.compile(r"^[A-Za-z0-9./_-]{1,253}$")
_LABEL_VALUE = re.compile(r"^[A-Za-z0-9._-]{0,63}$")


def _prometheus_rules(p: list[str], v: Any, target: str) -> None:
    """integrations.prometheus.rules (cluster targets): how the core's and the pack's alert rules reach the product's
    Prometheus, with the bridge and the observer as scrape targets (the agent's own rules read their metrics).
    operator: PrometheusRules and ServiceMonitors in the install namespace (prometheus-operator, or OpenShift's
    monitoring), with `labels` for the Prometheus's rule and monitor selectors. configmap: one ConfigMap in the
    Prometheus's namespace holding the rule files and a scrape config file, which that Prometheus mounts."""
    where = "integrations.prometheus.rules"
    if target not in CLUSTER_TARGETS:
        p.append(f"{where}: only on openshift or kubernetes (the bundled Prometheus loads the rules itself)")
        return
    via = v.get("via") if isinstance(v, dict) else None
    if via == "operator":
        r = _keys(p, where, v, {"via"}, frozenset({"labels"}))
        if r and "labels" in r and not (isinstance(r["labels"], dict) and all(
                isinstance(k, str) and _LABELS.match(k) and isinstance(x, str) and _LABEL_VALUE.match(x)
                for k, x in r["labels"].items())):
            p.append(f"{where}.labels: {{label: value}} the Prometheus selects its rules and monitors by")
    elif via == "configmap":
        r = _keys(p, where, v, {"via", "namespace", "name"})
        for k in ("namespace", "name"):
            if r and not (isinstance(r.get(k), str) and _K8S_NAME.match(r[k])):
                p.append(f"{where}.{k}: a Kubernetes name (the ConfigMap the product's Prometheus mounts)")
    else:
        p.append(f"{where}: {{via: operator, labels}} or {{via: configmap, namespace, name}}")


def _observer_cluster(p: list[str], ob: dict, target: str) -> None:
    """observer.config_maps and observer.env (cluster targets): the product's own state for its observer plugin. A pod
    in a cluster cannot read the host, so the product keeps that state in ConfigMaps of the install namespace, which
    the observer mounts read-only (kubelet refreshes them), and names non-secret settings its plugin reads."""
    for k in ("config_maps", "env"):
        if k in ob and target not in CLUSTER_TARGETS:
            p.append(f"observer.{k}: only on openshift or kubernetes (on Podman the playbook's sre_observer_mounts and "
                     "sre_extra_env do this)")
    cms = ob.get("config_maps")
    if cms is not None:
        if not isinstance(cms, list):
            p.append("observer.config_maps: a list of {name, path}")
            cms = []
        paths = []
        for i, cm in enumerate(cms):
            c = _keys(p, f"observer.config_maps[{i}]", cm, {"name", "path"})
            if c and not (isinstance(c.get("name"), str) and _K8S_NAME.match(c["name"])):
                p.append(f"observer.config_maps[{i}].name: a ConfigMap name in the install namespace")
            if c and not (isinstance(c.get("path"), str) and re.fullmatch(r"/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+", c["path"])
                          and not c["path"].startswith(("/etc/sre", "/tmp", "/var/run", "/proc", "/sys", "/dev"))):
                p.append(f"observer.config_maps[{i}].path: an absolute directory the observer does not use itself")
            paths.append(c.get("path") if c else None)
        if len([x for x in paths if x]) != len({x for x in paths if x}):
            p.append("observer.config_maps: each path once")
    env = ob.get("env")
    if env is not None and not (isinstance(env, dict) and all(
            isinstance(k, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", k) and not k.startswith(("SRE_", "PROMETHEUS_",
                                                                                                 "ALERTMANAGER_", "HOME"))
            and isinstance(x, str) and len(x) <= 512 for k, x in env.items())):
        p.append("observer.env: {NAME: value} non-secret settings for the plugin (not SRE_*, PROMETHEUS_*, ALERTMANAGER_*, "
                 "HOME)")


def install_target(pack: Any) -> str:
    ins = pack.get("install") if isinstance(pack, Mapping) else None
    return str(ins.get("target", "podman")) if isinstance(ins, Mapping) else "podman"


def on_cluster(pack: Any) -> bool:
    """install.target openshift or kubernetes: the bridge and the observer run as workloads in a cluster namespace."""
    return install_target(pack) in CLUSTER_TARGETS


def openshell_workspace(pack: Any) -> str:
    osh = (pack.get("integrations") or {}).get("openshell") or {}
    return str(osh.get("workspace") or SRE_WORKSPACE)


def remediation(pack: Any) -> dict[str, Any] | None:
    """The remediation server's facts (enabled packs only): release, namespace, the Service URL HolmesGPT calls."""
    rm = (pack.get("integrations") or {}).get("remediation") or {}
    if not rm.get("enabled"):
        return None
    ns = str(rm.get("namespace") or pack["install"]["namespace"])
    release = str(rm.get("release") or f"{pack['install']['secret_prefix']}-remediation")
    host = f"{release}-k8s-remediation-mcp-server.{ns}.svc.cluster.local"
    return {"release": release, "namespace": ns, "host": host, "port": 8000, "url": f"http://{host}:8000/mcp",
            "namespaces": list(rm.get("namespaces") or ()), "token_env": REMEDIATION_TOKEN_ENV}


REMEDIATION_TOKEN_ENV = "SRE_TOOLSET_REMEDIATION"

# The GitHub App the bridge opens incident issues as: {file the bridge reads in GITHUB_SECRET_DIR: secrets-dir file}
GITHUB_SECRET_FILES = {"app-id": "github_app_id", "installation-id": "github_installation_id", "app.pem": "github_app.pem"}


def github_enabled(pack: Any) -> bool:
    """Incident issues on GitHub: integrations.github.enabled (on unless a v2 pack turns it off)."""
    if pack.get("schema") != SCHEMA_V2:
        return True
    return bool(((pack.get("integrations") or {}).get("github") or {}).get("enabled", True))


def heartbeat_stale_seconds(pack: Any) -> int:
    """When the bridge's heartbeat file is old enough to call its main loop hung. The loop writes it at the start of
    every iteration and before every batch of HolmesGPT runs; a batch of up to max_runs_per_tick runs, at most
    max_parallel_investigations at once, each bounded by holmes_timeout_seconds, can run longer than a loop. Never
    under 1200 s."""
    batches = -(-int(setting(pack, "max_runs_per_tick")) // int(setting(pack, "max_parallel_investigations")))
    return max(1200, int(setting(pack, "loop_seconds")) + batches * int(setting(pack, "holmes_timeout_seconds")) + 300)


def heartbeat_probe(pack: Any, data_dir: str = "/var/lib/ops-agent") -> list[str]:
    """The bridge's liveness command: fails when the heartbeat file is missing or older than heartbeat_stale_seconds
    (the /metrics thread answers even when the main loop hangs)."""
    return ["python", "-c", f"import os,sys,time; sys.exit(time.time() - os.path.getmtime('{data_dir}/heartbeat') "
                            f"> {heartbeat_stale_seconds(pack)})"]


def secret_env(pack: Any) -> dict[str, str]:
    """{env var: secrets-dir file} of the real values HolmesGPT's sandbox receives as secret env (holmes.secret_env)."""
    return {str(k): str(v) for k, v in ((pack.get("holmes") or {}).get("secret_env") or {}).items()}


def _ports_distinct(p: list[str], d: dict) -> None:
    """A Podman install publishes these on host loopback: each must be its own (the bundled gateway's k3s API defaults
    to the gateway port + 1)."""
    it = d.get("integrations") or {}
    used: dict[int, str] = {}

    def take(port: Any, what: str) -> None:
        if isinstance(port, int) and not isinstance(port, bool):
            if port in used:
                p.append(f"{what}: port {port} is also {used[port]}")
            used.setdefault(port, what)
    for k in ("prometheus", "alertmanager"):
        sec = it.get(k) or {}
        if sec.get("mode") == "bundled" and isinstance(sec.get("url"), str):
            take(urlparse(sec["url"]).port, f"integrations.{k}.url")
    take((it.get("observer") or {}).get("port"), "integrations.observer.port")
    for k in ("metrics_port", "slash_port"):
        take((it.get("bridge") or {}).get(k), f"integrations.bridge.{k}")
    osh = it.get("openshell") or {}
    take(osh.get("gateway_port"), "integrations.openshell.gateway_port")
    if osh.get("mode") == "bundled" and isinstance(osh.get("gateway_port"), int):
        take(osh.get("api_port", osh["gateway_port"] + 1), "integrations.openshell.api_port (default: gateway_port + 1)")


def _validate_v2(p: list[str], d: dict, rt: dict, ob: dict) -> None:
    """The sections a runnable product needs (sre-pack/v2): install, integrations, holmes, routing and observer
    extras, budgets, chat, people, eval, sandbox, paths."""
    if rt:
        table = rt.get("skill_by_alert", [])
        if not isinstance(table, list) or not all(
                isinstance(r, list) and len(r) == 2 and isinstance(r[0], str) and isinstance(r[1], str)
                and _SKILL.match(r[1]) for r in table):
            p.append("routing.skill_by_alert: [[alertname regex, skill], ...]")
        else:
            for regex, _ in table:
                try:
                    re.compile(regex)
                except re.error:
                    p.append(f"routing.skill_by_alert: bad regex {regex!r}")
        if "default_skill" in rt and not (isinstance(rt["default_skill"], str) and _SKILL.match(rt["default_skill"])):
            p.append("routing.default_skill: a skill name")
        if "owners_file" in rt:
            _rel(p, "routing.owners_file", rt["owners_file"])
    if ob and "redact" in ob:
        rx = ob["redact"]
        ok = isinstance(rx, list) and all(
            isinstance(x, str) or (isinstance(x, dict) and set(x) == {"pattern", "replace"}
                                   and isinstance(x["pattern"], str) and isinstance(x["replace"], str)
                                   and re.fullmatch(r"\[[A-Z ]{1,40}\]", x["replace"])) for x in rx)
        if not ok:
            p.append("observer.redact: regexes, or {pattern, replace: \"[REDACTED ...]\"}")
        else:
            for x in rx:
                try:
                    re.compile(x if isinstance(x, str) else x["pattern"])
                except re.error:
                    p.append(f"observer.redact: bad regex {x!r}")
    if ob:
        for k in ("deploy_history", "test_report", "textfile_dir"):
            if k in ob:
                _rel(p, f"observer.{k}", ob[k])

    target = (d.get("install") or {}).get("target", "podman") if isinstance(d.get("install"), dict) else "podman"
    if target not in TARGETS:
        p.append("install.target: podman (a Podman host), openshift (an OpenShift namespace) or kubernetes (a "
                 "namespace of the Kubernetes cluster in Podman Desktop)")
    if target in CLUSTER_TARGETS:
        ins = _keys(p, "install", d.get("install"), {"target", "namespace", "secret_prefix"},
                    frozenset({"create_namespace", "storage_size", "storage_class", "resources"}
                              | ({"context"} if target == "kubernetes" else set())))
        if ins and "context" in ins and not (isinstance(ins["context"], str)
                                             and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@:/-]{0,252}", ins["context"])):
            p.append("install.context: the kubeconfig context of the cluster (kubectl --context)")
        for k in ("namespace", "secret_prefix"):
            if ins and not (isinstance(ins.get(k), str) and _K8S_NAME.match(ins[k])):
                p.append(f"install.{k}: a Kubernetes name (lowercase letters, digits, dashes)")
        if ins and "create_namespace" in ins and not isinstance(ins["create_namespace"], bool):
            p.append("install.create_namespace: true or false")
        if ins and "storage_size" in ins and not (isinstance(ins["storage_size"], str) and _QUANTITY.match(ins["storage_size"])):
            p.append("install.storage_size: a Kubernetes quantity (1Gi)")
        if ins and "storage_class" in ins and not (isinstance(ins["storage_class"], str) and _K8S_NAME.match(ins["storage_class"])):
            p.append("install.storage_class: a StorageClass name")
        if ins and "resources" in ins:
            _resources(p, "install.resources", ins["resources"], {"bridge", "observer"})
    else:
        ins = _keys(p, "install", d.get("install"), {"pod", "volume", "networks", "secret_prefix"}, frozenset({"target"}))
        for k in ("pod", "volume", "secret_prefix"):
            if ins and not (isinstance(ins.get(k), str) and _NAME.match(ins[k])):
                p.append(f"install.{k}: a name")
        if ins:
            _names(p, "install.networks", ins.get("networks"))

    _observer_cluster(p, d.get("observer") if isinstance(d.get("observer"), dict) else {}, target)
    it = _keys(p, "integrations", d.get("integrations"), {"prometheus", "alertmanager", "observer", "bridge", "chat"},
               frozenset({"github", "openshell", "remediation"}))
    for k in ("prometheus", "alertmanager"):
        sec = _keys(p, f"integrations.{k}", it.get(k), {"mode", "url"},
                    frozenset({"intake", "auth", "token_env", "also"} if k == "alertmanager" else {"rules"})) if it else {}
        if k == "prometheus" and sec and "rules" in sec:
            _prometheus_rules(p, sec["rules"], target)
        if k == "alertmanager" and sec and "also" in sec and not (isinstance(sec["also"], list) and all(
                isinstance(u, str) and _URL.match(u) for u in sec["also"])):
            p.append("integrations.alertmanager.also: more Alertmanager URLs the bridge reads (OpenShift keeps platform "
                     "and user-workload alerts in two)")
        if k == "alertmanager" and sec and "auth" in sec and not isinstance(sec["auth"], bool):
            p.append("integrations.alertmanager.auth: true (the agent sends a header file) or false")
        if sec and sec.get("mode") not in ("bundled", "external"):
            p.append(f"integrations.{k}.mode: bundled or external")
        if sec and not (isinstance(sec.get("url"), str) and _URL.match(sec["url"])):
            p.append(f"integrations.{k}.url: an http(s) URL as the agent reaches it")
        if k == "alertmanager" and sec and sec.get("intake", "poll") not in ("poll", "webhook"):
            p.append("integrations.alertmanager.intake: poll or webhook")
    obs = _keys(p, "integrations.observer", it.get("observer"), {"port"}, frozenset({"url"})) if it else {}
    if obs:
        _port(p, "integrations.observer.port", obs.get("port"))
        if "url" in obs and not (isinstance(obs["url"], str) and _URL.match(obs["url"])):
            p.append("integrations.observer.url: an http(s) URL as HolmesGPT's sandbox reaches the observer")
        if target in CLUSTER_TARGETS and "url" not in obs:
            p.append(f"integrations.observer.url: required on {target} (the observer's Service, as the sandbox reaches it)")
    br = _keys(p, "integrations.bridge", it.get("bridge"), {"metrics_port", "slash_port"}, frozenset({"url"})) if it else {}
    for k in ("metrics_port", "slash_port"):
        if br:
            _port(p, f"integrations.bridge.{k}", br.get(k))
    if br and "url" in br and not (isinstance(br["url"], str) and _URL.match(br["url"])):
        p.append("integrations.bridge.url: an http(s) URL as HolmesGPT's sandbox reaches the bridge (incident memory)")
    chat = _keys(p, "integrations.chat", it.get("chat"), {"kind", "url"}, frozenset({"host_url"})) if it else {}
    if chat and "host_url" in chat and not (isinstance(chat["host_url"], str) and _URL.match(chat["host_url"])):
        p.append("integrations.chat.host_url: an http(s) URL as the host reaches the chat server (chat setup)")
    if chat and chat.get("kind") != "mattermost":
        p.append("integrations.chat.kind: mattermost (the only chat integration in v2)")
    if chat and not (isinstance(chat.get("url"), str) and _URL.match(chat["url"])):
        p.append("integrations.chat.url: an http(s) URL as the bridge reaches it")
    if it and "github" in it:
        gh = _keys(p, "integrations.github", it["github"], {"enabled"})
        if gh and not isinstance(gh.get("enabled"), bool):
            p.append("integrations.github.enabled: true or false")
    if it and "openshell" in it and target in CLUSTER_TARGETS:
        _openshell_cluster(p, it["openshell"], target)
    elif it and "openshell" in it:
        osh = _keys(p, "integrations.openshell", it["openshell"], {"mode"},
                    frozenset({"gateway_port", "cli", "host_gateway_ip", "ca_file", "node_container", "workspace",
                               "api_port", "kube_url"}))
        if osh and "api_port" in osh:
            _port(p, "integrations.openshell.api_port", osh["api_port"])
            if osh.get("mode") != "bundled":
                p.append("integrations.openshell.api_port: only for mode bundled (the port the core publishes k3s's API on)")
        if osh and "kube_url" in osh:
            if not (isinstance(osh["kube_url"], str) and _URL.match(osh["kube_url"])):
                p.append("integrations.openshell.kube_url: the gateway's Kubernetes API as the agent's pod reaches it")
            if osh.get("mode") != "external":
                p.append("integrations.openshell.kube_url: only for mode external (bundled: the core sets it up)")
        for k in ("cli", "ca_file"):
            if osh and k in osh:
                _rel(p, f"integrations.openshell.{k}", osh[k])
        if osh and osh.get("mode") == "external" and not ("cli" in osh and "ca_file" in osh):
            p.append("integrations.openshell: mode external needs cli (the product's CLI wrapper for its gateway) and "
                     "ca_file (the gateway's CA), both relative to the state root")
        if osh and "node_container" in osh and not (isinstance(osh["node_container"], str)
                                                    and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", osh["node_container"])):
            p.append("integrations.openshell.node_container: the Podman container running the gateway's k3s node")
        if osh and osh.get("mode") not in ("off", "external", "bundled"):
            p.append("integrations.openshell.mode: off, bundled (the core provisions this product's gateway) or "
                     "external (a gateway the product already runs)")
        if osh and osh.get("mode") in ("external", "bundled"):
            _port(p, "integrations.openshell.gateway_port", osh.get("gateway_port"))
        if osh and osh.get("mode") == "bundled" and ({"cli", "ca_file", "node_container"} & set(osh)):
            p.append("integrations.openshell: cli, ca_file and node_container are not for mode bundled (the core "
                     "provisions the gateway and installs the pinned CLI)")
        if osh and "workspace" in osh and not (isinstance(osh["workspace"], str) and _K8S_NAME.match(osh["workspace"])):
            p.append("integrations.openshell.workspace: an OpenShell workspace name")
        if osh and "host_gateway_ip" in osh and not (isinstance(osh["host_gateway_ip"], str) and re.fullmatch(
                r"(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)", osh["host_gateway_ip"])):
            p.append("integrations.openshell.host_gateway_ip: an IPv4 address (the host as sandboxes reach it)")

    if it and "remediation" in it:
        _remediation(p, it["remediation"], target)

    hm = _keys(p, "holmes", d.get("holmes"), {"placement", "model", "toolsets", "model_list"},
               frozenset({"tool_prefix", "config", "otel", "sandbox", "secret_env", "trust", "kubeconfig"}))
    if hm and "otel" in hm:
        ot = _keys(p, "holmes.otel", hm["otel"], {"endpoint"}, frozenset({"protocol", "service_name"}))
        if ot and not (isinstance(ot.get("endpoint"), str) and _URL.match(ot["endpoint"])):
            p.append("holmes.otel.endpoint: the OTLP collector's http(s) URL as the sandbox reaches it")
        if ot and ot.get("protocol", "grpc") not in ("grpc", "http/protobuf"):
            p.append("holmes.otel.protocol: grpc or http/protobuf")
        if ot and "service_name" in ot and not (isinstance(ot["service_name"], str) and _K8S_NAME.match(ot["service_name"])):
            p.append("holmes.otel.service_name: a name")
    declared = set()
    if hm and "secret_env" in hm:
        se = hm["secret_env"]
        if not (isinstance(se, dict) and all(isinstance(k, str) and _SECRET_ENV.match(k) and isinstance(f, str)
                                            and _SECRET_FILE.match(f) for k, f in se.items())):
            p.append("holmes.secret_env: {SRE_SECRET_<NAME>: file in the secrets directory} (real values HolmesGPT "
                     "sends itself, for hosts the supervisor cannot inspect)")
        else:
            declared = set(se)
    if hm and "trust" in hm and not (isinstance(hm["trust"], list) and all(
            isinstance(f, str) and _SECRET_FILE.match(f) for f in hm["trust"])):
        p.append("holmes.trust: CA files in the secrets directory HolmesGPT trusts besides the sandbox's own")
    if hm and "kubeconfig" in hm:
        kc = _keys(p, "holmes.kubeconfig", hm["kubeconfig"], {"server", "token_env"})
        if kc and not (isinstance(kc.get("server"), str) and _URL.match(kc["server"])):
            p.append("holmes.kubeconfig.server: the API server's https URL as the sandbox reaches it (a full name)")
        if kc and kc.get("token_env") not in declared:
            p.append("holmes.kubeconfig.token_env: an SRE_SECRET_<NAME> declared in holmes.secret_env")
    am_env = ((it or {}).get("alertmanager") or {}).get("token_env")
    if am_env is not None and am_env not in declared:
        p.append("integrations.alertmanager.token_env: an SRE_SECRET_<NAME> declared in holmes.secret_env")
    if hm and isinstance(hm.get("config"), dict):
        for ref in sorted(set(SECRET_REF.findall(json.dumps(hm["config"]))) - declared):
            p.append(f"holmes.config: {ref} is not declared in holmes.secret_env")
    if hm and "sandbox" in hm:
        sbx = _keys(p, "holmes.sandbox", hm["sandbox"], set(), frozenset({"name", "cpu", "memory"}))
        if sbx and "name" in sbx and not (isinstance(sbx["name"], str) and _K8S_NAME.match(sbx["name"])):
            p.append("holmes.sandbox.name: a sandbox name")
        for k, rx in (("cpu", _CPU), ("memory", _QUANTITY)):
            if sbx and k in sbx and not (isinstance(sbx[k], str) and rx.match(sbx[k])):
                p.append(f"holmes.sandbox.{k}: a Kubernetes quantity")
    if hm:
        _holmes_config(p, hm)
    if hm and "tool_prefix" in hm and not (isinstance(hm["tool_prefix"], str) and re.fullmatch(r"[a-z][a-z0-9]{0,15}", hm["tool_prefix"])):
        p.append("holmes.tool_prefix: lowercase letters and digits (the <prefix>_ps, <prefix>_logs tool names)")
    # OpenShell is mandatory (docs/BUILD-VS-ADOPT.md decision 10; CONTRACT.md section 1): HolmesGPT always runs in
    # its product's own sandbox on the gateway the core provisions. Migration: docs/MIGRATION-1.0.md.
    if hm and hm.get("placement") != "sandbox":
        p.append("holmes.placement: sandbox (OpenShell is mandatory since sre-core 1.0: see docs/MIGRATION-1.0.md)")
    if hm and target in CLUSTER_TARGETS and (it or {}).get("openshell", {}).get("mode") != "external":
        p.append(f"integrations.openshell.mode: external on {target} (the cluster's own gateway)")
    elif hm and (it or {}).get("openshell", {}).get("mode") not in ("bundled", "external"):
        p.append("integrations.openshell: {mode: bundled, gateway_port} (the core provisions the product's gateway) or "
                 "{mode: external, gateway_port, cli, ca_file} (the product's own gateway) since sre-core 1.0: see "
                 "docs/MIGRATION-1.0.md")
    if hm and not (isinstance(hm.get("model"), str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", hm["model"])):
        p.append("holmes.model: a model_list key")
    if hm:
        if not isinstance(hm.get("toolsets"), list):
            p.append("holmes.toolsets: a list of files")
        else:
            for i, f in enumerate(hm["toolsets"]):
                _rel(p, f"holmes.toolsets[{i}]", f)
        _rel(p, "holmes.model_list", hm.get("model_list"))

    bu = _keys(p, "budgets", d.get("budgets"), {"daily_cap", "chat_daily_cap"})
    for k in ("daily_cap", "chat_daily_cap"):
        if bu and not (isinstance(bu.get(k), int) and not isinstance(bu.get(k), bool) and 1 <= bu[k] <= 10000):
            p.append(f"budgets.{k}: 1-10000 runs per day")

    ch = _keys(p, "chat", d.get("chat"), {"bots", "slash_trigger"}, frozenset({"agent_label", "conversation_epoch"}))
    if ch and "conversation_epoch" in ch and not (isinstance(ch["conversation_epoch"], str)
                                                  and re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", ch["conversation_epoch"])):
        p.append("chat.conversation_epoch: a short opaque string (change it to forget every earlier conversation turn)")
    if ch and "agent_label" in ch and not (isinstance(ch["agent_label"], str) and re.fullmatch(r"[A-Za-z0-9 ._-]{1,60}", ch["agent_label"])):
        p.append("chat.agent_label: plain text, how the agent signs its answers")
    bots = _keys(p, "chat.bots", ch.get("bots"), {"sre"}) if ch else {}
    if bots and not (isinstance(bots.get("sre"), str) and _USER.match(bots["sre"])):
        p.append("chat.bots.sre: a username")
    if ch and not (isinstance(ch.get("slash_trigger"), str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,20}", ch["slash_trigger"])):
        p.append("chat.slash_trigger: a slash command name without /")

    pe = _keys(p, "people", d.get("people"), {"owners", "operators", "viewers", "approvers"})
    for k in ("owners", "operators", "viewers", "approvers"):
        if pe and not (isinstance(pe.get(k), list) and all(isinstance(u, str) and _USER.match(u) for u in pe[k])):
            p.append(f"people.{k}: a list of usernames")
    if pe and isinstance(pe.get("approvers"), list) and not pe["approvers"]:
        p.append("people.approvers: at least one (nobody could approve a write)")

    ev = _keys(p, "eval", d.get("eval"), {"min_pass_rate", "runs", "cases"})
    if ev and not (isinstance(ev.get("min_pass_rate"), (int, float)) and not isinstance(ev.get("min_pass_rate"), bool)
                   and 0.8 <= ev["min_pass_rate"] <= 1):
        p.append("eval.min_pass_rate: 0.8-1 (a pack may raise the core's floor, never lower it)")
    if ev and not (isinstance(ev.get("runs"), int) and not isinstance(ev.get("runs"), bool) and 1 <= ev["runs"] <= 9 and ev["runs"] % 2):
        p.append("eval.runs: an odd number 1-9 (majority vote)")
    if ev:
        _rel(p, "eval.cases", ev.get("cases"))

    if "sandbox" in d:
        sb = _keys(p, "sandbox", d["sandbox"], set(), frozenset({"egress"}))
        if sb and "egress" in sb:
            _egress(p, sb["egress"])

    if "settings" in d:
        st = _keys(p, "settings", d["settings"], set(), frozenset(SETTINGS))
        for k, v in (st or {}).items():
            default, low, high = SETTINGS.get(k, (0, 0, 0))
            if k in SETTINGS and not (isinstance(v, (int, float)) and not isinstance(v, bool) and low <= v <= high
                                      and (isinstance(default, float) or float(v).is_integer())):
                p.append(f"settings.{k}: a number {low:g}-{high:g}")

    if not p:
        _placed(p, d)
    if not p and (d.get("install") or {}).get("target", "podman") == "podman":
        _ports_distinct(p, d)

    pa = _keys(p, "paths", d.get("paths"), {"skills", "rules"}, frozenset({"prompts"}))
    for k in ("skills", "rules", "prompts"):
        if pa and (k in pa or k != "prompts"):
            _rel(p, f"paths.{k}", pa.get(k))


def referenced_paths(data: Any) -> list[tuple[str, str, bool]]:
    """(where, relative path, is_dir) for every file or directory a v2 pack names."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_V2:
        return []
    out = [(f"holmes.toolsets[{i}]", f, False) for i, f in enumerate(data["holmes"]["toolsets"])]
    out += [("holmes.model_list", data["holmes"]["model_list"], False), ("eval.cases", data["eval"]["cases"], True)]
    out += [(f"paths.{k}", data["paths"][k], True) for k in ("skills", "rules")]
    if "plugins" in data["observer"]:
        out.append(("observer.plugins", data["observer"]["plugins"], False))
    if "prompts" in data["paths"]:
        out.append(("paths.prompts", data["paths"]["prompts"], True))
    if "owners_file" in data["routing"]:
        out.append(("routing.owners_file", data["routing"]["owners_file"], False))
    return out


def load(path: str | os.PathLike | None = None, files: bool = True) -> MappingProxyType:
    """The validated, read-only pack from `path`, else $SRE_PACK_FILE. Raises PackError (all problems listed).

    files=False skips checking the files the pack names (skills, eval cases, model list): the running bridge and
    observer read only pack.json, and on OpenShift that is all their ConfigMap holds. Install, render and
    conformance load with files=True."""
    raw = path or os.environ.get(ENV) or ""
    if not str(raw).strip():
        raise PackError(f"no pack file: pass a path or set {ENV}")
    where = Path(raw)
    try:
        data = json.loads(where.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PackError(f"{where}: unreadable ({e.__class__.__name__})") from None
    problems = validate(data)
    if not problems and files:
        for name, rel, is_dir in referenced_paths(data):
            target = where.parent / rel
            if not (target.is_dir() if is_dir else target.is_file()):
                problems.append(f"{name}: {rel} is not a {'directory' if is_dir else 'file'} next to the pack")
    if problems:
        raise PackError(f"{where}: invalid pack: " + "; ".join(problems))
    return _freeze(data)
