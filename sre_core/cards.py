"""SRE core: guarded-action cards. Product-agnostic (README.md).

A product describes its actions as a Catalog (one validator and one describer per action, the approve
reaction of each) and gets, from here: the proposal and decision records, their HMAC signatures (domain
`<product>-action-proposal-v1`), the id, time and requester rules, the two-person rule, and three reusable
parameter validators (restart a workload, a fixed control parameter, re-pin image digests).

Signatures prove integrity (what was proposed is what runs), never approval; approval is an approver's
reaction, verified by the actuator with the chat server itself. Standard library only.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable

ID_RE = re.compile(r"^act-[0-9a-f]{16}$")
SIG_RE = re.compile(r"^[0-9a-f]{64}$")
REF_RE = re.compile(r"^([a-z0-9.-]+(?::[0-9]+)?/[a-z0-9._/-]+)@sha256:[0-9a-f]{64}$")
# Who triggered a proposal: a chat account ID (26 chars), or HOST_REQUESTER for the host CLI / a host job,
# which is never a person and never an approver.
HOST_REQUESTER = "host-cli"
REQUESTERS = re.compile(rf"^(?:{HOST_REQUESTER}|[a-z0-9]{{26}})$")
PROPOSAL_FIELDS = ("id", "action", "params", "reason", "issue", "created_at", "expires_at", "requested_by")
# Record schema 1.1: signed only when present, so a 1.0 record (without them) keeps its exact signature, and a 1.1
# record with a field removed no longer verifies.
OPTIONAL_PROPOSAL_FIELDS = ("level", "trigger")
TRIGGER_KINDS = ("alert", "owner")
DECISION_FIELDS = ("id", "proposal_sig", "decision", "decided_by", "decided_by_id", "decided_at",
                   "post_id", "channel_id")

DEFAULT_APPROVE_EMOJI, DENY_EMOJI = "white_check_mark", "x"


class PolicyError(ValueError):
    """The requested action or its parameters are not allowed."""


# ── records and signatures ───────────────────────────────────────────────────────────────────────────

def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def mac(key: bytes, domain: bytes, obj: Any) -> str:
    return hmac.new(key, domain + canonical(obj), hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class Signer:
    """Signs and verifies one product's records; the domain separates products and record kinds."""
    product: str

    @property
    def proposal_domain(self) -> bytes:
        return f"{self.product}-action-proposal-v1\n".encode()

    @property
    def decision_domain(self) -> bytes:
        return f"{self.product}-action-decision-v1\n".encode()

    def sign_proposal(self, key: bytes, p: dict[str, Any]) -> str:
        fields = PROPOSAL_FIELDS + tuple(k for k in OPTIONAL_PROPOSAL_FIELDS if k in p)
        return mac(key, self.proposal_domain, {k: p.get(k) for k in fields})

    def verify_proposal(self, key: bytes, p: dict[str, Any]) -> bool:
        sig = str(p.get("sig") or "")
        return bool(key) and bool(SIG_RE.match(sig)) and hmac.compare_digest(self.sign_proposal(key, p), sig)

    def sign_decision(self, key: bytes, d: dict[str, Any]) -> str:
        return mac(key, self.decision_domain, {k: d.get(k) for k in DECISION_FIELDS})

    def verify_decision(self, key: bytes, proposal: dict[str, Any], d: dict[str, Any]) -> bool:
        sig = str(d.get("sig") or "")
        return (bool(key) and bool(SIG_RE.match(sig)) and d.get("id") == proposal.get("id")
                and hmac.compare_digest(str(d.get("proposal_sig") or ""), str(proposal.get("sig") or ""))
                and hmac.compare_digest(self.sign_decision(key, d), sig))


def stamp(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s: str) -> dt.datetime:
    return dt.datetime.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def expired(p: dict[str, Any], now: dt.datetime) -> bool:
    try:
        return now >= parse_ts(p["expires_at"])
    except (KeyError, ValueError):
        return True


def repo_of(ref: str) -> str:
    m = REF_RE.match(ref or "")
    return m.group(1) if m else ""


def short(ref: str) -> str:
    return ref.rsplit("@sha256:", 1)[-1][:12] if "@sha256:" in ref else ref


