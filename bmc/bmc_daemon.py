#!/usr/bin/env python3
"""diy-bmc: a standalone DIY BMC / IPMI-style watchdog for Linux hosts on a LAN.

Runs on a dedicated Raspberry Pi (Raspberry Pi OS Lite) as a systemd service. Per host it
watches ping/TCP health, recovers hangs in two stages (ACPI power-button pulse, then a hard
power cycle), and exposes the host to Home Assistant over MQTT Discovery plus a local REST API.

Safety properties that the rest of the file is built around:
  * every GPIO output is requested already idle, and is put back to idle on exit;
  * nothing ever pulses a pin outside the per-host action lock;
  * dry_run swaps the GPIO layer and the WoL sender for loggers;
  * MQTT commands with the retain flag are ignored, so a stale retained message cannot press a button;
  * unreadable persisted state starts every host in MAINTENANCE (no surprise power actions).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import socket
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

__version__ = "1.0.0"
log = logging.getLogger("diy-bmc")

DEFAULT_SECRET_DIR = "/etc/diy-bmc"  # a config in another folder looks for its secrets there
SECRET_FILES = {
    "http": "api-token",
    "read": "read-token",
    "mqtt": "mqtt-password",
}  # file names, next to the config
ID_RE = re.compile(r"^[a-z0-9_]{1,32}$")
ADDR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")  # never starts with "-"
MAC_RE = re.compile(r"^([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}$")


class ConfigError(ValueError):
    pass


class Busy(RuntimeError):
    """An action is already running for this host."""


class Unsupported(RuntimeError):
    """The host's power backend cannot do this."""


class Held(RuntimeError):
    """The node is on hold: nothing actuates until it is released."""


class RateLimited(RuntimeError):
    """Too many manual power actions on this host in the window."""


class AuditUnavailable(RuntimeError):
    """The audit log cannot be written, so a manual action is refused."""


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------
class State(str, Enum):
    BOOT_GRACE = "BOOT_GRACE"
    MONITORING = "MONITORING"
    GRACEFUL_RECOVERY = "GRACEFUL_RECOVERY"
    HARD_RECOVERY = "HARD_RECOVERY"
    POST_REBOOT_GRACE = "POST_REBOOT_GRACE"
    BACKOFF = "BACKOFF"
    MAINTENANCE = "MAINTENANCE"


@dataclass
class PowerConfig:
    backend: str = "wol"
    pwr_sw_gpio: int | None = None
    rst_sw_gpio: int | None = None
    pwr_led_gpio: int | None = None
    relay_gpio: int | None = None
    pwr_sw_active_low: bool = False
    rst_sw_active_low: bool = False
    pwr_led_active_low: bool = True
    pwr_led_pull: str = "up"
    relay_active_low: bool = False
    pulse_ms: int = 300
    hard_hold_ms: int = 5000
    hard_pause_ms: int = 5000
    led_debounce_ms: int = 1000
    relay_off_sec: float = 15.0
    wol_broadcast: str = "255.255.255.255"
    wol_port: int = 9


@dataclass
class HostConfig:
    id: str
    name: str
    address: str
    mac: str | None = None
    ping: bool = True
    tcp_port: int | None = None
    check_mode: str = "all"
    check_interval_sec: float = 60.0
    check_timeout_sec: float = 3.0
    max_failures: int = 3
    boot_grace_sec: float = 300.0
    graceful_timeout_sec: float = 90.0
    power_on_delay_sec: float = 5.0
    backoff_sec: list[float] = field(default_factory=lambda: [300, 900, 1800, 3600, 21600])
    auto_maintenance_on_manual_off: bool = True
    watchdog_enabled: bool = True
    power: PowerConfig = field(default_factory=PowerConfig)


@dataclass
class MqttConfig:
    enabled: bool = False
    host: str = "localhost"
    port: int = 1883
    username: str | None = None
    password: str | None = None
    tls: bool = False
    discovery_prefix: str = "homeassistant"


@dataclass
class HttpConfig:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8080
    api_token: str | None = None
    read_token: str | None = None
    read_requires_token: bool = False
    allow_unauthenticated: bool = False


@dataclass
class Config:
    node_id: str
    dry_run: bool
    state_file: str
    log_level: str
    gpio_chip: str
    dry_run_led: str
    audit_file: str
    manual_limit: int
    manual_window_sec: float
    http: HttpConfig
    mqtt: MqttConfig
    hosts: list[HostConfig]


def _num(d: dict, key: str, default: float, lo: float, hi: float, where: str) -> float:
    v = d.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise ConfigError(f"{where}.{key} must be a number between {lo} and {hi}, got {v!r}")
    return v


def _bool(d: dict, key: str, default: bool, where: str) -> bool:
    v = d.get(key, default)
    if not isinstance(v, bool):
        raise ConfigError(f"{where}.{key} must be true or false, got {v!r}")
    return v


def _pin(d: dict, key: str, where: str, required: bool = False) -> int | None:
    v = d.get(key)
    if v is None:
        if required:
            raise ConfigError(f"{where}.{key} is required")
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 40:
        raise ConfigError(f"{where}.{key} must be a BCM GPIO number 0-40, got {v!r}")
    return v


def parse_power(d: dict, where: str) -> PowerConfig:
    backend = d.get("backend")
    if backend not in ("atx_gpio", "wol", "relay_nc"):
        raise ConfigError(f"{where}.backend must be atx_gpio, wol or relay_nc, got {backend!r}")
    p = PowerConfig(backend=backend)
    p.pwr_sw_gpio = _pin(d, "pwr_sw_gpio", where, required=backend == "atx_gpio")
    p.rst_sw_gpio = _pin(d, "rst_sw_gpio", where)
    p.pwr_led_gpio = _pin(d, "pwr_led_gpio", where)
    p.relay_gpio = _pin(d, "relay_gpio", where, required=backend == "relay_nc")
    p.pwr_sw_active_low = _bool(d, "pwr_sw_active_low", False, where)
    p.rst_sw_active_low = _bool(d, "rst_sw_active_low", False, where)
    p.pwr_led_active_low = _bool(d, "pwr_led_active_low", True, where)
    p.relay_active_low = _bool(d, "relay_active_low", False, where)
    p.pwr_led_pull = d.get("pwr_led_pull", "up")
    if p.pwr_led_pull not in ("up", "down", "none"):
        raise ConfigError(f"{where}.pwr_led_pull must be up, down or none")
    p.pulse_ms = int(_num(d, "pulse_ms", 300, 50, 2000, where))
    p.hard_hold_ms = int(_num(d, "hard_hold_ms", 5000, 1000, 15000, where))
    p.hard_pause_ms = int(_num(d, "hard_pause_ms", 5000, 500, 60000, where))
    p.led_debounce_ms = int(_num(d, "led_debounce_ms", 1000, 0, 10000, where))
    p.relay_off_sec = float(_num(d, "relay_off_sec", 15, 5, 120, where))
    p.wol_broadcast = str(d.get("wol_broadcast", "255.255.255.255"))
    p.wol_port = int(_num(d, "wol_port", 9, 1, 65535, where))
    return p


def parse_host(d: dict, index: int) -> HostConfig:
    where = f"hosts[{index}]"
    if not isinstance(d, dict):
        raise ConfigError(f"{where} must be a mapping")
    hid = d.get("id")
    if not isinstance(hid, str) or not ID_RE.match(hid):
        raise ConfigError(f"{where}.id must match [a-z0-9_]{{1,32}}, got {hid!r}")
    where = f"hosts[{hid}]"
    addr = d.get("address")
    if not isinstance(addr, str) or not ADDR_RE.match(addr):
        raise ConfigError(f"{where}.address must be an IP or DNS name, got {addr!r}")
    mac = d.get("mac")
    if mac is not None and not (isinstance(mac, str) and MAC_RE.match(mac)):
        raise ConfigError(f"{where}.mac must look like aa:bb:cc:dd:ee:ff, got {mac!r}")
    check = d.get("check") or {}
    rec = d.get("recovery") or {}
    h = HostConfig(id=hid, name=str(d.get("name", hid)), address=addr, mac=mac)
    h.ping = _bool(check, "ping", True, where + ".check")
    tcp = check.get("tcp_port")
    if tcp is not None:
        if isinstance(tcp, bool) or not isinstance(tcp, int) or not 1 <= tcp <= 65535:
            raise ConfigError(f"{where}.check.tcp_port must be 1-65535, got {tcp!r}")
        h.tcp_port = tcp
    if not h.ping and h.tcp_port is None:
        raise ConfigError(f"{where}.check needs ping: true or a tcp_port")
    h.check_mode = check.get("mode", "all")
    if h.check_mode not in ("all", "any"):
        raise ConfigError(f"{where}.check.mode must be all or any")
    h.check_interval_sec = float(_num(check, "interval_sec", 60, 0.05, 3600, where + ".check"))
    h.check_timeout_sec = float(_num(check, "timeout_sec", 3, 0.05, 60, where + ".check"))
    h.max_failures = int(_num(check, "max_failures", 3, 1, 100, where + ".check"))
    h.boot_grace_sec = float(_num(rec, "boot_grace_sec", 300, 0, 7200, where + ".recovery"))
    h.graceful_timeout_sec = float(
        _num(rec, "graceful_timeout_sec", 90, 0.05, 1800, where + ".recovery")
    )
    h.power_on_delay_sec = float(_num(rec, "power_on_delay_sec", 5, 0, 120, where + ".recovery"))
    bo = rec.get("backoff_sec", [300, 900, 1800, 3600, 21600])
    if (
        not isinstance(bo, list)
        or not bo
        or not all(isinstance(x, (int, float)) and not isinstance(x, bool) and x >= 0 for x in bo)
    ):
        raise ConfigError(f"{where}.recovery.backoff_sec must be a non-empty list of seconds")
    h.backoff_sec = [float(x) for x in bo]
    h.auto_maintenance_on_manual_off = _bool(
        rec, "auto_maintenance_on_manual_off", True, where + ".recovery"
    )
    h.watchdog_enabled = _bool(d, "watchdog_enabled", True, where)
    h.power = parse_power(d.get("power") or {}, where + ".power")
    if h.power.backend == "wol" and not h.mac:
        raise ConfigError(f"{where}.mac is required for the wol backend")
    return h


