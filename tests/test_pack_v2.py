"""sre-pack/v2 (docs/PLAN.md A1): what a runnable product declares. v1 packs load exactly as before."""

from __future__ import annotations

import copy
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import pack  # noqa: E402

V1 = ROOT / "tests" / "fixtures" / "deftfolk-pack.json"
V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2" / "pack.json"


def test_a_v1_pack_still_loads_to_the_same_mapping():
    data = json.loads(V1.read_text())
    assert pack.validate(data) == []
    loaded = pack.load(V1)
    assert loaded["schema"] == pack.SCHEMA and loaded["integrations"]["prometheus"] == data["integrations"]["prometheus"]
    assert pack.referenced_paths(data) == []


def test_a_v2_pack_loads_with_every_section_and_its_files():
    p = pack.load(V2)
    assert p["schema"] == pack.SCHEMA_V2 and p["holmes"]["placement"] == "sandbox"
    assert p["chat"]["bots"]["actuator"] == "sre-actuator" and p["namespace"]["metric_prefix"] == "deftfolk"
    assert {n for n, _, _ in pack.referenced_paths(json.loads(V2.read_text()))} >= {"actions.catalog", "paths.skills"}


def _v2():
    return json.loads(V2.read_text())


@pytest.mark.parametrize("mutate,problem", [
    (lambda d: d.pop("install"), "missing install"),
    (lambda d: d["namespace"].pop("metric_prefix"), "missing metric_prefix"),
    (lambda d: d["integrations"].update(prometheus="http://127.0.0.1:1"), "integrations.prometheus: an object"),
    (lambda d: d["integrations"]["prometheus"].update(mode="cloud"), "prometheus.mode"),
    (lambda d: d["integrations"]["alertmanager"].update(intake="push"), "intake"),
    (lambda d: d["integrations"]["chat"].update(kind="slack"), "chat.kind"),
    (lambda d: d["integrations"]["openshell"].update(mode="managed"), "openshell.mode"),
    (lambda d: d["integrations"].pop("openshell"), "integrations.openshell: {mode: bundled"),
    (lambda d: d["holmes"].update(toolsets=["/etc/passwd"]), "relative to the pack"),
    (lambda d: d["holmes"].update(model_list="../secrets.yaml"), "relative to the pack"),
    (lambda d: d["routing"].update(skill_by_alert=[["(", "x"]]), "bad regex"),
    (lambda d: d["observer"].update(redact=["["]), "bad regex"),
    (lambda d: d["chat"]["bots"].update(actuator="sre"), "its own identity"),
    (lambda d: d["people"].update(approvers=[]), "at least one"),
    (lambda d: d["actions"].update(signer="anyone"), "actions.signer"),
    (lambda d: d["eval"].update(min_pass_rate=0.5), "never lower it"),
    (lambda d: d["eval"].update(runs=2), "odd number"),
    (lambda d: d["sandbox"]["extra_endpoints"][0].update(methods=["POST"]), "read-only only"),
    (lambda d: d["budgets"].update(daily_cap=0), "budgets.daily_cap"),
    (lambda d: d.update(extra=1), "unknown extra"),
])
def test_an_invalid_v2_pack_is_refused_and_says_why(mutate, problem):
    d = _v2()
    mutate(d)
    assert any(problem in x for x in pack.validate(d)), pack.validate(d)


def test_a_v2_pack_whose_files_are_missing_is_refused(tmp_path):
    shutil.copytree(V2.parent, tmp_path / "p")
    (tmp_path / "p" / "catalog.json").unlink()
    shutil.rmtree(tmp_path / "p" / "skills")
    with pytest.raises(pack.PackError) as e:
        pack.load(tmp_path / "p" / "pack.json")
    assert "actions.catalog: catalog.json is not a file" in str(e.value) and "paths.skills" in str(e.value)


def test_the_sandbox_section_is_optional():
    d = _v2()
    d.pop("sandbox")
    assert pack.validate(d) == []
    assert copy.deepcopy(d) == d


def test_observer_namespaces_name_the_kubernetes_workloads():
    d = _v2()
    d["observer"]["namespaces"] = ["app"]
    assert pack.validate(d) == []
    d["observer"]["namespaces"] = ["Bad_Name"]
    assert any("observer.namespaces" in x for x in pack.validate(d))




