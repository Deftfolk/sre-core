"""The bridge's chat and paging settings come from the pack (an environment variable still overrides), an
investigation's thread goes to the channel for its severity, and the main loop's heartbeat is its liveness."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sre_core import pack

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json"
READ = ("from sre_core.bridge.lib import config as c, paging as g; import json; print(json.dumps({"
        "'free': sorted(c.CONV_FREE), 'channels': sorted(c.CONV_CHANNELS), 'direct': c.CONV_DIRECT, 'epoch': c.CONV_EPOCH, "
        "'digest': c.DIGEST, 'paging': c.PAGING_MODE, 'warn': g.journey_channel('warning'), "
        "'crit': g.journey_channel('critical')}))")


def _altoguarda_like(d):
    d["mattermost"]["channels"].update(free=["ops"], non_critical="ops")
    d["settings"] = {**d.get("settings", {}), "direct_messages": 1, "digest": 0}
    d["chat"]["conversation_epoch"] = "1"
    d["paging"]["mode"] = "mac-only"
    return d


def _config(tmp_path, d, **env):
    f = tmp_path / "pack.json"
    f.write_text(json.dumps(d))
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("CHATOPS_", "CONVERSATION_", "PAGING_"))}
    out = subprocess.run([sys.executable, "-c", READ], cwd=ROOT, capture_output=True, text=True, check=True,
                         env={**clean, "SRE_PACK_FILE": str(f), "OPS_CONFIG_DIR": str(tmp_path / "none"), **env})
    return json.loads(out.stdout)


def test_the_new_pack_fields_validate_and_bad_values_are_refused():
    d = _altoguarda_like(json.loads(V2.read_text()))
    assert pack.validate(d) == []
    d["paging"]["mode"] = "pager"
    d["chat"]["conversation_epoch"] = "a b"
    d["mattermost"]["channels"]["free"] = ["Not A Channel"]
    d["settings"]["digest"] = 2
    problems = " | ".join(pack.validate(d))
    for field in ("paging.mode", "chat.conversation_epoch", "mattermost.channels.free", "settings.digest"):
        assert field in problems


def test_the_bridge_reads_chat_and_paging_settings_from_the_pack(tmp_path):
    c = _config(tmp_path, _altoguarda_like(json.loads(V2.read_text())))
    assert c["free"] == ["ops"] and "ops" in c["channels"]            # answered without a mention there
    assert c["direct"] is True and c["epoch"] == "1" and c["digest"] is False and c["paging"] == "mac-only"
    assert c["warn"] == "ops" and c["crit"] != "ops"                   # a warning's investigation stays out of critical


def test_without_the_fields_the_defaults_are_unchanged(tmp_path):
    d = json.loads(V2.read_text())
    c = _config(tmp_path, d)
    assert c["free"] == [] and c["direct"] is True and c["epoch"] == "" and c["digest"] is True
    assert c["paging"] == "off-host" and c["warn"] == c["crit"] == d["mattermost"]["channels"]["critical"]


def test_an_environment_variable_still_overrides_the_pack(tmp_path):
    c = _config(tmp_path, _altoguarda_like(json.loads(V2.read_text())), CHATOPS_DIGEST="1",
                CHATOPS_DIRECT_MESSAGES="0", PAGING_MODE="off-host", CONVERSATION_EPOCH="2")
    assert c["digest"] is True and c["direct"] is False and c["paging"] == "off-host" and c["epoch"] == "2"


def test_the_heartbeat_bound_covers_a_full_batch_of_runs():
    d = json.loads(V2.read_text())
    assert pack.heartbeat_stale_seconds(d) >= 1200
    d["settings"] = {"loop_seconds": 120, "holmes_timeout_seconds": 900, "max_runs_per_tick": 8,
                     "max_parallel_investigations": 2}
    assert pack.heartbeat_stale_seconds(d) == 120 + 4 * 900 + 300


@pytest.mark.parametrize("age,ok", [(10, True), (100000, False), (None, False)])
def test_the_liveness_command_fails_on_a_stale_or_missing_heartbeat(tmp_path, age, ok):
    if age is not None:
        hb = tmp_path / "heartbeat"
        hb.write_text("x")
        os.utime(hb, (time.time() - age, time.time() - age))
    cmd = pack.heartbeat_probe(json.loads(V2.read_text()), str(tmp_path))
    rc = subprocess.run([sys.executable, *cmd[1:]], capture_output=True).returncode
    assert (rc == 0) is ok