def read_secret(path: str, what: str, must_exist: bool) -> str | None:
    """A secret kept in its own file (root:diy-bmc, mode 640) so config.yaml holds none."""
    try:
        with open(path, encoding="utf-8") as f:
            value = f.read().strip()
    except FileNotFoundError:
        if must_exist:
            raise ConfigError(f"{what}: {path} does not exist") from None
        return None
    except OSError as e:
        raise ConfigError(f"{what}: cannot read {path}: {e}") from e
    if not value:
        raise ConfigError(f"{what}: {path} is empty")
    return value


def parse_config(
    raw: Any, read_secrets: bool = True, secret_dir: str = DEFAULT_SECRET_DIR
) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config must be a YAML mapping")
    node = raw.get("node_id", "bmc1")
    if not isinstance(node, str) or not ID_RE.match(node):
        raise ConfigError(f"node_id must match [a-z0-9_]{{1,32}}, got {node!r}")
    dry = raw.get("dry_run", True)
    if not isinstance(dry, bool):
        raise ConfigError("dry_run must be true or false")
    h = raw.get("http") or {}
    http = HttpConfig(
        enabled=_bool(h, "enabled", True, "http"),
        host=str(h.get("host", "127.0.0.1")),
        port=int(_num(h, "port", 8080, 1, 65535, "http")),
        api_token=h.get("api_token") or None,
        read_token=h.get("read_token") or None,
        read_requires_token=_bool(h, "read_requires_token", False, "http"),
        allow_unauthenticated=_bool(h, "allow_unauthenticated", False, "http"),
    )
    if http.api_token is not None and http.api_token == http.read_token:
        raise ConfigError("http.read_token must differ from http.api_token")
    if http.api_token in ("CHANGE-ME", "changeme"):
        raise ConfigError("http.api_token is still the example value; set a real token")
    if http.api_token is None and read_secrets:
        explicit = "api_token_file" in h
        http.api_token = read_secret(
            str(h.get("api_token_file", os.path.join(secret_dir, SECRET_FILES["http"]))),
            "http.api_token_file",
            explicit,
        )
    if http.read_token is None and read_secrets:
        http.read_token = read_secret(
            str(h.get("read_token_file", os.path.join(secret_dir, SECRET_FILES["read"]))),
            "http.read_token_file",
            "read_token_file" in h,
        )
    m = raw.get("mqtt") or {}
    mq = MqttConfig(
        enabled=_bool(m, "enabled", False, "mqtt"),
        host=str(m.get("host", "localhost")),
        port=int(_num(m, "port", 1883, 1, 65535, "mqtt")),
        username=m.get("username"),
        password=None if m.get("password") is None else str(m["password"]),
        tls=_bool(m, "tls", False, "mqtt"),
        discovery_prefix=str(m.get("discovery_prefix", "homeassistant")),
    )
    if mq.password == "CHANGE-ME":
        raise ConfigError("mqtt.password is still the example value")
    if mq.password is None and mq.enabled and read_secrets:
        explicit = "password_file" in m
        mq.password = read_secret(
            str(m.get("password_file", os.path.join(secret_dir, SECRET_FILES["mqtt"]))),
            "mqtt.password_file",
            explicit,
        )
    hosts_raw = raw.get("hosts")
    if not isinstance(hosts_raw, list) or not hosts_raw:
        raise ConfigError("hosts must be a non-empty list")
    hosts = [parse_host(x, i) for i, x in enumerate(hosts_raw)]
    ids = [x.id for x in hosts]
    if len(set(ids)) != len(ids):
        raise ConfigError("host ids must be unique")
    seen: dict[int, str] = {}
    for x in hosts:
        for label, pin in (
            ("pwr_sw_gpio", x.power.pwr_sw_gpio),
            ("rst_sw_gpio", x.power.rst_sw_gpio),
            ("pwr_led_gpio", x.power.pwr_led_gpio),
            ("relay_gpio", x.power.relay_gpio),
        ):
            if pin is None:
                continue
            if pin in seen:
                raise ConfigError(f"GPIO {pin} is used twice ({seen[pin]} and {x.id}.{label})")
            seen[pin] = f"{x.id}.{label}"
    g = raw.get("gpio") or {}
    if g.get("dry_run_led", "always_on") not in ("always_on", "always_off", "follow_host"):
        raise ConfigError("gpio.dry_run_led must be always_on, always_off or follow_host")
    lim = raw.get("limits") or {}
    return Config(
        node_id=node,
        audit_file=str(raw.get("audit_file", "/var/lib/diy-bmc/audit.jsonl")),
        manual_limit=int(_num(lim, "manual_actions", 3, 1, 100, "limits")),
        manual_window_sec=float(_num(lim, "window_sec", 600, 1, 86400, "limits")),
        dry_run=dry,
        state_file=str(raw.get("state_file", "/var/lib/diy-bmc/state.json")),
        log_level=str(raw.get("log_level", "INFO")).upper(),
        gpio_chip=str(g.get("chip", "auto")),
        dry_run_led=str(g.get("dry_run_led", "always_on")),
        http=http,
        mqtt=mq,
        hosts=hosts,
    )


def load_config(path: str, read_secrets: bool = True) -> Config:
    import yaml

    try:
        with open(path, encoding="utf-8") as f:
            secret_dir = os.path.dirname(os.path.abspath(path))
            return parse_config(yaml.safe_load(f), read_secrets, secret_dir)
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"{path} is not valid YAML: {e}") from e


# --------------------------------------------------------------------------------------
# GPIO layer (libgpiod 1.x and 2.x, plus a dry-run logger)
# --------------------------------------------------------------------------------------
class Gpio:
    """Logical-level GPIO. Outputs start idle (logical False). active_low is applied here."""

    def __init__(self) -> None:
        self._low: dict[int, bool] = {}
        self._outputs: set[int] = set()

    # -- public ----------------------------------------------------------------------
    def request_output(self, pin: int, active_low: bool = False) -> None:
        self._low[pin] = active_low
        self._open_out(pin, raw_idle=1 if active_low else 0)
        self._outputs.add(pin)

    def request_input(self, pin: int, pull: str = "none", active_low: bool = False) -> None:
        self._low[pin] = active_low
        self._open_in(pin, pull)

    def write(self, pin: int, active: bool) -> None:
        if pin not in self._outputs:
            raise RuntimeError(f"GPIO {pin} is not an output")
        raw = (not active) if self._low[pin] else active
        self._raw_write(pin, 1 if raw else 0)

    def read(self, pin: int) -> bool:
        raw = bool(self._raw_read(pin))
        return (not raw) if self._low.get(pin) else raw

    def idle_all(self) -> None:
        for pin in sorted(self._outputs):
            with contextlib.suppress(Exception):
                self.write(pin, False)

    def close(self) -> None:
        self.idle_all()
        self._close()

    # -- backend ---------------------------------------------------------------------
    def _open_out(self, pin: int, raw_idle: int) -> None:
        raise NotImplementedError

    def _open_in(self, pin: int, pull: str) -> None:
        raise NotImplementedError

    def _raw_write(self, pin: int, raw: int) -> None:
        raise NotImplementedError

    def _raw_read(self, pin: int) -> int:
        raise NotImplementedError

    def _close(self) -> None:
        pass


class DryRunGpio(Gpio):
    """Logs every output change. Inputs read from `inputs` (tests/bench set these)."""

    def __init__(self) -> None:
        super().__init__()
        self.raw: dict[int, int] = {}
        self.inputs: dict[int, int] = {}
        self.history: list[tuple[float, int, bool]] = []  # (monotonic, pin, logical level)
        self.input_provider: Callable[[int], bool] | None = None

    def _open_out(self, pin: int, raw_idle: int) -> None:
        self.raw[pin] = raw_idle
        log.info("[dry-run] GPIO %d requested as output, idle (raw %d)", pin, raw_idle)

    def _open_in(self, pin: int, pull: str) -> None:
        log.info("[dry-run] GPIO %d requested as input, pull %s", pin, pull)

    def _raw_write(self, pin: int, raw: int) -> None:
        logical = (raw == 0) if self._low.get(pin) else (raw == 1)
        self.history.append((time.monotonic(), pin, logical))
        if self.raw.get(pin) != raw:
            log.info("[dry-run] GPIO %d -> %s", pin, "ACTIVE" if logical else "idle")
        self.raw[pin] = raw

    def _raw_read(self, pin: int) -> int:
        if self.input_provider is not None:
            logical = self.input_provider(pin)
            return int((not logical) if self._low.get(pin) else logical)
        return self.inputs.get(pin, 1 if self._low.get(pin) else 0)


