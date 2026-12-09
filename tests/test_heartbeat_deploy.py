"""The heartbeat step of the deploy (lib/heartbeat.sh): HEARTBEAT, HEARTBEAT_URL_FILE, HEARTBEAT_NAME.

The real ops/heartbeat/install.sh is covered by tests/test_heartbeat_senders.py. Here a stub
installer records what the deploy hands it (arguments and environment), and one test runs the real
installer under --root, so nothing needs systemd or root. The push URL below is a secret: it must
never show up in an argument, in the environment passed on, in the output or in deploy.env.
"""

import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

SECRET = "https://monitor.example.com/api/push/s3cr3tT0ken"

STUB_INSTALLER = r"""#!/usr/bin/env bash
{
  echo "ARGS: $*"
  echo "HEARTBEAT_URL_SET: ${HEARTBEAT_URL+yes}"
  env | sort
} >> "$STUB_LOG"
exit "${STUB_RC:-0}"
"""

# the real installer, but under a fake root and without systemd
REAL_WRAPPER = '#!/usr/bin/env bash\nexec bash {real} --root "$FAKE_ROOT" "$@"\n'


@pytest.fixture
def box(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "log").write_text("")
    installer = tmp_path / "install-stub.sh"
    installer.write_text(STUB_INSTALLER)
    installer.chmod(0o755)
    url_file = tmp_path / "push-url"
    url_file.write_text(SECRET + "\n")
    url_file.chmod(0o600)
    return tmp_path


def sh(box, body, **env):
    full = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/tmp"),
        "STUB_LOG": str(box / "log"),
        "EDGE_SERVER_DIR": str(box / "app"),
        "HEARTBEAT_INSTALL_SCRIPT": str(box / "install-stub.sh"),
    }
    full.update({k: str(v) for k, v in env.items()})
    prelude = (
        f"source {shlex.quote(str(REPO / 'deploy-edge-server.sh'))}\n"
        "log() { printf '%s\\n' \"$*\"; }\n"
        "info() { printf '%s\\n' \"$*\"; }; warn() { printf '%s\\n' \"$*\"; }\n"
        "success() { printf '%s\\n' \"$*\"; }\n"
    )
    return subprocess.run(
        [BASH, "-c", prelude + body], capture_output=True, text=True, env=full, timeout=60
    )


def log(box):
    return (box / "log").read_text()


def args_lines(box):
    return [ln for ln in log(box).splitlines() if ln.startswith("ARGS: ")]


ON = {"HEARTBEAT": "true"}


class TestOffByDefault:
    def test_nothing_without_the_setting(self, box):
        r = sh(box, "install_heartbeat", HEARTBEAT_URL_FILE=box / "push-url")
        assert r.returncode == 0 and r.stdout == "" and log(box) == ""
        assert not (box / "app" / "heartbeat.managed").exists()

    def test_the_file_alone_does_not_turn_it_on(self, box):
        r = sh(box, "install_heartbeat", HEARTBEAT="false", HEARTBEAT_URL_FILE=box / "push-url")
        assert r.returncode == 0 and log(box) == ""

    def test_defaults_are_off_and_empty(self):
        text = (REPO / "lib" / "config.sh").read_text()
        for line in (
            'HEARTBEAT="${HEARTBEAT:-false}"',
            'HEARTBEAT_URL_FILE="${HEARTBEAT_URL_FILE:-}"',
            'HEARTBEAT_NAME="${HEARTBEAT_NAME:-}"',
        ):
            assert line in text


