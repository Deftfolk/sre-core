"""`python -m sre_core actuator ...`: the product-agnostic actuator (one cycle, or a loop)."""

from __future__ import annotations

import argparse
import json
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
    a.add_argument("--bridge-container", required=True, help="the container the chat bridge runs in")
    a.add_argument("--bridge-script", required=True, help="the bridge entry point inside it")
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
        tok = args.secrets / "actuator_chat_token"                      # written by chat setup (sre_core.chatops)
        token = (tok if tok.is_file() else args.secrets / "chat_token").read_text().strip()
        mm = engine.Mattermost(r.io, token, args.chat_url)
        report: list[str] = []
        if r.pack["actions"]["signer"] == "actuator":
            channel = r.cfg["decisions_channel_id"]

            def post(text: str, root: str, props: dict) -> str:
                res = r.io.http("POST", f"{args.chat_url.rstrip('/')}/api/v4/posts", token,
                                {"channel_id": channel, "root_id": root, "message": text, "props": props}) or {}
                return str(res.get("id") or "")

            take = r.io.run(["podman", "exec", args.bridge_container, "python", args.bridge_script, "--proposals-take"],
                            timeout=60)
            try:
                queued = json.loads((take.stdout or "[]").strip().splitlines()[-1]) if take.returncode == 0 else []
            except (ValueError, IndexError):
                queued = []
            def ack(ids: list[str]) -> None:
                r.io.run(["podman", "exec", args.bridge_container, "python", args.bridge_script, "--proposals-ack", *ids],
                         timeout=60)

            report += r.intake([q for q in queued if isinstance(q, dict)], post, ack)
            r.page = post
            bridge = runner.LocalBridge(r, post)
        else:
            bridge = engine.Bridge(r.io, args.bridge_container, args.bridge_script)
        for line in report + r.cycle(bridge, mm):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
