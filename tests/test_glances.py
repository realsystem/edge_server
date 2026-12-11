"""Glances for Home Assistant's built-in Glances integration (lib/glances.sh, lib/stack.sh).

No Docker here: `docker` is a stub on PATH that logs its calls and answers `inspect` from the test.
"""

import configparser
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

HA = "203.0.113.5"  # a Home Assistant address that was configured, not the classic default

DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$STUB_LOG"
if [[ "$1" == "inspect" ]]; then
    case "$*" in
        *Health.Status*) echo "${GLANCES_HEALTH:-healthy}"; exit 0 ;;
        *com.docker.compose.service*)
            [[ -n "${GLANCES_EXISTS:-}" ]] || exit 1
            echo "${GLANCES_SERVICE_LABEL:-}"; exit 0 ;;
    esac
fi
exit 0
"""


@pytest.fixture
def box(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {"docker": DOCKER, "sleep": "#!/usr/bin/env bash\nexit 0\n"}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "log").write_text("")
    return tmp_path


def sh(box, body, **env):
    full = {
        "PATH": f"{box / 'bin'}:{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", "/tmp"),
        "STUB_LOG": str(box / "log"),
        "EDGE_SERVER_DIR": str(box / "app"),
        "EDGE_STORAGE_DIR": str(box / "storage"),
        "DRI_DEVICE": str(box / "no-gpu"),
        "TIMEZONE": "Europe/Berlin",
    }
    full.update({k: str(v) for k, v in env.items()})
    # GLANCES_ACTIVE is computed by the deploy, so a test sets it after the script is loaded
    active = full.pop("GLANCES_ACTIVE", None)
    prelude = (
        f"source {shlex.quote(str(REPO / 'deploy-edge-server.sh'))}\n"
        "log() { printf '%s\\n' \"$*\"; }\n"
        "info() { printf '%s\\n' \"$*\"; }; warn() { printf '%s\\n' \"$*\"; }\n"
        "success() { printf '%s\\n' \"$*\"; }; error() { printf '%s\\n' \"$*\"; }\n"
    )
    if active is not None:
        prelude += f"GLANCES_ACTIVE={active}\n"
    return subprocess.run(
        [BASH, "-c", prelude + body], capture_output=True, text=True, env=full, timeout=60
    )


def stack(box, **env):
    r = sh(box, "create_app_stack", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    compose = yaml.safe_load((box / "app" / "docker-compose.yml").read_text())
    return compose, r


def glances(box, **env):
    compose, r = stack(box, INSTALL_GLANCES="true", **env)
    return compose["services"]["glances"], r


def calls(box):
    return (box / "log").read_text()


def pinned_image():
    text = (REPO / "lib" / "config.sh").read_text()
    return re.search(r'^GLANCES_DEFAULT_IMAGE="([^"]+)"', text, re.M).group(1)


class TestWhetherItRuns:
    def test_a_classic_deploy_is_unchanged(self, box):
        compose, _ = stack(box)
        assert "glances" not in compose["services"]
        assert not (box / "app" / "glances").exists()

    def test_the_classic_default_ha_address_is_not_a_configured_one(self, box):
        legacy = re.search(
            r'^LEGACY_HA_HOST="([^"]+)"', (REPO / "lib" / "config.sh").read_text(), re.M
        )
        compose, _ = stack(box, INSTALL_GLANCES="auto", HA_HOST=legacy.group(1))
        assert "glances" not in compose["services"]

    def test_auto_follows_a_configured_home_assistant(self, box):
        compose, r = stack(box, HA_HOST=HA)
        assert "glances" in compose["services"]
        assert "Glances on port 61208" in r.stdout

    def test_auto_is_off_when_the_ha_check_is_switched_off(self, box):
        compose, _ = stack(box, HA_HOST="")
        assert "glances" not in compose["services"]

    def test_true_and_false(self, box):
        assert "glances" in stack(box, INSTALL_GLANCES="true")[0]["services"]
        assert "glances" not in stack(box, INSTALL_GLANCES="false", HA_HOST=HA)[0]["services"]

    def test_an_unknown_value_warns_and_means_auto(self, box):
        compose, r = stack(box, INSTALL_GLANCES="yes", HA_HOST=HA)
        assert "INSTALL_GLANCES must be auto, true or false" in r.stdout
        assert "glances" in compose["services"]

    def test_turning_it_off_removes_the_service_but_keeps_the_config(self, box):
        stack(box, INSTALL_GLANCES="true")
        compose, r = stack(box, INSTALL_GLANCES="false")
        assert "glances" not in compose["services"]
        assert "container is removed, its config stays" in r.stdout
        assert (box / "app" / "glances" / "glances.conf").exists()
        # compose up --remove-orphans is what removes the container
        text = (REPO / "lib" / "services.sh").read_text()
        assert "docker compose up -d --remove-orphans" in text[text.index("start_services() {") :]

    def test_other_services_are_untouched(self, box):
        base, _ = stack(box)
        with_glances, _ = stack(box, INSTALL_GLANCES="true")
        for name, service in base["services"].items():
            assert with_glances["services"][name] == service


class TestComposeBlock:
    def test_image_is_pinned_to_glances_4(self, box):
        svc, _ = glances(box)
        assert svc["image"] == pinned_image()
        assert re.fullmatch(r"nicolargo/glances:4\.\d+\.\d+-full", svc["image"])

    def test_the_pin_is_in_one_place(self):
        hits = [
            p.name for p in (REPO / "lib").glob("*.sh") if re.search(r"glances:\d", p.read_text())
        ]
        assert hits == ["config.sh"]

    @pytest.mark.parametrize(
        "image",
        [
            "nicolargo/glances:latest",
            "nicolargo/glances:5.0.0-full",
            "nicolargo/glances",
            "x y:4.5",
        ],
    )
    def test_anything_but_a_4x_tag_falls_back_with_a_warning(self, box, image):
        svc, r = glances(box, GLANCES_IMAGE=image)
        assert svc["image"] == pinned_image()
        assert "is not a Glances 4.x tag" in r.stdout

    def test_another_4x_tag_is_accepted(self, box):
        svc, _ = glances(box, GLANCES_IMAGE="nicolargo/glances:4.4.1-full")
        assert svc["image"] == "nicolargo/glances:4.4.1-full"

    def test_no_docker_socket_no_host_pid_no_privileges(self, box):
        svc, _ = glances(box)
        text = (box / "app" / "docker-compose.yml").read_text()
        glances_text = text[text.index("  glances:") : text.index("networks:")]
        assert "docker.sock" not in glances_text
        for key in (
            "privileged",
            "pid",
            "cap_add",
            "devices",
            "network_mode",
            "ipc",
            "userns_mode",
        ):
            assert key not in svc
        assert svc["cap_drop"] == ["ALL"]
        assert svc["security_opt"] == ["no-new-privileges:true"]
        assert svc["read_only"] is True
        assert svc["mem_limit"] == "256m"

    def test_the_host_is_visible_read_only_and_the_config_is_mounted_read_only(self, box):
        svc, _ = glances(box)
        assert "/:/rootfs:ro" in svc["volumes"]
        assert "/etc/os-release:/etc/os-release:ro" in svc["volumes"]
        assert "./glances/glances.conf:/etc/glances/glances.conf:ro" in svc["volumes"]
        assert all(v.endswith(":ro") for v in svc["volumes"])

    def test_rest_api_only_without_the_web_ui(self, box):
        svc, _ = glances(box)
        opt = next(e for e in svc["environment"] if e.startswith("GLANCES_OPT=")).split("=", 1)[1]
        assert "-w" in opt.split() and "--disable-webui" in opt
        assert "-C /etc/glances/glances.conf" in opt

    def test_published_port_not_host_networking(self, box):
        svc, _ = glances(box)
        assert svc["ports"] == ["61208:61208"]
        assert "network_mode" not in svc
        # on the stack's own network, like the others (the name HA's old container used)
        compose = yaml.safe_load((box / "app" / "docker-compose.yml").read_text())
        assert compose["networks"]["default"]["name"] == "edge-server"

    def test_same_logging_restart_and_name_as_the_hand_made_one(self, box):
        svc, _ = glances(box)
        assert svc["container_name"] == "glances"
        assert svc["restart"] == "unless-stopped"
        assert svc["logging"]["options"] == {"max-size": "10m", "max-file": "3"}

    def test_healthcheck_asks_the_v4_status_endpoint_only(self, box):
        svc, _ = glances(box)
        test = svc["healthcheck"]["test"]
        assert test[0] == "CMD-SHELL" and "/api/4/status" in test[1]
        assert "/api/4/cpu" not in test[1]  # the first CPU sample is 0.0, not a failure

    def test_time_zone_and_host_name(self, box):
        svc, _ = glances(box, GLANCES_HOSTNAME="nvr-1")
        assert "TZ=Europe/Berlin" in svc["environment"]
        assert svc["hostname"] == "nvr-1"

    def test_host_name_defaults_to_this_machines_and_bad_ones_are_replaced(self, box):
        svc, _ = glances(box)
        assert svc["hostname"] and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", svc["hostname"])
        svc, r = glances(box, GLANCES_HOSTNAME="bad name; x")
        assert svc["hostname"] == "edge-node" and "not a plain host name" in r.stdout

    def test_port_can_change_and_bad_ones_are_refused(self, box):
        svc, _ = glances(box, GLANCES_PORT="61300")
        assert svc["ports"] == ["61300:61208"]
        svc, r = glances(box, GLANCES_PORT="80; rm")
        assert svc["ports"] == ["61208:61208"] and "is not a port" in r.stdout

    def test_compose_has_no_leftover_placeholders(self, box):
        glances(box)
        assert "__" not in (box / "app" / "docker-compose.yml").read_text()


class TestFirewall:
    """The published port is covered by the Docker rule that already exists: no change to it."""

    def test_the_rule_covers_every_published_port_and_names_none(self, box):
        (box / "app").mkdir()
        (box / "units").mkdir()
        r = sh(
            box,
            "install_docker_firewall_helper",
            LOCAL_SUBNET="203.0.113.0/24",
            SYSTEMD_DIR=box / "units",
        )
        assert r.returncode == 0, r.stdout + r.stderr
        script = (box / "app" / "docker-firewall.sh").read_text()
        assert "61208" not in script and "--dport" not in script
        assert 'iptables -w -A "$CHAIN" -s "$LOCAL_SUBNET" -j RETURN' in script
        assert 'iptables -w -A "$CHAIN" -i tailscale0 -j RETURN' in script
        assert 'iptables -w -A "$CHAIN" -j DROP' in script

    def test_glances_goes_through_that_rule_not_around_it(self, box):
        svc, _ = glances(box)
        assert svc.get("network_mode") != "host" and svc["ports"]


class TestConfigFile:
    def conf(self, box):
        path = box / "app" / "glances" / "glances.conf"
        parser = configparser.ConfigParser()
        parser.read_string(path.read_text())
        return path, parser

    def test_template_has_the_rules_the_integration_needs(self, box):
        glances(box)
        path, conf = self.conf(box)
        assert conf["global"]["check_update"] == "false"
        assert conf["fs"]["hide"] == "/etc/.*,/usr/.*,/rootfs/boot.*,/rootfs/snap/.*"
        assert conf["diskio"]["hide"] == "loop.*"
        assert conf["network"]["hide"] == "lo"
        assert oct(path.stat().st_mode & 0o777) == "0o644"
        assert oct((box / "app" / "glances").stat().st_mode & 0o777) == "0o755"

    def test_not_written_when_glances_is_off(self, box):
        stack(box)
        assert not (box / "app" / "glances").exists()

    def test_rerun_is_idempotent(self, box):
        glances(box)
        path = box / "app" / "glances" / "glances.conf"
        first = (path.read_text(), path.stat().st_mtime_ns)
        glances(box)
        assert (path.read_text(), path.stat().st_mtime_ns) == first or path.read_text() == first[0]
        assert not (path.parent / "glances.conf.new").exists()

    def test_an_edited_file_is_kept_and_the_template_goes_next_to_it(self, box):
        glances(box)
        path = box / "app" / "glances" / "glances.conf"
        path.write_text("[global]\ncheck_update=false\n[fs]\nhide=/mnt/extra.*\n")
        _, r = glances(box)
        assert "hide=/mnt/extra.*" in path.read_text()
        new = path.parent / "glances.conf.new"
        assert "hide=loop.*" in new.read_text()
        assert "Kept your edited" in r.stdout

    def test_back_to_the_template_removes_the_stale_new_file(self, box):
        glances(box)
        path = box / "app" / "glances" / "glances.conf"
        original = path.read_text()
        path.write_text("# mine\n")
        glances(box)
        assert (path.parent / "glances.conf.new").exists()
        path.write_text(original)
        glances(box)
        assert not (path.parent / "glances.conf.new").exists()

    def test_a_directory_docker_made_in_its_place_is_replaced(self, box):
        (box / "app" / "glances" / "glances.conf").mkdir(parents=True)
        glances(box)
        assert (box / "app" / "glances" / "glances.conf").is_file()


class TestMigration:
    def migrate(self, box, **env):
        return sh(box, "migrate_handmade_glances", **env)

    def test_a_hand_made_container_is_replaced(self, box):
        r = self.migrate(box, GLANCES_ACTIVE="true", GLANCES_EXISTS="1", GLANCES_SERVICE_LABEL="")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "docker rm -f glances" in calls(box)
        assert "exists outside docker compose" in r.stdout

    def test_a_compose_managed_one_is_left_to_compose(self, box):
        self.migrate(
            box, GLANCES_ACTIVE="true", GLANCES_EXISTS="1", GLANCES_SERVICE_LABEL="glances"
        )
        assert "docker rm" not in calls(box)

    def test_nothing_to_replace(self, box):
        r = self.migrate(box, GLANCES_ACTIVE="true")
        assert r.returncode == 0 and "docker rm" not in calls(box) and r.stdout == ""

    def test_when_glances_is_off_a_hand_made_container_is_not_touched(self, box):
        self.migrate(box, GLANCES_ACTIVE="false", GLANCES_EXISTS="1")
        assert calls(box) == ""

    def test_a_failed_removal_warns_and_does_not_stop(self, box):
        (box / "bin" / "docker").write_text(
            "#!/usr/bin/env bash\n"
            '[[ "$1" == inspect ]] && { echo; exit 0; }\n'
            '[[ "$1" == rm ]] && exit 1\nexit 0\n'
        )
        r = self.migrate(box, GLANCES_ACTIVE="true")
        assert r.returncode == 0 and "Could not remove the hand-made glances" in r.stdout

    def test_it_runs_after_the_pull_and_before_compose_up(self):
        text = (REPO / "lib" / "services.sh").read_text()
        body = text[text.index("start_services() {") :]
        pull = body.index("docker compose pull")
        migrate = body.index("migrate_handmade_glances")
        up = body.index("docker compose up -d --remove-orphans")
        assert pull < migrate < up < body.index("glances_wait_healthy")


class TestHealthMessage:
    def test_healthy(self, box):
        r = sh(box, "glances_wait_healthy", GLANCES_ACTIVE="true", GLANCES_PORT="61208")
        assert "Glances is up on port 61208" in r.stdout

    def test_not_healthy_warns_with_the_remedy_and_does_not_stop(self, box):
        r = sh(
            box,
            "glances_wait_healthy",
            GLANCES_ACTIVE="true",
            GLANCES_PORT="61208",
            GLANCES_HEALTH="unhealthy",
        )
        assert r.returncode == 0
        assert "not healthy yet (unhealthy)" in r.stdout and "read_only: true" in r.stdout

    def test_silent_when_off(self, box):
        r = sh(box, "glances_wait_healthy", GLANCES_ACTIVE="false")
        assert r.stdout == "" and calls(box) == ""


class TestSummaryAndSettings:
    def test_summary_tells_how_to_add_it_to_home_assistant(self, box):
        (box / "bin" / "hostname").write_text("#!/usr/bin/env bash\necho 203.0.113.20\n")
        (box / "bin" / "hostname").chmod(0o755)
        r = sh(box, "show_summary", GLANCES_ACTIVE="true", GLANCES_PORT="61208")
        assert (
            "HA: Settings > Devices & services > Add > Glances, host 203.0.113.20, "
            "port 61208, no SSL" in r.stdout
        )
        r = sh(box, "show_summary", GLANCES_ACTIVE="false")
        assert "Glances" not in r.stdout

    def test_the_health_check_watches_the_container(self, box):
        r = sh(box, "GLANCES_ACTIVE=true; stack_containers")
        assert "glances" in r.stdout.split()
        r = sh(box, "stack_containers")
        assert "glances" not in r.stdout.split()

    def test_settings_saved_for_auto_but_not_the_image_pin(self, box):
        r = sh(
            box,
            "save_settings; cat $SETTINGS_FILE",
            INSTALL_GLANCES="true",
            GLANCES_PORT="61209",
            GLANCES_IMAGE="nicolargo/glances:4.4.1-full",
        )
        assert "INSTALL_GLANCES=true" in r.stdout and "GLANCES_PORT=61209" in r.stdout
        assert "GLANCES_IMAGE" not in r.stdout  # a new pin must reach saved nodes

    def test_deploy_loads_the_library_before_the_stack_needs_it(self):
        text = (REPO / "deploy-edge-server.sh").read_text()
        libs = text[text.index("for _lib in") : text.index("unset _lib")]
        assert libs.index("stack") < libs.index("glances") < libs.index("services")
