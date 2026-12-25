"""Watch the watcher: the bridge's own counters, rendered as Prometheus text (served by httpd)."""

from __future__ import annotations

import threading
from typing import Any

from . import config as cfg

# ok: answered · error: HolmesGPT failed or timed out (apology posted) · busy: another question was
# running · limited: hourly rate limit or daily cap · disabled: kill switch · denied: not allowlisted
CONVERSATION_OUTCOMES = ("ok", "error", "busy", "limited", "disabled", "denied")


class Metrics:
    """The bridge's own health, served as Prometheus text (watch the watcher)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.investigations: dict[tuple[str, str], int] = {}
        self.holmes_errors = 0
        self.tick_errors = 0
        self.relay_errors = 0
        self.state_corrupt = 0
        self.last_tick = 0.0
        self.cap_reached = 0
        self.disabled = 0
        self.conversations: dict[str, int] = {}

    def conversation(self, outcome: str) -> None:
        with self.lock:
            self.conversations[outcome] = self.conversations.get(outcome, 0) + 1

    def investigation(self, kind: str, run: dict[str, Any]) -> None:
        outcome = "error" if run.get("error") else ("ok" if run.get("ok") else "ungrounded")
        with self.lock:
            self.investigations[(kind, outcome)] = self.investigations.get((kind, outcome), 0) + 1
            if outcome == "error":
                self.holmes_errors += 1

    def render(self) -> str:
        with self.lock:
            inv = dict(self.investigations)
            conv = dict(self.conversations)
            rows = [
                ("__P__bridge_holmes_errors_total", "counter", "HolmesGPT calls that returned no answer.", self.holmes_errors),
                ("__P__bridge_tick_errors_total", "counter", "Tick steps that raised.", self.tick_errors),
                ("__P__bridge_relay_errors_total", "counter", "Critical relay runs that raised.", self.relay_errors),
                ("__P__bridge_state_corrupt_total", "counter", "State files found unreadable and moved aside.",
                 self.state_corrupt),
                ("__P__bridge_last_tick_timestamp_seconds", "gauge", "Unix time the last loop iteration ended.", int(self.last_tick)),
                ("__P__bridge_daily_cap_reached", "gauge", "1 when today's investigation cap is used up.", self.cap_reached),
                ("__P__bridge_disabled", "gauge", "1 while the kill switch file exists.", self.disabled),
            ]
        out = ["# HELP __P__bridge_investigations_total HolmesGPT runs by kind and outcome.",
               "# TYPE __P__bridge_investigations_total counter"]
        for kind in ("incident", "health"):              # zeros too: increase() needs a baseline
            for outcome in ("ok", "ungrounded", "error"):
                out.append(f'__P__bridge_investigations_total{{kind="{kind}",outcome="{outcome}"}} '
                           f"{inv.get((kind, outcome), 0)}")
        out += ["# HELP __P__bridge_conversations_total Mattermost conversation messages (DM / @sre) by outcome.",
                "# TYPE __P__bridge_conversations_total counter"]
        for outcome in CONVERSATION_OUTCOMES:
            out.append(f'__P__bridge_conversations_total{{outcome="{outcome}"}} {conv.get(outcome, 0)}')
        for name, kind, help_, value in rows:
            out += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}", f"{name} {value}"]
        # The recorded paging decision (the product's paging mode): OffHostPagingNotConfigured
        # is silenced only by mode="mac-only" here, so a bridge that is down never hides missing paging.
        out += ["# HELP __P__paging_mode The recorded paging decision (1 for the mode in force).",
                "# TYPE __P__paging_mode gauge"]
        for mode in cfg.PAGING_MODES:
            out.append(f'__P__paging_mode{{mode="{mode}"}} {int(cfg.PAGING_MODE == mode)}')
        return ("\n".join(out) + "\n").replace("__P__", cfg.METRIC_PREFIX + "_")


METRICS = Metrics()
