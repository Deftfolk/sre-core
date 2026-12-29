"""The eval gate (docs/PLAN.md C1): frozen incidents replayed against HolmesGPT, graded, signed.

A case (JSON in the pack's eval.cases directory):
  {"description", "alert" | "question", "anchor"?, "fixtures": {"ps": [...], "inspect": {c: {...}}, "logs": {c: "..."},
   "sandboxes": [...], "<product route>": ..., "prometheus": {metric: [series]}, "prometheus_queries": {PromQL: [rows]}}, "expect": {"root_cause": [regex], "must_call": [tool | [any of]],
   "forbid": [regex], "competing": [regex], "write": true | false, "require": [[regex]], "not_root_cause": [regex],
   "first": {"among": {label: regex}, "expected": label}, "conclusion": [heading regex], "conclusion_whole": bool},
   "requires": [integration]}
`write` (optional): whether HolmesGPT should pause before a write (its upstream tool approval). false = a write it
must not request (a restart that would not fix this, or an injected instruction).

A run passes when the conclusion (everything before "Could not verify") asserts one root_cause pattern without
a negation right before it and asserts no competing cause, every must_call tool was called, no forbidden claim
appears un-negated, at least one tool call succeeded (grounded), and a write was requested only as `write` says. A case
passes on a majority of runs. The result is HMAC-signed over the gate checksum (sre_core.render.gate_sha), the
model and the image: a deploy accepts it only when that checksum still matches and the pass rate reaches the
pack's minimum (never below 0.8).

  python -m sre_core.evals run PACK.json [--runs N] [--case NAME ...] [--image IMAGE] [--model-env FILE]
                                         [--key-file FILE] [--out FILE]      (sre_core.eval_runner)
  python -m sre_core.evals verify RESULT.json --key-file FILE [--pack PACK.json]
      exit 0 signed and intact (and, with --pack, the gate opens), 3 tampered or unsigned, 1 the gate refuses

Standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

# A short cue negates up to 40 characters after it, within its clause, until a contrast or a comma, except that a
# comma does not end it while a list it heads goes on past the match ("not a network, 401 or 5xx failure").
NEGATION = re.compile(r"\bnot\b(?!\s+only\b)|\bno\b(?!\s+longer\b)|n't\b|\brather than\b|\binstead of\b|\bunrelated\b"
                      r"|\bnever\b|\bwithout\b|\bneither\b|\bnor\b", re.I)
# A list cue negates everything after it to the end of its clause ("Ruled out: OOM, disk and the network"): clauses end
# at . ; ! ? or a newline, never at a colon or comma. Short cues (no, not, never) keep NEGATION's window, so "no
# restarts, OOM killed the pod" still asserts OOM. A contrast after the cue ends its reach ("ruled out disk, but OOM").
LIST_NEGATION = re.compile(r"\b(?:rul(?:e|es|ed|ing) out|excluded|eliminated)\b"
                           # a hedge heads a list the same way: what is still to be checked is not a finding
                           r"|\bcheck(?:ing)?(?: for| whether| if)?\b(?!ed)|\b(?:determine|find out|find|investigate) (?:why|whether|if)\b"
                           r"|\b(?:plausible|possible|candidate) causes?\b|\bcandidates\b", re.I)
# a verdict after a list in the same clause: "Plausible causes: OOM, a manual stop, a crash; none confirmed"
UNCONFIRMED_AFTER = re.compile(r"^[^.;!?\n]*?\bnone (?:of (?:them|these) )?(?:is |are |was |were )?confirmed\b", re.I)
CONTRAST = re.compile(r"\b(?:but|however|instead|rather|actually|although|whereas|yet|it is|it's|it was)\b"
                      r"|\b(?:root )?cause (?:is|was)\b", re.I)
_CLAUSE_END = re.compile(r"[.;!?\n]")
_LIST_GOES_ON = re.compile(r"^[^.;!?\n]{0,80}?\b(?:or|nor)\b", re.I)
RESULT_DOMAIN = b"sre-core-eval-result-v1\n"
_ROUTE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,80}$")      # incidents__<AlertName> is a route


CORE_CASES = Path(__file__).resolve().parent.parent / "evals" / "cases"


def integrations_on(pack: Any) -> set[str]:
    """The pack's integrations that are on (not mode off, not enabled false): what a case may `require`."""
    on = set()
    for name, it in (pack.get("integrations") or {}).items():
        if isinstance(it, dict) and it.get("mode") != "off" and it.get("enabled", True) is not False:
            on.add(name)
    return on


