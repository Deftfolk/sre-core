"""Lint (docs/PLAN.md C2) and the purity rule: the core names no product."""

from __future__ import annotations

import json
import re
import shutil
import sys

import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import lint  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"


def test_the_deftfolk_pack_lints_clean():
    assert lint.check(V2 / "pack.json") == []


def _copy(tmp_path):
    shutil.copytree(V2, tmp_path / "p")
    return tmp_path / "p"


def test_an_alert_routed_to_a_missing_skill_is_reported(tmp_path):
    d = _copy(tmp_path)
    rules = json.loads((d / "rules" / "sre.json").read_text())
    rules["groups"][0]["rules"][0]["annotations"]["skill"] = "no-such-skill"
    (d / "rules" / "sre.json").write_text(json.dumps(rules))
    assert any("routes to skill no-such-skill" in x for x in lint.check(d / "pack.json"))


def test_bad_skill_front_matter_and_unknown_tools_are_reported(tmp_path):
    d = _copy(tmp_path)
    (d / "skills" / "searxng-down" / "SKILL.md").write_text("---\nname: other\ndescription: x\n---\nUse `deftfolk_nope`.\n")
    problems = lint.check(d / "pack.json")
    assert any("front matter" in x for x in problems) and any("deftfolk_nope" in x for x in problems)


def test_a_write_command_in_a_product_toolset_is_reported(tmp_path):
    d = _copy(tmp_path)
    (d / "toolsets" / "deftfolk.yaml").write_text(
        "toolsets:\n  deftfolk/x:\n    tools:\n      - name: deftfolk_reset\n        command: >-\n          curl -sS --fail-with-body -X POST http://x/reset\n")
    assert any("write flag" in x for x in lint.check(d / "pack.json"))


# ── purity: nothing product-specific in the core (code, templates, prompts, skills, rules) ──────────────────

FORBIDDEN = re.compile(r"altoguarda|alt-infra|altinfra|alt-agi|alt_agi|alt-backend|alt-ui|rrbanda|alpaca|ALT-ORB|"
                       r"orb-worker|\b18[0-9]{3}\b|\b8090\b|#decisions", re.I)


def test_the_core_names_no_product():
    hits = []
    for base in ("sre_core", "templates", "skills", "rules"):
        for f in sorted((ROOT / base).rglob("*")) if (ROOT / base).exists() else []:
            if f.is_file() and f.suffix in (".py", ".yaml", ".yml", ".txt", ".md", ".json") and "__pycache__" not in f.parts:
                for i, line in enumerate(f.read_text().splitlines(), 1):
                    if FORBIDDEN.search(line):
                        hits.append(f"{f.relative_to(ROOT)}:{i}: {line.strip()[:80]}")
    assert not hits, "\n".join(hits)


@pytest.mark.skipif(sys.version_info < (3, 10), reason="sys.stdlib_module_names is 3.10+")
def test_the_core_imports_only_the_standard_library():
    import ast
    stdlib = set(sys.stdlib_module_names)
    for f in (ROOT / "sre_core").rglob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module] if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module else []
            for n in names:
                top = n.split(".")[0]
                # optional, imported where used: PyYAML for YAML rule files in lint and upstream chart output; PyJWT for the GitHub App token
                # (only with integrations.github enabled; the HolmesGPT base image ships it)
                optional = (top == "yaml" and f.name in ("lint.py", "upstream.py")) or (top == "jwt" and f.name == "github.py")
                assert top in stdlib or top == "sre_core" or optional, \
                    f"{f.relative_to(ROOT)} imports {n}"


def test_metrics_in_skills_are_not_mistaken_for_tools(tmp_path):
    # alt-infra (2026-12-29): upstream self-metrics and a product's own metric families were reported as missing tools
    d = _copy(tmp_path)
    rules = json.loads((d / "rules" / "sre.json").read_text())
    rules["groups"][0]["rules"].append({"alert": "DrillFailing", "expr": "deftfolk_restore_drill_ok == 0",
                                        "labels": {"severity": "warning"}, "annotations": {"skill": "searxng-down"}})
    (d / "rules" / "sre.json").write_text(json.dumps(rules))
    md = d / "skills" / "searxng-down" / "SKILL.md"
    md.write_text(md.read_text() + "\nCheck `alertmanager_receivers`, `prometheus_ready` and `deftfolk_restore_drill_ok`;"
                                   " then call `deftfolk_nonexistent_tool`.\n")
    problems = lint.check(d / "pack.json")
    assert problems == ["skill searxng-down: names tool `deftfolk_nonexistent_tool`, which no toolset defines"], problems
