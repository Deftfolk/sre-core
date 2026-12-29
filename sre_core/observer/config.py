"""The observer's configuration, set once at start from the product pack (configure()) and read by every module
at call time as `config.NAME`. Nothing product-specific is hard-coded in the observer."""

from __future__ import annotations

import re
from collections.abc import Mapping
import os
from pathlib import Path
from typing import Any

PODS: frozenset[str] = frozenset()
NAMESPACES: tuple[str, ...] = ()          # set: read those Kubernetes namespaces instead of the local Podman host
LABEL_PREFIX = ""
METRIC_PREFIX = "sre"
STATE_ROOT = Path.home() / ".sre"
TEXTFILE_DIR = STATE_ROOT / "observer" / "textfile"
EXPECTED_JOBS: tuple[str, ...] = ()
OPENSHELL_CLI: Path | None = None
DEPLOY_HISTORY: Path | None = None
TEST_REPORT: Path | None = None
PORT = 0
TOKEN_FILE = STATE_ROOT / "observer" / "token"
SELF_LABEL = ""
EXTRA_REDACTIONS: list[tuple[re.Pattern, str]] = []
FIXTURES: Path | None = None
COLLECTORS: dict = {}                  # product plugins' read-only views, served at /v1/<name>
PLATFORM: dict | None = None           # OpenShell platform the pack named (sandboxes, gateway, controller)
PRODUCT_METRICS: dict = {}             # product plugins' gauges, exported on /metrics


def configure(pack: Any, *, token_file: Path | None = None, expected_jobs: tuple[str, ...] = (),
              fixtures: Path | None = None, state_root: Path | None = None, pack_dir: Path | None = None) -> None:
    """Read every product fact the observer needs from a v2 pack."""
    global PODS, NAMESPACES, LABEL_PREFIX, METRIC_PREFIX, STATE_ROOT, TEXTFILE_DIR, EXPECTED_JOBS, OPENSHELL_CLI
    global DEPLOY_HISTORY, TEST_REPORT, PORT, TOKEN_FILE, SELF_LABEL, EXTRA_REDACTIONS, FIXTURES, PLATFORM
    ns, ob = pack["namespace"], pack["observer"]
    PODS = frozenset(ob["pods"])
    NAMESPACES = tuple(ob.get("namespaces") or ())
    plat = ob.get("platform") if isinstance(ob.get("platform"), Mapping) else None
    PLATFORM = None if not plat else {
        "namespaces": tuple(plat["namespaces"]),
        "sandboxes": frozenset(plat["sandboxes"]),
        "deployments": tuple(plat["deployments"]),
    }
    LABEL_PREFIX = ns["label_prefix"]
    METRIC_PREFIX = ns.get("metric_prefix", "sre")
    # in a container HOME is not the host's: the install passes the host-expanded state root (SRE_STATE_ROOT)
    STATE_ROOT = state_root or Path(os.environ.get("SRE_STATE_ROOT") or Path(ns["state_root"]).expanduser())
    TEXTFILE_DIR = STATE_ROOT / ob.get("textfile_dir", "observer/textfile")
    EXPECTED_JOBS = tuple(expected_jobs)
    from .. import pack as packs
    OPENSHELL_CLI = packs.openshell_cli(pack, STATE_ROOT) if isinstance(pack["integrations"], Mapping) else None
    DEPLOY_HISTORY = (STATE_ROOT / ob["deploy_history"]) if ob.get("deploy_history") else None
    TEST_REPORT = (STATE_ROOT / ob["test_report"]) if ob.get("test_report") else None
    obs = pack["integrations"].get("observer") if isinstance(pack["integrations"], Mapping) else None
    PORT = int(obs["port"]) if isinstance(obs, Mapping) else 0
    TOKEN_FILE = token_file or (STATE_ROOT / "observer" / "token")
    SELF_LABEL = LABEL_PREFIX + "ops-observer"
    EXTRA_REDACTIONS = [(re.compile(x), "[REDACTED]") if isinstance(x, str) else (re.compile(x["pattern"]), x["replace"])
                        for x in ob.get("redact", ())]
    FIXTURES = fixtures
    global COLLECTORS
    COLLECTORS = {}
    plugins = (pack.get("observer") or {}).get("plugins") if hasattr(pack, "get") else None
    if pack_dir is not None and plugins:
        from . import plugins as product
        reg = product.Registry()
        product.load(Path(pack_dir), plugins, reg)
        COLLECTORS = dict(reg.collectors)
        global PRODUCT_METRICS
        PRODUCT_METRICS = dict(reg.metrics)
