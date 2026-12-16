# DIY BMC (diy-bmc)

A standalone BMC / IPMI-style controller for a dedicated Raspberry Pi (Raspberry Pi OS Lite). It
watches Linux hosts on your LAN, recovers hangs in two stages, and shows each host in Home Assistant
(HAOS) as one Device over MQTT Discovery. It does not run on HAOS, so HAOS updates and reboots never
take out-of-band recovery down. It is a separate kind of node from the Frigate server: it runs no
Frigate, no Docker and no Telegram bot.

```
bmc/
  bmc_daemon.py          the whole daemon (Python 3.9+, asyncio)
  config.example.yaml    start your own config from this
  diy-bmc.service        systemd unit (Type=notify, watchdog)
  ser2net.yaml           serial-over-LAN for one host
  requirements.txt
lib/bmc.sh               the deploy step: ./deploy-edge-server.sh --bmc
tests/test_bmc_daemon.py tests/test_bmc_deploy.py
```

## Deploy on a fresh Pi

1. Flash Raspberry Pi OS Lite (64-bit) with Raspberry Pi Imager. In its settings give the Pi a host name,
   a user, your SSH key and the network. Boot it and `ssh` in.
2. Get the code:
   ```bash
   sudo apt update && sudo apt install -y git
   git clone https://github.com/realsystem/edge_server.git && cd edge_server
   ```
3. Write your config. Keep `dry_run: true` until the checklist below says otherwise:
   ```bash
   cp bmc/config.example.yaml ~/bmc.yaml && nano ~/bmc.yaml
   ```
4. Deploy:
   ```bash
   sudo ./deploy-edge-server.sh --bmc-config ~/bmc.yaml
   ```
   It checks the config first (an invalid one changes nothing), installs the packages, makes the `diy-bmc`
   user, installs the daemon and its unit, turns on the Pi's hardware watchdog, sets up the firewall (SSH
   from anywhere, the API from the local network and Tailscale only) and Tailscale, starts the service and
   waits until its API answers. It asks for the MQTT password if the config uses MQTT with a username, and
   for a Tailscale key (Enter skips it). A new API token is printed once at the end.
5. If it says to reboot (the watchdog line in the boot config was added), run `sudo reboot` once.

Update later: `git pull && sudo ./deploy-edge-server.sh --bmc`. The deploy is idempotent: a second run
changes nothing and restarts nothing. Your `/etc/diy-bmc/config.yaml` is replaced by a new `--bmc-config`
only if you have not edited it by hand; otherwise the new one is written next to it as `config.yaml.new`.

| Setting (environment variable) | Meaning |
|---|---|
| `BMC_CONFIG_FILE` or `--bmc-config` | the config to install; a copy is kept, so later runs need no flag |
| `BMC_API_TOKEN` | use this API token instead of a generated one |
| `BMC_MQTT_PASSWORD` | the MQTT password for an unattended run (otherwise it asks) |
| `BMC_HW_WATCHDOG=false` | leave the Pi's hardware watchdog alone (default true) |
| `BMC_SER2NET=true`, `BMC_SERIAL_DEVICE=/dev/serial/by-id/...` | serial-over-LAN (see E below); `BMC_SERIAL_LISTEN` (default `127.0.0.1`) |
| `HEARTBEAT=true`, `HEARTBEAT_URL_FILE=...` | the off-site heartbeat of `ops/heartbeat/`, as on any node |

The token and the password are never in `config.yaml`, in the log, in `deploy.env` or on a command line.
They are files next to the config, readable by root and the service only: `/etc/diy-bmc/api-token` and
`/etc/diy-bmc/mqtt-password`. After a BMC deploy, a plain `./deploy-edge-server.sh` refuses to run (it
would install Frigate on this Pi); use `--bmc`, or `DEPLOY_PROFILE=full` if you really mean it.

## How it behaves

Per host, one state machine: `BOOT_GRACE -> MONITORING -> GRACEFUL_RECOVERY -> HARD_RECOVERY ->
POST_REBOOT_GRACE -> BACKOFF`, plus `MAINTENANCE`.