def test_flow_is_optional_and_validated():
    d = _v2()
    assert "flow" not in d and pack.validate(d) == []
    d["flow"] = {"enabled": True, "port": 19707, "ui_port": 19708}
    assert pack.validate(d) == []
    for bad, problem in [({"enabled": "yes", "port": 19707}, "flow.enabled"), ({"enabled": True}, "missing port"),
                         ({"enabled": True, "port": 0}, "flow.port"), ({"enabled": True, "port": 1, "ui_port": -1}, "flow.ui_port"),
                         ({"enabled": True, "port": 1, "extra": 1}, "unknown extra")]:
        d["flow"] = bad
        assert any(problem in x for x in pack.validate(d)), (bad, pack.validate(d))
    d["flow"] = {"enabled": True, "port": 19707}
    d["actions"]["signer"] = "bridge"
    assert any("flow.enabled needs actions.signer: actuator" in x for x in pack.validate(d))


def test_flow_renders_temporals_dynamic_config_only_when_enabled(tmp_path):
    from sre_core import render
    shutil.copytree(V2.parent, tmp_path / "p")
    f = tmp_path / "p" / "pack.json"
    assert "temporal/dynamicconfig.yaml" not in render.render(pack.load(f), f.parent)
    d = json.loads(f.read_text())
    d["flow"] = {"enabled": True, "port": 19707}
    f.write_text(json.dumps(d))
    out = render.render(pack.load(f), f.parent)
    assert out["temporal/dynamicconfig.yaml"].count("limit.maxIDLength") == 1 and "forceSearchAttributes" not in out["temporal/dynamicconfig.yaml"]


LOKI = {"grafana/loki": {"config": {"api_url": "http://loki.internal:3100", "api_key": "{{ env.SRE_TOOLSET_LOKI_KEY }}"}}}


def test_builtin_toolsets_are_allowlisted_and_their_credentials_never_live_in_the_pack():
    d = _v2()
    d["holmes"]["builtin_toolsets"] = LOKI
    assert pack.validate(d) == []                                                     # sandboxed (the fixture)
    d["holmes"]["builtin_toolsets"] = {"grafana/loki": {"config": {"api_key": "{{ env.SRE_TOOLSET_LOKI_KEY }}"}}}
    assert any("api_url: an http(s) URL" in x for x in pack.validate(d))           # the egress rule needs a host
    d["holmes"]["builtin_toolsets"] = {"elasticsearch/data": {"config": {"api_url": "https://es:9200",
                                                                         "password": "{{ env.SRE_TOOLSET_ES_PW }}"}}}
    assert any("password cannot be placed by the sandbox yet" in x for x in pack.validate(d))
    d["holmes"]["builtin_toolsets"] = LOKI
    assert pack.toolset_env(d["holmes"]) == ["SRE_TOOLSET_LOKI_KEY"]
    for bad, problem in [
            ({"kubernetes/core": {"config": {"x": "y"}}}, "not a read-only built-in"),
            ({"datadog/general": {"config": {"api_url": "u"}}}, "not a read-only built-in"),
            ({"grafana/loki": {"config": {"api_url": "u", "api_key": "glsa_literal_secret"}}}, "a credential"),
            ({"grafana/loki": {"config": {"api_url": "{{ env.HOME }}"}}}, "only credentials"),
            ({"grafana/loki": {"config": {}}}, "a non-empty object"),
            ({"grafana/loki": {"config": {"api_url": "u"}, "enabled": True}}, "unknown enabled")]:
        d["holmes"]["builtin_toolsets"] = bad
        assert any(problem in x for x in pack.validate(d)), (bad, pack.validate(d))


def test_builtin_toolsets_render_into_holmes_config_but_not_into_an_eval(tmp_path):
    import yaml
    from sre_core import render
    shutil.copytree(V2.parent, tmp_path / "p")
    f = tmp_path / "p" / "pack.json"
    before = render.gate_sha(pack.load(f), f.parent)
    d = json.loads(f.read_text())
    d["holmes"]["builtin_toolsets"] = LOKI
    f.write_text(json.dumps(d))
    p = pack.load(f)
    cfg = yaml.safe_load(render.render(p, f.parent)["holmes/config.yaml"])
    assert cfg["toolsets"]["grafana/loki"] == {"enabled": True, "config": LOKI["grafana/loki"]["config"]}
    assert cfg["toolsets"]["bash"] == {"enabled": False} and cfg["toolsets"]["kubernetes/core"] == {"enabled": False}
    ev = yaml.safe_load(render.render(p, f.parent, eval_url="http://host.containers.internal:1")["holmes/config.yaml"])
    assert "grafana/loki" not in ev["toolsets"]
    assert render.gate_sha(p, f.parent) != before                    # the model gains tools: the eval must re-run


