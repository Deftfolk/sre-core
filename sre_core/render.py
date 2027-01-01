"""Render the agent's configuration from the product pack (docs/PLAN.md B2). Pure: pack in, text out.

One renderer for every user: the install roles, lint and the evals. It writes:
  holmes/config.yaml               model, Prometheus, skills path, the toolset files
  holmes/toolsets/core.yaml        observer, sandboxes, deploy history, Alertmanager (read-only, GET only)
  holmes/toolsets/<file>           each of the pack's own toolset files, as they are
  holmes/model_list.yaml           the pack's model list, as it is
  prometheus/rules/core.json       the core's generic alert rules (agent self-health, sandboxes, host jobs,
                                   containers, probes), each with its skill annotation and the product's prefix
  skills/<name>/SKILL.md           the core's generic skills, with the product's tool and metric names (a pack
                                   skill of the same name replaces the core one)
  openshell/holmes-policy.yaml     only with holmes.placement sandbox: the HolmesGPT sandbox policy
None of the files holds a secret: tokens are read from header files at run time.

gate_sha() is the eval gate's checksum: everything the model reasons with (templates, rendered toolsets, prompts,
skills, eval cases, the model). A change to any of them needs a new passing eval.
Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlparse

from . import pack as pack_mod

CORE = Path(__file__).resolve().parent.parent
TEMPLATES = CORE / "templates"
SKILLS = CORE / "skills"
PROMPTS = CORE / "templates" / "prompts"
CONFIG_DIR = "/etc/sre-agent"                    # where a container mounts the rendered files (the eval's HolmesGPT)
SANDBOX_DIR = "/sandbox/sre-agent"               # where the sandboxed HolmesGPT receives them (openshell sandbox upload)
EVAL_FLOOR = 0.8
SAFE_VALUE = re.compile(r"^[A-Za-z0-9._~:/?&=%+@,-]*$")      # a value placed in YAML: one plain scalar


class RenderError(ValueError):
    """A refused input; the message names the field, never a value."""


def _thaw(v: Any) -> Any:
    """Plain JSON values from the pack's frozen mapping."""
    if isinstance(v, (dict, MappingProxyType)):
        return {k: _thaw(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_thaw(x) for x in v]
    return v


def _port(url: str) -> int:
    u = urlparse(url)
    return u.port or (443 if u.scheme == "https" else 80)


def values(pack: Any, eval_url: str | None = None) -> dict[str, str]:
    """Every placeholder value, from the pack. In a sandbox the agent reaches host ports through the gateway's
    host alias; in a pod, at the URLs the pack states.

    eval_url (the eval rendering, sre_core.eval_runner): HolmesGPT in a pod container, the observer and
    Alertmanager both at that fixtures observer, Prometheus off (cases carry their numbers in the alert and the
    fixtures). Only the endpoints differ from the production rendering."""
    it, hm = pack["integrations"], pack["holmes"]
    sandboxed = hm["placement"] == "sandbox" and not eval_url
    prom, am = it["prometheus"]["url"], it["alertmanager"]["url"]
    # in pod placement a bundled service runs in the same pod: reach it on its in-pod port
    if not sandboxed and it["prometheus"]["mode"] == "bundled":
        prom = "http://127.0.0.1:9090"
    if not sandboxed and it["alertmanager"]["mode"] == "bundled":
        am = "http://127.0.0.1:9093"
    host = "host.openshell.internal" if sandboxed else "host.containers.internal"
    secrets = "/tmp/sre-secrets" if sandboxed else "/var/lib/sre-secrets"
    v = {
        "MODEL": hm["model"],
        "TOOL_PREFIX": hm.get("tool_prefix", "sre"),
        "METRIC_PREFIX": pack["namespace"].get("metric_prefix", "sre"),
        "SKILLS_DIR": f"{SANDBOX_DIR if sandboxed else CONFIG_DIR}/skills",
        # a sandbox reaches bundled monitoring on the host (its loopback ports, through the gateway's host alias) and
        # external monitoring where the pack says it is
        "PROMETHEUS_URL": (f"http://{host}:{_port(prom)}" if sandboxed and it["prometheus"]["mode"] == "bundled"
                           else prom.rstrip("/")),
        "ALERTMANAGER_URL": (f"http://{host}:{_port(am)}" if sandboxed and it["alertmanager"]["mode"] == "bundled"
                             else am.rstrip("/")),
        "OBSERVER_URL": str(it["observer"].get("url") or f"http://{host}:{it['observer']['port']}").rstrip("/"),
        # the bridge serves the incident memory: Podman, its metrics port on the host; OpenShift, its Service
        "BRIDGE_URL": str(it["bridge"].get("url") or (
            f"http://{cluster_names(pack)['bridge']}.{cluster_names(pack)['namespace']}.svc.cluster.local:9110"
            if pack_mod.on_cluster(pack) else f"http://{host}:{it['bridge']['metrics_port']}")).rstrip("/"),
        "OBSERVER_HEADER": f"{secrets}/observer/header",
        "ALERTMANAGER_AUTH": f"-H @{secrets}/alertmanager/header " if it["alertmanager"].get("auth") else "",
        "PROMETHEUS_PORT": str(_port(it["prometheus"]["url"])),
        "ALERTMANAGER_PORT": str(_port(it["alertmanager"]["url"])),
        "PROMETHEUS_HOST": "host.openshell.internal" if it["prometheus"]["mode"] == "bundled"
                           else str(urlparse(it["prometheus"]["url"]).hostname),
        "ALERTMANAGER_HOST": "host.openshell.internal" if it["alertmanager"]["mode"] == "bundled"
                             else str(urlparse(it["alertmanager"]["url"]).hostname),
        "PRODUCT": pack["id"],
        "OBSERVER_PORT": str(it["observer"]["port"]),
        "ALERTMANAGER_TARGET": "127.0.0.1:9093" if it["alertmanager"]["mode"] == "bundled"
                               else f"{urlparse(it['alertmanager']['url']).hostname}:{_port(it['alertmanager']['url'])}",
    }
    own = {(e["host"], e["port"]) for e in pack_mod.source_endpoints(pack) if e["name"].startswith("egress-")}
    v["PROMETHEUS_ENDPOINT"] = "" if (v["PROMETHEUS_HOST"], int(v["PROMETHEUS_PORT"])) in own else (
        f"      - host: {v['PROMETHEUS_HOST']}\n        port: {v['PROMETHEUS_PORT']}\n        protocol: rest\n"
        "        enforcement: enforce\n        rules:\n          - allow: {method: GET, path: \"/api/v1/**\"}\n"
        "          - allow: {method: POST, path: \"/api/v1/query\"}\n"
        "          - allow: {method: POST, path: \"/api/v1/query_range\"}\n"
        "          - allow: {method: GET, path: \"/-/healthy\"}")
    if it["alertmanager"].get("token_env"):         # a real bearer token HolmesGPT sends (holmes.secret_env)
        v["ALERTMANAGER_AUTH"] = f"-H @{secrets}/alertmanager/header "
    # without auth Alertmanager is a policy endpoint; with auth it is the sre-ops provider's (the credential is placed);
    # a sandbox.egress entry for its host replaces both
    v["ALERTMANAGER_ENDPOINT"] = "" if it["alertmanager"].get("auth") or (
        v["ALERTMANAGER_HOST"], int(v["ALERTMANAGER_PORT"])) in own else (
        f"      - host: {v['ALERTMANAGER_HOST']}\n        port: {v['ALERTMANAGER_PORT']}\n        protocol: rest\n"
        "        enforcement: enforce\n        rules:\n          - allow: {method: GET, path: \"/api/v2/**\"}\n"
        "          - allow: {method: GET, path: \"/-/healthy\"}")
    v["PROMETHEUS_ENABLED"] = "true"
    if eval_url:
        # the fixtures observer also plays Prometheus: a case's frozen series in a temporary Prometheus
        # (sre_core.eval_prometheus), pinned answers, the rules with the case's alert firing
        v.update(OBSERVER_URL=eval_url.rstrip("/"), ALERTMANAGER_URL=eval_url.rstrip("/"), ALERTMANAGER_AUTH="",
                 BRIDGE_URL=eval_url.rstrip("/"),
                 PROMETHEUS_URL=eval_url.rstrip("/"), PROMETHEUS_ENABLED="true")
    for k in ("MODEL", "PROMETHEUS_URL", "ALERTMANAGER_URL", "OBSERVER_URL", "OBSERVER_HEADER", "BRIDGE_URL"):
        if not SAFE_VALUE.match(v[k]):
            raise RenderError(f"{k} cannot be placed safely in YAML")
    return v


def ops_profile(pack: Any) -> str:
    """The sre-ops provider profile: the observer's bearer token (and Alertmanager's Basic credential when it needs
    one), placed by the supervisor only on these endpoints, for these executables."""
    it = pack["integrations"]
    obs = urlparse(values(pack)["OBSERVER_URL"])
    eps = [{"name": "observer", "host": obs.hostname, "port": obs.port or (443 if obs.scheme == "https" else 80),
            "rules": [("GET", "/v1/**"), ("GET", "/healthz")], "graphql": None}]
    br = urlparse(values(pack)["BRIDGE_URL"])         # the incident memory: the same token, GET only
    eps.append({"name": "bridge", "host": br.hostname, "port": br.port or (443 if br.scheme == "https" else 80),
                "rules": [("GET", "/v1/incidents"), ("GET", "/v1/incidents/**"), ("GET", "/v1/investigations")],
                "graphql": None})
    creds = ["  - {name: observer, env_vars: [OBSERVER_TOKEN], required: true, auth_style: bearer, "
             "header_name: authorization}"]
    if it["alertmanager"].get("auth"):
        am = urlparse(it["alertmanager"]["url"])
        creds.append("  - {name: alertmanager, env_vars: [ALERTMANAGER_BASIC], required: true, auth_style: header, "
                     "header_name: authorization}")
        eps.append({"name": "alertmanager", "port": am.port or (443 if am.scheme == "https" else 80),
                    "host": "host.openshell.internal" if it["alertmanager"]["mode"] == "bundled" else am.hostname,
                    "rules": [("GET", "/api/v2/**"), ("GET", "/-/healthy")], "graphql": None})
    lines = ["# Managed by sre-core: HolmesGPT's read-only data sources that need a credential the supervisor places (the",
             "# observer; Alertmanager with Basic auth). The sandbox holds placeholders. Every rule is a read.",
             "id: sre-ops", 'display_name: "SRE agent read-only data sources"', "category: other", "credentials:",
             *creds, "endpoints:", *[_endpoint_yaml(e, "  ") for e in eps],
             'binaries: [{path: "/usr/bin/curl"}]']                 # the observer's tools are curl commands
    return "\n".join(lines) + "\n"


def _fill(text: str, v: dict[str, str], where: str) -> str:
    out = re.sub(r"@@([A-Z_]+)@@", lambda m: v[m.group(1)] if m.group(1) in v else m.group(0), text)
    left = sorted(set(re.findall(r"@@([A-Z_]+)@@", out)))
    if left:
        raise RenderError(f"unset placeholders in {where}: {', '.join(left)}")
    return out


def sandbox_toolset_endpoints(pack: Any) -> list[dict[str, Any]]:
    """Where the sandboxed HolmesGPT connects for its data sources (pack.source_endpoints)."""
    return pack_mod.source_endpoints(pack)


def _own_policy(e: dict[str, Any]) -> bool:
    """An endpoint that gets its own network policy (sandbox.egress entries and the OTLP collector)."""
    return e["name"].startswith("egress-") or e["name"] == "otel"


def _endpoint_yaml(e: dict[str, Any], indent: str) -> str:
    if e.get("tls") == "passthrough":               # a raw tunnel: the client verifies the host's own CA
        ips = f"\n{indent}  allowed_ips: [" + ", ".join(f'"{x}"' for x in e["allowed_ips"]) + "]" if e.get("allowed_ips") else ""
        return f"{indent}- host: {e['host']}\n{indent}  port: {e['port']}\n{indent}  tls: skip{ips}"
    if e.get("protocol") == "tcp":                  # gRPC (OTLP): L4 to one host and port, nothing to inspect
        return f"{indent}- host: {e['host']}\n{indent}  port: {e['port']}\n{indent}  protocol: tcp"
    if e["graphql"]:
        return (f"{indent}- host: {e['host']}\n{indent}  port: {e['port']}\n{indent}  path: {e['graphql']}\n"
                f"{indent}  protocol: graphql\n{indent}  access: read-only\n{indent}  enforcement: enforce")
    rules = "\n".join(f'{indent}    - allow: {{method: {m}, path: "{p}"}}' for m, p in e["rules"])
    ips = "".join(f"\n{indent}  allowed_ips: [" + ", ".join(f'"{x}"' for x in e["allowed_ips"]) + "]"
                  for _ in [0] if e.get("allowed_ips"))
    return (f"{indent}- host: {e['host']}\n{indent}  port: {e['port']}{ips}\n{indent}  protocol: rest\n"
            f"{indent}  enforcement: enforce\n{indent}  rules:\n{rules}")


def toolsets_profile(pack: Any) -> str:
    """The sre-toolsets provider profile: every data source that carries a credential (placeholders only)."""
    eps = [e for e in sandbox_toolset_endpoints(pack) if e["creds"]]
    if not eps:
        return ""
    creds = sorted({c for e in eps for c in e["creds"]})
    bins = sorted({b for e in eps for b in e["binaries"]})
    lines = ["# Managed by sre-core: credentials of HolmesGPT's data sources (holmes.config, sandbox.egress). The sandbox",
             "# holds placeholders; the supervisor adds each real value only in its header, only on these endpoints.",
             "id: sre-toolsets", 'display_name: "SRE agent data sources"', "category: other", "credentials:"]
    lines += [f"  - {{name: {env.lower().replace('_', '-')}, env_vars: [{env}], required: true, auth_style: {style}, "
              f"header_name: {header}}}" for env, style, header in creds]
    lines.append("endpoints:")
    lines += [_endpoint_yaml(e, "  ") for e in eps]
    lines.append("binaries: [" + ", ".join(f'{{path: "{b}"}}' for b in bins) + "]")
    return "\n".join(lines) + "\n"


def _egress_policies(pack: Any) -> str:
    """One network policy per credential-free sandbox.egress entry, with the executables it names."""
    out = []
    for e in sandbox_toolset_endpoints(pack):
        if e["creds"] or not _own_policy(e):
            continue
        bins = "\n".join(f'      - {{path: "{b}"}}' for b in e["binaries"])
        out.append(f"  sre-{e['name']}:\n    endpoints:\n{_endpoint_yaml(e, '      ')}\n    binaries:\n{bins}")
    return "\n".join(out)


# The eval replays frozen fixtures: no data source but the fixtures observer may answer, so every built-in that could
# reach something real is off there (the runner also sets ENABLED_BY_DEFAULT_TOOLSETS="").
EVAL_OFF = ("bash", "internet", "connectivity_check", "robusta", "kubernetes/core", "kubernetes/logs",
            "kubernetes/live-metrics", "kubernetes/kube-prometheus-stack", "helm/core", "openshift/core",
            "openshift/logs", "openshift/security", "openshift/live-metrics", "docker/core")


def eval_redirect(pack: Any, text: str, eval_url: str | None) -> str:
    """In the eval rendering only: a product toolset's own data sources (its sandbox.egress hosts, plain HTTP) point
    at the fixtures observer, which serves the case's product routes; the production rendering is unchanged."""
    if not eval_url:
        return text
    for e in (pack.get("sandbox") or {}).get("egress") or []:
        text = re.sub(rf"http://{re.escape(str(e['host']))}:{int(e['port'])}(?![0-9])", eval_url.rstrip("/"), text)
    return text


def holmes_config(pack: Any, v: dict[str, str], eval_url: str | None = None) -> dict[str, Any]:
    """HolmesGPT's toolsets and other settings: upstream's defaults, then the pack's upstream config as it is
    (holmes.config), then what invariant 1 forbids switched off. The core does not choose the agent's tools."""
    hm = pack["holmes"]
    cfg = pack_mod.plain(hm.get("config") or {})
    toolsets: dict[str, Any] = {}
    if v["PROMETHEUS_ENABLED"] == "true" or eval_url:
        toolsets["prometheus/metrics"] = {"enabled": v["PROMETHEUS_ENABLED"] == "true", "subtype": "prometheus",
                                          "config": {"prometheus_url": v["PROMETHEUS_URL"]}}
    if not eval_url:
        toolsets.update(pack_mod.holmes_toolsets(hm))
    else:
        toolsets.update({name: {"enabled": False} for name in EVAL_OFF})
    for name in pack_mod.DENIED_TOOLSETS:
        toolsets[name] = {"enabled": False}
    extra = {k: x for k, x in cfg.items() if k not in ("toolsets", "max_steps")}
    rem = pack_mod.remediation(pack) if pack_mod.on_cluster(pack) else None
    if rem and not eval_url:                        # upstream's remediation server, wired unless the pack sets it
        servers = dict(extra.get("mcp_servers") or {})
        servers.setdefault("kubernetes_remediation", {
            "description": "Kubernetes remediation & deep diagnostics - execute kubectl and run diagnostic pods",
            "approval_required_tools": ["run_kubectl_command"],
            "config": {"url": rem["url"], "mode": "streamable-http",
                       "extra_headers": {"Authorization": "Bearer {{ env." + rem["token_env"] + " }}"}}})
        extra["mcp_servers"] = servers
    if eval_url:
        extra.pop("mcp_servers", None)
    return {"max_steps": cfg.get("max_steps", 20), "toolsets": toolsets, **extra}


_PLAIN = re.compile(r"^[A-Za-z0-9_./][A-Za-z0-9 _./:@%+=,-]*$")
_YAML_WORDS = re.compile(r"^(?:y|n|yes|no|on|off|true|false|null|~|[-+]?[0-9][0-9_.:eE+-]*|\.inf|\.nan)$", re.I)


def _scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, (int, float)):
        return json.dumps(v)
    text = str(v)
    if _PLAIN.match(text) and not _YAML_WORDS.match(text) and not text.endswith((" ", ":")) and ": " not in text \
            and " #" not in text:
        return text
    return json.dumps(text)                         # a JSON string is a valid YAML double-quoted scalar


