"""Tests for tools/camera_discovery.py against a fake ONVIF camera."""

import base64
import datetime as dt
import hashlib
import io
import logging
import socket
import stat
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

import camera_discovery as cd

USER, PASSWORD = "admin", "p@ss:w/rd {x}"
CLOCK_OFFSET = 3600  # camera clock runs an hour ahead (common in the field)
WRONG_IP = "10.99.99.99"  # cameras often report an internal address


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _find(el, name):
    return next((e for e in el.iter() if _local(e.tag) == name), None)


class FakeCamera:
    """Minimal ONVIF device + media service with WS-Security digest auth."""

    def __init__(self, http_basic=False, fail_status=400, profiles=None, manufacturer="Reolink"):
        self.http_basic = http_basic
        self.fail_status = fail_status
        self.manufacturer = manufacturer
        self.profiles = profiles or [
            ("000", "mainStream", 3840, 2160),
            ("001", "subStream", 640, 360),
        ]
        self.requests = []
        camera = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                camera.requests.append(body)
                status, payload, headers = camera.handle(body, self.headers)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/soap+xml")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def xaddr(self):
        return f"http://127.0.0.1:{self.port}/onvif/device_service"

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def now(self):
        return dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=CLOCK_OFFSET)

    @staticmethod
    def envelope(inner):
        return (
            '<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"'
            ' xmlns:tds="http://www.onvif.org/ver10/device/wsdl"'
            ' xmlns:trt="http://www.onvif.org/ver10/media/wsdl"'
            ' xmlns:tt="http://www.onvif.org/ver10/schema">'
            f"<s:Body>{inner}</s:Body></s:Envelope>"
        ).encode()

    def fault(self):
        return (
            self.fail_status,
            self.envelope(
                "<s:Fault><s:Code><s:Value>s:Sender</s:Value><s:Subcode>"
                "<s:Value>ter:NotAuthorized</s:Value></s:Subcode></s:Code>"
                "<s:Reason><s:Text>Sender not Authorized</s:Text></s:Reason></s:Fault>"
            ),
            {},
        )

    def authorized(self, root, headers):
        if self.http_basic:
            expected = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
            return headers.get("Authorization") == expected
        token = _find(root, "UsernameToken")
        if token is None:
            return False
        nonce = base64.b64decode(_find(token, "Nonce").text)
        created = _find(token, "Created").text
        expected = base64.b64encode(
            hashlib.sha1(nonce + created.encode() + PASSWORD.encode()).digest()
        ).decode()
        when = dt.datetime.strptime(created, "%Y-%m-%dT%H:%M:%S.000Z").replace(
            tzinfo=dt.timezone.utc
        )
        fresh = abs((when - self.now()).total_seconds()) < 300
        return (
            _find(token, "Username").text == USER
            and _find(token, "Password").text == expected
            and fresh
        )

    def handle(self, body, headers):
        root = ET.fromstring(body)
        action = _local(next(iter(_find(root, "Body"))).tag)
        if action == "GetSystemDateAndTime":
            n = self.now()
            return (
                200,
                self.envelope(
                    "<tds:GetSystemDateAndTimeResponse><tds:SystemDateAndTime><tt:UTCDateTime>"
                    f"<tt:Date><tt:Year>{n.year}</tt:Year><tt:Month>{n.month}</tt:Month>"
                    f"<tt:Day>{n.day}</tt:Day></tt:Date><tt:Time><tt:Hour>{n.hour}</tt:Hour>"
                    f"<tt:Minute>{n.minute}</tt:Minute><tt:Second>{n.second}</tt:Second></tt:Time>"
                    "</tt:UTCDateTime></tds:SystemDateAndTime></tds:GetSystemDateAndTimeResponse>"
                ),
                {},
            )
        if not self.authorized(root, headers):
            if self.http_basic:
                return 401, b"", {"WWW-Authenticate": 'Basic realm="cam"'}
            return self.fault()
        if action == "GetDeviceInformation":
            return (
                200,
                self.envelope(
                    "<tds:GetDeviceInformationResponse>"
                    f"<tds:Manufacturer>{self.manufacturer}</tds:Manufacturer>"
                    "<tds:Model>RLC-810A</tds:Model><tds:SerialNumber>SN123</tds:SerialNumber>"
                    "</tds:GetDeviceInformationResponse>"
                ),
                {},
            )
        if action == "GetCapabilities":
            return (
                200,
                self.envelope(
                    "<tds:GetCapabilitiesResponse><tds:Capabilities><tt:Media>"
                    f"<tt:XAddr>http://{WRONG_IP}:{self.port}/onvif/media</tt:XAddr>"
                    "</tt:Media></tds:Capabilities></tds:GetCapabilitiesResponse>"
                ),
                {},
            )
        if action == "GetProfiles":
            profiles = "".join(
                f'<trt:Profiles token="{t}"><tt:Name>{n}</tt:Name><tt:VideoEncoderConfiguration>'
                f"<tt:Encoding>H264</tt:Encoding><tt:Resolution><tt:Width>{w}</tt:Width>"
                f"<tt:Height>{h}</tt:Height></tt:Resolution></tt:VideoEncoderConfiguration>"
                "</trt:Profiles>"
                for t, n, w, h in self.profiles
            )
            return (
                200,
                self.envelope(f"<trt:GetProfilesResponse>{profiles}</trt:GetProfilesResponse>"),
                {},
            )
        if action == "GetStreamUri":
            token = _find(root, "ProfileToken").text
            path = "h264Preview_01_main" if token == "000" else "h264Preview_01_sub"
            return (
                200,
                self.envelope(
                    "<trt:GetStreamUriResponse><trt:MediaUri>"
                    f"<tt:Uri>rtsp://{WRONG_IP}:554/{path}</tt:Uri>"
                    "</trt:MediaUri></trt:GetStreamUriResponse>"
                ),
                {},
            )
        return (
            500,
            self.envelope("<s:Fault><s:Reason><s:Text>unknown</s:Text></s:Reason></s:Fault>"),
            {},
        )


