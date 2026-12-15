"""Bench tests: fake GPIO, fake health, millisecond timings. No hardware, broker or network needed
(except the loopback UDP / HTTP tests)."""

import asyncio
import json
import socket
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import bmc_daemon as b

ROOT = Path(__file__).resolve().parent.parent


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- helpers
class World:
    """A pretend host: `up` drives health, `led` drives the PWR_LED input."""

    def __init__(self, up=False, led=True):
        self.up, self.led = up, led

    async def health(self, _cfg):
        return b.Health(self.up, self.up, None)


def host_cfg(backend="atx_gpio", **power):
    pc = b.PowerConfig(
        backend=backend,
        pwr_sw_gpio=17,
        pwr_led_gpio=22,
        pulse_ms=30,
        hard_hold_ms=60,
        hard_pause_ms=60,
        led_debounce_ms=0,
        relay_off_sec=0.1,
    )
    for k, v in power.items():
        setattr(pc, k, v)
    return b.HostConfig(
        id="nas",
        name="NAS",
        address="192.0.2.10",
        mac="aa:bb:cc:dd:ee:ff",
        check_interval_sec=0.03,
        max_failures=2,
        boot_grace_sec=0.15,
        graceful_timeout_sec=0.4,
        power_on_delay_sec=0.03,
        backoff_sec=[0.3, 0.6],
        power=pc,
    )


def make(tmp_path, world=None, backend="atx_gpio", **power):
    world = world or World()
    gpio = b.DryRunGpio()
    gpio.input_provider = lambda pin: world.led
    cfg = host_cfg(backend, **power)
    store = b.StateStore(str(tmp_path / "state.json"))
    be = b.make_backend(cfg, gpio, dry_run=True)
    ctrl = b.HostController(cfg, be, store, world.health)
    return ctrl, gpio, world


def pulses(gpio, pin):
    """[(start, duration)] of the active periods on `pin`."""
    out, start = [], None
    for t, p, level in gpio.history:
        if p != pin:
            continue
        if level and start is None:
            start = t
        elif not level and start is not None:
            out.append((start, t - start))
            start = None
    return out


