"""Does a product's pack work with this sre-core release? (docs/PLAN.md F3)

Run by each product in its own CI before it pins a new sre-core digest:

    python -m sre_core.conformance path/to/sre-pack/pack.json

Checks, offline: the pack validates as v2 with its files; its plugins load and register only into the core's
registry; its catalog loads against the core's executor kinds plus the plugins', with every level within the
core's ceiling and every gate registered; the renderer produces the agent's config; lint is clean; the product's
eval cases and the core's generic cases load; the eval gate checksum computes. Exit 1 with every problem listed.
Standard library only.
"""

from __future__ import annotations

import sys
from pathlib import Path

from . import evals, executors, guards, lint, pack, render, runner


def check(pack_file: Path) -> list[str]:
    problems: list[str] = []
    try:
        p = pack.load(pack_file)
    except pack.PackError as exc:
        return [str(exc)]
    if p["schema"] != pack.SCHEMA_V2:
        return ["the pack must be sre-pack/v2 to run the agent"]
    pack_dir = Path(pack_file).parent
    registry = executors.builtin_registry()
    if "plugins" in p["actions"]:
        try:
            executors.load_plugins(pack_dir, p["actions"]["plugins"], registry)
        except (executors.PluginError, ValueError) as exc:
            problems.append(f"plugins: {exc}")
    try:
        cat = guards.load_catalog(pack_dir / p["actions"]["catalog"], frozenset(registry.executors))
        for name, a in cat.actions.items():
            for g in a.get("gates", []):
                if g not in registry.gates:
                    problems.append(f"catalog {name}: gate {g} is not registered by the plugins")
        runner.card_catalog(cat)
    except guards.CatalogError as exc:
        problems.append(str(exc))
    try:
        render.render(p, pack_dir)
        render.gate_sha(p, pack_dir)
    except (render.RenderError, OSError) as exc:
        problems.append(f"render: {exc}")
    problems += [f"lint: {x}" for x in lint.check(Path(pack_file))]
    try:
        evals.load_cases(pack_dir / p["eval"]["cases"])
        evals.load_cases(evals.CORE_CASES, values={"TOOL_PREFIX": p["holmes"].get("tool_prefix", "sre")})
    except (ValueError, OSError) as exc:
        problems.append(f"eval cases: {exc}")
    return problems


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print("usage: python -m sre_core.conformance PACK.json", file=sys.stderr)
        return 2
    problems = check(Path(args[0]))
    for x in problems:
        print(x)
    print(f"conformance: {'ok' if not problems else str(len(problems)) + ' problem(s)'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
