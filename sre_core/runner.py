"""The product-agnostic actuator (docs/PLAN.md A3): pack + catalog + secrets -> one cycle.

Composes the engine (actuator.py), the guards (guards.py), the cards (cards.py) and the executors (executors.py):

    approval (signed card, chat-server reaction) -> catalog: action, target, level -> loop breaker -> rate limits
    -> alert triggers: loop check + Alertmanager confirmation -> the action's product gates -> its executor

Every refusal and wait is recorded by the engine; postconditions are checked every cycle. Run it as
`python -m sre_core.actuator --pack PACK.json --secrets DIR --state DIR [--mode execute] [--once]`.

Secrets directory (0600 files, never in a repo): `actions_hmac_key` (the proposal signing key), `chat_token` (the
actuator's own chat bot token) and `ids.json` ({"approver_ids": [...], "decisions_channel_id": "..."} resolved at
install). Standard library only.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import actuator as engine
from . import cards, guards
from . import executors as ex
from . import pack as packs

TTL_MINUTES = 30


class IO:
    """The real world: subprocesses (no shell), JSON over HTTP, the clock."""

    def run(self, argv: list[str], timeout: float = 60, env: dict[str, str] | None = None, cwd: Path | None = None,
            input: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, cwd=cwd, input=input,
                              env={**os.environ, **(env or {})}, check=False)

    def http(self, method: str, url: str, token: str | None = None, body: Any = None,
             headers: dict[str, str] | None = None, timeout: float = 15) -> Any:
        h = {"Accept": "application/json", **(headers or {})}
        if token:
            h["Authorization"] = f"Bearer {token}"
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as r:     # noqa: S310 — product-configured URL
            raw = r.read()
        return json.loads(raw) if raw else None

    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.timezone.utc)

    def sleep(self, s: float) -> None:
        time.sleep(s)


def card_catalog(cat: guards.Catalog) -> cards.Catalog:
    """The cards view of a catalog file: each action takes exactly one param, `target`, which must be one of its
    named targets (a `*` target needs a product plugin validator)."""
    specs = {}
    for name, a in cat.actions.items():
        named = frozenset(t for t in a["targets"] if t != "*")

        def validate(action, params, conf, has_policy, named=named):
            if set(params) != {"target"} or not isinstance(params.get("target"), str):
                raise cards.PolicyError(f"{action} takes exactly one param: target")
            if params["target"] not in named:
                raise cards.PolicyError(f"{params['target']} is not a target of {action}")
            return {"target": params["target"]}

        summary = str(a.get("summary") or name.replace("_", " "))
        specs[name] = cards.ActionSpec(validate, lambda p, s=summary: f"{s}: `{(p.get('params') or {}).get('target')}`",
                                       a.get("emoji") or cards.DEFAULT_APPROVE_EMOJI)
    return cards.Catalog(specs, policy_source="catalog.json")


def cards_view(signer: cards.Signer, cc: cards.Catalog) -> SimpleNamespace:
    """The catalog module shape the engine takes (`cards`)."""
    return SimpleNamespace(ID_RE=cards.ID_RE, parse_ts=cards.parse_ts, stamp=cards.stamp, PROPOSAL_TTL_MINUTES=TTL_MINUTES,
                           DENY_EMOJI=cards.DENY_EMOJI, describe=cc.describe, approve_emoji=cc.approve_emoji,
                           verify_proposal=signer.verify_proposal, ACTIONS=cc.names)


@dataclass
class Runner:
    io: Any
    pack: Any
    pack_dir: Path
    state_dir: Path
    catalog: guards.Catalog
    registry: ex.Registry
    key: bytes
    ids: dict[str, Any]
    mode: str = "dry-run"
    limits: guards.Limits = guards.Limits()
    extra: dict[str, Any] = field(default_factory=dict)
    kill_switches: tuple[Path, ...] = ()        # any of these files present: the agent is off and nothing runs
    page: Any = None                            # page(text, root_post_id) -> post id: a critical post to approvers
    _mm: Any = None                             # the chat server's reader for run_if_approved (set by the flow worker)

    def __post_init__(self) -> None:
        self.signer = cards.Signer(self.pack["id"])
        self.cc = card_catalog(self.catalog)
        self.cards = cards_view(self.signer, self.cc)
        self.texts = engine.Texts(channel="#" + self.pack["mattermost"]["channels"]["decisions"],
                                  proposal_prop=self.pack["chat"]["proposal_prop"])
        self.cfg = {"approver_ids": list(self.ids.get("approver_ids") or []),
                    "decisions_channel_id": str(self.ids.get("decisions_channel_id") or ""), "mode": self.mode,
                    "actions": {}}

    def killed(self) -> str:
        """The kill switch that is present, or "" (CONTRACT.md section 3.5: kill switches absent)."""
        return next((str(k) for k in self.kill_switches if k.exists()), "")

    # state the guards keep next to the engine's ledger
    @property
    def guard_path(self) -> Path:
        return self.state_dir / "guards.json"

    def guard_state(self) -> dict[str, Any]:
        try:
            st = json.loads(self.guard_path.read_text())
        except FileNotFoundError:
            st = {}
        except ValueError as exc:
            raise engine.LedgerUnreadable(f"{self.guard_path}: not JSON") from exc
        st.setdefault("breakers", {})
        st.setdefault("watch", {})
        st.setdefault("pages", {})
        return st

    def save_guard_state(self, st: dict[str, Any]) -> None:
        save(self.guard_path, st)

    def records(self) -> list[dict[str, Any]]:
        try:
            lines = (self.state_dir / "audit.jsonl").read_text().splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def firing(self) -> list[dict[str, Any]]:
        return guards.alertmanager_firing(self.io.http, self.pack["integrations"]["alertmanager"]["url"],
                                          self.extra.get("alertmanager_headers"))

    def ctx(self) -> ex.Context:
        return ex.Context(self.io, self.pack, self.catalog, self.pack_dir, self.state_dir, self.mode, self.extra)

    # the product-agnostic check
    def check(self, pair, cfg, key, now, gates, mm):
        verdict, why, d = engine.approval(pair, cfg, key, now, mm, self.cards, self.texts)
        if verdict != "approved":
            return verdict, why, d
        if cards.expired(pair["proposal"], now):     # an approval is good only within its card's lifetime
            return "refuse", "the card's lifetime ended before every gate opened: nothing runs (propose again)", d
        stop = self.killed()
        if stop:                                    # checked after the approval, right before any other gate
            return "refuse", f"kill switch present ({stop}): the agent is switched off, nothing runs", d
        p = pair["proposal"]
        try:
            params = self.cc.validate(str(p.get("action")), p.get("params"))
        except cards.PolicyError as exc:
            return "refuse", str(exc), d
        action, target = p["action"], params["target"]
        level = self.catalog.level(action, target)
        if level not in guards.CEILING_LEVELS:
            return "refuse", f"{action} on {target} is {level or 'not in the catalog'}, not an approvable level", d
        if p.get("level") not in (None, level):
            return "refuse", f"the card says level {p.get('level')}, the catalog says {level}", d
        st = self.guard_state()
        why = guards.breaker(st, action, target) or guards.rate_limited(self.records(), action, target, now, self.limits)
        if why:
            return "refuse", why, d
        trig = p.get("trigger") or {}
        if trig.get("kind") == "alert":
            why = guards.loop_check(st, self.records(), action, target, trig.get("alertname", ""), now, self.limits)
            if why:
                self.save_guard_state(st)
                return "refuse", f"loop breaker: {why}", d
            try:
                why = guards.confirm(self.catalog, self.firing(), action, target, trig, now, self.limits)
            except RuntimeError as exc:
                return "wait", str(exc), d
            if why:
                return "refuse", why, d
        for name in self.catalog.actions[action].get("gates", []):
            gate = self.registry.gates.get(name)
            if gate is None:
                return "refuse", f"gate {name} is not registered (product plugin missing)", d
            ok, why = gate(self.ctx(), p)
            if not ok:
                return "wait", f"{name}: {why}", d
        return "execute", "gates open", d

    def execute(self, io, gates, cfg, state_dir, p, decided):
        kind = self.catalog.actions[p["action"]]["kind"]
        status, detail = self.registry.executors[kind](self.ctx(), p)
        if status == "executed" and (p.get("trigger") or {}).get("kind") == "alert":
            st = self.guard_state()
            card = (self.open_state().get(p["id"]) or {}).get("post_id", "")
            st["watch"][p["id"]] = {"proposal": p, "at": cards.stamp(self.io.now()), "post_id": card}
            self.save_guard_state(st)
        return status, detail

    def postconditions(self, now: dt.datetime) -> list[str]:
        """CONTRACT.md section 3.6: the alert resolves within the window, else the action is `failed`, approvers
        are paged in the card's thread, and nothing is retried. A page that cannot be posted is kept and retried
        every cycle until it is (the page, never the action)."""
        st = self.guard_state()
        report = []
        if st["watch"]:
            try:
                firing = self.firing()
            except RuntimeError:
                firing = None
            for pid, ok, w in (guards.postconditions(st["watch"], firing, now, self.limits) if firing is not None else []):
                p = w.get("proposal") or {"id": pid}
                if ok:
                    engine.audit(self.state_dir, "postcondition-ok", p, "the alert resolved", at=now)
                    report.append(f"{pid}: postcondition-ok")
                    continue
                st["pages"][pid] = {"root": w.get("post_id", ""), "text": self.postcondition_failed(p, now)}
                report.append(f"{pid}: postcondition-failed")
        for pid, pg in list(st["pages"].items()):
            try:
                ok = bool(self.page and self.page(pg["text"], pg.get("root", "")))
            except Exception:  # noqa: BLE001 — retried next cycle
                ok = False
            if ok:
                st["pages"].pop(pid)
                engine.audit(self.state_dir, "paged", {"id": pid}, "postcondition failure posted to approvers", at=now)
            else:
                report.append(f"PAGE-PENDING {pid}: the postcondition failure could not be posted; retrying")
        self.save_guard_state(st)
        return report

    def open_state(self) -> dict[str, Any]:
        try:
            return json.loads((self.state_dir / "open.json").read_text())
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise engine.LedgerUnreadable(f"{self.state_dir / 'open.json'}: not JSON") from exc

    def intake(self, requests: list[dict[str, Any]], post, ack=None) -> list[str]:
        """HolmesGPT's queued proposal requests (from the bridge): re-check, sign (the actuator is the only
        signer), post the card with the actuator's own bot, keep it open for the cycle.
        post(text, root, props) -> post id; the card carries the pack's proposal prop (the approval check needs it).
        ack(queue_ids) is told which requests are recorded (posted or refused), so the bridge's queue drops only
        those; a request whose card could not be posted stays queued and comes back next cycle. A request seen
        before (a replay after a crash) is acked without a second card."""
        report, st, now = [], self.open_state(), self.io.now()
        seen = self.queue_seen()
        done: list[str] = []
        for req in requests[:20]:
            qid = str(req.get("queue_id") or "")
            if qid and qid in seen:
                done.append(qid)
                continue
            res = self.sign_and_post(req, post)
            if res["status"] == "refused":
                report.append(f"proposal {req.get('action')} {req.get('target')}: refused — {res['why']}")
                if qid:
                    seen.append(qid)
                    done.append(qid)
                continue
            if res["status"] != "posted":
                report.append(f"proposal {res['proposal']['id']}: not posted (no card, nothing can approve it)")
                continue
            p, post_id = res["proposal"], res["post_id"]
            st[p["id"]] = {"proposal": p, "post_id": post_id}
            report.append(f"proposal {p['id']}: posted")
            if qid:
                seen.append(qid)
                done.append(qid)
            save(self.state_dir / "open.json", st)
            save(self.state_dir / "queue_seen.json", {"ids": seen[-500:]})
        save(self.state_dir / "open.json", st)
        save(self.state_dir / "queue_seen.json", {"ids": seen[-500:]})
        if ack and done:
            ack(done)
        return report

    def sign_and_post(self, req: dict[str, Any], post) -> dict[str, Any]:
        """One proposal request: re-check (kill switch, catalog ceiling, breaker, rate limit), sign, post its card.
        {"status": "posted", "proposal", "post_id"} | {"status": "refused", "why"} | {"status": "unposted", "proposal"}.
        Refusals and posted cards are audited."""
        now = self.io.now()
        action, target = str(req.get("action") or ""), str(req.get("target") or "")
        trig = {"kind": "alert", "alertname": str(req.get("alertname") or ""), "fingerprint": str(req.get("fingerprint") or "")}
        try:
            if self.killed():
                raise cards.PolicyError(f"kill switch present ({self.killed()}): no new proposals")
            level = self.catalog.level(action, target)
            if level not in guards.CEILING_LEVELS:
                raise cards.PolicyError(f"{action} on {target} is not approvable")
            why = guards.breaker(self.guard_state(), action, target) or \
                guards.rate_limited(self.records(), action, target, now, self.limits)
            if why:
                raise cards.PolicyError(why)
            p = cards.new_proposal(self.key, self.signer, self.cc, action, {"target": target},
                                   str(req.get("reason") or ""), None, cards.HOST_REQUESTER, now, TTL_MINUTES,
                                   level=level, trigger=trig)
        except cards.PolicyError as exc:
            engine.audit(self.state_dir, "proposal-refused", {"action": action, "params": {"target": target}},
                         str(exc), at=now)
            return {"status": "refused", "why": str(exc)}
        post_id = post(card_message(p, self.cc.describe, self.cc.approve_emoji), "",
                       {self.pack["chat"]["proposal_prop"]: p["id"]})
        if not engine.MM_ID.match(str(post_id or "")):
            return {"status": "unposted", "proposal": p}
        engine.audit(self.state_dir, "proposed", p, f"card {post_id}", at=now, post_id=post_id,
                     **({"request": str(req["request_id"]), "signed": p} if req.get("request_id") else {}))
        return {"status": "posted", "proposal": p, "post_id": post_id}

    def already_ran(self, pid: str) -> str:
        """The audit event that shows this proposal already started or finished, or "" (at most once, whatever asks)."""
        for rec in self.records():
            if pid and rec.get("id") == pid and rec.get("event") in ("started", "executed", "failed", "interrupted",
                                                                     "dry-run"):
                return str(rec.get("event"))
        return ""

    def run_if_approved(self, pair: dict[str, Any]) -> tuple[str, str]:
        """Check and run in one step: the whole execution-time check (signature, the approval re-read from the chat
        server, the card's lifetime, kill switch, catalog, breaker, rate limits, Alertmanager, gates) immediately
        before acting, and never a proposal the audit log shows already ran. The Temporal worker runs activities one
        at a time, so nothing interleaves between this check and the `started` record. What reaches it is never
        trusted: a forged or replayed request, or a reset workflow, cannot make an action run without an approval."""
        p = pair.get("proposal") or {}
        ran = self.already_ran(str(p.get("id") or ""))
        if ran:
            return "refused", f"refused: this proposal already ran ({ran}); an action runs at most once"
        verdict, why, d = self.check(pair, self.cfg, self.key, self.io.now(), None, self._mm)
        if verdict in ("pending", "wait"):
            return "wait", why
        if verdict != "execute":
            detail = f"refused at execution time: {why}"
            engine.audit(self.state_dir, "refused", p, detail, at=self.io.now())
            return "refused", detail
        return self.run_approved(p, d.by if d else "", cards.stamp(d.at) if d and d.at else "", watch=False)

    def run_approved(self, p: dict[str, Any], decided_by: str, decided_at: str = "", watch: bool = True) -> tuple[str, str]:
        """Run one approved action once: the kill switch again, `started` audited before acting, the executor,
        the outcome audited. Never retried; an executor exception is `failed`. watch=False when the caller (the
        Temporal Action workflow) checks the postcondition itself."""
        now = self.io.now()
        decided = {"decided_by": decided_by, "decided_at": decided_at}
        stop = self.killed()
        if stop:
            detail = f"refused at execution time: kill switch present ({stop}): the agent is switched off, nothing runs"
            engine.audit(self.state_dir, "refused", p, detail, at=now, **decided)
            return "refused", detail
        if self.mode == "dry-run":
            detail = f"DRY-RUN (catalog.json mode): all gates open; would {self.cc.describe(p)}"
            engine.audit(self.state_dir, "dry-run", p, detail, at=now, **decided)
            return "dry-run", detail
        engine.audit(self.state_dir, "started", p, "gates open", at=now, **decided)
        try:
            if watch:
                status, detail = self.execute(self.io, None, self.cfg, self.state_dir, p, decided)
            else:
                status, detail = self.registry.executors[self.catalog.actions[p["action"]]["kind"]](self.ctx(), p)
        except Exception as exc:  # noqa: BLE001 — record, never retry
            status, detail = "failed", f"actuator error: {type(exc).__name__}: {exc}"
        engine.audit(self.state_dir, status, p, detail, at=self.io.now(), **decided)
        return status, detail

    def still_firing(self, p: dict[str, Any]) -> bool | None:
        """The action's triggering alert is still firing (None: Alertmanager cannot be read)."""
        try:
            firing = self.firing()
        except RuntimeError:
            return None
        fp = (p.get("trigger") or {}).get("fingerprint")
        return any(a.get("fingerprint") == fp for a in firing)

    def postcondition_failed(self, p: dict[str, Any], now: dt.datetime) -> str:
        """Audit a failed postcondition (`postcondition-failed`, then `failed`) and return the page's text."""
        trig = p.get("trigger") or {}
        why = (f"the triggering alert {trig.get('alertname') or ''} is still firing "
               f"{self.limits.postcondition_minutes} min after the action; nothing is retried")
        engine.audit(self.state_dir, "postcondition-failed", p, why, at=now)
        engine.audit(self.state_dir, "failed", p, f"postcondition failed: {why}", at=now)
        what = self.cc.describe(p) if p.get("action") in self.cc.names else p.get("action")
        return (f"@channel :rotating_light: **Action failed its postcondition** (`{p.get('id')}`): {what} ran, "
                f"but {why}. Check the stack by hand.")

    def queue_seen(self) -> list[str]:
        """The bridge queue IDs already recorded (posted or refused), newest last."""
        try:
            return [str(x) for x in json.loads((self.state_dir / "queue_seen.json").read_text()).get("ids", [])]
        except FileNotFoundError:
            return []
        except ValueError as exc:
            raise engine.LedgerUnreadable(f"{self.state_dir / 'queue_seen.json'}: not JSON") from exc

    def cycle(self, bridge, mm) -> list[str]:
        report = engine.cycle(self.io, bridge=bridge, gates=None, cfg=self.cfg, key=self.key, state_dir=self.state_dir,
                              mm=mm, check=self.check, executor=self.execute, describe=self.cc.describe,
                              policy_source="catalog.json", save=save)
        return report + self.postconditions(self.io.now())


def card_message(p: dict[str, Any], describe, approve_emoji) -> str:
    """The card an approver reads; its first line and approve instruction are what the approval check verifies."""
    trig = p.get("trigger") or {}
    why = f"alert {trig.get('alertname')}" if trig.get("kind") == "alert" else "owner request"
    return (f":warning: **Action proposed:** {describe(p)}\n"
            f"Reason: {p.get('reason')}\nTrigger: {why} · level {p.get('level') or 'APPROVE'}\n"
            f"`{p['id']}` · expires {p['expires_at']}\n"
            f"**Approvers:** react :{approve_emoji(p['action'])}: to approve or :{cards.DENY_EMOJI}: to deny (a deny wins). "
            "The actuator re-checks every guard before it runs anything, once.")


def outcome_text(pid: Any, status: Any, detail: Any) -> str:
    """The outcome posted in a card's thread."""
    return f"**{status}** (`{pid}`)\n```\n{str(detail or '')[:1500]}\n```"


class LocalBridge:
    """The actuator's own open proposals (actuator-signed cards), in the engine's bridge shape: export() lists
    them, outcome() posts the result in the card's thread and retires it."""

    def __init__(self, runner_: "Runner", post) -> None:
        self.r, self.post = runner_, post

    def export(self) -> list[dict[str, Any]]:
        return [{"proposal": v["proposal"], "post_id": v["post_id"]} for v in self.r.open_state().values()]

    def outcome(self, o: dict[str, Any]) -> bool:
        st = self.r.open_state()
        rec = st.pop(o.get("id"), None)
        if rec:
            self.post(outcome_text(o.get("id"), o.get("status"), o.get("detail")), rec["post_id"], {})
            save(self.r.state_dir / "open.json", st)
        return True


def chat(r: Runner, secrets: Path, chat_url: str):
    """(mm, post): the actuator's own chat identity. mm reads posts and reactions for the approval check; post(text,
    root, props) posts in the decisions channel and returns the post id ("" when nothing was posted)."""
    tok = secrets / "actuator_chat_token"                               # written by chat setup (sre_core.chatops)
    token = (tok if tok.is_file() else secrets / "chat_token").read_text().strip()
    mm = engine.Mattermost(r.io, token, chat_url)
    channel = r.cfg["decisions_channel_id"]

    def post(text: str, root: str, props: dict) -> str:
        try:
            res = r.io.http("POST", f"{chat_url.rstrip('/')}/api/v4/posts", token,
                            {"channel_id": channel, "root_id": root, "message": text, "props": props}) or {}
        except Exception:  # noqa: BLE001 — "" means not posted; callers retry or report
            return ""
        return str(res.get("id") or "")
    return mm, post


def bridge_queue(r: Runner, container: str, script: str):
    """(take, ack) over the bridge's proposal queue.

    PROPOSAL_QUEUE_DIR reads that directory directly (the bridge and the actuator share it, and the actuator
    still has the only signing key). Otherwise the queue is taken through `podman exec`."""
    local = os.environ.get("PROPOSAL_QUEUE_DIR", "").strip()
    if local:
        directory = Path(local)

        def take_local() -> list[dict[str, Any]]:
            from . import proposals
            return proposals.take(directory)

        def ack_local(ids: list[str]) -> None:
            from . import proposals
            proposals.ack(directory, ids)
        return take_local, ack_local

    def take() -> list[dict[str, Any]]:
        out = r.io.run(["podman", "exec", container, "python", script, "--proposals-take"], timeout=60)
        try:
            queued = json.loads((out.stdout or "[]").strip().splitlines()[-1]) if out.returncode == 0 else []
        except (ValueError, IndexError):
            queued = []
        return [q for q in queued if isinstance(q, dict)]

    def ack(ids: list[str]) -> None:
        r.io.run(["podman", "exec", container, "python", script, "--proposals-ack", *ids], timeout=60)
    return take, ack


def save(path: Path, data: dict[str, Any]) -> None:
    """Atomic, private JSON write."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, sort_keys=True)
    os.replace(tmp, path)


def runner_extra(p: Any, pack_dir: Path, secrets: Path, registry: ex.Registry, catalog: guards.Catalog,
                 given: dict | None = None) -> dict[str, Any]:
    """What executors and guards need beyond the pack: the plugin's settings, the Alertmanager auth header (when
    the pack says Alertmanager needs auth: the same `alertmanager_basic_b64` secret the agent pod uses) and the
    OpenShell CLI. Fails at load, never mid-action: a catalog that uses `restart_workload` needs the deploy lock."""
    extra: dict[str, Any] = {**registry.settings, **(given or {})}
    am = p["integrations"]["alertmanager"]
    if am.get("auth") and "alertmanager_headers" not in extra:
        bearer_f = secrets / "alertmanager_bearer"
        bearer = bearer_f.read_text().strip() if bearer_f.is_file() else ""
        if bearer:
            extra["alertmanager_headers"] = {"Authorization": f"Bearer {bearer}"}
        else:
            f = secrets / "alertmanager_basic_b64"
            b64 = f.read_text().strip() if f.is_file() else ""
            if not b64:
                raise packs.PackError(f"integrations.alertmanager.auth is true but {f} is missing or empty")
            extra["alertmanager_headers"] = {"Authorization": f"Basic {b64}"}
    cli = packs.openshell_cli(p)                     # the same wrapper the observer uses (state-root relative)
    if cli and "openshell_cli" not in extra:
        extra["openshell_cli"] = cli
    if any(a["kind"] == "restart_workload" for a in catalog.actions.values()):
        missing = [k for k in ex.RESTART_WORKLOAD_SETTINGS if not extra.get(k)]
        if missing:
            raise guards.CatalogError(f"restart_workload needs {', '.join(missing)}: register them in the pack's "
                                      "plugin (registry.setting)")
    return extra


def from_files(pack_file: Path, secrets: Path, state: Path, mode: str, io=None, extra: dict | None = None,
               kill_switches: tuple[Path, ...] | None = None) -> Runner:
    """A Runner from the pack, its catalog and plugins, and the secrets directory.

    The kill switch defaults to `disabled` in the agent's config directory, the one the pack directory sits in and
    the bridge reads as its own (the install role's layout: <config>/sre-pack/pack.json, <config>/disabled)."""
    p = packs.load(pack_file)
    if p["schema"] != packs.SCHEMA_V2:
        raise packs.PackError("the actuator needs an sre-pack/v2 pack")
    pack_dir = Path(pack_file).parent
    registry = ex.builtin_registry()
    if "plugins" in p["actions"]:
        ex.load_plugins(pack_dir, p["actions"]["plugins"], registry)
    catalog = guards.load_catalog(pack_dir / p["actions"]["catalog"], frozenset(registry.executors))
    for name, a in catalog.actions.items():
        for g in a.get("gates", []):
            if g not in registry.gates:
                raise guards.CatalogError(f"actions.{name}.gates: {g} is not registered by the pack's plugins")
    key = (secrets / "actions_hmac_key").read_bytes().strip()
    ids = json.loads((secrets / "ids.json").read_text())
    extra = runner_extra(p, pack_dir, secrets, registry, catalog, extra)
    switches = tuple(kill_switches) if kill_switches is not None else (pack_dir.resolve().parent / "disabled",)
    return Runner(io or IO(), p, pack_dir, state, catalog, registry, key, ids, mode, extra=extra,
                  kill_switches=switches)
