"""Optional serial console (lib/serial.sh): GRUB drop-in, serial getty drop-in, the question.

systemctl, update-grub and agetty are stubs on PATH; every path is redirected into a temporary
directory.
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

STUB = '#!/usr/bin/env bash\necho "$(basename "$0") $*" >> "$STUB_LOG"\nexit "${STUB_RC:-0}"\n'

# /proc/tty/driver/serial of a machine with one COM port (slot 0) and empty slots
DRIVER = (
    "serinfo:1.0 driver revision:\n"
    "0: uart:16550A port:000003F8 irq:4 tx:0 rx:0 CTS|DSR\n"
    "1: uart:unknown port:000002F8 irq:3\n"
    "2: uart:unknown port:000003E8 irq:4\n"
)
DRIVER_NONE = "serinfo:1.0 driver revision:\n0: uart:unknown port:000003F8 irq:4\n"


@pytest.fixture
def box(tmp_path):
    """A fake machine: stubs on PATH, a unit folder, a grub.d folder, a serial driver file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("systemctl", "update-grub", "agetty"):
        (bin_dir / name).write_text(STUB)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "log").write_text("")
    (tmp_path / "units").mkdir()
    (tmp_path / "grub.d").mkdir()
    (tmp_path / "serial").write_text(DRIVER)
    return tmp_path


def sh(box, body, stdin="", **env):
    full = {
        "PATH": f"{box / 'bin'}:{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "STUB_LOG": str(box / "log"),
        "EDGE_SERVER_DIR": str(box / "app"),
        "SYSTEMD_DIR": str(box / "units"),
        "GRUB_DEFAULT_DIR": str(box / "grub.d"),
        "SERIAL_DRIVER_FILE": str(box / "serial"),
    }
    full.update({k: str(v) for k, v in env.items()})
    prelude = (
        f"source {shlex.quote(str(REPO / 'deploy-edge-server.sh'))}\n"
        "log() { printf '%s\\n' \"$*\"; }\n"
        "info() { printf '%s\\n' \"$*\"; }; warn() { printf '%s\\n' \"$*\"; }\n"
        "success() { printf '%s\\n' \"$*\"; }\n"
    )
    return subprocess.run(
        [BASH, "-c", prelude + body],
        capture_output=True,
        text=True,
        env=full,
        input=stdin,
        timeout=60,
    )


def calls(box):
    return (box / "log").read_text()


def grub_file(box):
    return box / "grub.d" / "90-edge-serial.cfg"


def getty_file(box, port="ttyS0"):
    return box / "units" / f"serial-getty@{port}.service.d" / "edge-serial.conf"


class TestDetectPort:
    def test_first_real_uart(self, box):
        r = sh(box, "serial_detect_port")
        assert r.stdout.strip() == "ttyS0"

    def test_slot_number_is_the_port_number(self, box):
        (box / "serial").write_text(
            "serinfo:1.0\n0: uart:unknown port:0\n1: uart:16550A port:2F8\n"
        )
        assert sh(box, "serial_detect_port").stdout.strip() == "ttyS1"

    def test_none_when_every_slot_is_unknown(self, box):
        (box / "serial").write_text(DRIVER_NONE)
        assert sh(box, "serial_detect_port").stdout.strip() == ""

    def test_none_when_the_file_is_missing(self, box):
        (box / "serial").unlink()
        r = sh(box, "serial_detect_port")
        assert r.returncode == 0 and r.stdout.strip() == ""