def self_approval(proposal: dict[str, Any], approver_id: str, approver_ids: Any) -> bool:
    """Two-person rule, by account ID: once there are 2+ approvers, the account that requested an action
    cannot approve it. With one approver it cannot apply. HOST_REQUESTER is never an account."""
    requester = str(proposal.get("requested_by") or "")
    return len(set(approver_ids)) >= 2 and requester != HOST_REQUESTER and requester == str(approver_id)


# ── the catalog ──────────────────────────────────────────────────────────────────────────────────────

Validator = Callable[[str, dict, dict, bool], dict]       # (action, params, host conf, policy given) -> params
Describer = Callable[[dict], str]


@dataclass(frozen=True)
class ActionSpec:
    validate: Validator
    describe: Describer
    approve_emoji: str = DEFAULT_APPROVE_EMOJI


@dataclass(frozen=True)
class Catalog:
    """A product's actions, in its order. `policy_source` names the host config that may only narrow them."""
    actions: dict[str, ActionSpec]
    policy_source: str
    fallback: str = ""                                    # the action describe() renders for an unknown one
    names: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "names", tuple(self.actions))

    def approve_emoji(self, action: Any) -> str:
        spec = self.actions.get(str(action or ""))
        return spec.approve_emoji if spec else DEFAULT_APPROVE_EMOJI

    def reaction_emoji(self) -> frozenset[str]:
        return frozenset({DEFAULT_APPROVE_EMOJI, DENY_EMOJI, *(s.approve_emoji for s in self.actions.values())})

    def validate(self, action: str, params: Any, policy: dict[str, Any] | None = None) -> dict[str, Any]:
        """Normalised params, or PolicyError. `policy` is the host config's `actions` mapping (None: the
        catalog's ceilings only)."""
        if action not in self.actions:
            raise PolicyError(f"action {action!r} is not allow-listed (only {', '.join(self.names)})")
        if policy is not None and action not in policy:
            raise PolicyError(f"action {action} is not enabled in {self.policy_source}")
        if not isinstance(params, dict):
            raise PolicyError("params must be an object")
        return self.actions[action].validate(action, params, (policy or {}).get(action) or {}, policy is not None)

    def describe(self, p: dict[str, Any]) -> str:
        spec = self.actions.get(str(p.get("action"))) or self.actions.get(self.fallback)
        return spec.describe(p) if spec else str(p.get("action"))


def _trigger(trigger: dict[str, Any]) -> dict[str, str]:
    if not isinstance(trigger, dict) or trigger.get("kind") not in TRIGGER_KINDS:
        raise PolicyError(f"trigger.kind must be one of {', '.join(TRIGGER_KINDS)}")
    if trigger["kind"] == "owner":
        return {"kind": "owner"}
    name, fp = str(trigger.get("alertname") or ""), str(trigger.get("fingerprint") or "")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", name) or not re.fullmatch(r"[0-9a-f]{8,32}", fp):
        raise PolicyError("an alert trigger needs alertname and fingerprint")
    return {"kind": "alert", "alertname": name, "fingerprint": fp}


def new_proposal(key: bytes, signer: Signer, catalog: Catalog, action: str, params: dict[str, Any], reason: str,
                 issue: int | None, requested_by: str, now: dt.datetime, ttl_minutes: int,
                 level: str | None = None, trigger: dict[str, Any] | None = None) -> dict[str, Any]:
    if not key:
        raise PolicyError("actions are disabled (no HMAC key)")
    if not REQUESTERS.match(requested_by or ""):
        raise PolicyError(f"requested_by must be a Mattermost account ID or {HOST_REQUESTER}")
    if issue is not None and (not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0):
        raise PolicyError("issue must be a positive issue number")
    p = {"id": "act-" + secrets.token_hex(8), "action": action, "params": catalog.validate(action, params),
         "reason": re.sub(r"\s+", " ", str(reason or "")).strip()[:500] or "(no reason given)",
         "issue": issue, "created_at": stamp(now),
         "expires_at": stamp(now + dt.timedelta(minutes=ttl_minutes)), "requested_by": requested_by}
    if level is not None:
        if level not in ("OBSERVE", "AUTO-READ", "AUTO-NOTIFY", "APPROVE", "NEVER-AUTO"):
            raise PolicyError(f"unknown level {level!r}")
        p["level"] = level
    if trigger is not None:
        p["trigger"] = _trigger(trigger)
    p["sig"] = signer.sign_proposal(key, p)
    return p


