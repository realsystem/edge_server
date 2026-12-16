"""The BMC appliance step of the deploy (lib/bmc.sh, ``--bmc``).

Everything that would touch the machine is a stub on PATH (apt-get, systemctl, useradd, ufw, curl,
...) that records its arguments, and every path the deploy writes is moved under a temporary
directory, so the tests need neither root nor a Raspberry Pi. The API token and the MQTT password
below are secrets: they must reach their files and nothing else (no argument, no log line, no
deploy.env, no config.yaml).
"""

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

TOKEN = "tok-3f9a1c-DO-NOT-LEAK"
MQTT_PW = "mqtt-pw-7b2e-DO-NOT-LEAK"

STUBS = {
    "apt-get": 'echo "apt-get $*" >> "$STUB_LOG"',
    "useradd": 'echo "useradd $*" >> "$STUB_LOG"',
    "usermod": 'echo "usermod $*" >> "$STUB_LOG"',
    "groupadd": 'echo "groupadd $*" >> "$STUB_LOG"',
    "timedatectl": 'echo "timedatectl $*" >> "$STUB_LOG"',
    "journalctl": 'echo "journal line"',
    "tailscale": 'echo "tailscale $*" >> "$STUB_LOG"',
    "ufw": 'echo "ufw $*" >> "$STUB_LOG"',
    "systemctl": r"""
echo "systemctl $*" >> "$STUB_LOG"
case "$1" in
    is-active) [[ -e "$STUB_STATE/active" ]]; exit $? ;;
    restart | start) [[ -n "${STUB_NO_START:-}" ]] || touch "$STUB_STATE/active" ;;
esac
exit 0
""",
    "curl": r"""
echo "curl $*" >> "$STUB_LOG"
if [[ " $* " == *" -K - "* ]]; then cat >> "$STUB_CURL_STDIN"; exit "${STUB_CURL_RC:-0}"; fi
exit 0
""",
}

OS_RELEASE = (
    'ID=debian\nVERSION_ID="12"\nVERSION_CODENAME=bookworm\n'
    'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\n'
)

CONFIG = """node_id: bmc1
dry_run: true
http: {enabled: true, host: 0.0.0.0, port: 8080}
mqtt: {enabled: false}
hosts:
  - id: nas
    name: NAS
    address: 203.0.113.20
    check: {tcp_port: 22}
    power: {backend: atx_gpio, pwr_sw_gpio: 17, pwr_led_gpio: 22}
"""

CONFIG_MQTT = CONFIG.replace(
    "mqtt: {enabled: false}", "mqtt: {enabled: true, host: mqtt.example.com, username: bmc}"
)


@pytest.fixture
def box(tmp_path):
    for d in ("bin", "state", "app", "etc", "opt", "units", "apt", "sysconf"):
        (tmp_path / d).mkdir()
    for name, body in STUBS.items():
        f = tmp_path / "bin" / name
        f.write_text("#!/usr/bin/env bash\n" + body + "\n")
        f.chmod(0o755)
    (tmp_path / "log").write_text("")
    (tmp_path / "curl-stdin").write_text("")
    (tmp_path / "os-release").write_text(OS_RELEASE)
    (tmp_path / "pi-model").write_bytes(b"Raspberry Pi 4 Model B Rev 1.4\x00")
    (tmp_path / "boot-config.txt").write_text("[all]\ndtparam=audio=on\n")
    (tmp_path / "bmc.yaml").write_text(CONFIG)
    return tmp_path