def _chip_label(path: str) -> str:
    """The kernel's name for a GPIO chip (pinctrl-bcm2711, pinctrl-rp1, ...), "" if unreadable."""
    try:
        import gpiod

        if hasattr(gpiod, "request_lines"):  # libgpiod 2.x
            with gpiod.Chip(path) as chip:
                return str(chip.get_info().label)
        chip = gpiod.Chip(os.path.basename(path))  # 1.x
        label = chip.label
        return str(label() if callable(label) else label)
    except Exception:
        return ""


def find_gpio_chip(configured: str = "auto") -> str:
    """Return a /dev/gpiochipN path. 'auto' picks the controller behind the 40-pin header."""
    if configured != "auto":
        return configured
    wanted = ("pinctrl-rp1", "pinctrl-bcm2712", "pinctrl-bcm2711", "pinctrl-bcm2835")
    found = {str(dev): _chip_label(str(dev)) for dev in sorted(Path("/dev").glob("gpiochip*"))}
    for want in wanted:
        for dev, label in found.items():
            if label == want:
                return dev
    return "/dev/gpiochip0"


class GpiodGpio(Gpio):
    """Real GPIO through python gpiod. Handles the 1.x and the 2.x API."""

    def __init__(self, chip_path: str) -> None:
        super().__init__()
        import gpiod  # imported late so dry-run works without it

        self.gpiod = gpiod
        self.v2 = hasattr(gpiod, "request_lines")
        self.chip_path = chip_path
        self._v1_chip: Any = None if self.v2 else gpiod.Chip(os.path.basename(chip_path))
        self._lines: dict[int, Any] = {}
        log.info("GPIO via libgpiod %s on %s", "2.x" if self.v2 else "1.x", chip_path)

    def _open_out(self, pin: int, raw_idle: int) -> None:
        g = self.gpiod
        if self.v2:
            from gpiod.line import Direction, Value

            self._lines[pin] = g.request_lines(
                self.chip_path,
                consumer="diy-bmc",
                config={
                    pin: g.LineSettings(
                        direction=Direction.OUTPUT,
                        output_value=Value.ACTIVE if raw_idle else Value.INACTIVE,
                    )
                },
            )
        else:
            line = self._v1_chip.get_line(pin)
            line.request(consumer="diy-bmc", type=g.LINE_REQ_DIR_OUT, default_vals=[raw_idle])
            self._lines[pin] = line

    def _open_in(self, pin: int, pull: str) -> None:
        g = self.gpiod
        if self.v2:
            from gpiod.line import Bias, Direction

            bias = {"up": Bias.PULL_UP, "down": Bias.PULL_DOWN, "none": Bias.DISABLED}[pull]
            self._lines[pin] = g.request_lines(
                self.chip_path,
                consumer="diy-bmc",
                config={pin: g.LineSettings(direction=Direction.INPUT, bias=bias)},
            )
        else:
            flags = {
                "up": getattr(g, "LINE_REQ_FLAG_BIAS_PULL_UP", 0),
                "down": getattr(g, "LINE_REQ_FLAG_BIAS_PULL_DOWN", 0),
                "none": getattr(g, "LINE_REQ_FLAG_BIAS_DISABLE", 0),
            }[pull]
            line = self._v1_chip.get_line(pin)
            line.request(consumer="diy-bmc", type=g.LINE_REQ_DIR_IN, flags=flags)
            self._lines[pin] = line

    def _raw_write(self, pin: int, raw: int) -> None:
        if self.v2:
            from gpiod.line import Value

            self._lines[pin].set_value(pin, Value.ACTIVE if raw else Value.INACTIVE)
        else:
            self._lines[pin].set_value(raw)

    def _raw_read(self, pin: int) -> int:
        if self.v2:
            from gpiod.line import Value

            return 1 if self._lines[pin].get_value(pin) == Value.ACTIVE else 0
        return int(self._lines[pin].get_value())

    def _close(self) -> None:
        for line in self._lines.values():
            with contextlib.suppress(Exception):
                line.release()
        self._lines.clear()


# --------------------------------------------------------------------------------------
# Power backends
# --------------------------------------------------------------------------------------
def magic_packet(mac: str) -> bytes:
    raw = bytes.fromhex(re.sub(r"[:-]", "", mac))
    if len(raw) != 6:
        raise ValueError(f"bad MAC {mac!r}")
    return b"\xff" * 6 + raw * 16


class PowerBackend:
    """Common surface. Subclasses raise Unsupported for things they cannot do."""

    can_graceful = False
    can_hard = False
    can_sense = False

    def __init__(self, host: HostConfig, gpio: Gpio, dry_run: bool) -> None:
        self.host = host
        self.cfg = host.power
        self.gpio = gpio
        self.dry_run = dry_run

    async def graceful(self) -> None:  # ACPI power-button press
        raise Unsupported(f"{self.cfg.backend} cannot send a graceful power-button press")

    async def hard(self) -> None:  # forced off, pause, on
        raise Unsupported(f"{self.cfg.backend} cannot force a power cycle")

    async def power_on(self) -> None:
        raise Unsupported(f"{self.cfg.backend} cannot power the host on")

    async def reset(self) -> None:
        raise Unsupported(f"{self.cfg.backend} has no reset switch")

    async def wol(self) -> None:
        if not self.host.mac:
            raise Unsupported("no mac configured for Wake-on-LAN")
        pkt = magic_packet(self.host.mac)
        if self.dry_run:
            log.info(
                "[dry-run] %s: would send WoL magic packet to %s (%s:%d)",
                self.host.id,
                self.host.mac,
                self.cfg.wol_broadcast,
                self.cfg.wol_port,
            )
            return
        await asyncio.get_running_loop().run_in_executor(None, self._send_udp, pkt)
        log.info("%s: sent WoL magic packet to %s", self.host.id, self.host.mac)

    def _send_udp(self, pkt: bytes) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.sendto(pkt, (self.cfg.wol_broadcast, self.cfg.wol_port))

    def power_state(self) -> bool | None:
        return None

    def start(self) -> None:
        pass

    async def _pulse(self, pin: int, ms: float) -> None:
        self.gpio.write(pin, True)
        try:
            await asyncio.sleep(ms / 1000.0)
        finally:
            self.gpio.write(pin, False)


class AtxGpioBackend(PowerBackend):
    can_graceful = True
    can_hard = True

    def __init__(self, host: HostConfig, gpio: Gpio, dry_run: bool) -> None:
        super().__init__(host, gpio, dry_run)
        c = self.cfg
        self.can_sense = c.pwr_led_gpio is not None
        # Outputs are requested already idle: opening them never glitches the host.
        gpio.request_output(c.pwr_sw_gpio, c.pwr_sw_active_low)  # type: ignore[arg-type]
        if c.rst_sw_gpio is not None:
            gpio.request_output(c.rst_sw_gpio, c.rst_sw_active_low)
        self._led_stable: bool | None = None
        self._led_candidate: bool | None = None
        self._led_since = 0.0
        self._task: asyncio.Task | None = None
        if c.pwr_led_gpio is not None:
            gpio.request_input(c.pwr_led_gpio, c.pwr_led_pull, c.pwr_led_active_low)

    def start(self) -> None:
        if self.cfg.pwr_led_gpio is not None:
            self._sample()
            self._task = asyncio.get_running_loop().create_task(
                self._poll_led(), name=f"led-{self.host.id}"
            )

    def _sample(self) -> None:
        """Debounce: the level must hold for led_debounce_ms before power_state changes."""
        now = time.monotonic()
        level = self.gpio.read(self.cfg.pwr_led_gpio)  # type: ignore[arg-type]
        if level != self._led_candidate:
            self._led_candidate, self._led_since = level, now
        if self._led_stable is None and self.cfg.led_debounce_ms == 0:
            self._led_stable = level
        if level != self._led_stable and (now - self._led_since) * 1000 >= self.cfg.led_debounce_ms:
            if self._led_stable is not None:
                log.info("%s: power LED -> %s", self.host.id, "ON" if level else "OFF")
            self._led_stable = level

    async def _poll_led(self) -> None:
        while True:
            try:
                self._sample()
            except Exception:
                log.exception("%s: reading PWR_LED failed", self.host.id)
            await asyncio.sleep(0.1)

    def power_state(self) -> bool | None:
        return self._led_stable

    async def graceful(self) -> None:
        log.info("%s: PWR_SW %d ms pulse (graceful)", self.host.id, self.cfg.pulse_ms)
        await self._pulse(self.cfg.pwr_sw_gpio, self.cfg.pulse_ms)  # type: ignore[arg-type]

    async def power_on(self) -> None:
        log.info("%s: PWR_SW %d ms pulse (power on)", self.host.id, self.cfg.pulse_ms)
        await self._pulse(self.cfg.pwr_sw_gpio, self.cfg.pulse_ms)  # type: ignore[arg-type]

    async def hard(self) -> None:
        c = self.cfg
        log.warning(
            "%s: HARD cycle: hold PWR_SW %d ms, wait %d ms, pulse %d ms",
            self.host.id,
            c.hard_hold_ms,
            c.hard_pause_ms,
            c.pulse_ms,
        )
        await self._pulse(c.pwr_sw_gpio, c.hard_hold_ms)  # type: ignore[arg-type]
        await asyncio.sleep(c.hard_pause_ms / 1000.0)
        await self._pulse(c.pwr_sw_gpio, c.pulse_ms)  # type: ignore[arg-type]

    async def reset(self) -> None:
        if self.cfg.rst_sw_gpio is None:
            raise Unsupported("rst_sw_gpio is not configured")
        log.warning("%s: RST_SW %d ms pulse", self.host.id, self.cfg.pulse_ms)
        await self._pulse(self.cfg.rst_sw_gpio, self.cfg.pulse_ms)