def new_decision(key: bytes, signer: Signer, proposal: dict[str, Any], decision: str, user: str, user_id: str,
                 post_id: str, channel_id: str, now: dt.datetime) -> dict[str, Any]:
    if decision not in ("approve", "deny"):
        raise PolicyError("decision must be approve or deny")
    d = {"id": proposal["id"], "proposal_sig": proposal["sig"], "decision": decision, "decided_by": user,
         "decided_by_id": user_id, "decided_at": stamp(now), "post_id": post_id, "channel_id": channel_id}
    d["sig"] = signer.sign_decision(key, d)
    return d


# ── reusable validators ──────────────────────────────────────────────────────────────────────────────

def workload_restart(restartable: frozenset[str], never: frozenset[str], *, never_why: str, policy_source: str,
                     param: str = "pod", policy_key: str = "pods") -> Validator:
    """Exactly one param naming a workload: never one of `never`, only one of `restartable`, and (with a
    host config) only one it lists."""
    def validate(action: str, params: dict, conf: dict, has_policy: bool) -> dict:
        if set(params) != {param}:
            raise PolicyError(f"{action} takes exactly one param: {param}")
        name = str(params[param])
        if name in never:
            raise PolicyError(f"{param} {name} {never_why}")
        if name not in restartable:
            raise PolicyError(f"{param} {name} is not restartable by an action")
        if has_policy and name not in set(conf.get(policy_key) or []):
            raise PolicyError(f"{param} {name} is not in {policy_source} {action}.{policy_key}")
        return {param: name}
    return validate


def fixed_param(name: str, value: str, *, policy_source: str, policy_key: str) -> Validator:
    """Exactly one param with one allowed value (a control that targets one thing)."""
    def validate(action: str, params: dict, conf: dict, has_policy: bool) -> dict:
        if set(params) != {name} or params.get(name) != value:
            raise PolicyError(f"{action} takes exactly one param: {name} = {value}")
        if has_policy and value not in set(conf.get(policy_key) or []):
            raise PolicyError(f"{value} is not in {policy_source} {action}.{policy_key}")
        return {name: value}
    return validate


def digest_repins(rollbackable: frozenset[str], *, policy_source: str, param: str = "images",
                  policy_key: str = "images") -> Validator:
    """`{param: {key: {from, to}}}`: digest-pinned references of the same repository, different digests,
    keys from `rollbackable` (and the host config's list)."""
    def validate(action: str, params: dict, conf: dict, has_policy: bool) -> dict:
        if set(params) != {param} or not isinstance(params[param], dict) or not params[param]:
            raise PolicyError(f"{action} takes exactly one param: {param} {{key: {{from, to}}}}")
        allowed = (rollbackable & set(conf.get(policy_key) or [])) if has_policy else rollbackable
        out: dict[str, dict[str, str]] = {}
        for key, pair in sorted(params[param].items()):
            if key not in rollbackable:
                raise PolicyError(f"image {key!r} is not rollback-able by an action")
            if key not in allowed:
                raise PolicyError(f"image {key} is not in {policy_source} {action}.{policy_key}")
            if not isinstance(pair, dict) or set(pair) != {"from", "to"}:
                raise PolicyError(f"image {key}: expected {{from, to}}")
            src, dst = str(pair["from"]), str(pair["to"])
            if not (REF_RE.match(src) and REF_RE.match(dst)):
                raise PolicyError(f"image {key}: from/to must be digest-pinned references")
            if src == dst:
                raise PolicyError(f"image {key}: from and to are the same digest")
            if repo_of(src) != repo_of(dst):
                raise PolicyError(f"image {key}: a rollback may not change the image repository")
            out[key] = {"from": src, "to": dst}
        return {param: out}
    return validate
