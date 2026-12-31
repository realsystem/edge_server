"""The Ansible roles (ansible/collection/roles): their settings and their read-only checks."""

from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
ROLES = REPO / "ansible" / "collection" / "roles"
COMPONENTS = {
    "frigate": "edge_server_frigate",
    "homeassistant": "edge_server_homeassistant",
    "mqtt": "edge_server_mqtt",
    "telegram_bot": "edge_server_telegram",
}
SECRETS = {"MQTT_PASS", "VICTRON_KEY"}  # put together in the host role, never in a fact

# Settings without an option, on purpose
NO_OPTION = {
    "DRI_DEVICE",  # a hook for tests
    "HOST_PLATFORM",  # OpenMediaVault is refused
    "FRIGATE_SHARE",
    "FRIGATE_SHARE_CLIENT",
    "REDEPLOY_REPO",  # only for --auto, which is off
    "HEARTBEAT_URL_KEY",  # the role writes a file with one URL
    "DEPLOY_PROFILE",
    "BMC_HW_WATCHDOG",
    "BMC_SER2NET",
    "BMC_SERIAL_DEVICE",
    "BMC_SERIAL_LISTEN",
}


def load(name):
    return yaml.safe_load((ROLES / name).read_text())


def run(script, question, *args):
    return subprocess.run(
        [sys.executable, "-I", str(ROLES / script), *args],
        input=json.dumps(question),
        capture_output=True,
        text=True,
        timeout=60,
    )


class TestSettings:
    def test_every_saved_setting_is_passed_or_left_out_on_purpose(self):
        text = (REPO / "lib" / "settings.sh").read_text()
        saved = set(re.search(r"SAVED_SETTINGS=\((.*?)\)", text, re.S)[1].split())
        given = set(load("host/vars/main.yml")["edge_server__host_settings"]) | SECRETS
        for role, prefix in COMPONENTS.items():
            theirs = set(load(f"{role}/vars/main.yml")[f"{prefix}__settings"])
            assert not theirs & given, "a setting belongs to one role"
            given |= theirs
        assert saved - given - NO_OPTION == set()
        assert not given & NO_OPTION

    @pytest.mark.parametrize("role", ["host", *COMPONENTS])
    def test_defaults_and_specs_agree(self, role):
        specs = load(f"{role}/meta/argument_specs.yml")["argument_specs"]
        assert set(specs) == {"main", "validate", "verify"}
        options = specs["main"]["options"]
        assert specs["validate"]["options"] == specs["verify"]["options"] == options
        prefix = COMPONENTS.get(role, "edge_server")
        assert all(name.startswith(prefix + "_") for name in options)
        given = {name: o["default"] for name, o in options.items() if not o.get("required")}
        assert given == load(f"{role}/defaults/main.yml")
        for entry in ("main", "validate", "verify"):
            assert (ROLES / role / "tasks" / f"{entry}.yml").exists()
        assert (ROLES / role / "README.md").exists()

    def test_secrets_are_marked_and_in_no_fact(self):
        secret, facts = set(), ""
        for role in ("host", *COMPONENTS):
            options = load(f"{role}/meta/argument_specs.yml")["argument_specs"]["main"]["options"]
            secret |= {name for name, o in options.items() if o.get("no_log")}
            if role in COMPONENTS:
                facts += str(load(f"{role}/vars/main.yml")[f"{COMPONENTS[role]}__settings"])
        wanted = "mqtt_pass telegram_bot_token telegram_owner_totp_secret telegram_extra"
        wanted += " tailscale_auth_key heartbeat_url victron_key"
        assert secret == {f"edge_server_{name}" for name in wanted.split()}
        assert not [name for name in secret if name in facts]