* **Checks:** ICMP ping and/or a TCP port every `interval_sec` (60). `max_failures` (3) misses in a row start recovery.
* **Stage 1, graceful:** a 300 ms `PWR_SW` pulse (ACPI). If the PWR_LED goes off, the host shut down; after
  `power_on_delay_sec` a second 300 ms pulse powers it on. If the host answers again, nothing else happens.
  If nothing changes within `graceful_timeout_sec` (90), go to stage 2.
* **Stage 2, hard:** hold `PWR_SW` 5000 ms, pause 5000 ms, pulse 300 ms. For `relay_nc`, the relay cuts power for `relay_off_sec`.
* **After a recovery:** wait `boot_grace_sec` (300). If the host is not back, back off 5 m, 15 m, 30 m, 1 h, 6 h (the last value repeats), then try again.
  A host that comes back resets the counter.
* **PWR_LED already off:** the host is powered off while the watchdog is on, so it gets one power-on pulse, not a shutdown sequence.
* **Maintenance:** the "Watchdog enabled" switch (HA) or `POST /api/host/<id>/watchdog` turns the watchdog off. It is saved in
  `state.json`, so it survives a Pi reboot. A graceful toggle sent while the host is up also turns it off
  (`auto_maintenance_on_manual_off`), so shutting a host down from HA is not undone.
* **Unreadable `state.json`:** it is kept as `state.json.unreadable-<time>` and every host starts in MAINTENANCE until you
  re-enable it. The daemon never guesses that a host may be powered on.
* **Safety:** outputs are requested already idle, put back to idle on exit, and only driven inside a per-host lock.
  Retained MQTT commands are ignored, so an old button press cannot fire after a reconnect.

Backends: `atx_gpio` (power, optional reset, optional PWR_LED sense), `relay_nc` (cut power, hard only), `wol` (wake only).

## Checklist

Do these in order after the deploy. Stop at the first failure. Edit `/etc/diy-bmc/config.yaml`, then
`sudo systemctl restart diy-bmc` (or change your source file and deploy again).

**A. Dry run (no wiring needed)**
1. `python3 /opt/diy-bmc/bmc_daemon.py --config /etc/diy-bmc/config.yaml --check-config` prints `config ok`.
2. With `dry_run: true`, the log shows `[dry-run] GPIO n requested as output, idle` for every pin.
3. Point one host at an address that does not answer. After about `max_failures x interval_sec` plus the boot grace,
   the log shows `ACPI power-button press`, a 300 ms `ACTIVE` blip on the pin, `escalating`, then the hard cycle (hold, wait, pulse).
   `gpio.dry_run_led: always_on` imitates a hung host; `always_off` imitates a powered-off one (one power-on pulse).
4. `TOKEN=$(sudo cat /etc/diy-bmc/api-token); curl -H "Authorization: Bearer $TOKEN" http://bmc:8080/api/status` shows `"dry_run": true` and the host state.
   `curl -X POST -H "Authorization: Bearer $TOKEN" http://bmc:8080/api/host/nas/power/hard` logs a dry-run hard cycle.
5. Toggle the watchdog off, take the host down: no pulses. `sudo reboot` the Pi: it comes back still in `MAINTENANCE`.

**B. Wiring (Pi powered, host unplugged from the optocouplers)**

PC817 (DIP-4, notch/dot at pin 1): 1 anode, 2 cathode, 3 emitter, 4 collector.

| Function | Pi side (input LED) | Host side (output transistor) |
|---|---|---|
| `PWR_SW` | GPIO 17 -> 330 ohm -> pin 1; pin 2 -> Pi GND; 10 k from GPIO 17 to GND | pin 4 -> `PWR_SW` pin that sits at 3.3 V or 5 V; pin 3 -> the other pin (ground side) |
| `RST_SW` | GPIO 27, same as above | same, on the `RST_SW` header |
| `PWR_LED` sense | pin 1 <- header `PWR_LED+` through 1 k; pin 2 -> `PWR_LED-` | pin 3 -> Pi GND; pin 4 -> GPIO 22 (internal pull-up on). Lit LED reads low, so `pwr_led_active_low: true` |