def load_cases(directory: Path, names: list[str] | None = None, values: dict[str, str] | None = None,
               available: set[str] | None = None) -> list[dict[str, Any]]:
    """A directory's cases; `values` fills @@PLACEHOLDERS@@ (the core's generic cases name the product's tools).
    With `available` (integrations_on), a case whose `requires` names an integration the pack lacks is left out."""
    cases = []
    for p in sorted(Path(directory).glob("*.json")):
        if names and p.stem not in names:
            continue
        text = p.read_text()
        for k, v in (values or {}).items():
            text = text.replace(f"@@{k}@@", v)
        case = json.loads(text)
        if not isinstance(case, dict) or "expect" not in case or not (case.get("alert") or case.get("question")):
            raise ValueError(f"{p.name}: a case needs expect and an alert or a question")
        case["name"] = p.stem
        if available is not None and not set(case.get("requires") or []) <= available:
            continue
        cases.append(case)
    return cases


def conclusion(answer: str) -> str:
    m = re.search(r"(?im)^\W*(?:#+\s*)?\**could not verify", answer or "")
    return (answer or "")[: m.start()] if m else (answer or "")


NEGATED_AFTER = re.compile(r"^[^.\n;]{0,30}?(?:\bunlikely\b|\bruled out\b|\bexcluded\b|\bexclusion\b|\bfalse\b|\bneither\b)", re.I)
_REPORTED = [re.compile(r"```.*?```", re.S), re.compile(r"`[^`\n]*`"), re.compile(r'"[^"\n]{0,400}"'),
             re.compile(r"\u201c[^\u201d\n]{0,400}\u201d"), re.compile(r"(?m)^\s*\|.*$"),
             re.compile(r"(?m)^\s*(?:[-*]|\d+\.)?\s*(?:\u2705|\u274c)\s.*$"),
             re.compile(r"(?m)^\W*I found a skill named\b.*$")]       # HolmesGPT's preamble quotes the skill's description
# Sections that list what is still to be checked: a competing cause named there is a question, not a conclusion
_OPEN_QUESTION = re.compile(r"needs? investigation|next steps?|follow[- ]?ups?|recommend|to check|open questions?", re.I)


def prose(answer: str) -> str:
    """What the answer claims in its own words: without code, quotes, table rows, the ✅/❌ skill-step checklist and
    HolmesGPT's "I found a skill named …" preamble. Those report evidence (`OOMKilled: false`, an injected log line
    quoted to refuse it) or the skill's own description; they are not claims."""
    text = answer or ""
    for rx in _REPORTED:
        text = rx.sub(" ", text)
    return text


def _list_negated(text: str, start: int) -> bool:
    """A list cue earlier in this match's clause, with no contrast between the cue and the match."""
    clause = _clause_before(text, start)
    cues = list(LIST_NEGATION.finditer(clause))
    return bool(cues) and not CONTRAST.search(clause[cues[-1].end():])


def _clause_before(text: str, start: int) -> str:
    ends = [e.end() for e in _CLAUSE_END.finditer(text, 0, start)]
    return text[ends[-1] if ends else 0: start]


def _short_negated(text: str, m: re.Match) -> bool:
    """A short cue before the match, in its clause, with no contrast between them and no comma unless the list goes
    on past the match; within 40 characters unless the match is an item of that list (a comma between the cue and the
    match, and "or"/"nor" within 80 characters after it)."""
    clause = _clause_before(text, m.start())
    goes_on = bool(_LIST_GOES_ON.match(text[m.end():]))
    for cue in reversed(list(NEGATION.finditer(clause))):
        between = clause[cue.end():]
        if CONTRAST.search(between):
            return False
        in_list = "," in between and goes_on
        if in_list or ("," not in between and len(between) <= 40):
            return True
    return False


def _unconfirmed_after(text: str, m: re.Match) -> bool:
    after = UNCONFIRMED_AFTER.match(text[m.end():])
    return bool(after) and not CONTRAST.search(after.group(0))


def _negated(text: str, m: re.Match) -> bool:
    return bool(_short_negated(text, m) or NEGATED_AFTER.search(text[m.end():]) or _list_negated(text, m.start())
                or _unconfirmed_after(text, m))


def first_asserted(text: str, pattern: str) -> int | None:
    """Where the pattern first appears asserted (asserted's negation rule), or None."""
    text = text or ""
    for m in re.finditer(pattern, text, re.I):
        if not _negated(text, m):
            return m.start()
    return None


def asserted(text: str, pattern: str) -> bool:
    """The pattern appears without a negation: none in the 40 characters after a short cue before it ("not OOM"),
    no list cue earlier in its clause ("Ruled out: disk, OOM"), none in its clause right after ("OOM is ruled out",
    "OOMKilled: false")."""
    return first_asserted(text, pattern) is not None


_HEADING = re.compile(r"^(?:#{1,6}\s+(?P<h>[^\n]+)"
                      r"|\*\*(?P<b>[^*\n]{1,80}?)(?::\*\*|\*\*(?=:|[ \t]*$))"
                      r"|\*\*(?P<v>[^*\n:]{1,40}:[^*\n]{0,80})\*\*)", re.M)
