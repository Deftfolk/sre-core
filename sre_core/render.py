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


def sandbox_toolset_endpoints(pack: Any) -> list[dict[str, Any]]:
    """Where the sandboxed HolmesGPT connects for its data sources (pack.source_endpoints)."""
    return pack_mod.source_endpoints(pack)


def _endpoint_yaml(e: dict[str, Any], indent: str) -> str:
    if e["graphql"]:
        return (f"{indent}- host: {e['host']}\n{indent}  port: {e['port']}\n{indent}  path: {e['graphql']}\n"
                f"{indent}  protocol: graphql\n{indent}  access: read-only\n{indent}  enforcement: enforce")
    rules = "\n".join(f'{indent}    - allow: {{method: {m}, path: "{p}"}}' for m, p in e["rules"])
    return (f"{indent}- host: {e['host']}\n{indent}  port: {e['port']}\n{indent}  protocol: rest\n"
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
        if e["creds"] or not e["name"].startswith("egress-"):
            continue
        bins = "\n".join(f'      - {{path: "{b}"}}' for b in e["binaries"])
        out.append(f"  sre-{e['name']}:\n    endpoints:\n{_endpoint_yaml(e, '      ')}\n    binaries:\n{bins}")
    return "\n".join(out)


# The eval replays frozen fixtures: no data source but the fixtures observer may answer, so every built-in that could
# reach something real is off there (the runner also sets ENABLED_BY_DEFAULT_TOOLSETS="").
EVAL_OFF = ("bash", "internet", "connectivity_check", "robusta", "kubernetes/core", "kubernetes/logs",
            "kubernetes/live-metrics", "kubernetes/kube-prometheus-stack", "helm/core", "openshift/core",
            "openshift/logs", "openshift/security", "openshift/live-metrics", "docker/core")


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
    product = [Path(f).name for f in pack["holmes"]["toolsets"]]
    if "core.yaml" in product or len(set(product)) != len(product):
        raise RenderError("holmes.toolsets: file names must be unique and not core.yaml")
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
        v["KNOWN_ENDPOINTS"] = "\n".join(_endpoint_yaml(e, "      ") for e in sandbox_toolset_endpoints(pack)
                                          if not e["creds"] and not e["name"].startswith("egress-"))
        v["EGRESS_POLICIES"] = _egress_policies(pack)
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
