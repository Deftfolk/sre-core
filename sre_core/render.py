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
skills, eval cases, the catalog, the model). A change to any of them needs a new passing eval.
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
        "OBSERVER_URL": f"http://{host}:{it['observer']['port']}",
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
    # without auth Alertmanager is a policy endpoint; with auth it is the sre-ops provider's (the credential is placed)
    v["ALERTMANAGER_ENDPOINT"] = "" if it["alertmanager"].get("auth") else (
        f"      - host: {v['ALERTMANAGER_HOST']}\n        port: {v['ALERTMANAGER_PORT']}\n        protocol: rest\n"
        "        enforcement: enforce\n        rules:\n          - allow: {method: GET, path: \"/api/v2/**\"}\n"
        "          - allow: {method: GET, path: \"/-/healthy\"}")
    v["PROMETHEUS_ENABLED"] = "true"
    if eval_url:
        v.update(OBSERVER_URL=eval_url.rstrip("/"), ALERTMANAGER_URL=eval_url.rstrip("/"), ALERTMANAGER_AUTH="",
                 PROMETHEUS_URL="http://127.0.0.1:9", PROMETHEUS_ENABLED="false")
    for k in ("MODEL", "PROMETHEUS_URL", "ALERTMANAGER_URL", "OBSERVER_URL", "OBSERVER_HEADER"):
        if not SAFE_VALUE.match(v[k]):
            raise RenderError(f"{k} cannot be placed safely in YAML")
    return v


def _fill(text: str, v: dict[str, str], where: str) -> str:
    out = re.sub(r"@@([A-Z_]+)@@", lambda m: v[m.group(1)] if m.group(1) in v else m.group(0), text)
    left = sorted(set(re.findall(r"@@([A-Z_]+)@@", out)))
    if left:
        raise RenderError(f"unset placeholders in {where}: {', '.join(left)}")
    return out


def _extra_endpoints(pack: Any) -> str:
    out = []
    for e in (pack.get("sandbox") or {}).get("extra_endpoints", ()):
        rules = "\n".join(f'          - allow: {{method: {m}, path: "/**"}}' for m in e["methods"])
        out.append(f"      - host: {e['host']}\n        port: {e['port']}\n        protocol: rest\n"
                   f"        enforcement: enforce\n        rules:\n{rules}")
    return "\n".join(out)