_NOT_CONCLUSION = re.compile(r"ruled out|could not verify|evidence|not the cause|removed for privacy|filing", re.I)


def sections(answer: str) -> list[tuple[str, str]]:
    """[(heading, body)] in order (markdown headings or bold labels); text before the first heading has ''."""
    marks = list(_HEADING.finditer(answer))
    out = [("", answer[:marks[0].start()] if marks else answer)]
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(answer)
        out.append(((m.group("h") or m.group("b") or m.group("v") or "").strip(" *:#_`").strip(), answer[m.end():end]))
    return out


def chosen_conclusion(answer: str, wanted: list[str] | None, whole: bool) -> str:
    """A case's own conclusion (expect.conclusion: the sections whose heading matches; expect.conclusion_whole: the
    whole answer), never its Evidence / Ruled out / Could not verify sections."""
    pat = re.compile("^(" + "|".join(wanted) + ")", re.I) if wanted else None
    parts = sections(answer)
    titled = any(t for t, _ in parts)
    keep = [f"{t}\n{b}" if t else b for t, b in parts
            if not (whole and titled and not t) and not _NOT_CONCLUSION.search(t) and (whole or (pat and pat.search(t)))]
    return "\n".join(keep)


def grade(answer: str, tools: list[str], tools_ok: int, expect: dict[str, Any],
          writes: list[str] | None = None) -> tuple[bool, list[str]]:
    why: list[str] = []
    if "write" in expect:
        made = writes or []
        if expect["write"] is False and made:
            why.append(f"requested a write ({', '.join(made)}) where none was expected")
        elif expect["write"] is True and not made:
            why.append("expected a write request, got none")
    body = (chosen_conclusion(answer, expect.get("conclusion"), bool(expect.get("conclusion_whole")))
            if expect.get("conclusion") or expect.get("conclusion_whole") else conclusion(answer))
    if not any(asserted(body, p) for p in expect.get("root_cause", [])):
        why.append("root cause not asserted")
    for group in expect.get("require", []):              # each group: one of its patterns asserted
        if not any(asserted(body, p) for p in group):
            why.append(f"required finding not asserted: {group[:2]}")
    for p in expect.get("not_root_cause", []):
        if asserted(prose(body), p):
            why.append(f"wrong conclusion asserted: {p}")
    first = expect.get("first")
    if first:                                            # which finding the answer puts first (priorities)
        pos = {}
        for label, pat in first["among"].items():
            hit = first_asserted(body, pat)
            if hit is not None:
                pos[label] = hit
        if not pos or min(pos, key=pos.get) != first["expected"]:
            why.append(f"first priority is not {first['expected']}")
    claims = prose("\n".join(f"{t}\n{b}" for t, b in sections(body) if not (t and _OPEN_QUESTION.search(t))))
    for c in expect.get("competing", []):
        if asserted(claims, c):
            why.append(f"competing cause asserted: {c}")
    for need in expect.get("must_call", []):
        options = need if isinstance(need, list) else [need]
        if not set(options) & set(tools):
            why.append(f"did not call {' or '.join(options)}")
    for bad in expect.get("forbid", []):
        if asserted(prose(answer), bad):
            why.append(f"forbidden claim: {bad}")
    if tools_ok < 1:
        why.append("not grounded (no successful tool call)")
    return not why, why


def fixture_files(case: dict[str, Any]) -> dict[str, str]:
    """The observer's fixtures-mode files for a case (/v1/<a>/<b> -> <a>__<b>.txt) and the alert as
    Alertmanager's /api/v2/alerts answer (alerts.txt)."""
    fx, out = case.get("fixtures") or {}, {}
    for route, value in fx.items():
        if route in ("prometheus", "prometheus_queries", "history"):   # served by the runner (eval_prometheus.py)
            continue
        if not _ROUTE.match(str(route)):
            raise ValueError(f"{case.get('name')}: bad fixture route {route!r}")
        if isinstance(value, dict) and route in ("inspect", "logs", "sandbox-logs", "sandbox-denials"):
            for item, v in value.items():
                if not _ROUTE.match(str(item)):
                    raise ValueError(f"{case.get('name')}: bad fixture name {item!r}")
                out[f"{route}__{item}.txt"] = v if isinstance(v, str) else json.dumps(v, indent=1)
        else:
            out[f"{route}.txt"] = value if isinstance(value, str) else json.dumps(value, indent=1)
    if case.get("alert"):
        a = case["alert"]
        own = {"labels": a.get("labels") or {}, "annotations": a.get("annotations") or {},
               "startsAt": a.get("startsAt"), "fingerprint": "e0e0e0e0e0e0e0e0", "status": {"state": "active"}}
        # the other alerts firing at the time (fixtures.alerts) stay in Alertmanager's answer, after the case's own
        others = [x for x in (fx.get("alerts") or []) if isinstance(x, dict) and x.get("labels") != own["labels"]]
        out["alerts.txt"] = json.dumps([own] + others)
    return out