def _yaml(v: Any, indent: int) -> list[str]:
    """Block YAML lines for plain JSON data (the renderer stays standard library only)."""
    pad = " " * indent
    if isinstance(v, dict):
        if not v:
            return [pad + "{}"]
        out = []
        for k in sorted(v):
            x = v[k]
            if isinstance(x, (dict, list)) and x:
                out.append(f"{pad}{_scalar(k)}:")
                out += _yaml(x, indent + 2)
            else:
                out.append(f"{pad}{_scalar(k)}: {_yaml(x, 0)[0].strip()}")
        return out
    if isinstance(v, list):
        if not v:
            return [pad + "[]"]
        out = []
        for x in v:
            lines = _yaml(x, indent + 2)
            out.append(f"{pad}- {lines[0].strip()}")
            out += lines[1:]
        return out
    return [pad + _scalar(v)]


def _yaml_block(key: str, value: Any) -> str:
    return "\n".join(_yaml({key: value}, 0))


def render(pack: Any, pack_dir: Path, eval_url: str | None = None) -> dict[str, str]:
    """{relative path: text} of every rendered file; with eval_url, the eval rendering (see values())."""
    v = values(pack, eval_url)
    names = [Path(f).name for f in pack["holmes"]["toolsets"]]
    if "core.yaml" in names or len(set(names)) != len(names):
        raise RenderError("holmes.toolsets: file names must be unique and not core.yaml")
    # HolmesGPT fails every request on a toolset file with no toolsets in it: such a file is not passed on
    product = [Path(f).name for f in pack["holmes"]["toolsets"]
               if not re.fullmatch(r"\s*(#.*\n\s*)*toolsets:\s*(\{\})?\s*", (pack_dir / f).read_text())]
    toolset_files = ["core.yaml", *product]
    base = SANDBOX_DIR if (pack["holmes"]["placement"] == "sandbox" and not eval_url) else CONFIG_DIR
    v["CUSTOM_TOOLSETS"] = "\n".join(f"  - {base}/holmes/toolsets/{f}" for f in toolset_files)
    hc = holmes_config(pack, v, eval_url)
    v["MAX_STEPS"] = str(int(hc.pop("max_steps")))
    files = {
        "holmes/config.yaml": _fill((TEMPLATES / "holmes" / "config.yaml").read_text(), v, "holmes/config.yaml")
        + "".join(_yaml_block(k, hc[k]) + "\n" for k in sorted(hc)),
        "holmes/toolsets/core.yaml": _fill((TEMPLATES / "holmes" / "toolsets" / "core.yaml").read_text(), v, "core.yaml"),
        "holmes/model_list.yaml": (pack_dir / pack["holmes"]["model_list"]).read_text(),
    }
    for rel in pack["holmes"]["toolsets"]:          # the product's own toolsets may use the core's placeholders
        files[f"holmes/toolsets/{Path(rel).name}"] = eval_redirect(pack, _fill((pack_dir / rel).read_text(), v, rel),
                                                                   eval_url)
    files["prometheus/rules/core.json"] = _fill((CORE / "rules" / "core.json").read_text(), v, "rules/core.json")
    rules_dir = pack_dir / pack["paths"]["rules"]
    for f in sorted(rules_dir.glob("*")) if rules_dir.is_dir() else []:
        if f.suffix in (".json", ".yml", ".yaml") and "test" not in f.stem and f.name != "core.json":
            files[f"prometheus/rules/{f.name}"] = f.read_text()       # the product's own rules, as they are
    if pack["integrations"]["prometheus"]["mode"] == "bundled":
        files["prometheus/prometheus.yml"] = _fill((TEMPLATES / "monitoring" / "prometheus.yml").read_text(), v,
                                                   "prometheus.yml")
    if pack["integrations"]["alertmanager"]["mode"] == "bundled":
        files["alertmanager/alertmanager.yml"] = (TEMPLATES / "monitoring" / "alertmanager.yml").read_text()
    own = pack_dir / pack["paths"]["skills"]
    for d in sorted(SKILLS.iterdir()) if SKILLS.is_dir() else []:
        if d.is_dir() and not (own / d.name).is_dir():           # a product skill of the same name replaces it
            files[f"skills/{d.name}/SKILL.md"] = _fill((d / "SKILL.md").read_text(), v, f"skills/{d.name}")
    if pack["holmes"]["placement"] == "sandbox" and not eval_url:
        v["KNOWN_ENDPOINTS"] = "\n".join(_endpoint_yaml(e, "      ") for e in sandbox_toolset_endpoints(pack)
                                          if not e["creds"] and not _own_policy(e))
        v["EGRESS_POLICIES"] = _egress_policies(pack)
        eps = "\n".join(x for x in (v["PROMETHEUS_ENDPOINT"], v["ALERTMANAGER_ENDPOINT"], v["KNOWN_ENDPOINTS"]) if x)
        v["METRICS_POLICY"] = "" if not eps else (      # OpenShell matches each connection to one of these executables
            "  sre-metrics:\n    endpoints:\n" + eps + "\n    binaries:\n"
            '      - {path: "/usr/local/bin/python3*"}\n      - {path: "/venv/bin/python*"}\n      - {path: /usr/bin/curl}')
        if toolsets_profile(pack):
            files["openshell/profile-toolsets.yaml"] = toolsets_profile(pack)
        files["openshell/profile-ops.yaml"] = ops_profile(pack)
        files["openshell/holmes-policy.yaml"] = _fill((TEMPLATES / "openshell" / "holmes-policy.yaml").read_text(), v,
                                                      "holmes-policy.yaml")
    return files