class TestTakeover:
    def ask(self, tmp_path, settings, telegram=()):
        r = run(
            "host/files/takeover.py",
            {
                "app_dir": str(tmp_path),
                "settings": settings,
                "containers": [],
                "telegram": telegram,
            },
        )
        assert r.returncode == 0, r.stderr
        return r.stdout.splitlines()

    def saved(self, tmp_path, **settings):
        lines = [f"[[ -v {k} ]] || {k}={v}" for k, v in settings.items()]
        (tmp_path / "deploy.env").write_text("\n".join(lines) + "\n")

    def test_nothing_to_lose(self, tmp_path):
        assert self.ask(tmp_path, {"MQTT_USER": "a"}) == []
        self.saved(tmp_path, MQTT_USER="a", HOST_TYPE="server", FRIGATE_DETECTOR="", OTHER="x")
        new = {"MQTT_USER": "a", "HOST_TYPE": "", "FRIGATE_DETECTOR": "cpu"}
        assert self.ask(tmp_path, new) == []

    def test_differences_without_secret_values(self, tmp_path):
        self.saved(
            tmp_path,
            MQTT_PASS="old-secret",
            INSTALL_MQTT="true",
            FRIGATE_RECORD_DAYS="''",
            FIREWALL_ALLOW="192.0.2.7:1\\ 192.0.2.8:2/udp",
        )
        new = {"MQTT_PASS": "new-secret", "INSTALL_MQTT": "false", "FRIGATE_RECORD_DAYS": "3"}
        got = self.ask(tmp_path, {**new, "FIREWALL_ALLOW": "192.0.2.7:1/tcp"})
        assert got == [
            "FIREWALL_ALLOW loses 192.0.2.8:2/udp",
            "FRIGATE_RECORD_DAYS is '14' now and would become '3'",
            "MQTT_PASS is another one than now",
        ]

    def test_glances_that_ran_by_itself(self, tmp_path):
        (tmp_path / "docker-compose.yml").write_text("services:\n  glances:\n    image: x\n")
        assert "Glances runs now" in self.ask(tmp_path, {})[0]

    def test_lines_of_telegram_by_name(self, tmp_path):
        text = "# note\nTELEGRAM_BOT_TOKEN=t\nREBOOT_TOTP_SECRET=s\nALERT_TEMP_C=hidden\nEMPTY=\n"
        (tmp_path / ".telegram").write_text(text)
        known = ["TELEGRAM_BOT_TOKEN", "OWNER_TOTP_SECRET"]
        assert self.ask(tmp_path, {}, known) == [".telegram has ALERT_TEMP_C, which would be lost"]


class Broker(threading.Thread):
    """Answers CONNECT the way ``accept`` (user, password -> bool) says."""

    def __init__(self, accept):
        super().__init__(daemon=True)
        self.accept, self.s = accept, socket.create_server(("127.0.0.1", 0))

    def run(self):
        while True:
            c, _ = self.s.accept()
            with c:
                data = c.recv(4096)
                body = data[2:]
                flags, rest, fields = body[7], body[10:], []
                while rest:
                    n = int.from_bytes(rest[:2], "big")
                    fields.append(rest[2 : 2 + n].decode())
                    rest = rest[2 + n :]
                login = fields[1:] if flags & 0xC0 else [None, None]
                c.sendall(bytes([0x20, 2, 0, 0 if self.accept(*login) else 5]))


class TestMqttLogin:
    @pytest.mark.parametrize(
        "accept,says",
        [
            (lambda u, p: (u, p) == ("lab", "pä:ss"), None),
            (lambda u, p: False, "refuses the configured account"),
            (lambda u, p: u is not None, "accepts a WRONG password"),
            (lambda u, p: u is None or p == "pä:ss", "WITHOUT an account"),
        ],
    )
    def test_verdicts(self, accept, says):
        broker = Broker(accept)
        broker.start()
        port = broker.s.getsockname()[1]
        question = {"host": "127.0.0.1", "port": port, "user": "lab", "password": "pä:ss"}
        r = run("mqtt/files/mqtt_login.py", question)
        assert (r.returncode == 0) is (says is None)
        assert says is None or says in r.stderr
        assert "pä:ss" not in r.stdout + r.stderr

    def test_nobody_there(self):
        r = run(
            "mqtt/files/mqtt_login.py",
            {"host": "127.0.0.1", "port": 1, "user": "a", "password": "b"},
        )
        assert r.returncode == 1 and "no answer" in r.stderr


