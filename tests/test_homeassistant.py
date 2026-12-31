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
            *"mosquitto_passwd -c"*)
                [[ -z "${HASH_FAILS:-}" ]] || exit 1
                out="$dir/$(basename "${@: -2:1}")"
                [[ ! -e "$out" ]] || { echo "File exists." >&2; exit 1; }  # as the real one
                read -r first; read -r again  # the tool asks twice
                [[ -n "$first" && "$first" == "$again" ]] || exit 1
                echo "${@: -1}:$hash" > "$out" ;;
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
            "environment": ["TZ=Europe/Berlin"],  # not a variable: systemd does not know it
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


class TestBrokerPassword:
    """MQTT_PASS: never in a process list, and a changed one reaches the broker and Frigate."""

    NASTY = "a:b c#'\"{x}\\$1"

    def deploy(self, box, password, **env):
        stack(box, INSTALL_MQTT="true", MQTT_USER="lab", MQTT_PASS=password, **env)
        return yaml.safe_load((box / "app/frigate/config.yml").read_text())["mqtt"]

    def test_not_an_argument_and_quoted_for_frigate(self, box):
        mqtt = self.deploy(box, self.NASTY)
        assert mqtt["password"].format() == "a:b c#'\"{x}\\$1"  # as Frigate reads it
        assert self.NASTY not in (box / "log").read_text()
        assert "--signal HUP" not in (box / "log").read_text()  # nothing runs yet

    def test_a_changed_password(self, box):
        self.deploy(box, "first")
        mqtt = self.deploy(box, self.NASTY, BROKER_RUNNING="true")
        assert mqtt["user"] == "lab" and mqtt["password"].format() == self.NASTY
        assert "docker kill --signal HUP mosquitto" in (box / "log").read_text()

    def test_an_account_from_mqtt_user_stays(self, box):
        self.deploy(box, "first")
        cfg = box / "app/frigate/config.yml"
        cfg.write_text(cfg.read_text().replace("'lab'", "frigate").replace("'first'", "own"))
        (box / "app/mqtt-users").write_text(f"frigate:{HASH}\n")
        assert self.deploy(box, "second")["password"] == "own"


