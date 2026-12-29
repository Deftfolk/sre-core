"""Incident memory for HolmesGPT (the core toolset <prefix>/incidents), served READ-ONLY by the bridge's HTTP server.

Reads only what the bridge writes for it on its data volume, never the root state, chat records or pauses:

  history/state.json               alerts by fingerprint, HISTORY_FIELDS only (lib/store.mirror_history): issue, status
                                   (firing|resolved), last_day, alertname, opened_at / resolved_at (ISO UTC)
  investigations/<YYYY-MM-DD>/<HHMMSS>-<kind>-<key>.json
                                   one record per incident or health run (lib/store.record), kept record_keep_days

  /v1/incidents?days=N             incidents opened in the last N days (1-90) plus any still firing, with totals
  /v1/incidents/<alertname>        one alert's occurrences, time to resolve and its last 5 investigations
  /v1/investigations?count=N       the latest N investigation records (1-20)

Plain text, bounded (MAX_CHARS). Never writes anything. Standard library only.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import statistics
from pathlib import Path
from typing import Any

MAX_DAYS, MAX_RECENT, MAX_ROWS, MAX_CHARS = 90, 20, 60, 12000
RECORD_KEEP_DAYS = 30                       # the bridge prunes older investigation records
ALERTNAME = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
FP_SUFFIX = re.compile(r"-([0-9a-f]{6,})$")
COMPONENT_LABELS = ("container", "workload", "job", "label", "service", "pod")


class Usage(ValueError):
    pass


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _parse(ts: Any) -> dt.datetime | None:
    if not ts:
        return None
    try:
        t = dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _fmt(t: dt.datetime | None) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if t else "-"


def _dur(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    m = int(seconds // 60)
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h < 48 else f"{h // 24}d{h % 24:02d}h"


def _int_arg(raw: str, name: str, cap: int) -> int:
    if not re.fullmatch(r"\s*\d{1,6}\s*", str(raw)):
        raise Usage(f"{name} must be a whole number between 1 and {cap} (got {str(raw)[:20]!r})")
    return max(1, min(int(raw), cap))


def load_state(data: Path) -> dict[str, Any]:
    try:
        st = json.loads((data / "history" / "state.json").read_text())
    except (OSError, ValueError):
        return {}
    alerts = st.get("alerts") if isinstance(st, dict) else None
    return alerts if isinstance(alerts, dict) else {}


def load_records(data: Path, since: dt.datetime | None = None) -> list[dict[str, Any]]:
    base, out = data / "investigations", []
    if not base.is_dir():
        return out
    for day in sorted(base.iterdir()):
        if not day.is_dir() or (since and day.name < (since.date() - dt.timedelta(days=1)).isoformat()):
            continue
        for f in sorted(day.glob("*.json")):
            try:
                rec = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            at = _parse(rec.get("at")) if isinstance(rec, dict) else None
            if at and (since is None or at >= since):
                rec["_at"] = at
                out.append(rec)
    return sorted(out, key=lambda r: r["_at"])


def outcome(rec: dict[str, Any]) -> str:
    """The weekly review's definition: error (HolmesGPT failed), ungrounded (no tool calls), ok."""
    if str(rec.get("answer") or "").startswith("_HolmesGPT failed"):
        return "error"
    return "ok" if rec.get("ok") else "ungrounded"


def rec_alert(rec: dict[str, Any]) -> tuple[str, str]:
    """(alertname, fingerprint) of an incident record keyed <alertname>-<fingerprint>."""
    key = str(rec.get("key") or "")
    m = FP_SUFFIX.search(key)
    return (key[:m.start()], m.group(1)) if m else (key, "")


def component(rec: dict[str, Any]) -> str:
    """The alert's container/workload/job label, from the alert JSON quoted in the prompt."""
    m = re.search(r"<<<ALERT_DATA\n(.*?)\nALERT_DATA>>>", str(rec.get("prompt") or ""), re.S)
    try:
        labels = json.loads(m.group(1)).get("labels") or {} if m else {}
    except (ValueError, AttributeError):
        return "-"
    return next((f"{k}={labels[k]}" for k in COMPONENT_LABELS if labels.get(k)), "-")