def test_state_file_directions(tmp_path):
    """Missing is a first run; damaged is unknown, and said so (autonomy ADR-021)."""
    state = tmp_path / "state.json"
    args = [str(state), str(tmp_path), str(tmp_path / "unfinished"), str(tmp_path)]

    def read():
        r = run("host/files/state.py", {}, *args)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    assert read()["unreadable"] is False and read()["state"] == {}
    good = {"version": "a", "salt": "b", "components": {}, "compose": "d", "settings": {}}
    state.write_text(json.dumps(good))
    assert read()["state"] == good
    for bad in ("{", "[]", "{}", json.dumps({**good, "settings": None})):
        state.write_text(bad)
        assert read()["unreadable"] is True and read()["state"] == {}


class TestInstalledComponents:
    """preflight.py: what a host has, so that no component goes because its role was forgotten."""

    def ask(self, tmp_path):
        q = {
            "app_dir": str(tmp_path),
            "state_files": [str(tmp_path / "state.json"), str(tmp_path / "unfinished")],
            "checkout": str(tmp_path / "none"),
            "timezone": "",
        }
        # as root on Ubuntu or Debian only: here just the part after the checks
        script = (ROLES / "host/files/preflight.py").read_text()
        start, checks = script.index("problems = []"), script.index("if os.geteuid()")
        parts = script[:start] + script[start:checks] + script[script.index("SERVICES = ") :]
        r = subprocess.run(
            [sys.executable, "-I", "-c", parts], input=json.dumps(q), capture_output=True, text=True
        )
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)

    def test_from_the_compose_file_and_the_state(self, tmp_path):
        assert self.ask(tmp_path)["components"] == []
        services = "services:\n  mosquitto:\n    image: x\n  telegram-bot:\n    image: y\n"
        (tmp_path / "docker-compose.yml").write_text(services)
        got = self.ask(tmp_path)
        assert got == {"takeover": True, "components": ["mqtt", "telegram_bot"]}
        state = {"components": {"host": {}, "frigate": {}}}
        (tmp_path / "state.json").write_text(json.dumps(state))
        got = self.ask(tmp_path)
        assert got == {"takeover": False, "components": ["frigate", "mqtt", "telegram_bot"]}


class TestGetMe:
    TOKEN = "123456789:" + "A" * 35

    @pytest.mark.parametrize(
        "code,body,says",
        [
            (200, {"ok": True, "result": {"username": "lab_bot"}}, None),
            (401, {"ok": False}, "does not know this token"),
            (502, {}, "error 502"),
        ],
    )
    def test_verdicts(self, code, body, says):
        asked = []

        class Api(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {
            "TELEGRAM_BOT_TOKEN": self.TOKEN,
            "TELEGRAM_API_URL": f"http://127.0.0.1:{server.server_port}",
            "REDEPLOY_ENABLED": "false",
        }
        r = self.run(env)
        server.shutdown()
        assert asked == [f"/bot{self.TOKEN}/getMe"]  # and no message
        assert (r.returncode == 0) is (says is None)
        assert (says or "@lab_bot") in r.stdout + r.stderr
        assert self.TOKEN not in r.stdout + r.stderr

    def run(self, env):
        script = str(ROLES / "telegram_bot/files/get_me.py")
        return subprocess.run(
            [sys.executable, "-I", script], env=env, capture_output=True, text=True, timeout=60
        )

    def test_nobody_there_and_redeploy_left_on(self):
        env = {"TELEGRAM_BOT_TOKEN": self.TOKEN, "TELEGRAM_API_URL": "http://127.0.0.1:1"}
        r = self.run({**env, "REDEPLOY_ENABLED": "false"})
        assert r.returncode == 1 and "no answer" in r.stderr and self.TOKEN not in r.stderr
        r = self.run(env)
        assert r.returncode == 1 and "/redeploy" in r.stderr
