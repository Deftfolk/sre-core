"""The bridge's view of the product's actions: the pack's catalog.json, the same rules and signer the actuator
uses (sre_core.runner.card_catalog), so the card the bridge posts and the record the actuator verifies agree.

Products may add lines to a card (a link, a note) through their plugins: `registry.card_line(action, fn)` where
fn(proposal) -> str. Standard library only.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .. import cards, guards, runner
from .. import executors as ex

EMOJI_GLYPH = {"white_check_mark": "✅", "x": "❌", "rewind": "⏪", "arrow_forward": "▶️", "octagonal_sign": "🛑",
               "double_vertical_bar": "⏸️", "warning": "⚠️"}


class CardRegistry(ex.Registry):
    """A plugin registry that also collects card lines (the bridge uses only those)."""

    def __init__(self) -> None:
        super().__init__()
        self.card_lines: dict[str, Any] = {}

    def card_line(self, action: str, fn) -> None:
        self.card_lines[action] = fn


def load(pack: Any, pack_dir: Path) -> SimpleNamespace:
    cat = guards.load_catalog(pack_dir / pack["actions"]["catalog"], kinds=None)
    reg = CardRegistry()
    if "plugins" in pack["actions"]:
        ex.load_plugins(pack_dir, pack["actions"]["plugins"], reg)
    cc = runner.card_catalog(cat)
    signer = cards.Signer(pack["id"])

    def new_proposal(key: bytes, action: str, params: dict, reason: str, issue: int | None, requested_by: str,
                     now: dt.datetime, level: str | None = None, trigger: dict | None = None) -> dict:
        return cards.new_proposal(key, signer, cc, action, params, reason, issue, requested_by, now,
                                  runner.TTL_MINUTES, level=level, trigger=trigger)

    def card_extra(p: dict) -> str:
        fn = reg.card_lines.get(str(p.get("action")))
        return str(fn(p)) if fn else ""

    return SimpleNamespace(
        ID_RE=cards.ID_RE, PolicyError=cards.PolicyError, HOST_REQUESTER=cards.HOST_REQUESTER,
        DEFAULT_APPROVE_EMOJI=cards.DEFAULT_APPROVE_EMOJI, DENY_EMOJI=cards.DENY_EMOJI, EMOJI_GLYPH=EMOJI_GLYPH,
        REACTION_EMOJI=cc.reaction_emoji(), ACTIONS=cc.names, PROPOSAL_TTL_MINUTES=runner.TTL_MINUTES,
        describe=cc.describe, approve_emoji=cc.approve_emoji, validate=cc.validate, expired=cards.expired,
        stamp=cards.stamp, parse_ts=cards.parse_ts, self_approval=cards.self_approval,
        verify_proposal=signer.verify_proposal, new_proposal=new_proposal, card_extra=card_extra, catalog=cat)