def summary_line(answer: Any, limit: int = 200) -> str:
    for line in str(answer or "").splitlines():
        line = re.sub(r"\*\*|`", "", line).lstrip("#>|-* ").strip()
        line = re.sub(r"^summary\s*:\s*", "", line, flags=re.I)
        if len(line) > 15 and not line.lower().startswith("i found a skill"):
            return line[:limit]
    return str(answer or "").strip()[:limit] or "(no answer)"


def occurrences(data: Path) -> list[dict[str, Any]]:
    """Every incident occurrence: the bridge state (latest occurrence per fingerprint) joined with the
    incident investigation records (one per occurrence; earlier occurrences were resolved before
    the fingerprint re-fired)."""
    state, recs = load_state(data), [r for r in load_records(data) if r.get("kind") == "incident"]
    by_fp: dict[str, list[dict[str, Any]]] = {}
    for r in recs:
        name, fp = rec_alert(r)
        by_fp.setdefault(fp or name, []).append(r)
    out = []
    for fp in sorted(set(state) | set(by_fp)):
        st, rs = state.get(fp) or {}, by_fp.get(fp, [])
        opened = _parse(st.get("opened_at"))
        # records written before the state's opened_at belong to earlier occurrences
        latest = [r for r in rs if opened is None or r["_at"] >= opened - dt.timedelta(minutes=1)]
        earlier = [r for r in rs if r not in latest]
        for r in earlier:
            out.append({"alertname": rec_alert(r)[0], "fp": fp, "issue": None, "status": "resolved",
                        "opened": r["_at"], "opened_exact": False, "resolved": None,
                        "component": component(r), "records": [r]})
        if st or latest:
            first = latest[0] if latest else None
            out.append({"alertname": st.get("alertname") or (rec_alert(first)[0] if first else fp), "fp": fp,
                        "issue": st.get("issue"), "status": st.get("status") or "resolved",
                        "opened": opened or (first["_at"] if first else None), "opened_exact": opened is not None,
                        "resolved": _parse(st.get("resolved_at")),
                        "component": component(first) if first else "-", "records": latest})
    for o in out:
        o["duration"] = (o["resolved"] - o["opened"]).total_seconds() if o["opened"] and o["resolved"] else None
    return sorted(out, key=lambda o: o["opened"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc))


def cmd_list(data: Path, days: int, now: dt.datetime) -> str:
    since = now - dt.timedelta(days=days)
    occ = [o for o in occurrences(data) if o["status"] == "firing" or (o["opened"] and o["opened"] >= since)]
    head = [f"incidents opened in the last {days} day(s), plus any still firing (now {_fmt(now)}; "
            f"investigation records are kept {RECORD_KEEP_DAYS} days)"]
    if not occ:
        return "\n".join(head + ["no incidents recorded in this window"])
    lines = ["alertname | component | issue | status | opened (UTC) | resolved (UTC) | duration | investigation"]
    for o in occ[-MAX_ROWS:]:
        last = o["records"][-1] if o["records"] else None
        dur = _dur(o["duration"]) if o["status"] == "resolved" else (
            f"open {_dur((now - o['opened']).total_seconds())}" if o["opened"] else "open")
        lines.append(" | ".join([o["alertname"], o["component"], f"#{o['issue']}" if o["issue"] else "-", o["status"],
                                 _fmt(o["opened"]) + ("" if o["opened_exact"] or not o["opened"] else "~"),
                                 _fmt(o["resolved"]) if o["status"] == "resolved" else "-", dur,
                                 outcome(last) if last else "none"]))
    if len(occ) > MAX_ROWS:
        lines.insert(1, f"... {len(occ) - MAX_ROWS} older rows omitted")
    known = [o["duration"] for o in occ if o["duration"] is not None]
    by_alert: dict[str, int] = {}
    for o in occ:
        by_alert[o["alertname"]] = by_alert.get(o["alertname"], 0) + 1
    tail = [f"total {len(occ)}; open {sum(o['status'] == 'firing' for o in occ)}; "
            f"median time to resolve {_dur(statistics.median(known)) if known else 'unknown'} "
            f"({len(known)} with known open and resolve times)",
            "by alert: " + ", ".join(f"{a} {n}" for a, n in sorted(by_alert.items(), key=lambda x: (-x[1], x[0])))]
    if any(o["opened"] and not o["opened_exact"] for o in occ):
        tail.append("~ = open time taken from the first investigation record (no opened_at in the bridge state)")
    return "\n".join(head + lines + tail)


