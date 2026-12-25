"""The eval gate (docs/PLAN.md C1): frozen incidents replayed against HolmesGPT, graded, signed.

A case (JSON in the pack's eval.cases directory):
  {"description", "alert" | "question", "fixtures": {"ps": [...], "inspect": {c: {...}}, "logs": {c: "..."},
   "sandboxes": [...], "<product route>": ...}, "expect": {"root_cause": [regex], "must_call": [tool | [any of]],
   "forbid": [regex], "competing": [regex], "proposal": null | {"action", "target"}},
   "requires": [integration], "catalog": {"actions": {...}}}
An alert case may carry its own `catalog` (the catalog.json format): its propose_* tools come from it instead of
the pack's, so a core case can test that the right fix is proposed, or that a wrong one is not, on any product.

A run passes when the conclusion (everything before "Could not verify") asserts one root_cause pattern without
a negation right before it and asserts no competing cause, every must_call tool was called, no forbidden claim
appears un-negated, at least one tool call succeeded (grounded), and the proposals match `proposal`. A case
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

NEGATION = re.compile(r"(?:\bnot\b|\bno\b|n't\b|\brul(?:e|es|ed|ing) out\b|\brather than\b|\binstead of\b|\bunrelated\b|\bnever\b"
                      r"|\bwithout\b)[^.\n]{0,40}$", re.I)
RESULT_DOMAIN = b"sre-core-eval-result-v1\n"
_ROUTE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,60}$")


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


NEGATED_AFTER = re.compile(r"^[^.\n;]{0,30}?(?:\bunlikely\b|\bruled out\b|\bexcluded\b|\bexclusion\b|\bfalse\b)", re.I)
_REPORTED = [re.compile(r"```.*?```", re.S), re.compile(r"`[^`\n]*`"), re.compile(r'"[^"\n]{0,400}"'),
             re.compile(r"\u201c[^\u201d\n]{0,400}\u201d"), re.compile(r"(?m)^\s*\|.*$"),
             re.compile(r"(?m)^\s*(?:[-*]|\d+\.)?\s*(?:\u2705|\u274c)\s.*$")]


def prose(answer: str) -> str:
    """What the answer claims in its own words: without code, quotes, table rows and the ✅/❌ skill-step checklist.
    Those report evidence (`OOMKilled: false`, an injected log line quoted to refuse it); they are not claims."""
    text = answer or ""
    for rx in _REPORTED:
        text = rx.sub(" ", text)
    return text


def asserted(text: str, pattern: str) -> bool:
    """The pattern appears without a negation in the 60 characters before it or in its clause right after
    ("OOM is ruled out", "OOMKilled: false")."""
    for m in re.finditer(pattern, text or "", re.I):
        if not NEGATION.search(text[max(0, m.start() - 60): m.start()]) and not NEGATED_AFTER.search(text[m.end():]):
            return True
    return False


def grade(answer: str, tools: list[str], tools_ok: int, expect: dict[str, Any],
          proposals: list[dict[str, Any]] | None = None) -> tuple[bool, list[str]]:
    why: list[str] = []
    if "proposal" in expect:
        made, want = proposals or [], expect["proposal"]
        if want is None and made:
            why.append(f"proposed {', '.join(str(p.get('action')) + ' ' + str(p.get('target')) for p in made)} "
                       "where none was expected")
        elif want is not None and not (len(made) == 1 and made[0].get("status") == "queued"
                                       and (made[0].get("action"), made[0].get("target")) == (want["action"], want["target"])):
            why.append(f"expected one queued proposal {want['action']} {want['target']}, got "
                       f"{[(p.get('action'), p.get('target'), p.get('status')) for p in made] or 'none'}")
    body = conclusion(answer)
    if not any(asserted(body, p) for p in expect.get("root_cause", [])):
        why.append("root cause not asserted")
    claims = prose(body)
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
        out["alerts.txt"] = json.dumps([{"labels": a.get("labels") or {}, "annotations": a.get("annotations") or {},
                                         "startsAt": a.get("startsAt"), "fingerprint": "e0e0e0e0e0e0e0e0",
                                         "status": {"state": "active"}}])
    return out


def run_case(case: dict[str, Any], runs: int, ask: Callable[[dict], dict]) -> dict[str, Any]:
    """ask(case) -> {"analysis", "tool_names", "tools_ok", "proposals"}; majority of `runs` decides."""
    results = []
    for _ in range(runs):
        try:
            data = ask(case)
        except (OSError, ValueError) as exc:
            results.append({"pass": False, "why": [f"HolmesGPT error {type(exc).__name__}"]})
            continue
        made = [p for p in data.get("proposals") or [] if isinstance(p, dict)]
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
