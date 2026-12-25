"""Everything that shapes what HolmesGPT sees from the ops bridge (one file, hashed into the eval gate).

The bridge (ops_bridge.py) is plumbing: it decides WHEN to ask and WHERE the answer goes. This
module decides WHAT is asked: the prompt templates (../prompts/*.txt), the alert → skill routing,
how untrusted text is fenced, how a Mattermost thread becomes conversation history (attribution,
bounds, the seeded investigation), and how an answer is cleaned before it is posted or fed back as
history (UI artefacts, the footer, image/link exfiltration). A change here changes model behaviour,
so the eval gate checksums it together with the prompts, the rendered toolsets and the skills.

Standard library only (the bridge runs on the HolmesGPT image's Python).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .lib import config as cfg

PROMPTS_DIR = Path(os.environ.get("SRE_PROMPTS_DIR", Path(__file__).resolve().parents[2] / "templates" / "prompts"))


def _prompt(name: str) -> str:
    """The product's prompt of that name (pack paths.prompts) if it has one, else the core's."""
    own = cfg.PACK.get("paths", {}).get("prompts") if cfg._V2 else None
    if own:
        f = cfg.PACK_FILE.parent / own / f"{name}.txt"
        if f.is_file():
            return f.read_text()
    return (PROMPTS_DIR / f"{name}.txt").read_text()


INCIDENT_PROMPT = _prompt("incident")        # {skill} {data}
HEALTH_PROMPT = _prompt("health")            # {when}
CHAT_PROMPT = _prompt("chat")                # {asker} {question}
CONVERSATION_NOTE = _prompt("conversation-note")
ATTRIBUTION = _prompt("attribution")         # {who} {where}

# ── alert → skill: the alert's own `skill` annotation, else the pack's table (first match), else its default ──

def skill_for(alertname: str, annotations: dict[str, Any] | None = None) -> str:
    named = str((annotations or {}).get("skill") or "")
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", named):
        return named
    for pattern, skill in cfg.SKILL_BY_ALERT:
        if re.search(pattern, alertname or ""):
            return skill
    return cfg.DEFAULT_SKILL


def incident_prompt(alert: dict[str, Any]) -> str:
    """The investigation prompt for one alert: labels, annotations and start, as fenced JSON."""
    labels = alert.get("labels") or {}
    data = json.dumps({"labels": labels, "annotations": alert.get("annotations") or {},
                       "startsAt": alert.get("startsAt")}, indent=2, sort_keys=True)
    data = data.replace("ALERT_DATA>>>", "ALERT_DATA>\u200b>>")          # the fence cannot be closed early
    return INCIDENT_PROMPT.format(skill=skill_for(str(labels.get("alertname", "")), alert.get("annotations")), data=data)


def health_prompt(when: str) -> str:
    return HEALTH_PROMPT.format(when=when)


# ── chat: untrusted questions, attributed by the bridge ───────────────────────────────────────

def fence_question(text: str) -> str:
    """Chat text inside the QUESTION markers: it can never close the fence early."""
    return re.sub(r"(<<<|>>>)", lambda m: m.group(1)[:2] + "\u200b" + m.group(1)[2:], str(text or ""))


def chat_prompt(question: str, asker: str) -> str:
    """The investigate-only framing for /sre and conversations. `asker` is written by the bridge
    (who asked, where); `question` is untrusted and fenced."""
    return CHAT_PROMPT.format(asker=asker, question=fence_question(question))


def slash_asker(user: str) -> str:
    return f"[@{clean_username(user) or 'someone'} asked with /sre in Mattermost.]"


def clean_name(text: Any, limit: int = 64) -> str:
    return re.sub(r"[\[\]\r\n<>`]", "", str(text or ""))[:limit].strip()


def clean_username(text: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "", str(text or ""))[:64]


def turn_attribution(sender: dict[str, Any], place: dict[str, Any]) -> str:
    """Who wrote a turn and where (the bridge is one principal for HolmesGPT). Bridge-written."""
    name = clean_name(" ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])))
    user = clean_username(sender.get("username"))
    who = f"{name} (@{user})" if name else f"@{user}"
    where = ("a Mattermost direct message to you" if place.get("direct")
             else f"the Mattermost channel #{clean_username(place.get('channel_name'))}")
    return ATTRIBUTION.format(who=who, where=where)


# ── conversation history (rebuilt from the thread on every turn) ──────────────────────────────
CONV_SYSTEM = {"role": "system", "content": f"{cfg.AGENT_LABEL} (HolmesGPT replaces this)."}
CONV_MAX_TURNS = 6                     # earlier exchanges sent as history (12 messages at most)
CONV_TURN_CHARS = 4000                 # per history message
CONV_SEED_CHARS = 8000                 # the seeded investigation


def conversation_prompt(question: str, sender: dict[str, Any], place: dict[str, Any], follow_up: bool) -> str:
    return (CONVERSATION_NOTE if follow_up else "") + chat_prompt(question, turn_attribution(sender, place))


def history_user_turn(sender: dict[str, Any], text: str) -> dict[str, str]:
    return {"role": "user", "content": f"{turn_attribution(sender, {'direct': True})}\n"
                                       f"<<<QUESTION\n{fence_question(text[:CONV_TURN_CHARS])}\nQUESTION>>>"}


def history_assistant_turn(posted: str) -> dict[str, str]:
    return {"role": "assistant", "content": strip_footer(posted)[:CONV_TURN_CHARS]}


def seed_turns(root_message: str, record: dict[str, Any] | None) -> list[dict[str, str]]:
    """A thread under the bridge's own incident / health post starts from that investigation."""
    text = f"The {cfg.AGENT_LABEL}'s bridge posted:\n{strip_footer(root_message)}"
    if record:
        text += f"\n\nThe investigation behind it ({record.get('at')}):\n{clean_answer(str(record.get('answer') or ''))}"
    return [{"role": "user", "content": "[Context: the thread below hangs off this ops-bridge post. What did "
                                        "the investigation find?]"},
            {"role": "assistant", "content": text[:CONV_SEED_CHARS]}]