class TestInstall:
    def test_empty_setting_changes_nothing(self, box):
        r = sh(box, "install_serial_console")
        assert r.returncode == 0, r.stdout + r.stderr
        assert list((box / "units").iterdir()) == [] and list((box / "grub.d").iterdir()) == []
        assert calls(box) == ""

    def test_installs_grub_dropin_and_getty(self, box):
        r = sh(box, "install_serial_console", SERIAL_CONSOLE="true")
        assert r.returncode == 0, r.stdout + r.stderr
        grub = grub_file(box).read_text()
        assert "managed by deploy-edge-server.sh" in grub
        assert "console=tty0 console=ttyS0,115200n8" in grub
        assert 'GRUB_TERMINAL="console serial"' in grub
        assert "serial --speed=115200 --unit=0 --word=8 --parity=no --stop=1" in grub
        assert "GRUB_TIMEOUT_STYLE=menu" in grub and "GRUB_TIMEOUT=5" in grub
        getty = getty_file(box).read_text()
        assert "ExecStart=\n" in getty and "--noclear 115200 - ${TERM}" in getty
        log = calls(box)
        assert "update-grub" in log
        assert "enable serial-getty@ttyS0.service" in log
        assert "restart serial-getty@ttyS0.service" in log
        assert "Serial console installed" in r.stdout

    def test_grub_dropin_keeps_the_existing_kernel_options(self, box):
        sh(box, "install_serial_console", SERIAL_CONSOLE="true")
        # sourced the way update-grub does, after /etc/default/grub
        r = sh(
            box,
            f'GRUB_CMDLINE_LINUX="quiet"; source {shlex.quote(str(grub_file(box)))}; '
            'echo "$GRUB_CMDLINE_LINUX|$GRUB_TIMEOUT"',
        )
        assert r.stdout.strip() == "quiet console=tty0 console=ttyS0,115200n8|5"

    def test_second_run_is_idempotent_and_skips_update_grub(self, box):
        sh(box, "install_serial_console", SERIAL_CONSOLE="true")
        (box / "log").write_text("")
        before = grub_file(box).read_text()
        r = sh(box, "install_serial_console", SERIAL_CONSOLE="true")
        assert r.returncode == 0
        assert grub_file(box).read_text() == before
        assert "update-grub" not in calls(box)

    def test_baud_port_and_timeout_are_used(self, box):
        (box / "serial").write_text("serinfo:1.0\n0: uart:unknown\n1: uart:16550A port:2F8\n")
        sh(
            box,
            "install_serial_console",
            SERIAL_CONSOLE="true",
            SERIAL_CONSOLE_BAUD="9600",
            SERIAL_GRUB_TIMEOUT="0",
        )
        grub = grub_file(box).read_text()
        assert "console=ttyS1,9600n8" in grub and "--unit=1" in grub and "--speed=9600" in grub
        assert "GRUB_TIMEOUT" not in grub  # 0 leaves the timeout alone
        assert "9600 - ${TERM}" in getty_file(box, "ttyS1").read_text()

    def test_no_port_found_skips_with_a_message(self, box):
        (box / "serial").write_text(DRIVER_NONE)
        r = sh(box, "install_serial_console", SERIAL_CONSOLE="true")
        assert r.returncode == 0
        assert "no built-in serial port" in r.stdout
        assert list((box / "grub.d").iterdir()) == [] and calls(box) == ""

    @pytest.mark.parametrize(
        "name,value",
        [
            ("SERIAL_CONSOLE", "yes"),
            ("SERIAL_CONSOLE_PORT", "ttyUSB0"),
            ("SERIAL_CONSOLE_PORT", "ttyS0; reboot"),
            ("SERIAL_CONSOLE_BAUD", "250000"),
        ],
    )
    def test_bad_values_change_nothing_and_do_not_stop_the_deploy(self, box, name, value):
        env = {"SERIAL_CONSOLE": "true", name: value}
        r = sh(box, "install_serial_console", **env)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "serial" in r.stdout.lower()
        assert list((box / "grub.d").iterdir()) == []
        assert not list((box / "units").iterdir())

    def test_non_numeric_timeout_falls_back_to_five(self, box):
        r = sh(box, "install_serial_console", SERIAL_CONSOLE="true", SERIAL_GRUB_TIMEOUT="soon")
        assert "using 5" in r.stdout
        assert "GRUB_TIMEOUT=5" in grub_file(box).read_text()

    def test_without_grub_only_the_login_prompt_is_installed(self, box):
        (box / "bin" / "update-grub").unlink()
        # keep real grub tools out of the way: PATH is the stub dir plus the system one, so
        # run with a PATH that only has the stubs and the basics
        r = sh(
            box,
            "PATH=$STUBS:/usr/bin:/bin; hash -r; "
            "command -v update-grub grub-mkconfig >/dev/null && exit 77; install_serial_console",
            SERIAL_CONSOLE="true",
            STUBS=box / "bin",
        )
        if r.returncode == 77:
            pytest.skip("this machine has GRUB tools on its system PATH")
        assert r.returncode == 0, r.stdout + r.stderr
        assert list((box / "grub.d").iterdir()) == []
        assert getty_file(box).exists()
        assert "No GRUB here" in r.stdout

    def test_update_grub_failure_is_a_warning_not_a_stop(self, box):
        (box / "bin" / "update-grub").write_text("#!/usr/bin/env bash\nexit 1\n")
        r = sh(box, "install_serial_console", SERIAL_CONSOLE="true")
        assert r.returncode == 0
        assert "update-grub failed" in r.stdout