def _tree(h, base: Path, label: str) -> None:
    if base.is_file():
        h.update(f"{label}\0".encode() + base.read_bytes())
        return
    for p in sorted(base.rglob("*")) if base.is_dir() else []:
        if p.is_file() and "__pycache__" not in p.parts:
            h.update(f"{label}/{p.relative_to(base)}\0".encode() + p.read_bytes())


def gate_sha(pack: Any, pack_dir: Path) -> str:
    """The eval gate's checksum over everything the model reasons with."""
    h = hashlib.sha256(pack["holmes"]["model"].encode())
    for rel, text in sorted(render(pack, pack_dir).items()):
        h.update(f"rendered/{rel}\0{text}".encode())
    _tree(h, PROMPTS, "core-prompts")
    _tree(h, SKILLS, "core-skills")
    _tree(h, CORE / "evals" / "cases", "core-cases")
    _tree(h, pack_dir / pack["paths"]["skills"], "pack-skills")
    if "prompts" in pack["paths"]:
        _tree(h, pack_dir / pack["paths"]["prompts"], "pack-prompts")
    _tree(h, pack_dir / pack["eval"]["cases"], "pack-cases")
    return h.hexdigest()


def eval_ok(pack: Any, pack_dir: Path, last: dict | None) -> tuple[bool, str]:
    """The gate: the last full eval must match this checksum and reach the pack's pass rate (never below 0.8)."""
    if not isinstance(last, dict) or not last:
        return False, "no eval result: run the eval"
    if last.get("gate_sha") != gate_sha(pack, pack_dir):
        return False, "skills, prompts, toolsets, cases or the model changed since the last eval"
    need = max(EVAL_FLOOR, float(pack["eval"]["min_pass_rate"]))
    rate = float(last.get("pass_rate") or 0)
    if rate < need:
        return False, f"the last eval passed {rate:.0%} of cases, below {need:.0%}"
    return True, f"eval passed {rate:.0%}"


