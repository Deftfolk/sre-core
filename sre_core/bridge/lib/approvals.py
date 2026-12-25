"""Guarded actions, bridge side (Step 8, decision D6): request and mirror only.

The bridge signs a proposal (integrity: the actuator re-checks the allow-list and the signature)
and posts it to the decisions channel as the bot, with the pack's proposal prop. Approval is a reaction by
an approver account: the host ops-actuator reads the reactions itself from the Mattermost API
(post props id match, post author = the bot, edit_at == 0, reaction user_id in its approver IDs,
reaction after the post's create_at). The bridge's `bridge_decision` is a mirror for people and
the digest; it is never an approval. The bridge holds no decision key and never edits the post."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .. import prompting as pr

from . import common, github, paging, store
from . import config as cfg


class _Acts:
    """The product's actions (pack catalog), read when used: tests and the bridge set cfg.CARDS once."""

    def __getattr__(self, name):
        return getattr(cfg.cards(), name)


acts = _Acts()

ACTIONS_KEEP_DAYS = 30
ACTIONS_EXPORT_DAYS = 2                # the actuator's longest execution deadline is shorter
PROPOSAL_PROP = cfg.PROPOSAL_PROP     # the pack's chat.proposal_prop (the actuator checks the same prop)
# Which reaction approves which action lives in ops_actions (one place, shared with the actuator):
# ✅ approves everything except a rollback, which needs ⏪ (:rewind:); ❌ denies every action.
DENY_EMOJI = acts.DENY_EMOJI
PROPOSAL_EMOJI = acts.REACTION_EMOJI
HOST_REQUESTER = acts.HOST_REQUESTER   # every --actions-propose comes from the host (actuator CLI, reconciler)
OUTCOMES = ("executed", "failed", "refused", "dry-run", "interrupted")
APPROVED_OUTCOMES = ("executed", "failed", "dry-run", "interrupted")   # only after a verified approval


def actions_on() -> bool:
    """Every piece the flow needs: the proposal key, approver account IDs and the bot (it posts the
    proposal and reads reactions). Missing any one keeps the feature off (fail closed)."""
    return bool(cfg.ACTIONS_KEY and cfg.APPROVER_IDS and cfg.MM_URL and cfg.MM_BOT_TOKEN)


@contextlib.contextmanager
def actions_locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def load_actions(path: Path) -> dict[str, Any]:
    """actions.json; unparseable → moved aside and PolicyError (fail closed: nothing is proposed,
    exported or recorded on top of state that could not be read)."""
    try:
        st = store.read_json(path)
    except store.CorruptState as exc:
        raise acts.PolicyError(f"{exc} was unreadable (moved aside); refusing this request") from None
    if not isinstance(st.get("proposals"), dict):
        st["proposals"] = {}
    return st


