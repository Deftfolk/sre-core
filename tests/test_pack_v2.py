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
    (lambda d: d["sandbox"]["egress"][0].update(rules=[{"method": "DELETE", "path": "/**"}]), "reads only"),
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


LOKI = {"grafana/loki": {"enabled": True, "config": {"api_url": "http://loki.internal:3100",
                                                     "api_key": "{{ env.SRE_TOOLSET_LOKI_KEY }}"}}}


def test_any_upstream_toolset_may_be_configured_but_credentials_never_live_in_the_pack():
    d = _v2()
    d["holmes"]["config"] = {"toolsets": LOKI}
    assert pack.validate(d) == [] and pack.toolset_env(d) == ["SRE_TOOLSET_LOKI_KEY"]
    d["holmes"]["builtin_toolsets"] = LOKI                                            # removed in 2.0
    assert any("holmes: unknown builtin_toolsets" in x for x in pack.validate(d))
    d = _v2()
    d["holmes"]["config"] = {"toolsets": {"kubernetes/core": {"enabled": True}, "openshift/core": {"enabled": True},
                                          "datadog/general": {"enabled": True, "config": {"site": "datadoghq.eu"}}},
                             "max_steps": 30}
    assert pack.validate(d) == []                                                     # the core does not choose tools
    for bad, problem in [
            ({"toolsets": {"bash": {"enabled": True}}}, "bash: cannot be enabled"),
            ({"toolsets": {"bash": {}}}, "bash: cannot be enabled"),                   # enabled unless it says false
            ({"toolsets": {"grafana/loki": {"config": {"api_url": "http://l:1", "api_key": "glsa_literal"}}}},
             "a credential"),
            ({"mcp_servers": {"x": {"config": {"url": "http://m:1", "headers": {"Authorization": "Bearer abc"}}}}},
             "a credential"),
            ({"toolsets": {"grafana/loki": {"config": {"api_url": "{{ env.HOME }}"}}}}, "may reference the environment"),
            ({"model": "x"}, "holmes.config.model: set by the core"),
            ({"custom_toolsets": []}, "holmes.config.custom_toolsets: set by the core"),
            ({"toolsets": []}, "holmes.config.toolsets: an object")]:
        d["holmes"]["config"] = bad
        assert any(problem in x for x in pack.validate(d)), (bad, pack.validate(d))
    d["holmes"]["config"] = {"toolsets": {"bash": {"enabled": False}}}
    assert pack.validate(d) == []


def test_every_credential_has_a_place_known_toolsets_or_sandbox_egress():
    d = _v2()
    d["holmes"]["config"] = {"toolsets": {"grafana/loki": {"enabled": True, "config": {"api_key": "{{ env.SRE_TOOLSET_LOKI_KEY }}"}}}}
    assert any("api_url: an http(s) URL" in x for x in pack.validate(d))           # a known source needs its host
    d["holmes"]["config"] = {"toolsets": {"servicenow/tables": {"enabled": True, "config": {
        "api_url": "https://acme.service-now.com", "api_key": "{{ env.SRE_TOOLSET_SNOW }}"}}}}
    assert any("SRE_TOOLSET_SNOW: nowhere to place it" in x for x in pack.validate(d))
    d["sandbox"]["egress"] = [{"host": "acme.service-now.com", "port": 443,
                               "credential": {"env": "SRE_TOOLSET_SNOW", "auth_style": "header", "header_name": "x-sn-apikey"}}]
    assert pack.validate(d) == [] and pack.toolset_env(d) == ["SRE_TOOLSET_SNOW"]
    for bad, problem in [
            ({"host": "h", "port": 1, "rules": [{"method": "DELETE", "path": "/**"}]}, "reads only"),
            ({"host": "h", "port": 1, "rules": [{"method": "PUT", "path": "/x"}]}, "reads only"),
            ({"host": "h", "port": 0}, "port"),
            ({"host": "h", "port": 1, "binaries": ["kubectl"]}, "absolute executable paths"),
            ({"host": "h", "port": 1, "binaries": ['/bin/x"}\n  evil: 1']}, "absolute executable paths"),
            ({"host": "h", "port": 1, "rules": [{"method": "GET", "path": '/x"\n'}]}, "reads only"),
            ({"host": "h", "port": 1, "credential": {"env": "OTHER", "auth_style": "bearer", "header_name": "authorization"}},
             "credential: {env: SRE_TOOLSET_"),
            ({"host": "h", "port": 1, "protocol": "graphql"}, "GraphQL endpoint's path"),
            ({"host": "h", "port": 1, "write": True}, "unknown write")]:
        d["sandbox"]["egress"] = [bad]
        assert any(problem in x for x in pack.validate(d)), (bad, pack.validate(d))