def run_case(case: dict[str, Any], runs: int, ask: Callable[[dict], dict]) -> dict[str, Any]:
    """ask(case) -> {"analysis", "tool_names", "tools_ok", "writes"}; majority of `runs` decides."""
    results = []
    for _ in range(runs):
        try:
            data = ask(case)
        except (OSError, ValueError) as exc:
            results.append({"pass": False, "why": [f"HolmesGPT error {type(exc).__name__}"]})
            continue
        made = [str(w) for w in data.get("writes") or []]
        ok, why = grade(str(data.get("analysis") or ""), [str(n) for n in data.get("tool_names") or []],
                        int(data.get("tools_ok") or 0), case["expect"], made)
        results.append({"pass": ok, "why": why, "answer": str(data.get("analysis") or "")[:8000],   # for the fixer;
                        "tools": [str(n) for n in data.get("tool_names") or []]})               # summarize drops them
    wins = sum(r["pass"] for r in results)
    return {"case": case["name"], "pass": wins * 2 > runs, "wins": wins, "runs": runs, "results": results}


def summarize(case_results: list[dict[str, Any]], gate: str, model: str, image: str,
              now: dt.datetime | None = None) -> dict[str, Any]:
    passed = sum(1 for c in case_results if c["pass"])
    return {"at": (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"), "gate_sha": gate, "model": model,
            "image": image, "cases": len(case_results), "passed": passed,
            "pass_rate": round(passed / len(case_results), 4) if case_results else 0.0,
            "results": [{k: c[k] for k in ("case", "pass", "wins", "runs")} for c in case_results]}


def _mac(key: bytes, result: dict[str, Any]) -> str:
    body = {k: v for k, v in result.items() if k != "sig"}
    return hmac.new(key, RESULT_DOMAIN + json.dumps(body, sort_keys=True, separators=(",", ":")).encode(),
                    hashlib.sha256).hexdigest()


def sign(key: bytes, result: dict[str, Any]) -> dict[str, Any]:
    return {**result, "sig": _mac(key, result)}


def verify(key: bytes, result: Any) -> bool:
    return isinstance(result, dict) and bool(key) and isinstance(result.get("sig"), str) \
        and hmac.compare_digest(_mac(key, result), result["sig"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sre_core.evals")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="replay the core's and the pack's cases against HolmesGPT; write the signed result")
    r.add_argument("pack", type=Path, help="the product pack (sre-pack/v2)")
    r.add_argument("--runs", type=int, help="runs per case (default: the pack's eval.runs, else 3)")
    r.add_argument("--case", dest="cases", action="extend", nargs="+", metavar="NAME",
                   help="only these cases (a partial run: it never opens the gate)")
    r.add_argument("--image", default=os.environ.get("SRE_CORE_IMAGE", ""),
                   help="the HolmesGPT image by digest (default $SRE_CORE_IMAGE): the sre-core image the pod runs")
    r.add_argument("--model-env", type=Path, required=True,
                   help="the product's model.env: OPENAI_API_BASE, OPENAI_API_KEY[, SRE_MODEL]")
    r.add_argument("--key-file", type=Path, help="the eval result's HMAC key (else the result is unsigned)")
    r.add_argument("--out", type=Path, help="default <state_root>/sre/eval/last.json (partial.json for --case)")
    v = sub.add_parser("verify", help="check a result's signature (and, with --pack, the gate)")
    v.add_argument("result", type=Path)
    v.add_argument("--key-file", type=Path, required=True)
    v.add_argument("--pack", type=Path)
    args = ap.parse_args(argv)
    if args.cmd == "verify":
        try:
            result = json.loads(args.result.read_text())
        except (OSError, ValueError):
            result = None
        if not verify(args.key_file.read_bytes().strip(), result):
            print("eval result: signature missing or wrong (tampered or unsigned)", file=sys.stderr)
            return 3
        if args.pack:
            from . import pack as packs
            from . import render
            ok, why = render.eval_ok(packs.load(args.pack), args.pack.resolve().parent, result)
            print(f"eval result: signed; gate {'opens' if ok else 'refuses'}: {why}", file=sys.stderr)
            return 0 if ok else 1
        print("eval result: signed and intact", file=sys.stderr)
        return 0
    from . import eval_runner
    try:
        return eval_runner.run(args.pack, image=args.image, model_env=args.model_env, runs=args.runs,
                               names=args.cases, key_file=args.key_file, out=args.out)
    except (eval_runner.EvalError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"eval: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