def env_for(box, **extra):
    env = {
        "PATH": f"{box / 'bin'}:{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "STUB_LOG": str(box / "log"),
        "STUB_STATE": str(box / "state"),
        "STUB_CURL_STDIN": str(box / "curl-stdin"),
        "EDGE_SERVER_DIR": str(box / "app"),
        "BMC_ETC_DIR": str(box / "etc"),
        "BMC_OPT_DIR": str(box / "opt"),
        "SYSTEMD_DIR": str(box / "units"),
        "SYSTEMD_CONF_DIR": str(box / "sysconf"),
        "APT_CONF_DIR": str(box / "apt"),
        "OS_RELEASE_FILE": str(box / "os-release"),
        "PI_MODEL_FILE": str(box / "pi-model"),
        "BOOT_CONFIG_FILE": str(box / "boot-config.txt"),
        "SER2NET_CONFIG": str(box / "ser2net.yaml"),
        "LOCAL_SUBNET": "192.0.2.0/24",
        "TIMEZONE": "UTC",
        "BATCH_MODE": "true",
        "BMC_VERIFY_TIMEOUT": "3",
        "BMC_VERIFY_POLL": "0.1",
    }
    env.update({k: str(v) for k, v in extra.items()})
    return env


def sh(box, body, **extra):
    prelude = (
        f"source {shlex.quote(str(REPO / 'deploy-edge-server.sh'))}\n"
        "log() { printf '%s\\n' \"$*\"; }\n"
        "info() { printf '%s\\n' \"$*\"; }; warn() { printf 'WARN: %s\\n' \"$*\"; }\n"
        "success() { printf '%s\\n' \"$*\"; }\n"
        "fatal() { printf 'FATAL: %s\\n' \"$*\" >&2; exit 1; }\n"
        "bmc_require_root() { :; }\n"
    )
    return subprocess.run(
        [BASH, "-c", prelude + body],
        capture_output=True,
        text=True,
        env=env_for(box, **extra),
        timeout=120,
    )


def deploy(box, **extra):
    extra.setdefault("BMC_CONFIG_FILE", box / "bmc.yaml")
    extra.setdefault("DEPLOY_PROFILE", "bmc")
    return sh(box, "run_deploy_bmc", **extra)


def calls(box):
    return (box / "log").read_text().splitlines()


def changes(box):
    """What the deploy asked the machine to do: everything but the connectivity probe."""
    return [c for c in calls(box) if not c.startswith("curl -sS")]


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


# ---------------------------------------------------------------- a fresh Pi
def test_fresh_pi_gets_everything(box):
    r = deploy(box)
    assert r.returncode == 0, r.stdout + r.stderr
    etc, opt = box / "etc", box / "opt"
    # the daemon, its unit and the config
    assert (opt / "bmc_daemon.py").read_bytes() == (REPO / "bmc" / "bmc_daemon.py").read_bytes()
    assert mode(opt / "bmc_daemon.py") == 0o755
    assert (box / "units" / "diy-bmc.service").read_bytes() == (
        REPO / "bmc" / "diy-bmc.service"
    ).read_bytes()
    assert (etc / "config.yaml").read_text() == CONFIG
    assert mode(etc / "config.yaml") == 0o640 and mode(etc) == 0o750
    assert (etc / "config.example.yaml").exists()
    # the token: a new random one, in its own 640 file
    token = (etc / "api-token").read_text().strip()
    assert len(token) >= 40 and mode(etc / "api-token") == 0o640
    rtoken = (etc / "read-token").read_text().strip()
    assert len(rtoken) >= 40 and rtoken != token and mode(etc / "read-token") == 0o640
    # what the machine was told to do
    log = calls(box)
    install = next(c for c in log if c.startswith("apt-get install"))
    for pkg in ("python3-libgpiod", "python3-aiohttp", "python3-paho-mqtt", "iputils-ping", "ufw"):
        assert pkg in install
    assert "ser2net" not in install
    assert any(c.startswith("useradd") and "diy-bmc" in c for c in log)
    assert any(c.startswith("usermod -aG gpio diy-bmc") for c in log)
    assert "systemctl enable diy-bmc" in log and "systemctl restart diy-bmc" in log
    assert "ufw allow from 192.0.2.0/24 to any port 8080 proto tcp comment diy-bmc API" in log
    assert "ufw default deny incoming" in log
    # hardware watchdog
    assert "RuntimeWatchdogSec=15s" in (box / "sysconf" / "10-diy-bmc-watchdog.conf").read_text()
    assert (box / "boot-config.txt").read_text().count("dtparam=watchdog=on") == 1
    # settings for later runs, without secrets; the config is kept for them
    env = (box / "app" / "deploy.env").read_text()
    assert "DEPLOY_PROFILE=bmc" in env
    assert (box / "app" / "bmc" / "config.source.yaml").read_text() == CONFIG
    assert mode(box / "app" / "bmc" / "config.source.yaml") == 0o600
    # Frigate things are not touched
    assert not any("docker" in c for c in log)
    assert not (box / "app" / "docker-compose.yml").exists()