* Measure the two `PWR_SW` pins with a multimeter first (host in standby) to find which is the high one. A reversed
  transistor still works on most boards, but check the polarity on yours.
* Use GPIO 9 or higher for outputs. GPIO 0-8 are pulled up at reset and would press the button every time the Pi reboots.
  The 10 k pull-down keeps the opto off while the Pi boots or its watchdog resets it.
* Never connect the Pi's 5 V or 3.3 V to the host side. The optocoupler is the isolation.
* `relay_nc`: switch the DC side of the mini PC's adapter, not mains, unless you are qualified to wire mains. Use a relay
  board with its own driver. Wire the NC and COM contacts in series with the feed. Energising the relay cuts power. Many boards are
  active-low (`relay_active_low: true`). In the BIOS set "Restore on AC Power Loss" to "Power On".

**C. Live bench test (host not wired, or a spare PC)**
1. Set `dry_run: false`, restart. Put a multimeter in continuity mode across opto pins 3-4 (no host connected).
   Idle: open circuit, also while you `sudo systemctl restart diy-bmc` and `sudo reboot` the Pi.
2. `POST .../power/graceful`: continuity for about 0.3 s. `POST .../power/hard`: about 5 s, a 5 s gap, then 0.3 s.
3. Connect a spare host. Check that the PWR_LED reading matches (`"power"` in `/api/status`) with the host on and off.
4. Pull the spare host's network cable. Confirm the graceful pulse, and after `graceful_timeout_sec` the hard cycle.
5. Only then wire the real host.

**D. Pi self-protection**

The deploy already did this (`BMC_HW_WATCHDOG`): a systemd drop-in with `RuntimeWatchdogSec=15s`, and
`dtparam=watchdog=on` in the boot config. Check it:
```bash
ls -l /dev/watchdog && sudo wdctl             # the bcm2835 timer allows at most 15 s
systemctl show -p RuntimeWatchdogUSec -p WatchdogUSec diy-bmc
```
The unit uses `Type=notify` and `WatchdogSec=60`. The daemon sends `WATCHDOG=1` only while every host loop is still ticking,
so a stuck loop gets the service restarted.

**E. Serial-over-LAN (optional)**
On the Linux host:
```bash
sudo systemctl enable --now serial-getty@ttyS0.service
sudoedit /etc/default/grub      # set the lines below, then: sudo update-grub
#   GRUB_CMDLINE_LINUX="console=tty0 console=ttyS0,115200n8"
#   GRUB_TERMINAL="console serial"
#   GRUB_SERIAL_COMMAND="serial --speed=115200 --unit=0 --word=8 --parity=no --stop=1"
```
Many mini PCs have no UART header. This needs a real serial port (or an RS-232/TTL header) on the host.
On the Pi, find the adapter (`ls -l /dev/serial/by-id/`) and deploy again with it:
`sudo BMC_SER2NET=true BMC_SERIAL_DEVICE=/dev/serial/by-id/usb-... ./deploy-edge-server.sh --bmc`. That installs ser2net and writes
`/etc/ser2net.yaml` from `bmc/ser2net.yaml` (an existing one is kept as `/etc/ser2net.yaml.orig`). Wire adapter TX to host RX, RX to TX,
GND to GND, and match the voltage level.
Test: `ssh -L 2000:127.0.0.1:2000 pi@bmc`, then `nc 127.0.0.1 2000` and press Enter. You should see a login prompt.
The port is bound to localhost on purpose: it is a root console with no login in front of it. `BMC_SERIAL_LISTEN` changes it.

**F. Home Assistant**
1. In HAOS: Settings, Add-ons, install "Mosquitto broker", create a user for `diy-bmc`, and add the MQTT integration. Put the broker address and that user in your config (`mqtt.enabled: true`, `host`, `username`) and deploy again: it asks for the password.
2. `mosquitto_sub -h BROKER -u USER -P PASS -t 'diy-bmc/#' -t 'homeassistant/+/diybmc_#' -v` shows `availability online`,
   one retained `.../config` per entity, and a `.../<host>/state` JSON.
3. Settings, Devices & services, MQTT: one Device per host (NAS, Mini PC, ...) with Host reachable, Power state (only with a PWR_LED pin),
   Watchdog state, Reboot counter, Last event, a Watchdog enabled switch, and the buttons your backend supports.