# ── install.target openshift or kubernetes: the bridge and the observer as cluster workloads ──────────────────────────────────

IMAGE_CORE_DIR = "/opt/sre-core"                 # where the core sits inside the sre-core image
PART_OF = {"app.kubernetes.io/part-of": "sre-core"}


def _k8s_key(rel: str) -> str:
    """A ConfigMap key for a file path (keys cannot hold '/')."""
    return rel.replace("/", "__")


def _pack_runtime_files(pack: Any, pack_dir: Path) -> dict[str, str]:
    """The pack files the bridge and the observer read at run time (not skills, rules or evals: HolmesGPT and the
    monitoring receive those)."""
    files = {"pack.json": (pack_dir / "pack.json").read_text()}
    rels = [pack["routing"].get("owners_file"), pack["observer"].get("plugins")]
    for rel in filter(None, rels):
        files[str(rel)] = (pack_dir / rel).read_text()
    prompts = pack["paths"].get("prompts")
    if prompts and (pack_dir / prompts).is_dir():
        for f in sorted((pack_dir / prompts).glob("*.txt")):
            files[f"{prompts}/{f.name}"] = f.read_text()
    return files


def _security(read_only: bool = True) -> dict[str, Any]:
    """OpenShift restricted-v2: no fixed user, no privilege escalation, no capabilities, read-only root."""
    return {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}, "runAsNonRoot": True,
            "readOnlyRootFilesystem": read_only}