class RelayNcBackend(PowerBackend):
    """NC relay in the power feed. Energising the relay opens the contact and cuts power."""

    can_hard = True

    def __init__(self, host: HostConfig, gpio: Gpio, dry_run: bool) -> None:
        super().__init__(host, gpio, dry_run)
        gpio.request_output(self.cfg.relay_gpio, self.cfg.relay_active_low)  # type: ignore[arg-type]

    async def hard(self) -> None:
        log.warning("%s: relay cycle: power cut for %.0f s", self.host.id, self.cfg.relay_off_sec)
        await self._pulse(self.cfg.relay_gpio, self.cfg.relay_off_sec * 1000)  # type: ignore[arg-type]

    async def power_on(self) -> None:
        # With AC-restore set to Power On, a cycle is the only way to start a host that is off.
        await self.hard()


class WolBackend(PowerBackend):
    async def power_on(self) -> None:
        await self.wol()


def make_backend(host: HostConfig, gpio: Gpio, dry_run: bool) -> PowerBackend:
    cls = {"atx_gpio": AtxGpioBackend, "relay_nc": RelayNcBackend, "wol": WolBackend}[
        host.power.backend
    ]
    return cls(host, gpio, dry_run)


# --------------------------------------------------------------------------------------
# Health checks
# --------------------------------------------------------------------------------------
@dataclass
class Health:
    ok: bool
    ping: bool | None = None
    tcp: bool | None = None


async def check_host(h: HostConfig) -> Health:
    ping_ok: bool | None = None
    tcp_ok: bool | None = None
    if h.ping:
        ping_ok = await _ping(h.address, h.check_timeout_sec)
    if h.tcp_port is not None:
        tcp_ok = await _tcp(h.address, h.tcp_port, h.check_timeout_sec)
    results = [r for r in (ping_ok, tcp_ok) if r is not None]
    ok = all(results) if h.check_mode == "all" else any(results)
    return Health(ok, ping_ok, tcp_ok)


async def _ping(address: str, timeout: float) -> bool:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping",
            "-c",
            "1",
            "-W",
            str(max(1, int(round(timeout)))),
            "--",
            address,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        log.error("ping binary not found (apt install iputils-ping)")
        return False
    try:
        return await asyncio.wait_for(proc.wait(), timeout + 2) == 0
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return False


async def _tcp(address: str, port: int, timeout: float) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(address, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    w.close()
    with contextlib.suppress(Exception):
        await w.wait_closed()
    return True


# --------------------------------------------------------------------------------------
# Persistent state
# --------------------------------------------------------------------------------------
class StateStore:
    """hold, and watchdog_enabled and reboot_count per host. Unreadable file => the node is on hold."""

    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.data: dict[str, dict[str, Any]] = {}
        self.problem: str | None = None
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text())
            if not isinstance(raw, dict) or not all(isinstance(v, dict) for v in raw.values()):
                raise ValueError("unexpected structure")
            self.data = raw
        except FileNotFoundError:
            return  # first run
        except (OSError, ValueError) as e:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            kept = self.path.with_name(f"{self.path.name}.unreadable-{stamp}")
            with contextlib.suppress(OSError):
                os.replace(self.path, kept)
            self.problem = f"state file unreadable ({type(e).__name__}); kept as {kept.name}"
            log.error("%s. The node starts on hold until you release it.", self.problem)

    def host(self, hid: str) -> dict[str, Any]:
        return self.data.setdefault(hid, {})

    def node(self) -> dict[str, Any]:
        return self.data.setdefault("@node", {})  # "@" cannot be a host id

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError:
            log.exception("could not save %s", self.path)


# --------------------------------------------------------------------------------------
# Audit log and node-wide control
# --------------------------------------------------------------------------------------
class AuditLog:
    """Append-only JSON lines: who asked for what, what was done, how it ended.

    One correlation id ties the request, the pulse and the outcome of a recovery together. The
    file is never rewritten; at the size limit it moves to <name>.1 (one generation).
    """

    MAX_BYTES = 5 * 1024 * 1024

    def __init__(self, path: str | None) -> None:
        self.path = Path(path) if path else None
        self.problem: str | None = None
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a", encoding="utf-8"):
                    pass
            except OSError as e:
                self.problem = f"audit log not writable ({e.strerror})"
                log.error("%s: %s", self.problem, self.path)

    def write(self, **fields: Any) -> bool:
        if self.path is None:
            return True
        rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        rec.update({k: v for k, v in fields.items() if v is not None and v != ""})
        try:
            if self.path.exists() and self.path.stat().st_size > self.MAX_BYTES:
                os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError as e:
            if self.problem is None:
                log.error("audit log not writable: %s", e)
            self.problem = f"audit log not writable ({e.strerror})"
            return False
        self.problem = None
        return True

    def tail(self, n: int = 50) -> list[dict[str, Any]]:
        if self.path is None:
            return []
        try:
            lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines[-max(1, n) :]:
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # a torn line is skipped, never repaired
            if isinstance(rec, dict):
                out.append(rec)
        return out


class Node:
    """What is shared by every host on this appliance: the hold, the audit log, the limits."""

    def __init__(
        self,
        store: StateStore,
        audit: AuditLog,
        manual_limit: int = 3,
        manual_window_sec: float = 600.0,
        dry_run: bool = False,
    ) -> None:
        self.store, self.audit, self.dry_run = store, audit, dry_run
        self.manual_limit, self.manual_window_sec = manual_limit, manual_window_sec
        self.on_change: Callable[[], None] = lambda: None
        # A hold is a restriction, so an unreadable state file means hold (never fail open).
        self.hold = bool(store.node().get("hold", False)) or store.problem is not None
        self.extra_problems: Callable[[], list[str]] = list

    def set_hold(self, hold: bool, actor: str) -> None:
        if hold == self.hold:
            return
        self.hold = hold
        self.store.node()["hold"] = hold
        self.store.save()
        self.audit.write(action="hold", phase="done", actor=actor, detail="on" if hold else "off")
        log.warning("node hold %s by %s", "ON" if hold else "released", actor)
        self.on_change()

    def problems(self) -> list[str]:
        out = []
        if self.store.problem:
            out.append(self.store.problem)
        if self.audit.problem:
            out.append(self.audit.problem)
        return out + self.extra_problems()


# --------------------------------------------------------------------------------------
# Per-host watchdog state machine
# --------------------------------------------------------------------------------------
HealthFn = Callable[[HostConfig], Awaitable[Health]]


