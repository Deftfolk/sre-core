"""The renderer (docs/PLAN.md B2): the agent's config from the pack, read-only toolsets, the eval gate."""

from __future__ import annotations

import copy
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import pack, render  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"
yaml = pytest.importorskip("yaml")
# Deftfolk's tool names today (deploy/sre/holmes/toolsets.yaml): its skills and eval cases cite them, so the core
# must render the same names for Deftfolk (its product-only tool, deftfolk_state, stays in its pack toolset).
DEFTFOLK_TOOLS = {"deftfolk_ps", "deftfolk_inspect", "deftfolk_logs", "deftfolk_logs_since", "deftfolk_stats",
                  "openshell_sandboxes", "openshell_sandbox_logs", "openshell_sandbox_denials",
                  "alertmanager_firing_alerts", "alertmanager_alerts_named", "alertmanager_silences"}


def _pack(mutate=None, tmp_path=None):
    if mutate is None:
        return pack.load(V2 / "pack.json"), V2
    shutil.copytree(V2, tmp_path / "p")
    d = json.loads((tmp_path / "p" / "pack.json").read_text())
    mutate(d)
    (tmp_path / "p" / "pack.json").write_text(json.dumps(d))
    return pack.load(tmp_path / "p" / "pack.json"), tmp_path / "p"


def _tools(files):
    out = {}
    for rel, text in files.items():
        if rel.startswith("holmes/toolsets/"):
            for ts in (yaml.safe_load(text) or {}).get("toolsets", {}).values():
                for t in ts.get("tools", []):
                    out[t["name"]] = t["command"]
    return out


def test_the_rendered_config_lists_the_core_and_product_toolsets_and_parses():
    files = render.render(*_pack())
    cfg = yaml.safe_load(files["holmes/config.yaml"])
    assert cfg["model"] == "default" and cfg["custom_toolsets"] == [       # where the sandbox receives them (upload)
        "/sandbox/sre-agent/holmes/toolsets/core.yaml"]                    # the fixture's own file has no toolsets
    assert cfg["custom_skill_paths"] == ["/sandbox/sre-agent/skills"]
    ev = yaml.safe_load(render.render(*_pack(), eval_url="http://host.containers.internal:1")["holmes/config.yaml"])
    assert ev["custom_toolsets"][0] == "/etc/sre-agent/holmes/toolsets/core.yaml"   # the eval container mounts them
    assert cfg["toolsets"]["prometheus/metrics"]["config"]["prometheus_url"] == "http://host.openshell.internal:19700"
    assert cfg["toolsets"]["bash"] == {"enabled": False}
    for rel, text in files.items():
        if rel.endswith(".yaml"):
            yaml.safe_load(text)


def test_core_toolsets_are_read_only_and_keep_parameters_outside_quotes():
    files = render.render(*_pack())
    core = yaml.safe_load(files["holmes/toolsets/core.yaml"])["toolsets"]
    for name, ts in core.items():
        assert ts["tags"] == ["core"], name
        for t in ts["tools"]:
            cmd = t["command"]
            assert cmd.startswith("curl -sS --fail-with-body"), t["name"]
            assert not re.search(r"\s-X\b|\s(-d|--data)\s", cmd), t["name"]
            quoted = cmd.split("'")[1::2]                                    # the single-quoted segments
            assert not any("{{" in q for q in quoted), t["name"]               # {{ param }} never inside quotes
            assert "Authorization" not in cmd and "Bearer" not in cmd, t["name"]


def test_deftfolks_tool_names_are_rendered_with_its_prefix():
    assert DEFTFOLK_TOOLS <= set(_tools(render.render(*_pack())))


def test_the_sandbox_reaches_bundled_monitoring_on_the_host_and_alertmanager_auth_by_provider(tmp_path):
    def auth(d):
        d["integrations"]["alertmanager"]["auth"] = True
        d["holmes"]["tool_prefix"] = "podman"
    files = render.render(*_pack(auth, tmp_path))
    tools = _tools(files)
    assert "http://host.openshell.internal:19702/v1/logs/" in tools["podman_logs"]
    assert "-H @/tmp/sre-secrets/alertmanager/header http://host.openshell.internal:19701/api/v2/silences" in tools["alertmanager_silences"]
    policy = yaml.safe_load(files["openshell/holmes-policy.yaml"])
    hosts = [(e["host"], e["port"]) for e in policy["network_policies"]["sre-metrics"]["endpoints"]]
    assert ("host.openshell.internal", 19700) in hosts and ("host.openshell.internal", 19701) not in hosts   # AM: provider
    assert "prometheus/prometheus.yml" in files and "alertmanager/alertmanager.yml" in files
    files = render.render(*_pack(lambda d: None, tmp_path / "noauth"))
    hosts = [e["host"] + ":" + str(e["port"]) for e in yaml.safe_load(files["openshell/holmes-policy.yaml"])["network_policies"]["sre-metrics"]["endpoints"]]
    assert "host.openshell.internal:19701" in hosts                                          # no auth: a policy endpoint


def test_external_monitoring_keeps_the_packs_urls_and_the_sandbox_may_reach_them(tmp_path):
    def ext(d):
        d["integrations"]["prometheus"].update(mode="external", url="http://prom.example:9090")
        d["integrations"]["alertmanager"].update(mode="external", url="http://am.example:9093")
    files = render.render(*_pack(ext, tmp_path))
    assert "prometheus/prometheus.yml" not in files and "alertmanager/alertmanager.yml" not in files
    assert "http://am.example:9093/api/v2/silences" in _tools(files)["alertmanager_silences"]
    assert yaml.safe_load(files["holmes/config.yaml"])["toolsets"]["prometheus/metrics"]["config"]["prometheus_url"] == "http://prom.example:9090"
    eps = yaml.safe_load(files["openshell/holmes-policy.yaml"])["network_policies"]["sre-metrics"]["endpoints"]
    assert {("prom.example", 9090), ("am.example", 9093)} <= {(e["host"], e["port"]) for e in eps}


