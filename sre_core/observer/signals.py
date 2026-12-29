"""Read-only Prometheus and Alertmanager queries for HolmesGPT.

The observer holds the monitoring credential. Holmes calls these routes. It does not receive the
credential, and it does not watch Alertmanager: the bridge does that. A query is one GET.
"""

from __future__ import annotations

import json
import base64
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import podman

UsageError = podman.UsageError

_TOKEN = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
_MAX = 8000


def _cafile() -> str:
    return os.environ.get("SRE_SERVICE_CA", "/etc/sre-service-ca/service-ca.crt")


def _authorization() -> str:
    """The credential for one monitoring read: the service-account token on Kubernetes, else the basic-auth file
    (ALERTMANAGER_BASIC_AUTH_FILE, "user:password") of an Alertmanager behind basic auth on Podman, else none."""
    token = _TOKEN.read_text().strip() if _TOKEN.is_file() else ""
    if token:
        return f"Bearer {token}"
    basic = os.environ.get("ALERTMANAGER_BASIC_AUTH_FILE", "")
    if basic and Path(basic).is_file():
        cred = Path(basic).read_text().strip()
        if ":" not in cred:
            raise UsageError("ALERTMANAGER_BASIC_AUTH_FILE must hold user:password")
        return "Basic " + base64.b64encode(cred.encode()).decode()
    return ""


def _get(url: str) -> dict:
    auth = _authorization()
    ca = _cafile()
    ctx = ssl.create_default_context(cafile=ca) if Path(ca).is_file() else ssl.create_default_context()
    req = urllib.request.Request(url, method="GET")
    if auth:
        req.add_header("Authorization", auth)
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise UsageError(f"monitoring HTTP {exc.code}") from None
    except OSError as exc:
        raise UsageError(f"monitoring unreachable ({type(exc).__name__})") from None
    try:
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError as exc:
        raise UsageError("monitoring returned non-JSON") from exc
    if not isinstance(data, (dict, list)):
        raise UsageError("monitoring returned an unexpected body")
    return data if isinstance(data, dict) else {"items": data}


def _trim(data: dict) -> str:
    text = podman.redact(json.dumps(data, sort_keys=True))
    return text if len(text) <= _MAX else text[:_MAX] + "\n...(truncated)\n"


def prometheus_query(query: str) -> str:
    """One instant PromQL query. The URL is PROMETHEUS_QUERY_URL (a Thanos or Prometheus query API)."""
    base = os.environ.get("PROMETHEUS_QUERY_URL", "").strip().rstrip("/")
    if not base:
        raise UsageError("PROMETHEUS_QUERY_URL is unset")
    q = (query or "").strip()
    if not q or len(q) > 300 or any(c in q for c in "\n\r"):
        raise UsageError("query must be one line, 1..300 characters")
    url = base + "/api/v1/query?" + urllib.parse.urlencode({"query": q})
    return _trim(_get(url))


def alertmanager_alerts() -> str:
    """Active, silenced, and inhibited alerts. ALERTMANAGER_URL is the OpenShift user-workload instance."""
    base = os.environ.get("ALERTMANAGER_URL", "").strip().rstrip("/")
    if not base:
        raise UsageError("ALERTMANAGER_URL is unset")
    url = base + "/api/v2/alerts?active=true&silenced=true&inhibited=true&unprocessed=true"
    return _trim(_get(url))


def alertmanager_silences() -> str:
    base = os.environ.get("ALERTMANAGER_URL", "").strip().rstrip("/")
    if not base:
        raise UsageError("ALERTMANAGER_URL is unset")
    return _trim(_get(base + "/api/v2/silences"))