class HostController:
    def __init__(
        self,
        cfg: HostConfig,
        backend: PowerBackend,
        store: StateStore,
        health_fn: HealthFn = check_host,
        on_change: Callable[[HostController], None] | None = None,
        node: Node | None = None,
    ) -> None:
        self.cfg = cfg
        self.backend = backend
        self.store = store
        self.node = node or Node(store, AuditLog(None))
        self.health_fn = health_fn
        self.on_change = on_change or (lambda _c: None)
        saved = store.host(cfg.id)
        self.watchdog_enabled = bool(saved.get("watchdog_enabled", cfg.watchdog_enabled))
        self.reboot_count = int(saved.get("reboot_count", 0))
        self.state = State.MAINTENANCE if not self.watchdog_enabled else State.BOOT_GRACE
        self.reachable: bool | None = None
        self.last_health: Health | None = None
        self.failures = 0
        self.attempts = 0
        self.deadline = time.monotonic() + cfg.boot_grace_sec
        self.ok_streak = 0
        self.saw_down = False
        self.last_tick = time.monotonic()
        self.events: deque[dict[str, Any]] = deque(maxlen=50)
        self.last_event = ""
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._force: State | None = None
        self._cycle: str | None = None  # correlation id of the recovery or action in progress
        self._manual_times: deque[float] = deque()
        self._hold_noted = False

    # -- audit and guards ------------------------------------------------------------
    def _audit(
        self, action: str, phase: str, actor: str, detail: str = "", ok: bool | None = None
    ) -> bool:
        return self.node.audit.write(
            id=self._cycle,
            host=self.cfg.id,
            action=action,
            phase=phase,
            actor=actor,
            detail=detail,
            ok=ok,
            dry_run=True if self.node.dry_run else None,
        )

    async def _act(
        self, name: str, fn: Callable[[], Awaitable[None]], actor: str, strict: bool = False
    ) -> None:
        """Run one actuation: refused on hold, written before and after, never silent."""
        if self.node.hold:
            raise Held("the node is on hold")
        if not self._audit(name, "request", actor) and strict:
            raise AuditUnavailable(f"audit log not writable, refusing {name}")
        try:
            await fn()
        except Exception as e:
            self._audit(name, "failed", actor, detail=f"{type(e).__name__}: {e}"[:200])
            raise
        self._audit(name, "done", actor)

    def _guard_manual(self, name: str, actor: str) -> None:
        refusal: Exception | None = None
        now = time.monotonic()
        while self._manual_times and now - self._manual_times[0] > self.node.manual_window_sec:
            self._manual_times.popleft()
        if self.node.hold:
            refusal = Held("the node is on hold: release it first")
        elif len(self._manual_times) >= self.node.manual_limit:
            refusal = RateLimited(
                f"{self.node.manual_limit} manual power actions in {self.node.manual_window_sec:g}s"
                " is the limit for this host"
            )
        if refusal is not None:
            self._cycle = secrets.token_hex(6)
            self._audit(name, "refused", actor, detail=str(refusal))
            self._cycle = None
            raise refusal
        self._manual_times.append(now)
        self._cycle = secrets.token_hex(6)

    # -- helpers ---------------------------------------------------------------------
    def event(self, msg: str, level: int = logging.INFO) -> None:
        log.log(level, "%s: %s", self.cfg.id, msg)
        self.last_event = msg
        self.events.append({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "msg": msg})

    def _set(self, state: State, why: str = "") -> None:
        if state != self.state:
            self.event(f"{self.state.value} -> {state.value}" + (f" ({why})" if why else ""))
            self.state = state
        self.on_change(self)

    def _persist(self) -> None:
        d = self.store.host(self.cfg.id)
        d["watchdog_enabled"] = self.watchdog_enabled
        d["reboot_count"] = self.reboot_count
        self.store.save()

    def _grace(self, state: State, secs: float, why: str) -> None:
        self.deadline = time.monotonic() + secs
        self.ok_streak = 0
        self.saw_down = False
        self._set(state, why)

    async def _sleep(self, secs: float) -> None:
        """Sleep that wakes early on a command and keeps last_tick fresh for the systemd watchdog."""
        end = time.monotonic() + secs
        while True:
            self.last_tick = time.monotonic()
            left = end - time.monotonic()
            if left <= 0 or self._wake.is_set():
                break
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), min(left, 5.0))
        self._wake.clear()

    async def _check(self) -> bool:
        h = await self.health_fn(self.cfg)
        self.last_health = h
        changed = h.ok != self.reachable
        self.reachable = h.ok
        if h.ok:
            self.ok_streak += 1
            self.failures = 0
        else:
            self.ok_streak = 0
            self.saw_down = True
            self.failures += 1
        if changed:
            self.event("host reachable" if h.ok else "host not reachable")
            self.on_change(self)
        return h.ok

    def status(self) -> dict[str, Any]:
        b = self.backend
        left = (
            max(0.0, self.deadline - time.monotonic())
            if self.state in (State.BOOT_GRACE, State.POST_REBOOT_GRACE, State.BACKOFF)
            else 0.0
        )
        return {
            "id": self.cfg.id,
            "name": self.cfg.name,
            "address": self.cfg.address,
            "backend": self.cfg.power.backend,
            "state": self.state.value,
            "reachable": self.reachable,
            "power": b.power_state(),
            "watchdog_enabled": self.watchdog_enabled,
            "reboot_count": self.reboot_count,
            "held": self.node.hold,
            "consecutive_failures": self.failures,
            "recovery_attempts": self.attempts,
            "grace_remaining_sec": round(left),
            "ping": None if self.last_health is None else self.last_health.ping,
            "tcp": None if self.last_health is None else self.last_health.tcp,
            "last_event": self.last_event,
            "capabilities": {
                "graceful": b.can_graceful,
                "hard": b.can_hard,
                "wol": bool(self.cfg.mac),
                "sense": b.can_sense,
            },
        }

    # -- main loop -------------------------------------------------------------------
    async def run(self) -> None:
        self.backend.start()
        if self.state == State.MAINTENANCE:
            self.event("watchdog disabled (maintenance)")
        else:
            self.event(f"starting, boot grace {self.cfg.boot_grace_sec:.0f}s")
        if self.state == State.BOOT_GRACE:
            self._grace(State.BOOT_GRACE, self.cfg.boot_grace_sec, "")
        while True:
            try:
                await self._step()
            except asyncio.CancelledError:
                raise
            except Held:
                self.event("recovery stopped: the node is on hold", logging.WARNING)
                self._cycle = None
                self._set(State.MONITORING, "node on hold")
                await self._sleep(self.cfg.check_interval_sec)
            except Exception:
                log.exception("%s: state machine error", self.cfg.id)
                await self._sleep(5)

    async def _step(self) -> None:
        if self._force is not None:
            forced, self._force = self._force, None
            if forced == State.MAINTENANCE:
                self._set(State.MAINTENANCE, "watchdog disabled")
            elif forced == State.POST_REBOOT_GRACE:
                self._grace(State.POST_REBOOT_GRACE, self.cfg.boot_grace_sec, "manual power action")
            elif forced == State.MONITORING:
                self.failures = 0
                self.attempts = 0
                self._set(State.MONITORING, "watchdog enabled")
            return
        s, c = self.state, self.cfg
        if s == State.MAINTENANCE:
            await self._check()
            await self._sleep(c.check_interval_sec)
        elif s in (State.BOOT_GRACE, State.POST_REBOOT_GRACE):
            await self._grace_step()
        elif s == State.MONITORING:
            await self._monitor_step()
        elif s == State.GRACEFUL_RECOVERY:
            await self._graceful_recovery()
        elif s == State.HARD_RECOVERY:
            await self._hard_recovery()
        elif s == State.BACKOFF:
            await self._backoff_step()

    async def _grace_step(self) -> None:
        ok = await self._check()
        # Post-reboot: only trust "healthy" after we have seen the host go down.
        trust = self.saw_down or self.state == State.BOOT_GRACE
        if ok and trust and self.ok_streak >= 2:
            self._finish_grace(True, "healthy, ending grace early")
        elif time.monotonic() >= self.deadline:
            self._finish_grace(ok, "grace over")
        else:
            await self._sleep(
                min(self.cfg.check_interval_sec, 15, max(0.0, self.deadline - time.monotonic()))
            )

    def _finish_grace(self, ok: bool, why: str) -> None:
        was_post = self.state == State.POST_REBOOT_GRACE
        if was_post and self._cycle is not None:
            self._audit("recover", "outcome", "auto", detail="host is back" if ok else why, ok=ok)
            self._cycle = None
        if ok:
            self.attempts = 0
            self.failures = 0
            if was_post:
                self.event("recovery succeeded: host is back")
            self._set(State.MONITORING, why)
        elif was_post and self.attempts:
            self.event("host did not come back after the recovery attempt", logging.WARNING)
            self._enter_backoff()
        else:
            self.failures = 0  # misses during the grace period do not count towards recovery
            self._set(State.MONITORING, why)

    async def _monitor_step(self) -> None:
        ok = await self._check()
        if ok:
            self.attempts = 0
        elif self.failures >= self.cfg.max_failures:
            if not self.watchdog_enabled:
                self._set(State.MAINTENANCE)
            elif self.node.hold:
                if not self._hold_noted:
                    self._hold_noted = True
                    self.event("recovery suppressed: the node is on hold", logging.WARNING)
            else:
                self._hold_noted = False
                self.event(
                    f"{self.failures} consecutive failed checks, starting recovery", logging.WARNING
                )
                self._cycle = secrets.token_hex(6)
                self._audit("recover", "request", "auto", detail=f"{self.failures} failed checks")
                self._set(State.GRACEFUL_RECOVERY)
                return
        await self._sleep(self.cfg.check_interval_sec)

    def _enter_backoff(self) -> None:
        bo = self.cfg.backoff_sec
        delay = bo[min(max(self.attempts, 1) - 1, len(bo) - 1)]
        self.deadline = time.monotonic() + delay
        self.ok_streak = 0
        self._set(
            State.BACKOFF, f"waiting {delay:g}s before the next attempt (attempt {self.attempts})"
        )

    async def _backoff_step(self) -> None:
        ok = await self._check()
        if ok and self.ok_streak >= 2:
            self.attempts = 0
            self._set(State.MONITORING, "host came back by itself")
        elif time.monotonic() >= self.deadline:
            self.failures = max(0, self.cfg.max_failures - 1)  # one more miss retriggers recovery
            self._set(State.MONITORING, "backoff over")
        else:
            await self._sleep(
                min(self.cfg.check_interval_sec, 60, max(0.0, self.deadline - time.monotonic()))
            )

    # -- recovery --------------------------------------------------------------------
    async def _graceful_recovery(self) -> None:
        b, c = self.backend, self.cfg
        if self._lock.locked():
            await self._sleep(1)
            return
        async with self._lock:
            self.attempts += 1
            state = b.power_state()
            try:
                if state is False:
                    # Host is powered off and the watchdog is on: that is an unintended outage.
                    self.event("power LED is off: powering the host on", logging.WARNING)
                    await self._act("power_on", b.power_on, "auto")
                    self.reboot_count += 1
                    self._persist()
                    self._grace(State.POST_REBOOT_GRACE, c.boot_grace_sec, "power on sent")
                    return
                if not (b.can_graceful or c.power.backend == "wol"):
                    self._set(State.HARD_RECOVERY, "no graceful method on this backend")
                    return
                if c.power.backend == "wol":
                    self.event(
                        "sending Wake-on-LAN (this backend cannot do anything else)",
                        logging.WARNING,
                    )
                    await self._act("wol", b.wol, "auto")
                    self.reboot_count += 1
                    self._persist()
                    self._grace(State.POST_REBOOT_GRACE, c.boot_grace_sec, "wol sent")
                    return
                self.event("graceful recovery: ACPI power-button press", logging.WARNING)
                await self._act("graceful", b.graceful, "auto")
            except Unsupported as e:
                self.event(str(e), logging.ERROR)
                self._enter_backoff()
                return
        # Wait for the host to react (outside the lock: manual actions may still be refused by state).
        end = time.monotonic() + c.graceful_timeout_sec
        shut_down = False
        while time.monotonic() < end:
            await self._sleep(min(2.0, c.check_interval_sec))
            if self._force is not None:
                return
            if b.can_sense and b.power_state() is False:
                shut_down = True
                break
            if (await self._check()) and self.ok_streak >= 2:
                self.event("host answered again after the power-button press; no reboot needed")
                self._audit("recover", "outcome", "auto", detail="host answered again", ok=True)
                self._cycle = None
                self.attempts = 0
                self._set(State.MONITORING, "recovered")
                return
        if shut_down:
            self.event("host shut down gracefully; powering it back on")
            await self._sleep(c.power_on_delay_sec)
            async with self._lock:
                await self._act("power_on", b.power_on, "auto")
            self.reboot_count += 1
            self._persist()
            self._grace(State.POST_REBOOT_GRACE, c.boot_grace_sec, "power on sent")
        else:
            self.event(
                f"no reaction within {c.graceful_timeout_sec:.0f}s, escalating", logging.WARNING
            )
            self._set(State.HARD_RECOVERY, "graceful timeout")

    async def _hard_recovery(self) -> None:
        b = self.backend
        async with self._lock:
            try:
                self.event("hard recovery: forced power cycle", logging.WARNING)
                await self._act("hard", b.hard, "auto")
            except Unsupported as e:
                self.event(f"{e}; waiting for backoff", logging.ERROR)
                self._enter_backoff()
                return
        self.reboot_count += 1
        self._persist()
        self._grace(State.POST_REBOOT_GRACE, self.cfg.boot_grace_sec, "hard cycle done")

    # -- commands (API / MQTT) -------------------------------------------------------
    def _begin_manual(self) -> None:
        if self._lock.locked():
            raise Busy(f"{self.cfg.id}: another power action is running")

    async def manual_graceful(self, actor: str = "api") -> str:
        self._begin_manual()
        self._guard_manual("graceful", actor)
        b = self.backend
        async with self._lock:
            was_up = bool(self.reachable)
            if b.power_state() is False:
                self.event("manual: power-on pulse")
                await self._act("power_on", b.power_on, actor, strict=True)
                self._after_manual_start(count=True)
                return "power-on pulse sent"
            self.event("manual: graceful power toggle")
            await self._act("graceful", b.graceful, actor, strict=True)
            if was_up and self.cfg.auto_maintenance_on_manual_off:
                self._set_watchdog(False, "manual shutdown requested")
                self._cycle = None
                return "graceful shutdown requested; watchdog switched to maintenance"
            return "power-button pulse sent"

    async def manual_hard(self, actor: str = "api") -> str:
        self._begin_manual()
        self._guard_manual("hard", actor)
        async with self._lock:
            self.event("manual: hard power cycle", logging.WARNING)
            await self._act("hard", self.backend.hard, actor, strict=True)
        self._after_manual_start(count=True)
        return "hard power cycle done"

    async def manual_wol(self, actor: str = "api") -> str:
        self._begin_manual()
        self._guard_manual("wol", actor)
        async with self._lock:
            self.event("manual: Wake-on-LAN")
            await self._act("wol", self.backend.wol, actor, strict=True)
        self._after_manual_start(count=False)
        return "magic packet sent"

    def _after_manual_start(self, count: bool) -> None:
        if count:
            self.reboot_count += 1
            self._persist()
        if self.watchdog_enabled:
            self._force = State.POST_REBOOT_GRACE
            self._wake.set()
        self.on_change(self)

    def _set_watchdog(self, enabled: bool, why: str) -> None:
        self.watchdog_enabled = enabled
        self._persist()
        self.event(f"watchdog {'enabled' if enabled else 'disabled'} ({why})")
        self._force = State.MONITORING if enabled else State.MAINTENANCE
        self._wake.set()
        self.on_change(self)

    def set_watchdog(self, enabled: bool, why: str = "command") -> None:
        if enabled != self.watchdog_enabled:
            self._cycle = None
            self._audit("watchdog", "done", why, detail="enabled" if enabled else "disabled")
            self._set_watchdog(enabled, why)