async def until(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


async def with_ctrl(ctrl, body):
    task = asyncio.create_task(ctrl.run())
    try:
        return await body()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if ctrl.backend._task if hasattr(ctrl.backend, "_task") else None:
            ctrl.backend._task.cancel()


# ---------------------------------------------------------------- config
def example(tmp_path):
    return yaml.safe_load((ROOT / "bmc" / "config.example.yaml").read_text())


def test_example_config_is_valid(tmp_path):
    cfg = b.parse_config(example(tmp_path))
    assert [h.id for h in cfg.hosts] == ["nas", "minipc", "lab"]
    assert cfg.dry_run is True


def test_example_placeholders_are_refused(tmp_path):
    raw = example(tmp_path)
    raw["http"]["api_token"] = "CHANGE-ME"
    with pytest.raises(b.ConfigError, match="example value"):
        b.parse_config(raw)


def test_secrets_come_from_files_and_never_from_the_config(tmp_path):
    raw = example(tmp_path)
    raw["mqtt"]["enabled"] = True
    (tmp_path / "tok").write_text("tok-from-file\n")
    (tmp_path / "pw").write_text("pw-from-file\n")
    raw["http"]["api_token_file"] = str(tmp_path / "tok")
    raw["mqtt"]["password_file"] = str(tmp_path / "pw")
    cfg = b.parse_config(raw)
    assert cfg.http.api_token == "tok-from-file" and cfg.mqtt.password == "pw-from-file"
    # an explicitly named file that is missing is an error; the default one may be absent
    raw["http"]["api_token_file"] = str(tmp_path / "missing")
    with pytest.raises(b.ConfigError, match="does not exist"):
        b.parse_config(raw)
    (tmp_path / "empty").write_text("\n")
    raw["http"]["api_token_file"] = str(tmp_path / "empty")
    with pytest.raises(b.ConfigError, match="is empty"):
        b.parse_config(raw)
    # --skip-secret-files: the deploy checks the structure before the files exist
    assert b.parse_config(raw, read_secrets=False).http.api_token is None


@pytest.mark.parametrize(
    "mutate,msg",
    [
        (lambda c: c["hosts"][1]["power"].update(relay_gpio=17), "used twice"),
        (lambda c: c["hosts"][0].update(id="Bad Id"), "must match"),
        (lambda c: c["hosts"][0].update(address="-oProxyCommand=x"), "address"),
        (lambda c: c["hosts"][2].pop("mac"), "mac is required"),
        (lambda c: c["hosts"][0]["power"].pop("pwr_sw_gpio"), "pwr_sw_gpio is required"),
        (lambda c: c["hosts"][0]["power"].update(backend="ipmi"), "backend"),
        (lambda c: c["hosts"][0]["check"].update(ping=False, tcp_port=None), "needs ping"),
        (lambda c: c["hosts"][0]["check"].update(max_failures=0), "max_failures"),
    ],
)
def test_bad_configs(tmp_path, mutate, msg):
    cfg = example(tmp_path)
    mutate(cfg)
    with pytest.raises(b.ConfigError, match=msg):
        b.parse_config(cfg)


# ---------------------------------------------------------------- GPIO / backends
def test_outputs_start_idle_including_active_low():
    g = b.DryRunGpio()
    g.request_output(17)
    g.request_output(23, active_low=True)
    assert g.raw[17] == 0 and g.raw[23] == 1  # idle = relay/opto off in both polarities
    g.write(23, True)
    assert g.raw[23] == 0
    g.close()
    assert g.raw[23] == 1


def test_default_pulse_is_300ms(tmp_path):
    ctrl, gpio, _ = make(tmp_path, pulse_ms=300)

    async def go():
        await ctrl.backend.graceful()

    run(go())
    ((_, dur),) = pulses(gpio, 17)
    assert 0.29 <= dur <= 0.36


def test_hard_cycle_sequence(tmp_path):
    ctrl, gpio, _ = make(tmp_path, pulse_ms=30, hard_hold_ms=100, hard_pause_ms=80)
    run(ctrl.backend.hard())
    (t1, d1), (t2, d2) = pulses(gpio, 17)
    assert 0.095 <= d1 <= 0.15  # hold
    assert 0.075 <= (t2 - (t1 + d1)) <= 0.13  # pause
    assert 0.025 <= d2 <= 0.07  # power-on pulse


def test_relay_cycle_and_polarity(tmp_path):
    ctrl, gpio, _ = make(
        tmp_path, backend="relay_nc", relay_gpio=23, relay_active_low=True, relay_off_sec=0.1
    )
    assert gpio.raw[23] == 1  # idle: not energised, host powered
    run(ctrl.backend.hard())
    ((_, dur),) = pulses(gpio, 23)
    assert 0.095 <= dur <= 0.16
    assert gpio.raw[23] == 1


def test_wol_packet_is_sent_over_udp(tmp_path):
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(2)
    ctrl, _, _ = make(
        tmp_path, backend="wol", wol_broadcast="127.0.0.1", wol_port=rx.getsockname()[1]
    )
    ctrl.backend.dry_run = False
    run(ctrl.backend.wol())
    data, _ = rx.recvfrom(200)
    assert data == b"\xff" * 6 + bytes.fromhex("aabbccddeeff") * 16
    rx.close()


def test_dry_run_wol_sends_nothing(tmp_path):
    ctrl, _, _ = make(tmp_path, backend="wol", wol_broadcast="127.0.0.1", wol_port=9)
    ctrl.backend._send_udp = lambda pkt: pytest.fail("packet sent in dry run")
    run(ctrl.backend.wol())


def test_led_debounce_ignores_flicker(tmp_path):
    ctrl, gpio, world = make(tmp_path, led_debounce_ms=300)
    be = ctrl.backend

    async def go():
        be.start()
        await asyncio.sleep(0.45)
        assert be.power_state() is True
        world.led = False
        await asyncio.sleep(0.1)  # shorter than the debounce
        world.led = True
        await asyncio.sleep(0.4)
        assert be.power_state() is True
        world.led = False
        await asyncio.sleep(0.5)
        assert be.power_state() is False
        be._task.cancel()

    run(go())


# ---------------------------------------------------------------- state machine
def test_healthy_host_never_gets_a_pulse(tmp_path):
    ctrl, gpio, world = make(tmp_path, world=World(up=True))

    async def body():
        assert await until(lambda: ctrl.state == b.State.MONITORING)
        await asyncio.sleep(0.3)

    run(with_ctrl(ctrl, body))
    assert pulses(gpio, 17) == []
    assert ctrl.reboot_count == 0


def test_hung_host_escalates_graceful_then_hard(tmp_path):
    ctrl, gpio, world = make(tmp_path, world=World(up=False, led=True))  # LED stays lit: hung

    async def body():
        assert await until(lambda: ctrl.reboot_count == 1, 6)
        assert await until(lambda: ctrl.state in (b.State.POST_REBOOT_GRACE, b.State.BACKOFF), 3)

    run(with_ctrl(ctrl, body))
    p = pulses(gpio, 17)
    assert len(p) == 3  # graceful, hard hold, power-on
    assert p[0][1] < 0.06 and p[1][1] >= 0.055 and p[2][1] < 0.06
    assert any("escalating" in e["msg"] for e in ctrl.events)
    assert ctrl.attempts == 1


def test_graceful_shutdown_then_power_on(tmp_path):
    world = World(up=False, led=True)
    ctrl, gpio, _ = make(tmp_path, world=world)

    async def body():
        # the host obeys the first pulse: LED goes off; it boots after the power-on pulse
        async def host():
            await until(lambda: len(pulses(gpio, 17)) >= 1)
            world.led = False
            await until(lambda: len(pulses(gpio, 17)) >= 2)
            world.led, world.up = True, True

        h = asyncio.create_task(host())
        assert await until(lambda: ctrl.reboot_count == 1, 6)
        await h
        assert await until(lambda: ctrl.state == b.State.MONITORING, 3)

    run(with_ctrl(ctrl, body))
    assert len(pulses(gpio, 17)) == 2  # no hard cycle needed
    assert ctrl.attempts == 0


def test_host_that_recovers_during_graceful_wait_is_not_rebooted(tmp_path):
    world = World(up=False, led=True)
    ctrl, gpio, _ = make(tmp_path, world=world)

    async def body():
        await until(lambda: ctrl.state == b.State.GRACEFUL_RECOVERY, 3)
        world.up = True
        assert await until(lambda: ctrl.state == b.State.MONITORING, 3)

    run(with_ctrl(ctrl, body))
    assert ctrl.reboot_count == 0
    assert len(pulses(gpio, 17)) == 1


def test_powered_off_host_gets_one_power_on_pulse(tmp_path):
    ctrl, gpio, _ = make(tmp_path, world=World(up=False, led=False))

    async def body():
        assert await until(lambda: ctrl.reboot_count == 1, 4)

    run(with_ctrl(ctrl, body))
    assert len(pulses(gpio, 17)) == 1


def test_maintenance_blocks_actions_and_survives_restart(tmp_path):
    ctrl, gpio, _ = make(tmp_path, world=World(up=False, led=True))
    ctrl.set_watchdog(False, "test")
    assert json.loads((tmp_path / "state.json").read_text())["nas"]["watchdog_enabled"] is False

    async def body():
        assert await until(lambda: ctrl.state == b.State.MAINTENANCE, 3)
        await asyncio.sleep(0.8)

    run(with_ctrl(ctrl, body))
    assert pulses(gpio, 17) == []
    # a fresh controller reads the persisted switch
    ctrl2, _, _ = make(tmp_path)
    assert ctrl2.watchdog_enabled is False and ctrl2.state == b.State.MAINTENANCE


def test_reenabling_the_watchdog_resumes_recovery(tmp_path):
    ctrl, gpio, _ = make(tmp_path, world=World(up=False, led=False))
    ctrl.set_watchdog(False, "test")

    async def body():
        await asyncio.sleep(0.3)
        assert pulses(gpio, 17) == []
        ctrl.set_watchdog(True, "test")
        assert await until(lambda: ctrl.reboot_count == 1, 4)

    run(with_ctrl(ctrl, body))


def test_backoff_grows_and_repeats_last_value(tmp_path):
    ctrl, gpio, _ = make(tmp_path, world=World(up=False, led=True))
    ctrl.cfg.backoff_sec = [0.2, 0.4]
    ctrl.cfg.boot_grace_sec = 0.05

    async def body():
        assert await until(lambda: sum("waiting" in e["msg"] for e in ctrl.events) >= 3, 12)

    run(with_ctrl(ctrl, body))
    waits = [
        float(e["msg"].split("waiting ")[1].split("s ")[0])
        for e in ctrl.events
        if "waiting" in e["msg"]
    ]
    assert waits[:3] == [0.2, 0.4, 0.4]  # grows, then the last value repeats
    assert ctrl.attempts >= 3


def test_backoff_delay_selection():
    c = SimpleNamespace(backoff_sec=[300, 900, 1800, 3600, 21600])

    def pick(attempts):
        return c.backoff_sec[min(max(attempts, 1) - 1, len(c.backoff_sec) - 1)]

    assert [pick(n) for n in (1, 2, 3, 4, 5, 6, 40)] == [300, 900, 1800, 3600, 21600, 21600, 21600]


def test_relay_backend_skips_graceful(tmp_path):
    ctrl, gpio, _ = make(tmp_path, world=World(up=False), backend="relay_nc", relay_gpio=23)

    async def body():
        assert await until(lambda: ctrl.reboot_count == 1, 4)

    run(with_ctrl(ctrl, body))
    assert len(pulses(gpio, 23)) == 1
    assert any("no graceful method" in e["msg"] for e in ctrl.events)


def test_wol_backend_only_wakes(tmp_path):
    ctrl, gpio, _ = make(tmp_path, world=World(up=False), backend="wol")
    sent = []

    async def fake_wol():
        sent.append(1)

    ctrl.backend.wol = fake_wol

    async def body():
        assert await until(lambda: ctrl.reboot_count == 1, 4)

    run(with_ctrl(ctrl, body))
    assert sent == [1]


# ---------------------------------------------------------------- manual commands
def test_manual_graceful_on_a_running_host_enters_maintenance(tmp_path):
    world = World(up=True, led=True)
    ctrl, gpio, _ = make(tmp_path, world=world)

    async def body():
        await until(lambda: ctrl.reachable is True, 3)
        msg = await ctrl.manual_graceful()
        assert "maintenance" in msg
        assert await until(lambda: ctrl.state == b.State.MAINTENANCE, 2)
        world.up = False
        await asyncio.sleep(0.5)

    run(with_ctrl(ctrl, body))
    assert len(pulses(gpio, 17)) == 1  # the watchdog did not undo the shutdown
    assert ctrl.watchdog_enabled is False


def test_second_manual_action_is_refused_while_busy(tmp_path):
    ctrl, gpio, _ = make(tmp_path, pulse_ms=30, hard_hold_ms=300)

    async def go():
        t = asyncio.create_task(ctrl.manual_hard())
        await asyncio.sleep(0.05)
        with pytest.raises(b.Busy):
            await ctrl.manual_graceful()
        await t

    run(go())


def test_unsupported_actions_raise(tmp_path):
    ctrl, _, _ = make(tmp_path, backend="relay_nc", relay_gpio=23)
    with pytest.raises(b.Unsupported):
        run(ctrl.manual_graceful())
    ctrl, _, _ = make(tmp_path, backend="wol")
    with pytest.raises(b.Unsupported):
        run(ctrl.manual_hard())


# ---------------------------------------------------------------- persistence
def test_corrupt_state_file_fails_closed(tmp_path):
    (tmp_path / "state.json").write_text("{not json")
    ctrl, _, _ = make(tmp_path)
    assert ctrl.watchdog_enabled is False and ctrl.state == b.State.MAINTENANCE
    assert ctrl.store.problem
    assert list(tmp_path.glob("state.json.unreadable-*"))  # kept, not deleted


def test_missing_state_file_uses_config_defaults(tmp_path):
    ctrl, _, _ = make(tmp_path)
    assert ctrl.watchdog_enabled is True and ctrl.reboot_count == 0


# ---------------------------------------------------------------- MQTT
def test_discovery_payloads(tmp_path):
    cfg = b.parse_config(example(tmp_path))
    by_host = {h.id: b.build_discovery(cfg.mqtt, "bmc1", h) for h in cfg.hosts}
    nas = {t.split("/")[-2]: body for t, body in by_host["nas"]}
    assert set(nas) == {
        "reachable",
        "power",
        "watchdog_state",
        "reboot_count",
        "last_event",
        "watchdog",
        "graceful",
        "hard",
        "wol",
    }
    assert len({b_["device"]["identifiers"][0] for b_ in nas.values()}) == 1  # one Device
    assert nas["watchdog"]["command_topic"] == "diy-bmc/bmc1/nas/cmd/watchdog"
    assert nas["watchdog_state"]["options"] == [s.value for s in b.State]
    assert len({b_["unique_id"] for b_ in nas.values()}) == len(nas)
    # backend capabilities decide which buttons exist
    mini = {t.split("/")[-2] for t, _ in by_host["minipc"]}
    assert "hard" in mini and "graceful" not in mini and "wol" not in mini and "power" not in mini
    lab = {t.split("/")[-2] for t, _ in by_host["lab"]}
    assert "wol" in lab and "hard" not in lab and "graceful" not in lab
    for body in nas.values():
        json.dumps(body)


def test_state_payload_shape(tmp_path):
    ctrl, _, _ = make(tmp_path)
    p = b.state_payload(ctrl)
    assert p["watchdog_enabled"] == "ON" and p["reachable"] is None and p["state"] == "BOOT_GRACE"


def test_mqtt_commands_and_retained_messages(tmp_path):
    ctrl, gpio, _ = make(tmp_path)
    calls = []

    async def fake(name):
        calls.append(name)

    ctrl.manual_graceful = lambda: fake("graceful")
    ctrl.manual_hard = lambda: fake("hard")
    ctrl.manual_wol = lambda: fake("wol")

    async def go():
        loop = asyncio.get_running_loop()
        bridge = b.MqttBridge.__new__(b.MqttBridge)
        bridge.cfg, bridge.node, bridge.ctrls, bridge.loop = (
            b.MqttConfig(),
            "bmc1",
            {"nas": ctrl},
            loop,
        )
        bridge.base = "diy-bmc/bmc1"

        def msg(topic, payload, retain=False):
            return SimpleNamespace(topic=topic, payload=payload.encode(), retain=retain)

        for m in (
            msg("diy-bmc/bmc1/nas/cmd/hard", "PRESS", retain=True),  # stale: ignored
            msg("diy-bmc/bmc1/nas/cmd/hard", "nonsense"),  # wrong payload: ignored
            msg("diy-bmc/bmc1/other/cmd/hard", "PRESS"),  # unknown host: ignored
            msg("diy-bmc/bmc1/nas/cmd/graceful", "PRESS"),
            msg("diy-bmc/bmc1/nas/cmd/wol", "PRESS"),
        ):
            bridge._on_message(None, None, m)
        bridge._on_message(None, None, msg("diy-bmc/bmc1/nas/cmd/watchdog", "OFF"))
        await asyncio.sleep(0.1)

    run(go())
    assert calls == ["graceful", "wol"]
    assert ctrl.watchdog_enabled is False


# ---------------------------------------------------------------- REST API
def make_daemon(tmp_path, token="tok", **http):
    raw = example(tmp_path)
    raw["state_file"] = str(tmp_path / "state.json")
    raw["mqtt"]["enabled"] = False
    raw["http"].update(api_token=token, port=8080, host="127.0.0.1", **http)
    raw["hosts"] = raw["hosts"][:2]
    for h in raw["hosts"]:
        h["recovery"] = {"boot_grace_sec": 0.1}
    cfg = b.parse_config(raw)
    world = World(up=True, led=True)
    d = b.Daemon(cfg, health_fn=world.health)
    d.build()
    return d


def test_rest_api(tmp_path):
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    d = make_daemon(tmp_path)

    async def go():
        async with TestClient(TestServer(b.build_app(d))) as c:
            r = await c.get("/api/status")
            assert r.status == 200
            data = await r.json()
            assert data["dry_run"] is True and [h["id"] for h in data["hosts"]] == ["nas", "minipc"]
            assert (await c.get("/")).status == 200
            # writes need the token
            assert (await c.post("/api/host/nas/power/graceful")).status == 401
            assert (
                await c.post(
                    "/api/host/nas/power/graceful", headers={"Authorization": "Bearer wrong"}
                )
            ).status == 401
            assert d.gpio.history == []
            auth = {"Authorization": "Bearer tok"}
            assert (await c.post("/api/host/nope/wol", headers=auth)).status == 404
            r = await c.post("/api/host/nas/wol", headers=auth)
            assert r.status == 200 and (await r.json())["result"] == "magic packet sent"
            assert (await c.post("/api/host/minipc/power/graceful", headers=auth)).status == 422
            r = await c.post("/api/host/nas/watchdog", headers=auth, json={"enabled": "yes"})
            assert r.status == 400
            r = await c.post("/api/host/nas/watchdog", headers=auth, json={"enabled": False})
            assert (await r.json())["watchdog_enabled"] is False
            assert (await (await c.get("/api/host/nas/watchdog")).json())[
                "watchdog_enabled"
            ] is False
            r = await c.post("/api/host/nas/power/hard", headers=auth)
            assert r.status == 200
            assert len(pulses(d.gpio, 17)) == 2  # hold + power-on

    run(go())


def test_rest_read_token_option(tmp_path):
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    d = make_daemon(tmp_path, read_requires_token=True)

    async def go():
        async with TestClient(TestServer(b.build_app(d))) as c:
            assert (await c.get("/api/status")).status == 401
            assert (
                await c.get("/api/status", headers={"Authorization": "Bearer tok"})
            ).status == 200

    run(go())


def test_http_requires_a_token_unless_explicitly_allowed(tmp_path, capsys):
    raw = example(tmp_path)
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw))
    assert b.main(["--config", str(p), "--check-config"]) == 2
    assert "api_token is required" in capsys.readouterr().err
    assert b.main(["--config", str(p), "--check-config", "--skip-secret-files"]) == 0
    # the token file next to the config is found without any setting
    (tmp_path / "api-token").write_text("tok\n")
    assert b.main(["--config", str(p), "--check-config"]) == 0


def test_print_settings_has_no_secrets(tmp_path, capsys):
    raw = example(tmp_path)
    raw["mqtt"].update(enabled=True, username="bmc", password="s3cr3t-pw")
    raw["http"]["api_token"] = "s3cr3t-token"
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(raw))
    assert b.main(["--config", str(p), "--print-settings"]) == 0
    out = capsys.readouterr().out
    assert "http_port=8080" in out and "mqtt_auth=true" in out and "hosts=3" in out
    assert "s3cr3t" not in out


# ---------------------------------------------------------------- whole daemon
def test_daemon_start_stop_leaves_outputs_idle(tmp_path):
    d = make_daemon(tmp_path)
    d.cfg.http.enabled = False

    async def go():
        await d.start()
        assert d.gpio.raw[17] == 0 and d.gpio.raw[23] == 0  # idle straight after start
        await asyncio.sleep(0.2)
        await d.stop()

    run(go())
    assert d.gpio.raw[17] == 0 and d.gpio.raw[23] == 0
    assert pulses(d.gpio, 17) == []
