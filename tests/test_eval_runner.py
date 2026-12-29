"""The eval runner (docs/PLAN.md C1): orchestration with a fake podman, observer and HolmesGPT. No podman, no network."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sre_core import eval_runner as er  # noqa: E402
from sre_core import evals, render  # noqa: E402
from sre_core import pack as packs  # noqa: E402

V2 = ROOT / "tests" / "fixtures" / "deftfolk-v2"
IMAGE = "ghcr.io/example/sre-core@sha256:" + "a" * 64
MODEL_KEY = "sk-model-key-never-on-argv-0123456789"
SIGN_KEY = b"eval-result-key-0123456789abcdef"

QUESTION = {"description": "a question", "question": "Why does worker restart?",
            "fixtures": {"ps": [{"Name": "q-worker", "Restarts": 4}], "logs": {"q-worker": "QUESTION-LOGS"}},
            "expect": {"root_cause": ["QUESTION-LOGS"], "must_call": ["deftfolk_logs"]}}


@pytest.fixture
def pack_dir(tmp_path, monkeypatch):
    """The test pack (its state root under a tmp HOME), one question case of its own beside the core's cases."""
    monkeypatch.setenv("HOME", str(tmp_path))
    d = tmp_path / "pack"
    shutil.copytree(V2, d)
    (d / "evals" / "cases").mkdir(parents=True, exist_ok=True)
    (d / "evals" / "cases" / "pack-question.json").write_text(json.dumps(QUESTION))
    (tmp_path / "model.env").write_text(f"# the product's\nOPENAI_API_BASE=https://model.example/v1\n"
                                        f"OPENAI_API_KEY='{MODEL_KEY}'\nSRE_MODEL=openai/the-model\n")
    (tmp_path / "eval.key").write_bytes(SIGN_KEY + b"\n")
    return d


class FakeProc:
    def __init__(self):
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self):
        self.stopped = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.stopped = True


class World:
    """Fake podman, observer process and HolmesGPT. HolmesGPT 'answers' with what the fixtures observer holds at
    the moment it is asked, so a case only passes when its own fixtures are in place."""

    def __init__(self, answer="right", run_rc=0, holmes_up=True, raise_in_ask=None):
        self.podman_calls, self.spawned, self.asked, self.env_files = [], [], [], []
        self.answer, self.run_rc, self.holmes_up, self.raise_in_ask = answer, run_rc, holmes_up, raise_in_ask
        self.exits = False
        self.proc, self.now, self.lines = FakeProc(), 0.0, []

    @property
    def fixtures(self) -> Path:
        argv = self.spawned[0][0]
        return Path(argv[argv.index("--fixtures") + 1])

    def podman(self, argv):
        self.podman_calls.append(list(argv))
        if argv[:2] == ["podman", "run"]:
            f = Path(argv[argv.index("--env-file") + 1])
            self.env_files.append((f, stat.S_IMODE(f.stat().st_mode), f.read_text()))
            cfg = Path(argv[argv.index("-v") + 1].split(":")[0])
            self.config_yaml = (cfg / "holmes" / "config.yaml").read_text()
            self.core_yaml = (cfg / "holmes" / "toolsets" / "core.yaml").read_text()
        if argv[:2] == ["podman", "inspect"]:
            return subprocess.CompletedProcess(argv, 0, "false\n" if self.exits else "true\n", "")
        if argv[:2] == ["podman", "logs"]:
            return subprocess.CompletedProcess(argv, 0, "", "No such command 'python'.")
        return subprocess.CompletedProcess(argv, self.run_rc if argv[1] == "run" else 0, "cid\n",
                                           "boom" if self.run_rc else "")

    def spawn(self, argv, env):
        self.spawned.append((argv, env))
        return self.proc

    def healthy(self, url):
        return self.holmes_up or "/healthz" in url and self.spawned and str(self.port(url)) in self.spawned[0][0]

    @staticmethod
    def port(url):
        return int(url.rsplit(":", 1)[1].split("/")[0])

    def sleep(self, s):
        self.now += s

    def clock(self):
        return self.now

    def _observed(self) -> str:
        return " ".join(sorted(p.read_text() for p in self.fixtures.iterdir()))

    def sender(self, base, api_key):
        self.holmes_key = api_key

        def stream(body):
            self.asked.append(("alert", body["ask"], sorted(p.name for p in self.fixtures.iterdir())))
            if self.raise_in_ask:
                raise self.raise_in_ask
            yield "tool_calling_result", {"tool_name": "deftfolk_inspect", "result": {"status": "success"}}
            seen = self._observed()
            text = ("The container was OOMKilled: it ran out of memory." if self.answer == "right" and "OOMKilled" in seen
                    else "The cause is unclear.")
            yield "ai_answer_end", {"analysis": text}

        def chat(body):
            self.asked.append(("question", body["ask"], sorted(p.name for p in self.fixtures.iterdir())))
            seen = self._observed()
            return {"analysis": "The logs say QUESTION-LOGS." if self.answer == "right" and "QUESTION-LOGS" in seen
                    else "unclear", "tool_calls": [{"tool_name": "deftfolk_logs", "result": {"status": "success"}}]}
        return stream, chat

    def deps(self, prompts=None):
        fake = SimpleNamespace(incident_prompt=lambda a: "INCIDENT " + json.dumps(a["labels"], sort_keys=True),
                               chat_prompt=lambda q, asker: f"{asker} QUESTION {q}", slash_asker=lambda u: f"@{u}",
                               clean_answer=lambda s: s.strip())
        return er.Deps(podman=self.podman, spawn=self.spawn, healthy=self.healthy, sender=self.sender,
                       prompts=prompts or (lambda f: fake), sleep=self.sleep, clock=self.clock, say=self.lines.append)