def test_upstream_config_renders_as_it_is_with_only_bash_forced_off_and_not_into_an_eval(tmp_path):
    import yaml
    from sre_core import render
    shutil.copytree(V2.parent, tmp_path / "p")
    f = tmp_path / "p" / "pack.json"
    before = render.gate_sha(pack.load(f), f.parent)
    d = json.loads(f.read_text())
    d["holmes"]["config"] = {"toolsets": {**LOKI, "kubernetes/core": {"enabled": True}}, "max_steps": 40,
                             "mcp_servers": {"cluster": {"description": "reads", "config": {"url": "http://mcp:8080/mcp",
                                                                                            "mode": "streamable-http"}}}}
    f.write_text(json.dumps(d))
    p = pack.load(f)
    cfg = yaml.safe_load(render.render(p, f.parent)["holmes/config.yaml"])
    assert cfg["toolsets"]["grafana/loki"] == {"enabled": True, "config": LOKI["grafana/loki"]["config"]}
    assert cfg["toolsets"]["kubernetes/core"] == {"enabled": True} and cfg["toolsets"]["bash"] == {"enabled": False}
    assert "openshift/core" not in cfg["toolsets"]                                    # upstream's default applies
    assert cfg["max_steps"] == 40 and cfg["mcp_servers"]["cluster"]["config"]["url"] == "http://mcp:8080/mcp"
    ev = yaml.safe_load(render.render(p, f.parent, eval_url="http://host.containers.internal:1")["holmes/config.yaml"])
    assert "grafana/loki" not in ev["toolsets"] and "mcp_servers" not in ev        # an eval replays fixtures only
    assert ev["toolsets"]["kubernetes/core"] == {"enabled": False}
    assert render.gate_sha(p, f.parent) != before                    # the model gains tools: the eval must re-run


def test_sandbox_egress_becomes_policy_or_a_placeholder_credential(tmp_path):
    import yaml
    from sre_core import render
    shutil.copytree(V2.parent, tmp_path / "p")
    f = tmp_path / "p" / "pack.json"
    d = json.loads(f.read_text())
    d["holmes"]["config"] = {"toolsets": {"kubernetes/core": {"enabled": True}}}
    d["sandbox"]["egress"] = [
        {"host": "api.cluster.example", "port": 6443, "binaries": ["/usr/local/bin/kubectl"],
         "rules": [{"method": "GET", "path": "/api/**"}, {"method": "GET", "path": "/apis/**"}],
         "credential": {"env": "SRE_TOOLSET_KUBE", "auth_style": "bearer", "header_name": "authorization"}},
        {"host": "thanos.example", "port": 9091,
         "rules": [{"method": "GET", "path": "/api/v1/**"}, {"method": "POST", "path": "/api/v1/query_range"}]}]
    f.write_text(json.dumps(d))
    out = render.render(pack.load(f), f.parent)
    prof = yaml.safe_load(out["openshell/profile-toolsets.yaml"])
    assert [c["env_vars"] for c in prof["credentials"]] == [["SRE_TOOLSET_KUBE"]]
    assert prof["endpoints"][0]["host"] == "api.cluster.example"
    assert {r["allow"]["method"] for r in prof["endpoints"][0]["rules"]} == {"GET"}
    assert {"path": "/usr/local/bin/kubectl"} in prof["binaries"]
    pol = yaml.safe_load(out["openshell/holmes-policy.yaml"])["network_policies"]
    own = [v for k, v in pol.items() if k.startswith("sre-egress-")]
    assert len(own) == 1 and own[0]["endpoints"][0]["host"] == "thanos.example"
    assert own[0]["binaries"] == [{"path": "/usr/local/bin/python3*"}, {"path": "/venv/bin/python*"}]
    assert "thanos.example" not in [e["host"] for e in pol["sre-metrics"]["endpoints"]]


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
    d["holmes"]["config"] = {"toolsets": {**LOKI,
        "datadog/logs": {"enabled": True, "config": {"api_key": "{{ env.SRE_TOOLSET_DD_API }}",
                                                     "app_key": "{{ env.SRE_TOOLSET_DD_APP }}"}},
        "newrelic": {"enabled": True, "config": {"api_key": "{{ env.SRE_TOOLSET_NR }}", "account_id": "1"}},
        "victorialogs": {"enabled": True, "config": {"api_url": "http://vl.internal:9428"}}}}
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
