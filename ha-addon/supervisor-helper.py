#!/usr/bin/env python3
"""The host helper of an ``ha-addon`` node: the bot's /restart, /logs and /reboot on Home Assistant OS.

On a Linux host the bot drops a file in ``bot-requests/`` and a systemd unit does the work
(``telegram-bot/service-request.py``). A HAOS add-on has no Docker and no systemd, so this loop plays
the same part with the Supervisor API, with the same files, the same refusals and the same answers:

  restart-request  {"service": name}  ->  restart-result    core, or an add-on slug from SERVICES
  logs-request     {"service","lines"} -> logs-output.txt + logs-result (passwords removed)
  reboot           (empty file)       ->  POST /host/reboot
  redeploy         (empty file)       ->  update this add-on, see below

/redeploy (the bot's TOTP-gated command) updates this add-on: it finds the newest release tag
(vX.Y or vX.Y.Z) of RELEASE_REPO on GitHub, requires green CI on it, asks the Supervisor to reload its
add-on stores, and updates only when the store offers exactly that release (add-on version X.Y for
tag vX.Y). Then the Supervisor replaces this container, so the outcome is written by the NEW helper
at its start from the ``redeploy-pending`` marker. The bot's redeploy-notify marker survives the
restart and reports it. A new version that does not start cannot report anything: peers see the
node go silent. Nothing is rolled back by this helper; the Supervisor keeps no previous version.

It accepts nothing but names from SERVICES (set by the add-on from its options), never follows a
symbolic link, consumes each request before acting so it cannot loop, and redacts logs with the
host helper's own ``redact``. The bot never sees the Supervisor token.

Environment: EDGE_SERVER_DIR (the add-on keeps its state in /data/app), SERVICES (space-separated),
SUPERVISOR_TOKEN (set by Home Assistant), SUPERVISOR_URL (default http://supervisor).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RESTART_WAIT = 180.0
POLL = 3.0
LOOP = 1.0
DEFAULT_LINES, MAX_LINES, MAX_LOG_BYTES = 100, 1000, 1_000_000
RELEASE_TAG = re.compile(r"^v([0-9]+)\.([0-9]+)(?:\.([0-9]+))?$")  # the same rule as lib/config.sh
REPO_SLUG = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
DEFAULT_RELEASE_REPO = "realsystem/edge_server"
PENDING_MAX_AGE = 900.0  # a new add-on version that has not appeared after this long failed
UPDATE_CALL_TIMEOUT = 120.0


def load_host_helper() -> Any:
    """The host helper (service-request.py) for its request reading, redaction and result files."""
    for candidate in (
        HERE / "service-request.py",
        HERE.parent / "telegram-bot" / "service-request.py",
    ):
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("service_request", candidate)
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise FileNotFoundError("service-request.py not found next to this helper")


class Supervisor:
    """The few Supervisor calls this helper makes. Tests replace it."""

    def __init__(self, token: str, url: str = "http://supervisor") -> None:
        self.token, self.url = token, url.rstrip("/")

    def call(self, method: str, path: str, timeout: float = 30.0) -> tuple[int, str]:
        req = urllib.request.Request(
            self.url + path, method=method, data=b"" if method == "POST" else None
        )
        req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(
                req, timeout=timeout
            ) as resp:  # noqa: S310 - the Supervisor
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as exc:
            raise OSError(f"the Supervisor did not answer: {exc}") from exc


class GitHub:
    """The two read-only GitHub API calls the update makes. Tests replace it."""

    def get(self, path: str, timeout: float = 20.0) -> tuple[int, str]:
        req = urllib.request.Request(
            "https://api.github.com" + path,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "edge-server-addon"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - https only
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as exc:
            raise OSError(f"GitHub did not answer: {exc}") from exc


def newest_release(tags: object) -> tuple[str, str] | None:
    """(tag, commit sha) of the highest vX.Y[.Z] among the API's tag list. Nothing else can win:
    a branch, "v1.0-rc1" or a tag with a malformed commit never matches."""
    best: tuple[tuple[int, int, int], str, str] | None = None
    for item in tags if isinstance(tags, list) else []:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        commit = item.get("commit")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        match = RELEASE_TAG.match(name) if isinstance(name, str) else None
        if not match or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            continue
        key = (int(match[1]), int(match[2]), int(match[3] or 0))
        if best is None or key > best[0]:
            best = (key, name, sha)
    return (best[1], best[2]) if best else None


def ci_state(runs: object) -> str:
    """success, pending, failure or none from a check-runs answer (same rule as lib/redeploy.sh)."""
    items = runs.get("check_runs") if isinstance(runs, dict) else None
    if not isinstance(items, list):
        return "unreachable"
    if not items:
        return "none"
    if any(not isinstance(r, dict) or r.get("status") != "completed" for r in items):
        return "pending"
    if any(r.get("conclusion") not in ("success", "skipped", "neutral") for r in items):
        return "failure"
    return "success"


CI_REFUSALS = {
    "pending": "CI is still running on the new version, try again in a few minutes",
    "failure": "CI failed on the new version",
    "none": "no CI results for the new version yet",
}


def restart_path(service: str) -> str:
    return "/core/restart" if service == "core" else f"/addons/{service}/restart"


def logs_path(service: str) -> str:
    return "/core/logs" if service == "core" else f"/addons/{service}/logs"


def running(sup: Supervisor, service: str) -> bool:
    """Is it up again? Core answers its API through the Supervisor proxy; an add-on reports its state."""
    try:
        if service == "core":
            status, text = sup.call("GET", "/core/api/", 10)
            return status == 200 and "running" in text
        status, text = sup.call("GET", f"/addons/{service}/info", 10)
        return status == 200 and json.loads(text).get("data", {}).get("state") == "started"
    except (OSError, ValueError, AttributeError):
        return False


class Helper:
    def __init__(
        self,
        host: Any,
        sup: Supervisor,
        services: list[str],
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        github: GitHub | None = None,
        release_repo: str = DEFAULT_RELEASE_REPO,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.host, self.sup, self.services = host, sup, services
        self.sleep, self.clock = sleep, clock
        self.github = github or GitHub()
        self.release_repo = release_repo
        self.wall = wall

    def pick(self, request: dict | None) -> tuple[str | None, str]:
        name = request.get("service") if request else None
        if not isinstance(name, str) or not self.host.NAME_RE.match(name):
            return None, "the request did not name a valid service"
        if name not in self.services:
            return None, f"unknown service {name!r}; known: {', '.join(self.services) or 'none'}"
        return name, ""

    def restart(self) -> None:
        service, why = self.pick(self.host.read_request("restart"))
        if service is None:
            self.host.write_result("restart", "refused", detail=why)
            return
        try:
            status, text = self.sup.call("POST", restart_path(service), 60)
        except OSError as exc:
            self.host.write_result("restart", "failed", service, str(exc)[:200])
            return
        if status != 200:
            self.host.write_result(
                "restart", "failed", service, f"the Supervisor answered {status}"
            )
            return
        deadline = self.clock() + RESTART_WAIT
        self.sleep(POLL)  # a restart takes the service down first: do not read the old "up"
        while self.clock() < deadline:
            if running(self.sup, service):
                self.host.write_result("restart", "ok", service)
                return
            self.sleep(POLL)
        self.host.write_result("restart", "failed", service, "it did not come back in time")

    def logs(self) -> None:
        request = self.host.read_request("logs")
        service, why = self.pick(request)
        if service is None:
            self.host.write_result("logs", "refused", detail=why)
            return
        try:
            lines = int((request or {}).get("lines", DEFAULT_LINES))
        except (TypeError, ValueError):
            lines = DEFAULT_LINES
        lines = max(1, min(lines, MAX_LINES))
        try:
            status, text = self.sup.call("GET", logs_path(service), 60)
        except OSError as exc:
            self.host.write_result("logs", "failed", service, str(exc)[:200])
            return
        if status != 200:
            self.host.write_result("logs", "failed", service, f"the Supervisor answered {status}")
            return
        tail = "".join(text.splitlines(keepends=True)[-lines:])
        data = self.host.redact(tail).encode(errors="replace")[-MAX_LOG_BYTES:]
        self.host.write_atomic(self.host.requests_dir() / "logs-output.txt", data)
        self.host.write_result("logs", "ok", service, lines=lines, bytes=len(data))

    def reboot(self) -> None:
        marker = self.host.requests_dir() / "reboot"
        self.host.remove_request(marker)  # first: the request must not be seen twice
        try:
            self.sup.call("POST", "/host/reboot", 30)
        except OSError:
            pass  # the bot's own timer tells the owner it did not happen

    # -- update this add-on (the bot's /redeploy) ---------------------------------------------

    def _refuse(self, detail: str, **extra: Any) -> None:
        self.host.write_result("redeploy", "refused", detail=detail, platform="haos", **extra)

    def _self_info(self) -> dict:
        status, text = self.sup.call("GET", "/addons/self/info", 15)
        if status != 200:
            raise OSError(f"the Supervisor answered {status}")
        data = json.loads(text).get("data")
        if not isinstance(data, dict):
            raise ValueError("no add-on data in the answer")
        return data

    def redeploy(self) -> None:
        pending = self.host.requests_dir() / "redeploy-pending"
        self.host.remove_request(self.host.requests_dir() / "redeploy")  # first: never seen twice
        if not REPO_SLUG.match(self.release_repo):
            self._refuse("the release repository is not set up")
            return
        try:
            status, text = self.github.get(f"/repos/{self.release_repo}/tags?per_page=100")
            tags = json.loads(text) if status == 200 else None
            if tags is None:
                self._refuse(f"cannot read the release tags on GitHub (answered {status})")
                return
            found = newest_release(tags)
            if found is None:
                self._refuse("no release tag (like v1.0) exists on GitHub yet")
                return
            tag, sha = found
            status, text = self.github.get(
                f"/repos/{self.release_repo}/commits/{sha}/check-runs?per_page=100"
            )
            state = ci_state(json.loads(text)) if status == 200 else "unreachable"
            if state != "success":
                self._refuse(
                    CI_REFUSALS.get(state, f"cannot check CI on GitHub ({state})"), tag=tag
                )
                return
        except (OSError, ValueError) as exc:
            self._refuse(f"cannot check the release on GitHub: {str(exc)[:150]}")
            return
        try:
            self.sup.call("POST", "/store/reload", 120)
            info = self._self_info()
        except (OSError, ValueError, AttributeError) as exc:
            self._refuse(f"cannot ask the Supervisor about this add-on: {str(exc)[:150]}", tag=tag)
            return
        current, offered = str(info.get("version", "")), str(info.get("version_latest", ""))
        slug = str(info.get("slug", ""))
        if not self.host.NAME_RE.match(slug):
            self._refuse("the Supervisor did not give this add-on's name", tag=tag)
            return
        wanted = tag[1:]  # v1.3 -> 1.3: the add-on's version number follows the release tag
        if not info.get("update_available") or offered == current:
            if current == wanted:
                self.host.write_result(
                    "redeploy",
                    "ok",
                    detail="already on the newest release",
                    platform="haos",
                    **{"from": current, "to": current, "tag": tag},
                )
            else:
                self._refuse(
                    f"the add-on store offers no update (this is {current}; newest release is {tag})",
                    tag=tag,
                )
            return
        if offered != wanted:
            self._refuse(
                f"the store offers {offered} but the newest release with green CI is {tag}; "
                "not updating to a version CI has not approved",
                tag=tag,
            )
            return
        self.host.write_atomic(
            pending,
            json.dumps({"from": current, "to": offered, "tag": tag, "at": self.wall()}),
        )
        try:
            status, _ = self.sup.call("POST", f"/addons/{slug}/update", UPDATE_CALL_TIMEOUT)
        except OSError:
            return  # this container is probably being replaced: the new helper reports (check_pending)
        if status != 200:
            self.host.remove_request(pending)
            self.host.write_result(
                "redeploy",
                "failed",
                detail=f"the Supervisor answered {status} to the update",
                platform="haos",
                **{"from": current, "tag": tag},
            )

    def check_pending(self) -> None:
        """After an update: the new helper sees a different version and reports it; if the version
        never changes the update failed."""
        pending_path = self.host.requests_dir() / "redeploy-pending"
        try:
            pending = json.loads(pending_path.read_text())
            old, new, tag, at = pending["from"], pending["to"], pending["tag"], float(pending["at"])
        except (OSError, ValueError, KeyError, TypeError):
            if pending_path.exists():
                self.host.remove_request(pending_path)  # unreadable: do not keep looking at it
            return
        try:
            now_version = str(self._self_info().get("version", ""))
        except (OSError, ValueError, AttributeError):
            now_version = ""
        if now_version and now_version != old:
            self.host.remove_request(pending_path)
            self.host.write_result(
                "redeploy",
                "ok",
                detail="" if now_version == new else f"now on {now_version}",
                platform="haos",
                **{"from": old, "to": now_version, "tag": tag},
            )
        elif self.wall() - at > PENDING_MAX_AGE:
            self.host.remove_request(pending_path)
            self.host.write_result(
                "redeploy",
                "failed",
                detail="the add-on did not update in time",
                platform="haos",
                **{"from": old, "tag": tag},
            )

    def once(self) -> None:
        req = self.host.requests_dir()
        if (req / "redeploy").exists():
            self.redeploy()
        if (req / "redeploy-pending").exists():
            self.check_pending()
        if (req / "restart-request").exists():
            self.restart()
        if (req / "logs-request").exists():
            self.logs()
        if (req / "reboot").exists():
            self.reboot()

    def run(self) -> None:
        while True:
            try:
                self.once()
            except Exception as exc:  # noqa: BLE001 - the loop must outlive one bad request
                print(
                    f"supervisor-helper: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True
                )
            self.sleep(LOOP)


def main() -> int:
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    if not token:
        print(
            "supervisor-helper: SUPERVISOR_TOKEN is not set (is this a Home Assistant add-on?)",
            file=sys.stderr,
        )
        return 1
    services = os.environ.get("SERVICES", "core").split()
    Helper(
        load_host_helper(),
        Supervisor(token, os.environ.get("SUPERVISOR_URL", "http://supervisor")),
        services,
        release_repo=os.environ.get("RELEASE_REPO", DEFAULT_RELEASE_REPO),
    ).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