def test_bundled_prometheus_scrapes_the_observer_and_the_bridge_and_loads_every_rule_file():
    prom = yaml.safe_load(render.render(*_pack())["prometheus/prometheus.yml"])
    jobs = {j["job_name"]: j["static_configs"][0]["targets"][0] for j in prom["scrape_configs"]}
    assert jobs["sre-observer"] == "host.containers.internal:19702" and jobs["sre-bridge"] == "127.0.0.1:9110"
    assert "prometheus/rules/sre.json" in render.render(*_pack())                     # the product's own rules


def test_the_sandbox_policy_opens_only_the_metrics_ports_and_the_packs_read_only_egress():
    pol = yaml.safe_load(render.render(*_pack())["openshell/holmes-policy.yaml"])
    eps = pol["network_policies"]["sre-metrics"]["endpoints"]
    assert [e["port"] for e in eps] == [19700, 19701]
    assert all(r["allow"]["method"] in ("GET", "POST") for e in eps for r in e["rules"])
    own = pol["network_policies"]["sre-egress-0"]["endpoints"]
    assert [e["port"] for e in own] == [19706] and {r["allow"]["method"] for r in own[0]["rules"]} == {"GET"}
    assert "/tmp" in pol["filesystem_policy"]["read_write"] and "/" not in pol["filesystem_policy"]["read_write"]


def test_unsafe_values_and_clashing_toolset_names_are_refused(tmp_path):
    p, d = _pack()
    bad = copy.deepcopy(json.loads((V2 / "pack.json").read_text()))
    bad["holmes"]["model"] = "x y"
    with pytest.raises(render.RenderError, match="MODEL"):
        render.values(bad)
    (tmp_path / "x").mkdir()
    shutil.copytree(V2, tmp_path / "q")
    (tmp_path / "q" / "core.yaml").write_text("toolsets: {}\n")
    d = json.loads((tmp_path / "q" / "pack.json").read_text())
    d["holmes"]["toolsets"] = ["toolsets/deftfolk.yaml", "core.yaml"]
    (tmp_path / "q" / "pack.json").write_text(json.dumps(d))
    with pytest.raises(render.RenderError, match="core.yaml"):
        render.render(pack.load(tmp_path / "q" / "pack.json"), tmp_path / "q")


def test_the_gate_checksum_moves_with_anything_the_model_reads(tmp_path):
    p, d = _pack(lambda x: None, tmp_path)
    base = render.gate_sha(p, d)
    (d / "skills" / "searxng-down" / "SKILL.md").write_text("changed\n")
    assert render.gate_sha(p, d) != base
    base = render.gate_sha(p, d)
    (d / "toolsets" / "deftfolk.yaml").write_text("toolsets: {x: {}}\n")
    assert render.gate_sha(p, d) != base


def test_the_eval_gate_needs_a_matching_checksum_and_the_floor(tmp_path):
    p, d = _pack()
    sha = render.gate_sha(p, d)
    assert render.eval_ok(p, d, None)[0] is False
    assert render.eval_ok(p, d, {"gate_sha": "x", "pass_rate": 1})[0] is False
    assert render.eval_ok(p, d, {"gate_sha": sha, "pass_rate": 0.79})[0] is False
    assert render.eval_ok(p, d, {"gate_sha": sha, "pass_rate": 0.8})[0] is True


def test_core_rules_render_with_the_products_prefix_and_every_alert_names_an_existing_skill():
    files = render.render(*_pack())
    rules = json.loads(files["prometheus/rules/core.json"])
    alerts = [r for g in rules["groups"] for r in g["rules"]]
    assert alerts and all("@@" not in r["expr"] for r in alerts)
    assert any("deftfolk_sandbox_ready" in r["expr"] for r in alerts)
    rendered_skills = {k.split("/")[1] for k in files if k.startswith("skills/")}
    assert {r["annotations"]["skill"] for r in alerts} <= rendered_skills | {"searxng-down"}


def test_a_product_skill_replaces_the_core_skill_of_the_same_name(tmp_path):
    p, d = _pack(lambda x: None, tmp_path)
    (d / "skills" / "container-crashloop").mkdir()
    (d / "skills" / "container-crashloop" / "SKILL.md").write_text("---\nname: container-crashloop\ndescription: x\n---\n")
    assert "skills/container-crashloop/SKILL.md" not in render.render(p, d)
    assert "@@" not in render.render(*_pack())["skills/agent-sandbox/SKILL.md"]


def test_every_rendered_skill_has_frontmatter_holmesgpt_can_parse():
    # live (2026-12-27): a description with ": " in it made HolmesGPT drop the sre-self-health skill
    for rel, text in render.render(*_pack()).items():
        if rel.startswith("skills/") and rel.endswith("SKILL.md"):
            fm = yaml.safe_load(text.split("---")[1])
            assert isinstance(fm, dict) and fm.get("name") and fm.get("description"), rel


def test_a_toolset_file_without_toolsets_is_not_passed_to_holmesgpt():
    # live (2026-12-27): HolmesGPT failed every /api/chat request on a custom toolset file holding `toolsets: {}`
    cfg = yaml.safe_load(render.render(*_pack())["holmes/config.yaml"])
    assert all(not p.endswith("/deftfolk.yaml") for p in cfg["custom_toolsets"])