def cmd_alert(data: Path, alertname: str, now: dt.datetime) -> str:
    if not ALERTNAME.match(alertname or ""):
        raise Usage("alertname must match [A-Za-z0-9_.:-]{1,80}")
    occ = [o for o in occurrences(data) if o["alertname"] == alertname]
    if not occ:
        return (f"{alertname}: never seen by the incident bridge (state.json has no entry and no incident "
                f"investigation record in the last {RECORD_KEEP_DAYS} days)")
    known = [o["duration"] for o in occ if o["duration"] is not None]
    last = occ[-1]
    lines = [f"{alertname}: {len(occ)} occurrence(s) on record (now {_fmt(now)})",
             f"last opened {_fmt(last['opened'])} (issue {'#' + str(last['issue']) if last['issue'] else '-'}, "
             f"{last['status']}" + (f", resolved {_fmt(last['resolved'])}" if last["resolved"] else "") + ")",
             f"currently firing: {'yes' if any(o['status'] == 'firing' for o in occ) else 'no'}",
             "time to resolve: " + (f"median {_dur(statistics.median(known))}, max {_dur(max(known))} "
                                    f"over {len(known)} occurrence(s)" if known else "unknown (no resolve times)"),
             "components: " + ", ".join(sorted({o["component"] for o in occ})),
             "issues: " + (", ".join(f"#{o['issue']}" for o in occ if o["issue"]) or "-"),
             "last investigations (newest first):"]
    recs = [r for o in occ for r in o["records"]][::-1][:5]
    for r in recs:
        tools = sorted({str(c.get("tool")) for c in r.get("tool_calls") or []})
        lines.append(f"- {_fmt(r['_at'])} {outcome(r)} model={r.get('model')} tool_calls={len(r.get('tool_calls') or [])}"
                     f" ({', '.join(tools)[:160] or 'none'}): {summary_line(r.get('answer'))}")
    if not recs:
        lines.append("- none kept (records older than 30 days are pruned)")
    return "\n".join(lines)


def cmd_recent(data: Path, n: int, now: dt.datetime) -> str:
    recs = load_records(data)[-n:][::-1]
    if not recs:
        return f"no investigation records (now {_fmt(now)})"
    lines = [f"latest {len(recs)} investigation record(s), newest first (now {_fmt(now)})"]
    for r in recs:
        calls = r.get("tool_calls") or []
        tools = sorted({str(c.get("tool")) for c in calls})
        answer = re.sub(r"\s+", " ", str(r.get("answer") or "")).strip()
        lines += [f"## {_fmt(r['_at'])} kind={r.get('kind')} key={r.get('key')} model={r.get('model')} "
                  f"outcome={outcome(r)} seconds={r.get('seconds')} tool_calls={len(calls)} "
                  f"({', '.join(tools)[:200] or 'none'})",
                  answer[:600] + (" ..." if len(answer) > 600 else "")]
    return "\n".join(lines)


def answer(path: str, query: dict[str, str], data: Path, now: dt.datetime | None = None) -> tuple[int, str]:
    """(status, text) for one GET route; 404 for any other path, 400 for an invalid argument."""
    now = now or _now()
    try:
        if path == "/v1/incidents":
            out = cmd_list(data, _int_arg(query.get("days", "7"), "days", MAX_DAYS), now)
        elif path.startswith("/v1/incidents/") and path.count("/") == 3:
            out = cmd_alert(data, path.rsplit("/", 1)[1], now)
        elif path == "/v1/investigations":
            out = cmd_recent(data, _int_arg(query.get("count", "5"), "count", MAX_RECENT), now)
        else:
            return 404, "not found\n"
    except Usage as exc:
        return 400, f"incident history: {exc}\n"
    return 200, (out if len(out) <= MAX_CHARS else out[:MAX_CHARS] + f"\n... (truncated at {MAX_CHARS} characters)") + "\n"
