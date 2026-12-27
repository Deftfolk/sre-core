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
TOP_V2 = TOP | {"install", "holmes", "budgets", "chat", "people", "actions", "eval", "sandbox", "paths", "flow"}
OPTIONAL_V2 = frozenset({"_doc", "sandbox", "flow"})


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
    ch = _keys(p, "mattermost.channels", mm.get("channels"), {"critical", "decisions", "engineering", "conversations"}) if mm else {}
    for k in ("critical", "decisions", "engineering"):
        if ch and not (isinstance(ch.get(k), str) and _NAME.match(ch[k])):
            p.append(f"mattermost.channels.{k}: a channel name")
    if ch:
        _names(p, "mattermost.channels.conversations", ch.get("conversations"), 0)

    rt = _keys(p, "routing", d.get("routing"), {"severities", "delegated_teams", "never_investigate",
                                                "default_owner", "default_team"},
               frozenset({"skill_by_alert", "default_skill", "owners_file"}) if v2 else frozenset())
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

    pg = _keys(p, "paging", d.get("paging"), {"ack_prop"})
    if pg and not (isinstance(pg.get("ack_prop"), str) and _PROP.match(pg["ack_prop"])):
        p.append("paging.ack_prop: a Mattermost post prop name")

    ob = _keys(p, "observer", d.get("observer"), {"pods"},
               frozenset({"redact", "deploy_history", "test_report", "textfile_dir", "namespaces", "platform"}) if v2 else frozenset())
    if ob:
        _names(p, "observer.pods", ob.get("pods"))
        if v2 and "namespaces" in ob:
            _names(p, "observer.namespaces", ob.get("namespaces"))
        if v2 and "platform" in ob:
            _platform(p, ob.get("platform"))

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
            m = TOOLSET_ENV.match(v)
            if m:
                out.add(m.group(1))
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
    sandbox = data.get("sandbox") if isinstance(data.get("sandbox"), Mapping) else {}
    for i, e in enumerate(sandbox.get("egress") or ()):
        cred = e.get("credential")
        out.append({"name": f"egress-{i}", "host": e["host"], "port": int(e["port"]),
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
        if "{{" in v and not TOOLSET_ENV.match(v):
            p.append(f"{where}: only a whole \"{{{{ env.SRE_TOOLSET_<NAME> }}}}\" may reference the environment")
        elif key in SECRET_KEYS and not TOOLSET_ENV.match(v):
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
        extra = set(e) - {"host", "port", "rules", "binaries", "protocol", "path", "credential"}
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


def _validate_v2(p: list[str], d: dict, rt: dict, ob: dict) -> None:
    """The sections a runnable product needs (sre-pack/v2): install, integrations, holmes, routing and observer
    extras, budgets, chat, people, actions, eval, sandbox, paths."""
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

    ins = _keys(p, "install", d.get("install"), {"pod", "volume", "networks", "secret_prefix"})
    for k in ("pod", "volume", "secret_prefix"):
        if ins and not (isinstance(ins.get(k), str) and _NAME.match(ins[k])):
            p.append(f"install.{k}: a name")
    if ins:
        _names(p, "install.networks", ins.get("networks"))

    it = _keys(p, "integrations", d.get("integrations"), {"prometheus", "alertmanager", "observer", "bridge", "chat"},
               frozenset({"github", "openshell"}))
    for k in ("prometheus", "alertmanager"):
        sec = _keys(p, f"integrations.{k}", it.get(k), {"mode", "url"},
                    frozenset({"intake", "auth"} if k == "alertmanager" else set())) if it else {}
        if k == "alertmanager" and sec and "auth" in sec and not isinstance(sec["auth"], bool):
            p.append("integrations.alertmanager.auth: true (the agent sends a header file) or false")
        if sec and sec.get("mode") not in ("bundled", "external"):
            p.append(f"integrations.{k}.mode: bundled or external")
        if sec and not (isinstance(sec.get("url"), str) and _URL.match(sec["url"])):
            p.append(f"integrations.{k}.url: an http(s) URL as the agent reaches it")
        if k == "alertmanager" and sec and sec.get("intake", "poll") not in ("poll", "webhook"):
            p.append("integrations.alertmanager.intake: poll or webhook")
    obs = _keys(p, "integrations.observer", it.get("observer"), {"port"}) if it else {}
    if obs:
        _port(p, "integrations.observer.port", obs.get("port"))
    br = _keys(p, "integrations.bridge", it.get("bridge"), {"metrics_port", "slash_port"}) if it else {}
    for k in ("metrics_port", "slash_port"):
        if br:
            _port(p, f"integrations.bridge.{k}", br.get(k))
    chat = _keys(p, "integrations.chat", it.get("chat"), {"kind", "url"}, frozenset({"host_url"})) if it else {}
    if chat and "host_url" in chat and not (isinstance(chat["host_url"], str) and _URL.match(chat["host_url"])):
        p.append("integrations.chat.host_url: an http(s) URL as the host (the actuator) reaches the chat server")
    if chat and chat.get("kind") != "mattermost":
        p.append("integrations.chat.kind: mattermost (the only chat integration in v2)")
    if chat and not (isinstance(chat.get("url"), str) and _URL.match(chat["url"])):
        p.append("integrations.chat.url: an http(s) URL as the bridge reaches it")
    if it and "github" in it:
        gh = _keys(p, "integrations.github", it["github"], {"enabled"})
        if gh and not isinstance(gh.get("enabled"), bool):
            p.append("integrations.github.enabled: true or false")
    if it and "openshell" in it:
        osh = _keys(p, "integrations.openshell", it["openshell"], {"mode"},
                    frozenset({"gateway_port", "cli", "host_gateway_ip", "ca_file", "node_container"}))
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
        if osh and "host_gateway_ip" in osh and not (isinstance(osh["host_gateway_ip"], str) and re.fullmatch(
                r"(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)", osh["host_gateway_ip"])):
            p.append("integrations.openshell.host_gateway_ip: an IPv4 address (the host as sandboxes reach it)")

    hm = _keys(p, "holmes", d.get("holmes"), {"placement", "model", "toolsets", "model_list"},
               frozenset({"tool_prefix", "config"}))
    if hm:
        _holmes_config(p, hm)
    if hm and "tool_prefix" in hm and not (isinstance(hm["tool_prefix"], str) and re.fullmatch(r"[a-z][a-z0-9]{0,15}", hm["tool_prefix"])):
        p.append("holmes.tool_prefix: lowercase letters and digits (the <prefix>_ps, <prefix>_logs tool names)")
    # OpenShell is mandatory (docs/BUILD-VS-ADOPT.md decision 10; CONTRACT.md section 1): HolmesGPT always runs in
    # its product's own sandbox on the gateway the core provisions. Migration: docs/MIGRATION-1.0.md.
    if hm and hm.get("placement") != "sandbox":
        p.append("holmes.placement: sandbox (OpenShell is mandatory since sre-core 1.0: see docs/MIGRATION-1.0.md)")
    if hm and (it or {}).get("openshell", {}).get("mode") not in ("bundled", "external"):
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

    ch = _keys(p, "chat", d.get("chat"), {"bots", "slash_trigger", "proposal_prop"}, frozenset({"agent_label"}))
    if ch and "agent_label" in ch and not (isinstance(ch["agent_label"], str) and re.fullmatch(r"[A-Za-z0-9 ._-]{1,60}", ch["agent_label"])):
        p.append("chat.agent_label: plain text, how the agent signs its answers")
    bots = _keys(p, "chat.bots", ch.get("bots"), {"sre", "actuator"}) if ch else {}
    for k in ("sre", "actuator"):
        if bots and not (isinstance(bots.get(k), str) and _USER.match(bots[k])):
            p.append(f"chat.bots.{k}: a username")
    if bots and bots.get("sre") == bots.get("actuator"):
        p.append("chat.bots: the actuator needs its own identity (not the agent's bot)")
    if ch and not (isinstance(ch.get("slash_trigger"), str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,20}", ch["slash_trigger"])):
        p.append("chat.slash_trigger: a slash command name without /")
    if ch and not (isinstance(ch.get("proposal_prop"), str) and _PROP.match(ch["proposal_prop"])):
        p.append("chat.proposal_prop: a post prop name")

    pe = _keys(p, "people", d.get("people"), {"owners", "operators", "viewers", "approvers"})
    for k in ("owners", "operators", "viewers", "approvers"):
        if pe and not (isinstance(pe.get(k), list) and all(isinstance(u, str) and _USER.match(u) for u in pe[k])):
            p.append(f"people.{k}: a list of usernames")
    if pe and isinstance(pe.get("approvers"), list) and not pe["approvers"]:
        p.append("people.approvers: at least one (nobody could approve an action)")

    ac = _keys(p, "actions", d.get("actions"), {"catalog", "signer"}, frozenset({"plugins"}))
    if ac:
        _rel(p, "actions.catalog", ac.get("catalog"))
        if ac.get("signer") not in ("actuator", "bridge"):
            p.append("actions.signer: actuator or bridge")
        if "plugins" in ac:
            _rel(p, "actions.plugins", ac["plugins"])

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

    if "flow" in d:                                 # the Temporal backbone (docs/BUILD-VS-ADOPT.md section 7)
        fl = _keys(p, "flow", d["flow"], {"enabled", "port"}, frozenset({"ui_port"}))
        if fl and not isinstance(fl.get("enabled"), bool):
            p.append("flow.enabled: true or false")
        if fl:
            _port(p, "flow.port", fl.get("port"))
        if fl and "ui_port" in fl:
            _port(p, "flow.ui_port", fl["ui_port"])
        if fl and fl.get("enabled") is True and (d.get("actions") or {}).get("signer") != "actuator":
            p.append("flow.enabled needs actions.signer: actuator")

    if not p:
        _placed(p, d)

    pa = _keys(p, "paths", d.get("paths"), {"skills", "rules", "playbooks"}, frozenset({"prompts"}))
    for k in ("skills", "rules", "playbooks", "prompts"):
        if pa and (k in pa or k != "prompts"):
            _rel(p, f"paths.{k}", pa.get(k))


def referenced_paths(data: Any) -> list[tuple[str, str, bool]]:
    """(where, relative path, is_dir) for every file or directory a v2 pack names."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA_V2:
        return []
    out = [(f"holmes.toolsets[{i}]", f, False) for i, f in enumerate(data["holmes"]["toolsets"])]
    out += [("holmes.model_list", data["holmes"]["model_list"], False), ("actions.catalog", data["actions"]["catalog"], False),
            ("eval.cases", data["eval"]["cases"], True)]
    out += [(f"paths.{k}", data["paths"][k], True) for k in ("skills", "rules", "playbooks")]
    if "plugins" in data["actions"]:
        out.append(("actions.plugins", data["actions"]["plugins"], False))
    if "prompts" in data["paths"]:
        out.append(("paths.prompts", data["paths"]["prompts"], True))
    if "owners_file" in data["routing"]:
        out.append(("routing.owners_file", data["routing"]["owners_file"], False))
    return out


def load(path: str | os.PathLike | None = None) -> MappingProxyType:
    """The validated, read-only pack from `path`, else $SRE_PACK_FILE. Raises PackError (all problems listed)."""
    raw = path or os.environ.get(ENV) or ""
    if not str(raw).strip():
        raise PackError(f"no pack file: pass a path or set {ENV}")
    where = Path(raw)
    try:
        data = json.loads(where.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PackError(f"{where}: unreadable ({e.__class__.__name__})") from None
    problems = validate(data)
    if not problems:
        for name, rel, is_dir in referenced_paths(data):
            target = where.parent / rel
            if not (target.is_dir() if is_dir else target.is_file()):
                problems.append(f"{name}: {rel} is not a {'directory' if is_dir else 'file'} next to the pack")
    if problems:
        raise PackError(f"{where}: invalid pack: " + "; ".join(problems))
    return _freeze(data)