class Actions:
    """Proposals, mirrored reactions, the export for the host actuator and its outcomes."""

    def __init__(self, path: Path, *, post=None, http=None, gh_factory=None, clock=None, spawn=None) -> None:
        self.path = path
        self.post = post or (lambda *a: common.post_json(*a))
        self.http = http or common.http_json
        self.gh_factory = gh_factory or (lambda: github.GitHub(github.app_token))
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, name="actions-gh", daemon=True).start())

    # state
    def _save(self, st: dict[str, Any]) -> None:
        cutoff = acts.stamp(self.clock() - dt.timedelta(days=ACTIONS_KEEP_DAYS))
        st["proposals"] = {k: v for k, v in st["proposals"].items()
                           if isinstance(v, dict) and (v.get("proposal") or {}).get("created_at", "") >= cutoff}
        store.save_state(self.path, st)

    def _issue_comment(self, issue: Any, body: str) -> None:
        if not isinstance(issue, int) or isinstance(issue, bool):
            return
        try:
            self.gh_factory().comment(issue, body)
        except Exception as exc:  # noqa: BLE001 — the issue mirrors; Mattermost + the actuator log are kept
            common.log(f"actions: issue #{issue} comment failed: {getattr(exc, 'code', type(exc).__name__)}")

    def _mm(self, method: str, path: str, body: Any = None) -> Any:
        return self.http(method, f"{cfg.MM_URL}/api/v4{path}", cfg.MM_BOT_TOKEN, body)

    def _thread_reply(self, channel_id: str, root_id: str, text: str) -> bool:
        if not (cfg.MM_URL and cfg.MM_BOT_TOKEN and cfg.MM_ID.match(channel_id or "") and cfg.MM_ID.match(root_id or "")):
            return False
        try:
            self.post(f"{cfg.MM_URL}/api/v4/posts", {"channel_id": channel_id, "root_id": root_id,
                                                 "message": common.chat_safe(text)}, cfg.MM_BOT_TOKEN)
            return True
        except Exception as exc:  # noqa: BLE001 — chat mirrors
            common.log(f"actions: thread reply failed: {getattr(exc, 'code', type(exc).__name__)}")
            return False

    # propose (host → bridge through `podman exec`)
    @staticmethod
    def how_to_decide(action: str) -> str:
        """Exactly which reaction approves this action (and that no other one does)."""
        ok = acts.approve_emoji(action)
        not_ok = "" if ok == acts.DEFAULT_APPROVE_EMOJI else \
            f" :{acts.DEFAULT_APPROVE_EMOJI}: does NOT approve a {action.replace('_', ' ')}."
        return f"react :{ok}: to approve or :{DENY_EMOJI}: to deny (a deny wins).{not_ok}"

    @staticmethod
    def message(p: dict[str, Any], origin: str = "") -> str:
        issue = f" · issue {github.issue_link('#' + str(p['issue']), p['issue'])}" if p.get("issue") else ""
        via = f" (via {origin})" if origin and origin != p["requested_by"] else ""
        extra = acts.card_extra(p)                          # a product's own card line (pack plugins)
        spec = f"{extra}\n" if extra else ""
        return (f":warning: **Action proposed:** {acts.describe(p)}\n{spec}"
                f"Reason: {common.chat_safe(p['reason'], 500)}\n"
                f"Requested by `{p['requested_by']}`{via} · `{p['id']}` · expires {p['expires_at']}{issue}\n"
                f"**Approvers:** {Actions.how_to_decide(p['action'])} "
                "The host ops-actuator checks the reaction with Mattermost itself, re-checks every gate and "
                "runs it once. This post is never edited: updates follow in the thread.")

    def decisions_channel(self) -> str:
        ch = self._mm("GET", f"/teams/name/{urllib.parse.quote(cfg.TEAM)}/channels/name/{urllib.parse.quote(cfg.DECISIONS_CHANNEL)}") or {}
        cid = str(ch.get("id") or "")
        if not cfg.MM_ID.match(cid):
            raise acts.PolicyError(f"channel #{cfg.DECISIONS_CHANNEL} not found for the bot")
        return cid

    def propose(self, req: dict[str, Any]) -> dict[str, Any]:
        if not actions_on():
            raise acts.PolicyError("guarded actions are off (ACTIONS_HMAC_KEY/ACTIONS_APPROVER_IDS/bot token)")
        if (cfg.CONFIG_DIR / "disabled").exists():
            raise acts.PolicyError("kill switch present: no action proposals")
        now = self.clock()
        origin = re.sub(r"[^a-z0-9-]", "", str(req.get("requested_by") or "").lower())[:40]
        p = acts.new_proposal(cfg.ACTIONS_KEY, str(req.get("action") or ""), req.get("params"), str(req.get("reason") or ""),
                              req.get("issue"), HOST_REQUESTER, now)
        with actions_locked(self.path):
            st = load_actions(self.path)
            for rec in st["proposals"].values():      # one open proposal per identical request
                q = rec.get("proposal") or {}
                if (q.get("action"), q.get("params")) == (p["action"], p["params"]) and rec.get("post_id") \
                        and not rec.get("outcome") and not acts.expired(q, now):
                    return {"id": q["id"], "expires_at": q["expires_at"], "posted": False, "duplicate": True}
            st["proposals"][p["id"]] = {"proposal": p, "origin": origin}
            self._save(st)
        post_id = channel_id = ""
        try:
            channel_id = self.decisions_channel()
            res = self._mm("POST", "/posts", {"channel_id": channel_id, "message": self.message(p, origin),
                                              "props": {PROPOSAL_PROP: p["id"]}}) or {}
            post_id = str(res.get("id") or "")
        except Exception as exc:  # noqa: BLE001 — an unposted proposal can never be approved: say so
            common.log(f"actions: proposal {p['id']} not posted: {getattr(exc, 'code', type(exc).__name__)}")
        if cfg.MM_ID.match(post_id):
            with actions_locked(self.path):
                st = load_actions(self.path)
                rec = st["proposals"].get(p["id"]) or {"proposal": p}
                rec.update(post_id=post_id, channel_id=channel_id, posted_at=acts.stamp(self.clock()))
                st["proposals"][p["id"]] = rec
                self._save(st)
        posted = bool(cfg.MM_ID.match(post_id))
        if posted:
            self._issue_comment(p.get("issue"), f"**Action proposed** (`{p['id']}`): {acts.describe(p)}\n\n"
                                f"Reason: {common.neutralise(p['reason'])}\n\nRequested by `{p['requested_by']}`. An approver "
                                f"decides in Mattermost `#{cfg.DECISIONS_CHANNEL}` (react "
                                f"{acts.EMOJI_GLYPH[acts.approve_emoji(p['action'])]} approve / ❌ deny) before "
                                f"{p['expires_at']}. Nothing runs without that approval.")
        common.log(f"actions: proposed {p['id']} {p['action']} (posted={posted})")
        return {"id": p["id"], "expires_at": p["expires_at"], "posted": posted}

    # reactions (Mattermost WebSocket → bridge): mirrored, advisory
    def on_reaction(self, post: dict[str, Any], user_id: str, emoji: str, at_ms: int, *, bot_id: str,
                    removed: bool = False, username: str = "") -> str:
        props = post.get("props") if isinstance(post.get("props"), dict) else {}
        pid, post_id = str(props.get(PROPOSAL_PROP) or ""), str(post.get("id") or "")
        if not acts.ID_RE.match(pid) or not bot_id or post.get("user_id") != bot_id or int(post.get("edit_at") or 0):
            return "not-a-proposal"                     # only the bot's own, unedited proposal posts
        who = pr.clean_username(username) or user_id
        with actions_locked(self.path):
            st = load_actions(self.path)
            rec = st["proposals"].get(pid)
            if not rec or rec.get("post_id") != post_id or not acts.verify_proposal(cfg.ACTIONS_KEY, rec.get("proposal") or {}):
                common.log(f"actions: reaction on {pid} ignored: unknown proposal, other post or bad signature")
                return "unknown"
            p = rec["proposal"]
            if user_id not in cfg.APPROVER_IDS:
                common.log(f"actions: reaction on {pid} by a non-approver account ignored")
                return "not-approver"
            if rec.get("outcome"):
                return "decided"
            # the action's own approve emoji (ops_actions.APPROVE_EMOJI) or the deny emoji; anything
            # else decides nothing: a ✅ on a rollback card is answered, never mirrored as an approval
            # (the actuator reads the same table from Mattermost itself)
            ok_emoji = acts.approve_emoji(p["action"])
            decision = "approve" if emoji == ok_emoji else "deny" if emoji == DENY_EMOJI else ""
            mine = rec.get("bridge_decision") or {}
            if not decision:
                if removed or emoji not in acts.REACTION_EMOJI:
                    return "ignored"
                outcome = "wrong-emoji"
                text = (f":no_entry: @{who}: :{emoji}: does not approve a {p['action'].replace('_', ' ')}; nothing "
                        f"will run. To approve it, react :{ok_emoji}: ({acts.EMOJI_GLYPH[ok_emoji]}).")
            elif removed:
                if mine.get("user_id") != user_id or mine.get("decision") != decision:
                    return "ignored"
                rec.pop("bridge_decision", None)
                self._save(st)
                outcome, text = "withdrawn", f":leftwards_arrow_with_hook: @{who} withdrew their {decision}."
            else:
                at = dt.datetime.fromtimestamp(at_ms / 1000, dt.timezone.utc) if at_ms > 0 else self.clock()
                if acts.expired(p, at):
                    outcome, text = "expired", f":hourglass: Reaction by @{who} came after the expiry ({p['expires_at']}): nothing runs."
                elif acts.self_approval(p, user_id, cfg.APPROVER_IDS):
                    outcome, text = "two-person", f":no_entry: Two-person rule: @{who} requested this; another approver must decide."
                elif mine.get("decision") == "deny" or mine.get("decision") == decision:
                    return "already"
                else:
                    rec["bridge_decision"] = {"decision": decision, "user_id": user_id, "username": who,
                                              "at": acts.stamp(at), "emoji": emoji}
                    self._save(st)
                    outcome = decision
                    text = (f":{ok_emoji}: Approved by @{who} at {acts.stamp(at)}: {acts.describe(p)}. The host "
                            "ops-actuator verifies this reaction with Mattermost, re-checks every gate and runs it "
                            "once; the outcome follows here." if decision == "approve"
                            else f":no_entry_sign: Denied by @{who} at {acts.stamp(at)}: nothing will run.")
            channel_id = str(rec.get("channel_id") or post.get("channel_id") or "")
        common.log(f"actions: reaction :{emoji}: on {pid} by {who}: {outcome}")
        self._thread_reply(channel_id, post_id, text)
        if outcome in ("approve", "deny"):
            verb = "approved" if outcome == "approve" else "denied"
            self.spawn(lambda: self._issue_comment(p.get("issue"), f"**Action {verb}** (`{pid}`) by `{who}` "
                                                                   f"(Mattermost reaction): {acts.describe(p)}."))
        return outcome

    # export / outcome (host actuator, through `podman exec`)
    def export(self) -> list[dict[str, Any]]:
        """Every posted proposal without an outcome from the last ACTIONS_EXPORT_DAYS. The actuator
        decides from Mattermost's reactions, not from `bridge_decision` (a mirror, may be absent)."""
        cutoff = acts.stamp(self.clock() - dt.timedelta(days=ACTIONS_EXPORT_DAYS))
        with actions_locked(self.path):
            st = load_actions(self.path)
        return [{"proposal": r["proposal"], "post_id": r["post_id"], "channel_id": r.get("channel_id", ""),
                 "posted_at": r.get("posted_at", ""), "bridge_decision": r.get("bridge_decision")}
                for _, r in sorted(st["proposals"].items())
                if isinstance(r, dict) and isinstance(r.get("proposal"), dict) and cfg.MM_ID.match(str(r.get("post_id") or ""))
                and not r.get("outcome") and r["proposal"].get("created_at", "") >= cutoff]

    def outcome(self, o: dict[str, Any]) -> bool:
        pid, status = str(o.get("id") or ""), str(o.get("status") or "")
        if not acts.ID_RE.match(pid) or status not in OUTCOMES:
            raise acts.PolicyError("outcome needs an action id and a known status")
        approved_by = str(o.get("approved_by") or "")
        if status in APPROVED_OUTCOMES and approved_by not in cfg.APPROVER_IDS:
            raise acts.PolicyError(f"outcome {status} needs approved_by = the approver's account ID")
        detail = str(o.get("detail") or "")[:3000]
        with actions_locked(self.path):
            st = load_actions(self.path)
            rec = st["proposals"].get(pid)
            if not rec:
                raise acts.PolicyError(f"unknown proposal {pid}")
            if rec.get("outcome"):
                return True                          # idempotent: already recorded
            rec["outcome"] = {"status": status, "detail": detail, "at": acts.stamp(self.clock()),
                              **({"approved_by": approved_by} if approved_by else {})}
            self._save(st)
        p = rec["proposal"]
        icon = {"executed": ":white_check_mark:", "dry-run": ":test_tube:"}.get(status, ":x:")
        text = f"{icon} **Action {status}** (`{pid}`): {acts.describe(p)}\n{detail}"
        if not self._thread_reply(str(rec.get("channel_id") or ""), str(rec.get("post_id") or ""), text):
            paging.chat_post(common.chat_safe(text), post=self.post, silent=False)   # a decision outcome
        self._issue_comment(p.get("issue"), f"**Action {status}** (`{pid}`): {acts.describe(p)}\n\n"
                                            f"```\n{common.neutralise(detail)}\n```\n_{cfg.AGENT_LABEL}: actuator (host)._")
        return True


def actions_cli(mode: str, stdin=None, stdout=None, actions: Actions | None = None) -> int:
    """--actions-propose | --actions-export | --actions-outcome: JSON in (stdin), JSON out (stdout)."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    a = actions or Actions(cfg.DATA_DIR / cfg.ACTIONS_STATE)
    try:
        with contextlib.redirect_stdout(sys.stderr):    # log lines must not corrupt the JSON reply
            if mode == "export":
                out: Any = a.export()
            else:
                req = json.loads(stdin.read(65_536) or "{}")
                if not isinstance(req, dict):
                    raise acts.PolicyError("expected a JSON object")
                out = a.propose(req) if mode == "propose" else {"recorded": a.outcome(req)}
    except (acts.PolicyError, ValueError) as exc:
        stdout.write(json.dumps({"error": str(exc)}) + "\n")
        return 2
    stdout.write(json.dumps(out) + "\n")
    return 0