# How each built-in toolset (pack.BUILTIN_TOOLSETS) reaches its backend from the OpenShell sandbox: where each
# credential goes (the supervisor swaps the placeholder in that header only, on these endpoints only), the read
# paths beyond GET (their search APIs are POSTs) and a default host when the toolset has one. New Relic's NerdGraph
# is GraphQL, which can mutate: queries only (OpenShell's graphql protocol with the read-only preset).
SANDBOX_TOOLSETS: dict[str, dict[str, Any]] = {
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


def sandbox_toolset_endpoints(pack: Any) -> list[dict[str, Any]]:
    """[{name, host, port, rules, graphql, creds: [(env var, auth_style, header)]}] for the pack's built-in toolsets,
    as the sandbox reaches them (pack.validate refuses one whose host cannot be known)."""
    out = []
    for name, spec in sorted((pack["holmes"].get("builtin_toolsets") or {}).items()):
        how, cfg = SANDBOX_TOOLSETS[name], spec["config"]
        if name == "newrelic":
            url = urlparse("https://api.eu.newrelic.com" if cfg.get("is_eu_datacenter") else "https://api.newrelic.com")
        else:
            url = urlparse(str(cfg.get("api_url") or how.get("default") or ""))
        creds = []
        for key, (style, header) in how["creds"].items():
            m = pack_mod.TOOLSET_ENV.match(str(cfg.get(key) or ""))
            if m:
                creds.append((m.group(1), style, header))
        out.append({"name": name, "host": url.hostname, "port": url.port or (443 if url.scheme == "https" else 80),
                    "rules": [("GET", "/**")] + [("POST", p) for p in how.get("post", [])],
                    "graphql": how.get("graphql"), "creds": creds})
    return out


def _endpoint_yaml(e: dict[str, Any], indent: str) -> str:
    if e["graphql"]:
        return (f"{indent}- host: {e['host']}\n{indent}  port: {e['port']}\n{indent}  path: {e['graphql']}\n"
                f"{indent}  protocol: graphql\n{indent}  access: read-only\n{indent}  enforcement: enforce")
    rules = "\n".join(f'{indent}    - allow: {{method: {m}, path: "{p}"}}' for m, p in e["rules"])
    return (f"{indent}- host: {e['host']}\n{indent}  port: {e['port']}\n{indent}  protocol: rest\n"
            f"{indent}  enforcement: enforce\n{indent}  rules:\n{rules}")


def toolsets_profile(pack: Any) -> str:
    """The sre-toolsets provider profile: every built-in toolset that carries a credential (placeholders only)."""
    eps = [e for e in sandbox_toolset_endpoints(pack) if e["creds"]]
    if not eps:
        return ""
    creds = sorted({c for e in eps for c in e["creds"]})
    lines = ["# Managed by sre-core: credentials of the pack's built-in toolsets (holmes.builtin_toolsets). The sandbox",
             "# holds placeholders; the supervisor adds each real value only in its header, only on these endpoints.",
             "id: sre-toolsets", 'display_name: "SRE agent built-in data sources"', "category: other", "credentials:"]
    lines += [f"  - {{name: {env.lower().replace('_', '-')}, env_vars: [{env}], required: true, auth_style: {style}, "
              f"header_name: {header}}}" for env, style, header in creds]
    lines.append("endpoints:")
    lines += [_endpoint_yaml(e, "  ") for e in eps]
    lines.append('binaries: [{path: "/usr/local/bin/python3*"}, {path: "/venv/bin/python*"}]')
    return "\n".join(lines) + "\n"


def render(pack: Any, pack_dir: Path, eval_url: str | None = None) -> dict[str, str]:
    """{relative path: text} of every rendered file; with eval_url, the eval rendering (see values())."""
    v = values(pack, eval_url)
    product = [Path(f).name for f in pack["holmes"]["toolsets"]]
    if "core.yaml" in product or len(set(product)) != len(product):
        raise RenderError("holmes.toolsets: file names must be unique and not core.yaml")
    toolset_files = ["core.yaml", *product]
    base = SANDBOX_DIR if (pack["holmes"]["placement"] == "sandbox" and not eval_url) else CONFIG_DIR
    v["CUSTOM_TOOLSETS"] = "\n".join(f"  - {base}/holmes/toolsets/{f}" for f in toolset_files)
    bt = {} if eval_url else dict(pack["holmes"].get("builtin_toolsets") or {})   # an eval replays fixtures only
    v["BUILTIN_TOOLSETS"] = "".join(
        f"  {name}:\n    enabled: true\n    config: {json.dumps(_thaw(bt[name]['config']), sort_keys=True)}\n"
        for name in sorted(bt))
    files = {
        "holmes/config.yaml": _fill((TEMPLATES / "holmes" / "config.yaml").read_text(), v, "holmes/config.yaml"),
        "holmes/toolsets/core.yaml": _fill((TEMPLATES / "holmes" / "toolsets" / "core.yaml").read_text(), v, "core.yaml"),
        "holmes/model_list.yaml": (pack_dir / pack["holmes"]["model_list"]).read_text(),
    }
    for rel in pack["holmes"]["toolsets"]:          # the product's own toolsets may use the core's placeholders
        files[f"holmes/toolsets/{Path(rel).name}"] = _fill((pack_dir / rel).read_text(), v, rel)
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
    if (pack.get("flow") or {}).get("enabled") and not eval_url:       # the Temporal backbone's server config
        files["temporal/dynamicconfig.yaml"] = (TEMPLATES / "temporal" / "dynamicconfig.yaml").read_text()
    if pack["holmes"]["placement"] == "sandbox" and not eval_url:
        v["EXTRA_ENDPOINTS"] = "\n".join(filter(None, [_extra_endpoints(pack)] + [
            _endpoint_yaml(e, "      ") for e in sandbox_toolset_endpoints(pack) if not e["creds"]]))
        if toolsets_profile(pack):
            files["openshell/profile-toolsets.yaml"] = toolsets_profile(pack)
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
    _tree(h, pack_dir / pack["actions"]["catalog"], "catalog")
    return h.hexdigest()


def eval_ok(pack: Any, pack_dir: Path, last: dict | None) -> tuple[bool, str]:
    """The gate: the last full eval must match this checksum and reach the pack's pass rate (never below 0.8)."""
    if not isinstance(last, dict) or not last:
        return False, "no eval result: run the eval"
    if last.get("gate_sha") != gate_sha(pack, pack_dir):
        return False, "skills, prompts, toolsets, cases, the catalog or the model changed since the last eval"
    need = max(EVAL_FLOOR, float(pack["eval"]["min_pass_rate"]))
    rate = float(last.get("pass_rate") or 0)
    if rate < need:
        return False, f"the last eval passed {rate:.0%} of cases, below {need:.0%}"
    return True, f"eval passed {rate:.0%}"