def _resources(pack: Any, part: str, cpu: str, memory: str) -> dict[str, Any]:
    own = ((pack["install"].get("resources") or {}).get(part) or {})
    req = {"cpu": str(own.get("cpu", cpu)), "memory": str(own.get("memory", memory))}
    return {"requests": req, "limits": {"memory": req["memory"]}}


def cluster_names(pack: Any) -> dict[str, str]:
    """Every object name the OpenShift install uses (namespaced ones by prefix; cluster-scoped ones also by namespace)."""
    ins = pack["install"]
    ns, pfx = ins["namespace"], ins["secret_prefix"]
    return {"namespace": ns, "bridge": f"{pfx}-bridge", "observer": f"{pfx}-observer",
            "holmes_reader": f"{pfx}-holmes-reader", "pack": f"{pfx}-pack", "service_ca": f"{pfx}-service-ca",
            "kill_switch": f"{pfx}-kill-switch", "data": f"{pfx}-data", "bridge_env": f"{pfx}-bridge-env",
            "observer_token": f"{pfx}-observer-token", "openshell_ca": f"{pfx}-openshell-ca",
            "holmes_reader_token": f"{pfx}-holmes-reader-token", "github": f"{pfx}-github",
            "cluster_reader": f"{ns}-{pfx}-holmes-reader", "alertmanager_read": f"{ns}-{pfx}-alertmanager-read",
            "observer_read": f"{ns}-{pfx}-observer-read"}


def holmes_host(pack: Any) -> str:
    """HolmesGPT's API as the gateway exposes it: <workspace>--<sandbox>--api.openshell.localhost:<port>."""
    osh = pack["integrations"]["openshell"]
    port = osh["service"]["port"] if pack_mod.on_cluster(pack) else osh.get("gateway_port")
    name = (pack["holmes"].get("sandbox") or {}).get("name", "holmesgpt")
    return f"{pack_mod.openshell_workspace(pack)}--{name}--api.openshell.localhost:{port}"


