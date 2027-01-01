"""The 5-minute health check restarts a stopped stack, but at most three times an hour: a stack
that needs more is not repaired by one more restart, and the owner's existing alerts say it is down.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")


def health_script(app: Path) -> str:
    text = (ROOT / "lib" / "services.sh").read_text()
    m = re.search(r"cat > \"\$APP_DIR/health-check.sh\" << 'EOF'\n(.*?)\nEOF\n", text, re.S)
    assert m, "health-check.sh heredoc not found"
    return (
        m.group(1)
        .replace("__APP_DIR__", str(app))
        .replace("__STORAGE_MOUNT__", str(app / "no-storage"))
        .replace("__CONTAINERS__", "frigate")
    )


@pytest.fixture
def env(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = inspect ]; then echo "${STUB_STATUS:-exited}"; exit 0; fi\n'
        'echo "$*" >> "$STUB_LOG"\n'
    )
    (bin_dir / "docker").chmod(0o755)
    script = app / "health-check.sh"
    script.write_text(health_script(app))
    return {
        "script": script,
        "app": app,
        "env": {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "STUB_LOG": str(tmp_path / "docker.log"),
            "EDGE_HEALTH_LOG": str(tmp_path / "health.log"),
            "EDGE_HEALTH_STATE": str(tmp_path / "restarts"),
        },
        "tmp": tmp_path,
    }


def run(e, **extra):
    return subprocess.run(
        [BASH, str(e["script"])], env={**e["env"], **extra}, capture_output=True, text=True
    )


def ups(e) -> int:
    log = e["tmp"] / "docker.log"
    return log.read_text().count("compose up") if log.exists() else 0


def test_restarts_three_times_then_stops_and_says_so(env):
    for _ in range(3):
        assert run(env).returncode == 0
    assert ups(env) == 3
    assert run(env).returncode == 0
    assert ups(env) == 3  # the fourth check did not restart it
    log = (env["tmp"] / "health.log").read_text()
    assert "NOT restarting the stack: 3 restarts in the last hour (limit 3)" in log


def test_old_restarts_age_out(env):
    long_ago = int(time.time()) - 3 * 3600
    (env["tmp"] / "restarts").write_text(f"{long_ago}\n{long_ago + 1}\n{long_ago + 2}\n")
    run(env)
    assert ups(env) == 1
    assert len((env["tmp"] / "restarts").read_text().split()) == 1  # only the new one is kept


def test_a_healthy_stack_is_left_alone(env):
    run(env, STUB_STATUS="running")
    assert ups(env) == 0
    assert not (env["tmp"] / "restarts").exists()


def test_a_damaged_state_file_does_not_stop_the_check(env):
    (env["tmp"] / "restarts").write_bytes(b"\x00garbage\nnot-a-number\n")
    assert run(env).returncode == 0
    assert ups(env) == 1


OFFLINE = "200 OK\n0 sources online\n5 sources offline\n0 sources with unknown address"


def clock_env(e, activity: str, route: str = "default via 192.0.2.1 dev eth0") -> Path:
    """Stubs for chronyc and ip; returns the log of what chronyc was asked to change."""
    bin_dir, calls = e["tmp"] / "bin", e["tmp"] / "chronyc.log"
    (bin_dir / "chronyc").write_text(
        f"""#!/bin/sh\ncase "$*" in *activity*) printf '%s\\n' '{activity}';; """
        f"""*) echo "$*" >> '{calls}'; exit "${{STUB_ONLINE_RC:-0}}";; esac\n"""
    )
    (bin_dir / "ip").write_text(f"#!/bin/sh\nprintf '%s' '{route}'\n")
    for name in ("chronyc", "ip"):
        (bin_dir / name).chmod(0o755)
    return calls


def test_time_servers_left_offline_are_switched_on_again(env):
    calls = clock_env(env, OFFLINE)
    assert run(env, STUB_STATUS="running").returncode == 0
    assert calls.read_text() == "online\n"
    log = (env["tmp"] / "health.log").read_text()
    assert "switched them on again" in log and "Health check passed" in log


def test_the_clock_is_repaired_even_when_a_container_is_down(env):
    calls = clock_env(env, OFFLINE)
    run(env)
    assert calls.exists() and ups(env) == 1


@pytest.mark.parametrize(
    ("activity", "route"),
    [
        (OFFLINE.replace("0 sources online\n5", "5 sources online\n0"), "default via 192.0.2.1"),
        (OFFLINE.replace("0 sources online\n5", "1 sources online\n4"), "default via 192.0.2.1"),
        (OFFLINE, ""),  # no network: chrony is right
        ("506 Cannot talk to daemon", "default via 192.0.2.1"),
    ],
)
def test_a_working_clock_is_left_alone(env, activity, route):
    calls = clock_env(env, activity, route)
    assert run(env, STUB_STATUS="running").returncode == 0
    assert not calls.exists()


def test_a_failed_clock_repair_does_not_stop_the_check(env):
    clock_env(env, OFFLINE)
    assert run(env, STUB_STATUS="running", STUB_ONLINE_RC="1").returncode == 0
    log = (env["tmp"] / "health.log").read_text()
    assert "could not switch them on" in log and "Health check passed" in log


@pytest.mark.parametrize(
    ("in_fstab", "mounted", "reported"),
    [(True, False, True), (True, True, False), (False, False, False)],
)
def test_a_missing_recordings_disk_is_reported(env, in_fstab, mounted, reported):
    status, bin_dir = env["app"] / "bot-status", env["tmp"] / "bin"
    status.mkdir()
    flag = status / "storage-missing"
    flag.write_text("old")
    for name, ok in (("findmnt", in_fstab), ("mountpoint", mounted)):
        (bin_dir / name).write_text(f"#!/bin/sh\nexit {0 if ok else 1}\n")
        (bin_dir / name).chmod(0o755)
    assert run(env, STUB_STATUS="running").returncode == 0
    assert flag.exists() == reported
    assert ("is not mounted" in (env["tmp"] / "health.log").read_text()) == reported
    if reported:
        assert flag.read_text().strip() == str(env["app"] / "no-storage")


def test_the_disk_is_reported_even_when_the_stack_is_restarted(env):
    bin_dir = env["tmp"] / "bin"
    (env["app"] / "bot-status").mkdir()
    for name, rc in (("findmnt", 0), ("mountpoint", 1)):
        (bin_dir / name).write_text(f"#!/bin/sh\nexit {rc}\n")
        (bin_dir / name).chmod(0o755)
    run(env)
    assert (env["app"] / "bot-status/storage-missing").exists() and ups(env) == 1