def test_the_generated_token_is_shown_once_and_never_leaks(box):
    r = deploy(box)
    token = (box / "etc" / "api-token").read_text().strip()
    assert r.stdout.count(token) == 1  # the summary, nowhere else
    assert "shown at the end" in r.stdout
    assert token not in r.stderr
    assert token not in "\n".join(calls(box))
    assert token not in (box / "app" / "deploy.env").read_text()
    assert token not in (box / "etc" / "config.yaml").read_text()
    rtoken = (box / "etc" / "read-token").read_text().strip()
    assert r.stdout.count(rtoken) == 1
    assert rtoken not in r.stderr + "\n".join(calls(box))
    assert rtoken not in (box / "app" / "deploy.env").read_text()
    assert rtoken not in (box / "etc" / "config.yaml").read_text()
    assert f"Bearer {rtoken}" not in (box / "curl-stdin").read_text()
    # the readiness check sends it through stdin, not an argument
    assert f"Bearer {token}" in (box / "curl-stdin").read_text()
    assert not any(token in c for c in calls(box))


def test_second_run_changes_nothing(box):
    deploy(box)
    token = (box / "etc" / "api-token").read_text()
    before = len(calls(box))
    r = deploy(box)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box / "etc" / "api-token").read_text() == token
    assert (box / "etc" / "read-token").read_text().strip() not in r.stdout
    assert "shown at the end" not in r.stdout
    again = calls(box)[before:]
    assert "systemctl restart diy-bmc" not in again
    assert (box / "boot-config.txt").read_text().count("dtparam=watchdog=on") == 1
    assert not (box / "etc" / "config.yaml.new").exists()


def test_later_run_needs_no_flag_for_the_config(box):
    deploy(box)
    (box / "bmc.yaml").unlink()
    r = deploy(box, BMC_CONFIG_FILE="")  # the copy of the last run is used
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box / "etc" / "config.yaml").read_text() == CONFIG


def test_supplied_token_is_used(box):
    r = deploy(box, BMC_API_TOKEN=TOKEN)
    assert (box / "etc" / "api-token").read_text().strip() == TOKEN
    assert TOKEN not in r.stdout + r.stderr
    assert TOKEN not in "\n".join(calls(box))


# ---------------------------------------------------------------- config handling
def test_a_config_edited_by_hand_is_kept(box):
    deploy(box)
    installed = box / "etc" / "config.yaml"
    installed.write_text(CONFIG + "# my change\n")
    (box / "bmc.yaml").write_text(CONFIG.replace("dry_run: true", "dry_run: false"))
    r = deploy(box)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "# my change" in installed.read_text()
    assert "dry_run: false" in (box / "etc" / "config.yaml.new").read_text()
    assert "edited by hand" in r.stdout


def test_an_unedited_config_follows_the_source_and_restarts(box):
    deploy(box)
    before = len(calls(box))
    (box / "bmc.yaml").write_text(CONFIG.replace("name: NAS", "name: Storage"))
    deploy(box)
    assert "name: Storage" in (box / "etc" / "config.yaml").read_text()
    assert "systemctl restart diy-bmc" in calls(box)[before:]