def cluster_manifests(pack: Any, pack_dir: Path, image: str, gateway_ip: str,
                        core_dir: str = IMAGE_CORE_DIR) -> dict[str, str]:
    """{file name: YAML} of the bridge, the observer and their RBAC, ConfigMaps, Services and data volume for
    install.target openshift or kubernetes. Secrets are referenced by name only: the install creates them from the
    secrets directory. `image` is the sre-core image by digest; `gateway_ip` the OpenShell gateway Service's ClusterIP
    (the bridge reaches HolmesGPT through it). Only OpenShift has the service CA operator (the injected service-ca
    bundle the observer and bridge trust for in-cluster https) and `cluster-monitoring-view`; on kubernetes both are
    left out and the stack's Prometheus and Alertmanager are reached at their pack URLs with the system CAs."""
    if not pack_mod.on_cluster(pack):
        raise RenderError("cluster manifests need install.target openshift or kubernetes")
    ocp = pack_mod.install_target(pack) == "openshift"
    if not re.fullmatch(r"[A-Za-z0-9./:_-]+@sha256:[0-9a-f]{64}", image or ""):
        raise RenderError("image: the sre-core image pinned by digest")
    if not re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", gateway_ip or ""):
        raise RenderError("gateway_ip: the gateway Service's ClusterIP")
    n, it, ins = cluster_names(pack), pack["integrations"], pack["install"]
    ns = n["namespace"]
    meta = lambda name, **kw: {"name": name, "namespace": ns, "labels": dict(PART_OF), **kw}  # noqa: E731
    docs: dict[str, list[dict[str, Any]]] = {}
    if ins.get("create_namespace"):
        docs["00-namespace.yaml"] = [{"apiVersion": "v1", "kind": "Namespace",
                                      "metadata": {"name": ns, "labels": dict(PART_OF)}}]
    rb = lambda kind, name, role_kind, role, sa, **m: {  # noqa: E731
        "apiVersion": "rbac.authorization.k8s.io/v1", "kind": kind, "metadata": {"name": name, "labels": dict(PART_OF), **m},
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": role_kind, "name": role},
        "subjects": [{"kind": "ServiceAccount", "name": sa, "namespace": ns}]}
    docs["10-rbac.yaml"] = [
        *[{"apiVersion": "v1", "kind": "ServiceAccount", "metadata": meta(x)}
          for x in (n["bridge"], n["observer"], n["holmes_reader"])],
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
         "metadata": {"name": n["alertmanager_read"], "labels": dict(PART_OF)},
         "rules": [{"apiGroups": ["monitoring.coreos.com"], "resources": ["alertmanagers/api"], "verbs": ["get"]}]},
        {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRole",
         "metadata": {"name": n["observer_read"], "labels": dict(PART_OF)},
         "rules": [{"apiGroups": [""], "resources": ["pods", "pods/log", "events"], "verbs": ["get", "list"]},
                   {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["get", "list"]},
                   {"apiGroups": ["agents.x-k8s.io"], "resources": ["sandboxes"], "verbs": ["get", "list"]},
                   {"apiGroups": ["metrics.k8s.io"], "resources": ["pods"], "verbs": ["get", "list"]}]},
        rb("ClusterRoleBinding", n["observer_read"], "ClusterRole", n["observer_read"], n["observer"]),
        *([rb("ClusterRoleBinding", f"{n['observer_read']}-monitoring", "ClusterRole", "cluster-monitoring-view",
              n["observer"])] if ocp else []),
        rb("ClusterRoleBinding", f"{n['alertmanager_read']}-observer", "ClusterRole", n["alertmanager_read"], n["observer"]),
        rb("ClusterRoleBinding", f"{n['alertmanager_read']}-bridge", "ClusterRole", n["alertmanager_read"], n["bridge"]),
        {"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/service-account-token",
         "metadata": meta(n["holmes_reader_token"], annotations={"kubernetes.io/service-account.name": n["holmes_reader"]})},
    ]
    runtime = _pack_runtime_files(pack, pack_dir)
    runtime["holmes/config.yaml"] = render(pack, pack_dir)["holmes/config.yaml"]
    docs["20-config.yaml"] = [
        {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta(n["pack"]),
         "data": {_k8s_key(k): v for k, v in sorted(runtime.items())}},
        *([{"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": meta(n["service_ca"], annotations={"service.beta.openshift.io/inject-cabundle": "true"}),
            "data": {}}] if ocp else []),
    ]
    config_items = [{"key": _k8s_key(k), "path": k if k.startswith("holmes/") else f"sre-pack/{k}"} for k in sorted(runtime)]
    config_volume = {"name": "config", "projected": {"sources": [
        {"configMap": {"name": n["pack"], "items": config_items}},
        {"configMap": {"name": n["kill_switch"], "optional": True, "items": [{"key": "disabled", "path": "disabled"}]}}]}}
    pod_security = {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
    obs_port = int(it["observer"]["port"])
    product_state = list(pack["observer"].get("config_maps") or ())
    observer = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta(n["observer"]),
                "spec": {"replicas": 1, "selector": {"matchLabels": {"app": n["observer"]}},
                         "template": {"metadata": {"labels": {"app": n["observer"], **PART_OF}},
                                      "spec": {"serviceAccountName": n["observer"], "securityContext": pod_security,
                                               "containers": [{
        "name": "observer", "image": image,
        "command": ["python", "-m", "sre_core.observer", "--pack", "/etc/sre-agent/sre-pack/pack.json",
                    "--token-file", "/etc/sre-observer/token", "--bind", "0.0.0.0"],
        "env": [{"name": "PROMETHEUS_QUERY_URL", "value": it["prometheus"]["url"]},
                {"name": "ALERTMANAGER_URL", "value": it["alertmanager"]["url"]},
                *([{"name": "SRE_SERVICE_CA", "value": "/etc/sre-service-ca/service-ca.crt"}] if ocp else []),
                *[{"name": k, "value": x} for k, x in sorted((pack["observer"].get("env") or {}).items())],
                {"name": "HOME", "value": "/tmp"}],
        "ports": [{"name": "http", "containerPort": obs_port}],
        "securityContext": _security(), "resources": _resources(pack, "observer", "50m", "128Mi"),
        "readinessProbe": {"httpGet": {"path": "/healthz", "port": obs_port}, "periodSeconds": 20},
        "livenessProbe": {"httpGet": {"path": "/healthz", "port": obs_port}, "periodSeconds": 60, "failureThreshold": 3},
        "volumeMounts": [{"name": "config", "mountPath": "/etc/sre-agent", "readOnly": True},
                         {"name": "token", "mountPath": "/etc/sre-observer", "readOnly": True},
                         *([{"name": "service-ca", "mountPath": "/etc/sre-service-ca", "readOnly": True}] if ocp else []),
                         *[{"name": f"product-state-{i}", "mountPath": cm["path"], "readOnly": True}
                           for i, cm in enumerate(product_state)],
                         {"name": "tmp", "mountPath": "/tmp"}]}],
                                               "volumes": [config_volume,
                                                           {"name": "token", "secret": {"secretName": n["observer_token"]}},
                                                           *([{"name": "service-ca", "configMap": {"name": n["service_ca"]}}]
                                                             if ocp else []),
                                                           # the product's state for its plugin: optional, so the
                                                           # observer starts before the product writes it
                                                           *[{"name": f"product-state-{i}",
                                                              "configMap": {"name": cm["name"], "optional": True}}
                                                             for i, cm in enumerate(product_state)],
                                                           {"name": "tmp", "emptyDir": {}}]}}}}
    slash = int(it["bridge"]["slash_port"])
    bridge_env = [
        {"name": "SRE_PACK_FILE", "value": "/etc/sre-agent/sre-pack/pack.json"},
        {"name": "OPS_CONFIG_DIR", "value": "/etc/sre-agent"},
        {"name": "OPS_DATA_DIR", "value": "/var/lib/ops-agent"},
        {"name": "HOLMES_URL", "value": f"https://{holmes_host(pack)}"},
        {"name": "HOLMES_CONFIG_FILE", "value": "/etc/sre-agent/holmes/config.yaml"},
        {"name": "MATTERMOST_URL", "value": it["chat"]["url"]},
        {"name": "ALERTMANAGER_URL", "value": it["alertmanager"]["url"]},
        {"name": "ALERTMANAGER_BEARER_TOKEN_FILE", "value": "/var/run/secrets/kubernetes.io/serviceaccount/token"},
        {"name": "CHATOPS_CONVERSATIONS", "value": str(int(pack_mod.setting(pack, "conversations")))},
        {"name": "CHATOPS_SLASH_PORT", "value": str(slash)},
        {"name": "SRE_HISTORY_TOKEN_FILE", "value": "/etc/sre-observer/token"},
        {"name": "SSL_CERT_FILE", "value": "/etc/sre-ca/ca-bundle.pem"},
        {"name": "HOME", "value": "/tmp"},
    ]
    # one newline after each file: a PEM file without one runs into the next certificate and breaks the bundle
    cas = "/etc/ssl/certs/ca-certificates.crt /etc/sre-openshell/ca.crt" + (" /etc/sre-service-ca/service-ca.crt" if ocp else "")
    bundle = f"for f in {cas}; do cat \"$f\"; echo; done > /etc/sre-ca/ca-bundle.pem"
    bridge = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta(n["bridge"]),
              "spec": {"replicas": 1, "strategy": {"type": "Recreate"},       # one writer of the data volume
                       "selector": {"matchLabels": {"app": n["bridge"]}},
                       "template": {"metadata": {"labels": {"app": n["bridge"], **PART_OF}},
                                    "spec": {"serviceAccountName": n["bridge"], "securityContext": pod_security,
                                             "hostAliases": [{"ip": gateway_ip,
                                                              "hostnames": [holmes_host(pack).rsplit(":", 1)[0]]}],
                                             "initContainers": [{
        "name": "ca-bundle", "image": image, "command": ["sh", "-c", bundle], "securityContext": _security(),
        "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"memory": "64Mi"}},
        "volumeMounts": [{"name": "ca-bundle", "mountPath": "/etc/sre-ca"},
                         {"name": "openshell-ca", "mountPath": "/etc/sre-openshell", "readOnly": True},
                         *([{"name": "service-ca", "mountPath": "/etc/sre-service-ca", "readOnly": True}] if ocp else [])]}],
                                             "containers": [{
        "name": "bridge", "image": image, "command": ["python", "-u", f"{core_dir}/bin/sre-bridge", "--loop"],
        "env": bridge_env, "envFrom": [{"secretRef": {"name": n["bridge_env"]}}],
        "ports": [{"name": "metrics", "containerPort": 9110}, {"name": "slash", "containerPort": slash}],
        "securityContext": _security(), "resources": _resources(pack, "bridge", "50m", "256Mi"),
        # the main loop's heartbeat file: /metrics is served by a thread and answers even when the loop hangs
        "livenessProbe": {"exec": {"command": pack_mod.heartbeat_probe(pack)}, "initialDelaySeconds": 120,
                          "periodSeconds": 60, "failureThreshold": 3},
        "volumeMounts": [{"name": "config", "mountPath": "/etc/sre-agent", "readOnly": True},
                         {"name": "data", "mountPath": "/var/lib/ops-agent"},
                         {"name": "ca-bundle", "mountPath": "/etc/sre-ca", "readOnly": True},
                         {"name": "observer-token", "mountPath": "/etc/sre-observer", "readOnly": True},
                         {"name": "tmp", "mountPath": "/tmp"}]}],
                                             "volumes": [config_volume,
                                                         {"name": "data", "persistentVolumeClaim": {"claimName": n["data"]}},
                                                         {"name": "observer-token", "secret": {
                                                             "secretName": n["observer_token"],
                                                             "items": [{"key": "token", "path": "token"}]}},
                                                         {"name": "ca-bundle", "emptyDir": {}},
                                                         {"name": "openshell-ca", "secret": {"secretName": n["openshell_ca"]}},
                                                         *([{"name": "service-ca", "configMap": {"name": n["service_ca"]}}]
                                                           if ocp else []),
                                                         {"name": "tmp", "emptyDir": {}}]}}}}
    if pack_mod.github_enabled(pack):     # the incident App's files, where the bridge reads them (GITHUB_SECRET_DIR)
        bridge_env.append({"name": "GITHUB_SECRET_DIR", "value": "/run/secrets/github"})
        tpl = bridge["spec"]["template"]["spec"]
        tpl["containers"][0]["volumeMounts"].append({"name": "github-app", "mountPath": "/run/secrets/github", "readOnly": True})
        tpl["volumes"].append({"name": "github-app", "secret": {"secretName": n["github"]}})
    pvc: dict[str, Any] = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": ins.get("storage_size", "1Gi")}}}
    if ins.get("storage_class"):
        pvc["storageClassName"] = ins["storage_class"]
    docs["30-workloads.yaml"] = [
        {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": meta(n["data"]), "spec": pvc},
        observer, bridge,
        # the app label on each Service: a ServiceMonitor selects Services by their own labels, not their pods'
        {"apiVersion": "v1", "kind": "Service", "metadata": {**meta(n["observer"]), "labels": {**PART_OF, "app": n["observer"]}},
         "spec": {"selector": {"app": n["observer"]}, "ports": [{"name": "http", "port": obs_port, "targetPort": obs_port}]}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {**meta(n["bridge"]), "labels": {**PART_OF, "app": n["bridge"]}},
         "spec": {"selector": {"app": n["bridge"]}, "ports": [{"name": "metrics", "port": 9110, "targetPort": 9110},
                                                             {"name": "slash", "port": slash, "targetPort": slash}]}},
    ]
    docs.update(openshell_monitoring(pack))
    docs.update(prometheus_rules(pack, pack_dir))
    return {name: "\n---\n".join("\n".join(_yaml(d, 0)) for d in items) + "\n" for name, items in docs.items()}


def _rule_groups(name: str, text: str) -> list[dict[str, Any]]:
    """The groups of one Prometheus rule file (JSON, or YAML when PyYAML is there, as it is for the install)."""
    from . import lint  # noqa: PLC0415 — lint imports this module
    groups = lint.rule_groups(text)
    if not groups:
        raise RenderError(f"prometheus rules {name}: no rule groups (a YAML rule file needs PyYAML)")
    return groups


def prometheus_rules(pack: Any, pack_dir: Path) -> dict[str, Any]:
    """integrations.prometheus.rules on a cluster: the core's rules and the pack's own (the files the bundled Podman
    Prometheus loads), and the bridge and the observer as scrape targets, because the agent's own rules read their
    metrics. operator: one PrometheusRule per rule file and a ServiceMonitor per part, in the install namespace, with
    the pack's labels. configmap: one ConfigMap in the Prometheus's namespace with the rule files as they are and
    `scrape-configs` (a scrape_config_files file), which that Prometheus mounts."""
    how = (pack["integrations"]["prometheus"].get("rules") or {})
    if not how:
        return {}
    n, it = cluster_names(pack), pack["integrations"]
    files = {k.split("/", 2)[2]: v for k, v in render(pack, pack_dir).items() if k.startswith("prometheus/rules/")}
    bridge_host = f"{n['bridge']}.{n['namespace']}.svc.cluster.local"
    observer_host = f"{n['observer']}.{n['namespace']}.svc.cluster.local"
    obs_port = int(it["observer"]["port"])
    if how["via"] == "configmap":
        scrape = ("# sre-core: the agent's bridge and observer (integrations.prometheus.rules); scrape_config_files\n"
                  "scrape_configs:\n"
                  f"  - job_name: sre-bridge\n    static_configs:\n      - targets: [\"{bridge_host}:9110\"]\n"
                  f"  - job_name: sre-observer\n    static_configs:\n      - targets: [\"{observer_host}:{obs_port}\"]\n")
        return {"50-prometheus.yaml": [{"apiVersion": "v1", "kind": "ConfigMap",
                                        "metadata": {"name": how["name"], "namespace": how["namespace"],
                                                     "labels": dict(PART_OF)},
                                        "data": {**{_k8s_key(k): v for k, v in sorted(files.items())},
                                                 "scrape-configs": scrape}}]}
    labels = {**PART_OF, **(how.get("labels") or {})}
    docs: list[dict[str, Any]] = []
    for name, text in sorted(files.items()):
        stem = re.sub(r"[^a-z0-9-]+", "-", name.rsplit(".", 1)[0].lower()).strip("-")
        docs.append({"apiVersion": "monitoring.coreos.com/v1", "kind": "PrometheusRule",
                     "metadata": {"name": f"{pack['install']['secret_prefix']}-{stem}", "namespace": n["namespace"],
                                  "labels": dict(labels)},
                     "spec": {"groups": _rule_groups(name, text)}})
    monitors = [(n["bridge"], "metrics")]
    if not pack["integrations"]["openshell"].get("monitor"):     # openshell.monitor already monitors the observer
        monitors.append((n["observer"], "http"))
    for app, port in monitors:
        docs.append({"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor",
                     "metadata": {"name": app, "namespace": n["namespace"], "labels": dict(labels)},
                     "spec": {"selector": {"matchLabels": {"app": app}},
                              "endpoints": [{"port": port, "path": "/metrics", "interval": "60s"}]}})
    return {"50-prometheus.yaml": docs}


def openshell_monitoring(pack: Any) -> dict[str, Any]:
    """integrations.openshell.monitor: scrape the gateway's own metrics and the observer, and alert on OpenShell with
    upstream signals (kube-state-metrics, kubelet volume stats, the gateway's openshell_server_* metrics) plus the
    observer's sandbox readiness. A user-workload PrometheusRule sees only its own namespace's series, so the rules
    are one PrometheusRule per namespace. Names come from the pack (observer.platform, integrations.openshell)."""
    osh = pack["integrations"]["openshell"]
    if not osh.get("monitor"):
        return {}
    n, plat = cluster_names(pack), pack["observer"]["platform"]
    prefix = pack["namespace"].get("metric_prefix", "sre")
    gw_ns = osh["service"]["namespace"]
    labels = {"component": "openshell"}

    def alert(name: str, expr: str, skill: str, summary: str, minutes: int | None = None, severity: str = "warning",
              extra: dict | None = None) -> dict:
        # how long a condition must hold comes from the pack's settings, by severity (or "sustained" for slow ones)
        minutes = minutes or int(pack_mod.setting(pack, f"alert_for_minutes_{'critical' if severity == 'critical' else 'warning'}"))
        return {"alert": name, "expr": expr, "for": f"{minutes}m", "labels": {**labels, **(extra or {}), "severity": severity},
                "annotations": {"skill": skill, "summary": summary}}
    sustained = int(pack_mod.setting(pack, "alert_for_minutes_sustained"))
    rules: dict[str, list] = {}
    for dep in plat["deployments"]:
        sel = f'namespace="{dep["namespace"]}",deployment="{dep["name"]}"'
        rules.setdefault(dep["namespace"], []).append(alert(
            "OpenShellComponentDown", f"kube_deployment_status_replicas_available{{{sel}}} < 1",
            "openshell-storage" if dep["role"] in ("db", "database") else "openshell-platform",
            f'OpenShell {dep["role"]} {dep["name"]} has no available replica.',
            severity="critical" if dep["role"] == "gateway" else "warning", extra={"role": dep["role"]}))
    for ns in plat["namespaces"]:
        rules.setdefault(ns, []).extend([
            alert("SandboxPodCrashLooping",
                  f'kube_pod_container_status_waiting_reason{{namespace="{ns}",reason="CrashLoopBackOff"}} > 0',
                  "agent-sandbox", "A pod in the sandbox namespace is crash-looping."),
            alert("SandboxPodPending", f'kube_pod_status_phase{{namespace="{ns}",phase="Pending"}} > 0',
                  "agent-sandbox", "A pod in the sandbox namespace has stayed Pending.", sustained)])
    for ns in sorted(set(plat["namespaces"]) | {d["namespace"] for d in plat["deployments"]}):
        rules.setdefault(ns, []).append(alert(
            "OpenShellVolumeFilling",
            f'kubelet_volume_stats_available_bytes{{namespace="{ns}"}} / kubelet_volume_stats_capacity_bytes{{namespace="{ns}"}} < 0.1',
            "openshell-storage", "A volume in an OpenShell namespace is over 90% full.", sustained))
    rules.setdefault(gw_ns, []).extend([
        alert("OpenShellSupervisorSessionsLost",
              f'max(openshell_server_supervisor_sessions{{namespace="{gw_ns}"}}) == 0 and on() '
              f'count(kube_pod_status_phase{{namespace="{gw_ns}",phase="Running",pod=~"os-supervisor-.*"}}) > 0',
              "openshell-relay", "The gateway has no supervisor session while supervisors run."),
        alert("OpenShellRelayRejections", f'increase(openshell_server_relay_rejected_total{{namespace="{gw_ns}"}}[15m]) > 0',
              "openshell-relay", "The gateway rejected relay opens (pending relay cap reached)."),
        alert("OpenShellRelayExpired", f'increase(openshell_server_relay_expired_total{{namespace="{gw_ns}"}}[15m]) > 5',
              "openshell-relay", "Relay channels expired before their supervisor connected back.")])
    rules.setdefault(n["namespace"], []).extend([
        alert("SandboxNotReady", f'{prefix}_sandbox_ready{{namespace="{n["namespace"]}"}} == 0', "agent-sandbox",
              "An OpenShell sandbox is not Ready (stopped, suspended or failing)."),
        alert("OpenShellUnreachable", f'{prefix}_observer_openshell_up{{namespace="{n["namespace"]}"}} == 0',
              "openshell-platform", "The observer cannot read OpenShell's sandboxes from the cluster API.")])
    docs: list[dict] = [
        {"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor",
         "metadata": {"name": f"{n['namespace']}-openshell-gateway", "namespace": gw_ns, "labels": dict(PART_OF)},
         "spec": {"selector": {"matchLabels": dict(osh["service"]["labels"])},
                  "endpoints": [{"port": "metrics", "path": "/metrics", "interval": "60s"}]}},
        {"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor",
         "metadata": {"name": n["observer"], "namespace": n["namespace"], "labels": dict(PART_OF)},
         "spec": {"selector": {"matchLabels": {"app": n["observer"]}},
                  "endpoints": [{"port": "http", "path": "/metrics", "interval": "60s"}]}}]
    for ns in sorted(rules):
        docs.append({"apiVersion": "monitoring.coreos.com/v1", "kind": "PrometheusRule",
                     "metadata": {"name": f"{n['namespace']}-openshell", "namespace": ns, "labels": dict(PART_OF)},
                     "spec": {"groups": [{"name": "openshell", "rules": rules[ns]}]}})
    return {"40-openshell-monitoring.yaml": docs}
