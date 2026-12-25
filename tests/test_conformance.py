"""The conformance check products run against their own pack (docs/PLAN.md F3)."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import conformance  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"


def test_the_deftfolk_pack_conforms():
    assert conformance.check(V2 / "pack.json") == []
    assert conformance.main([str(V2 / "pack.json")]) == 0


def test_a_catalog_above_the_ceiling_or_with_an_unknown_executor_does_not_conform(tmp_path):
    shutil.copytree(V2, tmp_path / "p")
    (tmp_path / "p" / "catalog.json").write_text(json.dumps({"actions": {"drop_db": {"kind": "sql", "targets": {
        "postgres": {"level": "AUTO-NOTIFY"}}}}}))
    problems = conformance.check(tmp_path / "p" / "pack.json")
    assert any("not an executor" in x for x in problems) and any("ceiling" in x for x in problems)


def test_a_v1_pack_cannot_run_the_agent():
    assert conformance.check(ROOT / "tests" / "fixtures" / "deftfolk-pack.json") == ["the pack must be sre-pack/v2 to run the agent"]
