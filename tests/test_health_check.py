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
