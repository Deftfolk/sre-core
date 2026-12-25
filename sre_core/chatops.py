"""Chat setup for a product's SRE agent on Mattermost (docs/PLAN.md D1). Idempotent: every step reads first and
writes only what is missing, so a second run makes no writes.

From the pack (mattermost.team, mattermost.channels, chat.bots, chat.slash_trigger, people):
  - the channels exist (critical, decisions, engineering, conversation channels);
  - two bot accounts: the agent's (`chat.bots.sre`: posts investigations, conversations, cards in pod mode) and the
    actuator's (`chat.bots.actuator`: its own identity, the decisions channel only). Each must be a real bot with
    only the system_user role — a human account or an admin with that name is refused;
  - an incoming webhook for critical pages, owned by the agent's bot and LOCKED to the critical channel;
  - the slash command (POST to the bridge);
  - tokens and IDs written to the secrets directory (0600, never in a repo): sre_chat_token, actuator_chat_token,
    critical_webhook_url, slash_token, ids.json (approver, owner, operator, viewer account IDs; channel IDs).

`http(method, path, body=None) -> (status, json)` is the Mattermost REST API v4 as an admin (the install passes it).
Standard library only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

Http = Callable[..., tuple[int, Any]]


class ChatSetupError(RuntimeError):
    pass


def _write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.with_name(f".{path.name}.tmp"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(path.with_name(f".{path.name}.tmp"), path)


def check_bot_account(user: dict[str, Any], name: str) -> None:
    if not (user or {}).get("is_bot"):
        raise ChatSetupError(f"the Mattermost user `{name}` is not a bot account; rename or remove it first")
    extra = set(str(user.get("roles") or "").split()) - {"system_user"}
    if extra:
        raise ChatSetupError(f"the `{name}` bot has extra roles ({' '.join(sorted(extra))}); it may only be a system_user")


def setup(http: Http, pack: Any, secrets: Path, slash_url: str) -> list[str]:
    """Bring the product's chat objects to the pack's state. Returns what was written (empty on a re-run)."""
    did: list[str] = []
    mm, chat, people = pack["mattermost"], pack["chat"], pack["people"]

    st, team = http("GET", f"/teams/name/{mm['team']}")
    if st != 200:
        raise ChatSetupError(f"team {mm['team']} not found (create it first)")
    tid = team["id"]

    ch = mm["channels"]
    wanted = [(ch["critical"], "P"), (ch["decisions"], "P"), (ch["engineering"], "O"), *((c, "O") for c in ch["conversations"])]
    kinds: dict[str, str] = {}
    for name, kind in wanted:                            # one channel in several roles: private if any role is private
        kinds[name] = "P" if "P" in (kind, kinds.get(name)) else kind
    ids: dict[str, str] = {}
    for name, kind in kinds.items():
        st, c = http("GET", f"/teams/{tid}/channels/name/{name}")
        if st != 200:
            st, c = http("POST", "/channels", {"team_id": tid, "name": name, "display_name": name, "type": kind})
            if st not in (200, 201):
                raise ChatSetupError(f"cannot create channel {name} ({st})")
            did.append(f"channel {name} created")
        ids[name] = c["id"]

    def bot(username: str, description: str) -> str:
        st, u = http("GET", f"/users/username/{username}")
        if st != 200:
            st, b = http("POST", "/bots", {"username": username, "display_name": username, "description": description})
            if st not in (200, 201):
                raise ChatSetupError(f"cannot create bot {username} ({st})")
            did.append(f"bot {username} created")
            st, u = http("GET", f"/users/{b['user_id']}")
        check_bot_account(u, username)
        return u["id"]

    sre_id = bot(chat["bots"]["sre"], "SRE agent (investigate-only)")
    act_id = bot(chat["bots"]["actuator"], "SRE actuator (approved actions only)")

    def member(path: str, uid: str, label: str, body: dict) -> None:
        st, members = http("GET", path.replace("/members", f"/members/{uid}"))
        if st != 200:
            st, _ = http("POST", path, body)
            if st not in (200, 201):
                raise ChatSetupError(f"cannot add {label} ({st})")
            did.append(f"{label} added")

    for uid, name in ((sre_id, chat["bots"]["sre"]), (act_id, chat["bots"]["actuator"])):
        member(f"/teams/{tid}/members", uid, f"{name} to team {mm['team']}", {"team_id": tid, "user_id": uid})
    for cname in dict(wanted):
        member(f"/channels/{ids[cname]}/members", sre_id, f"{chat['bots']['sre']} to {cname}", {"user_id": sre_id})
    member(f"/channels/{ids[ch['decisions']]}/members", act_id, f"{chat['bots']['actuator']} to {ch['decisions']}",
           {"user_id": act_id})                              # the actuator posts and reads in the decisions channel only

    for uid, fname, desc in ((sre_id, "sre_chat_token", "sre agent"), (act_id, "actuator_chat_token", "sre actuator")):
        if not (secrets / fname).is_file():
            st, tok = http("POST", f"/users/{uid}/tokens", {"description": desc})
            if st not in (200, 201):
                raise ChatSetupError(f"cannot create a token for {desc} ({st})")
            _write_secret(secrets / fname, tok["token"] + "\n")
            did.append(f"{fname} written")

    st, hooks = http("GET", f"/hooks/incoming?team_id={tid}&per_page=200")
    hook = next((h for h in (hooks or []) if h.get("display_name") == "sre-critical"), None)
    if hook is None:
        st, hook = http("POST", "/hooks/incoming", {"channel_id": ids[ch["critical"]], "display_name": "sre-critical",
                                                    "description": "SRE critical pages", "user_id": sre_id,
                                                    "channel_locked": True})
        if st not in (200, 201):
            raise ChatSetupError(f"cannot create the critical webhook ({st})")
        did.append("critical webhook created")
    elif not hook.get("channel_locked") or hook.get("channel_id") != ids[ch["critical"]]:
        raise ChatSetupError("the sre-critical webhook exists but is not locked to the critical channel; fix or delete it")
    if not (secrets / "critical_webhook_url").is_file():
        _write_secret(secrets / "critical_webhook_url", f"/hooks/{hook['id']}\n")
        did.append("critical_webhook_url written")

    st, cmds = http("GET", f"/commands?team_id={tid}&custom_only=true")
    cmd = next((c for c in (cmds or []) if c.get("trigger") == chat["slash_trigger"]), None)
    if cmd is None:
        st, cmd = http("POST", "/commands", {"team_id": tid, "trigger": chat["slash_trigger"], "url": slash_url,
                                             "method": "P", "display_name": "SRE agent", "auto_complete": True,
                                             "auto_complete_desc": "ask the SRE agent (investigate-only)"})
        if st not in (200, 201):
            raise ChatSetupError(f"cannot create /{chat['slash_trigger']} ({st})")
        did.append(f"/{chat['slash_trigger']} created")
    elif cmd.get("url") != slash_url:
        raise ChatSetupError(f"/{chat['slash_trigger']} exists with another URL; fix or delete it")
    if not (secrets / "slash_token").is_file():
        _write_secret(secrets / "slash_token", f"{cmd['token']}\n")
        did.append("slash_token written")

    def account(username: str) -> str:
        st, u = http("GET", f"/users/username/{username}")
        if st != 200:
            raise ChatSetupError(f"person {username} has no Mattermost account")
        return u["id"]

    resolved = {"approver_ids": sorted(account(u) for u in people["approvers"]),
                "owner_ids": sorted(account(u) for u in people["owners"]),
                "operator_ids": sorted(account(u) for u in people["operators"]),
                "viewer_ids": sorted(account(u) for u in people["viewers"]),
                "decisions_channel_id": ids[ch["decisions"]], "critical_channel_id": ids[ch["critical"]],
                "sre_bot_id": sre_id, "actuator_bot_id": act_id}
    text = json.dumps(resolved, indent=1, sort_keys=True) + "\n"
    if not (secrets / "ids.json").is_file() or (secrets / "ids.json").read_text() != text:
        _write_secret(secrets / "ids.json", text)
        did.append("ids.json written")
    return did