class TestInstall:
    def test_the_installer_gets_the_file_and_the_name_and_nothing_else(self, box):
        r = sh(
            box,
            "install_heartbeat",
            HEARTBEAT_URL_FILE=box / "push-url",
            HEARTBEAT_NAME="nvr 1",
            **ON,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert args_lines(box) == [f"ARGS: --url-file {box / 'push-url'} --name nvr 1"]
        assert (box / "app" / "heartbeat.managed").exists()
        assert "Heartbeat sender installed" in r.stdout

    def test_no_name_means_the_installer_default(self, box):
        sh(box, "install_heartbeat", HEARTBEAT_URL_FILE=box / "push-url", **ON)
        assert args_lines(box) == [f"ARGS: --url-file {box / 'push-url'}"]

    def test_a_key_is_passed_for_files_with_several_lines(self, box):
        sh(
            box,
            "install_heartbeat",
            HEARTBEAT_URL_FILE=box / "push-url",
            HEARTBEAT_URL_KEY="NAS_1_HEARTBEAT_URL",
            **ON,
        )
        assert "--url-key NAS_1_HEARTBEAT_URL" in args_lines(box)[0]

    def test_mode_400_is_fine(self, box):
        (box / "push-url").chmod(0o400)
        sh(box, "install_heartbeat", HEARTBEAT_URL_FILE=box / "push-url", **ON)
        assert len(args_lines(box)) == 1

    def test_running_again_repeats_the_same_call(self, box):
        for _ in range(2):
            r = sh(box, "install_heartbeat", HEARTBEAT_URL_FILE=box / "push-url", **ON)
            assert r.returncode == 0
        first, second = args_lines(box)
        assert first == second
        assert [p.name for p in (box / "app").iterdir()] == ["heartbeat.managed"]

    def test_a_failing_installer_does_not_stop_the_deploy_or_leave_a_marker(self, box):
        r = sh(box, "install_heartbeat", HEARTBEAT_URL_FILE=box / "push-url", STUB_RC="3", **ON)
        assert r.returncode == 0 and "did not install" in r.stdout
        assert not (box / "app" / "heartbeat.managed").exists()


class TestTheUrlStaysSecret:
    def test_never_in_arguments_environment_or_output(self, box):
        r = sh(
            box,
            "install_heartbeat",
            HEARTBEAT_URL_FILE=box / "push-url",
            HEARTBEAT_NAME="nvr",
            **ON,
        )
        assert SECRET not in log(box) and "s3cr3tT0ken" not in log(box)
        assert SECRET not in r.stdout + r.stderr

    def test_an_exported_url_is_not_passed_on(self, box):
        other = "https://monitor.example.com/api/push/otherToken"
        sh(box, "install_heartbeat", HEARTBEAT_URL_FILE=box / "push-url", HEARTBEAT_URL=other, **ON)
        assert len(args_lines(box)) == 1  # the installer did run
        assert "HEARTBEAT_URL_SET: yes" not in log(box)
        assert "otherToken" not in log(box)

    def test_deploy_env_keeps_the_path_and_the_name_but_never_the_url(self, box):
        r = sh(
            box,
            "save_settings; cat $SETTINGS_FILE",
            HEARTBEAT="true",
            HEARTBEAT_URL_FILE=box / "push-url",
            HEARTBEAT_NAME="nvr",
            HEARTBEAT_URL=SECRET,
        )
        assert f"HEARTBEAT_URL_FILE={box / 'push-url'}" in r.stdout
        assert "HEARTBEAT=true" in r.stdout and "HEARTBEAT_NAME=nvr" in r.stdout
        assert SECRET not in r.stdout and "s3cr3tT0ken" not in r.stdout
        assert "HEARTBEAT_URL=" not in r.stdout.replace("HEARTBEAT_URL_FILE=", "").replace(
            "HEARTBEAT_URL_KEY=", ""
        )

    def test_the_real_installer_stores_the_url_root_only_and_prints_nothing_of_it(self, box):
        wrapper = box / "install-real.sh"
        wrapper.write_text(REAL_WRAPPER.format(real=REPO / "ops" / "heartbeat" / "install.sh"))
        wrapper.chmod(0o755)
        fake_root = box / "root"
        r = sh(
            box,
            "install_heartbeat",
            HEARTBEAT_INSTALL_SCRIPT=wrapper,
            FAKE_ROOT=fake_root,
            HEARTBEAT_URL_FILE=box / "push-url",
            HEARTBEAT_NAME="nvr-1",
            **ON,
        )
        assert r.returncode == 0, r.stdout + r.stderr
        conf = fake_root / "etc" / "edge-heartbeat.env"
        assert f"HEARTBEAT_URL={SECRET}" in conf.read_text()
        assert "HEARTBEAT_NAME=nvr-1" in conf.read_text()
        assert oct(conf.stat().st_mode & 0o777) == "0o600"
        assert (fake_root / "etc/systemd/system/edge-heartbeat.timer").exists()
        assert SECRET not in r.stdout + r.stderr
        assert (box / "app" / "heartbeat.managed").exists()


class TestRefusals:
    def refuse(self, box, reason, **env):
        r = sh(box, "install_heartbeat", **{**ON, **env})
        assert r.returncode == 0, r.stdout + r.stderr  # never stops the deploy
        assert reason in r.stdout, r.stdout
        assert args_lines(box) == []
        assert SECRET not in r.stdout
        return r

    def test_true_without_a_file(self, box):
        self.refuse(box, "needs HEARTBEAT_URL_FILE")

    def test_a_missing_file(self, box):
        self.refuse(box, "not a readable file", HEARTBEAT_URL_FILE=box / "nope")

    def test_a_directory(self, box):
        self.refuse(box, "not a readable file", HEARTBEAT_URL_FILE=box)

    @pytest.mark.parametrize("mode", [0o644, 0o640, 0o666, 0o604])
    def test_a_file_others_can_read_is_refused(self, box, mode):
        (box / "push-url").chmod(mode)
        r = self.refuse(box, "must be 600", HEARTBEAT_URL_FILE=box / "push-url")
        assert oct(mode)[2:] in r.stdout

    @pytest.mark.skipif(os.geteuid() != 0, reason="needs root to give a file to someone else")
    def test_a_file_owned_by_someone_else_is_refused(self, box):
        os.chown(box / "push-url", 12345, 12345)
        self.refuse(box, "not owned by root", HEARTBEAT_URL_FILE=box / "push-url")

    @pytest.mark.parametrize("path", ["relative/file", "/tmp/a b", "/tmp/../etc/x", "/tmp/$(id)"])
    def test_unsafe_paths(self, box, path):
        self.refuse(box, "must be an absolute path", HEARTBEAT_URL_FILE=path)

    @pytest.mark.parametrize("name", ["a;b", "$(id)", "x'y", "a/b", "bad\nname"])
    def test_unsafe_names(self, box, name):
        self.refuse(
            box, "HEARTBEAT_NAME may only", HEARTBEAT_URL_FILE=box / "push-url", HEARTBEAT_NAME=name
        )

    def test_unsafe_key(self, box):
        self.refuse(
            box,
            "HEARTBEAT_URL_KEY may only",
            HEARTBEAT_URL_FILE=box / "push-url",
            HEARTBEAT_URL_KEY="a b",
        )

    def test_a_value_that_is_not_true_or_false(self, box):
        r = sh(box, "install_heartbeat", HEARTBEAT="yes", HEARTBEAT_URL_FILE=box / "push-url")
        assert r.returncode == 0 and "must be true or false" in r.stdout and log(box) == ""

    def test_no_installer_next_to_the_deploy_script(self, box):
        self.refuse(
            box,
            "not found next to the deploy script",
            HEARTBEAT_URL_FILE=box / "push-url",
            HEARTBEAT_INSTALL_SCRIPT=box / "missing.sh",
        )


class TestSwitchingOff:
    def test_false_removes_a_sender_this_deploy_installed(self, box):
        sh(box, "install_heartbeat", HEARTBEAT_URL_FILE=box / "push-url", **ON)
        r = sh(box, "install_heartbeat", HEARTBEAT="false")
        assert r.returncode == 0 and "Heartbeat sender removed" in r.stdout
        assert args_lines(box)[-1] == "ARGS: --uninstall"
        assert not (box / "app" / "heartbeat.managed").exists()

    def test_a_sender_installed_by_hand_is_left_alone(self, box):
        r = sh(box, "install_heartbeat", HEARTBEAT="false")
        assert r.returncode == 0 and log(box) == ""

    def test_a_failed_removal_keeps_the_marker_and_says_how(self, box):
        sh(box, "install_heartbeat", HEARTBEAT_URL_FILE=box / "push-url", **ON)
        r = sh(box, "install_heartbeat", HEARTBEAT="false", STUB_RC="1")
        assert r.returncode == 0 and "could not be removed" in r.stdout
        assert (box / "app" / "heartbeat.managed").exists()


class TestWiring:
    def test_deploy_runs_it_after_the_services_are_up_and_before_settings_are_saved(self):
        text = (REPO / "deploy-edge-server.sh").read_text()
        body = text[text.index("run_deploy() {") : text.index("main() {")]
        assert body.index("start_services") < body.index("install_heartbeat")
        assert body.index("install_heartbeat") < body.index("save_settings")

    def test_the_library_is_loaded(self):
        text = (REPO / "deploy-edge-server.sh").read_text()
        assert " heartbeat " in text[text.index("for _lib in") : text.index("unset _lib")]
