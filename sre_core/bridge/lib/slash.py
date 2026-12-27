"""/sre (route /holmes): token, account-ID and channel checks, the guardrails shared with
conversations (kill switch, hourly limit, chat daily cap, one question at a time) and delivery."""

from __future__ import annotations

import datetime as dt
import hmac
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .. import prompting as pr

from . import common, identity, llm, paging, store
from . import config as cfg

RESPONSE_PATH = re.compile(r"^/hooks/commands/[a-z0-9]{26}$")
ask_lock = threading.Lock()           # one /sre question at a time


class Chat:
    """The /sre slash command: validation and throttling (sync), the answer (worker thread)."""

    def __init__(self, chat_path: Path, *, holmes=None, post=None, clock=time.time,
                 spawn: Callable[[Callable[[], None]], None] | None = None) -> None:
        self.chat_path, self.clock = chat_path, clock
        self.holmes = holmes or (lambda prompt: llm.run_holmes(prompt))
        self.post = post or (lambda *a: common.post_json(*a))
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, name="holmes-ask", daemon=True).start())

    @staticmethod
    def _reply(text: str) -> dict[str, Any]:
        return {"response_type": "ephemeral", "text": text}

    def admit(self) -> tuple[str, str]:
        """The guardrails shared by /sre and conversations: kill switch, hourly rate limit, the chat
        daily cap, one question at a time. Returns ("ok", "") with _ask_lock HELD and the question
        counted (the caller's worker must release the lock), else (outcome, refusal text) with
        outcome disabled|limited|busy|error. The lock is never left held when admit fails."""
        if (cfg.CONFIG_DIR / "disabled").exists():
            return "disabled", "HolmesGPT is disabled (kill switch). Ask again once it is re-enabled."
        now = self.clock()
        day = common.today_et(dt.datetime.fromtimestamp(now, common.ET))
        with paging.chat_lock:
            st = paging.load_chat(self.chat_path)
            recent = [t for t in st["ask_times"] if isinstance(t, (int, float)) and now - t < 3600]
            if len(recent) >= cfg.SLASH_PER_HOUR:
                return "limited", f"Rate limit: {cfg.SLASH_PER_HOUR} questions per hour. Try again later."
            if int(st["asked"].get(day, 0)) >= cfg.CHAT_DAILY_CAP:
                return "limited", f"Daily limit of {cfg.CHAT_DAILY_CAP} questions to HolmesGPT reached (ET day)."
            if not ask_lock.acquire(blocking=False):
                return "busy", "HolmesGPT is answering another question; try again in a few minutes."
            try:
                st["ask_times"] = recent + [now]
                st["asked"] = {d: n for d, n in st["asked"].items() if d >= day}
                st["asked"][day] = int(st["asked"].get(day, 0)) + 1
                store.save_state(self.chat_path, st)
            except BaseException as exc:
                ask_lock.release()
                common.log(f"chat state not writable: {type(exc).__name__}")
                return "error", "HolmesGPT cannot take questions right now (state not writable)."
        return "ok", ""

    @staticmethod
    def channel_ok(form: dict[str, str]) -> bool:
        """/sre answers land where it was typed: only a conversation channel or a DM with the asker."""
        name = form.get("channel_name") or ""
        if name in cfg.CONV_CHANNELS:
            return True
        m = re.fullmatch(r"([a-z0-9]{26})__([a-z0-9]{26})", name)
        return bool(cfg.CONV_DIRECT and m and form.get("user_id") in m.groups())

    def handle(self, form: dict[str, str], auth_header: str = "") -> tuple[int, dict[str, Any]]:
        """(HTTP status, JSON reply) for one slash-command request (form fields as Mattermost posts)."""
        sent = form.get("token") or ""
        if not sent and auth_header.startswith("Token "):
            sent = auth_header[6:].strip()
        if not cfg.MM_SLASH_TOKEN or not hmac.compare_digest(sent.encode(), cfg.MM_SLASH_TOKEN.encode()):
            return 401, self._reply("Unauthorized.")
        user = re.sub(r"[^A-Za-z0-9_.-]", "", form.get("user_name") or "")[:64]
        if not identity.allowed(form.get("user_id")):
            return 200, self._reply("You are not allowed to ask HolmesGPT.")
        if not self.channel_ok(form):
            return 200, self._reply("Ask HolmesGPT in " + ", ".join(f"~{c}" for c in sorted(cfg.CONV_CHANNELS))
                                    + (" or a direct message to @sre" if cfg.CONV_DIRECT else "")
                                    + ": answers are not posted in this channel.")
        question = (form.get("text") or "").strip()
        if not question and not (cfg.CONFIG_DIR / "disabled").exists():
            return 200, self._reply("Usage: `/sre <question>`, e.g. `/sre why did that container restart?` "
                                    "In ~ops just type the question; elsewhere mention @sre.")
        question = question[:2000]
        outcome, refusal = self.admit()
        if outcome != "ok":
            return 200, self._reply(refusal)
        args = (question, user, form.get("response_url") or "", form.get("channel_id") or "")
        try:
            self.spawn(lambda: self._answer(*args))
        except BaseException:        # never leave the lock held
            ask_lock.release()
            raise
        return 200, self._reply("Investigating… HolmesGPT will answer in this channel (this can take a few minutes).")

    def _answer(self, question: str, user: str, response_url: str, channel_id: str) -> None:
        try:
            prompt = pr.chat_prompt(question, pr.slash_asker(user))
            run = self.holmes(prompt)
            store.record("chat", user or "unknown", prompt, run)
            text = common.chat_safe(f"**{user or 'someone'} asked:** {question}\n\n{run['result']}{pr.footer(run)}")
            self.deliver(text, response_url, channel_id)
        except Exception as exc:     # noqa: BLE001 — the worker must not die silently
            common.log(f"/sre answer failed: {type(exc).__name__}")
        finally:
            ask_lock.release()

    def deliver(self, text: str, response_url: str, channel_id: str) -> str:
        """response_url (path checked, origin rewritten to MATTERMOST_URL: the site URL is the
        chat server's public address, which the pod may not reach) → bot API → webhook. Returns the route used."""
        path = urllib.parse.urlsplit(response_url).path
        if cfg.MM_URL and RESPONSE_PATH.match(path):
            try:
                self.post(cfg.MM_URL + path, {"response_type": "in_channel", "text": text})
                return "response_url"
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                common.log(f"/holmes response_url failed: {getattr(exc, 'code', type(exc).__name__)}")
        if cfg.MM_URL and cfg.MM_BOT_TOKEN and re.fullmatch(r"[a-z0-9]{26}", channel_id or ""):
            try:
                self.post(f"{cfg.MM_URL}/api/v4/posts", {"channel_id": channel_id, "message": text}, cfg.MM_BOT_TOKEN)
                return "bot"
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                common.log(f"/holmes bot post failed: {getattr(exc, 'code', type(exc).__name__)}")
        return "webhook" if paging.chat_post(text, post=self.post, silent=False) else "none"   # the asker waits
