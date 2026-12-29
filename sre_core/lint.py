"""Lint a product pack against the core (docs/PLAN.md C2). Offline: no live Prometheus, no containers.

  - every skill directory has a SKILL.md with `name:` (matching the directory) and `description:` front matter;
  - every alert rule in the pack's rules (and the core's) routes to a skill that exists (its `skill` annotation,
    else the pack's routing table, else the default skill);
  - every tool a skill names in backticks (`<tool>`) is a tool the rendered toolsets define, or a HolmesGPT
    built-in;
  - every rendered toolset command is GET-only curl with parameters outside quotes.

`python -m sre_core.lint PACK.json` prints the problems and exits 1 when there are any. Standard library only;
rule files are JSON (YAML rule files need PyYAML, used when installed).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from . import pack as packs
from . import render

BUILTIN_TOOLS = {"execute_prometheus_instant_query", "execute_prometheus_range_query", "get_metric_names",
                 "get_label_values", "get_all_labels", "get_series", "get_metric_metadata", "list_prometheus_rules",
                 "fetch_skill", "fetch_pod_logs", "kubernetes_jq_query", "kubernetes_tabular_query", "kubernetes_count",
                 "kubectl_top_pods", "kubectl_top_nodes", "run_kubectl_command"}   # upstream's kubernetes/* and remediation
_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
# Metric families the core itself exports (<metric_prefix>_<family>...): names, not tools.
METRIC_FAMILIES = ("container_", "pod_", "host_job_", "observer_", "sandbox_", "bridge_", "action_", "paging_")
# Metric families other components export (the OpenShell gateway, kube-state-metrics, the kubelet): names, not tools.
UPSTREAM_METRICS = ("openshell_server_", "kube_", "kubelet_", "alertmanager_", "prometheus_")   # upstream self-metrics


def skills(pack_dir: Path, pack: Any) -> dict[str, Path]:
    out = {}
    for base in (render.SKILLS, pack_dir / pack["paths"]["skills"]):
        for d in sorted(base.iterdir()) if base.is_dir() else []:
            if d.is_dir():
                out[d.name] = d / "SKILL.md"
    return out


def rule_groups(text: str) -> list[dict[str, Any]]:
    """A rule file's groups: JSON, or YAML when PyYAML is installed (none otherwise)."""
    try:
        data = json.loads(text)
    except ValueError:
        try:
            import yaml  # noqa: PLC0415 — optional
        except ImportError:
            return []
        data = yaml.safe_load(text)
    return [g for g in ((data or {}).get("groups", []) if isinstance(data, dict) else []) if isinstance(g, dict)]


def _load_rules(path: Path) -> list[dict[str, Any]]:
    return [r for g in rule_groups(path.read_text()) for r in (g.get("rules") or []) if isinstance(r, dict) and r.get("alert")]


def rules(pack_dir: Path, pack: Any) -> list[dict[str, Any]]:
    out = []
    for base in (render.CORE / "rules", pack_dir / pack["paths"]["rules"]):
        for f in sorted(base.glob("*")) if base.is_dir() else []:
            if f.suffix in (".json", ".yml", ".yaml") and "test" not in f.stem:
                out += _load_rules(f)
    return out


def route(alert: dict[str, Any], pack: Any) -> str:
    named = str((alert.get("annotations") or {}).get("skill") or "")
    if named:
        return named
    for regex, skill in pack["routing"].get("skill_by_alert", ()):
        if re.search(regex, str(alert.get("alert") or "")):
            return skill
    return pack["routing"].get("default_skill", "container-crashloop")


def check(pack_file: Path) -> list[str]:
    p: list[str] = []
    pack = packs.load(pack_file)
    pack_dir = Path(pack_file).parent
    known = skills(pack_dir, pack)
    files = render.render(pack, pack_dir)
    texts = {name: files.get(f"skills/{name}/SKILL.md") or (md.read_text() if md.is_file() else None)
             for name, md in known.items()}
    for name, text in texts.items():
        if text is None:
            p.append(f"skill {name}: no SKILL.md")
            continue
        m = _FRONT.match(text)
        front = dict(re.findall(r"^([a-z_]+):\s*(.+)$", m.group(1), re.M)) if m else {}
        if front.get("name") != name or not front.get("description"):
            p.append(f"skill {name}: front matter needs name: {name} and a description")
    for r in rules(pack_dir, pack):
        skill = route(r, pack)
        if skill not in known:
            p.append(f"alert {r['alert']}: routes to skill {skill}, which does not exist")
    tools = set(BUILTIN_TOOLS)
    for rel, text in files.items():
        if rel.startswith("holmes/toolsets/"):
            tools |= set(re.findall(r"^\s*- name:\s*([A-Za-z0-9_]+)\s*$", text, re.M))
            for cmd in re.findall(r"command: >-\n\s+(.+)", text):
                if not cmd.startswith(("curl -sS --fail-with-body", "curl -sf ")):
                    p.append(f"{rel}: a command that is not GET-only curl: {cmd[:60]}")
                elif re.search(r"\s-X\b|\s(-d|--data)\s", cmd) or any("{{" in q for q in cmd.split("'")[1::2]):
                    p.append(f"{rel}: a write flag or a quoted parameter: {cmd[:60]}")
    metric = pack["namespace"].get("metric_prefix", "sre") + "_"
    metric_families = tuple(metric + f for f in METRIC_FAMILIES)
    # a name the alert rules use in an expression is a metric, not a tool (a product's own metric families)
    rule_metrics = {m for r in rules(pack_dir, pack) for m in re.findall(r"[A-Za-z_:][A-Za-z0-9_:]*", str(r.get("expr") or ""))}
    prefixes = {x.split("_")[0] for x in tools}
    for name, text in texts.items():
        if text:
            for t in sorted(set(re.findall(r"`([a-z][a-z0-9_]{2,})(?:\s[^`]*)?`", text))):
                if "_" in t and t not in tools and t not in rule_metrics and not t.startswith(metric_families + UPSTREAM_METRICS) \
                        and not t.endswith(("_total", "_seconds", "_bytes")) and t.split("_")[0] in prefixes:
                    p.append(f"skill {name}: names tool `{t}`, which no toolset defines")
    return p


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print("usage: python -m sre_core.lint PACK.json", file=sys.stderr)
        return 2
    problems = check(Path(args[0]))
    for x in problems:
        print(x)
    print(f"lint: {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