def test_no_config_installs_but_does_not_start(box):
    r = deploy(box, BMC_CONFIG_FILE="")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box / "opt" / "bmc_daemon.py").exists()
    assert "systemctl restart diy-bmc" not in calls(box)
    assert "systemctl enable diy-bmc" not in calls(box)
    assert "No config yet" in r.stdout


def test_an_invalid_config_stops_before_anything_changes(box):
    (box / "bmc.yaml").write_text(CONFIG.replace("backend: atx_gpio", "backend: ipmi"))
    r = deploy(box)
    assert r.returncode != 0
    assert "not a valid BMC config" in r.stderr
    assert changes(box) == []  # not even apt-get
    assert not (box / "opt" / "bmc_daemon.py").exists()


def test_a_missing_config_file_is_refused(box):
    r = deploy(box, BMC_CONFIG_FILE=box / "nope.yaml")
    assert r.returncode != 0 and "not a readable file" in r.stderr


# ---------------------------------------------------------------- MQTT password
def test_mqtt_with_a_username_needs_its_password_when_unattended(box):
    (box / "bmc.yaml").write_text(CONFIG_MQTT)
    r = deploy(box)
    assert r.returncode != 0 and "BMC_MQTT_PASSWORD" in r.stderr
    assert changes(box) == []


def test_mqtt_password_goes_to_its_file_only(box):
    (box / "bmc.yaml").write_text(CONFIG_MQTT)
    r = deploy(box, BMC_MQTT_PASSWORD=MQTT_PW)
    assert r.returncode == 0, r.stdout + r.stderr
    pw = box / "etc" / "mqtt-password"
    assert pw.read_text().strip() == MQTT_PW and mode(pw) == 0o640
    for place in (
        r.stdout,
        r.stderr,
        "\n".join(calls(box)),
        (box / "app" / "deploy.env").read_text(),
        (box / "etc" / "config.yaml").read_text(),
    ):
        assert MQTT_PW not in place
    # a later unattended run reuses the stored password
    again = deploy(box, BMC_MQTT_PASSWORD="")
    assert again.returncode == 0, again.stdout + again.stderr


# ---------------------------------------------------------------- failure and platform details
def test_a_service_that_does_not_come_up_fails_the_deploy(box):
    r = deploy(box, STUB_NO_START="1")
    assert r.returncode != 0
    assert "did not come up" in r.stderr
    assert "journal line" in r.stdout  # the last log lines are shown


def test_an_api_that_does_not_answer_fails_the_deploy(box):
    r = deploy(box, STUB_CURL_RC="22")
    assert r.returncode != 0 and "did not come up" in r.stderr


def test_not_a_raspberry_pi_warns_and_skips_the_boot_config(box):
    (box / "pi-model").write_text("Some other board\n")
    r = deploy(box)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "does not look like a Raspberry Pi" in r.stdout
    assert "dtparam=watchdog" not in (box / "boot-config.txt").read_text()


def test_hardware_watchdog_can_be_turned_off(box):
    r = deploy(box, BMC_HW_WATCHDOG="false")
    assert r.returncode == 0
    assert not (box / "sysconf" / "10-diy-bmc-watchdog.conf").exists()
    assert "dtparam=watchdog" not in (box / "boot-config.txt").read_text()


def test_unsupported_system_stops_early(box):
    (box / "os-release").write_text('ID=fedora\nPRETTY_NAME="Fedora"\n')
    r = deploy(box)
    assert r.returncode != 0 and "Unsupported system" in r.stderr
    assert changes(box) == []


def test_fleet_mode_is_refused(box):
    r = sh(box, "FLEET_ACTIVE=true; run_deploy_bmc", DEPLOY_PROFILE="bmc")
    assert r.returncode != 0 and "not part of a fleet file" in r.stderr