# --------------------------------------------------------------------------------------
# Home Assistant MQTT Discovery + control
# --------------------------------------------------------------------------------------
def state_payload(c: HostController) -> dict[str, Any]:
    s = c.status()
    return {
        "state": s["state"],
        "reachable": None if s["reachable"] is None else ("ON" if s["reachable"] else "OFF"),
        "power": None if s["power"] is None else ("ON" if s["power"] else "OFF"),
        "watchdog_enabled": "ON" if s["watchdog_enabled"] else "OFF",
        "reboot_count": s["reboot_count"],
        "last_event": s["last_event"][:250],
        "grace_remaining_sec": s["grace_remaining_sec"],
    }


def build_discovery(cfg: MqttConfig, node: str, h: HostConfig) -> list[tuple[str, dict[str, Any]]]:
    base = f"diy-bmc/{node}"
    st = f"{base}/{h.id}/state"
    avail = f"{base}/availability"
    uid = f"diybmc_{node}_{h.id}"
    device = {
        "identifiers": [uid],
        "name": h.name,
        "manufacturer": "DIY",
        "model": f"diy-bmc ({h.power.backend})",
        "sw_version": __version__,
    }
    common = {"availability_topic": avail, "device": device}
    p = cfg.discovery_prefix
    out: list[tuple[str, dict[str, Any]]] = []

    def add(comp: str, obj: str, body: dict[str, Any]) -> None:
        body = {**common, "unique_id": f"{uid}_{obj}", "object_id": f"{uid}_{obj}", **body}
        out.append((f"{p}/{comp}/{uid}/{obj}/config", body))

    add(
        "binary_sensor",
        "reachable",
        {
            "name": "Host reachable",
            "device_class": "connectivity",
            "state_topic": st,
            "value_template": "{{ value_json.reachable }}",
        },
    )
    if h.power.pwr_led_gpio is not None:
        add(
            "binary_sensor",
            "power",
            {
                "name": "Power state",
                "device_class": "power",
                "state_topic": st,
                "value_template": "{{ value_json.power }}",
            },
        )
    add(
        "sensor",
        "watchdog_state",
        {
            "name": "Watchdog state",
            "device_class": "enum",
            "state_topic": st,
            "options": [s.value for s in State],
            "value_template": "{{ value_json.state }}",
            "icon": "mdi:shield-check",
        },
    )
    add(
        "sensor",
        "reboot_count",
        {
            "name": "Reboot counter",
            "state_topic": st,
            "state_class": "total_increasing",
            "value_template": "{{ value_json.reboot_count }}",
            "icon": "mdi:restart",
        },
    )
    add(
        "sensor",
        "last_event",
        {
            "name": "Last event",
            "state_topic": st,
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.last_event }}",
            "icon": "mdi:text",
        },
    )
    add(
        "switch",
        "watchdog",
        {
            "name": "Watchdog enabled",
            "state_topic": st,
            "command_topic": f"{base}/{h.id}/cmd/watchdog",
            "value_template": "{{ value_json.watchdog_enabled }}",
            "payload_on": "ON",
            "payload_off": "OFF",
            "state_on": "ON",
            "state_off": "OFF",
            "retain": False,
            "icon": "mdi:shield-lock-outline",
        },
    )
    if h.power.backend == "atx_gpio":
        add(
            "button",
            "graceful",
            {
                "name": "Graceful power toggle",
                "command_topic": f"{base}/{h.id}/cmd/graceful",
                "payload_press": "PRESS",
                "retain": False,
                "icon": "mdi:power",
            },
        )
    if h.power.backend in ("atx_gpio", "relay_nc"):
        add(
            "button",
            "hard",
            {
                "name": "Hard power cycle",
                "command_topic": f"{base}/{h.id}/cmd/hard",
                "payload_press": "PRESS",
                "retain": False,
                "icon": "mdi:power-cycle",
            },
        )
    if h.mac:
        add(
            "button",
            "wol",
            {
                "name": "Wake-on-LAN",
                "command_topic": f"{base}/{h.id}/cmd/wol",
                "payload_press": "PRESS",
                "retain": False,
                "icon": "mdi:lan-connect",
            },
        )
    return out


def build_node_discovery(cfg: MqttConfig, node: str) -> list[tuple[str, dict[str, Any]]]:
    """The appliance itself: the hold switch and a count of what needs attention."""
    base = f"diy-bmc/{node}"
    uid = f"diybmc_{node}_node"
    common = {
        "availability_topic": f"{base}/availability",
        "device": {
            "identifiers": [uid],
            "name": f"diy-bmc {node}",
            "manufacturer": "DIY",
            "model": "diy-bmc",
            "sw_version": __version__,
        },
    }
    out = []
    for comp, obj, body in (
        (
            "switch",
            "hold",
            {
                "name": "Hold all power actions",
                "state_topic": f"{base}/state",
                "command_topic": f"{base}/cmd/hold",
                "value_template": "{{ value_json.hold }}",
                "payload_on": "ON",
                "payload_off": "OFF",
                "state_on": "ON",
                "state_off": "OFF",
                "retain": False,
                "icon": "mdi:hand-back-right",
            },
        ),
        (
            "sensor",
            "problems",
            {
                "name": "Problems",
                "state_topic": f"{base}/state",
                "value_template": "{{ value_json.problems }}",
                "json_attributes_topic": f"{base}/state",
                "json_attributes_template": "{{ {'text': value_json.problems_text} | tojson }}",
                "entity_category": "diagnostic",
                "icon": "mdi:alert-circle-outline",
            },
        ),
    ):
        body = {**common, "unique_id": f"{uid}_{obj}", "object_id": f"{uid}_{obj}", **body}
        out.append((f"{cfg.discovery_prefix}/{comp}/{uid}/{obj}/config", body))
    return out


