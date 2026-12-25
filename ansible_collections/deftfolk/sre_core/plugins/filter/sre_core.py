"""Ansible filters over the sre-core library: one renderer for install, lint and evals.

    {{ sre_pack_file | sre_pack }}                         the validated pack (a dict)
    {{ sre_pack_file | sre_render }}                       {relative path: text} of every rendered file
    {{ sre_pack_file | sre_gate_sha }}                     the eval gate checksum
    {{ sre_pack_file | sre_eval_ok(last_result_text) }}    {"ok": bool, "why": str}

The core's directory comes from the environment (SRE_CORE_DIR) or sits two levels above this collection."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _core():
    base = Path(os.environ.get("SRE_CORE_DIR") or Path(__file__).resolve().parents[5])
    if str(base) not in sys.path:
        sys.path.insert(0, str(base))
    from sre_core import pack, render  # noqa: PLC0415
    return pack, render


def _thaw(v):
    if hasattr(v, "items"):
        return {k: _thaw(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_thaw(x) for x in v]
    return v


def sre_pack(path):
    pack, _ = _core()
    return _thaw(pack.load(path))


def sre_render(path):
    pack, render = _core()
    return render.render(pack.load(path), Path(path).parent)


def sre_gate_sha(path):
    pack, render = _core()
    return render.gate_sha(pack.load(path), Path(path).parent)


def sre_eval_ok(path, last_text):
    pack, render = _core()
    try:
        last = json.loads(last_text) if last_text else None
    except ValueError:
        last = None
    ok, why = render.eval_ok(pack.load(path), Path(path).parent, last)
    return {"ok": ok, "why": why}


def sre_toolset_env(path):
    """The environment variables the pack's built-in toolsets read credentials from (holmes.builtin_toolsets)."""
    pack, _ = _core()
    return pack.toolset_env(pack.load(path)["holmes"])


class FilterModule:
    def filters(self):
        return {"sre_pack": sre_pack, "sre_render": sre_render, "sre_gate_sha": sre_gate_sha, "sre_eval_ok": sre_eval_ok,
                "sre_toolset_env": sre_toolset_env}