def _run(pack_dir, world, **kw):
    kw.setdefault("names", ["core-container-oom", "pack-question"])
    return er.run(pack_dir / "pack.json", image=IMAGE, model_env=pack_dir.parent / "model.env", runs=kw.pop("runs", 3),
                  key_file=kw.pop("key_file", pack_dir.parent / "eval.key"), deps=world.deps(kw.pop("prompts", None)), **kw)


def _removed(world):
    return [c for c in world.podman_calls if c[:3] == ["podman", "rm", "-f"]]


def test_a_full_run_is_signed_bound_to_the_gate_and_opens_it(pack_dir):
    w = World()
    assert _run(pack_dir, w, names=None) in (0, 1)              # the core's other cases fail against this fake
    last = pack_dir.parent / ".deftfolk" / "sre" / "eval" / "last.json"
    res = json.loads(last.read_text())
    pack = packs.load(pack_dir / "pack.json")
    assert res["gate_sha"] == render.gate_sha(pack, pack_dir) and evals.verify(SIGN_KEY, res)
    assert res["model"] == "openai/the-model" and res["image"] == IMAGE
    assert stat.S_IMODE(last.stat().st_mode) == 0o600
    assert {r["case"] for r in res["results"]} >= {"core-container-oom", "pack-question"}
    assert next(r for r in res["results"] if r["case"] == "core-container-oom")["pass"]
    tampered = {**res, "pass_rate": 1.0, "passed": res["cases"]}
    assert not evals.verify(SIGN_KEY, tampered)


def test_fixtures_are_swapped_per_case_and_cases_pass_on_their_own_fixtures(pack_dir, tmp_path):
    w = World()
    assert _run(pack_dir, w, out=tmp_path / "r.json") == 0
    alert = [a for a in w.asked if a[0] == "alert"]
    question = [a for a in w.asked if a[0] == "question"]
    assert len(alert) == 3 and len(question) == 3                         # runs per case
    assert all("inspect__app-worker.txt" in a[2] and "alerts.txt" in a[2] for a in alert)
    assert all("inspect__app-worker.txt" not in q[2] and "alerts.txt" not in q[2] and "logs__q-worker.txt" in q[2]
               for q in question)
    assert "@eval QUESTION Why does worker restart?" in question[0][1]      # the bridge's /sre framing
    res = json.loads((tmp_path / "r.json").read_text())
    assert res["pass_rate"] == 1.0 and res["gate_sha"] == er.PARTIAL      # a partial run never opens the gate
    ok, why = render.eval_ok(packs.load(pack_dir / "pack.json"), pack_dir, res)
    assert not ok and "changed" in why