def test_docker_ports_follow_firewall_allow(box):
    """UFW does not see the ports Docker publishes: the same list goes into Docker's chain."""
    for name in ("systemctl", "iptables", "ip6tables"):
        (box / "bin" / name).write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "$STUB_LOG"\n')
        (box / "bin" / name).chmod(0o755)
    (box / "units").mkdir()
    env = {"LOCAL_SUBNET": "192.0.2.0/24", "SYSTEMD_DIR": box / "units"}
    script = box / "app" / "docker-firewall.sh"

    def rules(allow):
        r = sh(box, "set -euo pipefail; install_host_helpers", FIREWALL_ALLOW=allow, **env)
        assert r.returncode == 0, r.stdout + r.stderr
        (box / "log").write_text("")
        r = subprocess.run([BASH, script], env=environment(box, {}), capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return [x for x in (box / "log").read_text().splitlines() if "ctorigdstport" in x]

    port, dnat = "-m conntrack --ctorigdstport", "-m conntrack --ctstate DNAT --ctorigdstport"
    listed = [
        f"-s 198.51.100.7 -p tcp {port} 1883 -j RETURN",
        f"-s 203.0.113.0/24 -p tcp {port} 8080 -j RETURN",
        f"-s 203.0.113.9 -p tcp {port} 8080 -j RETURN",
        f"-s 203.0.113.0/24 -p udp {port} 53 -j RETURN",
    ]
    others = "203.0.113.0/24:8080 203.0.113.9:8080/tcp 203.0.113.0/24:53/udp"
    got = rules(f"198.51.100.7:1883 bad:1 {others}")
    assert [x.split("-w -A EDGE-DOCKER-INPUT ")[1] for x in got if "mangle" not in x] == listed
    # a port that is not ours is closed for all others, whatever Tailscale accepts later
    closed = [x.split(" -w -t mangle -A EDGE-DOCKER-INPUT ") for x in got if "mangle" in x]
    assert [x for tool, x in closed if tool == "iptables"] == [
        *listed[1:],
        f"-p tcp {dnat} 8080 -j DROP",
        f"-p udp {dnat} 53 -j DROP",
    ]
    local = "-m addrtype --dst-type LOCAL"
    assert [x for tool, x in closed if tool == "ip6tables"] == [
        f"-p tcp {dnat} 8080 -j DROP",
        f"-p tcp {local} {port} 8080 -j DROP",
        f"-p udp {dnat} 53 -j DROP",
        f"-p udp {local} {port} 53 -j DROP",
    ]
    # without an entry, and with one for an own port, nothing is closed
    assert rules("") == []
    assert len(rules("198.51.100.7:8971")) == 1
    assert "mangle -A" not in (box / "log").read_text()
    unit = (box / "units" / "edge-docker-firewall.service").read_text()
    assert "Before=docker.service" in unit  # at boot: the rules first, then the containers


def test_openmediavault_says_that_the_list_has_no_effect(box):
    body = "platform_is_omv() { return 0; }; configure_firewall"
    r = sh(box, body, FIREWALL_ALLOW="192.0.2.7:8080")
    assert r.returncode == 0 and "NO effect" in r.stdout and "192.0.2.7:8080" in r.stdout
    assert "NO effect" not in sh(box, body).stdout


def test_tailscale_key_is_not_an_argument(box):
    body = 'echo "$*" >> "$STUB_LOG"; for a; do case "$a" in *file:*) cat "${a#*file:}" > "$KEY";; esac; done'
    (box / "bin" / "tailscale").write_text(f"#!/usr/bin/env bash\n{body}\n")
    (box / "bin" / "systemctl").write_text("#!/usr/bin/env bash\n")
    for name in ("tailscale", "systemctl"):
        (box / "bin" / name).chmod(0o755)
    r = sh(box, "install_tailscale", TAILSCALE_AUTH_KEY="tskey-example", KEY=box / "key")
    assert r.returncode == 0, r.stderr
    log = (box / "log").read_text()
    assert "tskey-example" not in log and (box / "key").read_text() == "tskey-example\n"
    assert not Path(log.split("file:")[1].split()[0]).exists()


def test_images_that_cannot_be_pulled_leave_the_old_compose_file(box):
    stack(box)
    compose = box / "app" / "docker-compose.yml"
    old = compose.read_text()
    (box / "bin" / "systemctl").write_text("#!/usr/bin/env bash\n")
    (box / "bin" / "systemctl").chmod(0o755)
    run = 'set -euo pipefail; log() { echo "$2"; }; create_app_stack; start_services'
    docker = (box / "bin" / "docker").read_text()
    fails = 'case "$*" in *--services) echo frigate; exit ;; "compose pull"*) exit 1 ;; esac\n'
    (box / "bin" / "docker").write_text(docker.replace('case "$1" in', fails + 'case "$1" in'))
    r = sh(box, run, FRIGATE_IMAGE="example/frigate:none")
    assert r.returncode == 1 and "no container was changed" in r.stdout
    assert compose.read_text() == old and "compose up" not in (box / "log").read_text()
    (box / "bin" / "docker").write_text(docker)
    r = sh(box, run, FRIGATE_IMAGE="example/frigate:new")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "example/frigate:new" in compose.read_text()
    assert not Path(f"{compose}.previous").exists()


class TestWithoutFrigate:
    """INSTALL_FRIGATE=false (lib/stack.sh, services.sh, network.sh, preflight.sh)."""

    OFF = {"INSTALL_FRIGATE": "false"}

    def test_the_others_are_the_same_and_its_files_stay(self, box):
        full, _ = stack(box, INSTALL_MQTT="true", MQTT_PASS="x")
        config = box / "app" / "frigate" / "config.yml"
        config.write_text("mine\n")
        left, _ = stack(box, INSTALL_MQTT="true", MQTT_PASS="x", **self.OFF)
        full.pop("frigate")
        assert left == full  # so Docker leaves their containers alone
        assert config.read_text() == "mine\n"

    def test_nothing_of_frigate_is_made_on_a_new_server(self, box):
        services, _ = stack(box, **self.OFF)
        assert set(services) == {"homeassistant"}
        assert not (box / "app" / "frigate").exists()

    def test_the_bot_alone(self, box):
        env = {"INSTALL_HOMEASSISTANT": "false", "INSTALL_TELEGRAM_BOT": "true", **self.OFF}
        bot = stack(box, **env)[0]["telegram-bot"]
        assert "FRIGATE_URL=" in bot["environment"]
        assert not [v for v in bot["volumes"] if "frigate" in v]
        with_it = stack(box, **{**env, "INSTALL_FRIGATE": "true"})[0]["telegram-bot"]
        assert "FRIGATE_URL=http://frigate:5000" in with_it["environment"]
        assert "STORAGE_PATH=/media/frigate" in with_it["environment"]
        assert f"{box / 'storage'}/frigate:/media/frigate:ro" in with_it["volumes"]

    def test_nothing_at_all_is_refused_and_the_old_file_stays(self, box):
        stack(box)
        compose = box / "app" / "docker-compose.yml"
        old = compose.read_text()
        r = sh(box, "create_app_stack", INSTALL_HOMEASSISTANT="false", **self.OFF)
        assert r.returncode == 1 and compose.read_text() == old

    @pytest.mark.parametrize("on", ["true", "false"])
    def test_firewall_names_health_check_and_summary(self, box, on):
        body = (
            "platform_is_omv() { return 1; }; resolve_local_subnet() { :; }; LOCAL_SUBNET=192.0.2.0/24\n"
            'ufw() { local IFS=" "; echo "ufw $*"; }; hostname() { echo 192.0.2.10; }\n'
            'configure_firewall; echo "names=[$(stack_containers)]"; show_summary; configure_storage\n'
        )
        r = sh(box, body, INSTALL_FRIGATE=on, INSTALL_HOMEASSISTANT="true")
        assert r.returncode == 0, r.stdout + r.stderr
        names = "frigate homeassistant" if on == "true" else "homeassistant"
        assert f"names=[{names}]" in r.stdout
        assert ("to any port 8971" in r.stdout) is (on == "true")
        assert ("Frigate NVR" in r.stdout) is (on == "true")
        assert "port 8123" in r.stdout

    def test_verify_does_not_wait_for_frigate(self, box):
        body = "docker() { echo running; }; curl() { return 7; }; verify_stack && echo UP"
        env = {"INSTALL_HOMEASSISTANT": "true", "VERIFY_TIMEOUT": "1", "VERIFY_POLL": "1"}
        assert "UP" in sh(box, body, **env, **self.OFF).stdout
        assert "UP" not in sh(box, body, **env).stdout

    def test_it_is_saved_and_a_wrong_value_stops(self, box):
        sh(box, "save_settings", **self.OFF)
        assert "INSTALL_FRIGATE=false" in (box / "app" / "deploy.env").read_text()
        r = sh(box, "preflight_checks", INSTALL_FRIGATE="maybe")
        assert r.returncode == 1 and "Testing internet" not in r.stdout


@pytest.mark.parametrize("asked,policy", [("", ""), ("missing", "--policy missing ")])
def test_which_images_are_pulled(box, asked, policy):
    env = {"PULL_IMAGES": asked} if asked else {}
    stub = (
        'systemctl() { :; }; docker() { local IFS=" "; [[ "$*" != *--services ]] || printf "frigate\\ntelegram-bot\\n"; '
        'echo "docker $*" >> "$STUB_LOG"; }; mkdir -p "$APP_DIR"; start_services'
    )
    assert sh(box, stub, **env).returncode == 0
    assert f"docker compose pull {policy}frigate\n" in (box / "log").read_text()