class TestRemove:
    def test_false_removes_only_what_we_installed(self, box):
        sh(box, "install_serial_console", SERIAL_CONSOLE="true")
        (box / "log").write_text("")
        r = sh(box, "install_serial_console", SERIAL_CONSOLE="false")
        assert r.returncode == 0, r.stdout + r.stderr
        assert not grub_file(box).exists()
        assert not getty_file(box).exists()
        log = calls(box)
        assert "disable --now serial-getty@ttyS0.service" in log and "update-grub" in log
        assert "Serial console switched off" in r.stdout

    def test_false_leaves_files_that_are_not_ours(self, box):
        grub_file(box).write_text('GRUB_TERMINAL="serial"\n')
        getty_file(box).parent.mkdir(parents=True)
        getty_file(box).write_text("[Service]\nExecStart=\nExecStart=/bin/true\n")
        r = sh(box, "install_serial_console", SERIAL_CONSOLE="false")
        assert r.returncode == 0
        assert grub_file(box).exists() and getty_file(box).exists()
        assert calls(box) == ""

    def test_false_with_nothing_installed_does_nothing(self, box):
        r = sh(box, "install_serial_console", SERIAL_CONSOLE="false")
        assert r.returncode == 0 and calls(box) == "" and r.stdout.strip() == ""


class TestQuestion:
    def test_asks_on_a_manual_run_with_a_port_and_yes_enables(self, box):
        r = sh(box, 'resolve_serial_console_choice; echo "got=$SERIAL_CONSOLE"', stdin="y\n")
        assert (
            "This machine has a serial port (ttyS0)" in r.stdout
        )  # read -p itself prints only on a terminal
        assert r.stdout.strip().endswith("got=true")

    @pytest.mark.parametrize("answer", ["\n", "n\n", "no\n", "maybe\n", ""])
    def test_anything_but_yes_means_no(self, box, answer):
        r = sh(box, 'resolve_serial_console_choice; echo "got=$SERIAL_CONSOLE"', stdin=answer)
        assert r.stdout.strip().endswith("got=false")

    def test_no_question_without_a_port(self, box):
        (box / "serial").write_text(DRIVER_NONE)
        r = sh(box, 'resolve_serial_console_choice; echo "got=[$SERIAL_CONSOLE]"', stdin="y\n")
        assert "This machine has a serial port" not in r.stdout
        assert r.stdout.strip().endswith("got=[]")

    def test_no_question_in_batch_mode(self, box):
        r = sh(
            box,
            'resolve_serial_console_choice; echo "got=[$SERIAL_CONSOLE]"',
            stdin="y\n",
            BATCH_MODE="true",
        )
        assert "This machine has a serial port" not in r.stdout
        assert r.stdout.strip().endswith("got=[]")

    def test_no_question_when_already_set(self, box):
        r = sh(
            box,
            'resolve_serial_console_choice; echo "got=$SERIAL_CONSOLE"',
            stdin="y\n",
            SERIAL_CONSOLE="false",
        )
        assert "This machine has a serial port" not in r.stdout
        assert r.stdout.strip().endswith("got=false")


class TestWiring:
    def test_settings_are_saved_for_auto(self, box):
        r = sh(
            box,
            "save_settings; cat $SETTINGS_FILE",
            SERIAL_CONSOLE="true",
            SERIAL_CONSOLE_BAUD="57600",
        )
        assert "SERIAL_CONSOLE=true" in r.stdout
        assert "SERIAL_CONSOLE_BAUD=57600" in r.stdout
        assert "SERIAL_CONSOLE_PORT=auto" in r.stdout
        assert "SERIAL_GRUB_TIMEOUT=5" in r.stdout

    def test_deploy_asks_in_preflight_and_installs_after_host_protection(self):
        text = (REPO / "deploy-edge-server.sh").read_text()
        body = text[text.index("run_deploy() {") : text.index("main() {")]
        assert body.index("install_cpu_no_turbo") < body.index("install_serial_console")
        assert body.index("install_serial_console") < body.index("start_services")
        pre = (REPO / "lib" / "preflight.sh").read_text()
        assert "resolve_serial_console_choice" in pre
