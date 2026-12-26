"""Conversations: DM @sre or @mention it; the thread keeps the context. Also the listener for
reactions (page acknowledgements, proposal reactions mirrored for approvals).

Mirrors a proven Mattermost bridge design (WebSocket + decide() + per-thread queue):
 - Transport: the Mattermost WebSocket (/api/v4/websocket, authentication_challenge with the bot
   token), `posted` and reaction events, reconnect with exponential backoff 1 s → 30 s (websocket.py:
   masked client frames, ping/pong, fragmentation, a message-size cap, an idle ping). Messages
   posted while disconnected are not replayed.
 - Gating (decide(), order matters): system post → bot author (bots never take orders from bots,
   holmes included) → @mention required outside DMs, free channels and bot threads → WHO (an
   owner's or operator's account ID, looked up by the post's user_id, never by what the text
   claims) → WHERE (CHATOPS_CHANNELS; DMs only with CHATOPS_DIRECT_MESSAGES) → empty after the mention.
 - Conversation key: the thread root. Turns of one thread queue (bounded) and run in order;
   across threads the /sre guardrails apply (Chat.admit: kill switch, hourly limit, chat daily
   cap, one HolmesGPT run at a time → "busy").
 - History: rebuilt from the thread on every turn by prompting.py (the bot's answers = assistant,
   allowlisted humans = user, attributed), last CONV_MAX_TURNS exchanges, each bounded; nothing
   stored, so nothing to prune or keep consistent and tool outputs never re-enter the context. A
   thread under the bridge's own incident / health post is seeded with that investigation (its
   record on the data volume). CONVERSATION_EPOCH: change the value to forget every earlier turn.
   HolmesGPT replaces the system message with its own: chat text never becomes the system role.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .. import prompting as pr

from . import (
    approvals,
    common,
    identity,
    llm,
    paging,
    slash,
    store,
    telemetry,
    websocket,
)
from . import config as cfg

CONV_BACKOFF = (1.0, 30.0)             # reconnect: first and maximum delay (doubling)
CONV_IDLE_SECONDS = 70                 # no frame for this long → ping; twice in a row → reconnect
CONV_TYPING_SECONDS = 4
CONV_QUEUE = 3                         # turns waiting per thread
CONV_REFUSE_SECONDS = 3600             # one refusal per non-allowlisted user per hour
CONV_PROP = f"{cfg.PROP_PREFIX}_holmes"          # props marker on the bridge's posts: answer|notice|incident|health
CONV_RECORD_PROP = f"{cfg.PROP_PREFIX}_record"   # incident/health post → its investigation record
RECORD_REL = re.compile(r"^investigations/\d{4}-\d{2}-\d{2}/\d{6}-(?:incident|health)-[A-Za-z0-9_.-]{1,60}\.json$")
CONV_USER_CACHE = 512                  # sender lookups kept (10 minutes each)


def conversations_on() -> bool:
    return bool(cfg.CONVERSATIONS and cfg.MM_URL and cfg.MM_BOT_TOKEN)


def mentions(text: str, bot: str) -> bool:
    return bool(re.search(rf"(^|[^\w.-])@{re.escape(bot)}(?![\w-])", text or "", re.I))


def strip_mention(text: str, bot: str) -> str:
    return re.sub(r"\s+", " ", re.sub(rf"@{re.escape(bot)}(?![\w-])", "", text or "", flags=re.I)).strip()


def decide(post: dict[str, Any], sender: dict[str, Any], bot: str, place: dict[str, Any]) -> str:
    """"act" or why not: system | bot-author | no-mention | not-allowed | channel | empty. WHO is the
    sender's account ID (looked up by the post's user_id), never a name."""
    props = post.get("props") if isinstance(post.get("props"), dict) else {}
    dm = bool(place.get("direct")) and cfg.CONV_DIRECT
    # no mention needed: a DM, a free channel, or a reply in a thread this bot already answers in
    free = dm or place.get("channel_name") in cfg.CONV_FREE or bool(place.get("bot_thread"))
    if post.get("type"):
        return "system"
    if sender.get("is_bot") or str(props.get("from_bot")).lower() == "true" or props.get("from_webhook"):
        return "bot-author"
    if not free and not mentions(str(post.get("message") or ""), bot):
        return "no-mention"
    if not identity.allowed(sender.get("id")) or sender.get("id") != post.get("user_id"):    # who before where
        return "not-allowed"
    if not dm and place.get("channel_name") not in cfg.CONV_CHANNELS:
        return "channel"
    if not strip_mention(str(post.get("message") or ""), bot):
        return "empty"
    return "act"


class Conversations:
    """DMs and @mentions answered in threads (see the block comment above)."""

    def __init__(self, chat: slash.Chat, *, http=None, post=None, holmes=None, clock=time.time,
                 spawn: Callable[[Callable[[], None]], None] | None = None, sleep=time.sleep,
                 connect: Callable[[str], Any] | None = None, typing: Callable[[str, str], Callable[[], None]] | None = None,
                 metrics: telemetry.Metrics | None = None, data_dir: Path | None = None, actions: approvals.Actions | None = None,
                 answer: bool = True) -> None:
        self.chat, self.clock, self.sleep, self.metrics = chat, clock, sleep, metrics or telemetry.METRICS
        self.answer = answer                   # False: reactions only (guarded actions on, conversations off)
        self.actions = actions                 # proposals: reactions mirrored (decision D6)
        self.http = http or common.http_json
        self.post = post or (lambda *a: common.post_json(*a))
        self.holmes = holmes or (lambda prompt, history: llm.run_holmes(prompt, history=history))
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, name="holmes-conv", daemon=True).start())
        self.connect = connect or self._connect
        self.typing = typing or self._typing
        self.data_dir = data_dir
        self.me: dict[str, str] | None = None
        self.users: dict[str, tuple[dict[str, Any], float]] = {}
        self.refused: dict[str, float] = {}
        self.queues: dict[str, collections.deque] = {}
        self.lock = threading.Lock()
        self.connected = False

    # Mattermost
    def _api(self, method: str, path: str, body: Any = None) -> Any:
        return self.http(method, f"{cfg.MM_URL}/api/v4{path}", cfg.MM_BOT_TOKEN, body)

    def reply(self, channel_id: str, root_id: str, text: str, kind: str) -> bool:
        """A bot post in the thread, marked so history tells answers from notices. Never raises."""
        try:
            self.post(f"{cfg.MM_URL}/api/v4/posts", {"channel_id": channel_id, "root_id": root_id,
                                                 "message": common.chat_safe(text), "props": {CONV_PROP: kind}},
                      cfg.MM_BOT_TOKEN)
            return True
        except Exception as exc:  # noqa: BLE001 — chat is a mirror
            common.log(f"conversation post failed: {getattr(exc, 'code', type(exc).__name__)}")
            return False

    @staticmethod
    def _connect(url: str) -> websocket.WebSocket:
        ws = websocket.WebSocket.connect(url)
        ws.sock.settimeout(CONV_IDLE_SECONDS)
        return ws

    def _typing(self, channel_id: str, root_id: str) -> Callable[[], None]:
        """"typing…" in the channel and in the thread every few seconds until the returned stop()."""
        done = threading.Event()

        def run() -> None:
            while not done.is_set():
                for parent in ("", root_id):
                    with contextlib.suppress(Exception):
                        self._api("POST", "/users/me/typing", {"channel_id": channel_id, "parent_id": parent})
                done.wait(CONV_TYPING_SECONDS)

        threading.Thread(target=run, name="typing", daemon=True).start()
        return done.set

    def user(self, user_id: str) -> dict[str, Any]:
        """The sender as Mattermost knows it (by user id, cached 10 minutes); {} if unknown."""
        hit = self.users.get(user_id)
        if hit and self.clock() - hit[1] < 600:
            return hit[0]
        try:
            u = self._api("GET", f"/users/{user_id}") or {}
        except Exception as exc:  # noqa: BLE001 — fail closed: unknown = not allowed
            common.log(f"conversation user lookup failed: {getattr(exc, 'code', type(exc).__name__)}")
            return {}
        u = {k: u.get(k) for k in ("id", "username", "first_name", "last_name", "is_bot")}
        if u.get("username") and u.get("id") == user_id:
            if len(self.users) >= CONV_USER_CACHE:
                now = self.clock()
                self.users = {k: v for k, v in self.users.items() if now - v[1] < 600}
                if len(self.users) >= CONV_USER_CACHE:
                    self.users.clear()
            self.users[user_id] = (u, self.clock())
        return u

    # connection
    def run_forever(self, stop: threading.Event | None = None) -> None:
        """Connect, read, reconnect with backoff (1 s doubling to 30 s; reset once authenticated).
        Never raises."""
        delay = CONV_BACKOFF[0]
        while not (stop and stop.is_set()):
            self.connected = False
            try:
                self.session(stop)
            except urllib.error.HTTPError as exc:
                common.log(f"conversations: Mattermost HTTP {exc.code}")
            except Exception as exc:  # noqa: BLE001 — unreachable, closed, bad handshake: reconnect
                common.log(f"conversations: disconnected ({type(exc).__name__})")
            if stop and stop.is_set():
                break
            if self.connected:
                delay = CONV_BACKOFF[0]
            common.log(f"conversations: reconnecting in {delay:.0f}s")
            self.sleep(delay)
            delay = min(delay * 2, CONV_BACKOFF[1])

    def session(self, stop: threading.Event | None = None) -> None:
        me = self._api("GET", "/users/me") or {}
        if not me.get("id") or not me.get("username"):
            raise websocket.WSClosed("bot identity unavailable")
        self.me = {"id": str(me["id"]), "username": str(me["username"])}
        ws = self.connect(re.sub(r"^http", "ws", cfg.MM_URL) + "/api/v4/websocket")
        try:
            ws.send_text(json.dumps({"seq": 1, "action": "authentication_challenge", "data": {"token": cfg.MM_BOT_TOKEN}}))
            idle, seen = 0, 0
            while not (stop and stop.is_set()):
                try:
                    raw = ws.recv()
                except (socket.timeout, TimeoutError):
                    frames = getattr(ws, "frames", 0)
                    idle, seen = (0 if frames != seen else idle) + 1, frames   # a pong counts as alive
                    if idle >= 2:
                        raise websocket.WSClosed("no frames from the server") from None
                    ws.send(0x9, b"")
                    continue
                idle = 0
                self.on_message(raw)
        finally:
            ws.close()

    def on_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("seq_reply") == 1:
            if msg.get("status") != "OK":
                raise websocket.WSClosed("authentication refused")
            self.connected = True
            common.log(f"conversations: connected as @{(self.me or {}).get('username')}")
            return
        if msg.get("event") == "hello":
            self.connected = True
            return
        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
        if msg.get("event") in ("reaction_added", "reaction_removed") and isinstance(data.get("reaction"), str):
            try:
                reaction = json.loads(data["reaction"])
                if isinstance(reaction, dict):
                    self.on_reaction(reaction, removed=msg.get("event") == "reaction_removed")
            except Exception as exc:  # noqa: BLE001 — one bad reaction never drops the connection
                common.log(f"reaction handle failed: {type(exc).__name__}")
            return
        if not self.answer or msg.get("event") != "posted" or not isinstance(data.get("post"), str):
            return
        try:
            post = json.loads(data["post"])
            if isinstance(post, dict):
                self.handle(post, {"channel_name": str(data.get("channel_name") or ""),
                                   "direct": data.get("channel_type") == "D"})
        except websocket.WSClosed:
            raise
        except Exception as exc:  # noqa: BLE001 — one bad post never drops the connection
            common.log(f"conversation handle failed: {type(exc).__name__}")

    def bot_in_thread(self, root_id: str) -> bool:
        """True when this bot answered (or posted the root of) the thread: replies need no mention."""
        try:
            t = self._api("GET", f"/posts/{root_id}/thread") or {}
        except Exception as exc:  # noqa: BLE001 — fail closed: unknown = mention required
            common.log(f"thread lookup failed: {getattr(exc, 'code', type(exc).__name__)}")
            return False
        return any(isinstance(p, dict) and p.get("user_id") == (self.me or {}).get("id")
                   for p in (t.get("posts") or {}).values())

    def on_reaction(self, reaction: dict[str, Any], removed: bool = False) -> str:
        """A reaction: on one of the bridge's proposals → Actions.on_reaction (mirrored, advisory); a
        check mark on a critical page by an allowed account acknowledges it (once). Returns the outcome."""
        emoji = str(reaction.get("emoji_name") or "")
        uid, pid = str(reaction.get("user_id") or ""), str(reaction.get("post_id") or "")
        if not cfg.MM_ID.match(uid) or not cfg.MM_ID.match(pid) or uid == (self.me or {}).get("id"):
            return "ignored"
        try:
            paused = llm.pause_path(pid).is_file()
        except ValueError:
            paused = False
        if paused:
            from . import pause_card
            # on_card_reaction re-reads one path. _api is (method, path) and TypeErrors if handed only the path.
            return pause_card.on_card_reaction(
                pid, str((self.me or {}).get("id") or ""),
                lambda path: self._api("GET", path), self.reply)
        if emoji in approvals.PROPOSAL_EMOJI and self.actions is not None:
            post = self._api("GET", f"/posts/{pid}") or {}
            props = post.get("props") if isinstance(post.get("props"), dict) else {}
            if props.get(approvals.PROPOSAL_PROP):
                return self.actions.on_reaction(post, uid, emoji, int(reaction.get("create_at") or 0),
                                                bot_id=(self.me or {}).get("id", ""), removed=removed,
                                                username=str(self.user(uid).get("username") or ""))
        if removed or emoji not in paging.ACK_EMOJI:
            return "not-ack"
        sender = self.user(uid)
        if sender.get("is_bot") or not identity.allowed(uid):
            return "not-allowed"
        name = pr.clean_username(sender.get("username")) or uid
        post = self._api("GET", f"/posts/{pid}") or {}
        props = post.get("props") if isinstance(post.get("props"), dict) else {}
        fp = str(props.get("fingerprint") or "")
        if props.get(paging.ACK_PROP) != "critical" or str(props.get("from_webhook")) != "true" \
                or not re.fullmatch(r"[0-9a-f]{16}", fp):
            return "not-a-page"                           # only the bridge's own webhook pages count
        with paging.chat_lock:
            st = paging.load_chat(self.chat.chat_path)
            acks = st.setdefault("acks", {})
            if fp in acks:
                return "already"
            if fp not in st["paged"]:
                return "not-a-page"                       # resolved already: nothing to acknowledge
            acks[fp] = {"by": name, "user_id": uid, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            store.save_state(self.chat.chat_path, st)
        common.log(f"acknowledged page {fp} by @{name}")
        self.reply(str(post.get("channel_id") or ""), pid, f":white_check_mark: Acknowledged by @{name}.", "notice")
        return "acked"

    # turns
    def handle(self, post: dict[str, Any], place: dict[str, Any]) -> str:
        """Gate one posted message; accepted ones go to the thread's queue. Returns the decision."""
        assert self.me is not None
        if post.get("user_id") == self.me["id"]:
            return "own"
        sender = self.user(str(post.get("user_id") or ""))
        root_id = str(post.get("root_id") or "")
        if root_id and cfg.MM_ID.match(root_id) and not place.get("direct") \
                and place.get("channel_name") in cfg.CONV_CHANNELS and not mentions(str(post.get("message") or ""), self.me["username"]):
            place = {**place, "bot_thread": self.bot_in_thread(root_id)}
        verdict = decide(post, sender, self.me["username"], place)
        cid, root = str(post.get("channel_id") or ""), str(post.get("root_id") or post.get("id") or "")
        if verdict == "not-allowed":
            uid = str(post.get("user_id") or "")
            common.log(f"conversation ignored: not-allowed ({pr.clean_name(sender.get('username'), 40) or 'unknown user'})")
            self.metrics.conversation("denied")
            if self.clock() - self.refused.get(uid, 0) >= CONV_REFUSE_SECONDS:
                self.refused = {u: t for u, t in self.refused.items() if self.clock() - t < CONV_REFUSE_SECONDS}
                self.refused[uid] = self.clock()
                self.reply(cid, root, "Sorry, you are not allowed to ask HolmesGPT.", "notice")
            return verdict
        if verdict == "channel":
            common.log(f"conversation ignored: channel #{pr.clean_name(place.get('channel_name'), 40) or 'direct message'}")
        if verdict != "act" or not cfg.MM_ID.match(cid) or not cfg.MM_ID.match(root):
            return verdict
        item = {"post": post, "place": place, "sender": sender, "channel_id": cid, "root": root,
                "stop_typing": self.typing(cid, root)}
        with self.lock:
            q = self.queues.get(root)
            if q is not None:
                if len(q) >= CONV_QUEUE:
                    item["stop_typing"]()
                    self.metrics.conversation("busy")
                    self.reply(cid, root, "Still working on the earlier questions in this thread; ask again shortly.", "notice")
                    return "busy"
                q.append(item)
                return "queued"
            self.queues[root] = collections.deque([item])
        try:
            self.spawn(lambda: self._drain(root))
        except Exception:            # noqa: BLE001
            with self.lock:
                self.queues.pop(root, None)
            item["stop_typing"]()
            raise
        return "act"

    def _drain(self, root: str) -> None:
        """Run a thread's turns in order, one at a time."""
        while True:
            with self.lock:
                q = self.queues.get(root)
                if not q:
                    self.queues.pop(root, None)
                    return
                item = q[0]
            try:
                self.turn(item)
            finally:
                with self.lock:
                    q.popleft()

    def turn(self, item: dict[str, Any]) -> str:
        cid, root, post = item["channel_id"], item["root"], item["post"]
        try:
            outcome, refusal = self.chat.admit()
            if outcome != "ok":
                self.metrics.conversation(outcome)
                self.reply(cid, root, refusal, "notice")
                return outcome
            try:
                question = strip_mention(str(post.get("message") or ""), self.me["username"])[:2000]
                history = self.history(root, post)
                prompt = pr.conversation_prompt(question, item["sender"], item["place"], follow_up=len(history) > 1)
                run = self.holmes(prompt, history)
                store.record("chat", str(item["sender"].get("username") or "unknown"), prompt, run)
                if run.get("error"):
                    raise RuntimeError("HolmesGPT failed or timed out")
                self.metrics.conversation("ok")
                self.reply(cid, root, f"{run['result']}{pr.footer(run)}", "answer")
                return "ok"
            except Exception as exc:  # noqa: BLE001 — never silence
                common.log(f"conversation turn failed: {type(exc).__name__}")
                self.metrics.conversation("error")
                why = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                self.reply(cid, root, f":warning: I couldn't complete that ({why}). Try again in a few minutes.", "notice")
                return "error"
            finally:
                slash.ask_lock.release()
        finally:
            item["stop_typing"]()

    def epoch_since_ms(self) -> int:
        """Turns before this instant are forgotten. CONVERSATION_EPOCH is opaque: when its value
        changes, the moment the bridge first sees the new value becomes the cut-off."""
        if not cfg.CONV_EPOCH:
            return 0
        path = self.chat.chat_path
        with paging.chat_lock:
            st = paging.load_chat(path)
            ep = st.get("epoch") if isinstance(st.get("epoch"), dict) else {}
            if ep.get("value") != cfg.CONV_EPOCH:
                ep = {"value": cfg.CONV_EPOCH, "since_ms": int(self.clock() * 1000)}
                st["epoch"] = ep
                store.save_state(path, st)
            return int(ep.get("since_ms") or 0)

    def seed(self, root_post: dict[str, Any]) -> list[dict[str, str]]:
        """A thread under the bridge's own incident / health post starts from that investigation."""
        props = root_post.get("props") if isinstance(root_post.get("props"), dict) else {}
        rel, rec = str(props.get(CONV_RECORD_PROP) or ""), None
        if RECORD_REL.match(rel):
            with contextlib.suppress(OSError, ValueError):
                loaded = json.loads(((self.data_dir or cfg.DATA_DIR) / rel).read_text())
                rec = loaded if isinstance(loaded, dict) else None
        return pr.seed_turns(str(root_post.get("message") or ""), rec)

    def history(self, root: str, current: dict[str, Any]) -> list[dict[str, str]]:
        """conversation_history for this turn: the system placeholder, the seed (if any), then the
        thread's earlier turns, oldest first, bounded. Only allowlisted humans' words and the bot's own
        answers count. Just the system message when the thread cannot be read."""
        assert self.me is not None
        try:
            data = self._api("GET", f"/posts/{root}/thread") or {}
        except Exception as exc:  # noqa: BLE001 — answer without context rather than not at all
            common.log(f"conversation thread fetch failed: {getattr(exc, 'code', type(exc).__name__)}")
            return pr.bound_history([], [])
        since, before = self.epoch_since_ms(), int(current.get("create_at") or 0)
        seed: list[dict[str, str]] = []
        turns: list[dict[str, str]] = []
        posts = [q for q in (data.get("posts") or {}).values() if isinstance(q, dict)]
        for q in sorted(posts, key=lambda q: int(q.get("create_at") or 0)):
            props = q.get("props") if isinstance(q.get("props"), dict) else {}
            created = int(q.get("create_at") or 0)
            if q.get("id") == current.get("id") or created >= before or q.get("type") or q.get("delete_at"):
                continue
            mine = q.get("user_id") == self.me["id"]
            if q.get("id") == root and mine and (props.get("from_webhook") or props.get(CONV_PROP) in ("incident", "health")):
                seed = self.seed(q)
                continue
            if created < since:
                continue
            if mine:
                if props.get(CONV_PROP) == "answer":
                    turns.append(pr.history_assistant_turn(str(q.get("message") or "")))
                continue
            sender = self.user(str(q.get("user_id") or ""))
            if (sender.get("is_bot") or props.get("from_bot") or props.get("from_webhook")
                    or not identity.allowed(sender.get("id")) or sender.get("id") != q.get("user_id")):
                continue                               # only allowlisted humans' words are context
            text = strip_mention(str(q.get("message") or ""), self.me["username"])
            if text:
                turns.append(pr.history_user_turn(sender, text))
        return pr.bound_history(seed, turns)


def start_listener(chat_path: Path) -> threading.Thread:
    """The Mattermost WebSocket listener as a daemon thread (--loop only; it never touches the
    incident loop): conversations when they are on, and reactions (page acknowledgements, proposal
    reactions mirrored for guarded actions) whenever the bot token is set."""
    actions = approvals.Actions(chat_path.with_name(cfg.ACTIONS_STATE)) if approvals.actions_on() else None
    conv = Conversations(slash.Chat(chat_path), actions=actions, answer=conversations_on())

    def run() -> None:
        try:
            conv.run_forever()
        except BaseException as exc:  # noqa: BLE001 — last resort: log; the incident loop goes on
            common.log(f"mattermost listener stopped: {type(exc).__name__}")

    t = threading.Thread(target=run, name="conversations", daemon=True)
    t.start()
    common.log(f"mattermost listener: on; conversations {'on' if conv.answer else 'off'} (channels "
        f"{','.join(sorted(cfg.CONV_CHANNELS))}; no mention needed in {','.join(sorted(cfg.CONV_FREE)) or 'none'} "
        f"and bot threads; direct messages {'on' if cfg.CONV_DIRECT else 'off'}); proposal reactions "
        f"{'on' if actions else 'off'}")
    return t


start_conversations = start_listener
