"""`python -m sre_core actuator ...`: the product-agnostic actuator (one cycle, or a loop)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m sre_core")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("actuator", help="execute approved, signed actions (one cycle)")
    a.add_argument("--pack", type=Path, required=True)
    a.add_argument("--secrets", type=Path, required=True)
    a.add_argument("--state", type=Path, required=True)
    a.add_argument("--mode", choices=("dry-run", "execute"), default="dry-run")
    a.add_argument("--bridge-container", default="", help="the container the chat bridge runs in")
    a.add_argument("--bridge-script", default="", help="the bridge entry point inside it")
    a.add_argument("--chat-url", required=True, help="the chat server as this host reaches it")
    a.add_argument("--kill-switch", type=Path, action="append",
                   help="a file whose presence switches the agent off (repeatable; default: <config>/disabled)")
    args = ap.parse_args(argv)

    from . import actuator as engine
    from . import runner
    r = runner.from_files(args.pack, args.secrets, args.state, args.mode, kill_switches=args.kill_switch)
    with engine.run_lock(args.state) as got:
        if not got:
            print("another cycle is running", file=sys.stderr)
            return 0
        mm, post = runner.chat(r, args.secrets, args.chat_url)
        report: list[str] = []
        if r.pack["actions"]["signer"] == "actuator":
            import os
            if not os.environ.get("PROPOSAL_QUEUE_DIR") and not (args.bridge_container and args.bridge_script):
                print("actuator signing needs --bridge-container and --bridge-script, or PROPOSAL_QUEUE_DIR",
                      file=sys.stderr)
                return 2
            take, ack = runner.bridge_queue(r, args.bridge_container, args.bridge_script)
            report += r.intake(take(), post, ack)
            r.page = post
            bridge = runner.LocalBridge(r, post)
        else:
            bridge = engine.Bridge(r.io, args.bridge_container, args.bridge_script)
        for line in report + r.cycle(bridge, mm):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