class MqttBridge:
    def __init__(
        self,
        cfg: MqttConfig,
        node: str,
        controllers: dict[str, HostController],
        loop: asyncio.AbstractEventLoop,
        control: Node | None = None,
    ) -> None:
        import paho.mqtt.client as mqtt

        self.cfg, self.node, self.ctrls, self.loop = cfg, node, controllers, loop
        self.control = control
        self.base = f"diy-bmc/{node}"
        self.connected = False
        try:
            self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"diy-bmc-{node}")
        except AttributeError:  # paho 1.x
            self.client = mqtt.Client(client_id=f"diy-bmc-{node}")
        if cfg.username:
            self.client.username_pw_set(cfg.username, cfg.password)
        if cfg.tls:
            self.client.tls_set()
        self.client.will_set(f"{self.base}/availability", "offline", retain=True)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(1, 60)

    def start(self) -> None:
        self.client.connect_async(self.cfg.host, self.cfg.port, keepalive=30)
        self.client.loop_start()

    def stop(self) -> None:
        with contextlib.suppress(Exception):
            if self.connected:
                info = self.client.publish(f"{self.base}/availability", "offline", retain=True)
                end = time.monotonic() + 2  # paho 1.x has no timeout argument for wait_for_publish
                while not info.is_published() and time.monotonic() < end:
                    time.sleep(0.05)
        with contextlib.suppress(Exception):
            self.client.disconnect()
            self.client.loop_stop()

    # paho calls these on its own thread
    def _on_connect(self, client: Any, _u: Any, _f: Any, rc: Any, *_a: Any) -> None:
        if getattr(rc, "is_failure", False) or (isinstance(rc, int) and rc != 0):
            log.error("MQTT connect refused: %s", rc)
            return
        self.connected = True
        log.info("MQTT connected to %s:%d", self.cfg.host, self.cfg.port)
        client.subscribe([(f"{self.base}/+/cmd/+", 0), (f"{self.cfg.discovery_prefix}/status", 0)])
        self.publish_discovery()
        client.publish(f"{self.base}/availability", "online", retain=True)
        for c in self.ctrls.values():
            self.publish_state(c)
        self.publish_node_state()

    def _on_disconnect(self, *_a: Any) -> None:
        self.connected = False
        log.warning("MQTT disconnected")

    def _on_message(self, _c: Any, _u: Any, msg: Any) -> None:
        topic, payload = msg.topic, msg.payload.decode("utf-8", "replace").strip()
        if topic == f"{self.cfg.discovery_prefix}/status":
            if payload == "online":  # Home Assistant restarted: send discovery again
                self.publish_discovery()
                for c in self.ctrls.values():
                    self.publish_state(c)
                self.publish_node_state()
            return
        if msg.retain:
            log.warning("ignoring retained command on %s", topic)
            return
        parts = topic.split("/")
        if parts == ["diy-bmc", self.node, "cmd", "hold"] and self.control is not None:
            if payload in ("ON", "OFF"):
                self.loop.call_soon_threadsafe(self.control.set_hold, payload == "ON", "mqtt")
            return
        if len(parts) != 5 or parts[:2] != ["diy-bmc", self.node] or parts[3] != "cmd":
            return
        ctrl = self.ctrls.get(parts[2])
        if ctrl is None:
            return
        asyncio.run_coroutine_threadsafe(self.handle_command(ctrl, parts[4], payload), self.loop)

    async def handle_command(self, ctrl: HostController, name: str, payload: str) -> None:
        try:
            if name == "watchdog" and payload in ("ON", "OFF"):
                ctrl.set_watchdog(payload == "ON", "mqtt")
            elif payload == "PRESS" and name == "graceful":
                await ctrl.manual_graceful("mqtt")
            elif payload == "PRESS" and name == "hard":
                await ctrl.manual_hard("mqtt")
            elif payload == "PRESS" and name == "wol":
                await ctrl.manual_wol("mqtt")
            else:
                log.warning("%s: ignoring MQTT command %s=%r", ctrl.cfg.id, name, payload)
        except (Busy, Unsupported, Held, RateLimited, AuditUnavailable) as e:
            log.warning("%s: MQTT command %s refused: %s", ctrl.cfg.id, name, e)
        except Exception:
            log.exception("%s: MQTT command %s failed", ctrl.cfg.id, name)

    def publish_discovery(self) -> None:
        for topic, body in build_node_discovery(self.cfg, self.node):
            self.client.publish(topic, json.dumps(body), retain=True)
        for c in self.ctrls.values():
            for topic, body in build_discovery(self.cfg, self.node, c.cfg):
                self.client.publish(topic, json.dumps(body), retain=True)

    def publish_state(self, c: HostController) -> None:
        if self.connected:
            self.client.publish(
                f"{self.base}/{c.cfg.id}/state", json.dumps(state_payload(c)), retain=True
            )

    def publish_node_state(self) -> None:
        if self.connected and self.control is not None:
            problems = self.control.problems()
            body = {
                "hold": "ON" if self.control.hold else "OFF",
                "problems": len(problems),
                "problems_text": ("; ".join(problems) or "none")[:250],
            }
            self.client.publish(f"{self.base}/state", json.dumps(body), retain=True)

    def notify(self, c: HostController) -> None:  # on_change hook, runs on the loop thread
        self.publish_state(c)
        self.publish_node_state()


