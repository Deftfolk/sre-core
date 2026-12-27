"""sre-core's pack loader, written for a real product: Deftfolk's v1 pack. Pure Python: no podman, no network."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PACK = ROOT / "tests" / "fixtures" / "deftfolk-pack.json"

from sre_core import pack as packs  # noqa: E402


def test_the_loader_takes_a_second_products_pack():
    pack = packs.load(PACK)
    assert pack["id"] == "deftfolk-sre" and pack["observer"]["pods"] == ("deftfolk", "deftfolk-sre")
    assert pack["routing"]["delegated_teams"] == ("crew",)


def test_the_core_has_no_actuator_catalog_or_signed_cards_any_more():
    # 3.0: remediation is HolmesGPT's own upstream tools; the bridge only answers its approval pause from chat
    import importlib.util
    for gone in ("sre_core.actuator", "sre_core.runner", "sre_core.cards", "sre_core.guards", "sre_core.executors",
                 "sre_core.proposals", "sre_core.flow", "sre_core.bridge.catalog", "sre_core.bridge.lib.approvals"):
        assert importlib.util.find_spec(gone) is None, gone
