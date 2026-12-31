"""The Home Assistant container's options and the extra MQTT accounts.

lib/homeassistant.sh, lib/stack.sh and host/mqtt-user.sh. No Docker here: `docker` is a stub that
"hashes" the way mosquitto_passwd does, so that the files around it can be checked.
"""

import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")
STICK = "/dev/serial/by-id/usb-Example_Zigbee_Stick-if00-port0"
HASH = "$7$101$c2FsdA==$aGFzaA=="

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$STUB_LOG"
hash='$7$101$c2FsdA==$aGFzaA=='
case "$1" in
    inspect) echo "${BROKER_RUNNING:-false}" ;;
    run)
        dir=""
        for a in "$@"; do case "$a" in *:/mosquitto/config | *:/work) dir="${a%:*}" ;; esac; done
        case "$*" in
            *"-b -c"*)
                [[ ! -e "$dir/passwd" ]] || { echo "File exists." >&2; exit 1; }  # as the real one
                echo "${@: -2:1}:$hash" > "$dir/passwd" ;;
            *"mosquitto_passwd -c"*)
                [[ -z "${HASH_FAILS:-}" ]] || exit 1
                read -r first; read -r again  # the tool asks twice
                [[ -n "$first" && "$first" == "$again" ]] || exit 1
                echo "${@: -1}:$hash" > "$dir/hash" ;;
        esac ;;