@pytest.fixture
def camera():
    cam = FakeCamera()
    yield cam
    cam.close()


CREDS = [cd.Credential("admin", "wrong"), cd.Credential(USER, PASSWORD)]


# --------------------------------------------------------------------- ONVIF


class TestProbeCamera:
    def test_success_tries_credentials_in_order(self, camera):
        cam = cd.probe_camera(camera.xaddr, CREDS)
        assert cam.ok, cam.error
        assert cam.credential.password == PASSWORD
        assert (cam.manufacturer, cam.model, cam.serial) == ("Reolink", "RLC-810A", "SN123")
        assert [(s.width, s.height) for s in cam.streams] == [(3840, 2160), (640, 360)]
        # wrong IP from the camera replaced with the address we reached it on
        assert cam.streams[0].uri == "rtsp://127.0.0.1:554/h264Preview_01_main"

    def test_clock_offset_is_used(self, camera):
        client = cd.OnvifClient(camera.xaddr, CREDS[1])
        client.sync_time()
        assert abs(client.time_offset - CLOCK_OFFSET) < 5

    def test_without_clock_sync_login_fails(self, camera, monkeypatch):
        monkeypatch.setattr(cd.OnvifClient, "sync_time", lambda self: None)
        cam = cd.probe_camera(camera.xaddr, CREDS)
        assert not cam.ok and "login rejected" in cam.error

    def test_all_credentials_rejected(self, camera):
        cam = cd.probe_camera(camera.xaddr, [cd.Credential("admin", "nope")])
        assert not cam.ok
        assert "login rejected" in cam.error

    @pytest.mark.parametrize("status", [400, 500])
    def test_auth_fault_any_status(self, status):
        cam_server = FakeCamera(fail_status=status)
        try:
            cam = cd.probe_camera(cam_server.xaddr, CREDS)
            assert cam.ok, cam.error
        finally:
            cam_server.close()

    def test_http_basic_auth_camera(self):
        cam_server = FakeCamera(http_basic=True)
        try:
            cam = cd.probe_camera(cam_server.xaddr, CREDS)
            assert cam.ok, cam.error
        finally:
            cam_server.close()

    def test_unreachable_camera(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        cam = cd.probe_camera(f"http://127.0.0.1:{port}/onvif/device_service", CREDS, timeout=1)
        assert not cam.ok and "no response" in cam.error

    def test_single_profile_camera(self):
        cam_server = FakeCamera(profiles=[("000", "main", 1920, 1080)])
        try:
            cam = cd.probe_camera(cam_server.xaddr, CREDS)
            record, detect = cd.choose_streams(cam.streams)
            assert record is detect
            block = yaml.safe_load(cd.camera_yaml("c", cam, indent=0))
            inputs = block["c"]["ffmpeg"]["inputs"]
            assert len(inputs) == 1 and inputs[0]["roles"] == ["detect", "record"]
        finally:
            cam_server.close()


class TestResolveHost:
    def test_ip_port(self, camera):
        assert cd.resolve_host(f"127.0.0.1:{camera.port}") == camera.xaddr

    def test_url_passthrough(self):
        assert cd.resolve_host("http://x/onvif/device_service") == "http://x/onvif/device_service"

    def test_nothing_listening(self, monkeypatch):
        monkeypatch.setattr(cd, "ONVIF_PORTS", (1,))
        assert cd.resolve_host("127.0.0.1", timeout=1) is None


# ------------------------------------------------------------- WS-Discovery


def probe_match(*xaddrs):
    return (
        '<?xml version="1.0"?><e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope"'
        ' xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"><e:Body><d:ProbeMatches>'
        "<d:ProbeMatch>"
        f"<d:XAddrs>{' '.join(xaddrs)}</d:XAddrs>"
        "</d:ProbeMatch></d:ProbeMatches></e:Body></e:Envelope>"
    ).encode()


class TestWSDiscovery:
    def test_parse_prefers_ipv4(self):
        data = probe_match(
            "http://[fe80::1]/onvif/device_service", "http://192.168.1.20:8000/onvif/device_service"
        )
        assert cd.parse_probe_matches(data) == ["http://192.168.1.20:8000/onvif/device_service"]

    def test_parse_garbage(self):
        assert cd.parse_probe_matches(b"not xml") == []

    def test_probe_message_is_valid_xml(self):
        for ns, types in cd.PROBE_TYPES:
            root = ET.fromstring(cd.probe_message(ns, types, "uuid:1"))
            assert _find(root, "Types").text == types

    def test_discover_collects_and_dedupes(self):
        responder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        responder.bind(("127.0.0.1", 0))
        responder.settimeout(5)
        port = responder.getsockname()[1]

        def reply():
            # answer every probe (4 sent: 2 types x 2 repeats) for two cameras
            for _ in range(4):
                try:
                    _, addr = responder.recvfrom(65535)
                except OSError:
                    return
                responder.sendto(probe_match("http://192.168.1.20/onvif/device_service"), addr)
                responder.sendto(probe_match("http://192.168.1.21:8000/onvif/device_service"), addr)

        t = threading.Thread(target=reply)
        t.start()
        try:
            found = cd.ws_discover(timeout=1.0, target=("127.0.0.1", port))
        finally:
            t.join()
            responder.close()
        assert sorted(found) == [
            "http://192.168.1.20/onvif/device_service",
            "http://192.168.1.21:8000/onvif/device_service",
        ]


# -------------------------------------------------------------- credentials


class TestCredentials:
    def test_load(self, tmp_path):
        f = tmp_path / ".cam"
        f.write_text("# comment\n\nadmin:pass:with:colons\nviewer:\n")
        creds = cd.load_credentials(f)
        assert creds.default == [
            cd.Credential("admin", "pass:with:colons"),
            cd.Credential("viewer", ""),
        ]
        assert creds.by_host == {}

    def test_per_camera_lines(self, tmp_path):
        f = tmp_path / ".cam"
        f.write_text(
            "192.168.1.20 admin:p w:d\n192.168.1.21   viewer:x\nfallback:y\nfe80::1 six:v6\n"
        )
        creds = cd.load_credentials(f)
        assert creds.by_host == {
            "192.168.1.20": cd.Credential("admin", "p w:d"),
            "192.168.1.21": cd.Credential("viewer", "x"),
            "fe80::1": cd.Credential("six", "v6"),
        }
        assert creds.default == [cd.Credential("fallback", "y")]

    def test_password_with_space_is_not_mistaken_for_a_camera_line(self, tmp_path):
        f = tmp_path / ".cam"
        f.write_text("admin:two words\n")
        assert cd.load_credentials(f).default == [cd.Credential("admin", "two words")]

    def test_duplicate_camera_line_rejected(self, tmp_path):
        f = tmp_path / ".cam"
        f.write_text("10.0.0.5 a:b\n10.0.0.5 c:d\n")
        with pytest.raises(ValueError, match="already has a login"):
            cd.load_credentials(f)

    def test_only_camera_lines_is_valid(self, tmp_path):
        f = tmp_path / ".cam"
        f.write_text("10.0.0.5 a:b\n")
        assert cd.load_credentials(f).default == []

    def test_for_host_picks_one_login(self):
        mapped, first, second = (cd.Credential(u, "x") for u in ("mapped", "first", "second"))
        creds = cd.CredentialSet({"10.0.0.5": mapped}, [first, second])
        assert creds.for_host("10.0.0.5")[0] == [mapped]
        assert creds.for_host("10.0.0.5", try_all=True)[0] == [mapped]  # own line always wins
        assert creds.for_host("10.0.0.6")[0] == [first]  # never "every" login
        assert creds.for_host("10.0.0.6", try_all=True)[0] == [first, second]
        assert cd.CredentialSet({"10.0.0.5": mapped}).for_host("10.0.0.6")[0] == []

    @pytest.mark.parametrize("content", ["no-colon\n", ":pass\n", "# only comments\n"])
    def test_invalid(self, tmp_path, content):
        f = tmp_path / ".cam"
        f.write_text(content)
        with pytest.raises(ValueError):
            cd.load_credentials(f)

    def test_permission_warning(self, tmp_path):
        f = tmp_path / ".cam"
        f.write_text("a:b\n")
        f.chmod(0o644)
        assert "chmod 600" in cd.credentials_file_warning(f)
        f.chmod(0o600)
        assert cd.credentials_file_warning(f) is None

    def test_find_order(self, tmp_path, monkeypatch):
        env_file = tmp_path / "env.cam"
        env_file.write_text("a:b\n")
        monkeypatch.setenv("CAM_CREDENTIALS_FILE", str(env_file))
        assert cd.find_credentials_file(None) == env_file
        explicit = tmp_path / "x.cam"
        explicit.write_text("a:b\n")
        assert cd.find_credentials_file(str(explicit)) == explicit


# ------------------------------------------------------------ Frigate config


def make_cam(host="192.168.1.20", manufacturer="Reolink", password="p@ss/{x}"):
    return cd.Camera(
        host=host,
        xaddr=f"http://{host}/onvif/device_service",
        manufacturer=manufacturer,
        model="RLC-810A",
        credential=cd.Credential("admin", password),
        streams=[
            cd.Stream("000", uri=f"rtsp://{host}:554/main", width=3840, height=2160),
            cd.Stream("001", uri=f"rtsp://{host}:554/sub", width=640, height=360),
        ],
    )


TEMPLATE = """# Frigate NVR Configuration
mqtt:
  enabled: false

cameras:
  # Placeholder camera - replace with your actual camera
  placeholder_camera:
    enabled: false
    ffmpeg:
      inputs:
        - path: rtsp://user:password@camera-ip:554/stream
          roles:
            - detect

  # Example: Add your cameras here
  # barn_cam:
  #   enabled: true
"""


def as_frigate(path, secrets):
    """The address Frigate uses: its own substitution of the files in /run/secrets."""
    return path.format(**{f.name: f.read_text().strip() for f in secrets.glob("FRIGATE_*")})


class TestFrigateConfig:
    def test_camera_yaml_is_valid_and_has_no_password(self):
        block = yaml.safe_load(cd.camera_yaml("reolink_20", make_cam(), indent=0))
        cam = block["reolink_20"]
        record, detect = cam["ffmpeg"]["inputs"]
        assert record == {
            # Frigate fills this in from /run/secrets/FRIGATE_CAM_192_168_1_20
            "path": "rtsp://admin:{FRIGATE_CAM_192_168_1_20}@192.168.1.20:554/main",
            "roles": ["record"],
        }
        assert detect["roles"] == ["detect"]
        assert cam["detect"] == {"width": 640, "height": 360, "fps": 5}

    def test_masked_output_hides_password(self):
        text = cd.camera_yaml("c", make_cam(), mask=True)
        assert "p@ss" not in text and "admin:***@" in text

    @pytest.mark.parametrize("password", ["#", "p#ss", "a%23b", "x?y/z", "p@ss:w", "with space"])
    def test_password_round_trips_through_frigate_encoding(self, password, tmp_path):
        # What Frigate does with the path: {FRIGATE_*} from the files in /run/secrets,
        # then URL-encode the password (quote_plus). The file must have the password
        # exactly as typed, i.e. no double encoding.
        creds = cd.CredentialSet(by_host={"10.0.0.1": cd.Credential("admin", password)})
        path = cd.with_credentials("rtsp://10.0.0.1:554/s", creds.by_host["10.0.0.1"])
        cd.write_secrets(tmp_path / "s", creds, "")
        formatted = as_frigate(path, tmp_path / "s")
        userinfo = formatted[len("rtsp://") : formatted.rindex("@")]
        assert userinfo.split(":", 1)[1] == password
        assert formatted.endswith("@10.0.0.1:554/s")

    def test_raw_password_reaches_frigate_exactly_as_typed(self, tmp_path):
        # An incident: a trailing '#' was "fixed" to %23 by hand, Frigate encoded that again
        # (%2523), the camera answered 401 and repeated failed logins locked it for a while.
        # The password file holds it as typed; Frigate URL-encodes it itself.
        password = "Ab#;{x}#"
        cam = make_cam(password=password)
        text = cd.insert_cameras("cameras:\n", [("reolink_20", cam)])
        assert "%23" not in text and "%25" not in text
        data = yaml.safe_load(text)
        path = data["cameras"]["reolink_20"]["ffmpeg"]["inputs"][0]["path"]
        assert "Ab#" not in text
        creds = cd.CredentialSet(by_host={cam.host: cam.credential})
        cd.write_secrets(tmp_path / "s", creds, text)
        assert as_frigate(path, tmp_path / "s") == "rtsp://admin:Ab#;{x}#@192.168.1.20:554/main"

    def test_existing_userinfo_replaced(self):
        uri = cd.with_credentials("rtsp://old:old@10.0.0.1/x", cd.Credential("u", "p"))
        assert uri == "rtsp://u:{FRIGATE_CAM_10_0_0_1}@10.0.0.1/x"

    def test_insert_into_template(self):
        new = cd.insert_cameras(TEMPLATE, [("reolink_20", make_cam())])
        data = yaml.safe_load(new)
        assert set(data["cameras"]) == {"reolink_20", "placeholder_camera"}
        assert new.startswith(TEMPLATE.split("cameras:")[0])  # rest of file untouched
        assert "# Example: Add your cameras here" in new

    def test_insert_matches_four_space_indent(self):
        text = "cameras:\n    existing:\n        enabled: true\n"
        data = yaml.safe_load(cd.insert_cameras(text, [("new", make_cam())]))
        assert set(data["cameras"]) == {"existing", "new"}

    @pytest.mark.parametrize("text", ["mqtt:\n  enabled: false\n", "mqtt: {}", "cameras: {}\n"])
    def test_insert_creates_or_expands_section(self, text):
        data = yaml.safe_load(cd.insert_cameras(text, [("new", make_cam())]))
        assert list(data["cameras"]) == ["new"]

    def test_unexpected_layout_refused(self):
        with pytest.raises(ValueError):
            cd.insert_cameras("cameras: !include cams.yml\n", [("new", make_cam())])

    @pytest.mark.parametrize(
        "line,host",
        [
            (
                '        - path: "rtsp://admin:p@ss:w/rd {{x}}@192.168.1.20:554/main"',
                "192.168.1.20",
            ),
            ('        - path: "rtsp://admin:#@192.168.1.21:554/x"', "192.168.1.21"),
            ("        - path: rtsp://192.168.1.22/stream", "192.168.1.22"),
            ("        - path: rtsp://user:password@camera-ip:554/stream", "camera-ip"),
            ('        - path: "rtsp://u:a b@cam.local"', "cam.local"),
        ],
    )
    def test_configured_hosts_with_raw_passwords(self, line, host):
        assert cd.configured_hosts(line) == {host}

    def test_plan_skips_known_hosts_and_avoids_name_clash(self):
        text = TEMPLATE.replace("placeholder_camera", "reolink_20") + (
            "  front:\n    ffmpeg:\n      inputs:\n"
            '        - path: "rtsp://u:p@192.168.1.30:554/x"\n'
        )
        cams = [
            make_cam("192.168.1.20"),  # name clash only
            make_cam("192.168.1.30"),  # already configured
            make_cam("192.168.1.31", manufacturer=""),
        ]
        broken = make_cam("192.168.1.40")
        broken.credential = None
        plan = cd.plan_additions([*cams, broken], text)
        assert [(n, c.host) for n, c in plan] == [
            ("reolink_20_2", "192.168.1.20"),
            ("camera_31", "192.168.1.31"),
        ]

    def test_write_config_backup_and_mode(self, tmp_path):
        cfg = tmp_path / "config.yml"
        cfg.write_text("cameras:\n")
        cfg.chmod(0o644)
        backup = cd.write_config(cfg, "cameras:\n  a: {}\n")
        assert backup.read_text() == "cameras:\n"
        assert cfg.read_text() == "cameras:\n  a: {}\n"
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600

    def test_write_config_rejects_invalid_yaml(self, tmp_path):
        cfg = tmp_path / "config.yml"
        cfg.write_text("cameras:\n")
        with pytest.raises(yaml.YAMLError):
            cd.write_config(cfg, "cameras: [unclosed\n")
        assert cfg.read_text() == "cameras:\n"
        assert not list(tmp_path.glob("config.yml.bak.*"))


# ----------------------------------------------------- passwords only in .cam


class TestSync:
    """``--sync``: .cam is the only place to edit a password."""

    CONFIG = (
        "cameras:\n"
        "  yard:\n    ffmpeg:\n      inputs:\n"
        '        - path: "rtsp://admin:one@10.0.0.4:554/main"\n          roles: [record]\n'
        "        - path: rtsp://admin:one@10.0.0.4:554/sub\n          roles: [detect]\n"
        "  door:\n    ffmpeg:\n      inputs:\n"
        "        - path: rtsp://admin:two@10.0.0.5:554/main\n          roles: [record, detect]\n"
    )

    @pytest.fixture
    def site(self, tmp_path):
        cam, cfg = tmp_path / ".cam", tmp_path / "frigate" / "config.yml"
        cfg.parent.mkdir()
        cfg.write_text(self.CONFIG)
        cfg.chmod(0o600)

        def sync(text):
            cam.write_text(text)
            cam.chmod(0o600)
            return cd.main(["--credentials", str(cam), "--config", str(cfg), "--sync"])

        return cfg, tmp_path / "frigate-secrets", sync

    @staticmethod
    def paths(cfg, secrets):
        cams = yaml.safe_load(cfg.read_text())["cameras"].values()
        return [as_frigate(i["path"], secrets) for c in cams for i in c["ffmpeg"]["inputs"]]

    def test_moves_the_passwords_and_frigate_sees_the_same_addresses(self, site, capsys):
        cfg, secrets, sync = site
        before = self.paths(cfg, secrets)
        assert sync("10.0.0.4 admin:one\n10.0.0.5 admin:two\n") == 0
        assert ":one@" not in cfg.read_text() and ":two@" not in cfg.read_text()
        assert self.paths(cfg, secrets) == before
        assert stat.S_IMODE((secrets / "FRIGATE_CAM_10_0_0_4").stat().st_mode) == 0o600
        assert stat.S_IMODE(secrets.stat().st_mode) == 0o700
        out = capsys.readouterr()
        assert "one" not in (out.out + out.err).replace("done", "")

    def test_a_new_password_needs_only_the_credentials_file(self, site):
        cfg, secrets, sync = site
        sync("10.0.0.4 admin:one\n10.0.0.5 admin:two\n")
        text = cfg.read_text()
        assert sync("10.0.0.4 admin:n#w{1}\n10.0.0.5 admin:two\n") == 0
        assert cfg.read_text() == text
        assert self.paths(cfg, secrets) == [
            "rtsp://admin:n#w{1}@10.0.0.4:554/main",
            "rtsp://admin:n#w{1}@10.0.0.4:554/sub",
            "rtsp://admin:two@10.0.0.5:554/main",
        ]

    def test_nothing_to_do_writes_nothing(self, site, capsys):
        cfg, secrets, sync = site
        cams = "10.0.0.4 admin:one\n10.0.0.5 admin:two\n"
        sync(cams)
        capsys.readouterr()
        backups = list(cfg.parent.glob("*.bak.*"))
        assert sync(cams) == 0
        assert "already up to date" in capsys.readouterr().out
        assert list(cfg.parent.glob("*.bak.*")) == backups

    def test_a_different_password_is_left_alone_and_reported(self, site, capsys):
        cfg, secrets, sync = site
        assert sync("10.0.0.4 admin:STALE\n10.0.0.5 admin:two\n") == 1
        assert cfg.read_text().count(":one@10.0.0.4") == 2
        assert "{FRIGATE_CAM_10_0_0_5}" in cfg.read_text()
        err = capsys.readouterr().err
        assert "10.0.0.4" in err and "STALE" not in err

    def test_makes_the_credentials_file_from_the_config(self, site, tmp_path, capsys):
        # a server whose cameras were typed into config.yml and that never had a .cam
        cfg, secrets, _ = site
        cfg.write_text(
            self.CONFIG.replace("admin:two@", "admin:t#w{{o}}@x@")
            + "  placeholder_camera:\n    enabled: false\n    ffmpeg:\n      inputs:\n"
            "        - path: rtsp://user:password@camera-ip:554/stream\n          roles: [detect]\n"
            "  # path: rtsp://admin:old@10.0.0.9:554/main\n"
        )
        cam = tmp_path / ".cam"
        args = ["--credentials", str(cam), "--config", str(cfg), "--sync"]
        assert cd.main(args) == 0
        assert stat.S_IMODE(cam.stat().st_mode) == 0o600
        logins = [ln for ln in cam.read_text().splitlines() if not ln.startswith("#")]
        assert logins == ["10.0.0.4 admin:one", "10.0.0.5 admin:t#w{o}@x"]
        assert cfg.read_text().count("{FRIGATE_CAM_") == 3
        assert "rtsp://user:password@camera-ip:554/stream" in cfg.read_text()
        assert (secrets / "FRIGATE_CAM_10_0_0_5").read_text() == "t#w{o}@x"
        out = capsys.readouterr()
        assert "t#w" not in out.out + out.err
        # the second run has nothing left to do
        made = cam.read_text()
        assert cd.main(args) == 0 and cam.read_text() == made
        assert "already up to date" in capsys.readouterr().out

    def test_adds_only_the_cameras_that_have_no_line(self, site, tmp_path):
        cfg, _, sync = site
        assert sync("# mine\n10.0.0.4 admin:one") == 0
        assert (tmp_path / ".cam").read_text() == (
            "# mine\n10.0.0.4 admin:one\n10.0.0.5 admin:two\n"
        )
        assert cfg.read_text().count("{FRIGATE_CAM_") == 3

    def test_two_logins_for_one_camera_are_left_alone(self, site, tmp_path, capsys):
        cfg, _, _ = site
        cfg.write_text(self.CONFIG.replace("admin:one@10.0.0.4:554/sub", "admin:x1@10.0.0.4/sub"))
        cam = tmp_path / ".cam"
        assert cd.main(["--credentials", str(cam), "--config", str(cfg), "--sync"]) == 1
        assert "10.0.0.4" not in cam.read_text() and "10.0.0.5 admin:two" in cam.read_text()
        assert "admin:one@" in cfg.read_text() and "admin:x1@" in cfg.read_text()
        assert "10.0.0.4: different logins" in capsys.readouterr().err

    def test_a_missing_login_keeps_the_old_file(self, site, capsys):
        # Frigate does not start when a placeholder has no value
        cfg, secrets, sync = site
        sync("10.0.0.4 admin:one\n10.0.0.5 admin:two\n")
        assert sync("10.0.0.4 admin:one\n") == 1
        assert (secrets / "FRIGATE_CAM_10_0_0_5").read_text() == "two"
        assert "10.0.0.5: no login" in capsys.readouterr().err

    def test_a_camera_that_is_gone_leaves_no_password_behind(self, site):
        cfg, secrets, sync = site
        sync("10.0.0.4 admin:one\n10.0.0.5 admin:two\n10.0.0.9 admin:nine\n")
        assert (secrets / "FRIGATE_CAM_10_0_0_9").exists()
        sync("10.0.0.4 admin:one\n10.0.0.5 admin:two\n")
        assert not (secrets / "FRIGATE_CAM_10_0_0_9").exists()

    def test_the_fallback_login_and_a_changed_address(self, site):
        cfg, secrets, sync = site
        cfg.write_text(self.CONFIG.replace(":two@", ":one@"))
        assert sync("admin:one\n") == 0
        cfg.write_text(cfg.read_text().replace("@10.0.0.5:", "@10.0.0.6:"))
        assert sync("admin:one\n") == 0
        assert self.paths(cfg, secrets)[2] == "rtsp://admin:one@10.0.0.6:554/main"

    def test_other_placeholders_and_comments_stay(self, site):
        cfg, secrets, sync = site
        own = "  # - path: rtsp://user:password@10.0.0.4:554/x\n"
        shared = self.CONFIG.replace(":two@", ":{FRIGATE_RTSP_PASSWORD}@")
        cfg.write_text(shared + own)
        assert sync("10.0.0.4 admin:one\n") == 0
        assert own in cfg.read_text() and "{FRIGATE_RTSP_PASSWORD}" in cfg.read_text()

    def test_quoted_yaml_forms_are_recognised(self, site):
        cfg, secrets, sync = site
        cfg.write_text(
            "cameras:\n  a:\n    ffmpeg:\n      inputs:\n"
            '        - path: "rtsp://admin:a\\"b{{c}}@10.0.0.4:554/m"\n'
            "        - path: 'rtsp://admin:a\"b{{c}}@10.0.0.4:554/s'\n"
        )
        assert sync('10.0.0.4 admin:a"b{c}\n') == 0
        assert self.paths(cfg, secrets)[0] == 'rtsp://admin:a"b{c}@10.0.0.4:554/m'
        assert 'a"b' not in cfg.read_text() and 'a\\"b' not in cfg.read_text()

    def test_a_later_fallback_login_needs_its_own_line(self, setup, capsys):
        # the password files are made from .cam, which would give this camera the first login
        cfg, base = setup
        creds = Path(base[1])
        creds.write_text(f"{USER}:wrong\n{USER}:{PASSWORD}\n")
        assert cd.main([*base, "--apply", "--try-all-logins"]) == 0
        assert "needs its own" in capsys.readouterr().out
        assert cfg.read_text() == TEMPLATE

    def test_apply_refreshes_a_changed_password(self, setup):
        cfg, base = setup
        assert cd.main([*base, "--apply"]) == 0
        secret = cfg.absolute().parent.parent / "frigate-secrets" / "FRIGATE_CAM_127_0_0_1"
        assert secret.read_text() == PASSWORD and PASSWORD not in cfg.read_text()
        secret.write_text("old")
        assert cd.main([*base, "--apply"]) == 0
        assert secret.read_text() == PASSWORD


# ----------------------------------------------------------------------- CLI


@pytest.fixture
def setup(tmp_path, camera):
    creds = tmp_path / ".cam"
    creds.write_text(f"127.0.0.1 {USER}:{PASSWORD}\n")
    creds.chmod(0o600)
    cfg = tmp_path / "frigate" / "config.yml"
    cfg.parent.mkdir()
    cfg.write_text(TEMPLATE)
    base = ["--credentials", str(creds), "--config", str(cfg), "--host", f"127.0.0.1:{camera.port}"]
    return cfg, base


class TestMain:
    def test_dry_run_changes_nothing(self, setup, capsys):
        cfg, base = setup
        assert cd.main(base) == 0
        out = capsys.readouterr().out
        assert "Reolink RLC-810A" in out and "3840x2160, 640x360" in out
        assert "Would add 1 camera(s)" in out
        assert "admin:***@127.0.0.1" in out and "p@ss" not in out
        assert cfg.read_text() == TEMPLATE

    def test_apply_then_idempotent(self, setup, capsys):
        cfg, base = setup
        assert cd.main([*base, "--apply"]) == 0
        data = yaml.safe_load(cfg.read_text())
        assert "reolink_1" in data["cameras"]
        assert list(cfg.parent.glob("config.yml.bak.*"))
        capsys.readouterr()
        assert cd.main([*base, "--apply"]) == 0
        out = capsys.readouterr().out
        assert "already in" in out and "No new cameras" in out

    def test_missing_credentials(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CAM_CREDENTIALS_FILE", raising=False)
        monkeypatch.setattr(cd, "CREDENTIAL_LOCATIONS", ())
        monkeypatch.setattr(cd, "find_credentials_file", lambda explicit: None)
        assert cd.main(["--config", str(tmp_path / "c.yml")]) == 2

    def test_bad_credentials_file(self, tmp_path):
        f = tmp_path / ".cam"
        f.write_text("nocolon\n")
        assert cd.main(["--credentials", str(f)]) == 2

    def test_no_cameras_found(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / ".cam"
        f.write_text("a:b\n")
        f.chmod(0o600)
        monkeypatch.setattr(cd, "ws_discover", lambda *a, **k: [])
        assert cd.main(["--credentials", str(f)]) == 0
        assert "Turn on ONVIF" in capsys.readouterr().out

    def test_credential_hosts_are_probed_when_multicast_finds_nothing(
        self, setup, camera, monkeypatch, capsys
    ):
        cfg, base = setup
        args = base[:4]  # no --host: multicast only, and multicast is silent on this network
        monkeypatch.setattr(cd, "ws_discover", lambda *a, **k: [])
        monkeypatch.setattr(
            cd,
            "resolve_host",
            lambda h: f"http://127.0.0.1:{camera.port}/onvif/device_service",
        )
        assert cd.main(args) == 0
        assert "No cameras found" in capsys.readouterr().out
        assert cd.main([*args, "--include-credential-hosts", "--apply"]) == 0
        out = capsys.readouterr().out
        assert "Adding 1 camera(s)" in out and "p@ss" not in out
        assert "reolink_1" in yaml.safe_load(cfg.read_text())["cameras"]

    def test_credential_host_that_does_not_answer_is_named(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / ".cam"
        f.write_text("10.0.0.4 admin:one\n10.0.0.5 admin:two\n")
        monkeypatch.setattr(cd, "ws_discover", lambda *a, **k: [])
        monkeypatch.setattr(cd, "resolve_host", lambda h: None)
        assert cd.main(["--credentials", str(f), "--include-credential-hosts"]) == 0
        out = capsys.readouterr().out
        assert "10.0.0.4: listed in .cam, but no ONVIF service found" in out
        assert "10.0.0.5: listed in .cam" in out and "No cameras found" in out

    def test_a_host_found_by_multicast_is_not_probed_twice(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / ".cam"
        f.write_text("10.0.0.4 admin:one\n")
        monkeypatch.setattr(
            cd, "ws_discover", lambda *a, **k: ["http://10.0.0.4/onvif/device_service"]
        )
        asked: list[str] = []
        monkeypatch.setattr(cd, "resolve_host", lambda h: asked.append(h))
        monkeypatch.setattr(cd, "probe_camera", lambda x, logins: make_cam(host="10.0.0.4"))
        assert cd.main(["--credentials", str(f), "--include-credential-hosts"]) == 0
        assert asked == []

    def test_the_backup_is_the_one_the_deploy_run_named(self, setup, monkeypatch):
        cfg, base = setup
        monkeypatch.setenv("FRIGATE_BACKUP_STAMP", "20260101000000")
        first = cfg.with_name("config.yml.bak.20260101000000")
        first.write_text("the file as the run found it")
        assert cd.main([*base, "--apply"]) == 0
        assert first.read_text() == "the file as the run found it"  # not overwritten
        assert [p.name for p in cfg.parent.glob("config.yml.bak.*")] == [first.name]

    def test_host_without_onvif(self, tmp_path, monkeypatch, capsys):
        f = tmp_path / ".cam"
        f.write_text("a:b\n")
        monkeypatch.setattr(cd, "resolve_host", lambda h: None)
        assert cd.main(["--credentials", str(f), "--host", "10.0.0.9"]) == 0
        out = capsys.readouterr().out
        assert "no ONVIF service found" in out
        assert "WARNING" not in out  # warning goes to stderr

    def test_missing_config_with_apply(self, setup, tmp_path):
        cfg, base = setup
        args = [a if a != str(cfg) else str(tmp_path / "nope.yml") for a in base]
        assert cd.main([*args, "--apply"]) == 2

    def test_apply_failure_reports(self, setup, monkeypatch):
        cfg, base = setup
        cfg.write_text("cameras: !weird\n")
        assert cd.main([*base, "--apply"]) == 1
        assert cfg.read_text() == "cameras: !weird\n"


# -------------------------------------------------------------- debug trace


@pytest.fixture
def trace():
    """Capture the --verbose trace (the logger does not propagate)."""
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    cd.log.addHandler(handler)
    old_level = cd.log.level
    cd.log.setLevel(logging.DEBUG)
    yield buf
    cd.log.removeHandler(handler)
    cd.log.setLevel(old_level)


class TestDebugTrace:
    def test_probe_traces_each_step_without_passwords(self, camera, trace):
        cam = cd.probe_camera(camera.xaddr, CREDS)
        assert cam.ok, cam.error
        out = trace.getvalue()
        assert "trying user 'admin' (password: 5 characters)" in out
        assert "rejected at GetDeviceInformation" in out
        assert f"user '{USER}' accepted: Reolink RLC-810A" in out
        for op in ("GetSystemDateAndTime", "GetCapabilities", "GetProfiles", "GetStreamUri"):
            assert op in out
        assert "camera clock" in out and "compensated" in out
        assert "HTTP 200" in out
        assert PASSWORD not in out and "wrong" not in out

    def test_rejection_traces_fault_and_error_names_users(self, camera, trace):
        cam = cd.probe_camera(camera.xaddr, [cd.Credential("admin", "nope")])
        assert "login rejected" in cam.error
        assert "tried: admin" in cam.error and "camera said:" in cam.error
        out = trace.getvalue()
        assert "HTTP" in out and "fault" in out
        assert "nope" not in out

    def test_unreachable_camera_traced(self, trace):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        cd.probe_camera(f"http://127.0.0.1:{port}/onvif/device_service", CREDS, timeout=1)
        assert "failed after" in trace.getvalue()

    def test_discovery_traces_replies(self, trace):
        responder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        responder.bind(("127.0.0.1", 0))
        responder.settimeout(5)
        port = responder.getsockname()[1]

        def reply():
            _, addr = responder.recvfrom(65535)
            responder.sendto(probe_match("http://192.168.1.20/onvif/device_service"), addr)

        t = threading.Thread(target=reply)
        t.start()
        try:
            cd.ws_discover(timeout=0.5, target=("127.0.0.1", port))
        finally:
            t.join()
            responder.close()
        out = trace.getvalue()
        assert "answered with http://192.168.1.20/onvif/device_service" in out
        assert "differs from sender" in out  # advertised IP != reply source

    def test_silent_discovery_explains_why(self, trace):
        silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        silent.bind(("127.0.0.1", 0))
        try:
            assert cd.ws_discover(timeout=0.2, target=("127.0.0.1", silent.getsockname()[1])) == []
        finally:
            silent.close()
        assert "nothing answered" in trace.getvalue()

    def test_failure_hints_only_for_rejected_logins(self):
        ok = cd.Camera("10.0.0.1", "x")
        down = cd.Camera("10.0.0.2", "x", error="no response from x: timed out")
        bad = cd.Camera("10.0.0.3", "x", error="login rejected for every user (tried: a)")
        assert cd.failure_hints([ok, down]) == []
        assert any("--verbose" in line for line in cd.failure_hints([ok, bad]))

    @pytest.mark.parametrize("flag", ["--verbose", "-v", "--debug"])
    def test_main_verbose_flag(self, setup, capsys, flag):
        _, base = setup
        assert cd.main([*base, flag]) == 0
        captured = capsys.readouterr()
        assert "credentials: 1 camera line(s), 0 fallback login(s)" in captured.err
        assert "login source: line for this camera" in captured.err
        assert "trying user" in captured.err
        assert "p@ss" not in captured.err and "p@ss" not in captured.out
        assert "Would add 1 camera(s)" in captured.out  # report still on stdout

    def test_main_quiet_by_default(self, setup, capsys, monkeypatch):
        monkeypatch.delenv("CAM_DEBUG", raising=False)
        _, base = setup
        assert cd.main(base) == 0
        assert "trying user" not in capsys.readouterr().err

    def test_cam_debug_env_enables_trace(self, setup, capsys, monkeypatch):
        monkeypatch.setenv("CAM_DEBUG", "1")
        _, base = setup
        assert cd.main(base) == 0
        assert "trying user" in capsys.readouterr().err

    def test_main_prints_hints_for_rejected_camera(self, tmp_path, camera, capsys):
        creds = tmp_path / ".cam"
        creds.write_text("127.0.0.1 admin:nope\n")
        creds.chmod(0o600)
        args = [
            "--credentials",
            str(creds),
            "--config",
            str(tmp_path / "c.yml"),
            "--host",
            f"127.0.0.1:{camera.port}",
        ]
        assert cd.main(args) == 0
        out = capsys.readouterr().out
        assert "login rejected" in out and "Cameras that rejected the login" in out


# ------------------------------------------------- lockout-safe login policy


def _logins_sent(camera):
    """Requests that carried credentials - what counts toward a camera lockout."""
    return [r for r in camera.requests if b"UsernameToken" in r]


def _run(tmp_path, camera, cam_lines, *extra):
    creds = tmp_path / ".cam"
    creds.write_text(cam_lines)
    creds.chmod(0o600)
    return cd.main(
        [
            "--credentials",
            str(creds),
            "--config",
            str(tmp_path / "missing.yml"),
            "--host",
            f"127.0.0.1:{camera.port}",
            *extra,
        ]
    )


class TestLockoutSafeLogins:
    def test_wrong_password_is_tried_exactly_once(self, tmp_path, camera, capsys):
        assert _run(tmp_path, camera, "127.0.0.1 admin:nope\nfallback:one\nother:two\n") == 0
        assert len(_logins_sent(camera)) == 1
        out = capsys.readouterr().out
        assert "login rejected" in out and "not retried" in out

    def test_camera_line_beats_fallback(self, tmp_path, camera, capsys):
        lines = f"fallback:nope\n127.0.0.1 {USER}:{PASSWORD}\n"
        assert _run(tmp_path, camera, lines) == 0
        assert "login rejected" not in capsys.readouterr().out

    def test_only_first_fallback_login_is_used(self, tmp_path, camera, capsys):
        lines = f"admin:wrong\n{USER}:{PASSWORD}\n"
        assert _run(tmp_path, camera, lines) == 0
        captured = capsys.readouterr()
        assert len(_logins_sent(camera)) == 1
        assert "login rejected" in captured.out  # the 2nd (correct) one was not tried
        assert "only the first is used" in captured.err

    def test_try_all_logins_opt_in(self, tmp_path, camera, capsys):
        lines = f"admin:wrong\n{USER}:{PASSWORD}\n"
        assert _run(tmp_path, camera, lines, "--try-all-logins") == 0
        captured = capsys.readouterr()
        assert len(_logins_sent(camera)) >= 2
        assert "login rejected" not in captured.out
        assert "only the first is used" not in captured.err

    def test_camera_without_a_login_is_not_contacted_with_one(self, tmp_path, camera, capsys):
        assert _run(tmp_path, camera, "10.9.9.9 admin:secret\n") == 0
        assert _logins_sent(camera) == []
        out = capsys.readouterr().out
        assert "no login for this camera" in out
        assert "Cameras with no login in .cam" in out
        assert "'127.0.0.1 admin:its-password'" in out

    def test_probe_with_no_logins(self, camera):
        cam = cd.probe_camera(camera.xaddr, [])
        assert not cam.ok and cam.error.startswith("no login for")
        assert _logins_sent(camera) == []
