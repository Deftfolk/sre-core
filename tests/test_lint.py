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
                # optional, imported where used: PyYAML for YAML rule files in lint; PyJWT for the GitHub App token
                # (only with integrations.github enabled; the HolmesGPT base image ships it)
                optional = (top == "yaml" and f.name == "lint.py") or (top == "jwt" and f.name == "github.py")
                # the Temporal backbone, and only it (AGENTS.md; docs/BUILD-VS-ADOPT.md section 7)
                flow = top == "temporalio" and (ROOT / "sre_core" / "flow") in f.parents
                assert top in stdlib or top == "sre_core" or optional or flow, \
                    f"{f.relative_to(ROOT)} imports {n}"


def test_nothing_outside_the_flow_package_imports_it():
    """The approval check, signing, guards, catalog and pack must work without temporalio: no module outside
    sre_core/flow/ imports the flow package or the SDK, so they load and pass their tests without either."""
    import ast
    for f in (ROOT / "sre_core").rglob("*.py"):
        if (ROOT / "sre_core" / "flow") in f.parents:
            continue
        for node in ast.walk(ast.parse(f.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [("." * node.level) + (node.module or "")] if isinstance(node, ast.ImportFrom) else []
            for n in names:
                assert not n.startswith("temporalio") and "flow" not in n.split("."), f"{f.relative_to(ROOT)} imports {n}"