def bound_history(seed: list[dict[str, str]], turns: list[dict[str, str]]) -> list[dict[str, str]]:
    return [CONV_SYSTEM, *seed, *turns[-2 * CONV_MAX_TURNS:]]


# ── answers: cleaned before posting and before they come back as history ──────────────────────
_UI_BLOCK = re.compile(r"<<\s*\{[^{}]*\}\s*>>")                 # HolmesGPT UI placeholders (graphs)
_SKILL_PREAMBLE = re.compile(r"^\s*I found a skill named \**[\w./-]+\**[^\n]*\n+", re.I)

# Exfiltration by rendering: a Markdown image (or <img>) is fetched by the viewer's client or the
# server's link preview, with whatever the model put in the URL. Images are removed; links and bare
# URLs survive only for the incident repo on GitHub and loopback addresses on this host.
_INCIDENT_REPO = cfg.REPO             # the pack's incident repo; SRE_INCIDENT_REPO overrides (config)
_SAFE_URL = re.compile(
    rf"^(?:https://github\.com/{re.escape(_INCIDENT_REPO)}(?:[/#?][^\s<>()\"']*)?"
    r"|https?://(?:127\.0\.0\.1|localhost|host\.containers\.internal)(?::\d{1,5})?(?:[/?#][^\s<>()\"']*)?)$")
_MD_IMAGE = re.compile(r"!\[([^\]\n]{0,300})\]\s*(?:\([^)\n]*\)|\[[^\]\n]*\])")
_HTML_IMG = re.compile(r"<\s*(?:img|image|picture|source|video|audio|iframe|object|embed|svg|link)\b[^>]*>", re.I)
_MD_LINK = re.compile(r"(?<!!)\[([^\]\n]{0,300})\]\(\s*<?([^)\s>]*)>?(?:\s+\"[^\"\n]*\")?\s*\)")
_REF_DEF = re.compile(r"^[ \t]{0,3}\[[^\]\n]+\]:[ \t]*\S+.*$", re.M)
_BARE_URL = re.compile(r"<?\b(?:https?|ftp|wss?)://[^\s<>()\"'`]+>?", re.I)


def defang(text: str) -> str:
    """Model output with every auto-fetched or off-host target removed (images always)."""
    text = _HTML_IMG.sub("[image removed]", text or "")
    text = _MD_IMAGE.sub(lambda m: f"[image removed: {m.group(1).strip()}]" if m.group(1).strip()
                         else "[image removed]", text)
    text = _REF_DEF.sub("", text)
    text = _MD_LINK.sub(lambda m: m.group(0) if _SAFE_URL.match(m.group(2) or "") else m.group(1), text)

    def bare(m: re.Match) -> str:
        url = m.group(0).strip("<>")
        trail = re.search(r"[.,;:!?]+$", url)                 # sentence punctuation is not the URL
        core = url[: trail.start()] if trail else url
        if _SAFE_URL.match(core):
            return m.group(0)
        return "[external link removed]" + (trail.group(0) if trail else "")

    # links already accepted above are kept whole: only scan text outside (...) of a safe link
    parts = re.split(r"(\]\([^)\s]*\))", text)
    return "".join(p if p.startswith("](") else _BARE_URL.sub(bare, p) for p in parts)


def clean_answer(text: str) -> str:
    """HolmesGPT's answer for GitHub, Mattermost and history: no graph placeholders, no "I found a
    skill named …" preamble, no images and no off-host links."""
    text = _SKILL_PREAMBLE.sub("", _UI_BLOCK.sub("", text or ""))
    return re.sub(r"\n{3,}", "\n\n", defang(text)).strip()


def footer(run: dict[str, Any]) -> str:
    warn = ("\n\n> ⚠️ HolmesGPT made **no successful tool calls**: this answer is not grounded in data; "
            "investigate by hand.") if not run.get("ok", True) and not run.get("error") else ""
    tools, ok = run.get("tools", 0), run.get("tools_ok", run.get("tools", 0))
    return (f"{warn}\n\n---\n_HolmesGPT ({cfg.AGENT_LABEL}, investigate-only) · model `{run.get('model')}` · "
            f"{run.get('steps', 0)} LLM calls · {tools} tool calls ({ok} ok) · {run.get('seconds', 0)} s_")


_FOOTER_SPLIT = re.compile(r"\n*(?:> ⚠️ HolmesGPT made \*\*no (?:successful )?tool calls\*\*.*?)?\n*---\n_HolmesGPT \("
                           + re.escape(cfg.AGENT_LABEL), re.S)


def strip_footer(text: str) -> str:
    return _FOOTER_SPLIT.split(text or "", 1)[0].replace("\u200b", "").strip()