4. Flip the switch: `state.json` changes and the Watchdog state shows `MAINTENANCE`. Press a button while `dry_run: true`: the log shows the dry-run action.
5. Restart the Pi's service: the entities go unavailable and return. Restart Home Assistant: the entities reappear (the daemon re-sends discovery when HA says `online`).

## REST API

All POSTs need `Authorization: Bearer <token from /etc/diy-bmc/api-token>` (the operate token). `GET /api/status` and `GET /` need a token only if `read_requires_token: true`. `/etc/diy-bmc/read-token` is a second token that can read but not act: use it for dashboards. `GET /api/audit` always needs one of the two.

| Method and path | Effect |
|---|---|
| `GET /api/status` | all hosts |
| `GET /api/host/<id>` | one host plus its last 50 events |
| `POST /api/host/<id>/power/graceful` | ACPI pulse (or a power-on pulse if the LED says off) |
| `POST /api/host/<id>/power/hard` | forced cycle |
| `POST /api/host/<id>/wol` | magic packet |
| `GET` / `POST /api/host/<id>/watchdog` | read or set, body `{"enabled": true}` |
| `GET` / `POST /api/hold` | read or set the node-wide hold, body `{"hold": true}` |
| `GET /api/audit?limit=50` | the last records of the audit log (at most 500) |

Errors: 401 no token, 403 read-only token used for an action, 404 unknown host, 409 another action is running, 422 the backend cannot do it, 423 the node is on hold, 429 too many manual actions, 503 the audit log cannot be written (manual actions are refused then).

## Control and accountability

* **Audit log** (`audit_file`, JSON lines, rotated to `.1` at 5 MB). A request is written before the pulse, the result after it, and for an automatic recovery the outcome when the grace period ends (host back or not). One `id` ties them together; `actor` is `auto`, `api` or `mqtt`. No token or password is ever written. If the log cannot be written, a manual action is refused (503); automatic recovery goes ahead (a host that is down matters more) and the problem shows in `problems`.
* **Hold** (`POST /api/hold`, the "Hold all power actions" switch in Home Assistant). While on, no pulse is sent: automatic recovery stays quiet (one event says so) and manual actions get 423. Watchdog toggles still work. It is saved in `state.json`, so it survives a restart. An unreadable `state.json` (kept as `state.json.unreadable-<stamp>`) puts the node on hold until you release it, as in the rest of this repo.
* **Rate limit**: `limits.manual_actions` per `limits.window_sec` for each host, so a stuck script or a leaked token cannot cycle a host in a loop.
* **Problems**: `GET /api/status` lists `problems` (unreadable state, audit log not writable, MQTT not connected) and Home Assistant gets a "Problems" sensor.
* **Heartbeat**: set `HEARTBEAT=true` for the deploy so something outside notices when this Pi stops. The deploy summary warns when it is off.

## Limits to know about

* A pulse already running cannot be aborted (a hard cycle takes about 11 s, a relay cycle up to `relay_off_sec`, at most 120 s). A hold stops the next one.
* Still not what the autonomy design asks of a fleet node: there is no gateway with signed decisions or owner approval, no owner code for the hold, no Telegram path (use the heartbeat and Home Assistant), and the BMC is not a `fleet.yaml` role.

* Without a PWR_LED sensor the daemon cannot tell "shut down cleanly" from "ignored the pulse". It waits `graceful_timeout_sec`,
  then runs the hard cycle. That also works on a host that did shut down, but it is slower. Fit the sensor.
* `wol` can only wake a host that is off. It cannot recover a hung one.
* A suspended host whose PWR_LED blinks will flap the power sensor. Raise `led_debounce_ms` above the blink period.
* Ping and TCP success do not prove the host is useful. Use a `tcp_port` for the service you care about.
* Not yet run on real hardware: the libgpiod calls (checked only against stand-in modules for the 1.x and 2.x APIs), the real systemd unit, and a live MQTT broker. The deploy step is tested with stubbed system commands and a real run into a temporary root, not on a clean Pi.