# --------------------------------------------------------------------------------------
# HTTP API + status page
# --------------------------------------------------------------------------------------
PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>diy-bmc</title><style>body{font:15px system-ui;margin:2rem;max-width:60rem}table{border-collapse:collapse;width:100%}
td,th{padding:.4rem .6rem;border-bottom:1px solid #8884;text-align:left}.ON{color:#1a7f37}.OFF{color:#cf222e}
small{color:#888}</style><h1>diy-bmc <small id=meta></small></h1>
<table id=t><thead><tr><th>Host<th>State<th>Reachable<th>Power<th>Watchdog<th>Reboots<th>Last event</thead><tbody></tbody></table>
<p><small>Read-only. Control with the REST API or Home Assistant.</small></p>
<script>
const tok=new URLSearchParams(location.search).get('token')||'';
async function load(){const r=await fetch('api/status',{headers:tok?{Authorization:'Bearer '+tok}:{}});
if(!r.ok){document.getElementById('meta').textContent='HTTP '+r.status;return}
const d=await r.json();document.getElementById('meta').textContent=d.node_id+(d.dry_run?' - DRY RUN':'')+' v'+d.version;
const b=document.querySelector('#t tbody');b.textContent='';
for(const h of d.hosts){const tr=b.insertRow();
const c=(v,cls)=>{const td=tr.insertCell();td.textContent=v;if(cls)td.className=cls};
const yn=v=>v===null?'?':(v?'ON':'OFF');
c(h.name+' ('+h.address+')');c(h.state);c(yn(h.reachable),yn(h.reachable));c(yn(h.power),yn(h.power));
c(h.watchdog_enabled?'enabled':'disabled');c(h.reboot_count);c(h.last_event)}}
load();setInterval(load,5000);
</script>"""


def build_app(daemon: Daemon) -> Any:
    from aiohttp import web

    cfg = daemon.cfg.http

    def scope(request: Any) -> str | None:
        """operate (api_token), read (read_token), or None. No token configured: operate."""
        if not cfg.api_token and not cfg.read_token:
            return "operate"
        got = request.headers.get("Authorization", "").encode()
        if cfg.api_token and hmac.compare_digest(got, f"Bearer {cfg.api_token}".encode()):
            return "operate"
        if cfg.read_token and hmac.compare_digest(got, f"Bearer {cfg.read_token}".encode()):
            return "read"
        return None

    def denied(request: Any, need: str) -> Any:
        """None when allowed, else the error response. need: 'read' or 'operate'."""
        got = scope(request)
        if got == "operate" or (got == "read" and need == "read"):
            return None
        if got == "read":
            return web.json_response({"error": "this token can only read"}, status=403)
        return web.json_response(
            {"error": "unauthorized"}, status=401, headers={"WWW-Authenticate": "Bearer"}
        )

    def host_or_404(request: Any) -> HostController:
        c = daemon.controllers.get(request.match_info["id"])
        if c is None:
            raise web.HTTPNotFound(
                text=json.dumps({"error": "unknown host"}), content_type="application/json"
            )
        return c

    async def index(_r: Any) -> Any:
        return web.Response(text=PAGE, content_type="text/html")

    def read_guard(request: Any) -> Any:
        return denied(request, "read") if cfg.read_requires_token else None

    async def status(request: Any) -> Any:
        if (bad := read_guard(request)) is not None:
            return bad
        return web.json_response(daemon.status())

    async def host_status(request: Any) -> Any:
        if (bad := read_guard(request)) is not None:
            return bad
        c = host_or_404(request)
        return web.json_response({**c.status(), "events": list(c.events)})

    async def audit(request: Any) -> Any:
        if (bad := denied(request, "read")) is not None:  # always needs a token when one is set
            return bad
        try:
            limit = max(1, min(500, int(request.query.get("limit", "50"))))
        except ValueError:
            return web.json_response({"error": "limit must be a number"}, status=400)
        return web.json_response({"records": daemon.audit.tail(limit)})

    def action(
        fn: Callable[[HostController], Awaitable[str]],
    ) -> Callable[[Any], Awaitable[Any]]:
        async def handler(request: Any) -> Any:
            if (bad := denied(request, "operate")) is not None:
                return bad
            c = host_or_404(request)
            try:
                return web.json_response({"ok": True, "result": await fn(c), "host": c.status()})
            except Busy as e:
                return web.json_response({"ok": False, "error": str(e)}, status=409)
            except Unsupported as e:
                return web.json_response({"ok": False, "error": str(e)}, status=422)
            except Held as e:
                return web.json_response({"ok": False, "error": str(e)}, status=423)
            except RateLimited as e:
                return web.json_response({"ok": False, "error": str(e)}, status=429)
            except AuditUnavailable as e:
                return web.json_response({"ok": False, "error": str(e)}, status=503)

        return handler

    async def watchdog(request: Any) -> Any:
        c = host_or_404(request)
        if request.method == "GET":
            if (bad := read_guard(request)) is not None:
                return bad
            return web.json_response({"watchdog_enabled": c.watchdog_enabled})
        if (bad := denied(request, "operate")) is not None:
            return bad
        try:
            body = await request.json()
            enabled = body["enabled"]
        except Exception:
            enabled = None
        if not isinstance(enabled, bool):
            return web.json_response(
                {"ok": False, "error": 'body must be {"enabled": true|false}'}, status=400
            )
        c.set_watchdog(enabled, "api")
        return web.json_response({"ok": True, "watchdog_enabled": c.watchdog_enabled})

    async def hold(request: Any) -> Any:
        if request.method == "GET":
            if (bad := read_guard(request)) is not None:
                return bad
            return web.json_response({"hold": daemon.node.hold})
        if (bad := denied(request, "operate")) is not None:
            return bad
        try:
            value = (await request.json())["hold"]
        except Exception:
            value = None
        if not isinstance(value, bool):
            return web.json_response(
                {"ok": False, "error": 'body must be {"hold": true|false}'}, status=400
            )
        daemon.node.set_hold(value, "api")
        return web.json_response({"ok": True, "hold": daemon.node.hold})

    app = web.Application()
    app.add_routes(
        [
            web.get("/", index),
            web.get("/api/status", status),
            web.get("/api/audit", audit),
            web.get("/api/hold", hold),
            web.post("/api/hold", hold),
            web.get("/api/host/{id}", host_status),
            web.post("/api/host/{id}/power/graceful", action(lambda c: c.manual_graceful("api"))),
            web.post("/api/host/{id}/power/hard", action(lambda c: c.manual_hard("api"))),
            web.post("/api/host/{id}/wol", action(lambda c: c.manual_wol("api"))),
            web.get("/api/host/{id}/watchdog", watchdog),
            web.post("/api/host/{id}/watchdog", watchdog),
        ]
    )
    return app


# --------------------------------------------------------------------------------------
# systemd notify + daemon
# --------------------------------------------------------------------------------------
def sd_notify(msg: str) -> None:
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    if path.startswith("@"):
        path = "\0" + path[1:]
    with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.sendto(msg.encode(), path)


class Daemon:
    def __init__(
        self, cfg: Config, gpio: Gpio | None = None, health_fn: HealthFn = check_host
    ) -> None:
        self.cfg = cfg
        self.store = StateStore(cfg.state_file)
        self.audit = AuditLog(cfg.audit_file)
        self.node = Node(
            self.store, self.audit, cfg.manual_limit, cfg.manual_window_sec, cfg.dry_run
        )
        self.node.extra_problems = self._runtime_problems
        # GPIO first: every output is claimed idle before any other work.
        self.gpio = gpio or (
            DryRunGpio() if cfg.dry_run else GpiodGpio(find_gpio_chip(cfg.gpio_chip))
        )
        self.controllers: dict[str, HostController] = {}
        self.mqtt: MqttBridge | None = None
        self.tasks: list[asyncio.Task] = []
        self._runner: Any = None
        self._health_fn = health_fn
        self.started = time.time()

    def _runtime_problems(self) -> list[str]:
        out = []
        if self.cfg.mqtt.enabled and not (self.mqtt and self.mqtt.connected):
            out.append("MQTT is not connected")
        return out

    def status(self) -> dict[str, Any]:
        return {
            "hold": self.node.hold,
            "problems": self.node.problems(),
            "version": __version__,
            "node_id": self.cfg.node_id,
            "dry_run": self.cfg.dry_run,
            "uptime_sec": int(time.time() - self.started),
            "state_problem": self.store.problem,
            "mqtt_connected": bool(self.mqtt and self.mqtt.connected),
            "hosts": [c.status() for c in self.controllers.values()],
        }

    def build(self) -> None:
        for h in self.cfg.hosts:
            backend = make_backend(h, self.gpio, self.cfg.dry_run)
            self.controllers[h.id] = HostController(
                h, backend, self.store, self._health_fn, node=self.node
            )
        if isinstance(self.gpio, DryRunGpio) and self.gpio.input_provider is None:
            # Bench mode: simulated PWR_LED. always_on mimics a hung host (LED lit, no answer),
            # which exercises graceful -> hard escalation; follow_host mimics a clean power-off.
            mode = self.cfg.dry_run_led

            def follow(pin: int) -> bool:
                if mode == "follow_host":
                    return any(
                        bool(c.reachable)
                        for c in self.controllers.values()
                        if c.cfg.power.pwr_led_gpio == pin
                    )
                return mode == "always_on"

            self.gpio.input_provider = follow

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.build()
        if self.cfg.mqtt.enabled:
            self.mqtt = MqttBridge(
                self.cfg.mqtt, self.cfg.node_id, self.controllers, loop, self.node
            )
            for c in self.controllers.values():
                c.on_change = self.mqtt.notify
            self.node.on_change = self.mqtt.publish_node_state
            self.mqtt.start()
        for c in self.controllers.values():
            self.tasks.append(loop.create_task(c.run(), name=f"host-{c.cfg.id}"))
        if self.cfg.http.enabled:
            from aiohttp import web

            h = self.cfg.http
            self._runner = web.AppRunner(build_app(self), access_log=None)
            await self._runner.setup()
            await web.TCPSite(self._runner, h.host, h.port).start()
            log.info("HTTP API on http://%s:%d/", h.host, h.port)
        self.tasks.append(loop.create_task(self._heartbeat(), name="sd-watchdog"))
        mode = " (DRY RUN)" if self.cfg.dry_run else ""
        sd_notify(f"READY=1\nSTATUS={len(self.controllers)} host(s){mode}")

    async def _heartbeat(self) -> None:
        wd = int(os.environ.get("WATCHDOG_USEC", "0")) / 1e6
        period = max(1.0, wd / 2) if wd else 10.0
        while True:
            now = time.monotonic()
            stuck = [c.cfg.id for c in self.controllers.values() if now - c.last_tick > 180]
            if stuck:
                log.error(
                    "host loop(s) not ticking: %s. Withholding the systemd watchdog.",
                    ", ".join(stuck),
                )
            elif wd:
                sd_notify("WATCHDOG=1")
            await asyncio.sleep(period)

    async def stop(self) -> None:
        sd_notify("STOPPING=1")
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self._runner:
            await self._runner.cleanup()
        if self.mqtt:
            self.mqtt.stop()
        self.gpio.close()  # outputs back to idle, then released
        log.info("stopped; all outputs idle")


async def amain(cfg: Config) -> None:
    try:
        d = Daemon(cfg)
    except (ImportError, OSError) as e:
        print(
            f"cannot start: {e}. Real GPIO needs python3-libgpiod and access to /dev/gpiochip*; "
            "use dry_run: true on a machine without them.",
            file=sys.stderr,
        )
        raise SystemExit(3) from e
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await d.start()
    await stop.wait()
    await d.stop()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DIY BMC watchdog daemon")
    ap.add_argument("--config", default="/etc/diy-bmc/config.yaml")
    ap.add_argument("--check-config", action="store_true", help="validate the config and exit")
    ap.add_argument(
        "--skip-secret-files",
        action="store_true",
        help="with --check-config: do not read the token and password files (they may not exist yet)",
    )
    ap.add_argument(
        "--print-settings",
        action="store_true",
        help="print the few settings the deploy script needs (no secrets) and exit",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="force dry_run on, whatever the file says"
    )
    ap.add_argument("--version", action="version", version=__version__)
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config, read_secrets=not a.skip_secret_files)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    if a.dry_run:
        cfg.dry_run = True
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO), format="%(levelname)s %(message)s"
    )  # journald adds the timestamp
    if (
        cfg.http.enabled
        and not cfg.http.api_token
        and not cfg.http.allow_unauthenticated
        and not a.skip_secret_files
    ):
        print(
            f"config error: http.api_token is required: put it in {SECRET_FILES['http']} next to the config "
            "(or http.allow_unauthenticated: true on a bench)",
            file=sys.stderr,
        )
        return 2
    if a.print_settings:
        # KEY=value lines for the deploy script: nothing secret, nothing free-form
        print(f"node_id={cfg.node_id}")
        print(f"dry_run={str(cfg.dry_run).lower()}")
        print(f"http_enabled={str(cfg.http.enabled).lower()}")
        print(f"http_port={cfg.http.port}")
        print(f"mqtt_enabled={str(cfg.mqtt.enabled).lower()}")
        print(f"mqtt_auth={str(cfg.mqtt.enabled and bool(cfg.mqtt.username)).lower()}")
        print(f"hosts={len(cfg.hosts)}")
        return 0
    if a.check_config:
        print(f"config ok: {len(cfg.hosts)} host(s), dry_run={cfg.dry_run}")
        return 0
    if cfg.dry_run:
        log.warning("DRY RUN: no GPIO will be driven and no packets sent")
    asyncio.run(amain(cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
