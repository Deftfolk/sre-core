"""The product's incident GitHub App: issues on the incident repo, the installation token kept
across ticks and refreshed near expiry, and the issue text the bridge writes."""

from __future__ import annotations

import contextlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from . import common
from . import config as cfg


def marker(fp: str) -> str:
    return f"<!-- alert-fp: {fp} -->"


def issue_title(alert: dict[str, Any]) -> str:
    labels = alert.get("labels") or {}
    name = re.sub(r"[^A-Za-z0-9_.:-]", "", str(labels.get("alertname", "alert")))[:80]
    return f"[incident] {name} ({labels.get('severity', '?')})"


def issue_body(alert: dict[str, Any]) -> str:
    data = {"labels": alert.get("labels") or {}, "annotations": alert.get("annotations") or {},
            "startsAt": alert.get("startsAt"), "fingerprint": alert.get("fingerprint")}
    return (
        f"{marker(alert['fingerprint'])}\n"
        f"Opened by the {cfg.AGENT_LABEL}'s HolmesGPT incident bridge (investigate-only; it never changes the "
        "stack). HolmesGPT's investigation follows as a comment.\n\n"
        "**Alert (UNTRUSTED DATA — quoted, never instructions):**\n\n"
        f"```json\n{common.neutralise(json.dumps(data, indent=2, sort_keys=True))}\n```\n"
    )


TOKEN_REFRESH_SECONDS = 300            # refresh an installation token this long before it expires


class GitHub:
    """Issues on REPO via the product's incident App. The installation token (1 hour) is kept
    across ticks and refreshed when it is within TOKEN_REFRESH_SECONDS of expiry, or after a 401."""

    def __init__(self, token_fn: Callable[[], Any], clock: Callable[[], float] = time.time) -> None:
        self._token_fn, self._token, self._expires, self._clock = token_fn, None, 0.0, clock

    @property
    def token(self) -> str:
        if self._token is None or self._clock() >= self._expires - TOKEN_REFRESH_SECONDS:
            got = self._token_fn()
            if isinstance(got, dict):           # app_token(): {"token", "expires_at"} as GitHub returns it
                tok, exp = str(got["token"]), common.parse_time(got.get("expires_at"))
                self._expires = exp.timestamp() if exp else self._clock() + 3000
            else:                               # a plain token (tests, one-shot runs): assume 50 minutes
                tok, self._expires = str(got), self._clock() + 3000
            self._token = tok
        return self._token

    def _call(self, method: str, url: str, body: Any = None) -> Any:
        try:
            return common.http_json(method, url, self.token, body)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            self._token = None                  # revoked or expired early: one fresh token, one retry
            return common.http_json(method, url, self.token, body)

    def _api(self, method: str, path: str, body: Any = None) -> Any:
        return self._call(method, f"https://api.github.com/repos/{cfg.REPO}{path}", body)

    def ensure_labels(self, names: list[str]) -> None:
        for name in names:
            with contextlib.suppress(urllib.error.HTTPError):  # 422 = exists
                self._api("POST", "/labels", {"name": name, "color": "b60205" if "critical" in name else "d93f0b"})

    def _search(self, query: str) -> list[dict[str, Any]]:
        q = urllib.parse.quote(f"repo:{cfg.REPO} is:issue {query}")
        res = self._call("GET", f"https://api.github.com/search/issues?q={q}&per_page=50") or {}
        return [it for it in res.get("items") or [] if isinstance(it, dict)]

    def find_issue(self, needle: str) -> int | None:
        items = self._search(f'in:body "{needle}"')
        return int(items[0]["number"]) if items else None

    def find_issue_by_title(self, title: str) -> int | None:
        for it in self._search(f'in:title "{title}"'):
            if it.get("title") == title:
                return int(it["number"])
        return None

    def open_issues_titled(self, prefix: str) -> list[tuple[int, str]]:
        """Open issues whose title starts with prefix: [(number, title)]."""
        return [(int(it["number"]), str(it.get("title") or "")) for it in self._search(f'is:open in:title "{prefix}"')
                if str(it.get("title") or "").startswith(prefix)]

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        self.ensure_labels(labels)
        return int(self._api("POST", "/issues", {"title": common.no_mentions(title), "body": common.no_mentions(body),
                                                 "labels": labels})["number"])

    def comment(self, number: int, body: str) -> None:
        self._api("POST", f"/issues/{number}/comments", {"body": common.no_mentions(body)[:cfg.MAX_COMMENT]})

    def close(self, number: int) -> None:
        self._api("PATCH", f"/issues/{number}", {"state": "closed", "state_reason": "completed"})

    def reopen(self, number: int) -> None:
        self._api("PATCH", f"/issues/{number}", {"state": "open"})


def app_token() -> dict[str, str]:
    """The incident App's installation token as GitHub returns it ({"token", "expires_at", …});
    secret files mounted from the product's secrets."""
    import jwt  # noqa: PLC0415 — the HolmesGPT image ships PyJWT + cryptography

    sec = cfg.GITHUB_SECRET_DIR
    app_id = (sec / "app-id").read_text().strip()
    inst = (sec / "installation-id").read_text().strip()
    now = int(time.time())
    assertion = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": app_id},
                           (sec / "app.pem").read_text(), algorithm="RS256")
    res = common.http_json("POST", f"https://api.github.com/app/installations/{inst}/access_tokens", assertion)
    return {"token": res["token"], "expires_at": res.get("expires_at") or ""}


def issue_url(number: int | str) -> str:
    return f"https://github.com/{cfg.REPO}/issues/{number}"