def test_the_seed_holds_every_case_route_before_holmes_starts(pack_dir):
    w = World()
    seen = {}
    orig = w.podman

    def podman(argv):
        if argv[:2] == ["podman", "run"]:
            seen["files"] = sorted(p.name for p in w.fixtures.iterdir())
        return orig(argv)
    w.podman = podman
    _run(pack_dir, w)
    assert {"ps.txt", "sandboxes.txt", "inspect__app-worker.txt", "logs__q-worker.txt"} <= set(seen["files"])
    assert "alerts.txt" not in seen["files"]


def test_the_model_key_is_never_on_argv_and_the_env_file_is_private_and_gone(pack_dir, tmp_path):
    w = World()
    _run(pack_dir, w, out=tmp_path / "r.json")
    argvs = [*w.podman_calls, *(a for a, _ in w.spawned)]
    assert all(MODEL_KEY not in " ".join(map(str, a)) and w.holmes_key not in " ".join(map(str, a)) for a in argvs)
    (envf, mode, text), = w.env_files
    assert mode == 0o600 and f"OPENAI_API_KEY={MODEL_KEY}\n" in text and "SRE_MODEL=openai/the-model" in text
    assert f"HOLMES_API_KEY={w.holmes_key}" in text and not envf.exists()
    assert MODEL_KEY not in (tmp_path / "r.json").read_text() and MODEL_KEY not in " ".join(w.lines)


def test_the_container_is_hardened_and_reaches_only_the_fixtures_observer(pack_dir, tmp_path):
    w = World()
    _run(pack_dir, w, out=tmp_path / "r.json")
    run = next(c for c in w.podman_calls if c[:2] == ["podman", "run"])
    assert {"--read-only", "--cap-drop", "--tmpfs", "--user"} <= set(run) and run[run.index("--user") + 1] == "65534:65534"
    assert run[run.index("-p") + 1].startswith("127.0.0.1:") and IMAGE in run
    assert run[run.index("--entrypoint") + 1] == "python" and run[run.index(IMAGE) + 1:] == ["-u", "server.py"]
    assert any(a.endswith(":/etc/sre-agent:ro") for a in run)
    obs = w.spawned[0][0]
    port = obs[obs.index("--port") + 1]
    assert f"@http://host.containers.internal:{port}/v1/ps" not in w.core_yaml        # sanity: header, then URL
    assert f"http://host.containers.internal:{port}/v1/ps" in w.core_yaml
    assert f"http://host.containers.internal:{port}/api/v2/alerts" in w.core_yaml
    # Prometheus is on and is the fixtures observer too (the case's frozen series, eval_prometheus)
    assert "enabled: true\n    subtype: prometheus" in w.config_yaml
    assert f"prometheus_url: http://host.containers.internal:{port}" in w.config_yaml


@pytest.mark.parametrize("world", [
    World(run_rc=125),                                    # podman run fails
    World(holmes_up=False),                               # HolmesGPT never answers /healthz
])
def test_the_container_is_removed_and_the_observer_stopped_when_setup_fails(pack_dir, tmp_path, world):
    with pytest.raises(er.EvalError):
        _run(pack_dir, world, out=tmp_path / "r.json")
    assert len(_removed(world)) == 1 and world.proc.stopped and not (tmp_path / "r.json").exists()


def test_a_container_that_exits_fails_at_once_with_its_last_log_lines(pack_dir, tmp_path):
    w = World(holmes_up=False)
    w.exits = True
    with pytest.raises(er.EvalError, match="exited before it answered: No such command"):
        _run(pack_dir, w, out=tmp_path / "r.json")
    assert len(_removed(w)) == 1 and w.proc.stopped


