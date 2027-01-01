"""Behavioural tests for the shell scripts (secrets.sh, deploy scripts, NUT poller).

The deploy scripts are sourced (they only run ``main`` when executed directly)
and individual functions are exercised against a temporary directory, with
system tools such as docker/systemctl/chown replaced by stubs on PATH.
"""

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent


def deploy_text():
    """The deploy code: deploy-edge-server.sh (the outline) followed by lib/*.sh and lib/os/*.sh."""
    files = [REPO / "deploy-edge-server.sh"]
    files += sorted((REPO / "lib").glob("*.sh")) + sorted((REPO / "lib" / "os").glob("*.sh"))
    return "\n".join(f.read_text() for f in files)


BASH = shutil.which("bash")
OPENSSL = shutil.which("openssl")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")


def run_bash(script, env=None, input=None, cwd=REPO):
    full_env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp")}
    full_env.update(env or {})
    return subprocess.run(
        [BASH, "-c", script],
        capture_output=True,
        text=True,
        env=full_env,
        input=input,
        cwd=cwd,
        timeout=60,
    )


# --------------------------------------------------------------------------
# secrets.sh
# --------------------------------------------------------------------------


@pytest.mark.skipif(OPENSSL is None, reason="openssl not available")
class TestSecretsScript:
    PASSWORD = "correct horse"

    @pytest.fixture
    def store(self, tmp_path):
        secrets_dir = tmp_path / "secrets"
        env = {"SECRETS_DIR": str(secrets_dir)}
        result = run_bash("./secrets.sh init", env=env, input=f"{self.PASSWORD}\n{self.PASSWORD}\n")
        assert result.returncode == 0, result.stderr
        return secrets_dir

    def secrets(self, store, *args, input=None, password=PASSWORD):
        env = {"SECRETS_DIR": str(store)}
        if password is not None:
            env["SECRETS_PASSWORD"] = password
        quoted = " ".join("'" + a.replace("'", "'\\''") + "'" for a in args)
        return run_bash(f"./secrets.sh {quoted}", env=env, input=input)

    def test_init_creates_private_encrypted_file(self, store):
        enc = store / "secrets.enc"
        assert enc.exists()
        assert stat.S_IMODE(enc.stat().st_mode) == 0o600
        assert stat.S_IMODE(store.stat().st_mode) == 0o700
        assert b"MQTT_USER" not in enc.read_bytes()
        # No plaintext left behind
        assert sorted(p.name for p in store.iterdir()) == ["secrets.enc"]

    def test_init_rejects_mismatched_passwords(self, tmp_path):
        env = {"SECRETS_DIR": str(tmp_path / "s")}
        result = run_bash("./secrets.sh init", env=env, input="a\nb\n")
        assert result.returncode != 0
        assert "do not match" in result.stderr + result.stdout

    @pytest.mark.parametrize(
        "value",
        [
            "simple",
            "with spaces  and\ttabs",
            "sed|meta&chars/and\\backslash",
            "quote'single\"double",
            "$(touch /tmp/edge-pwned) `id` $HOME",
            "=leading=equals=",
        ],
    )
    def test_set_get_roundtrip_special_characters(self, store, value):
        assert self.secrets(store, "set", "MY_KEY", value).returncode == 0
        result = self.secrets(store, "get", "MY_KEY")
        assert result.returncode == 0
        assert result.stdout.rstrip("\n") == value

    def test_set_replaces_existing_key(self, store):
        self.secrets(store, "set", "MQTT_PASS", "first")
        self.secrets(store, "set", "MQTT_PASS", "second")
        assert self.secrets(store, "get", "MQTT_PASS").stdout.strip() == "second"
        listing = self.secrets(store, "list").stdout
        assert listing.count("MQTT_PASS") == 1

    def test_set_value_from_stdin(self, store):
        # password then value, both on stdin (what bootstrap does over SSH)
        result = self.secrets(
            store, "set", "TOKEN", "-", input=f"{self.PASSWORD}\nfrom stdin\n", password=None
        )
        assert result.returncode == 0, result.stderr
        assert self.secrets(store, "get", "TOKEN").stdout.strip() == "from stdin"

    def test_invalid_key_rejected(self, store):
        result = self.secrets(store, "set", "BAD KEY", "x")
        assert result.returncode != 0
        assert "Invalid key" in result.stderr

    def test_wrong_password_fails_without_output(self, store):
        result = self.secrets(store, "get", "MQTT_USER", password="wrong")
        assert result.returncode != 0
        assert result.stdout == ""

    def test_missing_key_returns_empty(self, store):
        result = self.secrets(store, "get", "NOPE")
        assert result.returncode == 0
        assert result.stdout == ""

    def test_export_is_safe_to_eval(self, store, tmp_path):
        marker = tmp_path / "pwned"
        evil = f"x$(touch {marker})`touch {marker}`'\"; touch {marker}"
        self.secrets(store, "set", "EVIL", evil)
        self.secrets(store, "set", "SPACED", "a b  c")
        script = (
            'eval "$(./secrets.sh export)" && ' 'printf "%s\\n" "$EVIL" && printf "%s\\n" "$SPACED"'
        )
        result = run_bash(
            script, env={"SECRETS_DIR": str(store), "SECRETS_PASSWORD": self.PASSWORD}
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [evil, "a b  c"]
        assert not marker.exists()

    def test_uninitialized_store_errors(self, tmp_path):
        env = {"SECRETS_DIR": str(tmp_path / "none"), "SECRETS_PASSWORD": "x"}
        result = run_bash("./secrets.sh get A", env=env)
        assert result.returncode != 0
        assert "not initialized" in result.stderr

    def test_help(self):
        result = run_bash("./secrets.sh --help")
        assert result.returncode == 0
        assert "Usage" in result.stdout

    def test_unknown_command(self):
        result = run_bash("./secrets.sh frobnicate")
        assert result.returncode != 0


# --------------------------------------------------------------------------
# NUT battery poller
# --------------------------------------------------------------------------


class TestBatteryPoller:
    POLLER = REPO / "plugins" / "nut-power" / "battery-poller.sh"

    def poller(self, body, env=None):
        return run_bash(f"source {self.POLLER}\n{body}", env=env)

    @pytest.mark.parametrize(
        "capacity,ac,on_batt,expected",
        [
            (90, "1", 0, "OL"),
            (90, "0", 10, "OB"),
            (15, "1", 0, "OL LB"),  # low battery even on AC
            (15, "0", 0, "OB LB"),
            (90, "0", 600, "OB LB"),  # on battery for the full delay -> shutdown
            (90, "0", 599, "OB"),
        ],
    )
    def test_compute_status(self, capacity, ac, on_batt, expected):
        result = self.poller(
            f"compute_status {capacity} {ac} {on_batt}",
            env={"NUT_LOW_BATTERY": "20", "NUT_SHUTDOWN_DELAY": "600"},
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected

    def test_delay_zero_disables_timed_shutdown(self):
        result = self.poller("compute_status 90 0 99999", env={"NUT_SHUTDOWN_DELAY": "0"})
        assert result.stdout.strip() == "OB"

    def test_reads_sysfs(self, tmp_path):
        bat = tmp_path / "BAT0"
        ac = tmp_path / "AC"
        bat.mkdir()
        ac.mkdir()
        (bat / "type").write_text("Battery\n")
        (bat / "capacity").write_text("42\n")
        (ac / "type").write_text("Mains\n")
        (ac / "online").write_text("0\n")
        result = self.poller(
            "get_battery_capacity; get_ac_online",
            env={"POWER_SUPPLY_DIR": str(tmp_path)},
        )
        assert result.stdout.split() == ["42", "0"]

    def test_no_battery_defaults(self, tmp_path):
        result = self.poller(
            "get_battery_capacity; get_ac_online", env={"POWER_SUPPLY_DIR": str(tmp_path)}
        )
        assert result.stdout.split() == ["100", "1"]

    def test_write_nut_status(self, tmp_path):
        dummy = tmp_path / "laptop.dev"
        result = self.poller(
            "write_nut_status 55 0 30",
            env={"NUT_DUMMY_FILE": str(dummy), "NUT_LOW_BATTERY": "20"},
        )
        assert result.returncode == 0, result.stderr
        content = dummy.read_text()
        assert "battery.charge: 55" in content
        assert "ups.status: OB\n" in content
        assert "battery.charge.low: 20" in content
        assert not (tmp_path / "laptop.dev.tmp").exists()

    def test_nut_config_has_no_fake_directives(self):
        conf = (REPO / "plugins/nut-power/config/upsmon.conf").read_text()
        directives = [
            line.split()[0] for line in conf.splitlines() if line.strip() and line[0] != "#"
        ]
        assert "ONBATTERYDELAY" not in directives
        assert "edgeserver" not in conf  # no hard-coded password


# --------------------------------------------------------------------------
# Deploy scripts (sourced, functions run against a temp dir)
# --------------------------------------------------------------------------

STUBS = {
    # docker: emulate `docker run ... -v HOST:/mosquitto/config ... mosquitto_passwd`
    "docker": textwrap.dedent("""\
        #!/usr/bin/env bash
        echo "docker $*" >> "$STUB_LOG"
        prev=""
        for a in "$@"; do
            if [[ "$prev" == "-v" && "$a" == *:/mosquitto/config ]]; then
                printf 'user:hash\\n' > "${a%%:*}/passwd"
            fi
            prev="$a"
        done
        exit 0
        """),
    "chown": "#!/usr/bin/env bash\nexit 0\n",
    # ip: a server on 10.0.0.0/24 (enp3s0) with Docker, Tailscale and a Wi-Fi card around.
    # STUB_IP_LINK / STUB_IP_DEFAULT replace the two answers; "fail" makes ip fail.
    "ip": textwrap.dedent("""\
        #!/usr/bin/env bash
        [[ "${STUB_IP_LINK:-}" == fail ]] && exit 1
        case "$*" in
        *"route show default"*)
            printf '%s\\n' "${STUB_IP_DEFAULT-default via 10.0.0.1 dev enp3s0 proto dhcp src 10.0.0.5 metric 100}"
            ;;
        *"scope link"*)
            if [[ -n "${STUB_IP_LINK+x}" ]]; then
                printf '%b\\n' "$STUB_IP_LINK"
            else
                printf '%s\\n' \
                    "172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1 linkdown" \
                    "172.18.0.0/16 dev br-5a1273157628 proto kernel scope link src 172.18.0.1" \
                    "192.168.50.0/24 dev wlp2s0 proto kernel scope link src 192.168.50.7" \
                    "10.0.0.0/24 dev enp3s0 proto kernel scope link src 10.0.0.5"
            fi
            ;;
        esac
        exit 0
        """),
    "systemctl": '#!/usr/bin/env bash\necho "systemctl $*" >> "$STUB_LOG"\nexit 0\n',
}


@pytest.fixture
def stub_path(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        p = bin_dir / name
        p.write_text(body)
        p.chmod(0o755)
    return bin_dir


def run_sourced(script, body, stub_path, env, args=()):
    prelude = (
        f"source {REPO / script} {shlex.join(args)}\n"
        # keep logging out of /var/log and /tmp
        "log() { printf '%s\\n' \"$*\"; }\n"
        "info() { printf '%s\\n' \"$*\"; }; warn() { printf '%s\\n' \"$*\"; }\n"
        "step() { printf '%s\\n' \"$*\"; }; error() { printf '%s\\n' \"$*\"; }\n"
    )
    full_env = {"PATH": f"{stub_path}:{os.environ['PATH']}", "STUB_LOG": str(stub_path / "log")}
    full_env.update(env)
    return run_bash(prelude + body, env=full_env)


class TestDeployEdgeServer:
    def test_sourcing_does_not_run_main(self, stub_path, tmp_path):
        result = run_sourced("deploy-edge-server.sh", "echo sourced-ok", stub_path, {})
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().endswith("sourced-ok")

    @pytest.fixture
    def stack(self, stub_path, tmp_path):
        app = tmp_path / "app"
        storage = tmp_path / "storage"
        env = {
            "EDGE_SERVER_DIR": str(app),
            "EDGE_STORAGE_DIR": str(storage),
            "MQTT_USER": "mqttuser",
            "MQTT_PASS": "s3cret#pass",
            "INSTALL_HOMEASSISTANT": "true",
            "INSTALL_MQTT": "true",
        }
        result = run_sourced("deploy-edge-server.sh", "create_app_stack", stub_path, env)
        assert result.returncode == 0, result.stdout + result.stderr
        return app, storage, result

    def test_full_stack_dependencies(self, stack):
        app, _, _ = stack
        services = yaml.safe_load((app / "docker-compose.yml").read_text())["services"]
        assert services["frigate"]["depends_on"] == ["mosquitto"]
        assert services["homeassistant"]["depends_on"] == ["mosquitto"]

    def test_compose_is_valid_and_uses_storage_dir(self, stack):
        app, storage, _ = stack
        compose = yaml.safe_load((app / "docker-compose.yml").read_text())
        assert set(compose["services"]) == {"mosquitto", "homeassistant", "frigate"}
        frigate = compose["services"]["frigate"]
        assert f"{storage}/frigate:/media/frigate" in frigate["volumes"]
        # Hardware acceleration is opt-in, so no device mapping by default
        assert "devices" not in frigate

    def test_frigate_config_valid_and_private(self, stack):
        app, _, _ = stack
        cfg_path = app / "frigate" / "config.yml"
        cfg = yaml.safe_load(cfg_path.read_text())
        assert cfg["mqtt"]["user"] == "mqttuser"
        assert cfg["mqtt"]["password"] == "s3cret#pass"
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    def test_ha_config_has_no_removed_yaml_integrations(self, stack):
        app, _, _ = stack
        ha = yaml.safe_load((app / "ha-config" / "configuration.yaml").read_text())
        assert "mqtt" not in ha  # `mqtt: broker:` is rejected by current HA
        assert "sensor" not in ha
        assert stat.S_IMODE((app / "ha-config").stat().st_mode) == 0o700

    def test_mosquitto_requires_auth(self, stack):
        app, _, _ = stack
        conf = (app / "mosquitto" / "config" / "mosquitto.conf").read_text()
        assert "allow_anonymous false" in conf
        passwd = app / "mosquitto" / "config" / "passwd"
        assert passwd.exists()
        assert stat.S_IMODE(passwd.stat().st_mode) == 0o600

    def test_rerun_does_not_open_up_permissions(self, stub_path, stack):
        app, storage, _ = stack
        secret = app / "ha-config" / ".storage"
        secret.mkdir()
        (secret / "auth").write_text("{}")
        (secret / "auth").chmod(0o600)
        env = {
            "EDGE_SERVER_DIR": str(app),
            "EDGE_STORAGE_DIR": str(storage),
            "MQTT_USER": "u",
            "MQTT_PASS": "p",
            "INSTALL_HOMEASSISTANT": "true",
            "INSTALL_MQTT": "true",
        }
        result = run_sourced("deploy-edge-server.sh", "create_app_stack", stub_path, env)
        assert result.returncode == 0
        assert stat.S_IMODE((secret / "auth").stat().st_mode) == 0o600

    def test_health_check_uses_configured_dirs(self, stub_path, tmp_path):
        app = tmp_path / "custom-app"
        app.mkdir()
        storage = tmp_path / "custom-storage"
        env = {"EDGE_SERVER_DIR": str(app), "EDGE_STORAGE_DIR": str(storage)}
        # Redirect the systemd unit files into the temp dir, then run the real
        # function (systemctl is stubbed).
        script = (
            f"export UNIT_DIR={tmp_path}\n"
            'eval "$(declare -f create_systemd_service '
            "| sed 's|/etc/systemd/system|'$UNIT_DIR'|g')\"\n"
            "create_systemd_service\n"
        )
        result = run_sourced("deploy-edge-server.sh", script, stub_path, env)
        assert result.returncode == 0, result.stdout + result.stderr
        health = (app / "health-check.sh").read_text()
        assert f'COMPOSE_DIR="{app}"' in health
        assert f'STORAGE_MOUNT="{storage}"' in health
        assert "/opt/edge-server" not in health
        unit = (tmp_path / "edge-server-health.service").read_text()
        assert f"ExecStart={app}/health-check.sh" in unit
        assert subprocess.run([BASH, "-n", str(app / "health-check.sh")]).returncode == 0


# --------------------------------------------------------------------------
# Re-deploy (update) must not wipe a customised Frigate config
# --------------------------------------------------------------------------

CUSTOM_FRIGATE = "# my cameras\ncameras:\n  barn_cam:\n    enabled: true\n"


@pytest.mark.parametrize(
    "script,func,extra_env",
    [
        ("deploy-edge-server.sh", "create_app_stack", {"MQTT_USER": "u", "MQTT_PASS": "p"}),
    ],
)
class TestFrigateConfigPreserved:
    def run(self, stub_path, tmp_path, script, func, extra_env, **more):
        env = {
            "EDGE_SERVER_DIR": str(tmp_path / "app"),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            **extra_env,
            **more,
        }
        result = run_sourced(script, func, stub_path, env)
        assert result.returncode == 0, result.stdout + result.stderr
        return tmp_path / "app" / "frigate", result

    def seed(self, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        cfg = frigate / "config.yml"
        cfg.write_text(CUSTOM_FRIGATE)
        cfg.chmod(0o644)
        return cfg

    def test_fresh_install_creates_config(self, stub_path, tmp_path, script, func, extra_env):
        frigate, result = self.run(stub_path, tmp_path, script, func, extra_env)
        assert yaml.safe_load((frigate / "config.yml").read_text())["cameras"]
        assert not (frigate / "config.yml.new").exists()
        assert "Created Frigate config" in result.stdout

    def test_redeploy_keeps_existing_config(self, stub_path, tmp_path, script, func, extra_env):
        cfg = self.seed(tmp_path)
        frigate, result = self.run(
            stub_path, tmp_path, script, func, extra_env, FRIGATE_CONFIG_MERGE="false"
        )
        assert cfg.read_text() == CUSTOM_FRIGATE
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
        new = frigate / "config.yml.new"
        assert "mqtt" in yaml.safe_load(new.read_text())
        assert stat.S_IMODE(new.stat().st_mode) == 0o600
        assert "Kept existing Frigate config" in result.stdout

    def test_redeploy_merges_settings_and_keeps_the_cameras(
        self, stub_path, tmp_path, script, func, extra_env
    ):
        cfg = self.seed(tmp_path)
        frigate, result = self.run(stub_path, tmp_path, script, func, extra_env)
        data = yaml.safe_load(cfg.read_text())
        assert data["cameras"] == {"barn_cam": {"enabled": True}}
        assert data["detect"] == {"enabled": True} and data["objects"]["track"] == ["person"]
        assert (
            "# my cameras\ncameras:\n  barn_cam:" in cfg.read_text()
        )  # the comment stays on its key
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
        backups = list(frigate.glob("config.yml.bak.*"))
        assert len(backups) == 1 and backups[0].read_text() == CUSTOM_FRIGATE
        assert "Updated Frigate settings" in result.stdout

    def test_overwrite_flag_regenerates_with_backup(
        self, stub_path, tmp_path, script, func, extra_env
    ):
        cfg = self.seed(tmp_path)
        frigate, _ = self.run(
            stub_path, tmp_path, script, func, extra_env, FRIGATE_CONFIG_OVERWRITE="true"
        )
        assert cfg.read_text() != CUSTOM_FRIGATE
        backups = list(frigate.glob("config.yml.bak.*"))
        assert len(backups) == 1 and backups[0].read_text() == CUSTOM_FRIGATE
        assert not (frigate / "config.yml.new").exists()

    def test_replaces_empty_dir_left_by_docker(self, stub_path, tmp_path, script, func, extra_env):
        (tmp_path / "app" / "frigate" / "config.yml").mkdir(parents=True)
        frigate, _ = self.run(stub_path, tmp_path, script, func, extra_env)
        assert (frigate / "config.yml").is_file()


# --------------------------------------------------------------------------
# Frigate-only default (Home Assistant and Mosquitto off)
# --------------------------------------------------------------------------


class TestFrigateOnlyDefault:
    def run(self, stub_path, tmp_path, body="create_app_stack", **env):
        full_env = {
            "EDGE_SERVER_DIR": str(tmp_path / "app"),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "FRIGATE_CONFIG_MERGE": "false",  # these tests are about MQTT, not Frigate's settings
            **env,
        }
        result = run_sourced("deploy-edge-server.sh", body, stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        return tmp_path / "app", result

    def test_only_frigate_in_compose(self, stub_path, tmp_path):
        app, _ = self.run(stub_path, tmp_path)
        services = yaml.safe_load((app / "docker-compose.yml").read_text())["services"]
        assert set(services) == {"frigate"}
        assert "depends_on" not in services["frigate"]
        assert not (app / "mosquitto").exists()
        assert not (app / "ha-config").exists()

    def test_fresh_frigate_config_has_mqtt_off(self, stub_path, tmp_path):
        app, _ = self.run(stub_path, tmp_path)
        cfg = yaml.safe_load((app / "frigate" / "config.yml").read_text())
        assert cfg["mqtt"] == {"enabled": False}

    def test_existing_config_mqtt_turned_off_with_backup(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        cfg = frigate / "config.yml"
        original = (
            "mqtt:\n  enabled: true\n  host: mosquitto\n  password: x\n"
            "cameras:\n  barn:\n    enabled: true\n"
        )
        cfg.write_text(original)
        _, result = self.run(stub_path, tmp_path)
        data = yaml.safe_load(cfg.read_text())
        assert data["mqtt"]["enabled"] is False
        assert data["cameras"] == {"barn": {"enabled": True}}  # cameras untouched
        backups = list(frigate.glob("config.yml.bak.*"))
        assert len(backups) == 1 and backups[0].read_text() == original
        assert "Turned off MQTT" in result.stdout

    def test_existing_config_already_off_untouched(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        cfg = frigate / "config.yml"
        cfg.write_text("mqtt:\n  enabled: false\ncameras: {}\n")
        self.run(stub_path, tmp_path)
        assert cfg.read_text() == "mqtt:\n  enabled: false\ncameras: {}\n"
        assert not list(frigate.glob("config.yml.bak.*"))

    def test_unrecognised_mqtt_layout_warns_only(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        cfg = frigate / "config.yml"
        cfg.write_text("mqtt: {host: broker}\n")
        _, result = self.run(stub_path, tmp_path)
        assert cfg.read_text() == "mqtt: {host: broker}\n"
        assert "set 'mqtt: enabled: false'" in result.stdout

    def test_firewall_only_opens_frigate(self, stub_path, tmp_path):
        ufw = stub_path / "ufw"
        ufw.write_text('#!/usr/bin/env bash\necho "ufw $*" >> "$STUB_LOG"\n')
        ufw.chmod(0o755)
        self.run(stub_path, tmp_path, body="configure_firewall")
        log = (stub_path / "log").read_text()
        assert "port 8971" in log and "port 5000" not in log
        assert "port 1883" not in log and "port 8123" not in log

    def test_firewall_uses_the_detected_network(self, stub_path, tmp_path):
        ufw = stub_path / "ufw"
        ufw.write_text('#!/usr/bin/env bash\necho "ufw $*" >> "$STUB_LOG"\n')
        ufw.chmod(0o755)
        self.run(
            stub_path,
            tmp_path,
            body="configure_firewall",
            INSTALL_MQTT="true",
            INSTALL_HOMEASSISTANT="true",
        )
        log = (stub_path / "log").read_text()
        for port in ("8971", "1883", "8123"):
            assert f"ufw allow from 10.0.0.0/24 to any port {port} proto tcp" in log
        assert "192.168" not in log

    # ---- LOCAL_SUBNET detection ----

    def detect(self, stub_path, tmp_path, body="detect_local_subnet", **env):
        return run_sourced(
            "deploy-edge-server.sh",
            body,
            stub_path,
            {"EDGE_SERVER_DIR": str(tmp_path / "app"), **env},
        )

    def test_detects_the_ethernet_network_not_docker_or_wifi(self, stub_path, tmp_path):
        result = self.detect(stub_path, tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip().splitlines()[-1] == "10.0.0.0/24 enp3s0 wired"

    def test_other_ethernet_names_and_sizes(self, stub_path, tmp_path):
        link = "172.16.8.0/22 dev eth0 proto kernel scope link src 172.16.8.9"
        result = self.detect(stub_path, tmp_path, STUB_IP_LINK=link, STUB_IP_DEFAULT="")
        assert result.stdout.strip().splitlines()[-1] == "172.16.8.0/22 eth0 wired"

    def test_several_wired_interfaces_prefer_the_default_route(self, stub_path, tmp_path):
        link = (
            "192.168.7.0/24 dev enp1s0 proto kernel scope link src 192.168.7.2\\n"
            "10.0.0.0/24 dev enp3s0 proto kernel scope link src 10.0.0.5"
        )
        result = self.detect(stub_path, tmp_path, STUB_IP_LINK=link)
        assert result.stdout.strip().splitlines()[-1] == "10.0.0.0/24 enp3s0 wired"

    def test_falls_back_to_the_default_route_interface_without_ethernet(self, stub_path, tmp_path):
        link = (
            "172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1\\n"
            "192.168.50.0/24 dev wlp2s0 proto kernel scope link src 192.168.50.7"
        )
        default = "default via 192.168.50.1 dev wlp2s0 proto dhcp src 192.168.50.7"
        result = self.detect(
            stub_path,
            tmp_path,
            'resolve_local_subnet; echo "subnet=$LOCAL_SUBNET"',
            STUB_IP_LINK=link,
            STUB_IP_DEFAULT=default,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "subnet=192.168.50.0/24" in result.stdout
        assert "No ethernet interface found" in result.stdout and "wlp2s0" in result.stdout

    def test_docker_bridges_are_never_the_local_network(self, stub_path, tmp_path):
        link = "172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1"
        default = "default dev docker0 scope link"
        result = self.detect(stub_path, tmp_path, STUB_IP_LINK=link, STUB_IP_DEFAULT=default)
        assert result.returncode == 1

    def test_no_network_found_stops_with_a_hint(self, stub_path, tmp_path):
        result = self.detect(
            stub_path, tmp_path, "resolve_local_subnet; echo not-reached", STUB_IP_LINK="fail"
        )
        assert result.returncode == 1 and "not-reached" not in result.stdout
        assert "Cannot tell the local network" in result.stdout
        assert "LOCAL_SUBNET=10.0.0.0/24" in result.stdout

    def test_an_explicit_subnet_is_not_detected(self, stub_path, tmp_path):
        result = self.detect(
            stub_path,
            tmp_path,
            'resolve_local_subnet; echo "subnet=$LOCAL_SUBNET"',
            LOCAL_SUBNET="172.16.4.0/22",
            STUB_IP_LINK="fail",  # detection would fail: it must not run
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "subnet=172.16.4.0/22" in result.stdout and "set by LOCAL_SUBNET" in result.stdout

    @pytest.mark.parametrize(
        "bad", ["abc", "10.0.0.0", "10.0.0.0/33", "10.0.0.0/24|x", "10.0.0.0/24; id"]
    )
    def test_invalid_subnet_is_rejected(self, stub_path, tmp_path, bad):
        result = self.detect(stub_path, tmp_path, "resolve_local_subnet", LOCAL_SUBNET=bad)
        assert result.returncode == 1 and "is not an IPv4 network" in result.stdout

    def test_saved_settings_keep_asking_for_detection(self, stub_path, tmp_path):
        app = tmp_path / "app"
        body = "resolve_local_subnet; save_settings"
        self.detect(stub_path, tmp_path, body)
        saved = (app / "deploy.env").read_text()
        assert "LOCAL_SUBNET=''" in saved and "10.0.0.0" not in saved  # not pinned to today's LAN
        self.detect(stub_path, tmp_path, body, LOCAL_SUBNET="172.16.4.0/22")
        assert "LOCAL_SUBNET=172.16.4.0/22" in (app / "deploy.env").read_text()
        check = run_bash(f"source {app / 'deploy.env'}; echo \"[$LOCAL_SUBNET]\"")
        assert check.stdout.strip() == "[172.16.4.0/22]"

    def test_auto_redeploy_follows_the_network(self, stub_path, tmp_path):
        """Saved empty value + a new LAN = the new network, with no manual step."""
        app = tmp_path / "app"
        app.mkdir()
        link = "10.20.30.0/24 dev enp3s0 proto kernel scope link src 10.20.30.4"

        def resolved(saved):
            (app / "deploy.env").write_text(saved)
            result = run_bash(
                f'source {REPO / "deploy-edge-server.sh"} --auto\n'  # --auto: reads deploy.env
                'info() { echo "$*"; }; warn() { echo "$*"; }\n'
                'resolve_local_subnet; echo "subnet=$LOCAL_SUBNET"',
                env={
                    "PATH": f"{stub_path}:{os.environ['PATH']}",
                    "EDGE_SERVER_DIR": str(app),
                    "STUB_IP_LINK": link,
                },
            )
            assert result.returncode == 0, result.stdout + result.stderr
            return result.stdout

        assert "subnet=10.20.30.0/24" in resolved("[[ -v LOCAL_SUBNET ]] || LOCAL_SUBNET=''\n")
        # a value that was set on purpose stays
        pinned = resolved("[[ -v LOCAL_SUBNET ]] || LOCAL_SUBNET=172.16.4.0/22\n")
        assert "subnet=172.16.4.0/22" in pinned

    def test_resolve_runs_before_anything_changes(self):
        text = deploy_text()
        body = text[text.index("run_deploy() {") : text.index("main() {")]
        assert body.index("resolve_local_subnet") < body.index("configure_system")

    def test_firewall_subnet_can_be_changed(self, stub_path, tmp_path):
        ufw = stub_path / "ufw"
        ufw.write_text('#!/usr/bin/env bash\necho "ufw $*" >> "$STUB_LOG"\n')
        ufw.chmod(0o755)
        self.run(stub_path, tmp_path, body="configure_firewall", LOCAL_SUBNET="172.16.4.0/22")
        log = (stub_path / "log").read_text()
        assert "ufw allow from 172.16.4.0/22 to any port 8971" in log and "10.0.0.0" not in log

    def test_firewall_with_optional_services(self, stub_path, tmp_path):
        ufw = stub_path / "ufw"
        ufw.write_text('#!/usr/bin/env bash\necho "ufw $*" >> "$STUB_LOG"\n')
        ufw.chmod(0o755)
        self.run(
            stub_path,
            tmp_path,
            body="configure_firewall",
            INSTALL_MQTT="true",
            INSTALL_HOMEASSISTANT="true",
        )
        log = (stub_path / "log").read_text()
        assert "port 1883" in log and "port 8123" in log

    @pytest.mark.parametrize(
        "env,expected",
        [
            ({}, "CONTAINERS=(frigate)"),
            (
                {"INSTALL_MQTT": "true", "INSTALL_HOMEASSISTANT": "true"},
                "CONTAINERS=(frigate mosquitto homeassistant)",
            ),
            ({"INSTALL_TELEGRAM_BOT": "true"}, "CONTAINERS=(frigate telegram-bot)"),
        ],
    )
    def test_health_check_watches_installed_containers(self, stub_path, tmp_path, env, expected):
        (tmp_path / "app").mkdir()
        script = (
            f"export UNIT_DIR={tmp_path}\n"
            'eval "$(declare -f create_systemd_service '
            "| sed 's|/etc/systemd/system|'$UNIT_DIR'|g')\"\n"
            "create_systemd_service\n"
        )
        app, _ = self.run(stub_path, tmp_path, body=script, **env)
        assert expected in (app / "health-check.sh").read_text()

    def test_start_services_removes_orphans_and_restarts_on_change(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        (frigate / "config.yml").write_text("mqtt:\n  enabled: true\n")
        body = "create_app_stack\nsleep() { :; }\nstart_services"
        self.run(stub_path, tmp_path, body=body)
        log = (stub_path / "log").read_text()
        assert "docker compose up -d --remove-orphans" in log
        assert "docker compose restart frigate" in log

    def test_start_services_no_restart_when_unchanged(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        (frigate / "config.yml").write_text("mqtt:\n  enabled: false\n")
        body = "create_app_stack\nsleep() { :; }\nstart_services"
        self.run(stub_path, tmp_path, body=body)
        assert "restart frigate" not in (stub_path / "log").read_text()

    def test_no_mqtt_password_prompt_by_default(self, stub_path, tmp_path):
        # preflight would block on `read` if it still asked for an MQTT password
        body = (
            "curl() { :; }; df() { printf 'h\\n/ 1 2 50G 1%% /\\n'; }\n"
            "fatal() { :; }  # root/OS checks are not under test here\n"
            "BATCH_MODE=false EXTERNAL_DRIVE_UUID=x TAILSCALE_AUTH_KEY=x preflight_checks"
        )
        _, result = self.run(stub_path, tmp_path, body=body)
        assert "MQTT password" not in result.stdout


class TestInternetCheck:
    """The preflight says why the package mirror could not be reached."""

    def run(self, stub_path, body):
        # os_archive_url comes from the OS file chosen at run time; a fixed one stands in here
        body = "os_archive_url() { echo https://mirror.example.test; }\n" + body
        return run_sourced("deploy-edge-server.sh", body, stub_path, {})

    def test_reachable_mirror_passes(self, stub_path):
        result = self.run(stub_path, "curl() { return 0; }; check_internet && echo reachable")
        assert result.returncode == 0, result.stderr
        assert "reachable" in result.stdout

    @pytest.mark.parametrize(
        "code, hint",
        [(6, "DNS"), (7, "default route"), (28, "Timed out"), (60, "timedatectl")],
    )
    def test_failure_names_the_reason(self, stub_path, code, hint):
        body = f"curl() {{ echo 'curl: boom' >&2; return {code}; }}; check_internet"
        result = self.run(stub_path, body)
        assert result.returncode == 1
        assert f"curl exit {code}" in result.stdout
        assert "curl: boom" in result.stdout
        assert hint in result.stdout
        assert "No internet connectivity - cannot proceed" in result.stdout

    def test_missing_curl_is_not_reported_as_no_internet(self, stub_path):
        # command -v finds nothing: PATH holds only an empty directory
        result = self.run(stub_path, "PATH=/nonexistent; check_internet")
        assert result.returncode == 1
        assert "curl is not installed" in result.stdout
        assert "No internet connectivity" not in result.stdout


# --------------------------------------------------------------------------
# Camera discovery wiring
# --------------------------------------------------------------------------


@pytest.fixture
def fake_python(stub_path):
    """python3 stub that records its arguments instead of probing the network."""
    py = stub_path / "python3"
    py.write_text('#!/usr/bin/env bash\necho "python3 $*" >> "$STUB_LOG"\n')
    py.chmod(0o755)
    return stub_path / "log"


class TestDiscoverCamerasInDeploy:
    def run(self, stub_path, tmp_path, **env):
        app = tmp_path / "app"
        (app / "frigate").mkdir(parents=True, exist_ok=True)
        full_env = {"EDGE_SERVER_DIR": str(app), **env}
        result = run_sourced("deploy-edge-server.sh", "discover_cameras", stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        return app, result

    def test_skipped_without_cam_file(self, stub_path, tmp_path, fake_python):
        _, result = self.run(stub_path, tmp_path, CAM_CREDENTIALS_FILE=str(tmp_path / "none"))
        assert "skipping camera discovery" in result.stdout
        assert not fake_python.exists()

    def test_runs_tool_with_private_copy(self, stub_path, tmp_path, fake_python):
        cam = tmp_path / "my.cam"
        cam.write_text("admin:secret\n")
        cam.chmod(0o644)
        app, _ = self.run(stub_path, tmp_path, CAM_CREDENTIALS_FILE=str(cam))
        copy = app / ".cam"
        assert copy.read_text() == "admin:secret\n"
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        call = fake_python.read_text()
        assert "tools/camera_discovery.py" in call
        assert f"--credentials {copy}" in call
        assert f"--config {app}/frigate/config.yml --apply" in call

    def test_tool_failure_is_a_warning(self, stub_path, tmp_path):
        py = stub_path / "python3"
        py.write_text("#!/usr/bin/env bash\nexit 1\n")
        py.chmod(0o755)
        cam = tmp_path / "my.cam"
        cam.write_text("a:b\n")
        _, result = self.run(stub_path, tmp_path, CAM_CREDENTIALS_FILE=str(cam))
        assert "add cameras to" in result.stdout

    def test_every_camera_with_its_own_line_is_asked_directly(
        self, stub_path, tmp_path, fake_python
    ):
        cam = tmp_path / "my.cam"
        cam.write_text("10.0.0.4 admin:one\n")
        self.run(stub_path, tmp_path, CAM_CREDENTIALS_FILE=str(cam))
        assert "--include-credential-hosts" in fake_python.read_text()

    def test_deploy_main_runs_discovery_before_start(self):
        text = deploy_text()
        main_body = text[text.index("run_deploy() {") :]
        assert main_body.index("discover_cameras") < main_body.index("start_services")


class TestDiscoveryResult:
    """What the deploy says about discovery: logged output, a WARN when cameras are missing."""

    CONFIG = "cameras:\n  placeholder_camera:\n    enabled: false\n"

    @pytest.fixture
    def tool(self, stub_path):
        """python3 that plays the discovery tool (printing DISCOVERY_OUT, adding the cameras of
        DISCOVERY_ADD to the config) and runs anything else for real."""
        py = stub_path / "python3"
        py.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$*" == *camera_discovery.py* ]]; then\n'
            '    printf "%s\\n" "${DISCOVERY_OUT:-}"\n'
            '    cfg=""; prev=""\n'
            '    for a in "$@"; do [[ "$prev" == "--config" ]] && cfg="$a"; prev="$a"; done\n'
            "    for ip in ${DISCOVERY_ADD:-}; do\n"
            '        printf "  cam_%s:\\n    enabled: true\\n    ffmpeg:\\n      inputs:\\n'
            '        - path: \\"rtsp://admin:pw@%s:554/s\\"\\n" "${ip##*.}" "$ip" >> "$cfg"\n'
            "    done\n"
            "    exit ${DISCOVERY_RC:-0}\n"
            "fi\n"
            f'exec {sys.executable} "$@"\n'
        )
        py.chmod(0o755)

    def run(self, stub_path, tmp_path, cam_text, **env):
        app = tmp_path / "app"
        (app / "frigate").mkdir(parents=True, exist_ok=True)
        (app / "frigate" / "config.yml").write_text(self.CONFIG)
        cam = tmp_path / "my.cam"
        cam.write_text(cam_text)
        full_env = {
            "EDGE_SERVER_DIR": str(app),
            "CAM_CREDENTIALS_FILE": str(cam),
            "INSTALL_TELEGRAM_BOT": "true",
            **env,
        }
        result = run_sourced("deploy-edge-server.sh", "discover_cameras", stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        return app, result

    CAMS = "10.0.0.4 admin:Pa#ss{1}\n10.0.0.5 admin:other\n"

    def test_cameras_that_were_not_added_are_a_warning(self, stub_path, tmp_path, tool):
        app, result = self.run(
            stub_path, tmp_path, self.CAMS, DISCOVERY_OUT="No cameras found.", DISCOVERY_ADD=""
        )
        assert "camera discovery did not add 10.0.0.4, 10.0.0.5 (2 listed in .cam)" in result.stdout
        note = (app / "bot-status" / "cameras.warning").read_text()
        assert "10.0.0.4, 10.0.0.5" in note

    def test_only_the_missing_ones_are_named(self, stub_path, tmp_path, tool):
        app, result = self.run(stub_path, tmp_path, self.CAMS, DISCOVERY_ADD="10.0.0.4")
        assert "did not add 10.0.0.5 (2 listed in .cam)" in result.stdout
        assert "10.0.0.4," not in result.stdout.split("did not add")[1]

    def test_all_cameras_added_means_no_warning_and_no_note(self, stub_path, tmp_path, tool):
        bot_status = tmp_path / "app" / "bot-status"
        bot_status.mkdir(parents=True)
        (bot_status / "cameras.warning").write_text("old problem\n")
        app, result = self.run(stub_path, tmp_path, self.CAMS, DISCOVERY_ADD="10.0.0.4 10.0.0.5")
        assert "did not add" not in result.stdout
        assert "Cameras in the Frigate config: 2" in result.stdout
        assert not (app / "bot-status" / "cameras.warning").exists()

    def test_logins_without_addresses_and_no_cameras_is_a_warning(self, stub_path, tmp_path, tool):
        _, result = self.run(stub_path, tmp_path, "admin:secret\n")
        assert "no cameras configured and no camera addresses in .cam" in result.stdout

    def test_the_tool_output_is_logged_without_passwords(self, stub_path, tmp_path, tool):
        out = (
            "  10.0.0.4  REOLINK RLC-510A  login: admin\n"
            "password Pa#ss{1} was refused; url rtsp://admin:Pa#ss{1}@10.0.0.4:554/x\n"
            "other rtsp://admin:never-listed@10.0.0.9/x"
        )
        _, result = self.run(stub_path, tmp_path, self.CAMS, DISCOVERY_OUT=out)
        assert "camera discovery:   10.0.0.4  REOLINK RLC-510A  login: admin" in result.stdout
        assert "Pa#ss" not in result.stdout and "never-listed" not in result.stdout
        assert "rtsp://admin:***@10.0.0.9/x" in result.stdout

    def test_a_failing_tool_shows_its_output_and_the_exit_code(self, stub_path, tmp_path, tool):
        _, result = self.run(
            stub_path, tmp_path, self.CAMS, DISCOVERY_OUT="Traceback: boom", DISCOVERY_RC="3"
        )
        assert "camera discovery: Traceback: boom" in result.stdout
        assert "Camera discovery failed (exit 3)" in result.stdout

    def test_the_summary_repeats_the_warning(self, stub_path, tmp_path, tool):
        app = tmp_path / "app"
        (app / "frigate").mkdir(parents=True)
        body = 'DISCOVERY_WARNING="camera discovery did not add 10.0.0.4"\nshow_summary'
        result = run_sourced(
            "deploy-edge-server.sh", body, stub_path, {"EDGE_SERVER_DIR": str(app)}
        )
        assert "WARNING: camera discovery did not add 10.0.0.4" in result.stdout

    @pytest.mark.parametrize("enabled, hint", [("true", False), ("false", True)])
    def test_the_summary_has_no_password_and_a_camera_hint_only_without_cameras(
        self, stub_path, tmp_path, enabled, hint
    ):
        app = tmp_path / "app"
        (app / "frigate").mkdir(parents=True)
        (app / "frigate" / "config.yml").write_text(f"cameras:\n  yard:\n    enabled: {enabled}\n")
        env = {
            "EDGE_SERVER_DIR": str(app),
            "INSTALL_MQTT": "true",
            "MQTT_USER": "ha",
            "MQTT_PASS": "not-on-screen",
        }
        result = run_sourced("deploy-edge-server.sh", "show_summary", stub_path, env)
        assert result.returncode == 0, result.stderr
        assert "not-on-screen" not in result.stdout + result.stderr
        assert f"sudo grep MQTT_PASS= {app}/deploy.env" in result.stdout
        assert ("Add New Camera" in result.stdout) is hint
        assert ".cam " not in result.stdout


class TestStorageMessage:
    def run(self, stub_path, tmp_path, **env):
        full_env = {
            "EDGE_SERVER_DIR": str(tmp_path / "app"),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "EXTERNAL_DRIVE_UUID": "",
            **env,
        }
        result = run_sourced("deploy-edge-server.sh", "configure_storage", stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    def test_a_drive_already_mounted_there_is_not_a_warning(self, stub_path, tmp_path):
        findmnt = stub_path / "findmnt"
        findmnt.write_text('#!/usr/bin/env bash\necho "/dev/sdb1 3.6T 2.9T"\n')
        findmnt.chmod(0o755)
        result = self.run(stub_path, tmp_path)
        assert "/dev/sdb1 is already mounted there (2.9T free of 3.6T)" in result.stdout
        assert "No external drive UUID" not in result.stdout
        assert (tmp_path / "storage" / "frigate" / "recordings").is_dir()

    def test_nothing_mounted_still_warns(self, stub_path, tmp_path):
        findmnt = stub_path / "findmnt"
        findmnt.write_text("#!/usr/bin/env bash\nexit 1\n")
        findmnt.chmod(0o755)
        result = self.run(stub_path, tmp_path)
        assert "No external drive UUID specified and nothing is mounted at" in result.stdout
        assert "will use the system disk" in result.stdout


class TestDiscoverCamerasWrapper:
    WRAPPER = REPO / "discover-cameras.sh"

    @pytest.mark.skipif(os.geteuid() == 0, reason="checks the non-root refusal")
    def test_requires_root(self):
        result = run_bash(str(self.WRAPPER))
        assert result.returncode == 1 and "sudo" in result.stderr

    @pytest.mark.skipif(os.geteuid() != 0, reason="wrapper only runs as root")
    def test_restarts_frigate_only_when_config_changes(self, stub_path, tmp_path):
        app = tmp_path / "app"
        (app / "frigate").mkdir(parents=True)
        cfg = app / "frigate" / "config.yml"
        cfg.write_text("cameras:\n")
        cam = tmp_path / "x.cam"
        cam.write_text("a:b\n")
        py = stub_path / "python3"
        env = {
            "PATH": f"{stub_path}:{os.environ['PATH']}",
            "STUB_LOG": str(stub_path / "log"),
            "EDGE_SERVER_DIR": str(app),
            "CAM_CREDENTIALS_FILE": str(cam),
        }
        # 1) tool changes nothing -> no restart
        py.write_text('#!/usr/bin/env bash\necho "python3 $*" >> "$STUB_LOG"\n')
        py.chmod(0o755)
        result = run_bash(f"{self.WRAPPER} --dry-run --host 10.0.0.5", env=env)
        assert result.returncode == 0, result.stderr
        log = (stub_path / "log").read_text()
        assert "--apply" not in log and "--host 10.0.0.5" in log
        assert "restart frigate" not in log
        # 2) tool adds a camera -> Frigate restarted
        py.write_text(f'#!/usr/bin/env bash\necho "  new: {{}}" >> {cfg}\n')
        result = run_bash(str(self.WRAPPER), env=env)
        assert result.returncode == 0, result.stderr
        assert "docker compose restart frigate" in (stub_path / "log").read_text()

    @pytest.mark.skipif(os.geteuid() != 0, reason="wrapper only runs as root")
    def test_missing_cam_file(self, tmp_path):
        env = {"EDGE_SERVER_DIR": str(tmp_path), "CAM_CREDENTIALS_FILE": str(tmp_path / "nope")}
        result = run_bash(f"cd {tmp_path} && {self.WRAPPER}", env=env)
        if (REPO / ".cam").exists():
            pytest.skip("a real .cam exists in the repo checkout")
        assert result.returncode == 1 and "No .cam file" in result.stderr


# --------------------------------------------------------------------------
# Current Frigate rejects `motion: mask: []` (masks are now a dictionary)
# --------------------------------------------------------------------------


def _has_empty_mask(node):
    if isinstance(node, dict):
        if node.get("mask") == []:
            return True
        return any(_has_empty_mask(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_empty_mask(v) for v in node)
    return False


class TestFrigateMaskFormat:
    @pytest.mark.parametrize(
        "script,func,env",
        [
            ("deploy-edge-server.sh", "create_app_stack", {}),
        ],
    )
    def test_generated_config_has_no_empty_mask(self, stub_path, tmp_path, script, func, env):
        full_env = {"EDGE_SERVER_DIR": str(tmp_path / "app"), **env}
        result = run_sourced(script, func, stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        cfg = yaml.safe_load((tmp_path / "app" / "frigate" / "config.yml").read_text())
        assert not _has_empty_mask(cfg)

    @pytest.mark.parametrize(
        "script,func,env",
        [
            ("deploy-edge-server.sh", "create_app_stack", {}),
        ],
    )
    def test_no_null_sections(self, stub_path, tmp_path, script, func, env):
        # e.g. `ffmpeg:` with only a comment under it (no GPU) is null and
        # crashes Frigate's config loader
        full_env = {"EDGE_SERVER_DIR": str(tmp_path / "app"), **env}
        result = run_sourced(script, func, stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        cfg = yaml.safe_load((tmp_path / "app" / "frigate" / "config.yml").read_text())
        nulls = [k for k, v in cfg.items() if v is None]
        assert nulls == []
        # decoding is set explicitly: [] is software, so Frigate does not pick VA-API itself
        assert cfg["ffmpeg"] == {"hwaccel_args": []}

    def test_kept_config_repaired_with_backup(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        cfg = frigate / "config.yml"
        old = (
            "mqtt:\n  enabled: false\n"
            "cameras:\n"
            "  front:\n    enabled: true\n    motion:\n      mask: []\n"
            "  back:\n    enabled: true\n    motion:\n      mask:\n"
            "        m1:\n          coordinates: '0,0,1,0,1,1'\n"
        )
        cfg.write_text(old)
        result = run_sourced(
            "deploy-edge-server.sh",
            "create_app_stack",
            stub_path,
            {"EDGE_SERVER_DIR": str(tmp_path / "app")},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        data = yaml.safe_load(cfg.read_text())
        assert "motion" not in data["cameras"]["front"]
        assert data["cameras"]["back"]["motion"]["mask"]["m1"]  # real masks kept
        assert any(b.read_text() == old for b in frigate.glob("config.yml.bak.*"))
        assert "no longer accepts" in result.stdout

    def test_valid_config_not_touched(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        cfg = frigate / "config.yml"
        cfg.write_text("mqtt:\n  enabled: false\ncameras:\n  a:\n    enabled: true\n")
        run_sourced(
            "deploy-edge-server.sh",
            "create_app_stack",
            stub_path,
            {"EDGE_SERVER_DIR": str(tmp_path / "app"), "FRIGATE_CONFIG_MERGE": "false"},
        )
        assert cfg.read_text() == "mqtt:\n  enabled: false\ncameras:\n  a:\n    enabled: true\n"
        assert not list(frigate.glob("config.yml.bak.*"))


# --------------------------------------------------------------------------
# Frigate must be able to write its config dir (UI "Save", database)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script,func,env",
    [
        ("deploy-edge-server.sh", "create_app_stack", {}),
    ],
)
def test_frigate_config_dir_mounted_writable(stub_path, tmp_path, script, func, env):
    full_env = {"EDGE_SERVER_DIR": str(tmp_path / "app"), **env}
    result = run_sourced(script, func, stub_path, full_env)
    assert result.returncode == 0, result.stdout + result.stderr
    compose = yaml.safe_load((tmp_path / "app" / "docker-compose.yml").read_text())
    volumes = compose["services"]["frigate"]["volumes"]
    config_mounts = [v for v in volumes if isinstance(v, str) and ":/config" in v]
    assert config_mounts == ["./frigate:/config"]


# --------------------------------------------------------------------------
# Hardware acceleration is opt-in
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script,func,env",
    [
        ("deploy-edge-server.sh", "create_app_stack", {}),
    ],
)
def test_hwaccel_enabled_only_on_request(stub_path, tmp_path, script, func, env):
    """With a GPU present, ENABLE_HWACCEL=true maps it and turns on VA-API."""
    fake_gpu = tmp_path / "renderD128"
    fake_gpu.touch()
    full_env = {
        "EDGE_SERVER_DIR": str(tmp_path / "app"),
        "ENABLE_HWACCEL": "true",
        "DRI_DEVICE": str(fake_gpu),
        **env,
    }
    result = run_sourced(script, func, stub_path, full_env)
    assert result.returncode == 0, result.stdout + result.stderr
    compose = yaml.safe_load((tmp_path / "app" / "docker-compose.yml").read_text())
    assert compose["services"]["frigate"]["devices"]
    cfg = yaml.safe_load((tmp_path / "app" / "frigate" / "config.yml").read_text())
    assert cfg["ffmpeg"]["hwaccel_args"] == "preset-vaapi"


# --------------------------------------------------------------------------
# What Frigate does: decoding, detector, objects, retention (lib/frigate.sh)
# --------------------------------------------------------------------------

OPENVINO_MODEL_BLOCK = {
    "path": "/openvino-model/ssdlite_mobilenet_v2.xml",
    "width": 300,
    "height": 300,
    "input_tensor": "nhwc",
    "input_pixel_format": "bgr",
    "labelmap_path": "/openvino-model/coco_91cl_bkgr.txt",
}


class TestFrigateChoices:
    """Detector and decoding follow the hardware unless told otherwise (auto)."""

    @pytest.fixture(autouse=True)
    def machine(self, stub_path):
        uname = stub_path / "uname"
        uname.write_text('#!/usr/bin/env bash\necho "${FAKE_ARCH:-x86_64}"\n')
        uname.chmod(0o755)

    def stack(self, stub_path, tmp_path, **env):
        full_env = {
            "EDGE_SERVER_DIR": str(tmp_path / "app"),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "DRI_DEVICE": str(tmp_path / "no-gpu"),
            **env,
        }
        result = run_sourced("deploy-edge-server.sh", "create_app_stack", stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        cfg = yaml.safe_load((tmp_path / "app" / "frigate" / "config.yml").read_text())
        compose = yaml.safe_load((tmp_path / "app" / "docker-compose.yml").read_text())
        return cfg, compose, result

    @pytest.fixture
    def gpu(self, tmp_path):
        device = tmp_path / "renderD128"
        device.touch()
        return str(device)

    @pytest.fixture
    def intel(self, tmp_path, gpu):
        vendor = tmp_path / "vendor"
        vendor.write_text("0x8086\n")
        return {"DRI_DEVICE": gpu, "DRI_VENDOR_FILE": str(vendor)}

    def test_intel_gpu_gets_openvino_gpu_and_vaapi(self, stub_path, tmp_path, intel):
        cfg, compose, result = self.stack(stub_path, tmp_path, **intel)
        assert cfg["detectors"] == {"ov": {"type": "openvino", "device": "GPU"}}
        assert cfg["model"] == OPENVINO_MODEL_BLOCK
        assert cfg["ffmpeg"]["hwaccel_args"] == "preset-vaapi"
        assert cfg["detect"] == {"enabled": True}
        assert len(compose["services"]["frigate"]["devices"]) == 1
        assert "Hardware decoding: on (auto" in result.stdout
        assert "Object detector: openvino-gpu (auto" in result.stdout

    def test_no_gpu_on_x86_gets_openvino_on_the_cpu(self, stub_path, tmp_path):
        cfg, compose, result = self.stack(stub_path, tmp_path)
        assert cfg["detectors"] == {"ov": {"type": "openvino", "device": "CPU"}}
        assert cfg["model"] == OPENVINO_MODEL_BLOCK
        assert cfg["ffmpeg"] == {"hwaccel_args": []}
        assert "devices" not in compose["services"]["frigate"]
        assert "Hardware decoding: off (auto" in result.stdout

    def test_no_gpu_on_another_architecture_gets_the_cpu_detector(self, stub_path, tmp_path):
        cfg, _, _ = self.stack(stub_path, tmp_path, FAKE_ARCH="aarch64")
        assert cfg["detectors"] == {"cpu1": {"type": "cpu", "num_threads": 2}}
        assert "model" not in cfg

    def test_cpu_can_be_asked_for_on_an_intel_machine(self, stub_path, tmp_path, intel):
        cfg, compose, _ = self.stack(stub_path, tmp_path, FRIGATE_DETECTOR="cpu", **intel)
        assert list(cfg["detectors"]) == ["cpu1"] and "model" not in cfg
        assert len(compose["services"]["frigate"]["devices"]) == 1  # still there for decoding

    def test_legacy_openvino_means_the_gpu(self, stub_path, tmp_path, gpu):
        cfg, compose, _ = self.stack(
            stub_path, tmp_path, FRIGATE_DETECTOR="openvino", DRI_DEVICE=gpu
        )
        assert cfg["detectors"]["ov"]["device"] == "GPU"
        assert compose["services"]["frigate"]["devices"]

    def test_decoding_can_be_switched_off(self, stub_path, tmp_path, intel):
        cfg, compose, _ = self.stack(stub_path, tmp_path, ENABLE_HWACCEL="false", **intel)
        assert cfg["ffmpeg"] == {"hwaccel_args": []}
        assert compose["services"]["frigate"]["devices"]  # the detector still needs the GPU

    def test_failing_vainfo_turns_auto_decoding_off(self, stub_path, tmp_path, intel):
        vainfo = stub_path / "vainfo"
        vainfo.write_text("#!/usr/bin/env bash\nexit 1\n")
        vainfo.chmod(0o755)
        cfg, _, result = self.stack(stub_path, tmp_path, **intel)
        assert cfg["ffmpeg"] == {"hwaccel_args": []}
        assert "Hardware decoding: off (auto" in result.stdout

    def test_working_vainfo_turns_auto_decoding_on_for_any_gpu(self, stub_path, tmp_path, gpu):
        vainfo = stub_path / "vainfo"
        vainfo.write_text("#!/usr/bin/env bash\nexit 0\n")
        vainfo.chmod(0o755)
        cfg, _, _ = self.stack(stub_path, tmp_path, DRI_DEVICE=gpu)
        assert cfg["ffmpeg"]["hwaccel_args"] == "preset-vaapi"

    def test_a_gpu_that_is_not_intel_stays_off_in_auto(self, stub_path, tmp_path, gpu):
        vendor = tmp_path / "vendor"
        vendor.write_text("0x1002\n")
        cfg, _, _ = self.stack(stub_path, tmp_path, DRI_DEVICE=gpu, DRI_VENDOR_FILE=str(vendor))
        assert cfg["ffmpeg"] == {"hwaccel_args": []}
        assert cfg["detectors"]["ov"]["device"] == "CPU"

    def test_forced_decoding_without_a_gpu_warns(self, stub_path, tmp_path):
        cfg, compose, result = self.stack(stub_path, tmp_path, ENABLE_HWACCEL="true")
        assert cfg["ffmpeg"] == {"hwaccel_args": []}
        assert "ENABLE_HWACCEL=true but no /dev/dri/renderD128" in result.stdout
        assert "devices" not in compose["services"]["frigate"]

    def test_the_gpu_detector_without_a_gpu_falls_back_to_cpu_with_a_warning(
        self, stub_path, tmp_path
    ):
        cfg, compose, result = self.stack(stub_path, tmp_path, FRIGATE_DETECTOR="openvino-gpu")
        assert list(cfg["detectors"]) == ["cpu1"] and "model" not in cfg
        assert "devices" not in compose["services"]["frigate"]
        assert "FRIGATE_DETECTOR=openvino-gpu but no /dev/dri/renderD128" in result.stdout

    def test_unknown_detector_uses_auto_with_a_warning(self, stub_path, tmp_path, intel):
        cfg, _, result = self.stack(stub_path, tmp_path, FRIGATE_DETECTOR="tpu", **intel)
        assert cfg["detectors"]["ov"]["device"] == "GPU"
        assert (
            "FRIGATE_DETECTOR=tpu is not auto, cpu, openvino-gpu or openvino-cpu" in result.stdout
        )

    def test_the_old_comment_that_said_off_is_gone(self, stub_path, tmp_path):
        self.stack(stub_path, tmp_path)
        text = (tmp_path / "app" / "frigate" / "config.yml").read_text()
        assert "hardware acceleration (preset-vaapi) off" not in text

    def test_overwrite_regenerates_with_the_choices(self, stub_path, tmp_path, intel):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        (frigate / "config.yml").write_text(CUSTOM_FRIGATE)
        self.stack(stub_path, tmp_path, FRIGATE_CONFIG_OVERWRITE="true", **intel)
        cfg = yaml.safe_load((frigate / "config.yml").read_text())
        assert cfg["detectors"]["ov"]["type"] == "openvino"
        assert len(list(frigate.glob("config.yml.bak.*"))) == 1

    @pytest.mark.parametrize(
        "name",
        [
            "ENABLE_HWACCEL",
            "FRIGATE_DETECTOR",
            "FRIGATE_OBJECTS",
            "FRIGATE_RECORD_MODE",
            "FRIGATE_RECORD_DAYS",
            "FRIGATE_ALERT_DAYS",
            "FRIGATE_CONFIG_MERGE",
        ],
    )
    def test_the_setting_is_saved_for_auto(self, name):
        result = run_bash(
            f"source {REPO}/lib/settings.sh; "
            f'printf "%s\\n" "${{SAVED_SETTINGS[@]}}" | grep -x {name}'
        )
        assert result.returncode == 0, result.stdout + result.stderr


class TestFrigateObjectsAndRetention:
    def stack(self, stub_path, tmp_path, **env):
        full_env = {
            "EDGE_SERVER_DIR": str(tmp_path / "app"),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "DRI_DEVICE": str(tmp_path / "no-gpu"),
            "FRIGATE_DETECTOR": "cpu",
            **env,
        }
        result = run_sourced("deploy-edge-server.sh", "create_app_stack", stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        cfg = yaml.safe_load((tmp_path / "app" / "frigate" / "config.yml").read_text())
        return cfg, result

    def test_defaults_track_people_and_keep_motion_for_two_weeks(self, stub_path, tmp_path):
        cfg, _ = self.stack(stub_path, tmp_path)
        assert cfg["objects"]["track"] == ["person"]
        assert cfg["record"] == {
            "enabled": True,
            "continuous": {"days": 0},
            "motion": {"days": 14},
            "alerts": {"retain": {"days": 10}},
            "detections": {"retain": {"days": 10}},
        }

    def test_the_common_preset(self, stub_path, tmp_path):
        cfg, _ = self.stack(stub_path, tmp_path, FRIGATE_OBJECTS="common")
        assert cfg["objects"]["track"] == [
            "person", "car", "motorcycle", "bicycle", "bus", "dog",
            "cat", "horse", "cow", "sheep", "bird", "bear",
        ]  # fmt: skip

    def test_a_custom_list(self, stub_path, tmp_path):
        cfg, _ = self.stack(stub_path, tmp_path, FRIGATE_OBJECTS="person, Dog,truck")
        assert cfg["objects"]["track"] == ["person", "dog", "truck"]

    def test_a_custom_list_cannot_inject_yaml(self, stub_path, tmp_path):
        cfg, result = self.stack(stub_path, tmp_path, FRIGATE_OBJECTS="person,x\ncameras: {}")
        assert cfg["objects"]["track"] == ["person", "x"]  # the injected line is not a label
        assert "object 'cameras: {}' is not a label name" in result.stdout
        assert list(cfg["cameras"]) == ["placeholder_camera"]

    def test_everything_without_the_label_map_falls_back_with_a_warning(self, stub_path, tmp_path):
        # the docker stub cannot print the model's label map
        cfg, result = self.stack(stub_path, tmp_path, FRIGATE_OBJECTS="all")
        assert "bus" in cfg["objects"]["track"] and len(cfg["objects"]["track"]) == 12
        assert "FRIGATE_OBJECTS=all needs the model's label map" in result.stdout

    def test_everything_uses_the_label_map_and_leaves_the_placeholders_out(
        self, stub_path, tmp_path
    ):
        docker = stub_path / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            'echo "docker $*" >> "$STUB_LOG"\n'
            '[[ "$*" == *" cat "* ]] && printf "0 background\\n1 person\\n2 bicycle\\n'
            '5 airplan\\n12 street sign\\n26 hat\\n" \n'
            "exit 0\n"
        )
        docker.chmod(0o755)
        cfg, _ = self.stack(stub_path, tmp_path, FRIGATE_OBJECTS="all")
        assert cfg["objects"]["track"] == ["person", "bicycle", "airplan"]  # spelled as the file

    def test_a_label_the_model_does_not_know_is_left_out(self, stub_path, tmp_path):
        docker = stub_path / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            '[[ "$*" == *" cat "* ]] && printf "1 person\\n5 airplan\\n"\n'
            "exit 0\n"
        )
        docker.chmod(0o755)
        cfg, result = self.stack(stub_path, tmp_path, FRIGATE_OBJECTS="person,airplane")
        assert cfg["objects"]["track"] == ["person"]
        assert (
            "object 'airplane' is not in the model's label map (the model calls it 'airplan')"
            in result.stdout
        )

    def test_twenty_four_seven(self, stub_path, tmp_path):
        cfg, _ = self.stack(
            stub_path,
            tmp_path,
            FRIGATE_RECORD_MODE="continuous",
            FRIGATE_RECORD_DAYS="3",
            FRIGATE_ALERT_DAYS="30",
        )
        assert cfg["record"]["continuous"] == {"days": 3}
        assert cfg["record"]["motion"] == {"days": 3}
        assert cfg["record"]["alerts"] == {"retain": {"days": 30}}

    def test_bad_numbers_use_the_defaults(self, stub_path, tmp_path):
        cfg, result = self.stack(stub_path, tmp_path, FRIGATE_RECORD_DAYS="soon")
        assert cfg["record"]["motion"] == {"days": 14}
        assert "FRIGATE_RECORD_DAYS=soon is not a number of days" in result.stdout

    def test_a_redeploy_applies_changes_and_keeps_cameras_and_comments(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        seeded = (
            "mqtt:\n  enabled: false\n\ndetectors:\n  cpu1:\n    type: cpu\n\n"
            "record:\n  enabled: true\n\ncameras:\n"
            "  reolink_20:  # REOLINK RLC-510A (added by camera discovery)\n"
            "    enabled: true\n    ffmpeg:\n      inputs:\n"
            '        - path: "rtsp://admin:p#ss {{{{x}}}}@10.0.0.4:554/s"\n'
            "          roles: [detect, record]\n"
        )
        (frigate / "config.yml").write_text(seeded)
        _, result = self.stack(
            stub_path,
            tmp_path,
            FRIGATE_DETECTOR="openvino-cpu",
            FRIGATE_OBJECTS="common",
            FRIGATE_RECORD_MODE="continuous",
            FRIGATE_RECORD_DAYS="2",
        )
        text = (frigate / "config.yml").read_text()
        assert text.endswith(seeded[seeded.index("cameras:") :])  # byte for byte
        data = yaml.safe_load(text)
        assert data["detectors"] == {"ov": {"type": "openvino", "device": "CPU"}}
        assert data["objects"]["track"][:3] == ["person", "car", "motorcycle"]
        assert data["record"]["continuous"] == {"days": 2}
        assert data["detect"] == {"enabled": True}
        assert len(list(frigate.glob("config.yml.bak.*"))) == 1
        assert "Updated Frigate settings" in result.stdout

    def test_a_second_redeploy_changes_nothing(self, stub_path, tmp_path):
        self.stack(stub_path, tmp_path)
        cfg = tmp_path / "app" / "frigate" / "config.yml"
        # a kept config: run again over the file the first run wrote
        first = cfg.read_text()
        self.stack(stub_path, tmp_path)
        assert cfg.read_text() == first
        assert not list(cfg.parent.glob("config.yml.bak.*"))

    def test_merge_off_leaves_the_file_alone(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        (frigate / "config.yml").write_text(CUSTOM_FRIGATE)
        _, result = self.stack(stub_path, tmp_path, FRIGATE_CONFIG_MERGE="false")
        assert (frigate / "config.yml").read_text() == CUSTOM_FRIGATE
        assert "FRIGATE_CONFIG_MERGE=false" in result.stdout

    def test_a_config_frigate_rejects_is_not_applied(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        (frigate / "config.yml").write_text(CUSTOM_FRIGATE)
        docker = stub_path / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            'echo "docker $*" >> "$STUB_LOG"\n'
            'if [[ "$*" == *--validate-config* ]]; then\n'
            '    f=$(echo "$*" | sed -n "s/.*-v \\([^:]*\\):.*/\\1/p")\n'
            '    ! grep -q "openvino" "$f"\n'
            "    exit\n"
            "fi\n"
            "exit 0\n"
        )
        docker.chmod(0o755)
        _, result = self.stack(stub_path, tmp_path, FRIGATE_DETECTOR="openvino-cpu")
        assert (frigate / "config.yml").read_text() == CUSTOM_FRIGATE
        assert (frigate / "config.yml.new").exists()
        assert "Frigate rejects the updated settings" in result.stdout

    def test_changed_settings_restart_frigate(self, stub_path, tmp_path):
        frigate = tmp_path / "app" / "frigate"
        frigate.mkdir(parents=True)
        (frigate / "config.yml").write_text(CUSTOM_FRIGATE)
        body = "create_app_stack\nsleep() { :; }\nstart_services"
        env = {
            "EDGE_SERVER_DIR": str(tmp_path / "app"),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "DRI_DEVICE": str(tmp_path / "no-gpu"),
        }
        result = run_sourced("deploy-edge-server.sh", body, stub_path, env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "docker compose restart frigate" in (stub_path / "log").read_text()


# --------------------------------------------------------------------------
# Telegram bot
# --------------------------------------------------------------------------

BOT_TOKEN = "123456789:AAH" + "x" * 30


class TestTelegramBotInDeploy:
    def run(self, stub_path, tmp_path, body="prepare_telegram_bot", telegram=None, **env):
        """Run with a .telegram file at tmp_path/.telegram (content from ``telegram``)."""
        app = tmp_path / "app"
        app.mkdir(exist_ok=True)
        full_env = {
            "EDGE_SERVER_DIR": str(app),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "TELEGRAM_CREDENTIALS_FILE": str(tmp_path / ".telegram"),
            **env,
        }
        if telegram is not None:
            (tmp_path / ".telegram").write_text(telegram)
            (tmp_path / ".telegram").chmod(0o644)
        result = run_sourced("deploy-edge-server.sh", body, stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        return app, result

    GOOD = f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_ALLOWED_IDS=1001,2002\n"

    @staticmethod
    def compose(app):
        return yaml.safe_load((app / "docker-compose.yml").read_text())

    @pytest.fixture(autouse=True)
    def _no_real_dotfile(self):
        if (REPO / ".telegram").exists():
            pytest.skip("a real .telegram exists in the repo checkout")

    def test_skipped_without_file(self, stub_path, tmp_path):
        app, result = self.run(
            stub_path, tmp_path, body="prepare_telegram_bot; echo V=$INSTALL_TELEGRAM_BOT"
        )
        assert "skipping the Telegram bot" in result.stdout and "V=false" in result.stdout
        assert not (app / "telegram-bot").exists()

    def test_installs_files_privately_and_builds_image(self, stub_path, tmp_path):
        body = "prepare_telegram_bot; echo V=$INSTALL_TELEGRAM_BOT"
        app, result = self.run(stub_path, tmp_path, body=body, telegram=self.GOOD)
        assert "V=true" in result.stdout
        assert (app / "telegram-bot/bot.py").read_text() == (
            REPO / "telegram-bot/bot.py"
        ).read_text()
        assert (app / "telegram-bot/Dockerfile").is_file()
        script = app / "telegram-bot/collect-diagnostics.sh"
        assert os.access(script, os.X_OK)
        token_file = app / ".telegram"
        assert token_file.read_text() == self.GOOD
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert (
            f"docker build -q -t edge-telegram-bot:local {app}/telegram-bot"
            in (stub_path / "log").read_text()
        )

    def test_every_bot_module_is_installed(self, stub_path, tmp_path):
        """The bot imports its sibling modules from /app; one missing from the install list
        switches a feature off on the real node (assistant.py was, until the lab found it)."""
        app, _ = self.run(stub_path, tmp_path, body="prepare_telegram_bot", telegram=self.GOOD)
        for module in (REPO / "telegram-bot").glob("*.py"):
            if module.name in ("service-request.py", "smart-report.py"):
                continue  # host-side helpers, installed by their own functions
            assert (app / "telegram-bot" / module.name).is_file(), module.name

    def test_compose_service_is_hardened_and_has_no_token(self, stub_path, tmp_path):
        body = "prepare_telegram_bot; create_app_stack"
        app, _ = self.run(stub_path, tmp_path, body=body, telegram=self.GOOD)
        compose = self.compose(app)
        bot = compose["services"]["telegram-bot"]
        assert set(compose["services"]) == {"frigate", "telegram-bot"}
        assert bot["image"] == "edge-telegram-bot:local" and bot["pull_policy"] == "never"
        assert bot["read_only"] is True and bot["pid"] == "host" and bot["init"] is True
        assert bot["cap_drop"] == ["ALL"] and "no-new-privileges:true" in bot["security_opt"]
        # deploy-time defaults first, so anything in the secrets file wins over them
        assert bot["env_file"] == ["./bot-defaults.env", "./.telegram"]
        assert "ports" not in bot and "privileged" not in bot and "devices" not in bot
        assert f"STORAGE_LABEL={tmp_path / 'storage'}" in bot["environment"]  # shown in /status
        # host paths are mounted read-only
        assert all(v.endswith(":ro") for v in bot["volumes"])
        assert any(v.startswith(f"{tmp_path / 'storage'}/frigate:") for v in bot["volumes"])
        assert BOT_TOKEN not in (app / "docker-compose.yml").read_text()

    def test_no_bot_in_compose_by_default(self, stub_path, tmp_path):
        app, _ = self.run(stub_path, tmp_path, body="create_app_stack")
        assert set(self.compose(app)["services"]) == {"frigate"}

    def test_disabled_by_flag(self, stub_path, tmp_path):
        app, result = self.run(
            stub_path, tmp_path, telegram=self.GOOD, INSTALL_TELEGRAM_BOT="false"
        )
        assert "disabled" in result.stdout
        assert not (app / "telegram-bot").exists()

    @pytest.mark.parametrize(
        "content,message",
        [
            ("TELEGRAM_BOT_TOKEN=nope\nTELEGRAM_ALLOWED_IDS=1\n", "not a bot token"),
            ("TELEGRAM_ALLOWED_IDS=1\n", "not a bot token"),
            (f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_ALLOWED_IDS=12,@bob\n", "numeric user ids"),
        ],
    )
    def test_invalid_file_skips_bot_but_not_deploy(self, stub_path, tmp_path, content, message):
        app, result = self.run(
            stub_path,
            tmp_path,
            body="prepare_telegram_bot; echo V=$INSTALL_TELEGRAM_BOT",
            telegram=content,
        )
        assert message in result.stdout and "V=false" in result.stdout
        assert not (app / "telegram-bot").exists()
        log = stub_path / "log"
        assert not log.exists() or "docker build" not in log.read_text()

    def test_empty_ids_warns_but_installs(self, stub_path, tmp_path):
        content = f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_ALLOWED_IDS=\n"
        _, result = self.run(
            stub_path,
            tmp_path,
            body="prepare_telegram_bot; echo V=$INSTALL_TELEGRAM_BOT",
            telegram=content,
        )
        assert "Send /id" in result.stdout and "V=true" in result.stdout

    def test_crlf_file_is_accepted(self, stub_path, tmp_path):
        content = f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\r\nTELEGRAM_ALLOWED_IDS=1001\r\n"
        _, result = self.run(
            stub_path,
            tmp_path,
            body="prepare_telegram_bot; echo V=$INSTALL_TELEGRAM_BOT",
            telegram=content,
        )
        assert "V=true" in result.stdout

    def failing_build(self, stub_path, image_exists):
        docker = stub_path / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            'echo "docker $*" >> "$STUB_LOG"\n'
            '[[ "$1" == build ]] && exit 1\n'
            f'[[ "$1 $2" == "image inspect" ]] && exit {0 if image_exists else 1}\n'
            "exit 0\n"
        )
        docker.chmod(0o755)

    def test_build_failure_skips_bot(self, stub_path, tmp_path):
        self.failing_build(stub_path, image_exists=False)
        _, result = self.run(
            stub_path,
            tmp_path,
            body="prepare_telegram_bot; echo V=$INSTALL_TELEGRAM_BOT",
            telegram=self.GOOD,
        )
        assert "Could not build" in result.stdout and "V=false" in result.stdout

    def test_build_failure_keeps_existing_image(self, stub_path, tmp_path):
        self.failing_build(stub_path, image_exists=True)
        _, result = self.run(
            stub_path,
            tmp_path,
            body="prepare_telegram_bot; echo V=$INSTALL_TELEGRAM_BOT",
            telegram=self.GOOD,
        )
        assert "keeping the existing one" in result.stdout and "V=true" in result.stdout

    def test_change_detection_on_redeploy(self, stub_path, tmp_path):
        body = "prepare_telegram_bot; echo C1=$TELEGRAM_CHANGED; prepare_telegram_bot; echo C2=$TELEGRAM_CHANGED"
        _, result = self.run(stub_path, tmp_path, body=body, telegram=self.GOOD)
        assert "C1=true" in result.stdout and "C2=false" in result.stdout

    # ---- /reboot (TOTP) ----

    SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    WITH_SECRET = GOOD + f"REBOOT_TOTP_SECRET={SECRET}\n"
    REBOOT_BODY = "prepare_telegram_bot; echo R=$TELEGRAM_REBOOT_ENABLED"

    def test_reboot_off_without_secret(self, stub_path, tmp_path):
        app, result = self.run(stub_path, tmp_path, body=self.REBOOT_BODY, telegram=self.GOOD)
        assert "R=false" in result.stdout
        assert not (app / "bot-requests").exists()

    def test_reboot_on_with_secret_makes_private_drop_box(self, stub_path, tmp_path):
        app, result = self.run(
            stub_path, tmp_path, body=self.REBOOT_BODY, telegram=self.WITH_SECRET
        )
        assert "R=true" in result.stdout
        assert stat.S_IMODE((app / "bot-requests").stat().st_mode) == 0o700

    @pytest.mark.parametrize(
        "value",
        [
            "gezd gnbv-gy3t qojq gezd gnbv gy3t qojq",
            "gezdgnbvgy3tqojqgezdgnbvgy3tqojq====",
        ],
    )
    def test_reboot_secret_is_normalized(self, stub_path, tmp_path, value):
        _, result = self.run(
            stub_path,
            tmp_path,
            body=self.REBOOT_BODY,
            telegram=self.GOOD + f"REBOOT_TOTP_SECRET={value}\n",
        )
        assert "R=true" in result.stdout

    @pytest.mark.parametrize("value", ["short", "GEZDGNBVGY3TQOJ1GEZDGNBV", "ABC!ABC!ABC!ABC!ABC!"])
    def test_bad_secret_skips_the_bot(self, stub_path, tmp_path, value):
        app, result = self.run(
            stub_path,
            tmp_path,
            body="prepare_telegram_bot; echo V=$INSTALL_TELEGRAM_BOT R=$TELEGRAM_REBOOT_ENABLED",
            telegram=self.GOOD + f"REBOOT_TOTP_SECRET={value}\n",
        )
        assert "REBOOT_TOTP_SECRET must be base32" in result.stdout
        assert "V=false R=false" in result.stdout
        assert not (app / "telegram-bot").exists()

    def test_compose_gets_the_requests_mount_only_when_enabled(self, stub_path, tmp_path):
        body = "prepare_telegram_bot; create_app_stack"
        app, _ = self.run(stub_path, tmp_path, body=body, telegram=self.WITH_SECRET)
        bot = self.compose(app)["services"]["telegram-bot"]
        assert "./bot-requests:/requests" in bot["volumes"]
        assert "REQUESTS_DIR=/requests" in bot["environment"]
        rw = [v for v in bot["volumes"] if not v.endswith(":ro")]
        # the drop box, and the gateway's journal and audit log (Autonomy M5)
        assert rw == ["./bot-requests:/requests", "./bot-state:/state"]
        assert stat.S_IMODE((app / "bot-state").stat().st_mode) == 0o700
        assert bot["read_only"] is True and bot["cap_drop"] == ["ALL"]
        assert self.SECRET not in (app / "docker-compose.yml").read_text()

        other = tmp_path / "plain"
        other.mkdir()
        app2, _ = self.run(stub_path, other, body=body, telegram=self.GOOD)
        bot2 = self.compose(app2)["services"]["telegram-bot"]
        assert all(v.endswith(":ro") for v in bot2["volumes"])
        assert not any("REQUESTS_DIR" in e for e in bot2["environment"])

    def test_reboot_unit_files_and_systemctl_calls(self, stub_path, tmp_path):
        units = tmp_path / "units"
        body = "prepare_telegram_bot; install_reboot_unit"
        app, _ = self.run(
            stub_path, tmp_path, body=body, telegram=self.WITH_SECRET, SYSTEMD_DIR=str(units)
        )
        path_unit = (units / "edge-reboot.path").read_text()
        service = (units / "edge-reboot.service").read_text()
        assert f"PathExists={app}/bot-requests/reboot" in path_unit
        assert "Unit=edge-reboot.service" in path_unit and "WantedBy=multi-user.target" in path_unit
        assert "Type=oneshot" in service
        assert f"ExecStartPre=/bin/rm -f {app}/bot-requests/reboot" in service
        assert "$$1 > 600" in service  # systemd needs the doubled dollar
        assert "ExecStart=/usr/bin/systemctl reboot" in service
        log = (stub_path / "log").read_text()
        assert "systemctl daemon-reload" in log
        assert "systemctl enable --now edge-reboot.path" in log

    def test_stale_request_is_removed_before_the_watcher_starts(self, stub_path, tmp_path):
        units = tmp_path / "units"
        app = tmp_path / "app"
        (app / "bot-requests").mkdir(parents=True)
        (app / "bot-requests" / "reboot").touch()
        self.run(
            stub_path,
            tmp_path,
            body="prepare_telegram_bot; install_reboot_unit",
            telegram=self.WITH_SECRET,
            SYSTEMD_DIR=str(units),
        )
        assert not (app / "bot-requests" / "reboot").exists()

    def test_units_are_removed_when_reboot_is_turned_off(self, stub_path, tmp_path):
        units = tmp_path / "units"
        body = "prepare_telegram_bot; install_reboot_unit"
        self.run(stub_path, tmp_path, body=body, telegram=self.WITH_SECRET, SYSTEMD_DIR=str(units))
        assert (units / "edge-reboot.path").exists()
        self.run(stub_path, tmp_path, body=body, telegram=self.GOOD, SYSTEMD_DIR=str(units))
        assert not (units / "edge-reboot.path").exists()
        assert not (units / "edge-reboot.service").exists()
        assert "systemctl disable --now edge-reboot.path" in (stub_path / "log").read_text()

    def test_no_units_written_when_never_enabled(self, stub_path, tmp_path):
        units = tmp_path / "units"
        self.run(
            stub_path,
            tmp_path,
            body="prepare_telegram_bot; install_reboot_unit",
            telegram=self.GOOD,
            SYSTEMD_DIR=str(units),
        )
        assert not units.exists()

    def test_changed_token_is_detected(self, stub_path, tmp_path):
        self.run(stub_path, tmp_path, telegram=self.GOOD)
        new = self.GOOD.replace("1001,2002", "1001")
        body = "prepare_telegram_bot; echo C=$TELEGRAM_CHANGED"
        app, result = self.run(stub_path, tmp_path, body=body, telegram=new)
        assert (
            "C=true" in result.stdout
            and "TELEGRAM_ALLOWED_IDS=1001\n" in (app / ".telegram").read_text()
        )

    def test_start_services_does_not_pull_the_local_image_and_recreates_bot(
        self, stub_path, tmp_path
    ):
        docker = stub_path / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            'echo "docker $*" >> "$STUB_LOG"\n'
            '[[ "$1 $2 $3" == "compose config --services" ]] && printf "frigate\\ntelegram-bot\\n"\n'
            "exit 0\n"
        )
        docker.chmod(0o755)
        (tmp_path / "app" / "frigate").mkdir(parents=True)
        body = "prepare_telegram_bot; create_app_stack\nsleep() { :; }\nstart_services"
        self.run(stub_path, tmp_path, body=body, telegram=self.GOOD)
        log = (stub_path / "log").read_text()
        assert "docker compose pull frigate\n" in log and "pull frigate telegram-bot" not in log
        assert "docker compose up -d --force-recreate --no-deps telegram-bot" in log

    def test_start_services_leaves_bot_alone_when_unchanged(self, stub_path, tmp_path):
        (tmp_path / "app" / "frigate").mkdir(parents=True)
        body = (
            "prepare_telegram_bot; create_app_stack; TELEGRAM_CHANGED=false\n"
            "sleep() { :; }\nstart_services"
        )
        self.run(stub_path, tmp_path, body=body, telegram=self.GOOD)
        assert "force-recreate" not in (stub_path / "log").read_text()

    def test_deploy_main_prepares_bot_before_compose(self):
        text = deploy_text()
        main_body = text[text.index("run_deploy() {") :]
        assert main_body.index("prepare_telegram_bot") < main_body.index("create_app_stack")


# --------------------------------------------------------------------------
# Docker log rotation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script,func,env,services",
    [
        ("deploy-edge-server.sh", "create_app_stack", {}, {"frigate"}),
        (
            "deploy-edge-server.sh",
            "create_app_stack",
            {
                "INSTALL_MQTT": "true",
                "INSTALL_HOMEASSISTANT": "true",
                "INSTALL_TELEGRAM_BOT": "true",
                "MQTT_USER": "mqtt",
                "MQTT_PASS": "pw",
            },
            {"frigate", "mosquitto", "homeassistant", "telegram-bot"},
        ),
    ],
)
def test_every_service_rotates_its_logs(stub_path, tmp_path, script, func, env, services):
    """Docker keeps container logs forever by default; they would fill the disk."""
    full_env = {
        "EDGE_SERVER_DIR": str(tmp_path / "app"),
        "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
        **env,
    }
    result = run_sourced(script, func, stub_path, full_env)
    assert result.returncode == 0, result.stdout + result.stderr
    compose = yaml.safe_load((tmp_path / "app" / "docker-compose.yml").read_text())
    assert set(compose["services"]) == services
    expected = {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}
    for name, service in compose["services"].items():
        assert service.get("logging") == expected, name


# --------------------------------------------------------------------------
# Unattended-operation hardening: boot without internet, Docker ports,
# narrow bot mounts, image cleanup, disk health timer
# --------------------------------------------------------------------------


class TestUnattendedHardening:
    def run(self, stub_path, tmp_path, body, telegram=None, **env):
        app = tmp_path / "app"
        app.mkdir(exist_ok=True)
        full_env = {
            "EDGE_SERVER_DIR": str(app),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "SYSTEMD_DIR": str(tmp_path / "units"),
            "TELEGRAM_CREDENTIALS_FILE": str(tmp_path / ".telegram"),
            **env,
        }
        if telegram is not None:
            (tmp_path / ".telegram").write_text(telegram)
        result = run_sourced("deploy-edge-server.sh", body, stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        return app, tmp_path / "units", result

    GOOD = f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_ALLOWED_IDS=1001\n"

    @pytest.fixture(autouse=True)
    def _no_real_dotfile(self):
        if (REPO / ".telegram").exists():
            pytest.skip("a real .telegram exists in the repo checkout")

    # ---- boot without internet ----

    def test_stack_unit_does_not_pull_images_at_boot(self, stub_path, tmp_path):
        script = (
            f"export UNIT_DIR={tmp_path}\n"
            'eval "$(declare -f create_systemd_service '
            "| sed 's|/etc/systemd/system|'$UNIT_DIR'|g')\"\n"
            "create_systemd_service\n"
        )
        self.run(stub_path, tmp_path, script)
        unit = (tmp_path / "edge-server.service").read_text()
        commands = [ln for ln in unit.splitlines() if ln.startswith("Exec")]
        assert commands and not any("pull" in ln for ln in commands)
        assert "ExecStart=/usr/bin/docker compose up -d --remove-orphans" in unit
        assert "edge-docker-firewall.service" in unit  # ports are locked before containers start

    def test_frigate_image_is_pinned(self, stub_path, tmp_path):
        app, _, _ = self.run(stub_path, tmp_path, "create_app_stack")
        image = yaml.safe_load((app / "docker-compose.yml").read_text())["services"]["frigate"][
            "image"
        ]
        assert image.startswith("ghcr.io/blakeblackshear/frigate:")
        assert not image.endswith((":stable", ":latest", ":dev"))

    def test_frigate_image_can_be_overridden(self, stub_path, tmp_path):
        app, _, _ = self.run(
            stub_path, tmp_path, "create_app_stack", FRIGATE_IMAGE="example.com/frigate:9.9.9"
        )
        compose = yaml.safe_load((app / "docker-compose.yml").read_text())
        assert compose["services"]["frigate"]["image"] == "example.com/frigate:9.9.9"

    # ---- the bot sees only what it needs ----

    def test_bot_mounts_are_narrow_and_read_only(self, stub_path, tmp_path):
        app, _, _ = self.run(
            stub_path, tmp_path, "prepare_telegram_bot; create_app_stack", telegram=self.GOOD
        )
        compose = yaml.safe_load((app / "docker-compose.yml").read_text())
        volumes = compose["services"]["telegram-bot"]["volumes"]
        assert all(v.endswith(":ro") for v in volumes)
        targets = {v.split(":")[1] for v in volumes}
        assert "/opt/edge-server" not in targets  # not the whole app directory
        assert targets == {
            "/app",
            "/opt/edge-server/frigate",
            "/opt/edge-server/docker-compose.yml",
            "/status",
            "/media/frigate",
        }
        code = "\n".join(
            ln for ln in (app / "docker-compose.yml").read_text().splitlines() if "#" not in ln
        )
        assert ".cam" not in code and ".telegram:" not in code and "ha-config" not in code

    def test_bot_status_dir_exists_for_the_mount(self, stub_path, tmp_path):
        app, _, _ = self.run(stub_path, tmp_path, "prepare_telegram_bot", telegram=self.GOOD)
        assert stat.S_IMODE((app / "bot-status").stat().st_mode) == 0o755

    # ---- Docker ports ----

    def install_helpers(self, stub_path, tmp_path, **env):
        return self.run(
            stub_path,
            tmp_path,
            "prepare_telegram_bot; install_host_helpers",
            telegram=self.GOOD,
            LOCAL_SUBNET="10.1.0.0/16",
            **env,
        )

    def test_firewall_script_and_unit(self, stub_path, tmp_path):
        app, units, _ = self.install_helpers(stub_path, tmp_path)
        script = app / "docker-firewall.sh"
        assert stat.S_IMODE(script.stat().st_mode) == 0o700
        assert subprocess.run([BASH, "-n", str(script)]).returncode == 0
        text = script.read_text()
        assert 'LOCAL_SUBNET="10.1.0.0/16"' in text and "__" not in text
        unit = (units / "edge-docker-firewall.service").read_text()
        assert f"ExecStart={app}/docker-firewall.sh" in unit
        assert "Before=docker.service" in unit and "PartOf=docker.service" in unit
        log = (stub_path / "log").read_text()
        # restarted on every deploy, so a changed subnet reaches Docker's chain at once
        assert "systemctl enable edge-docker-firewall.service" in log
        assert "systemctl restart edge-docker-firewall.service" in log
        assert log.index("systemctl restart edge-docker-firewall.service") > log.index(
            "daemon-reload"
        )

    @staticmethod
    def no_ip6tables(stub_path):
        """A machine without IPv6. Without this the real one would run, for a test run by root."""
        (stub_path / "ip6tables").write_text("#!/usr/bin/env bash\nexit 3\n")
        (stub_path / "ip6tables").chmod(0o755)

    def test_firewall_script_applies_the_expected_rules(self, stub_path, tmp_path):
        app, _, _ = self.install_helpers(stub_path, tmp_path)
        iptables = stub_path / "iptables"
        iptables.write_text(
            "#!/usr/bin/env bash\n"
            'echo "iptables $*" >> "$STUB_LOG"\n'
            '[[ " $* " == *" -C "* ]] && exit 1\n'  # the jump is not installed yet
            "exit 0\n"
        )
        iptables.chmod(0o755)
        self.no_ip6tables(stub_path)
        (stub_path / "log").write_text("")
        env = {"PATH": f"{stub_path}:{os.environ['PATH']}", "STUB_LOG": str(stub_path / "log")}
        result = run_bash(f"{app}/docker-firewall.sh", env=env)
        assert result.returncode == 0, result.stderr
        rules = [
            line.removeprefix("iptables -w ")
            for line in (stub_path / "log").read_text().splitlines()
            if line.startswith("iptables") and " -t mangle " not in line
        ]
        a = "-A EDGE-DOCKER-INPUT"
        assert rules.index(f"{a} -s 10.1.0.0/16 -j RETURN") < rules.index(f"{a} -j DROP")
        assert f"{a} -i tailscale0 -j RETURN" in rules
        assert f"{a} -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN" in rules
        assert rules[-2] == f"{a} -j DROP" or f"{a} -j DROP" in rules
        assert rules[-1] == "-I DOCKER-USER 1 -j EDGE-DOCKER-INPUT"
        assert "-F EDGE-DOCKER-INPUT" in rules  # rebuilt from scratch, so re-runs do not pile up

    def test_firewall_jump_is_not_added_twice(self, stub_path, tmp_path):
        app, _, _ = self.install_helpers(stub_path, tmp_path)
        (stub_path / "log").write_text("")
        env = {"PATH": f"{stub_path}:{os.environ['PATH']}", "STUB_LOG": str(stub_path / "log")}
        iptables = stub_path / "iptables"
        iptables.write_text('#!/usr/bin/env bash\necho "iptables $*" >> "$STUB_LOG"\nexit 0\n')
        iptables.chmod(0o755)
        self.no_ip6tables(stub_path)
        run_bash(f"{app}/docker-firewall.sh", env=env)
        assert "-I DOCKER-USER" not in (stub_path / "log").read_text()  # -C succeeded

    # ---- image cleanup ----

    def test_image_cleanup_timer(self, stub_path, tmp_path):
        app, units, _ = self.install_helpers(stub_path, tmp_path)
        script = app / "docker-clean.sh"
        assert subprocess.run([BASH, "-n", str(script)]).returncode == 0
        text = script.read_text()
        assert "for c in frigate telegram-bot; do" in text and "__" not in text
        assert "docker image prune -af" in text
        timer = (units / "edge-docker-clean.timer").read_text()
        assert "OnCalendar=Sun" in timer and "Persistent=true" in timer
        assert "ExecStart=" + str(script) in (units / "edge-docker-clean.service").read_text()
        assert "systemctl enable --now edge-docker-clean.timer" in (stub_path / "log").read_text()

    def run_clean(self, stub_path, app, running):
        docker = stub_path / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            'echo "docker $*" >> "$STUB_LOG"\n'
            f'if [[ "$1" == inspect ]]; then echo {"true" if running else "false"}; fi\n'
            "exit 0\n"
        )
        docker.chmod(0o755)
        (stub_path / "log").write_text("")
        env = {"PATH": f"{stub_path}:{os.environ['PATH']}", "STUB_LOG": str(stub_path / "log")}
        run_bash(f"{app}/docker-clean.sh", env=env)
        return (stub_path / "log").read_text()

    def test_cleanup_prunes_only_while_the_stack_is_running(self, stub_path, tmp_path):
        app, _, _ = self.install_helpers(stub_path, tmp_path)
        assert "docker image prune" in self.run_clean(stub_path, app, running=True)
        assert "docker image prune" not in self.run_clean(stub_path, app, running=False)

    # ---- disk health ----

    def test_disk_health_timer_with_the_bot(self, stub_path, tmp_path):
        app, units, _ = self.install_helpers(stub_path, tmp_path)
        assert (app / "smart-report.py").read_text() == (
            REPO / "telegram-bot/smart-report.py"
        ).read_text()
        assert os.access(app / "smart-report.py", os.X_OK)
        service = (units / "edge-smart.service").read_text()
        assert f"ExecStart={app}/smart-report.py {app}/bot-status/disks.json" in service
        timer = (units / "edge-smart.timer").read_text()
        assert "OnBootSec=" in timer and "OnUnitActiveSec=6h" in timer
        log = (stub_path / "log").read_text()
        assert "systemctl enable --now edge-smart.timer" in log
        assert "systemctl start --no-block edge-smart.service" in log

    def test_no_disk_health_timer_without_the_bot(self, stub_path, tmp_path):
        app, units, _ = self.run(stub_path, tmp_path, "install_host_helpers")
        assert not (units / "edge-smart.timer").exists()
        assert not (app / "smart-report.py").exists()
        assert (units / "edge-docker-firewall.service").exists()  # the rest is always installed

    def test_disk_health_units_removed_when_bot_is_turned_off(self, stub_path, tmp_path):
        app, units, _ = self.install_helpers(stub_path, tmp_path)
        assert (units / "edge-smart.timer").exists()
        self.run(
            stub_path,
            tmp_path,
            "prepare_telegram_bot; install_host_helpers",
            INSTALL_TELEGRAM_BOT="false",
        )
        assert not (units / "edge-smart.timer").exists()
        assert not (units / "edge-smart.service").exists()
        assert not (app / "smart-report.py").exists()
        assert "systemctl disable --now edge-smart.timer" in (stub_path / "log").read_text()

    # ---- network / firewall snapshot for /diag ----

    def test_snapshot_timer_with_the_bot(self, stub_path, tmp_path):
        app, units, _ = self.install_helpers(stub_path, tmp_path)
        assert (app / "host-snapshot.sh").read_text() == (
            REPO / "telegram-bot/host-snapshot.sh"
        ).read_text()
        assert os.access(app / "host-snapshot.sh", os.X_OK)
        service = (units / "edge-snapshot.service").read_text()
        assert f"ExecStart={app}/host-snapshot.sh {app}/bot-status/host-snapshot.txt" in service
        assert "OnUnitActiveSec=10min" in (units / "edge-snapshot.timer").read_text()
        log = (stub_path / "log").read_text()
        assert "systemctl enable --now edge-snapshot.timer" in log
        assert "systemctl start --no-block edge-snapshot.service" in log

    def test_snapshot_units_removed_when_bot_is_turned_off(self, stub_path, tmp_path):
        app, units, _ = self.install_helpers(stub_path, tmp_path)
        self.run(
            stub_path,
            tmp_path,
            "prepare_telegram_bot; install_host_helpers",
            INSTALL_TELEGRAM_BOT="false",
        )
        assert not (units / "edge-snapshot.timer").exists()
        assert not (app / "host-snapshot.sh").exists()
        assert "systemctl disable --now edge-snapshot.timer" in (stub_path / "log").read_text()

    def test_smartmontools_is_installed(self):
        assert "smartmontools" in deploy_text()


# --------------------------------------------------------------------------
# deploy-edge-server.sh --auto (the Telegram bot's /redeploy)
# --------------------------------------------------------------------------

FAKE_DEPLOY = """#!/usr/bin/env bash
echo "APPLY from=${REDEPLOY_FROM:-} to=${REDEPLOY_TO:-} detail=${REDEPLOY_DETAIL:-} args=$*" >> "$STUB_LOG"
"""


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class TestAutoRedeploy:
    @pytest.fixture
    def world(self, stub_path, tmp_path):
        """A bare "GitHub" repo, a checkout of it at app/source, and saved settings."""
        origin, work = tmp_path / "origin.git", tmp_path / "work"
        git(tmp_path, "init", "--bare", "-b", "main", str(origin))
        git(tmp_path, "clone", "-q", str(origin), str(work))
        (work / "deploy-edge-server.sh").write_text(FAKE_DEPLOY)
        (work / "deploy-edge-server.sh").chmod(0o755)
        git(work, "add", "-A")
        git(work, "commit", "-qm", "one")
        git(work, "push", "-q", "origin", "HEAD:main")
        git(work, "tag", "v1.0")
        git(work, "push", "-q", "origin", "v1.0")
        app = tmp_path / "app"
        (app / "bot-requests").mkdir(parents=True)
        git(tmp_path, "clone", "-q", str(origin), str(app / "source"))
        (app / "deploy.env").write_text("INSTALL_MQTT=true\n")
        (app / "frigate").mkdir()
        (app / "frigate" / "config.yml").write_text("cameras: {}\n")
        (app / "docker-compose.yml").write_text("services: {}\n")

        class World:
            pass

        w = World()
        w.origin, w.work, w.app, w.tmp, w.stub = origin, work, app, tmp_path, stub_path
        w.head = lambda: git(app / "source", "rev-parse", "HEAD")

        def commit(msg):
            (work / "VERSION").write_text(msg)
            git(work, "add", "-A")
            git(work, "commit", "-qm", msg)
            git(work, "push", "-q", "origin", "HEAD:main")
            return git(work, "rev-parse", "HEAD")

        def push(msg="two", tag="v1.1"):
            """A new commit on main, released as a tag (the only thing --auto deploys)."""
            sha = commit(msg)
            git(work, "tag", tag)
            git(work, "push", "-q", "origin", tag)
            return sha

        w.commit = commit
        w.push = push
        w.log = lambda: (stub_path / "log").read_text() if (stub_path / "log").exists() else ""
        w.result = lambda: (
            json.loads((app / "bot-requests" / "redeploy-result").read_text())
            if (app / "bot-requests" / "redeploy-result").exists()
            else None
        )
        return w

    def run(self, w, body, **env):
        full_env = {
            "EDGE_SERVER_DIR": str(w.app),
            "EDGE_STORAGE_DIR": str(w.tmp / "storage"),
            "SYSTEMD_DIR": str(w.tmp / "units"),
            "REDEPLOY_REPO": str(w.origin),
            "REDEPLOY_LOCK_FILE": str(w.tmp / "lock"),
            "REDEPLOY_REQUIRE_CI": "false",
            "VERIFY_TIMEOUT": "1",
            "VERIFY_POLL": "0.1",
            **env,
        }
        return run_sourced("deploy-edge-server.sh", body, w.stub, full_env)

    def set_ci(self, w, state):
        """curl stub that answers the check-runs request."""
        runs = {
            "success": [{"status": "completed", "conclusion": "success"}] * 3,
            "pending": [
                {"status": "completed", "conclusion": "success"},
                {"status": "in_progress", "conclusion": None},
            ],
            "failure": [
                {"status": "completed", "conclusion": "success"},
                {"status": "completed", "conclusion": "failure"},
            ],
            "none": [],
        }
        body = w.tmp / "ci.json"
        body.write_text(json.dumps({"check_runs": runs.get(state, [])}))
        curl = w.stub / "curl"
        if state == "unreachable":
            curl.write_text("#!/usr/bin/env bash\nexit 22\n")
        else:
            curl.write_text(f'#!/usr/bin/env bash\necho "curl $*" >> "$STUB_LOG"\ncat {body}\n')
        curl.chmod(0o755)

    # ---- command line ----

    def test_help_and_unknown_option(self, world):
        ok = self.run(world, "main --help")
        assert ok.returncode == 0 and "--auto" in ok.stdout and "rolls back" not in ok.stdout
        bad = self.run(world, "main --bogus")
        assert bad.returncode == 2 and "Unknown option: --bogus" in bad.stderr

    def test_run_deploy_order(self):
        text = deploy_text()
        body = text[text.index("run_deploy() {") : text.index("main() {")]
        order = [
            body.index(step)
            for step in (
                "install_reboot_unit",
                "install_auto_redeploy",
                "install_service_requests",
                "install_host_helpers",
                "start_services",
                "save_settings",
                "show_summary",
            )
        ]
        assert order == sorted(order)

    # ---- saved settings ----

    def test_settings_roundtrip_and_precedence(self, world):
        (world.app / "deploy.env").unlink()
        secret = "p w$\"x'y"
        first = self.run(
            world,
            'INSTALL_MQTT=true; MQTT_PASS="$SECRET"; INSTALL_TELEGRAM_BOT=false; '
            "TAILSCALE_AUTH_KEY=tskey-abc; save_settings",
            SECRET=secret,
        )
        assert first.returncode == 0, first.stderr
        saved = world.app / "deploy.env"
        assert stat.S_IMODE(saved.stat().st_mode) == 0o600
        text = saved.read_text()
        assert "tskey" not in text
        assert "INSTALL_TELEGRAM_BOT=auto" in text  # what was asked for, not what prepare decided

        probe = 'echo "MQTT=$INSTALL_MQTT PASS=$MQTT_PASS BOT=$INSTALL_TELEGRAM_BOT"'
        auto = run_bash(
            f"source {REPO / 'deploy-edge-server.sh'} --auto; {probe}",
            env={"EDGE_SERVER_DIR": str(world.app), "PATH": os.environ["PATH"]},
        )
        assert auto.stdout.strip().endswith(f"MQTT=true PASS={secret} BOT=auto")
        override = run_bash(
            f"source {REPO / 'deploy-edge-server.sh'} --auto; {probe}",
            env={
                "EDGE_SERVER_DIR": str(world.app),
                "PATH": os.environ["PATH"],
                "INSTALL_MQTT": "false",
            },
        )
        assert "MQTT=false" in override.stdout
        manual = run_bash(
            f"source {REPO / 'deploy-edge-server.sh'}; {probe}",
            env={"EDGE_SERVER_DIR": str(world.app), "PATH": os.environ["PATH"]},
        )
        assert "MQTT=false PASS= " in manual.stdout  # settings are only used by --auto

    # ---- result file ----

    def test_result_file_is_valid_json_and_plain_text(self, world):
        body = (
            'write_redeploy_result rolled_back "abc123;rm" "DEF456" '
            "'it \"broke\"; $(whoami) `id` \\ done'"
        )
        assert self.run(world, body).returncode == 0
        result = world.result()
        assert result["status"] == "rolled_back" and result["from"] == "abc123"
        assert result["to"] == "456"  # only hex digits survive
        assert '"' not in result["detail"] and "$(" not in result["detail"]
        assert result["at"] > 1_700_000_000
        assert not list((world.app / "bot-requests").glob(".redeploy-result.*"))

    def test_result_never_goes_where_the_bot_points_it(self, world, tmp_path):
        """The bot's container can write to bot-requests/: a link there must not redirect root."""
        box, target, folder = world.app / "bot-requests", tmp_path / "target", tmp_path / "folder"
        target.write_text("untouched")
        folder.mkdir()
        for planted in (target, folder):
            (box / "redeploy-result").unlink(missing_ok=True)
            (box / "redeploy-result").symlink_to(planted)
            assert self.run(world, "write_redeploy_result ok a b ''").returncode == 0
            assert not (box / "redeploy-result").is_symlink()
            assert world.result()["status"] == "ok"
        assert target.read_text() == "untouched" and not list(folder.iterdir())
        # nothing is ever written under a name inside the box that the bot could swap in between
        names = tmp_path / "names"
        spy = f'mktemp() {{ echo "$1" >> "{names}"; command mktemp "$@"; }}; '
        assert self.run(world, spy + "write_redeploy_result ok a b ''").returncode == 0
        assert names.read_text() and "bot-requests" not in names.read_text()

    def test_no_result_without_the_drop_box(self, world):
        (world.app / "bot-requests").rmdir()
        assert self.run(world, "write_redeploy_result ok a b ''").returncode == 0

    # ---- CI gate ----

    @pytest.mark.parametrize("state", ["success", "pending", "failure", "none", "unreachable"])
    def test_ci_state(self, world, state):
        self.set_ci(world, state)
        git(
            world.app / "source",
            "remote",
            "set-url",
            "origin",
            "https://github.com/acme/widgets.git",
        )
        result = self.run(
            world, "ci_state abc123", REDEPLOY_REPO="https://github.com/acme/widgets.git"
        )
        assert result.stdout.strip().splitlines()[-1] == state
        if state != "unreachable":
            assert "api.github.com/repos/acme/widgets/commits/abc123/check-runs" in world.log()

    def test_ci_state_for_a_remote_that_is_not_github(self, world):
        assert self.run(world, "ci_state abc123").stdout.strip().endswith("unsupported")

    # ---- backup ----

    def test_backup_keeps_the_newest_five(self, world):
        (world.app / ".telegram").write_text("TELEGRAM_BOT_TOKEN=x\n")
        backups = world.app / "backups"
        backups.mkdir()
        for n in range(6):
            old = backups / f"redeploy-2020010{n}-000000.tgz"
            old.write_text("old")
            os.utime(old, (1_500_000_000 + n, 1_500_000_000 + n))
        assert self.run(world, "backup_for_redeploy").returncode == 0
        files = sorted(backups.glob("redeploy-*.tgz"))
        assert len(files) == 5
        newest = max(files, key=lambda f: f.stat().st_mtime)
        assert stat.S_IMODE(newest.stat().st_mode) == 0o600
        names = subprocess.run(
            ["tar", "-tzf", str(newest)], capture_output=True, text=True, check=True
        ).stdout.split()
        assert {"docker-compose.yml", "frigate/config.yml", ".telegram", "deploy.env"} <= set(names)
        assert stat.S_IMODE(backups.stat().st_mode) == 0o700

    # ---- verify ----

    def docker_status(self, world, status):
        docker = world.stub / "docker"
        docker.write_text(f'#!/usr/bin/env bash\n[[ "$1" == inspect ]] && echo {status}\nexit 0\n')
        docker.chmod(0o755)

    def test_verify_stack(self, world):
        curl = world.stub / "curl"
        curl.write_text("#!/usr/bin/env bash\nexit 0\n")
        curl.chmod(0o755)
        self.docker_status(world, "running")
        assert self.run(world, "verify_stack").returncode == 0
        self.docker_status(world, "restarting")
        assert self.run(world, "verify_stack").returncode == 1
        self.docker_status(world, "running")
        curl.write_text("#!/usr/bin/env bash\nexit 7\n")  # Frigate does not answer
        assert self.run(world, "verify_stack").returncode == 1

    # ---- phase 1: fetch, gate, hand over ----

    def test_update_hands_over_to_the_new_code(self, world):
        before = world.head()
        new = world.push()
        result = self.run(world, "auto_update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert world.head() == new != before
        assert f"APPLY from={before} to={new} detail= args=--auto-apply" in world.log()
        assert world.result() is None
        assert list((world.app / "backups").glob("redeploy-*.tgz"))

    @staticmethod
    def github_env(world):
        """The remote looks like GitHub (so the CI gate can name it); git fetches from the local repo."""
        url = "https://github.com/acme/widgets.git"
        return {
            "REDEPLOY_REPO": url,
            "REDEPLOY_REQUIRE_CI": "true",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{world.origin}.insteadOf",
            "GIT_CONFIG_VALUE_0": url,
        }

    def test_update_refuses_when_ci_is_not_green(self, world):
        before = world.head()
        new = world.push()
        env = self.github_env(world)
        for state, words in [
            ("pending", "still running"),
            ("failure", "CI failed"),
            ("none", "no CI results"),
            ("unreachable", "cannot check CI"),
        ]:
            self.set_ci(world, state)
            (world.stub / "log").write_text("")
            result = self.run(world, "auto_update", **env)
            assert result.returncode == 1, state
            assert world.head() == before and "APPLY" not in world.log()
            assert world.result()["status"] == "refused" and words in world.result()["detail"]
            assert world.result()["to"] == new
        self.set_ci(world, "success")
        (world.stub / "log").write_text("")
        ok = self.run(world, "auto_update", **env)
        assert ok.returncode == 0, ok.stdout + ok.stderr
        assert world.head() == new
        assert f"commits/{new}/check-runs" in world.log()

    # ---- release tags only ----

    def test_untagged_commits_on_main_are_not_deployed(self, world):
        before = world.head()
        world.commit("unreleased work")
        result = self.run(world, "auto_update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert world.head() == before  # still the v1.0 commit
        assert f"to={before}" in world.log()

    def test_branches_and_commit_ids_are_never_deployed(self, world):
        before = world.head()
        sha = world.commit("risky")
        git(world.work, "push", "-q", "origin", "HEAD:refs/heads/v9.9")  # a branch named like a tag
        git(world.work, "push", "-q", "origin", "HEAD:refs/heads/feature")
        self.run(world, "auto_update", REDEPLOY_BRANCH="feature", REDEPLOY_TAG=sha)
        assert world.head() == before

    @pytest.mark.parametrize(
        "name",
        ["v1.0-rc1", "v2", "1.5", "release-2", "v1.x", "V3.0", "v1.0.0.0", "v1.0;id", "v9.9-beta"],
    )
    def test_other_tag_names_are_ignored(self, world, name):
        before = world.head()
        world.commit("something")
        git(world.work, "tag", name)
        git(world.work, "push", "-q", "origin", name)
        result = self.run(world, "auto_update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert world.head() == before

    def test_newest_version_wins_by_number_not_by_text(self, world):
        for i, tag in enumerate(["v1.9", "v1.10", "v2.0.1", "v2.0"]):
            world.push(f"c{i}", tag=tag)
        git(world.app / "source", "fetch", "-q", "--tags", "origin")
        result = self.run(world, "latest_release_tag")
        assert result.stdout.strip().splitlines()[-1] == "v2.0.1"  # not v2.0, not v1.9

    def test_three_part_and_two_part_versions_are_accepted(self, world):
        world.push("x", tag="v1.2.3")
        self.run(world, "auto_update")
        assert world.head() == git(world.work, "rev-parse", "v1.2.3^{commit}")

    def test_refused_when_no_release_tag_exists(self, world):
        git(world.work, "push", "-q", "origin", ":refs/tags/v1.0")
        git(world.app / "source", "tag", "-d", "v1.0")
        result = self.run(world, "auto_update")
        assert result.returncode == 1
        assert world.result()["status"] == "refused"
        assert "no release tag" in world.result()["detail"]
        assert "APPLY" not in world.log()

    def test_result_names_the_release(self, world):
        world.push("two", tag="v1.1")
        self.run(world, "auto_update")
        assert "APPLY" in world.log()
        self.apply(world, REDEPLOY_FROM="a" * 40, REDEPLOY_TO=world.head(), REDEPLOY_TAG="v1.1")
        assert world.result()["tag"] == "v1.1"

    def test_ci_is_checked_on_the_tagged_commit(self, world):
        world.push()
        tagged = git(world.work, "rev-parse", "v1.1^{commit}")
        world.commit("later, never released")
        self.set_ci(world, "success")
        self.run(world, "auto_update", **self.github_env(world))
        assert f"commits/{tagged}/check-runs" in world.log()

    def test_branch_setting_no_longer_exists(self):
        text = deploy_text()
        assert "REDEPLOY_BRANCH" not in text
        assert "readonly RELEASE_TAG_REGEX" in text  # a constant, not overridable

    def test_same_commit_skips_the_ci_check_but_still_redeploys(self, world):
        self.set_ci(world, "failure")  # would block a new commit
        result = self.run(world, "auto_update", **self.github_env(world))
        assert result.returncode == 0, result.stdout + result.stderr
        head = world.head()
        assert f"APPLY from={head} to={head}" in world.log()
        assert "check-runs" not in world.log()

    def test_unreachable_github_is_refused(self, world):
        shutil.rmtree(world.origin)
        result = self.run(world, "auto_update")
        assert result.returncode == 1
        assert "cannot fetch" in world.result()["detail"]

    def test_refused_without_settings_or_checkout(self, world):
        (world.app / "deploy.env").unlink()
        assert self.run(world, "auto_update").returncode == 1
        assert "by hand once" in world.result()["detail"]
        (world.app / "deploy.env").write_text("")
        shutil.rmtree(world.app / "source")
        assert self.run(world, "auto_update").returncode == 1
        assert "no source checkout" in world.result()["detail"]
        assert "APPLY" not in world.log()

    def test_only_one_redeploy_at_a_time(self, world):
        import fcntl

        with open(world.tmp / "lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            result = self.run(world, "auto_update")
        assert result.returncode == 1
        assert "already running" in world.result()["detail"]

    # ---- phase 2: deploy, verify, roll back ----

    def apply(self, world, run_rc=0, verify_rc=0, **env):
        body = (
            f'run_deploy() {{ echo RUN >> "$STUB_LOG"; return {run_rc}; }}\n'
            f"verify_stack() {{ return {verify_rc}; }}\n"
            "auto_apply"
        )
        return self.run(world, body, **env)

    def test_successful_apply(self, world):
        head = world.head()
        result = self.apply(world, REDEPLOY_FROM="a" * 40, REDEPLOY_TO=head)
        assert result.returncode == 0, result.stdout + result.stderr
        assert world.result()["status"] == "ok"
        assert world.result()["from"] == "a" * 40 and world.result()["to"] == head
        assert "RUN" in world.log()

    @pytest.mark.parametrize(
        "run_rc,verify_rc,words", [(1, 0, "failed (exit 1)"), (0, 1, "did not come up")]
    )
    def test_failed_apply_rolls_back_to_the_previous_version(self, world, run_rc, verify_rc, words):
        old = world.head()
        new = world.push()
        git(world.app / "source", "pull", "-q", "origin", "main")
        assert world.head() == new
        result = self.apply(world, run_rc, verify_rc, REDEPLOY_FROM=old, REDEPLOY_TO=new)
        assert result.returncode == 0, result.stdout + result.stderr  # replaced by the exec'd stub
        assert world.head() == old  # code is back on the previous version
        log = world.log()
        assert f"APPLY from={old} to={new}" in log and words in log
        assert log.rstrip().endswith("args=--auto-apply --rolled-back")
        assert world.result() is None  # the rolled-back run reports

    def test_rolled_back_run_reports_and_fails(self, world):
        old = world.head()
        result = self.run(
            world,
            "run_deploy() { return 0; }\nverify_stack() { return 0; }\n"
            "ROLLED_BACK=true; auto_apply",
            REDEPLOY_FROM=old,
            REDEPLOY_TO="b" * 40,
            REDEPLOY_DETAIL="the containers or Frigate did not come up",
        )
        assert result.returncode == 1
        r = world.result()
        assert r["status"] == "rolled_back" and r["from"] == old and r["to"] == "b" * 40
        assert "did not come up" in r["detail"]

    def test_failed_rollback_is_reported_as_failed(self, world):
        old = world.head()
        result = self.run(
            world,
            "run_deploy() { return 3; }\nverify_stack() { return 0; }\nROLLED_BACK=true; auto_apply",
            REDEPLOY_FROM=old,
            REDEPLOY_TO="b" * 40,
        )
        assert result.returncode == 1
        assert world.result()["status"] == "failed" and "exit 3" in world.result()["detail"]

    def test_failure_without_a_new_version_has_nothing_to_roll_back_to(self, world):
        head = world.head()
        result = self.apply(world, run_rc=1, REDEPLOY_FROM=head, REDEPLOY_TO=head)
        assert result.returncode == 1
        assert world.result()["status"] == "failed"
        assert "APPLY" not in world.log()

    # ---- units ----

    def test_redeploy_units_and_checkout(self, world):
        shutil.rmtree(world.app / "source")
        result = self.run(world, "TELEGRAM_REBOOT_ENABLED=true; install_auto_redeploy")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (world.app / "source" / ".git").is_dir()
        units = world.tmp / "units"
        path_unit = (units / "edge-redeploy.path").read_text()
        service = (units / "edge-redeploy.service").read_text()
        assert f"PathExists={world.app}/bot-requests/redeploy" in path_unit
        assert f"ExecStart={world.app}/source/deploy-edge-server.sh --auto" in service
        assert f"ExecStartPre=/bin/rm -f {world.app}/bot-requests/redeploy" in service
        assert f"Environment=EDGE_SERVER_DIR={world.app}" in service and "Type=oneshot" in service
        assert "systemctl enable --now edge-redeploy.path" in world.log()

    def test_stale_request_is_removed_when_the_watcher_starts(self, world):
        (world.app / "bot-requests" / "redeploy").touch()
        self.run(world, "TELEGRAM_REBOOT_ENABLED=true; install_auto_redeploy")
        assert not (world.app / "bot-requests" / "redeploy").exists()

    def test_units_removed_when_totp_is_off(self, world):
        self.run(world, "TELEGRAM_REBOOT_ENABLED=true; install_auto_redeploy")
        assert (world.tmp / "units" / "edge-redeploy.path").exists()
        self.run(world, "TELEGRAM_REBOOT_ENABLED=false; install_auto_redeploy")
        assert not (world.tmp / "units" / "edge-redeploy.path").exists()
        assert not (world.tmp / "units" / "edge-redeploy.service").exists()

    # ---- REDEPLOY_ENABLED=false: another tool decides the version ----

    def test_managed_host_has_no_watcher(self, world):
        self.run(world, "TELEGRAM_REBOOT_ENABLED=true; install_auto_redeploy")
        (world.app / "bot-requests" / "redeploy").touch()
        off = "TELEGRAM_REBOOT_ENABLED=true; install_auto_redeploy"
        result = self.run(world, off, REDEPLOY_ENABLED="false")
        assert result.returncode == 0 and "REDEPLOY_ENABLED=false" in result.stdout
        assert not (world.tmp / "units" / "edge-redeploy.path").exists()
        assert not (world.tmp / "units" / "edge-redeploy.service").exists()
        assert not (world.app / "bot-requests" / "redeploy").exists()
        assert "systemctl disable --now edge-redeploy.path" in world.log()

    def test_managed_host_refuses_auto(self, world):
        old = world.head()
        world.push()
        result = self.run(world, "auto_update", REDEPLOY_ENABLED="false")
        assert result.returncode == 1 and "managed elsewhere" in result.stdout
        assert world.result()["status"] == "refused"
        assert world.head() == old and "APPLY" not in world.log()

    def test_managed_host_stays_managed_on_a_plain_run(self, world):
        self.run(world, "save_settings", REDEPLOY_ENABLED="false")
        show = 'echo "enabled=$REDEPLOY_ENABLED"'
        assert "enabled=false" in self.run(world, show).stdout
        assert "enabled=true" in self.run(world, show, REDEPLOY_ENABLED="true").stdout
        (world.app / "deploy.env").unlink()
        assert "enabled=true" in self.run(world, show).stdout

    def test_the_bot_is_told_only_on_a_managed_host(self, world):
        on = "INSTALL_TELEGRAM_BOT=true; create_app_stack"
        compose = world.app / "docker-compose.yml"
        assert self.run(world, on).returncode == 0
        assert "REDEPLOY_ENABLED" not in compose.read_text()
        assert self.run(world, on, REDEPLOY_ENABLED="false").returncode == 0
        services = yaml.safe_load(compose.read_text())["services"]
        assert "REDEPLOY_ENABLED=false" in services["telegram-bot"]["environment"]

    def test_unreachable_repo_only_skips_redeploy(self, world):
        shutil.rmtree(world.app / "source")
        result = self.run(
            world,
            "TELEGRAM_REBOOT_ENABLED=true; install_auto_redeploy",
            REDEPLOY_REPO=str(world.tmp / "nowhere.git"),
        )
        assert result.returncode == 0 and "not available" in result.stdout
        assert not (world.tmp / "units" / "edge-redeploy.path").exists()


class TestServiceRequestUnits:
    """install_service_requests: the host side of the bot's /restart and /logs."""

    @pytest.fixture
    def host(self, stub_path, tmp_path):
        app, units = tmp_path / "app", tmp_path / "units"
        (app / "bot-requests").mkdir(parents=True)
        units.mkdir()
        env = {"EDGE_SERVER_DIR": str(app), "SYSTEMD_DIR": str(units)}

        def run(body, **extra):
            return run_sourced("deploy-edge-server.sh", body, stub_path, {**env, **extra})

        return app, units, run, stub_path

    def test_units_and_script_are_installed(self, host):
        app, units, run, stub = host
        result = run("TELEGRAM_REBOOT_ENABLED=true; install_service_requests")
        assert result.returncode == 0, result.stdout + result.stderr
        script = app / "service-request.py"
        assert script.read_text() == (REPO / "telegram-bot/service-request.py").read_text()
        assert os.access(script, os.X_OK) and stat.S_IMODE(script.stat().st_mode) == 0o755
        for kind in ("restart", "logs"):
            path = (units / f"edge-{kind}.path").read_text()
            assert f"PathExists={app}/bot-requests/{kind}-request" in path
            assert f"Unit=edge-{kind}.service" in path
            service = (units / f"edge-{kind}.service").read_text()
            assert f"ExecStart={app}/service-request.py {kind}" in service
            assert f"Environment=EDGE_SERVER_DIR={app}" in service and "Type=oneshot" in service
        assert "TimeoutStartSec=300" in (units / "edge-restart.service").read_text()
        log = (stub / "log").read_text()
        assert "systemctl enable --now edge-restart.path edge-logs.path" in log
        assert "daemon-reload" in log

    def test_a_request_left_over_does_not_act_at_install(self, host):
        app, _, run, _ = host
        for kind in ("restart", "logs"):
            (app / "bot-requests" / f"{kind}-request").write_text("{}")
        run("TELEGRAM_REBOOT_ENABLED=true; install_service_requests")
        assert not list((app / "bot-requests").glob("*-request"))

    def test_removed_when_the_authenticator_is_turned_off(self, host):
        app, units, run, stub = host
        run("TELEGRAM_REBOOT_ENABLED=true; install_service_requests")
        (stub / "log").write_text("")
        run("TELEGRAM_REBOOT_ENABLED=false; install_service_requests")
        for kind in ("restart", "logs"):
            assert not (units / f"edge-{kind}.path").exists()
            assert not (units / f"edge-{kind}.service").exists()
        assert not (app / "service-request.py").exists()
        log = (stub / "log").read_text()
        assert "systemctl disable --now edge-restart.path" in log
        assert "systemctl disable --now edge-logs.path" in log

    def test_nothing_to_remove_is_quiet(self, host):
        _, _, run, stub = host
        result = run("TELEGRAM_REBOOT_ENABLED=false; install_service_requests")
        assert result.returncode == 0
        assert "systemctl" not in (stub / "log").read_text() if (stub / "log").exists() else True

    def test_the_script_is_valid_python(self):
        script = REPO / "telegram-bot/service-request.py"
        assert subprocess.run([sys.executable, "-m", "py_compile", str(script)]).returncode == 0
        assert os.access(script, os.X_OK)


class TestAddonUninstall:
    """deploy-edge-server.sh --uninstall: remove add-ons one by one, asking like install does."""

    @pytest.fixture
    def host(self, stub_path, tmp_path):
        """A fake host with all three add-ons installed."""
        systemd, opt, etc, app = (tmp_path / d for d in ("systemd", "opt", "etc", "app"))
        for d in (systemd, opt, etc, app):
            d.mkdir()
        for name in ("victron-shunt", "renogy-rover"):
            (systemd / f"{name}.service").write_text("[Unit]\n")
            (opt / name).mkdir()
            (opt / name / "run.py").write_text("x")
            (etc / name).mkdir()
            (etc / name / "config.yaml").write_text("key: secret\n")
        (systemd / "battery-poller.service").write_text("[Unit]\n")
        (app / "deploy.env").write_text(
            "# Written by deploy-edge-server.sh for --auto. Environment variables win.\n"
            "[[ -v TIMEZONE ]] || TIMEZONE=UTC\n"
            "[[ -v VICTRON_INSTALL ]] || VICTRON_INSTALL=true\n"
            "[[ -v VICTRON_ADDRESS ]] || VICTRON_ADDRESS=AA:BB\n"
            "[[ -v VICTRON_KEY ]] || VICTRON_KEY=0123456789abcdef\n"
            "[[ -v RENOGY_INSTALL ]] || RENOGY_INSTALL=true\n"
            "[[ -v RENOGY_ADDRESS ]] || RENOGY_ADDRESS=CC:DD\n"
            "[[ -v NUT_POWER_INSTALL ]] || NUT_POWER_INSTALL=true\n"
        )
        env = {
            "SYSTEMD_DIR": str(systemd),
            "OPT_DIR": str(opt),
            "ETC_DIR": str(etc),
            "EDGE_SERVER_DIR": str(app),
        }
        # never touch the real NUT files: the NUT plugin gets a recording fake
        fake = tmp_path / "fake-nut"
        fake.mkdir()
        (fake / "uninstall.sh").write_text('#!/bin/bash\necho nut-uninstall-ran >> "$STUB_LOG"\n')
        return systemd, opt, etc, app, fake, env

    def run(self, host, stub_path, body, stdin=""):
        systemd, opt, etc, app, fake, env = host
        nut_fix = f'find_plugin_dir() {{ [[ "$1" == nut-power ]] && echo {fake} || echo {REPO}/plugins/"$1"; }}\n'
        prelude = (
            f"source {REPO / 'deploy-edge-server.sh'}\n"
            'info() { echo "$*"; }; warn() { echo "$*"; }; success() { echo "$*"; }\n' + nut_fix
        )
        full_env = {"PATH": f"{stub_path}:{os.environ['PATH']}", "STUB_LOG": str(stub_path / "log")}
        full_env.update(env)
        return run_bash(prelude + body, env=full_env, input=stdin)

    def test_asks_per_addon_and_only_removes_the_yes_ones(self, host, stub_path):
        systemd, opt, etc, app, _, _ = host
        # Victron: yes, keep config. Renogy: no. NUT: no.
        result = self.run(host, stub_path, "uninstall_addons", "y\nn\nn\nn\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "=== Victron Smart Shunt monitor ===" in result.stdout
        assert "=== Renogy Rover monitor ===" in result.stdout
        assert not (systemd / "victron-shunt.service").exists()
        assert not (opt / "victron-shunt").exists()
        assert (etc / "victron-shunt" / "config.yaml").exists()  # kept by default
        assert (systemd / "renogy-rover.service").exists()
        assert (opt / "renogy-rover").exists()
        assert (systemd / "battery-poller.service").exists()

    def test_yes_to_config_removal_deletes_it(self, host, stub_path):
        _, _, etc, _, _, _ = host
        result = self.run(host, stub_path, "uninstall_addons", "y\ny\nn\nn\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (etc / "victron-shunt").exists()
        assert (etc / "renogy-rover").exists()

    def test_environment_flags_skip_the_questions(self, host, stub_path):
        systemd, opt, etc, _, _, _ = host
        body = (
            "VICTRON_UNINSTALL=false RENOGY_UNINSTALL=true NUT_POWER_UNINSTALL=true\n"
            "REMOVE_ADDON_CONFIG=true\n"
            "uninstall_addons </dev/null"
        )
        result = self.run(host, stub_path, body)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (systemd / "victron-shunt.service").exists()
        assert not (systemd / "renogy-rover.service").exists()
        assert not (etc / "renogy-rover").exists()
        assert "nut-uninstall-ran" in (stub_path / "log").read_text()

    def test_not_installed_is_skipped_without_asking(self, host, stub_path):
        systemd = host[0]
        for unit in systemd.iterdir():
            unit.unlink()
        result = self.run(host, stub_path, "uninstall_addons", "")
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.count("not installed") == 3
        assert "[y/N]" not in result.stdout + result.stderr

    def test_uninstall_stops_auto_from_reinstalling(self, host, stub_path):
        app = host[3]
        result = self.run(host, stub_path, "uninstall_addons", "y\nn\nn\nn\n")
        assert result.returncode == 0, result.stdout + result.stderr
        text = (app / "deploy.env").read_text()
        assert "[[ -v VICTRON_INSTALL ]] || VICTRON_INSTALL=false" in text
        assert "VICTRON_INSTALL=true" not in text
        assert "0123456789abcdef" not in text  # the device key is dropped
        assert "[[ -v TIMEZONE ]] || TIMEZONE=UTC" in text  # others untouched
        assert "RENOGY_INSTALL=true" in text  # declined: unchanged
        assert stat.S_IMODE((app / "deploy.env").stat().st_mode) == 0o600
        # and the saved file still loads
        check = run_bash(f"set -e; source {app / 'deploy.env'}; echo $VICTRON_INSTALL")
        assert check.stdout.strip() == "false", check.stderr

    def test_refused_together_with_auto(self, stub_path, tmp_path):
        for flag in ("--auto", "--auto-apply"):
            result = run_bash(
                f"source {REPO / 'deploy-edge-server.sh'}; main --uninstall {flag}",
                env={"PATH": f"{stub_path}:{os.environ['PATH']}"},
            )
            assert result.returncode == 2
            assert "cannot be combined" in result.stderr

    def test_usage_mentions_uninstall(self):
        result = run_bash(f"source {REPO / 'deploy-edge-server.sh'}; usage")
        assert "--uninstall" in result.stdout

    @pytest.mark.parametrize("plugin", ["victron-shunt", "renogy-rover", "nut-power"])
    def test_every_plugin_has_a_valid_uninstall_script(self, plugin):
        script = REPO / "plugins" / plugin / "uninstall.sh"
        assert os.access(script, os.X_OK)
        assert run_bash(f"bash -n {script}").returncode == 0


def test_bot_container_may_send_unprivileged_ping():
    text = deploy_text()
    bot_block = text[text.index("  telegram-bot:") :]
    assert "net.ipv4.ping_group_range=0 2147483647" in bot_block.split("\nEOF")[0]


class FleetHelpers:
    """Running the deploy script with fleet flags."""

    DEPLOY = str(REPO / "deploy-edge-server.sh")

    @staticmethod
    def fleet_file(tmp_path, change=None, name="fleet.yaml"):
        data = yaml.safe_load((REPO / "examples/fleet.two-site.yaml").read_text())
        for node in data["nodes"].values():
            for key in ("storage", "arrays"):
                for block in (node.get("nvr", {}), node.get("archive", {})):
                    if key == "storage" and "storage" in block:
                        block["storage"]["uuid"] = "1234-ABCD"
                    if key == "arrays" and "arrays" in block:
                        block["arrays"][0]["uuid"] = "5678-EFGH"
        if change:
            change(data)
        path = tmp_path / name
        path.write_text(yaml.safe_dump(data, sort_keys=False))
        return path

    def source(self, stub_path, tmp_path, body, args=(), **env):
        full = {"EDGE_SERVER_DIR": str(tmp_path / "app"), "EDGE_STORAGE_DIR": str(tmp_path / "s")}
        full.update(env)
        return run_sourced("deploy-edge-server.sh", body, stub_path, full, args)

    def script(self, tmp_path, *args, **env):
        full = {**os.environ, "EDGE_SERVER_DIR": str(tmp_path / "app"), **env}
        return subprocess.run(
            ["bash", self.DEPLOY, *args], capture_output=True, text=True, env=full, timeout=60
        )


class TestFleetMode(FleetHelpers):
    """--config/--node and friends. The point of most tests: without them, nothing changes."""

    # ---- classic mode is what it always was
    def test_no_fleet_flags_means_no_fleet_mode(self, stub_path, tmp_path):
        body = "echo A=$FLEET_ACTIVE B=$HA_HOST C=$HA_PORT D=[$EDGE_NODE] E=$INSTALL_HOMEASSISTANT"
        out = self.source(stub_path, tmp_path, body)
        assert out.returncode == 0, out.stderr
        assert "A=false B=10.0.0.2 C=8123 D=[] E=false" in out.stdout

    def test_the_home_assistant_check_can_still_be_switched_off(self, stub_path, tmp_path):
        out = self.source(stub_path, tmp_path, "echo [$HA_HOST]", HA_HOST="")
        assert "[]" in out.stdout
        out = self.source(stub_path, tmp_path, "echo [$HA_HOST]", HA_HOST="192.168.9.9")
        assert "[192.168.9.9]" in out.stdout

    def test_an_old_deploy_env_without_ha_settings_keeps_the_check(self, stub_path, tmp_path):
        app = tmp_path / "app"
        app.mkdir()
        (app / "deploy.env").write_text("[[ -v INSTALL_MQTT ]] || INSTALL_MQTT=true\n")
        out = self.source(stub_path, tmp_path, "echo $INSTALL_MQTT $HA_HOST", args=["--auto"])
        assert "true 10.0.0.2" in out.stdout

    def test_timezone_env_wins_then_the_machines_own_zone_then_utc(self, stub_path, tmp_path):
        out = self.source(stub_path, tmp_path, "echo $TIMEZONE", TIMEZONE="Asia/Tokyo")
        assert out.stdout.strip().endswith("Asia/Tokyo")
        (stub_path / "timedatectl").write_text("#!/usr/bin/env bash\necho Europe/Paris\n")
        (stub_path / "timedatectl").chmod(0o755)
        out = self.source(stub_path, tmp_path, "echo $TIMEZONE")
        assert out.stdout.strip().endswith("Europe/Paris")
        (stub_path / "timedatectl").write_text("#!/usr/bin/env bash\necho n/a\n")
        out = self.source(stub_path, tmp_path, "echo $TIMEZONE")
        assert out.returncode == 0 and out.stdout.strip().splitlines()[-1] != "n/a"

    def test_saved_settings_carry_the_ha_check_for_auto(self, stub_path, tmp_path):
        out = self.source(stub_path, tmp_path, "save_settings; cat $SETTINGS_FILE")
        assert "[[ -v HA_HOST ]] || HA_HOST=10.0.0.2" in out.stdout
        assert "FLEET" not in out.stdout

    def test_classic_never_writes_fleet_state(self, stub_path, tmp_path):
        out = self.source(stub_path, tmp_path, "mkdir -p $APP_DIR; save_fleet_state")
        assert out.returncode == 0
        assert not (tmp_path / "app/fleet.yaml").exists()
        assert not (tmp_path / "app/fleet.state").exists()

    # ---- the bot's defaults file
    def test_classic_bot_defaults(self, stub_path, tmp_path):
        out = self.source(
            stub_path,
            tmp_path,
            "mkdir -p $APP_DIR; write_bot_defaults; cat $APP_DIR/bot-defaults.env",
        )
        assert out.returncode == 0, out.stderr
        lines = [
            line for line in out.stdout.splitlines() if "=" in line and not line.startswith("#")
        ]
        assert lines == ["HA_HOST=10.0.0.2", "HA_PORT=8123"]

    def test_bot_defaults_in_fleet_mode_carry_the_node_and_operators(self, stub_path, tmp_path):
        path = self.fleet_file(tmp_path)
        body = "mkdir -p $APP_DIR; write_bot_defaults; cat $APP_DIR/bot-defaults.env"
        out = self.source(
            stub_path, tmp_path, body, ["--config", str(path), "--node", "remote-nvr"]
        )
        assert out.returncode == 0, out.stderr
        for line in ("HA_HOST=192.168.10.2", "EDGE_NODE=remote-nvr", "EDGE_OPERATORS=100000001"):
            assert line in out.stdout.splitlines()

    @pytest.mark.parametrize("host", ["", "bad host", "x;rm -rf /", "-x"])
    def test_a_bad_or_empty_ha_host_never_reaches_the_bot(self, stub_path, tmp_path, host):
        body = "mkdir -p $APP_DIR; write_bot_defaults; cat $APP_DIR/bot-defaults.env"
        out = self.source(stub_path, tmp_path, body, HA_HOST=host)
        written = out.stdout.split("# Written by")[-1]  # the file, not the warning before it
        assert "\nHA_HOST=\n" in written and "rm" not in written

    def test_a_changed_default_recreates_the_bot_and_an_unchanged_one_does_not(
        self, stub_path, tmp_path
    ):
        body = (
            "mkdir -p $APP_DIR; TELEGRAM_CHANGED=false; write_bot_defaults; echo first=$TELEGRAM_CHANGED;"
            " TELEGRAM_CHANGED=false; write_bot_defaults; echo again=$TELEGRAM_CHANGED"
        )
        out = self.source(stub_path, tmp_path, body)
        assert "first=true" in out.stdout and "again=false" in out.stdout

    # ---- fleet mode
    def test_settings_come_from_the_nodes_entry(self, stub_path, tmp_path):
        path = self.fleet_file(
            tmp_path, lambda d: d["nodes"]["remote-nvr"].update(options={"mqtt": True})
        )
        body = "echo $FLEET_ACTIVE $INSTALL_MQTT $TIMEZONE $HA_HOST $VICTRON_ADDRESS $EDGE_NODE $EDGE_SITE"
        out = self.source(
            stub_path, tmp_path, body, ["--config", str(path), "--node", "remote-nvr"]
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip().endswith(
            "true true UTC 192.168.10.2 AA:BB:CC:DD:EE:01 remote-nvr remote"
        )

    def test_environment_variables_beat_the_fleet_file(self, stub_path, tmp_path):
        path = self.fleet_file(
            tmp_path, lambda d: d["nodes"]["remote-nvr"].update(options={"mqtt": True})
        )
        out = self.source(
            stub_path,
            tmp_path,
            "echo $INSTALL_MQTT $TIMEZONE $HA_HOST",
            ["--config", str(path), "--node", "remote-nvr"],
            INSTALL_MQTT="false",
            TIMEZONE="Asia/Tokyo",
            HA_HOST="",
        )
        assert out.stdout.strip().endswith("false Asia/Tokyo")

    def test_the_fleet_file_beats_deploy_env(self, stub_path, tmp_path):
        path = self.fleet_file(tmp_path)
        app = tmp_path / "app"
        app.mkdir()
        (app / "deploy.env").write_text("[[ -v TIMEZONE ]] || TIMEZONE=Asia/Tokyo\n")
        body = "echo $TIMEZONE"
        out = self.source(stub_path, tmp_path, body, ["--auto"])
        assert out.stdout.strip().endswith("Asia/Tokyo")  # classic --auto: deploy.env decides
        (app / "fleet.yaml").write_text(path.read_text())
        (app / "fleet.state").write_text("node=remote-nvr\n")
        out = self.source(stub_path, tmp_path, body, ["--auto"])
        assert out.stdout.strip().endswith("UTC")  # fleet mode: the file decides

    def test_role_flag_replaces_the_nodes_roles_for_the_run(self, stub_path, tmp_path):
        path = self.fleet_file(tmp_path)
        body = "echo $INSTALL_HOMEASSISTANT $VICTRON_INSTALL $FLEET_ROLES"
        args = ["--config", str(path), "--node", "remote-nvr", "--role", "nvr,ha"]
        out = self.source(stub_path, tmp_path, body, args)
        assert out.stdout.strip().endswith("true false base,nvr,ha")

    def test_an_invalid_file_changes_nothing(self, tmp_path):
        bad = tmp_path / "bad.yaml"
        bad.write_text("schema_version: 9\n")
        result = self.script(tmp_path, "--config", str(bad), "--node", "n")
        assert result.returncode == 1
        assert (
            "Nothing has been changed" in result.stderr
            and "newer than this release" in result.stderr
        )
        assert not (tmp_path / "app").exists()

    def test_check_needs_no_root_and_changes_nothing(self, tmp_path):
        path = self.fleet_file(tmp_path)
        result = self.script(tmp_path, "--config", str(path), "--node", "remote-nvr", "--check")
        assert result.returncode == 0, result.stderr
        assert "node remote-nvr at site remote" in result.stdout
        assert "HA_HOST=192.168.10.2" in result.stdout
        assert not (tmp_path / "app").exists()

    def test_check_reports_a_file_it_cannot_deploy(self, tmp_path):
        path = self.fleet_file(tmp_path)
        result = self.script(tmp_path, "--config", str(path), "--node", "remote-ha", "--check")
        assert result.returncode == 0 and "not a host" in result.stdout
        result = self.script(tmp_path, "--config", str(path), "--node", "remote-ha")
        assert result.returncode == 1 and "deploy it through its add-on" in result.stderr

    def test_the_example_placeholders_are_not_deployed(self, tmp_path):
        result = self.script(
            tmp_path, "--config", str(REPO / "examples/fleet.minimal.yaml"), "--node", "node-1"
        )
        assert result.returncode == 1 and "replace the <placeholder>" in result.stderr

    @pytest.mark.parametrize(
        "args, message",
        [
            (["--config", "f.yaml"], "--config needs --node"),
            (["--check"], "--check needs --config"),
            (["--auto", "--check"], "cannot be combined with --auto"),
            (["--auto", "--classic"], "cannot be combined with --auto"),
            (["--write-config", "x.yaml", "--uninstall", "--node", "n"], "cannot be combined"),
            (["--bogus"], "Unknown option"),
        ],
    )
    def test_flag_mistakes_are_refused_before_anything_happens(self, tmp_path, args, message):
        result = self.script(tmp_path, *args)
        assert result.returncode == 2, result.stdout + result.stderr
        assert message in result.stderr
        assert not (tmp_path / "app").exists()

    def test_auto_refuses_a_new_config_file(self, tmp_path):
        path = self.fleet_file(tmp_path)
        result = self.script(tmp_path, "--auto", "--config", str(path), "--node", "remote-nvr")
        assert result.returncode == 2 and "uses the fleet file saved" in result.stderr

    def test_usage_lists_the_new_options(self, stub_path, tmp_path):
        out = self.source(stub_path, tmp_path, "usage")
        for flag in ("--config", "--node", "--role", "--check", "--write-config", "--classic"):
            assert flag in out.stdout

    # ---- the saved copy
    def deployed(self, stub_path, tmp_path, path, extra_body="", args=None, **env):
        args = args or ["--config", str(path), "--node", "remote-nvr"]
        body = "mkdir -p $APP_DIR; save_fleet_state; " + extra_body
        return self.source(stub_path, tmp_path, body, args, **env)

    def test_a_successful_deploy_saves_the_file_and_the_node(self, stub_path, tmp_path):
        path = self.fleet_file(tmp_path)
        out = self.deployed(stub_path, tmp_path, path)
        assert out.returncode == 0, out.stderr
        assert (tmp_path / "app/fleet.yaml").read_text() == path.read_text()
        assert (tmp_path / "app/fleet.state").read_text() == "node=remote-nvr\n"

    def test_the_previous_file_is_kept_when_it_changes(self, stub_path, tmp_path):
        first = self.fleet_file(tmp_path, name="a.yaml")
        self.deployed(stub_path, tmp_path, first)
        second = self.fleet_file(
            tmp_path, lambda d: d["fleet"].update(name="renamed"), name="b.yaml"
        )
        self.deployed(stub_path, tmp_path, second)
        assert (tmp_path / "app/fleet.yaml").read_text() == second.read_text()
        assert (tmp_path / "app/fleet.yaml.prev").read_text() == first.read_text()

    def test_role_override_is_saved_for_auto(self, stub_path, tmp_path):
        path = self.fleet_file(tmp_path)
        args = ["--config", str(path), "--node", "remote-nvr", "--role", "nvr,ha"]
        self.deployed(stub_path, tmp_path, path, args=args)
        assert (tmp_path / "app/fleet.state").read_text() == "node=remote-nvr\nroles=nvr,ha\n"
        out = self.source(stub_path, tmp_path, "echo $FLEET_ROLES $FLEET_FROM_SAVED", ["--auto"])
        assert out.stdout.strip().endswith("base,nvr,ha true")

    def test_later_runs_without_flags_use_the_saved_file(self, stub_path, tmp_path):
        path = self.fleet_file(
            tmp_path, lambda d: d["nodes"]["remote-nvr"].update(options={"mqtt": True})
        )
        self.deployed(stub_path, tmp_path, path)
        path.unlink()  # the original is gone; the saved copy is what counts
        out = self.source(stub_path, tmp_path, "echo $FLEET_ACTIVE $FLEET_NODE $INSTALL_MQTT")
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip().endswith("true remote-nvr true")

    def test_classic_leaves_fleet_mode_and_keeps_the_settings(self, stub_path, tmp_path):
        path = self.fleet_file(tmp_path)
        self.deployed(stub_path, tmp_path, path, extra_body="save_settings")
        body = "echo $FLEET_ACTIVE $TIMEZONE; leave_fleet_mode; ls $APP_DIR"
        out = self.source(stub_path, tmp_path, body, ["--classic"])
        assert out.returncode == 0, out.stderr
        assert "false UTC" in out.stdout  # the fleet's zone survives in deploy.env
        assert "fleet.yaml" not in out.stdout.split("Left fleet mode")[-1]
        assert not (tmp_path / "app/fleet.state").exists()
        assert (tmp_path / "app/deploy.env").exists()

    # ---- --write-config
    def test_write_config_end_to_end(self, tmp_path):
        tele = tmp_path / ".telegram"
        tele.write_text(
            "TELEGRAM_BOT_TOKEN=123456789:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
            "TELEGRAM_ALLOWED_IDS=42\nHA_HOST=192.168.5.5\n"
        )
        target = tmp_path / "out.yaml"
        result = self.script(
            tmp_path,
            "--write-config",
            str(target),
            "--node",
            "edge-1",
            TELEGRAM_CREDENTIALS_FILE=str(tele),
            TIMEZONE="Europe/Berlin",
        )
        assert result.returncode == 0, result.stderr
        text = target.read_text()
        assert "AAAAAAAAAA" not in text  # no secret
        data = yaml.safe_load(text)
        assert data["fleet"]["telegram"]["operators"] == [42]
        assert data["nodes"]["edge-1"]["bot_id"] == 123456789
        assert data["nodes"]["home-assistant"]["lan"] == "192.168.5.5"  # .telegram beat the default
        assert data["sites"]["site-1"]["timezone"] == "Europe/Berlin"
        checked = self.script(tmp_path, "--config", str(target), "--node", "edge-1", "--check")
        assert checked.returncode == 0, checked.stderr

    def test_write_config_uses_the_legacy_check_when_nothing_else_is_set(self, tmp_path):
        target = tmp_path / "out.yaml"
        result = self.script(tmp_path, "--write-config", str(target), "--node", "edge-1")
        assert result.returncode == 0, result.stderr
        assert yaml.safe_load(target.read_text())["nodes"]["home-assistant"]["lan"] == "10.0.0.2"

    def test_write_config_does_not_overwrite(self, tmp_path):
        target = tmp_path / "out.yaml"
        target.write_text("mine")
        result = self.script(tmp_path, "--write-config", str(target), "--node", "edge-1")
        assert result.returncode == 1 and target.read_text() == "mine"

    # ---- the Telegram bot's checks
    def test_fleet_operators_stand_in_for_an_empty_id_list(self, stub_path, tmp_path):
        tele = f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_ALLOWED_IDS=\n"
        (tmp_path / ".telegram").write_text(tele)
        out = self.source(
            stub_path,
            tmp_path,
            "prepare_telegram_bot",
            TELEGRAM_CREDENTIALS_FILE=str(tmp_path / ".telegram"),
            EDGE_OPERATORS="7,8",
        )
        assert "using the fleet file's operators (7,8)" in out.stdout
        assert "nobody can use the bot" not in out.stdout

    def test_a_token_for_another_bot_than_the_fleet_file_names_is_a_warning(
        self, stub_path, tmp_path
    ):
        (tmp_path / ".telegram").write_text(
            f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_ALLOWED_IDS=1\n"
        )
        out = self.source(
            stub_path,
            tmp_path,
            "prepare_telegram_bot",
            TELEGRAM_CREDENTIALS_FILE=str(tmp_path / ".telegram"),
            EDGE_BOT_ID="999",
            EDGE_NODE="n",
        )
        assert "gives node n the bot_id 999" in out.stdout


class TestControlPlaneDeploy(FleetHelpers):
    """The host side of the fleet control plane: key, description, compose, image."""

    GOOD = f"TELEGRAM_BOT_TOKEN={BOT_TOKEN}\nTELEGRAM_ALLOWED_IDS=1001\n"

    @pytest.fixture(autouse=True)
    def _no_real_dotfile(self):
        if (REPO / ".telegram").exists():
            pytest.skip("a real .telegram exists in the repo checkout")

    @staticmethod
    def tailscale(stub_path, own="100.64.0.9"):
        (stub_path / "tailscale").write_text(
            "#!/usr/bin/env bash\n"
            f'if [[ "$*" == "ip -4" ]]; then echo {own}; '
            'elif [[ "$1 $2" == "ip -4" ]]; then echo 100.64.0.$((${#3} + 10)); else exit 1; fi\n'
        )
        (stub_path / "tailscale").chmod(0o755)

    def run_fleet(self, stub_path, tmp_path, body, node="remote-nvr", path=None, **env):
        path = path or self.fleet_file(tmp_path)
        env = {
            "SYSTEMD_DIR": str(tmp_path / "systemd"),
            "TELEGRAM_CREDENTIALS_FILE": str(tmp_path / ".telegram"),
            **env,
        }
        (tmp_path / ".telegram").write_text(self.GOOD)
        return self.source(
            stub_path, tmp_path, body, ["--config", str(path), "--node", node], **env
        )

    def test_creates_the_key_once_and_describes_the_fleet(self, stub_path, tmp_path):
        self.tailscale(stub_path)
        body = "prepare_control_plane; echo A=$CONTROL_ACTIVE P=[$CONTROL_PUBLISH]"
        out = self.run_fleet(stub_path, tmp_path, body)
        assert out.returncode == 0, out.stdout + out.stderr
        assert "A=true P=[192.168.10.10 100.64.0.9]" in out.stdout
        app = tmp_path / "app"
        assert stat.S_IMODE((app / "node.key").stat().st_mode) == 0o600
        assert (app / "node.key").read_text().startswith("-----BEGIN PRIVATE KEY-----")
        description = json.loads((app / "bot-status/fleet.json").read_text())
        assert description["node"] == "remote-nvr" and len(description["peers"]) == 3
        assert "node.key" not in json.dumps(description) and "PRIVATE" not in json.dumps(
            description
        )
        # the public key on disk and in the output is the key's public half
        pytest.importorskip("cryptography")
        import base64

        from cryptography.hazmat.primitives import serialization

        key = serialization.load_pem_private_key((app / "node.key").read_bytes(), None)
        raw = key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        assert (app / "node.pub").read_text().strip() == base64.b64encode(raw).decode()
        assert base64.b64encode(raw).decode() in out.stdout
        first = (app / "node.key").read_bytes()
        # second deploy: same key, same description, nothing to restart
        out = self.run_fleet(
            stub_path,
            tmp_path,
            "TELEGRAM_CHANGED=false; prepare_control_plane; echo C=$TELEGRAM_CHANGED",
        )
        assert (app / "node.key").read_bytes() == first
        assert "C=false" in out.stdout

    def test_docker_waits_for_tailscale(self, stub_path, tmp_path):
        self.tailscale(stub_path)
        self.run_fleet(stub_path, tmp_path, "prepare_control_plane")
        dropin = tmp_path / "systemd/docker.service.d/edge-after-tailscale.conf"
        assert "After=tailscaled.service" in dropin.read_text()

    def test_a_changed_fleet_updates_the_description(self, stub_path, tmp_path):
        self.tailscale(stub_path)
        self.run_fleet(stub_path, tmp_path, "prepare_control_plane")
        changed = self.fleet_file(
            tmp_path, lambda d: d["fleet"].update(name="renamed"), name="b.yaml"
        )
        out = self.run_fleet(
            stub_path,
            tmp_path,
            "TELEGRAM_CHANGED=false; prepare_control_plane; echo C=$TELEGRAM_CHANGED",
            path=changed,
        )
        assert "C=true" in out.stdout

    def test_one_node_or_classic_leaves_everything_alone_and_cleans_up(self, stub_path, tmp_path):
        self.tailscale(stub_path)
        self.run_fleet(stub_path, tmp_path, "prepare_control_plane")
        app = tmp_path / "app"
        assert (app / "bot-status/fleet.json").exists()
        # back to classic: the description and the drop-in go, the key stays
        out = self.source(
            stub_path, tmp_path, "prepare_control_plane; echo A=$CONTROL_ACTIVE",
            SYSTEMD_DIR=str(tmp_path / "systemd"),
        )  # fmt: skip
        assert "A=false" in out.stdout
        assert not (app / "bot-status/fleet.json").exists()
        assert not (tmp_path / "systemd/docker.service.d/edge-after-tailscale.conf").exists()
        assert (app / "node.key").exists()

    def test_classic_never_creates_a_key(self, stub_path, tmp_path):
        out = self.source(stub_path, tmp_path, "prepare_control_plane; ls $APP_DIR 2>&1 || true")
        assert out.returncode == 0
        assert (
            not (tmp_path / "app/node.key").exists() and not (tmp_path / "app/bot-state").exists()
        )

    def test_a_single_node_fleet_has_no_control_plane(self, stub_path, tmp_path):
        out = self.source(
            stub_path, tmp_path, "prepare_control_plane; echo A=$CONTROL_ACTIVE $CONTROL_PLANE",
            ["--config", str(REPO / "examples/fleet.minimal.yaml"), "--node", "node-1"],
            EXTERNAL_DRIVE_UUID="x",
        )  # fmt: skip
        # the example's placeholder uuid is refused at deploy time; the point here is the setting
        assert out.returncode != 0 or "A=false false" in out.stdout

    def test_no_address_means_no_control_plane_but_a_working_deploy(self, stub_path, tmp_path):
        self.tailscale(stub_path, own="")
        out = self.run_fleet(
            stub_path, tmp_path, "prepare_control_plane; echo A=$CONTROL_ACTIVE", node="home-server"
        )
        assert out.returncode == 0 and "A=false" in out.stdout
        assert "no fleet control plane on this node" in out.stdout
        assert not (tmp_path / "app/bot-status/fleet.json").exists()

    def test_compose_and_image_for_a_fleet_node(self, stub_path, tmp_path):
        self.tailscale(stub_path)
        out = self.run_fleet(stub_path, tmp_path, "prepare_telegram_bot; create_app_stack")
        assert out.returncode == 0, out.stdout + out.stderr
        app = tmp_path / "app"
        bot = yaml.safe_load((app / "docker-compose.yml").read_text())["services"]["telegram-bot"]
        assert bot["ports"] == ["192.168.10.10:7443:7443", "100.64.0.9:7443:7443"]
        assert "./node.key:/run/edge/node.key:ro" in bot["volumes"]
        assert "./bot-state:/state" in bot["volumes"]
        assert "--build-arg WITH_CRYPTO=true" in (stub_path / "log").read_text()
        assert (app / "telegram-bot/controlplane.py").is_file()
        assert (app / "bot-state").is_dir()
        assert stat.S_IMODE((app / "bot-state").stat().st_mode) == 0o700

    def test_compose_and_image_for_a_classic_node_are_what_they_were(self, stub_path, tmp_path):
        (tmp_path / ".telegram").write_text(self.GOOD)
        out = self.source(
            stub_path, tmp_path, "prepare_telegram_bot; create_app_stack",
            TELEGRAM_CREDENTIALS_FILE=str(tmp_path / ".telegram"),
        )  # fmt: skip
        assert out.returncode == 0, out.stdout + out.stderr
        app = tmp_path / "app"
        bot = yaml.safe_load((app / "docker-compose.yml").read_text())["services"]["telegram-bot"]
        assert "ports" not in bot
        assert not any("node.key" in v or "bot-state" in v for v in bot["volumes"])
        log_text = (stub_path / "log").read_text()
        assert "WITH_CRYPTO" not in log_text
        assert f"docker build -q -t edge-telegram-bot:local {app}/telegram-bot" in log_text

    def test_the_summary_tells_the_operator_what_to_do_with_the_key(self, stub_path, tmp_path):
        self.tailscale(stub_path)
        body = "prepare_control_plane; show_summary 2>&1 | sed -n '/Fleet:/,/shows who/p'"
        out = self.run_fleet(stub_path, tmp_path, body)
        assert "public key: " in out.stdout and "nodes.remote-nvr.public_key" in out.stdout
        assert "/fleet in Telegram" in out.stdout

    def test_the_image_installs_the_signing_library_only_when_asked(self):
        text = (REPO / "telegram-bot/Dockerfile").read_text()
        assert "ARG WITH_CRYPTO=false" in text
        assert 'if [ "$WITH_CRYPTO" = "true" ]; then pip install' in text


# --------------------------------------------------------------------------
# Job processor control plane (INSTALL_PROCESSOR=true)
# --------------------------------------------------------------------------


class TestProcessor:
    IMAGE = "ghcr.io/realsystem/processor-control-plane:sha-abc1234"

    def run(self, stub_path, tmp_path, tailscale_ip="100.64.0.7", body=None, **env):
        ts = stub_path / "tailscale"
        ts.write_text(
            f'#!/usr/bin/env bash\n[[ "$*" == "ip -4" ]] && echo "{tailscale_ip}"\nexit 0\n'
        )
        ts.chmod(0o755)
        full_env = {
            "EDGE_SERVER_DIR": str(tmp_path / "app"),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "SYSTEMD_DIR": str(tmp_path / "systemd"),
            "INSTALL_PROCESSOR": "true",
            "PROCESSOR_IMAGE": self.IMAGE,
            **env,
        }
        script = body or 'mkdir -p "$APP_DIR"\nprepare_processor\ncreate_app_stack'
        result = run_sourced("deploy-edge-server.sh", script, stub_path, full_env)
        assert result.returncode == 0, result.stdout + result.stderr
        return tmp_path / "app", result

    def compose(self, app):
        return yaml.safe_load((app / "docker-compose.yml").read_text())["services"]

    def test_processor_published_on_the_tailscale_address_only(self, stub_path, tmp_path):
        app, _ = self.run(stub_path, tmp_path)
        p = self.compose(app)["processor"]
        assert p["image"] == self.IMAGE
        assert p["ports"] == ["100.64.0.7:8090:8080"]
        assert p["read_only"] is True and p["cap_drop"] == ["ALL"]
        assert "WORKER_AUTH=signature" in p["environment"] and "ENV=production" in p["environment"]
        assert p["volumes"] == ["./processor:/data"]
        dropin = tmp_path / "systemd" / "docker.service.d" / "edge-after-tailscale.conf"
        assert "After=tailscaled.service" in dropin.read_text()

    def test_secrets_are_made_once_and_private(self, stub_path, tmp_path):
        app, _ = self.run(stub_path, tmp_path)
        secrets = app / ".processor"
        first = secrets.read_text()
        assert oct(secrets.stat().st_mode & 0o777) == "0o600"
        values = dict(line.split("=", 1) for line in first.splitlines() if "=" in line)
        assert set(values) == {"SESSION_SECRET", "WORKER_TOKEN", "ADMIN_PASSWORD"}
        assert len(values["SESSION_SECRET"]) == 64 and len(values["WORKER_TOKEN"]) == 64
        self.run(stub_path, tmp_path)
        assert secrets.read_text() == first  # a redeploy keeps them

    def test_bot_gets_the_url_and_a_key_file(self, stub_path, tmp_path):
        app, _ = self.run(stub_path, tmp_path, INSTALL_TELEGRAM_BOT="true")
        b = self.compose(app)["telegram-bot"]
        assert "PROCESSOR_URL=http://processor:8080" in b["environment"]
        assert "PROCESSOR_API_KEY_FILE=/run/edge/processor.key" in b["environment"]
        assert "./processor-bot.key:/run/edge/processor.key:ro" in b["volumes"]
        assert (app / "processor-bot.key").exists()

    def test_bind_override_and_port(self, stub_path, tmp_path):
        app, _ = self.run(stub_path, tmp_path, PROCESSOR_BIND="10.0.0.5", PROCESSOR_PORT="9000")
        assert self.compose(app)["processor"]["ports"] == ["10.0.0.5:9000:8080"]
        assert not (tmp_path / "systemd" / "docker.service.d").exists()

    @pytest.mark.parametrize(
        "env,why",
        [
            (
                {"PROCESSOR_IMAGE": "ghcr.io/realsystem/processor-control-plane:__PROCESSOR_TAG__"},
                "No processor image pinned",
            ),
            ({"__no_tailscale": "1"}, "No Tailscale address yet"),
            ({"INSTALL_PROCESSOR": "false"}, ""),
        ],
    )
    def test_not_installed(self, stub_path, tmp_path, env, why):
        ip = "" if env.pop("__no_tailscale", None) else "100.64.0.7"
        app, result = self.run(stub_path, tmp_path, tailscale_ip=ip, **env)
        assert "processor" not in self.compose(app)
        assert why in result.stdout

    def test_health_check_watches_the_processor(self, stub_path, tmp_path):
        script = (
            f"export UNIT_DIR={tmp_path}\n"
            'mkdir -p "$APP_DIR"\nprepare_processor\n'
            'eval "$(declare -f create_systemd_service '
            "| sed 's|/etc/systemd/system|'$UNIT_DIR'|g')\"\n"
            "create_systemd_service\n"
        )
        app, _ = self.run(stub_path, tmp_path, body=script)
        assert "CONTAINERS=(frigate processor)" in (app / "health-check.sh").read_text()

    def test_settings_are_saved_for_auto(self, stub_path, tmp_path):
        app, _ = self.run(stub_path, tmp_path, body='mkdir -p "$APP_DIR"\nsave_settings')
        saved = (app / "deploy.env").read_text()
        assert "INSTALL_PROCESSOR=true" in saved and f"PROCESSOR_IMAGE={self.IMAGE}" in saved


# --------------------------------------------------------------------------
# lib/os.sh: Ubuntu and Debian
# --------------------------------------------------------------------------

UBUNTU_RELEASE = """PRETTY_NAME="Ubuntu 24.04.1 LTS"
NAME="Ubuntu"
VERSION_ID="24.04"
VERSION_CODENAME=noble
ID=ubuntu
ID_LIKE=debian
UBUNTU_CODENAME=noble
"""
# OpenMediaVault 7 keeps Debian's os-release
DEBIAN_RELEASE = """PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"
NAME="Debian GNU/Linux"
VERSION_ID="12"
VERSION="12 (bookworm)"
VERSION_CODENAME=bookworm
ID=debian
"""
FEDORA_RELEASE = 'NAME="Fedora Linux"\nVERSION_ID=40\nID=fedora\nPRETTY_NAME="Fedora Linux 40"\n'


class TestOsLibrary:
    def run(self, stub_path, tmp_path, release, body):
        f = tmp_path / "os-release"
        f.write_text(release)
        return run_sourced("deploy-edge-server.sh", body, stub_path, {"OS_RELEASE_FILE": str(f)})

    def test_ubuntu(self, stub_path, tmp_path):
        r = self.run(
            stub_path,
            tmp_path,
            UBUNTU_RELEASE,
            'os_require; echo "family=$OS_FAMILY codename=$OS_CODENAME"; os_docker_repo_url;'
            " os_archive_url; os_extra_packages; os_unattended_origins",
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "family=ubuntu codename=noble" in r.stdout
        assert "https://download.docker.com/linux/ubuntu\n" in r.stdout
        assert "https://archive.ubuntu.com" in r.stdout
        assert "apt-transport-https" in r.stdout
        assert '"${distro_id}ESM:${distro_codename}-infra-security";' in r.stdout

    def test_debian_and_openmediavault(self, stub_path, tmp_path):
        r = self.run(
            stub_path,
            tmp_path,
            DEBIAN_RELEASE,
            'os_require; echo "family=$OS_FAMILY codename=$OS_CODENAME"; os_docker_repo_url;'
            ' os_archive_url; echo "extra=[$(os_extra_packages)]"; os_unattended_origins',
        )
        assert r.returncode == 0, r.stdout + r.stderr
        assert "family=debian codename=bookworm" in r.stdout
        assert "https://download.docker.com/linux/debian\n" in r.stdout
        assert "https://deb.debian.org" in r.stdout
        assert "extra=[]" in r.stdout
        assert "Origins-Pattern" in r.stdout and "label=Debian-Security" in r.stdout
        assert "ESM" not in r.stdout  # Ubuntu Pro origins do not exist on Debian

    def test_unsupported_system_stops(self, stub_path, tmp_path):
        r = self.run(stub_path, tmp_path, FEDORA_RELEASE, "os_require; echo not-reached")
        assert r.returncode == 1
        assert "Unsupported system: Fedora Linux 40" in r.stdout
        assert "not-reached" not in r.stdout

    def test_missing_codename_stops(self, stub_path, tmp_path):
        release = DEBIAN_RELEASE.replace("VERSION_CODENAME=bookworm\n", "")
        r = self.run(stub_path, tmp_path, release, "os_require; echo not-reached")
        assert r.returncode == 1 and "codename" in r.stdout

    def test_install_packages_uses_the_distribution_list(self, stub_path, tmp_path):
        # apt-get logs its arguments; the unattended-upgrades file goes to a temp dir
        apt = stub_path / "apt-get"
        apt.write_text('#!/usr/bin/env bash\necho "apt-get $*" >> "$STUB_LOG"\n')
        apt.chmod(0o755)
        etc = tmp_path / "apt.conf.d"
        etc.mkdir()
        body = f"APT_CONF_DIR={etc}\ninstall_packages"
        r = self.run(stub_path, tmp_path, DEBIAN_RELEASE, body)
        assert r.returncode == 0, r.stdout + r.stderr
        log = (stub_path / "log").read_text()
        assert "smartmontools" in log and "apt-transport-https" not in log
        conf = (etc / "50unattended-upgrades").read_text()
        assert conf.startswith("Unattended-Upgrade::Origins-Pattern {")
        assert 'Unattended-Upgrade::Automatic-Reboot "false";' in conf


# --------------------------------------------------------------------------
# lib/host.sh: laptop or server
# --------------------------------------------------------------------------


class TestHostType:
    @pytest.fixture
    def hw(self, tmp_path):
        """A fake /sys: no battery, chassis type 3 (desktop), a logind.conf to edit."""
        power = tmp_path / "power_supply"
        power.mkdir()
        (power / "AC").mkdir()
        chassis = tmp_path / "chassis_type"
        chassis.write_text("3\n")
        logind = tmp_path / "logind.conf"
        logind.write_text("[Login]\n#HandleLidSwitch=suspend\n")
        return {
            "POWER_SUPPLY_DIR": str(power),
            "DMI_CHASSIS_FILE": str(chassis),
            "LOGIND_CONF": str(logind),
        }

    def run(self, stub_path, hw, body, input=None, **env):
        prelude = (
            f"source {REPO / 'deploy-edge-server.sh'}\n"
            'log() { printf \'%s\\n\' "$*"; }; info() { log "$@"; }; warn() { log "$@"; }\n'
            'error() { log "$@"; }\n'
        )
        full_env = {"PATH": f"{stub_path}:{os.environ['PATH']}", "STUB_LOG": str(stub_path / "log")}
        full_env.update(hw)
        full_env.update(env)
        return run_bash(prelude + body, env=full_env, input=input)

    def test_detects_server_and_laptop(self, stub_path, hw, tmp_path):
        assert self.run(stub_path, hw, "detect_host_type").stdout.strip() == "server"
        (tmp_path / "chassis_type").write_text("10\n")  # notebook
        assert self.run(stub_path, hw, "detect_host_type").stdout.strip() == "laptop"
        (tmp_path / "chassis_type").write_text("3\n")
        (tmp_path / "power_supply" / "BAT0").mkdir()  # a desktop chassis with a battery
        assert self.run(stub_path, hw, "detect_host_type").stdout.strip() == "laptop"

    def test_batch_takes_the_detected_type(self, stub_path, hw):
        r = self.run(stub_path, hw, 'resolve_host_type; echo "type=$HOST_TYPE"', BATCH_MODE="true")
        assert "type=server" in r.stdout

    def test_setting_wins_and_is_checked(self, stub_path, hw):
        r = self.run(stub_path, hw, 'resolve_host_type; echo "type=$HOST_TYPE"', HOST_TYPE="laptop")
        assert "type=laptop" in r.stdout
        bad = self.run(stub_path, hw, "resolve_host_type", HOST_TYPE="desktop")
        assert bad.returncode == 1 and "must be 'laptop' or 'server'" in bad.stdout

    def test_manual_run_asks(self, stub_path, hw):
        body = 'resolve_host_type; echo "type=$HOST_TYPE"'
        assert "type=laptop" in self.run(stub_path, hw, body, input="laptop\n").stdout
        # a wrong answer is asked again; Enter takes the detected type
        again = self.run(stub_path, hw, body, input="maybe\n\n")
        assert "Please answer laptop or server." in again.stdout and "type=server" in again.stdout
        # no terminal at all: the detected type, no endless loop
        assert "type=server" in self.run(stub_path, hw, body, input="").stdout

    def test_server_power_settings_are_left_alone(self, stub_path, hw, tmp_path):
        before = (tmp_path / "logind.conf").read_text()
        r = self.run(stub_path, hw, "configure_system", HOST_TYPE="server", TIMEZONE="UTC")
        assert r.returncode == 0, r.stdout + r.stderr
        assert (tmp_path / "logind.conf").read_text() == before
        log = stub_path / "log"
        assert not log.exists() or "mask" not in log.read_text()
        assert "left as they are" in r.stdout

    def test_laptop_lid_and_sleep_are_configured(self, stub_path, hw, tmp_path):
        r = self.run(stub_path, hw, "configure_system", HOST_TYPE="laptop", TIMEZONE="UTC")
        assert r.returncode == 0, r.stdout + r.stderr
        conf = (tmp_path / "logind.conf").read_text()
        assert "HandleLidSwitch=ignore" in conf and "HandleLidSwitchDocked=ignore" in conf
        assert (tmp_path / "logind.conf.orig").exists()
        assert "systemctl mask sleep.target" in (stub_path / "log").read_text()

    def test_power_loss_monitor_is_not_offered_on_a_server(self, stub_path, hw, tmp_path):
        (tmp_path / "power_supply" / "BAT0").mkdir()  # even with a battery (a UPS-backed NAS, say)
        r = self.run(stub_path, hw, "install_nut_power", input="y\n", HOST_TYPE="server")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "skipping power loss monitor" in r.stdout
        assert "Install power loss monitor?" not in r.stdout

    def test_host_type_is_saved_for_auto(self, stub_path, hw, tmp_path):
        app = tmp_path / "app"
        r = self.run(stub_path, hw, "save_settings", HOST_TYPE="server", EDGE_SERVER_DIR=str(app))
        assert r.returncode == 0, r.stdout + r.stderr
        assert "HOST_TYPE=server" in (app / "deploy.env").read_text()

    def test_preflight_asks_before_changing_anything(self):
        text = deploy_text()
        body = text[text.index("preflight_checks() {") :]
        assert body.index("os_require") < body.index("resolve_host_type") < body.index("read -rp")


# --------------------------------------------------------------------------
# lib/platform.sh: OpenMediaVault (what is left to OMV)
# --------------------------------------------------------------------------


class TestOpenMediaVault:
    FSTAB = "UUID=aaaa / ext4 defaults 0 1\n"

    @pytest.fixture
    def omv(self, stub_path, tmp_path):
        """An OMV machine in a temp dir: OMV's config file, and stubs that log what they are asked."""
        (tmp_path / "omv-config.xml").write_text("<config/>")
        (tmp_path / "os-release").write_text(DEBIAN_RELEASE)
        (tmp_path / "fstab").write_text(self.FSTAB)
        (tmp_path / "apt.conf.d").mkdir()
        (tmp_path / "units").mkdir()
        for name in ("ufw", "timedatectl", "mount", "blkid", "apt-get", "iptables"):
            stub = stub_path / name
            stub.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "$STUB_LOG"\nexit 0\n')
            stub.chmod(0o755)
        return {
            "OMV_CONFIG_FILE": str(tmp_path / "omv-config.xml"),
            "OS_RELEASE_FILE": str(tmp_path / "os-release"),
            "FSTAB_FILE": str(tmp_path / "fstab"),
            "APT_CONF_DIR": str(tmp_path / "apt.conf.d"),
            "SYSTEMD_DIR": str(tmp_path / "units"),
            "EDGE_SERVER_DIR": str(tmp_path / "app"),
            "EDGE_STORAGE_DIR": str(tmp_path / "storage"),
            "LOCAL_SUBNET": "10.0.0.0/24",
            "HOST_TYPE": "server",
            "TIMEZONE": "UTC",
            "BATCH_MODE": "true",
        }

    def run(self, stub_path, env, body, input=None):
        prelude = (
            f"source {REPO / 'deploy-edge-server.sh'}\n"
            'log() { printf \'%s\\n\' "$*"; }; info() { log "$@"; }; warn() { log "$@"; }\n'
            'error() { log "$@"; }; success() { log "$@"; }\n'
        )
        full_env = {"PATH": f"{stub_path}:{os.environ['PATH']}", "STUB_LOG": str(stub_path / "log")}
        full_env.update(env)
        return run_bash(prelude + body, env=full_env, input=input)

    def log(self, stub_path):
        f = stub_path / "log"
        return f.read_text() if f.exists() else ""

    # ---- detection ----

    def test_detection_and_override(self, stub_path, omv, tmp_path):
        assert self.run(stub_path, omv, "host_platform").stdout.strip() == "omv"
        no_omv = {**omv, "OMV_CONFIG_FILE": str(tmp_path / "missing.xml")}
        assert self.run(stub_path, no_omv, "host_platform").stdout.strip() == "generic"
        # an override wins in both directions
        assert (
            self.run(stub_path, {**omv, "HOST_PLATFORM": "generic"}, "host_platform").stdout.strip()
            == "generic"
        )
        assert (
            self.run(stub_path, {**no_omv, "HOST_PLATFORM": "omv"}, "host_platform").stdout.strip()
            == "omv"
        )

    def test_invalid_platform_is_refused(self, stub_path, omv):
        r = self.run(stub_path, {**omv, "HOST_PLATFORM": "nas"}, "check_platform; echo not-reached")
        assert r.returncode == 1 and "must be 'omv' or 'generic'" in r.stdout
        assert "not-reached" not in r.stdout

    def test_docker_must_exist_on_omv(self, stub_path, omv):
        # command -v docker fails, whatever is installed where the test runs
        no_docker = (
            'command() { [[ "$1 $2" == \'-v docker\' ]] && return 1; builtin command "$@"; }\n'
        )
        r = self.run(stub_path, omv, no_docker + "check_platform; echo not-reached")
        assert r.returncode == 1 and "omv-extras" in r.stdout and "not-reached" not in r.stdout
        # plain Debian installs Docker itself, so nothing is required
        r = self.run(
            stub_path, {**omv, "HOST_PLATFORM": "generic"}, no_docker + "check_platform; echo ok"
        )
        assert r.returncode == 0 and "ok" in r.stdout
        # with Docker there (the stub), OMV passes
        r = self.run(stub_path, omv, "check_platform; echo ok")
        assert r.returncode == 0 and "OpenMediaVault detected" in r.stdout and "ok" in r.stdout

    # ---- firewall ----

    def test_no_ufw_on_omv(self, stub_path, omv):
        r = self.run(stub_path, omv, "configure_firewall")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "ufw" not in self.log(stub_path)
        assert "port 8971" in r.stdout and "OMV" in r.stdout  # says what is left to the user

    def test_ufw_is_still_set_up_on_plain_debian(self, stub_path, omv):
        r = self.run(stub_path, {**omv, "HOST_PLATFORM": "generic"}, "configure_firewall")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "ufw --force enable" in self.log(stub_path)

    def test_no_docker_rule_and_no_subnet_needed_on_omv(self, stub_path, omv, tmp_path):
        # no usable network at all: the firewall is the only thing that needs the subnet
        env = {**omv, "LOCAL_SUBNET": "", "STUB_IP_LINK": "fail", "STUB_IP_DEFAULT": ""}
        r = self.run(stub_path, env, "install_host_helpers")
        assert r.returncode == 0, r.stdout + r.stderr
        assert not (tmp_path / "app" / "docker-firewall.sh").exists()
        assert not (tmp_path / "units" / "edge-docker-firewall.service").exists()
        assert "edge-docker-firewall" not in self.log(stub_path)
        assert "iptables" not in self.log(stub_path)
        # the rest of the helpers are still installed
        assert (tmp_path / "units" / "edge-docker-clean.timer").exists()
        assert "systemctl enable --now edge-docker-clean.timer" in self.log(stub_path)

    def test_docker_rule_is_installed_on_plain_debian(self, stub_path, omv, tmp_path):
        r = self.run(stub_path, {**omv, "HOST_PLATFORM": "generic"}, "install_host_helpers")
        assert r.returncode == 0, r.stdout + r.stderr
        assert (tmp_path / "app" / "docker-firewall.sh").exists()
        assert "systemctl restart edge-docker-firewall.service" in self.log(stub_path)

    def test_stack_unit_does_not_wait_for_the_missing_firewall_unit(self, stub_path, omv, tmp_path):
        body = (
            f"export UNIT_DIR={tmp_path}/units\n"
            'mkdir -p "$APP_DIR"\n'
            "eval \"$(declare -f create_systemd_service | sed 's|/etc/systemd/system|'$UNIT_DIR'|g')\"\n"
            "create_systemd_service\n"
        )
        assert self.run(stub_path, omv, body).returncode == 0
        unit = (tmp_path / "units" / "edge-server.service").read_text()
        assert "edge-docker-firewall" not in unit
        assert "After=network-online.target docker.service\n" in unit
        assert "Wants=network-online.target\n" in unit
        # unchanged elsewhere
        r = self.run(stub_path, {**omv, "HOST_PLATFORM": "generic"}, body)
        assert r.returncode == 0
        unit = (tmp_path / "units" / "edge-server.service").read_text()
        assert "After=network-online.target docker.service edge-docker-firewall.service\n" in unit
        assert "Wants=network-online.target edge-docker-firewall.service\n" in unit

    # ---- packages, updates, time zone ----

    def test_no_ufw_or_unattended_upgrades_on_omv(self, stub_path, omv, tmp_path):
        r = self.run(stub_path, omv, "install_packages")
        assert r.returncode == 0, r.stdout + r.stderr
        log = self.log(stub_path)
        assert "smartmontools" in log  # the rest is installed
        assert "ufw" not in log and "unattended-upgrades" not in log
        assert (
            list((tmp_path / "apt.conf.d").iterdir()) == []
        )  # OMV's Update Management is untouched
        assert "enable unattended-upgrades" not in log

    def test_ufw_and_unattended_upgrades_on_plain_debian(self, stub_path, omv, tmp_path):
        r = self.run(stub_path, {**omv, "HOST_PLATFORM": "generic"}, "install_packages")
        assert r.returncode == 0, r.stdout + r.stderr
        log = self.log(stub_path)
        assert "ufw" in log and "unattended-upgrades" in log
        assert (tmp_path / "apt.conf.d" / "50unattended-upgrades").exists()
        assert (tmp_path / "apt.conf.d" / "20auto-upgrades").exists()

    def test_time_zone_is_left_to_omv(self, stub_path, omv):
        r = self.run(stub_path, omv, "configure_system")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "timedatectl" not in self.log(stub_path)
        r = self.run(stub_path, {**omv, "HOST_PLATFORM": "generic"}, "configure_system")
        assert "timedatectl set-timezone UTC" in self.log(stub_path)

    # ---- storage ----

    def test_no_fstab_entry_or_mount_on_omv(self, stub_path, omv, tmp_path):
        env = {**omv, "EXTERNAL_DRIVE_UUID": "1234-ABCD"}
        r = self.run(stub_path, env, "configure_storage")
        assert r.returncode == 0, r.stdout + r.stderr
        assert (tmp_path / "fstab").read_text() == self.FSTAB
        log = self.log(stub_path)
        assert "blkid" not in log and "mount" not in log
        assert (tmp_path / "storage" / "frigate" / "recordings").is_dir()

    def test_fstab_entry_is_still_added_on_plain_debian(self, stub_path, omv, tmp_path):
        env = {**omv, "HOST_PLATFORM": "generic", "EXTERNAL_DRIVE_UUID": "1234-ABCD"}
        r = self.run(stub_path, env, "configure_storage")
        assert r.returncode == 0, r.stdout + r.stderr
        fstab = (tmp_path / "fstab").read_text()
        assert fstab.startswith(self.FSTAB) and f"UUID=1234-ABCD {tmp_path}/storage auto" in fstab

    def test_storage_folder_is_asked_on_omv(self, stub_path, omv):
        env = {k: v for k, v in omv.items() if k not in ("EDGE_STORAGE_DIR", "BATCH_MODE")}
        body = 'choose_omv_storage; echo "storage=$STORAGE_MOUNT"'
        r = self.run(stub_path, env, body, input="/srv/dev-disk-by-uuid-abc/frigate/\n")
        assert "storage=/srv/dev-disk-by-uuid-abc/frigate" in r.stdout
        assert "Recordings: /srv/dev-disk-by-uuid-abc/frigate/frigate" in r.stdout
        # a relative path is asked again
        r = self.run(stub_path, env, body, input="mnt/x\n/srv/dev-disk-by-uuid-abc/nvr\n")
        assert "absolute path" in r.stdout and "storage=/srv/dev-disk-by-uuid-abc/nvr" in r.stdout
        # Enter keeps the default, with a warning: that is the system disk
        r = self.run(stub_path, env, body, input="\n")
        assert "storage=/mnt/storage" in r.stdout and "fill the system disk" in r.stdout
        # no terminal: the default, no endless loop
        assert "storage=/mnt/storage" in self.run(stub_path, env, body, input="").stdout

    def test_storage_folder_is_not_asked_when_set_or_in_batch(self, stub_path, omv):
        body = 'choose_omv_storage; echo "storage=$STORAGE_MOUNT"'
        # EDGE_STORAGE_DIR set (also what deploy.env restores for --auto)
        env = {**omv, "EDGE_STORAGE_DIR": "/srv/dev-disk-by-uuid-abc/nvr", "BATCH_MODE": "false"}
        r = self.run(stub_path, env, body, input="/elsewhere\n")
        assert (
            "storage=/srv/dev-disk-by-uuid-abc/nvr" in r.stdout
            and "Folder for recordings" not in r.stdout
        )
        env = {k: v for k, v in omv.items() if k != "EDGE_STORAGE_DIR"}  # batch, nothing set
        r = self.run(stub_path, env, body, input="/elsewhere\n")
        assert "storage=/mnt/storage" in r.stdout and "Folder for recordings" not in r.stdout

    def test_storage_folder_of_the_last_deploy_is_kept(self, stub_path, omv, tmp_path):
        # a manual re-deploy without EDGE_STORAGE_DIR must not fall back to /mnt/storage
        saved = tmp_path / "deploy.env"
        saved.write_text(
            "[[ -v EDGE_STORAGE_DIR ]] || EDGE_STORAGE_DIR=/srv/dev-disk-by-uuid-abc/frigate\n"
        )
        env = {k: v for k, v in omv.items() if k != "EDGE_STORAGE_DIR"}  # batch, nothing set
        body = 'choose_omv_storage; echo "storage=$STORAGE_MOUNT"'
        r = self.run(stub_path, {**env, "EDGE_SERVER_DIR": str(tmp_path)}, body)
        assert "storage=/srv/dev-disk-by-uuid-abc/frigate" in r.stdout, r.stdout + r.stderr
        assert "from the last deploy" in r.stdout and "fill the system disk" not in r.stdout
        # an explicit EDGE_STORAGE_DIR still wins
        r = self.run(
            stub_path,
            {
                **env,
                "EDGE_SERVER_DIR": str(tmp_path),
                "EDGE_STORAGE_DIR": "/srv/dev-disk-by-uuid-x/n",
            },
            body,
        )
        assert "storage=/srv/dev-disk-by-uuid-x/n" in r.stdout

    def test_drive_uuid_is_ignored_with_a_warning_on_omv(self, stub_path, omv):
        r = self.run(stub_path, {**omv, "EXTERNAL_DRIVE_UUID": "1234-ABCD"}, "choose_omv_storage")
        assert "EXTERNAL_DRIVE_UUID is ignored on OpenMediaVault" in r.stdout

    # ---- the order of the steps, the summary, what is saved ----

    def test_preflight_and_deploy_order(self):
        text = deploy_text()
        pre = text[text.index("preflight_checks() {") :]
        assert (
            pre.index("os_require") < pre.index("check_platform") < pre.index("resolve_host_type")
        )
        assert pre.index("choose_omv_storage") < pre.index("Enter UUID for external storage drive")
        body = text[text.index("run_deploy() {") : text.index("main() {")]
        assert "platform_is_omv || resolve_local_subnet" in body
        assert body.index("platform_is_omv || resolve_local_subnet") < body.index(
            "configure_system"
        )

    def test_summary_lists_what_was_left_to_omv(self, stub_path, omv):
        r = self.run(stub_path, omv, "show_summary")
        assert "OpenMediaVault: left to OMV" in r.stdout
        r = self.run(stub_path, {**omv, "HOST_PLATFORM": "generic"}, "show_summary")
        assert "left to OMV" not in r.stdout

    def test_platform_setting_is_saved_for_auto(self, stub_path, omv, tmp_path):
        r = self.run(stub_path, {**omv, "HOST_PLATFORM": "generic"}, "save_settings")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "HOST_PLATFORM=generic" in (tmp_path / "app" / "deploy.env").read_text()

    # ---- initial-setup.sh keeps its own copy of the detection ----

    def test_initial_setup_detects_like_the_deploy(self, stub_path, omv, tmp_path):
        setup = (REPO / "initial-setup.sh").read_text()
        func = setup[
            setup.index("is_omv() {") : setup.index("\n}\n", setup.index("is_omv() {")) + 3
        ]
        for env in (
            omv,
            {**omv, "OMV_CONFIG_FILE": str(tmp_path / "missing.xml")},
            {**omv, "HOST_PLATFORM": "generic"},
            {**omv, "OMV_CONFIG_FILE": str(tmp_path / "missing.xml"), "HOST_PLATFORM": "omv"},
        ):
            expected = self.run(
                stub_path, env, "platform_is_omv && echo omv || echo generic"
            ).stdout.strip()
            got = run_bash(
                'HOST_PLATFORM="${HOST_PLATFORM:-}"\n'
                'OMV_CONFIG_FILE="${OMV_CONFIG_FILE}"\n'
                + func
                + "is_omv && echo omv || echo generic",
                env=env,
            ).stdout.strip()
            assert got == expected, env

    def test_initial_setup_skips_ip_and_formatting_on_omv(self):
        setup = (REPO / "initial-setup.sh").read_text()
        ip = setup[setup.index('configure_ip="n"') :]
        assert ip.index("if is_omv; then") < ip.index('read -rp "Configure static IP?')
        fmt = setup[setup.index('format_drive="n"') :]
        assert fmt.index("if is_omv; then") < fmt.index('read -rp "Format external drive')


# --------------------------------------------------------------------------
# Camera passwords that --sync of #99/#100 moved to files go back into config.yml
# --------------------------------------------------------------------------


class TestRestoreCameraPasswords:
    CONFIG = (
        "cameras:\n  yard:\n    ffmpeg:\n      inputs:\n"
        '        - path: "rtsp://a{{b:{FRIGATE_CAM_10_0_0_4}@10.0.0.4:554/main"\n'
        "        - path: rtsp://admin:{FRIGATE_CAM_10_0_0_5}@10.0.0.5:554/main\n"
        "        - path: 'rtsp://admin:{FRIGATE_CAM_10_0_0_6}@10.0.0.6:554/main'\n"
        "        - path: rtsp://admin:{FRIGATE_RTSP_PASSWORD}@10.0.0.7:554/main\n"
    )

    def run(self, tmp_path, files):
        (tmp_path / "frigate").mkdir()
        cfg = tmp_path / "frigate" / "config.yml"
        cfg.write_text(self.CONFIG)
        folder = tmp_path / "frigate-secrets"
        folder.mkdir()
        for name, text in files.items():
            (folder / name).write_text(text)
        script = (
            'info() { echo "$*"; }; fatal() { echo "$*" >&2; exit 1; }; . lib/frigate.sh; '
            f'APP_DIR={tmp_path}; restore_camera_passwords "{cfg}"'
        )
        return run_bash(f"set -euo pipefail; {script}"), cfg, folder

    def test_puts_them_back_and_removes_the_files(self, tmp_path):
        files = {
            "FRIGATE_CAM_10_0_0_4": 'a"b\\{c}',
            "FRIGATE_CAM_10_0_0_5": "p@s#{x}",
            "FRIGATE_CAM_10_0_0_6": "it's",
        }
        result, cfg, folder = self.run(tmp_path, files)
        assert result.returncode == 0, result.stderr
        paths = [
            i["path"]
            for i in yaml.safe_load(cfg.read_text())["cameras"]["yard"]["ffmpeg"]["inputs"]
        ]
        assert paths == [
            'rtsp://a{{b:a"b\\{{c}}@10.0.0.4:554/main',
            "rtsp://admin:p@s#{{x}}@10.0.0.5:554/main",
            "rtsp://admin:it's@10.0.0.6:554/main",
            "rtsp://admin:{FRIGATE_RTSP_PASSWORD}@10.0.0.7:554/main",
        ]
        assert cfg.stat().st_mode & 0o777 == 0o600
        assert not folder.exists()
        assert "p@s" not in result.stdout + result.stderr

    def test_a_missing_file_stops_the_deploy_and_changes_nothing(self, tmp_path):
        result, cfg, folder = self.run(tmp_path, {"FRIGATE_CAM_10_0_0_4": "one"})
        assert result.returncode == 1 and "nothing changed" in result.stderr
        assert cfg.read_text() == self.CONFIG
        assert (folder / "FRIGATE_CAM_10_0_0_4").exists()
