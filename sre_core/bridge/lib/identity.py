"""Who may ask agents: owners and operators by Mattermost account ID (decision D7; the IDs are
resolved at deploy and read from cfg)."""

from __future__ import annotations

from typing import Any

from . import config as cfg


def allowed(user_id: Any) -> bool:
    """May this account ask agents? Only an owner's or operator's exact account ID."""
    uid = str(user_id or "")
    return bool(cfg.MM_ID.match(uid)) and uid in cfg.ALLOWED_IDS