def test_the_container_is_removed_when_a_case_raises(pack_dir, tmp_path):
    w = World(raise_in_ask=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _run(pack_dir, w, out=tmp_path / "r.json")
    assert len(_removed(w)) == 1 and w.proc.stopped


def test_holmes_errors_fail_the_case_and_the_exit_code_follows_the_floor(pack_dir, tmp_path):
    w = World(raise_in_ask=OSError("down"))
    assert _run(pack_dir, w, names=["core-container-oom"], out=tmp_path / "r.json") == 1
    assert len(_removed(w)) == 1
    res = json.loads((tmp_path / "r.json").read_text())
    assert res["pass_rate"] == 0.0 and res["failures"]["core-container-oom"]


def test_a_wrong_answer_exits_1_and_names_why(pack_dir, tmp_path):
    w = World(answer="wrong")
    assert _run(pack_dir, w, out=tmp_path / "r.json") == 1
    answers = json.loads((tmp_path / "r.answers.json").read_text())
    assert answers and all(x["answer"] and x["why"] and "tools" in x for c in answers for x in c["results"])
    assert stat.S_IMODE((tmp_path / "r.answers.json").stat().st_mode) == 0o600
    assert "answer" not in json.dumps(json.loads((tmp_path / "r.json").read_text()))   # the signed result stays small
    res = json.loads((tmp_path / "r.json").read_text())
    assert res["failures"]["core-container-oom"] == ["root cause not asserted"]
    assert any(line.startswith("FAIL core-container-oom (0/3)") for line in w.lines)


@pytest.mark.parametrize("minimum", [0.8, 1.0])
def test_half_passing_is_below_the_floor_and_the_packs_minimum(pack_dir, tmp_path, minimum):
    data = json.loads((pack_dir / "pack.json").read_text())
    data["eval"]["min_pass_rate"] = minimum
    (pack_dir / "pack.json").write_text(json.dumps(data))
    w = World()
    orig = w.sender

    def half(base, key):                              # the alert case passes, the question case fails: 50 %
        stream, _ = orig(base, key)
        return stream, lambda body: {"analysis": "unclear", "tool_calls": []}
    w.sender = half
    assert _run(pack_dir, w, out=tmp_path / "r.json") == 1
    assert json.loads((tmp_path / "r.json").read_text())["pass_rate"] == 0.5


def test_without_a_key_the_result_is_unsigned_and_says_so(pack_dir, tmp_path):
    w = World()
    assert _run(pack_dir, w, key_file=None, out=tmp_path / "r.json") == 0
    assert "sig" not in json.loads((tmp_path / "r.json").read_text()) and any("UNSIGNED" in x for x in w.lines)


@pytest.mark.parametrize("change,msg", [
    ({"image": "ghcr.io/example/sre-core:latest"}, "digest"),
    ({"names": ["no-such-case"]}, "no such case"),
    ({"runs": -1}, "at least 1"),
])
def test_bad_inputs_are_refused_before_anything_starts(pack_dir, tmp_path, change, msg):
    w = World()
    kw = {"image": IMAGE, "names": ["core-container-oom"], "runs": 1, **change}
    with pytest.raises(er.EvalError, match=msg):
        er.run(pack_dir / "pack.json", model_env=tmp_path / "model.env", key_file=None, out=tmp_path / "r.json",
               deps=w.deps(), **kw)
    assert not w.podman_calls and not w.spawned


def test_a_model_env_without_the_key_is_refused(pack_dir, tmp_path):
    (tmp_path / "model.env").write_text("OPENAI_API_BASE=https://model.example/v1\n")
    with pytest.raises(er.EvalError, match="OPENAI_API_KEY"):
        _run(pack_dir, World(), out=tmp_path / "r.json")


def test_prompts_come_from_the_bridge_as_production_builds_them(tmp_path):
    """The default prompts are the bridge's prompting module, loaded for the pack through SRE_PACK_FILE."""
    w = World()
    (tmp_path / "model.env").write_text(f"OPENAI_API_BASE=https://m.example/v1\nOPENAI_API_KEY={MODEL_KEY}\n")
    er.run(V2 / "pack.json", image=IMAGE, model_env=tmp_path / "model.env", runs=1, names=["core-container-oom"],
           out=tmp_path / "r.json", deps=er.Deps(podman=w.podman, spawn=w.spawn, healthy=w.healthy, sender=w.sender,
                                                 sleep=w.sleep, clock=w.clock, say=w.lines.append))
    from sre_core.bridge import prompting
    case = evals.load_cases(evals.CORE_CASES, ["core-container-oom"], {"TOOL_PREFIX": "deftfolk"})[0]
    assert w.asked[0][1] == prompting.incident_prompt(case["alert"])


def test_the_cli_verifies_a_result_and_a_tampered_one_exits_3(tmp_path):
    res = evals.sign(SIGN_KEY, evals.summarize([{"case": "a", "pass": True, "wins": 3, "runs": 3}], "sha", "m", IMAGE))
    (tmp_path / "k").write_bytes(SIGN_KEY)
    (tmp_path / "ok.json").write_text(json.dumps(res))
    (tmp_path / "bad.json").write_text(json.dumps({**res, "gate_sha": "other"}))
    assert evals.main(["verify", str(tmp_path / "ok.json"), "--key-file", str(tmp_path / "k")]) == 0
    assert evals.main(["verify", str(tmp_path / "bad.json"), "--key-file", str(tmp_path / "k")]) == 3
    assert evals.main(["verify", str(tmp_path / "missing.json"), "--key-file", str(tmp_path / "k")]) == 3


def test_the_cli_run_exits_2_when_the_eval_cannot_run(tmp_path, capsys):
    (tmp_path / "model.env").write_text("OPENAI_API_BASE=x\n")
    assert evals.main(["run", str(V2 / "pack.json"), "--image", IMAGE, "--model-env", str(tmp_path / "model.env"),
                       "--out", str(tmp_path / "r.json")]) == 2
    assert "OPENAI_API_KEY" in capsys.readouterr().err


def test_the_eval_rendering_changes_only_endpoints_and_keeps_the_production_checksum():
    pack = packs.load(V2 / "pack.json")
    prod = render.render(pack, V2)
    ev = render.render(pack, V2, "http://host.containers.internal:40001")
    assert "openshell/holmes-policy.yaml" in prod and "openshell/holmes-policy.yaml" not in ev   # pod placement
    assert "host.openshell.internal" not in ev["holmes/toolsets/core.yaml"]
    assert "enabled: true\n    subtype: prometheus" in prod["holmes/config.yaml"]
    assert set(k for k in ev if k.startswith("skills/")) == set(k for k in prod if k.startswith("skills/"))
    assert "127.0.0.1:9\n" not in prod["holmes/config.yaml"]


def test_the_observer_takes_another_port_only_in_fixtures_mode(tmp_path):
    from sre_core.observer import server
    with pytest.raises(SystemExit) as exc:
        server.main(["--pack", str(V2 / "pack.json"), "--token-file", str(tmp_path / "t"), "--port", "1"])
    assert exc.value.code == 2


def test_every_case_keeps_answering_the_toolset_prerequisite_routes():
    # live (2026-12-25): a case without a sandboxes fixture left HolmesGPT's sandbox toolset FAILED for later cases
    from sre_core import eval_runner
    plain = {"name": "a", "alert": {"labels": {"alertname": "X"}}, "fixtures": {"ps": [{"Name": "app"}]}, "expect": {}}
    files = eval_runner.case_fixtures(plain)
    assert files["sandboxes.txt"] == "[]" and "app" in files["ps.txt"]                   # own ps, empty sandboxes
    own = {**plain, "fixtures": {"sandboxes": [{"name": "hermes"}]}}
    assert "hermes" in eval_runner.case_fixtures(own)["sandboxes.txt"] and eval_runner.case_fixtures(own)["ps.txt"] == "[]"


def test_the_incident_memory_answers_from_startup_and_in_every_case_like_the_bridge(tmp_path):
    # an adopter's real eval (2026-12-29): /v1/incidents was 404 at startup, so the incident-memory toolset's
    # prerequisite failed and stayed FAILED for the whole run
    from sre_core import eval_runner as er
    from sre_core.observer import server
    seed = er.seed_fixtures([{"name": "c", "fixtures": {}}])
    assert json.loads(seed["history.json"]) == {"investigations": [], "state": {}}
    assert "history.json" in er.case_fixtures({"name": "c", "fixtures": {}})
    f = tmp_path / "history.json"
    f.write_text(seed["history.json"])
    code, body = server._frozen_history(f, ["v1", "incidents"], {"days": "1"})
    assert code == 200 and "no incidents recorded" in body
