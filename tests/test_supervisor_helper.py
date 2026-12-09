"""ha-addon/supervisor-helper.py: the bot's /restart, /logs and /reboot through the Supervisor."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "supervisor_helper", REPO / "ha-addon/supervisor-helper.py"
)
assert spec and spec.loader
sh = importlib.util.module_from_spec(spec)
sys.modules["supervisor_helper"] = sh
spec.loader.exec_module(sh)


class FakeSupervisor:
    def __init__(self):
        self.calls = []
        self.answers = {}  # (method, path) -> (status, text) or a list of them
        self.down = False

    def call(self, method, path, timeout=30.0):
        self.calls.append((method, path))
        if self.down:
            raise OSError("the Supervisor did not answer")
        a = self.answers.get((method, path), (200, ""))
        if isinstance(a, list):
            a = a.pop(0) if len(a) > 1 else a[0]
        return a


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("EDGE_SERVER_DIR", str(tmp_path))
    (tmp_path / "bot-requests").mkdir()
    host = sh.load_host_helper()
    sup = FakeSupervisor()
    t = [0.0]

    def sleep(s):
        t[0] += s

    helper = sh.Helper(host, sup, ["core", "core_mosquitto"], sleep=sleep, clock=lambda: t[0])
    return helper, sup, tmp_path / "bot-requests"


def result(req, kind):
    return json.loads((req / f"{kind}-result").read_text())


def test_core_restart_waits_for_the_api_and_reports_ok(env):
    helper, sup, req = env
    sup.answers[("GET", "/core/api/")] = [(502, ""), (200, '{"message": "API running."}')]
    (req / "restart-request").write_text('{"service": "core"}')
    helper.once()
    assert ("POST", "/core/restart") in sup.calls
    assert result(req, "restart")["status"] == "ok" and result(req, "restart")["service"] == "core"
    assert not (req / "restart-request").exists()  # consumed


def test_addon_restart_uses_its_slug_and_state(env):
    helper, sup, req = env
    sup.answers[("GET", "/addons/core_mosquitto/info")] = (200, '{"data": {"state": "started"}}')
    (req / "restart-request").write_text('{"service": "core_mosquitto"}')
    helper.once()
    assert ("POST", "/addons/core_mosquitto/restart") in sup.calls
    assert result(req, "restart")["status"] == "ok"


@pytest.mark.parametrize(
    "body", ['{"service": "ssh"}', '{"service": "../x"}', '{"service": 3}', "not json", "[]"]
)
def test_a_name_that_is_not_listed_is_refused_and_nothing_is_called(env, body):
    helper, sup, req = env
    (req / "restart-request").write_text(body)
    helper.once()
    assert result(req, "restart")["status"] == "refused" and sup.calls == []


def test_a_restart_that_never_comes_back_fails(env):
    helper, sup, req = env
    sup.answers[("GET", "/core/api/")] = (502, "")
    (req / "restart-request").write_text('{"service": "core"}')
    helper.once()
    assert result(req, "restart")["status"] == "failed"
    assert "did not come back" in result(req, "restart")["detail"]


def test_a_supervisor_error_or_outage_is_reported(env):
    helper, sup, req = env
    sup.answers[("POST", "/core/restart")] = (403, "")
    (req / "restart-request").write_text('{"service": "core"}')
    helper.once()
    assert "answered 403" in result(req, "restart")["detail"]
    sup.down = True
    (req / "restart-request").write_text('{"service": "core"}')
    helper.once()
    assert result(req, "restart")["status"] == "failed"


def test_logs_are_trimmed_redacted_and_written(env):
    helper, sup, req = env
    text = "".join(f"line {i}\n" for i in range(10)) + "password=hunter2\n"
    sup.answers[("GET", "/core/logs")] = (200, text)
    (req / "logs-request").write_text('{"service": "core", "lines": 3}')
    helper.once()
    out = (req / "logs-output.txt").read_text()
    assert "hunter2" not in out and len(out.splitlines()) == 3
    assert result(req, "logs")["status"] == "ok" and result(req, "logs")["lines"] == 3


def test_logs_lines_are_clamped_and_an_unknown_service_refused(env):
    helper, sup, req = env
    sup.answers[("GET", "/core/logs")] = (200, "a\n")
    (req / "logs-request").write_text('{"service": "core", "lines": 99999}')
    helper.once()
    assert result(req, "logs")["lines"] == 1000
    (req / "logs-request").write_text('{"service": "nope"}')
    helper.once()
    assert result(req, "logs")["status"] == "refused"


def test_reboot_marker_is_consumed_and_the_host_asked_once(env):
    helper, sup, req = env
    (req / "reboot").write_text("")
    helper.once()
    helper.once()
    assert sup.calls == [("POST", "/host/reboot")]
    assert not (req / "reboot").exists()


def test_a_symbolic_link_as_a_request_is_not_followed(env, tmp_path):
    helper, sup, req = env
    secret = tmp_path / "secret.json"
    secret.write_text('{"service": "core"}')
    (req / "restart-request").symlink_to(secret)
    helper.once()
    assert sup.calls == [] and secret.exists()
    assert result(req, "restart")["status"] == "refused"


def test_main_needs_the_supervisor_token(monkeypatch, capsys):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    assert sh.main() == 1
    assert "SUPERVISOR_TOKEN" in capsys.readouterr().err


# -- /redeploy: update this add-on from the newest release tag with green CI ------------------

SLUG = "a0b1c2d3_autonomy_node"
SHA = "c" * 40
TAGS = [
    {"name": "v1.2", "commit": {"sha": "b" * 40}},
    {"name": "v1.3", "commit": {"sha": SHA}},
    {"name": "v1.4-rc1", "commit": {"sha": "d" * 40}},  # never a release
    {"name": "main", "commit": {"sha": "e" * 40}},
]


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.tags = (200, json.dumps(TAGS))
        self.runs = (
            200,
            json.dumps({"check_runs": [{"status": "completed", "conclusion": "success"}]}),
        )
        self.down = False

    def get(self, path, timeout=20.0):
        self.calls.append(path)
        if self.down:
            raise OSError("GitHub did not answer")
        return self.tags if "/tags" in path else self.runs


def info(version="1.2", latest="1.3", update=True, slug=SLUG):
    data = {"version": version, "version_latest": latest, "update_available": update, "slug": slug}
    return 200, json.dumps({"data": data})


@pytest.fixture
def upd(tmp_path, monkeypatch):
    monkeypatch.setenv("EDGE_SERVER_DIR", str(tmp_path))
    (tmp_path / "bot-requests").mkdir()
    host = sh.load_host_helper()
    sup, gh = FakeSupervisor(), FakeGitHub()
    sup.answers[("GET", "/addons/self/info")] = info()
    t = [1000.0]

    def sleep(s):
        t[0] += s

    helper = sh.Helper(
        host, sup, ["core"], sleep=sleep, clock=lambda: t[0], github=gh,
        release_repo="acme/webapp", wall=lambda: t[0],
    )  # fmt: skip
    req = tmp_path / "bot-requests"
    return helper, sup, gh, req, t


def run_update(helper, req):
    (req / "redeploy").write_text("")
    helper.once()


def test_newest_release_picks_the_highest_release_tag_only():
    pick = sh.newest_release
    assert pick(TAGS) == ("v1.3", SHA)
    many = [{"name": n, "commit": {"sha": "a" * 40}} for n in ("v1.9", "v1.10", "v1.10.1", "v1.2")]
    assert pick(many)[0] == "v1.10.1"
    assert pick([{"name": "v1.0", "commit": {"sha": "short"}}]) is None
    assert pick([{"name": "v1.0"}, "x", None, {"name": 3}]) is None
    assert pick({"not": "a list"}) is None and pick([]) is None


def test_update_happy_path_then_the_new_helper_reports_ok(upd):
    helper, sup, gh, req, t = upd
    run_update(helper, req)
    assert ("POST", "/store/reload") in sup.calls
    assert ("POST", f"/addons/{SLUG}/update") in sup.calls
    assert f"/repos/acme/webapp/commits/{SHA}/check-runs?per_page=100" in gh.calls
    assert not (req / "redeploy").exists() and (req / "redeploy-pending").exists()
    assert not (
        req / "redeploy-result"
    ).exists()  # the old container cannot report: the new one does
    sup.answers[("GET", "/addons/self/info")] = info(version="1.3", latest="1.3", update=False)
    helper.once()  # what the helper of the new container does at start
    r = result(req, "redeploy")
    assert (r["status"], r["from"], r["to"], r["tag"], r["platform"]) == (
        "ok",
        "1.2",
        "1.3",
        "v1.3",
        "haos",
    )
    assert not (req / "redeploy-pending").exists()


@pytest.mark.parametrize(
    "runs,why",
    [
        ({"check_runs": [{"status": "in_progress"}]}, "still running"),
        ({"check_runs": [{"status": "completed", "conclusion": "failure"}]}, "CI failed"),
        ({"check_runs": []}, "no CI results"),
        ({"unexpected": 1}, "cannot check CI"),
    ],
)
def test_ci_that_is_not_green_refuses_before_the_supervisor_is_asked(upd, runs, why):
    helper, sup, gh, req, _ = upd
    gh.runs = (200, json.dumps(runs))
    run_update(helper, req)
    r = result(req, "redeploy")
    assert r["status"] == "refused" and why in r["detail"] and r["tag"] == "v1.3"
    assert sup.calls == [] and not (req / "redeploy").exists()


@pytest.mark.parametrize(
    "setup,why",
    [
        (lambda gh: setattr(gh, "tags", (200, "[]")), "no release tag"),
        (lambda gh: setattr(gh, "tags", (403, "rate limited")), "answered 403"),
        (lambda gh: setattr(gh, "tags", (200, "not json")), "cannot check the release"),
        (lambda gh: setattr(gh, "down", True), "cannot check the release"),
        (lambda gh: setattr(gh, "runs", (500, "")), "cannot check CI"),
    ],
)
def test_github_problems_refuse_and_change_nothing(upd, setup, why):
    helper, sup, gh, req, _ = upd
    setup(gh)
    run_update(helper, req)
    r = result(req, "redeploy")
    assert r["status"] == "refused" and why in r["detail"]
    assert sup.calls == [] and not (req / "redeploy-pending").exists()


def test_a_store_version_that_is_not_the_green_release_is_not_installed(upd):
    helper, sup, gh, req, _ = upd
    sup.answers[("GET", "/addons/self/info")] = info(version="1.2", latest="1.9")
    run_update(helper, req)
    assert "not updating to a version CI has not approved" in result(req, "redeploy")["detail"]
    assert not any(c[1].endswith("/update") for c in sup.calls)


def test_already_on_the_newest_release_is_ok_and_asks_for_no_update(upd):
    helper, sup, gh, req, _ = upd
    sup.answers[("GET", "/addons/self/info")] = info(version="1.3", latest="1.3", update=False)
    run_update(helper, req)
    r = result(req, "redeploy")
    assert r["status"] == "ok" and r["from"] == r["to"] == "1.3"
    assert not any(c[1].endswith("/update") for c in sup.calls)


def test_a_store_that_offers_nothing_while_a_newer_release_exists_is_refused(upd):
    helper, sup, gh, req, _ = upd
    sup.answers[("GET", "/addons/self/info")] = info(version="1.2", latest="1.2", update=False)
    run_update(helper, req)
    r = result(req, "redeploy")
    assert r["status"] == "refused" and "offers no update" in r["detail"] and "v1.3" in r["detail"]


@pytest.mark.parametrize("slug", ["../x", "", "A B"])
def test_a_bad_slug_from_the_supervisor_is_never_put_in_a_path(upd, slug):
    helper, sup, gh, req, _ = upd
    sup.answers[("GET", "/addons/self/info")] = info(slug=slug)
    run_update(helper, req)
    assert result(req, "redeploy")["status"] == "refused"
    assert not any("update" in c[1] for c in sup.calls)


def test_the_supervisor_refusing_the_update_is_reported_and_the_marker_removed(upd):
    helper, sup, gh, req, _ = upd
    sup.answers[("POST", f"/addons/{SLUG}/update")] = (403, "")
    run_update(helper, req)
    r = result(req, "redeploy")
    assert r["status"] == "failed" and "answered 403" in r["detail"]
    assert not (req / "redeploy-pending").exists()


def test_an_update_that_never_changes_the_version_fails_after_the_limit(upd):
    helper, sup, gh, req, t = upd

    def boom(method, path, timeout=30.0):
        sup.calls.append((method, path))
        if path.endswith("/update"):
            raise OSError("connection closed: the container is being replaced")
        return sup.answers.get((method, path), (200, ""))

    sup.call = boom
    run_update(helper, req)
    assert (req / "redeploy-pending").exists() and not (req / "redeploy-result").exists()
    helper.once()  # still version 1.2 and not yet late: keep waiting
    assert not (req / "redeploy-result").exists()
    t[0] += sh.PENDING_MAX_AGE + 1
    helper.once()
    r = result(req, "redeploy")
    assert r["status"] == "failed" and "did not update in time" in r["detail"]
    assert not (req / "redeploy-pending").exists()


def test_a_bad_release_repo_or_a_damaged_marker_cannot_do_harm(upd):
    helper, sup, gh, req, _ = upd
    helper.release_repo = "../../etc"
    run_update(helper, req)
    assert result(req, "redeploy")["status"] == "refused" and gh.calls == [] and sup.calls == []
    (req / "redeploy-pending").write_text("{not json")
    helper.once()
    assert not (req / "redeploy-pending").exists()  # dropped, not retried forever