# ---------------------------------------------------------------- serial-over-LAN
SERIAL = "/dev/serial/by-id/usb-FTDI_FT232R-if00-port0"


def test_ser2net_is_off_by_default(box):
    deploy(box)
    assert not (box / "ser2net.yaml").exists()


def test_ser2net_is_configured_from_the_settings(box):
    r = deploy(box, BMC_SER2NET="true", BMC_SERIAL_DEVICE=SERIAL, BMC_SERIAL_LISTEN="192.0.2.5")
    assert r.returncode == 0, r.stdout + r.stderr
    text = (box / "ser2net.yaml").read_text()
    assert SERIAL in text and "tcp,192.0.2.5,2000" in text and "REPLACE_WITH" not in text
    assert "ser2net" in next(c for c in calls(box) if c.startswith("apt-get install"))
    assert "systemctl restart ser2net" in calls(box)


def test_ser2net_listens_locally_by_default_and_keeps_an_old_config(box):
    (box / "ser2net.yaml").write_text("old: config\n")
    deploy(box, BMC_SER2NET="true", BMC_SERIAL_DEVICE=SERIAL)
    assert "tcp,127.0.0.1,2000" in (box / "ser2net.yaml").read_text()
    assert (box / "ser2net.yaml.orig").read_text() == "old: config\n"


def test_ser2net_without_a_device_is_installed_but_not_configured(box):
    r = deploy(box, BMC_SER2NET="true")
    assert r.returncode == 0
    assert not (box / "ser2net.yaml").exists() and "BMC_SERIAL_DEVICE" in r.stdout


@pytest.mark.parametrize("device", ["/dev/../etc/passwd", "ttyUSB0", "/dev/tty;rm", "/dev/a b"])
def test_odd_serial_device_paths_are_refused(box, device):
    r = deploy(box, BMC_SER2NET="true", BMC_SERIAL_DEVICE=device)
    assert r.returncode != 0 and "BMC_SERIAL_DEVICE" in r.stderr
    assert changes(box) == []


def test_serial_listen_must_be_an_address(box):
    r = deploy(box, BMC_SERIAL_LISTEN="0.0.0.0; reboot")
    assert r.returncode != 0 and "BMC_SERIAL_LISTEN" in r.stderr


# ---------------------------------------------------------------- the entry point
def test_a_bmc_machine_is_not_flipped_to_the_frigate_deploy_by_a_plain_run(box):
    (box / "app" / "deploy.env").write_text("[[ -v DEPLOY_PROFILE ]] || DEPLOY_PROFILE=bmc\n")
    r = sh(box, "main || echo rc=$?")
    assert "rc=2" in r.stdout
    assert "--bmc" in r.stderr and "deployed as a BMC appliance" in r.stderr


def test_bmc_config_flag_needs_a_file(box):
    r = sh(box, "main --bmc-config || echo rc=$?")
    assert "rc=2" in r.stdout and "needs a file" in r.stderr


def test_usage_mentions_the_flags(box):
    r = sh(box, "usage")
    assert "--bmc" in r.stdout and "--bmc-config" in r.stdout


def test_saved_profile_is_read_from_deploy_env(box):
    r = sh(box, "saved_deploy_profile")
    assert r.stdout.strip() == ""
    (box / "app" / "deploy.env").write_text("[[ -v DEPLOY_PROFILE ]] || DEPLOY_PROFILE=bmc\n")
    assert sh(box, "saved_deploy_profile").stdout.strip() == "bmc"


def test_the_normal_deploy_is_unchanged_by_default(box):
    r = sh(box, 'echo "profile=$DEPLOY_PROFILE"')
    assert "profile=full" in r.stdout


def test_summary_warns_when_nothing_watches_the_bmc(box):
    r = deploy(box)
    assert "Nothing watches this BMC" in r.stdout
    assert "/var/lib/diy-bmc/audit.jsonl" in r.stdout