esac
exit 0
"""


@pytest.fixture
def box(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ok = "#!/usr/bin/env bash\nexit 0\n"
    for name, body in {"docker": DOCKER, "sleep": ok, "chown": ok}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "log").write_text("")
    return tmp_path


def environment(box, env):
    full = {
        "PATH": f"{box / 'bin'}:{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "STUB_LOG": str(box / "log"),
        "EDGE_SERVER_DIR": str(box / "app"),
        "EDGE_STORAGE_DIR": str(box / "storage"),
        "DRI_DEVICE": str(box / "no-gpu"),
        "DEVICE_ROOT": str(box / "root"),
        "TIMEZONE": "Europe/Berlin",
    }
    full.update({k: str(v) for k, v in env.items()})
    return full


def sh(box, body, **env):
    prelude = (
        f"source {shlex.quote(str(REPO / 'deploy-edge-server.sh'))}\n"
        "log() { printf '%s\\n' \"$*\"; }\n"
        "info() { printf '%s\\n' \"$*\"; }; warn() { printf '%s\\n' \"$*\"; }\n"
        "success() { printf '%s\\n' \"$*\"; }; error() { printf '%s\\n' \"$*\"; }\n"
    )
    return subprocess.run(
        [BASH, "-c", prelude + body],
        capture_output=True,
        text=True,
        env=environment(box, env),
        timeout=60,
    )


def stack(box, **env):
    r = sh(box, "create_app_stack", **{"INSTALL_HOMEASSISTANT": "true", **env})
    assert r.returncode == 0, r.stdout + r.stderr
    return yaml.safe_load((box / "app" / "docker-compose.yml").read_text())["services"], r


def plug_in(box, path=STICK):
    device = Path(f"{box / 'root'}{path}")
    device.parent.mkdir(parents=True, exist_ok=True)
    device.touch()


def mqtt_user(box, *args, stdin="", **env):
    return subprocess.run(
        [BASH, str(REPO / "host" / "mqtt-user.sh"), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=environment(box, env),
        timeout=60,
    )


class TestContainer:
    def test_the_defaults_are_what_classic_installs_had(self, box):
        services, _ = stack(box)
        assert services["homeassistant"] == {
            "image": "ghcr.io/home-assistant/home-assistant:stable",
            "container_name": "homeassistant",
            "restart": "unless-stopped",
            "logging": services["frigate"]["logging"],
            "ports": ["8123:8123"],
            "privileged": True,
            "environment": ["TZ=${TIMEZONE:-America/Los_Angeles}"],
            "volumes": ["./ha-config:/config", "/etc/localtime:/etc/localtime:ro"],
        }

    def test_off_means_no_service(self, box):
        services, _ = stack(box, INSTALL_HOMEASSISTANT="false", HOMEASSISTANT_NETWORK="host")
        assert "homeassistant" not in services

    def test_a_pinned_image(self, box):
        image = "ghcr.io/home-assistant/home-assistant:2026.11.3"
        assert stack(box, HOMEASSISTANT_IMAGE=image)[0]["homeassistant"]["image"] == image

    def test_host_network_publishes_no_port_and_still_waits_for_the_broker(self, box):
        ha = stack(box, HOMEASSISTANT_NETWORK="host", INSTALL_MQTT="true", MQTT_PASS="x")[0]
        assert ha["homeassistant"]["network_mode"] == "host"
        assert "ports" not in ha["homeassistant"]
        assert ha["homeassistant"]["depends_on"] == ["mosquitto"]

    def test_a_device_brings_the_hosts_dev(self, box):
        # Docker ignores "devices:" paths of a privileged container: /dev/serial would be missing
        plug_in(box)
        services, r = stack(box, HOMEASSISTANT_DEVICES=STICK)
        assert "/dev:/dev" in services["homeassistant"]["volumes"]
        assert "devices" not in services["homeassistant"]
        assert "is not connected" not in r.stdout

    def test_a_missing_device_warns_and_does_not_stop_the_start(self, box):
        services, r = stack(box, HOMEASSISTANT_DEVICES=STICK)
        assert "/dev:/dev" in services["homeassistant"]["volumes"]
        assert "devices" not in services["homeassistant"]
        assert "is not connected" in r.stdout

    @pytest.mark.parametrize("bad", ["/etc/shadow", "/dev/../etc/shadow", "/dev/a:/dev/b"])
    def test_only_plain_device_paths(self, box, bad):
        services, r = stack(box, HOMEASSISTANT_DEVICES=bad)
        assert "/dev:/dev" not in services["homeassistant"]["volumes"]
        assert "is not a path under /dev" in r.stdout

    def test_bad_values_warn_and_use_the_default(self, box):
        services, r = stack(box, HOMEASSISTANT_IMAGE="a b", HOMEASSISTANT_NETWORK="wifi")
        assert services["homeassistant"]["image"].endswith(":stable")
        assert "network_mode" not in services["homeassistant"]
        assert "is not an image name" in r.stdout and "must be bridge or host" in r.stdout

    @pytest.mark.parametrize("network,rules", [("bridge", 0), ("host", 1)])
    def test_containers_reach_it_through_the_firewall(self, box, network, rules):
        (box / "bin" / "ufw").write_text('#!/usr/bin/env bash\necho "ufw $*" >> "$STUB_LOG"\n')
        (box / "bin" / "ufw").chmod(0o755)
        env = {"INSTALL_HOMEASSISTANT": "true", "HOMEASSISTANT_NETWORK": network}
        r = sh(box, "configure_firewall", LOCAL_SUBNET="192.0.2.0/24", **env)
        assert r.returncode == 0, r.stdout + r.stderr
        rule = "ufw allow from 172.16.0.0/12 to any port 8123"
        assert (box / "log").read_text().count(rule) == rules

    def test_network_boot_ports_only_when_asked(self, box):
        for name, body in {
            "ufw": 'echo "ufw $*" >> "$STUB_LOG"',
            "ip": 'echo "192.0.2.0/24 dev en7 proto kernel scope link src 192.0.2.5"',
        }.items():
            (box / "bin" / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
            (box / "bin" / name).chmod(0o755)
        lan = {"LOCAL_SUBNET": "192.0.2.0/24"}
        assert sh(box, "configure_firewall", **lan).returncode == 0
        assert "Network boot" not in (box / "log").read_text()
        assert sh(box, "configure_firewall", PXE_FIREWALL="true", **lan).returncode == 0
        log = (box / "log").read_text()
        for rule in ("67 proto udp", "69 proto udp", "4011 proto udp", "8069 proto tcp"):
            assert f"ufw allow in on en7 to any port {rule}" in log
        other = {"LOCAL_SUBNET": "198.51.100.0/24", "PXE_FIREWALL": "true"}
        assert "stay closed" in sh(box, "configure_firewall", **other).stdout

    def test_extra_firewall_rules(self, box):
        (box / "bin" / "ufw").write_text('#!/usr/bin/env bash\necho "ufw $*" >> "$STUB_LOG"\n')
        (box / "bin" / "ufw").chmod(0o755)
        lan = {"LOCAL_SUBNET": "192.0.2.0/24"}
        assert sh(box, "configure_firewall", **lan).returncode == 0
        assert "FIREWALL_ALLOW" not in (box / "log").read_text()
        bad = ["any:22", "192.0.2.7", "192.0.2.300:80", "192.0.2.7:70000", "192.0.2.7:80/icmp", "*"]
        allow = " ".join(["192.0.2.7:8443", *bad, "198.51.100.0/24:53/udp"])
        r = sh(box, "set -euo pipefail; configure_firewall", FIREWALL_ALLOW=allow, **lan)
        assert r.returncode == 0, r.stdout + r.stderr
        log = (box / "log").read_text()
        assert "ufw allow from 192.0.2.7 to any port 8443 proto tcp comment FIREWALL_ALLOW" in log
        assert "ufw allow from 198.51.100.0/24 to any port 53 proto udp" in log
        assert log.count("comment FIREWALL_ALLOW") == 2
        for entry in bad:
            assert f"'{entry}' is not ADDRESS:PORT" in r.stdout
        assert log.rindex("FIREWALL_ALLOW") < log.rindex("ufw --force enable")

    def test_extra_firewall_rules_are_saved_for_auto(self, box):
        (box / "app").mkdir()
        allow = "192.0.2.7:8443 192.0.2.8:8443"
        assert sh(box, "save_settings", FIREWALL_ALLOW=allow).returncode == 0
        saved = box / "app" / "deploy.env"
        r = sh(box, f'unset FIREWALL_ALLOW; source {saved}; echo "got=$FIREWALL_ALLOW"')
        assert f"got={allow}\n" in r.stdout

    def test_extra_firewall_rules_stay_on_every_kind_of_run(self, box):
        (box / "app").mkdir()
        allow = "192.0.2.7:8443 192.0.2.8:8443"
        assert sh(box, "save_settings", FIREWALL_ALLOW=allow, MQTT_USER="old").returncode == 0
        # sh() loads the script without arguments, like a plain manual run
        show = 'echo "got=$FIREWALL_ALLOW user=$MQTT_USER"'
        plain = sh(box, show).stdout
        assert f"got={allow} user=" in plain and "user=old" not in plain  # the only one kept
        assert "got=192.0.2.9:1 " in sh(box, show, FIREWALL_ALLOW="192.0.2.9:1").stdout
        assert "got= user" in sh(box, show, FIREWALL_ALLOW="").stdout
        assert sh(box, "save_settings").returncode == 0  # and it is saved again
        assert f"got={allow} " in sh(box, show).stdout

    def test_network_boot_interface_with_more_networks_and_pipefail(self, box):
        # As in the deploy script: leaving the pipe early would stop it with the firewall off
        net = "echo 192.0.2.0/24 dev en7 proto kernel scope link src 192.0.2.5"
        other = 'for i in {1..3000}; do echo "172.18.0.0/16 dev br-$i proto kernel"; done'
        (box / "bin" / "ip").write_text(f"#!/usr/bin/env bash\n{net}\n{other}\n")
        (box / "bin" / "ip").chmod(0o755)
        r = sh(
            box,
            "set -euo pipefail; LOCAL_SUBNET=192.0.2.0/24; dev=$(pxe_interface); echo dev=$dev; "
            "detect_local_subnet",
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "dev=en7\n" in r.stdout and "192.0.2.0/24 en7 wired" in r.stdout

    def test_the_settings_are_saved_for_auto(self, box):
        (box / "app").mkdir()
        r = sh(box, "save_settings", HOMEASSISTANT_NETWORK="host", HOMEASSISTANT_DEVICES=STICK)
        assert r.returncode == 0, r.stdout + r.stderr
        saved = (box / "app" / "deploy.env").read_text()
        assert "HOMEASSISTANT_NETWORK=host" in saved and STICK in saved


class TestExtraMqttAccounts:
    def passwd(self, box):
        return (box / "app" / "mosquitto" / "config" / "passwd").read_text().splitlines()

    def deploy(self, box):
        return stack(box, INSTALL_MQTT="true", MQTT_USER="main", MQTT_PASS="x")[1]

    def test_without_the_file_only_the_deploys_account(self, box):
        self.deploy(box)
        assert self.passwd(box) == [f"main:{HASH}"]

    def test_accounts_survive_every_deploy(self, box):
        (box / "app").mkdir()
        assert mqtt_user(box, "add", "nodes", stdin="secret\n").returncode == 0
        for _ in range(2):
            self.deploy(box)
            assert self.passwd(box) == [f"main:{HASH}", f"nodes:{HASH}"]

    def test_plain_text_and_the_main_account_are_ignored(self, box):
        (box / "app").mkdir()
        (box / "app" / "mqtt-users").write_text(f"plain:secret\nmain:{HASH}\nok:{HASH}\n")
        r = self.deploy(box)
        assert self.passwd(box) == [f"main:{HASH}", f"ok:{HASH}"]
        assert "not NAME:HASH" in r.stdout and "deploy's own MQTT_USER" in r.stdout
        assert "secret" not in r.stdout

    def test_add_change_remove_on_a_running_broker(self, box):
        self.deploy(box)
        for _ in range(2):  # the second time replaces it
            r = mqtt_user(box, "add", "nodes", stdin="se:cret pass", BROKER_RUNNING="true")
            assert r.returncode == 0, r.stderr
            assert self.passwd(box) == [f"main:{HASH}", f"nodes:{HASH}"]
        calls = (box / "log").read_text()
        assert "kill --signal HUP mosquitto" in calls and "se:cret" not in calls
        users = box / "app" / "mqtt-users"
        assert stat.S_IMODE(users.stat().st_mode) == 0o600
        assert mqtt_user(box, "list").stdout == "nodes\n"
        assert mqtt_user(box, "remove", "nodes").returncode == 0
        assert self.passwd(box) == [f"main:{HASH}"] and users.read_text() == ""
        assert not list((box / "app").glob(".mqtt-user.*"))

    def test_refusals_change_nothing(self, box):
        self.deploy(box)
        before = self.passwd(box)
        assert "own account" in mqtt_user(box, "add", "main", stdin="x\n").stderr
        assert "password is empty" in mqtt_user(box, "add", "nodes", stdin="\n").stderr
        assert "NAME may only" in mqtt_user(box, "add", "a:b", stdin="x\n").stderr
        assert "no account" in mqtt_user(box, "remove", "nobody").stderr
        assert "usage" in mqtt_user(box).stderr
        assert "could not hash" in mqtt_user(box, "add", "n", stdin="x\n", HASH_FAILS="1").stderr
        assert self.passwd(box) == before
        assert not (box / "app" / "mqtt-users").exists()
        assert not list((box / "app").glob(".mqtt-user.*"))