def test_openshell_bundled_or_the_products_own_gateway_and_the_cli_the_observer_and_actuator_share():
    d = _v2()
    assert d["integrations"]["openshell"] == {"mode": "bundled", "gateway_port": 19705} and pack.validate(d) == []
    root = Path(d["namespace"]["state_root"]).expanduser()
    assert pack.openshell_cli(d) == root / "sre" / "openshell" / "os"
    assert pack.openshell_ca(d) == root / "sre" / "openshell" / "tls" / "ca.crt"
    d["integrations"]["openshell"]["cli"] = "openshell/os"
    assert any("not for mode bundled" in x for x in pack.validate(d))
    d["integrations"]["openshell"] = {"mode": "external", "gateway_port": 18870, "cli": "openshell/os",
                                      "ca_file": "openshell/tls/ca.crt", "node_container": "openshell-k3s-k3s"}
    assert pack.validate(d) == []                                       # the product's own gateway: an `sre` workspace
    assert pack.openshell_cli(d) == root / "openshell/os" and pack.openshell_ca(d) == root / "openshell/tls/ca.crt"
    d["integrations"]["openshell"].pop("ca_file")
    assert any("mode external needs cli" in x for x in pack.validate(d))
    d["integrations"]["openshell"] = {"mode": "bundled", "gateway_port": 19705, "host_gateway_ip": "999.1.1.1"}
    assert any("host_gateway_ip" in x for x in pack.validate(d))


def test_openshell_is_mandatory_since_1_0():
    d = _v2()
    d["holmes"]["placement"] = "pod"
    assert any("holmes.placement: sandbox (OpenShell is mandatory since sre-core 1.0" in x for x in pack.validate(d))
    d = _v2()
    d["integrations"]["openshell"] = {"mode": "off"}
    assert any("integrations.openshell: {mode: bundled" in x and "MIGRATION-1.0" in x for x in pack.validate(d))



def test_sandboxed_toolsets_get_egress_and_a_credential_profile_with_placeholders_only(tmp_path):
    import yaml
    from sre_core import render
    shutil.copytree(V2.parent, tmp_path / "p")
    f = tmp_path / "p" / "pack.json"
    d = json.loads(f.read_text())
    d["holmes"]["builtin_toolsets"] = {**LOKI,
        "datadog/logs": {"config": {"api_key": "{{ env.SRE_TOOLSET_DD_API }}", "app_key": "{{ env.SRE_TOOLSET_DD_APP }}"}},
        "newrelic": {"config": {"api_key": "{{ env.SRE_TOOLSET_NR }}", "account_id": "1"}},
        "victorialogs": {"config": {"api_url": "http://vl.internal:9428"}}}
    f.write_text(json.dumps(d))
    out = render.render(pack.load(f), f.parent)
    prof = yaml.safe_load(out["openshell/profile-toolsets.yaml"])
    creds = {c["env_vars"][0]: (c["auth_style"], c["header_name"]) for c in prof["credentials"]}
    assert creds == {"SRE_TOOLSET_LOKI_KEY": ("bearer", "authorization"), "SRE_TOOLSET_DD_API": ("header", "dd-api-key"),
                     "SRE_TOOLSET_DD_APP": ("header", "dd-application-key"), "SRE_TOOLSET_NR": ("header", "api-key")}
    eps = {e["host"]: e for e in prof["endpoints"]}
    assert eps["loki.internal"]["port"] == 3100 and eps["api.datadoghq.com"]["port"] == 443
    assert {"method": "POST", "path": "/api/v2/logs/events/search"} in [r["allow"] for r in eps["api.datadoghq.com"]["rules"]]
    assert all(r["allow"]["method"] in ("GET", "POST") for e in eps.values() for r in e.get("rules", []))
    assert eps["api.newrelic.com"]["protocol"] == "graphql" and eps["api.newrelic.com"]["access"] == "read-only"
    assert "vl.internal" not in eps                                                   # no credential: in the policy
    policy = yaml.safe_load(out["openshell/holmes-policy.yaml"])
    hosts = [e["host"] for e in policy["network_policies"]["sre-metrics"]["endpoints"]]
    assert "vl.internal" in hosts and "loki.internal" not in hosts
    assert "glsa" not in out["openshell/profile-toolsets.yaml"] and "{{" not in out["openshell/profile-toolsets.yaml"]
