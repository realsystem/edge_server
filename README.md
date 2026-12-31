# Edge Server

[![Test](https://github.com/realsystem/edge_server/actions/workflows/test.yml/badge.svg)](https://github.com/realsystem/edge_server/actions/workflows/test.yml)

Headless Ubuntu or Debian edge server for Frigate NVR and Tailscale, with optional Home Assistant and
Mosquitto MQTT. Also deploys a DIY BMC on a Raspberry Pi (see below).

**Planned:** a fleet of nodes at one or more sites that watch each other, fix known problems
on their own and report to a Telegram group, configured from one `fleet.yaml`. See the draft
design in [docs/design/edge-system.md](docs/design/edge-system.md) and the example configs in
[examples/](examples/). Not implemented yet; today's deployment works as described below.

## Components

| Component | Purpose | Alternatives | Cost | Complexity |
|-----------|---------|--------------|------|------------|
| **Frigate NVR** | Open-source network video recorder with real-time AI object detection (people, cars, animals). Integrates with IP cameras and sends alerts only when something meaningful happens. | Blue Iris ($70), Shinobi, ZoneMinder, cloud NVRs (Ring, Nest) | Free (benefits from Coral TPU $25-60) | Medium-high |
| **Home Assistant** *(optional, off by default)* | Open-source home automation hub. Unifies smart devices across vendors (Zigbee, Z-Wave, WiFi, Matter) into one dashboard with automations. | openHAB, Hubitat ($150), SmartThings, Apple HomeKit | Free ($6.50/mo optional cloud) | Medium |
| **Mosquitto MQTT** *(optional, off by default)* | Lightweight message broker implementing MQTT protocol. The glue between Frigate, Home Assistant, and IoT sensors via publish/subscribe topics. | EMQX, HiveMQ, RabbitMQ, AWS IoT Core | Free | Low |
| **Tailscale** | Zero-config mesh VPN built on WireGuard. Secure remote access without exposing ports to the internet. | WireGuard (manual), ZeroTier, OpenVPN, Cloudflare Tunnel | Free (personal use) | Very low |

## Lab (test everything on a laptop)

`lab/` runs the node's real bot and compose file in Docker on a laptop, with Frigate and the
host helpers replaced by small stand-ins, so nothing touches real hardware. It is one part of the
[Autonomy lab](https://github.com/realsystem/autonomy/blob/main/design/lab.md) (the `autonomy`
repo runs all parts with one script); it also runs on its own:

```bash
lab/lab.sh up --mock-telegram     # a fake Telegram API; or without it: your own TEST bot token
lab/lab.sh say "/status"          # (mock) talk to the bot; lab/lab.sh replies shows its answers
lab/lab.sh say "/restart frigate $(lab/lab.sh code)"
lab/lab.sh cam cam1_front 0       # a camera loses video
lab/lab.sh down                   # lab/lab.sh reset removes everything
```

What runs: the bot built from this checkout (with `autonomy-core` from `../autonomy`, or the
pinned one with `--pinned`); the `docker-compose.yml` that `deploy-edge-server.sh` would write,
rendered by the production functions in a throwaway container; `frigate-stub` (Frigate's API as
the bot reads it); `host-stub` (runs the real `service-request.py` for `/restart` and `/logs`;
`/reboot` and `/redeploy` are simulated: a fake `/proc/uptime`); and, with `--mock-telegram`,
`telegram-mock`. Needs Docker Compose 2.24+. State is in `~/.autonomy-lab`.

## Plugins

Optional monitoring plugins. They publish to Home Assistant via MQTT when
`INSTALL_MQTT=true`; otherwise their readings are only logged.

| Plugin | Purpose | Requirements |
|--------|---------|--------------|
| **Victron Smart Shunt** | Battery monitor via BLE. Reads voltage, current, SoC from Victron SmartShunt. | Victron SmartShunt with Bluetooth, encryption key from Victron Connect app |
| **Renogy Rover MPPT** | Solar charger monitor via BLE. Reads PV voltage/power, battery status, charge state. | Renogy MPPT controller with BT-2 module |
| **NUT Power Monitor** | Auto-shutdown on power loss. Monitors laptop battery and triggers shutdown after configurable time on battery. | Laptop with battery (Linux) |

## DIY BMC (a Raspberry Pi that recovers other hosts)

[`bmc/`](bmc/README.md) is a separate kind of node: a dedicated Raspberry Pi (Raspberry Pi OS Lite) that watches
Linux hosts on your LAN by ping and TCP, recovers a hung one with an ACPI power-button pulse and then a hard
power cycle (ATX optocouplers, a relay, or Wake-on-LAN), and shows each host in Home Assistant over MQTT
Discovery, so it keeps working when HAOS updates or reboots. The deploy script sets it up on a fresh Pi,
without Docker, Frigate or the bot:

```bash
sudo apt update && sudo apt install -y git
git clone https://github.com/realsystem/edge_server.git && cd edge_server
cp bmc/config.example.yaml ~/bmc.yaml && nano ~/bmc.yaml      # keep dry_run: true at first
sudo ./deploy-edge-server.sh --bmc-config ~/bmc.yaml
```

It checks the config first, installs the daemon as a systemd service with the Pi's hardware watchdog, a firewall
(the API from the local network and Tailscale only) and Tailscale, and waits until the API answers. The API token
and the MQTT password are kept in their own files, never in the config or the log. Wiring, the bench checklist
and Home Assistant steps are in [bmc/README.md](bmc/README.md). It is not a fleet role yet: use it without `--config`.

## Off-site heartbeat monitor and VM helpers

Sites can send a heartbeat to a small VM that is not on the site, which alerts you when the heartbeats stop.
[`ops/monitor/`](ops/monitor/README.md) deploys it (Uptime Kuma behind Caddy, optionally appending to a Caddy that already
runs on the VM), and [`ops/vm/setup-github-key.sh`](ops/vm/setup-github-key.sh) gives a VM a read-only deploy key for one
private repository. [`ops/heartbeat/`](ops/heartbeat/README.md) has the generic senders that make the heartbeats: a systemd timer
for a NAS, the video server or a VM, and a package for any Home Assistant. All of these are Linux-only and idempotent.

The deploy can install the host sender for you, as an opt-in step (off by default):

```bash
sudo -E HEARTBEAT=true HEARTBEAT_URL_FILE=/root/this-hosts-push-url HEARTBEAT_NAME=nvr-1 ./deploy-edge-server.sh
```

`HEARTBEAT_URL_FILE` is a file with this host's push URL (the bare URL, or `KEY=URL` lines with
`HEARTBEAT_URL_KEY=KEY` to pick one); it must be root-owned with mode `600`, or the step is skipped
with a warning. The push URL is a secret: the deploy never reads, prints or logs it, never puts it on a
command line and never saves it. It hands the file's path to `ops/heartbeat/install.sh --url-file`, and
`deploy.env` keeps only `HEARTBEAT`, the file's **path**, the name and the key (so the file must still be
there when `--auto` runs; if it is not, the step warns and the installed sender keeps running).
`HEARTBEAT_NAME` labels the message (default: the host name). Running the deploy again repeats the same
idempotent install; `HEARTBEAT=false` removes a sender this deploy installed (one you installed by hand with
`install.sh` is left alone). Send one test alert end to end as described in
[`ops/heartbeat/README.md`](ops/heartbeat/README.md) before relying on it.

## Quick Start (from laptop)

```bash
# Interactive deployment to target server
./bootstrap.sh 192.168.1.100

# Automated with secrets file
./bootstrap.sh --auto --secrets-file ~/.edge-secrets.env 192.168.1.100

# Dry run to see what would happen
./bootstrap.sh --dry-run 192.168.1.100

# With custom config
./bootstrap.sh --config myserver.cfg 192.168.1.100
```

Requires Python 3.10+. The wrapper script creates a venv automatically.

## Manual Setup Flow

```
Fresh Ubuntu Server → (optional: initial-setup.sh → reboot) → deploy-edge-server.sh
```

For a regular mini PC the deploy script alone is enough; `initial-setup.sh` is only for the three
optional jobs listed in step 3.

## 1. Install Ubuntu Server

- Download [Ubuntu Server](https://ubuntu.com/download/server) 26.04 LTS (24.04 LTS also works)
- Flash to USB with [balenaEtcher](https://etcher.balena.io/)
- Install with:
  - **OpenSSH server enabled**
  - Import SSH keys from GitHub (optional)
  - Skip snaps

## 2. BIOS Settings (before or after Ubuntu install)

- **Power On AC** → Always On (auto-boot after power loss)
- **Enable VT-x** (virtualization)

## 3. Initial Setup (optional)

**Most machines can skip this step** and go straight to the deploy script. `deploy-edge-server.sh`
refreshes the package lists, installs everything it needs itself (curl, git, Docker, Tailscale, ...) and
keeps the system patched through unattended-upgrades. `initial-setup.sh` does three things on top, each
of which you can do another way:

| It can | Skip it if |
|---|---|
| Write a **static IP** (netplan; asks, or `STATIC_IP`, `GATEWAY`, `DNS`) | the router hands out a fixed address (a DHCP reservation works as well) |
| **Format an external drive** for recordings (ext4, **erases it**) and print its UUID for `EXTERNAL_DRIVE_UUID` | the drive is already formatted (the deploy lists the drives and mounts it by UUID), or you have no external drive |
| Run a full `apt upgrade` and add `parted` and `wget` | you don't need them (the deploy needs neither) |

On OpenMediaVault it does none of the network and drive work (OMV owns both).

**Formatting the extra drive with the deploy alone** (no `initial-setup.sh`, nobody at the keyboard):
the deploy can partition and format an empty extra drive itself and mount it as the recordings
folder. It never does so by default; it takes two settings, and the second must repeat the first:

```bash
sudo EXTERNAL_DRIVE_DEVICE=/dev/sdb FORMAT_EXTERNAL_DRIVE=yes-erase-/dev/sdb ./deploy-edge-server.sh
```

**Reusing a disk from an old NAS** (a `zfs_member` partition, no UUID that `blkid` can use): on a
manual run, answer `f` at the "Enter UUID for external storage drive" question. The deploy lists
the disks that are not the system disk and have nothing mounted, with their partitions, asks which
one, and only goes on when you type `yes-erase-/dev/sdX`. It never offers a disk holding `/`,
`/boot` or `/boot/efi` (the boot disk, LVM included), a mounted disk, or one in an imported ZFS pool.
The disk is repartitioned and formatted during the deploy, after the pre-flight checks.

The deploy stops *before changing anything* if the device is not a whole disk (`/dev/sdX`,
`/dev/vdX`, `/dev/nvmeXnY`), is mounted or in use (swap included), holds `/` (the system disk),
already has a file system, RAID/LVM signature or partition table, or if `EXTERNAL_DRIVE_UUID`
already names a drive that exists, or if `EDGE_STORAGE_DIR` (default `/mnt/storage`) already holds
files on the system disk that the new mount would hide (set `EDGE_STORAGE_DIR` to another folder with
`STORAGE_MIGRATE=true` to move them across). A drive with old data is erased only with
`EXTERNAL_DRIVE_ERASE_EXISTING=true` as well. Then it creates a GPT table with one ext4 partition
labelled `nvr-storage`, takes its UUID as `EXTERNAL_DRIVE_UUID` (saved in `deploy.env`) and mounts
it by UUID through `/etc/fstab` with `nofail,noatime`. The device and the confirmation are **never
saved**: on the next run the drive is recognised by its label and left alone, so repeating the same
command line is safe, and `--auto` only mounts. Not available on OpenMediaVault (use its Storage page).
Drives that are already formatted keep working as before with `EXTERNAL_DRIVE_UUID`.

To use `initial-setup.sh`:

```bash
ssh user@<laptop-ip>
# Copy scripts to server first, then:
chmod +x initial-setup.sh deploy-edge-server.sh
sudo ./initial-setup.sh
sudo reboot     # needed for a new static IP; reconnect at that address
```

## 4. Configure Secrets

Use the encrypted secrets manager for credentials:

```bash
# Initialize secrets storage (first time only)
./secrets.sh init

# Edit secrets to add your credentials
./secrets.sh edit

# Or set individual secrets
./secrets.sh set TAILSCALE_AUTH_KEY "tskey-auth-xxxxx"
./secrets.sh set REOLINK_PASS "your-camera-password"
```

## 5. Deploy Stack

```bash
ssh user@<laptop-ip>

# Option A: Interactive (prompts for missing values)
sudo ./deploy-edge-server.sh

# Option B: With secrets loaded
eval "$(./secrets.sh export)"
sudo -E ./deploy-edge-server.sh

# Option C: Batch mode (no prompts)
export BATCH_MODE=true
eval "$(./secrets.sh export)"
sudo -E ./deploy-edge-server.sh
```

By default this deploys **Frigate only**. Add Home Assistant and/or the MQTT
broker with `INSTALL_HOMEASSISTANT=true` / `INSTALL_MQTT=true` (environment, or
`[deploy]` in `bootstrap.cfg`). Turning them off on an existing server removes
their containers but keeps `ha-config/` and `mosquitto/`, so they can be
switched back on later.

`INSTALL_FRIGATE=false` leaves Frigate out, for a server that only runs Home Assistant, the broker or the Telegram bot.
On a server that has Frigate it removes the container and keeps its configuration and the recordings. The setting is saved for
`--auto`; like the others it must be given again on a manual run.

#### Home Assistant and MQTT options

| Setting | Default | |
|---|---|---|
| `HOMEASSISTANT_IMAGE` | `ghcr.io/home-assistant/home-assistant:stable` | Every deploy pulls the image, so `:stable` may upgrade Home Assistant. Name a version (`...:2026.11.3`) to decide that yourself. |
| `PULL_IMAGES` | `always` | `missing` downloads only images that are not on the server yet, so a deploy never upgrades, and restarts, a container by the way. |
| `HOMEASSISTANT_NETWORK` | `bridge` | `host` puts Home Assistant on the server's own network, which device discovery (mDNS, broadcasts) needs. The MQTT broker's address is then `127.0.0.1` instead of `mosquitto`. |
| `HOMEASSISTANT_DEVICES` | | Devices Home Assistant uses, space-separated, for example a Zigbee stick: `/dev/serial/by-id/usb-...`. The container (privileged, as always) then gets the server's `/dev`, so the path is the same inside. One that is not plugged in at deploy time gives a warning. |

They are saved in `deploy.env`. The broker has one account, `MQTT_USER`. For more (one per device or
service), run on the server:

```bash
sudo host/mqtt-user.sh add NAME      # asks for the password; also: remove NAME, list
```

They are kept hashed in `/opt/edge-server/mqtt-users` and survive deploys. Every account can use
every topic.

#### Network boot server on the same machine

`PXE_FIREWALL=true` opens UDP 67, 69 and 4011 and TCP `PXE_HTTP_PORT` (default `8069`) on the local network's
interface, and keeps them open: every deploy resets the firewall. The boot server itself is not part
of this project; `sudo ./deploy pxe-server` in [homelab](https://github.com/realsystem/homelab) sets one up.

#### Other software on the same machine

Every deploy resets the firewall, so a rule added by hand with `ufw allow` is lost. `FIREWALL_ALLOW` keeps it: a list of
`ADDRESS:PORT[/tcp|/udp]`, separated by spaces, each with one IPv4 address or network (default protocol `tcp`). Give it once:
it is saved, and every later deploy applies it again, also a plain `sudo ./deploy-edge-server.sh`. `FIREWALL_ALLOW=""` removes the rules.

```bash
sudo FIREWALL_ALLOW="192.0.2.7:8443 192.0.2.0/24:9100/tcp" ./deploy-edge-server.sh --auto-apply
```

An entry that is not valid is skipped with a warning. A port that Docker publishes (Frigate's 8971, the broker's 1883) bypasses
UFW, so the same list also goes into Docker's own chain:

- For this project's own ports an entry adds to the local network: `198.51.100.7:1883` lets a client outside it reach the broker.
- For a port that another container on this machine publishes, **only the listed addresses reach it**, not the rest of the local
  network or Tailscale, and nobody over IPv6. Name the port on the server's side (`8080` of `-p 8080:80`). The container may be started
  before or after. A connection that is already open stays open. Without an entry such a port is open to the local network and Tailscale.

A listed port of a program that is not in a container is closed over IPv6 too, also for Tailscale; over IPv4 Tailscale still reaches it.

On OpenMediaVault the deploy sets no firewall rules, so the list has no effect there, and the deploy says so.

### Ubuntu or Debian, laptop or server

The deploy script runs on **Ubuntu Server 22.04, 24.04 and 26.04 LTS** (there is no version check, so newer
releases are not blocked; Docker's apt repository is chosen by release codename)
and **Debian 12+** (OpenMediaVault is Debian underneath). It stops on anything else before changing the machine. What
differs between the two (Docker's apt repository, the unattended-upgrades origins, a
package or two) lives in `lib/os/ubuntu.sh` and `lib/os/debian.sh`.

On a manual run it first asks whether the machine is a **laptop** or a **server**,
offering what it detects from the hardware (chassis type, battery):

| | laptop | server (NAS, mini PC, VM) |
|---|---|---|
| Lid close | ignored (keeps running) | left as it is |
| Sleep, suspend, hibernate | switched off | left as they are |
| Power loss monitor (NUT) | offered if there is a battery | not offered (`NUT_POWER_INSTALL=true` forces it) |

`HOST_TYPE=laptop` or `HOST_TYPE=server` answers it in advance; batch runs take the
detected type. The answer is saved, so `--auto` keeps it.

### OpenMediaVault

OpenMediaVault (OMV) keeps its network, firewall, time zone, drive mounts and update policy
in its own database and writes the files behind them itself, so a change made from outside
is lost the next time a setting is saved in its web UI (or leaves the UI out of step with the
machine). When the deploy finds OMV (`/etc/openmediavault/config.xml`) it adds only its own
things (the Docker stack, Tailscale, Frigate, the bot, the helper timers) and leaves these to OMV:

| Left to OMV | What to do instead |
|---|---|
| Firewall: no UFW, and no rule in Docker's `DOCKER-USER` chain (that rule would also cut off your other containers) | Frigate's web UI (port 8971) asks for a login. If the NAS can be reached from outside your LAN, restrict it in OMV (Network > Firewall) |
| Drive mounts and `/etc/fstab` (`EXTERNAL_DRIVE_UUID` is ignored) | The deploy asks for a folder on one of OMV's file systems (`/srv/dev-disk-by-uuid-.../frigate`), or set `EDGE_STORAGE_DIR` |
| System time zone | Set it in OMV; the containers still use `TIMEZONE` |
| Automatic updates (`unattended-upgrades` is not installed or configured) | OMV's Update Management |
| Static IP and drive formatting in `initial-setup.sh` | OMV's Network > Interfaces and Storage pages |
| Installing Docker | Install it with omv-extras first; the deploy stops before changing anything if Docker is missing (a second Docker apt source breaks `apt update`) |

`HOST_PLATFORM=generic` deploys as plain Debian even on OMV; `HOST_PLATFORM=omv` forces the
OMV rules on a machine that is not detected. The setting is saved for `--auto`. The code is in
`lib/platform.sh`.

### Cameras (automatic discovery)

ONVIF cameras on the same network are found and added to Frigate
automatically. Put the camera logins in a `.cam` file next to the scripts, one
login per line, **keyed by the camera's IP address**:

```bash
cat > .cam << 'EOF'
192.168.1.20 admin:password-of-this-camera
192.168.1.21 admin:password-of-another-camera
# optional fallback for cameras without their own line (only the first is used)
admin:common-password
EOF
chmod 600 .cam
```

Each camera is logged in to **once**, with its own line (or the first fallback
line). A wrong password is never retried with other logins, because many cameras
lock the account after a few failed attempts. A camera with no login at all is
listed but never sent one. Reserve the cameras' addresses in your router (DHCP
reservation) so the IP keys stay valid. `--try-all-logins` restores trying every
fallback line, at the risk of locking cameras.

The deploy script then adds every new camera it finds, recording from the
highest-resolution stream and detecting on the lowest. Multicast discovery is
blocked on many networks, so **every camera that has its own IP line in `.cam` is also
asked directly**; the fallback line only helps multicast finds. Cameras already in the
Frigate config (matched by IP) are left alone, and the config is backed up
before any change. `.cam` is git-ignored; a root-only copy is kept at
`/opt/edge-server/.cam`.

The discovery output is written to the deploy log (`/var/log/edge-server-deploy.log`),
passwords replaced by `***`. When a camera listed in `.cam` did not get added the deploy
logs a `WARN` naming the addresses, repeats it at the top of the end-of-deploy summary
and the bot's `/status` shows it under Frigate (`WARNING: camera discovery did not add ...`)
and counts it as a problem, until a later deploy or `discover-cameras.sh` has added them.
Passwords are written to `config.yml` exactly as typed (only `{` and `}` are doubled for
Frigate's own `{FRIGATE_*}` substitution): Frigate URL-encodes them itself, so encoding a
`#` as `%23` by hand makes the camera refuse the login, and repeated refused logins can lock
the camera for a while.

To **change a camera's password**: change it in the camera, then right away in Frigate, in both of the
camera's streams: *Settings > Camera configuration > Streams (FFmpeg)*, replace `*:*` in the address
(how the page shows the login) with `user:new-password`, save and restart Frigate. Or edit `/opt/edge-server/frigate/config.yml` and run
`sudo docker restart frigate`. Letters and digits are the safest password: the web page does not
double `{` and `}`. `config.yml` is where Frigate keeps the logins; `.cam` is only read to find new
cameras, so it can be deleted once they are in Frigate.

To look for cameras again later (e.g. after adding one):

```bash
sudo ./discover-cameras.sh --dry-run          # show what would be added
sudo ./discover-cameras.sh                    # add them and restart Frigate
sudo ./discover-cameras.sh --host 192.168.1.50   # camera on another subnet
sudo ./discover-cameras.sh --verbose --dry-run   # trace every step (debugging)
```

Cameras need ONVIF turned on (Reolink: *Settings > Network > Advanced > Server
settings*). Discovery only reaches cameras on the server's own network
segment; use `--host` for others.

If a camera is found but rejects the login, `--verbose` prints a timestamped
trace to stderr (also `CAM_DEBUG=1`): which logins were loaded, who answered
discovery, each ONVIF call with its HTTP status and the camera's fault text,
and the camera's clock. Passwords are never printed, only their length.

### Telegram bot (`/status`, `/diag`)

Every message the bot sends has the same layout, written once for all the owner's bots in the autonomy repository (`design/telegram-messages.md`, ADR-020): an icon, a title and the node's label in brackets (`Status [example-nvr]`, the label comes from `EDGE_NODE`, `[unnamed]` when unset), a summary, details and an optional next step. Reminders say `(reminder)`, tests start with `TEST - not a real alert`. The text is built in `telegram-bot/messages.py`, which has no I/O; `tests/golden/` holds the spec's examples, checked byte for byte.

A small bot that runs next to Frigate and answers you in a Telegram chat:

| Command | Answer |
|---|---|
| `/status` | One screen in the shared layout: an icon and summary (`All OK` or `N need attention`), an Attention list, `Host` (CPU, Memory, Disk, Temp, Uptime), then the sections this node has: Frigate, Cameras, Storage, Home Assistant (with `HA_HOST` set: ping and web, see below), Sensors (Field Station), Power, Job processor, and Peers (other fleet nodes) |
| `/diag` | The full diagnostics report from `collect-diagnostics.sh`, sent as a file (about 15 s): hardware, load, Docker, Frigate, config, and the host's **firewall rules, open ports**, SSH settings and service state |
| `/testalert [percent]` | Sends you a simulated low-disk alert (default 5% free) plus the real disk state, so you can check delivery without filling a disk |
| `/reboot <code>` | Reboots the server; needs a code from your authenticator app (off until set up, see below) |
| `/redeploy <code>` | Deploys the newest **release tag** (`vX.Y`) from GitHub, same authenticator code (see below) |
| `/restart <service> <code>` | Restarts one container (`frigate`, `mosquitto`, ...) without rebooting; same authenticator code (see below) |
| `/logs <service> [lines]` | The last log lines of a container (default 100, up to 1000), passwords removed; a message, or a file when long (see below) |
| `/id` | Your Telegram user id (works for anyone; used for setup) |

Setup:

1. In Telegram, talk to **@BotFather**, send `/newbot` and copy the token it gives you.
2. On the server, create `.telegram` next to the scripts (this is not committed to git):
   ```bash
   cat > .telegram << 'EOF'
   TELEGRAM_BOT_TOKEN=123456789:your-token-from-botfather
   TELEGRAM_ALLOWED_IDS=
   EOF
   chmod 600 .telegram
   sudo ./deploy-edge-server.sh
   ```
3. Open your bot in Telegram, send `/id`, put the number it answers into
   `TELEGRAM_ALLOWED_IDS` (several ids: comma-separated) and run the deploy again.
   Anyone not on that list gets no answer at all, except to `/id`, which only tells them their own id.
   The bot masks its token in its log and in error text, and says so in the log when `autonomy-core`
   (the rest of the log redaction) is not installed.

**Home Assistant check.** A server deployed the classic way (no fleet file, below) keeps
checking the Home Assistant at the address built into the script (`LEGACY_HA_HOST` in
`lib/config.sh`), port 8123, as before, with nothing to configure.
To change it, put `HA_HOST=<address>` (and `HA_PORT=<port>`) into `.telegram` and run the
deploy; `HA_HOST=` (empty) switches the check off. With a fleet file the address comes
from the `ha` node at the node's site instead, and no `ha` node means no check. `/status`
shows two lines under Host, for example
`home assistant 192.168.1.20 ping: 3/3 replies, avg 1 ms` and
`home assistant 192.168.1.20:8123 HTTP 200 in 85 ms`. Lost pings, no answer or an HTTP 5xx
show up in the problem list on top (a 401/403 still counts as up). The ping is sent by
the bot container itself; the deploy sets `net.ipv4.ping_group_range` for it so it
needs no extra privileges. If the kernel refuses, the ping line says `n/a` and the
HTTP line still works.

**Low-disk alerts.** Without being asked, the bot messages every user in
`TELEGRAM_ALLOWED_IDS` when the recordings or system disk has less than 15% free,
repeats the message every 6 hours while it stays low, and says so once when space is
back (above the level plus 3 points). Recordings and the system disk are one
alert when they share a filesystem. Tune it in `.telegram`:

```
ALERT_DISK_FREE_PERCENT=15   # 0 turns alerts off
ALERT_INTERVAL=300           # seconds between checks
ALERT_REPEAT_HOURS=6
```

How it is kept safe:

- **Only the listed user ids get answers.** Everyone else is ignored (a stranger can
  only learn their own id). Authorization is by the sender, not the chat.
- **No open port.** The bot polls Telegram, so the server only makes outbound HTTPS
  requests. The token stays in `.telegram` (mode 600), never in the compose file.
- **Locked-down container.** Read-only filesystem, all capabilities dropped,
  read-only mounts. It sees the host's processes (`pid: host`) so `/diag` can
  list what is using the CPU, but it has **no access to the Docker socket**, so
  the report has no `docker stats` section.
- **Reports leave your network.** `/diag` goes through Telegram's servers.
  Passwords are removed, but it lists private camera IPs and your Frigate config;
  use it only in a private chat with the bot.

Turn it off with `INSTALL_TELEGRAM_BOT=false` (the container is removed on the
next deploy); removing `.telegram` alone does not remove a running bot.

#### Alerts you get without asking

The bot checks the server every minute and messages every user in
`TELEGRAM_ALLOWED_IDS` when something is wrong. A problem must be seen 3 checks in a row
(about 2 minutes) before it is reported, so a Frigate restart or a camera reboot is
not an outage. Cameras that go dark together (power cut, network switch down) get one
message naming all of them. It repeats every 6 hours while the problem lasts and says
so once when it is fixed. Disk space is checked every 5 minutes.

| Alert | When | Setting in `.telegram` |
|---|---|---|
| Low disk space | recordings or system disk below 15% free | `ALERT_DISK_FREE_PERCENT` (0 = off) |
| Frigate not responding | the Frigate API does not answer | `ALERT_WATCH=false` turns all of the rows below off |
| Camera offline | an enabled camera delivers no video | |
| CPU hot | 85 °C or more (clears below 80 °C) | `ALERT_TEMP_C` (0 = off) |
| High CPU load | CPU busy 90% or more for 5 minutes (clears below 85%) | `ALERT_CPU_PERCENT` (0 = off), `ALERT_LOAD_MINUTES` |
| High memory use | memory used 90% or more for 5 minutes (clears below 85%) | `ALERT_MEM_PERCENT` (0 = off), `ALERT_LOAD_MINUTES` |
| Disk failing or worn out | SMART health fails, bad sectors, SSD 80% worn | `ALERT_DISK_WEAR_PERCENT` |
| Disk health not checked | no report for 3 days (the checker died) | |
| Server rebooted | the bot starts when the server has been up less than 10 minutes (any boot: power loss, kernel crash, a reboot by hand; a boot started by `/reboot` gets its own "back online" message) | `ALERT_BOOT=false` |

Disk health comes from `edge-smart.timer` on the host (every 6 hours, `smartmontools`).
The bot cannot read SMART itself because its container has no access to the disks.

`/diag` also contains a **Network, firewall and open ports (host)** section: listening
ports with the owning process (`ss -tulpn`), UFW status, the iptables filter and NAT
tables (including Docker's `DOCKER-USER` chain with packet counters), IPv6 rules, the
nftables ruleset, published Docker ports, interfaces and routes, Tailscale status,
effective SSH settings (port, root login, password login), fail2ban, recent logins,
failed units, timers, pending reboot, recent system errors and recent UFW blocks.
The bot's container cannot see any of that, so `edge-snapshot.timer` on the host writes
it to `/opt/edge-server/bot-status/host-snapshot.txt` every 10 minutes (read-only
commands only) and `/diag` states how old the data is. `sudo ./collect-diagnostics.sh`
on the server collects it live.
Other settings: `ALERT_CONFIRM=3` (checks in a row), `ALERT_WATCH_INTERVAL=60`
(seconds, at least 5), `ALERT_INTERVAL=300` (disk space), `ALERT_REPEAT_HOURS=6`.

The two load alerts measure the CPU between two checks (the first check after a start only
takes a reading) and count memory as `MemTotal` minus `MemAvailable`. `ALERT_LOAD_MINUTES`
(1 to 60, default 5) is how long the load must stay high; it is rounded up to whole checks of
`ALERT_WATCH_INTERVAL`, and the message states the real time. Between the limit and 5 points
below it nothing changes. The alert says since when (`Since: 11:23 PST`) in the time zone
`BOT_TIMEZONE` (an IANA name such as `America/Los_Angeles`; default `UTC`). A wrong name or a
percent outside 0 to 100 stops the bot at start with a message naming the setting.

A silent bot can also mean a dead server. For that case use an outside "dead-man's
switch" (a service that alerts you when your server stops pinging it, such as
healthchecks.io) in addition to the bot.

#### Reboot from Telegram (`/reboot`)

Off by default. A stolen phone or hijacked Telegram account must not be enough to
reboot the server, so the command needs a one-time code from an authenticator app
(TOTP, the same 6-digit codes as for 2-factor logins):

1. On any computer with Python: `python3 telegram-bot/bot.py --totp-setup`. It prints
   a secret, an `otpauth://` link and the code the app should show.
2. Add the secret to your authenticator app (Google Authenticator, Aegis, 2FAS, ...)
   by typing it in, or make a QR code from the link.
3. Put `REBOOT_TOTP_SECRET=<secret>` into `.telegram` on the server and run the deploy.
4. In a private chat with the bot send `/reboot 123456` (the current code). The bot
   deletes your message, answers "Rebooting now", and messages you when it is back.

Safeguards:

- Only listed user ids, only in a private chat, and the message must be under a minute old.
- A code works once (replays are refused, even after a restart) and drifts by at most
  one 30-second step. Three wrong codes lock that user out for 15 minutes.
- No reboot loops: a server that booted less than 10 minutes ago is not rebooted, and
  Telegram re-delivering an old command does nothing because of the age and replay checks.
- The bot container still has no power over the host. It can only create a file in
  `bot-requests/` (a root-only folder); a systemd unit (`edge-reboot.path`) on the host
  sees the file and runs `systemctl reboot`. Look at it with
  `systemctl status edge-reboot.path edge-reboot.service`.
- Remove `REBOOT_TOTP_SECRET` from `.telegram` and redeploy to switch it off again; the
  deploy removes the systemd units.

The secret's name is now `OWNER_TOTP_SECRET`. `REBOOT_TOTP_SECRET` still works (the new name wins when both are set), because the same code now guards every state change: `/reboot`, `/restart`, `/redeploy`, `/approve`, `/resume` and the peer commands below.

#### Ask another node (`/remote`)

In a fleet, you can restart a service or reboot another node from this node's bot:

```
/remote pi-1 restart frigate 123456
/remote pi-1 reboot 123456
```

The code is the owner's code **for that node** (each node has its own secret, so you have one authenticator entry per node). This bot signs the request and sends it over the fleet control plane; the other node checks the signature, its grant, and the code against its own secret before it does anything, and tells its owner what it did or refused. A node that has not been told to accept requests accepts none:

```
PEER_GRANTS=edge-1:restart=frigate|mosquitto,reboot     # in .telegram; empty = no peer may ask for anything
```

A peer's key alone cannot restart or reboot anything: without a fresh code from you the request is refused, and a code works once. Reboots keep the uptime guard and restarts the pause between runs.

#### Update from Telegram (`/redeploy`)

With `REBOOT_TOTP_SECRET` set, `/redeploy 123456` (same authenticator, same code rules,
same lockout; a code is good for one command, not both) runs
`sudo ./deploy-edge-server.sh --auto` on the server. You can run that by hand too.
What `--auto` does:

1. **Fetch the newest release tag** from `REDEPLOY_REPO` (default this repository) into
   `/opt/edge-server/source`. Only tags named `vMAJOR.MINOR` or `vMAJOR.MINOR.PATCH`
   (`v1.0`, `v1.12`, `v2.0.1`) count, and the highest version wins. Branches, commit
   ids and other tag names (`v1.0-rc1`, `release-2`) are never deployed, and this
   rule cannot be changed by a setting. Work merged to `main` but not tagged does
   nothing to the server. The tagged commit must have **green CI** on GitHub (all check
   runs completed and successful), otherwise nothing is touched and the bot tells you
   why ("CI is still running on the new version, try again in a few minutes").
2. **Back up** `docker-compose.yml`, `frigate/config.yml`, `.cam`, `.telegram` and the
   saved settings to `/opt/edge-server/backups` (newest 5 kept).
3. **Deploy** the new code with the settings of your last manual deploy (saved in
   `/opt/edge-server/deploy.env`, root-only: component choices, MQTT login, storage
   UUID and so on; not the Tailscale key). Nothing is asked. Environment variables
   you pass still win.
4. **Verify**: every container is running and Frigate answers within 5 minutes
   (`VERIFY_TIMEOUT`). If not, it **goes back to the previous version**, deploys that,
   and tells you.
5. **Report** the outcome in Telegram: updated (old → new), already current,
   rolled back (with the reason), refused, or failed.

Things to know:

- The first manual deploy after you set `REBOOT_TOTP_SECRET` creates the checkout
  and saves the settings. Until then `/redeploy` answers "run the deploy script by
  hand once".
- It deploys the newest release tag on GitHub, not your local copy, and the code runs
  as root. Anyone who can create a `v*` tag can change your server the next time you
  send `/redeploy`. Keep 2-factor on the GitHub account, add a **tag protection rule /
  ruleset for `v*`** so only you can create or move tags, and keep
  `REDEPLOY_REQUIRE_CI=true`. Use `REDEPLOY_REPO` to deploy from a fork.
- To release: `git tag v1.1 && git push origin v1.1` on a commit whose CI is green,
  then `/redeploy`. To go back, release the fix as a higher version (v1.2): the
  newest tag always wins, so deleting a tag is not a rollback.
- Edit `.telegram` in `/opt/edge-server/`, not in your original folder: that is the
  copy `--auto` uses.
- Only one deploy runs at a time. A deploy can take several minutes (image pulls); the
  bot may restart during it and picks the report up afterwards.
- A redeploy re-applies the firewall, which briefly resets UFW. Do not run it over an
  SSH session you cannot afford to lose; use Tailscale or the bot.
- Watch it: `journalctl -u edge-redeploy.service` and `/var/log/edge-server-deploy.log`.
- **`REDEPLOY_ENABLED=false`** is for a server whose version another tool decides (the [Ansible
  collection](ansible/collection/README.md) sets it). The watcher is removed, the bot answers that the server is managed
  elsewhere, and `--auto` refuses. It is saved, also across a plain manual run; `REDEPLOY_ENABLED=true` takes the server back.
  `/reboot`, `/restart` and `/logs` still work.

#### Restart a container and read its log (`/restart`, `/logs`)

Both need the authenticator set up, because they use the same host helper as `/reboot`.

- `/restart frigate 123456` restarts that one container (`docker compose restart`) and
  waits until it runs again (for Frigate, until its API answers), then reports. The
  service must be one in the stack's own compose file; `telegram-bot` is left out
  because the bot cannot restart itself and still answer. A wrong service name is
  rejected before the code is checked, so it does not use up the code or count as a
  failed attempt. Same code rules and lockout as `/reboot`, one restart at a time, and
  not while a reboot or redeploy is pending.
- `/logs frigate 200` sends the last 200 lines (default 100, at most 1000) with
  timestamps in the server's own time zone (one per line; Docker's UTC prefix is converted
  and Frigate's duplicate one dropped). It needs no code because it only reads. Short logs arrive as a message,
  longer ones as a file. Camera passwords (from `.cam`), `user:password@` in URLs,
  password/token/key settings and the bot token are replaced by `***`. `/logs
  telegram-bot` shows the bot's own log. One request every 10 seconds.
- The bot still has no Docker access. It writes `bot-requests/restart-request` or
  `logs-request` with a service name; `edge-restart.path` / `edge-logs.path` on the host
  start `service-request.py`, which deletes the request first, accepts only a service name
  from the compose file, and answers in `restart-result` / `logs-result`. If nothing
  answers: `systemctl status edge-restart.path edge-restart.service` (or `edge-logs`).

Keep the secret like a password. Anyone who has it can generate valid codes (but
still needs to be one of the listed Telegram users). Test it once while you are
sitting at the server.

### Built for unattended operation

- **Starts without internet.** After a reboot the stack starts from the images already on
  disk. Nothing is pulled at boot, and Frigate is pinned to a version
  (`FRIGATE_IMAGE`, default in `deploy-edge-server.sh`). To upgrade, change the version
  and run the deploy script, which pulls the new image.
- **Docker ports follow the firewall.** Docker publishes ports around UFW, so the
  "local network only" UFW rule did not cover Frigate. The
  `edge-docker-firewall` unit adds the same rule to Docker's own `DOCKER-USER` chain:
  only `LOCAL_SUBNET` and Tailscale can reach published ports. Check with
  `sudo iptables -S EDGE-DOCKER-INPUT`.
- **The local network is detected.** Besides Tailscale, only the network of the
  server's ethernet interface (`en*` / `eth*`; the one with the default route if there
  are several; the default-route interface if there is no wired one) may reach Frigate
  (and MQTT / Home Assistant when installed), for example `10.0.0.0/24`. It is looked up
  on every deploy, and `/redeploy` does the same, so after moving the server to another
  LAN one deploy updates the UFW rules and the Docker firewall. The deploy log says
  what it found ("Local network 10.0.0.0/24 (detected on enp3s0)"). To allow a wider
  or different range, set it: `sudo LOCAL_SUBNET=10.0.0.0/16 ./deploy-edge-server.sh`.
  That value is saved and used by `--auto`; deploy once with `LOCAL_SUBNET=` empty to
  go back to detecting. SSH and Tailscale keep working in every case.
- **A bad state file never stops the bot, and never changes what it may do.** A state file
  that cannot be read is renamed `<name>.unreadable-<UTC stamp>` (kept, never overwritten) and
  the bot goes on. If it cannot start a feature because of it (governed actions, the fleet
  control plane, peer commands, `/ask`), you get one **Feature off** message per boot saying
  what is off, what still works and what to do, and `/status` lists it under Attention until it
  is fixed. An unreadable hold/suspend file puts the node on **hold** (nothing automatic
  runs) until you send `/resume all <code>`. The node's signing key is never replaced:
  restore it from a backup. The fleet heartbeat also carries `hold_mode`, `features_off` and
  `owner_contact_age_s` (seconds since you last wrote to the bot), shown in `/fleet`. See
  autonomy ADR-021.
- **The health check does not loop.** `edge-server-health.timer` (every 5 minutes) restarts a
  stopped stack at most 3 times an hour. After that it only logs
  (`/var/log/edge-server-health.log`) until the restarts age out; the bot's own down alerts
  still tell you.
- **Old images are removed.** `edge-docker-clean.timer` runs weekly (Sunday 04:30),
  only while the whole stack is running, and removes images that nothing uses and
  that are older than 14 days.
- **The bot sees little.** Its container mounts only the Frigate folder, the compose
  file and its own code, read-only. Camera logins (`.cam`), Home Assistant data and the
  MQTT password file are not visible to it.
- **One deploy script.** `deploy-security.sh` is gone; `deploy-edge-server.sh` deploys
  everything, Frigate included.

### Performance diagnostics

If the server is slow or the CPU is pegged, collect a report (hardware, power and
thermal state, load, what each `ffmpeg` is doing, Frigate's detector speed and
per-camera FPS, the Frigate config) with:

```bash
sudo ./collect-diagnostics.sh        # about 25 seconds; writes edge-diagnostics-<time>.txt
```

Camera and other passwords are removed from the report, but it lists private IPs
and your config, so read it before sharing.

### Many machines, one inventory (Ansible)

[`ansible/collection`](ansible/collection/README.md) wraps this deploy script in roles, one each for
Frigate, Home Assistant, the MQTT broker, the Telegram bot and the host. Version, settings and access list come from an inventory, the
script runs only when something changed, and the result is checked from the outside.

### Updating an existing server

Re-running the deploy script updates images, compose file, firewall and
services in place:

```bash
git pull
eval "$(./secrets.sh export)"   # only needed with INSTALL_MQTT=true
sudo -E ./deploy-edge-server.sh
```

Home Assistant's `configuration.yaml` is kept. Your Frigate config
(`frigate/config.yml`) holds your cameras, zones and masks, so it is never regenerated
on a redeploy (`FRIGATE_CONFIG_OVERWRITE=true` does that, saving the old file as
`config.yml.bak.<timestamp>`). The latest template is written next to it as
`frigate/config.yml.new` for comparison, and **a handful of settings the deploy owns are
set in your file in place** (see below). `cameras:`, everything else and all comments stay
as they are; one backup of the file as the run found it is saved as
`config.yml.bak.<timestamp>`; and the result is checked with Frigate's own
`--validate-config` first (a rejected change is left in `config.yml.new` and warned
about). `FRIGATE_CONFIG_MERGE=false` turns this off.

**What Frigate does** is chosen with these settings. On a manual run the deploy asks for
the detector, the objects and the recordings (Enter takes the default); a batch run
(`--auto`, `BATCH_MODE=true`) takes the variable or the default. Everything is saved in
`deploy.env`, and the fleet file takes `options.detector` and `options.hwaccel`.

| Setting | Values (default first) | What it does |
|---|---|---|
| `ENABLE_HWACCEL` | `auto`, `true`, `false` | VA-API video decoding on the Intel GPU. `auto`: on when the GPU is an Intel one and `vainfo` (if installed) works, otherwise off. Off is written as `hwaccel_args: []`, because Frigate 0.18 would pick VA-API by itself otherwise (its container is privileged). The choice is logged. |
| `FRIGATE_DETECTOR` | `auto`, `openvino-gpu`, `openvino-cpu`, `cpu` | `auto`: OpenVINO on an Intel GPU, else OpenVINO on an x86 CPU, else Frigate's CPU detector. `openvino` still means `openvino-gpu`. The OpenVINO models ship inside the Frigate image (`/openvino-model/`); the GPU is mapped into the container when it is needed. Without `/dev/dri/renderD128` the deploy warns and uses `cpu`. |
| (always) | | `detect: enabled: true`. Frigate 0.18 detects nothing, and so records no alerts, unless this is set. |
| `FRIGATE_OBJECTS` | `people`, `common`, `all`, or `person,dog,truck` | What is tracked. `common` = person, car, motorcycle, bicycle, bus, dog, cat, horse, cow, sheep, bird, bear. `all` = every real label of the model (discovery mode, many more alerts). Names are checked against the model's label map (read from the image); an unknown one is left out with a warning, because Frigate would refuse to start on it. Spell labels as the file does (it says `airplan`). |
| `FRIGATE_RECORD_MODE`, `FRIGATE_RECORD_DAYS` | `motion` / `continuous`, `14` | Motion-only footage for N days, or 24/7 footage for N days. Frigate's default keeps continuous and motion recordings for 0 days, so only alert clips survive. |
| `FRIGATE_ALERT_DAYS` | `10` | How long alerts and detections are kept. |

24/7 recording is large: about 2.5 GB an hour for one 2560x1920 stream (four cameras fill
430 GB in about a day and a half). The deploy prints the estimate for your cameras and disk
when it asks, and warns when the days you chose will not fit; Frigate then deletes the
oldest recordings first.

Examples: `sudo FRIGATE_OBJECTS=common FRIGATE_RECORD_MODE=continuous FRIGATE_RECORD_DAYS=3 ./deploy-edge-server.sh`;
`ENABLE_HWACCEL=false` when decoding on the GPU misbehaves with a camera stream.
CI validates the generated configs (new, merged and with a camera) with Frigate's own
validator, no GPU needed; that the detector really runs on the GPU is only visible on a real
machine (Frigate's System page shows the detector and its inference speed).

Container logs are rotated (10 MB x 3 files per container); Docker keeps them
forever otherwise. Containers started before this setting have unbounded logs:
the next deploy recreates them (Frigate restarts once) and the old log goes with
the old container. To see their size first:
`sudo du -sh /var/lib/docker/containers/*/*-json.log`.

### Moving and sharing the recordings (optional)

Where the recordings live is `EDGE_STORAGE_DIR` (a folder `frigate/` is created inside it). To
move them, say where and ask for the move:

```bash
sudo EDGE_STORAGE_DIR=/srv/dev-disk-by-label-main STORAGE_MIGRATE=true FRIGATE_SHARE=true ./deploy-edge-server.sh
```

| Setting | What it does |
|---|---|
| `STORAGE_MIGRATE=true` | When `EDGE_STORAGE_DIR` differs from the folder the running stack uses, the stack is stopped, the existing recordings are copied to the new folder (`rsync`, then verified with a dry run), and the stack starts on the new one. The old folder is **kept**: delete it when you have looked at the new one. `false` never moves; empty asks on a manual run and, in batch mode, leaves the old recordings and says so. The copy takes a while (about 10 minutes per 20 GB on hard disks) and Frigate does not record during it; a failed copy starts the old stack again. Not saved in `deploy.env`: it is a one-time action. |
| `FRIGATE_SHARE=true` | **OpenMediaVault only.** Publishes the recordings folder as an OMV shared folder `frigate` with a **read-only** NFS share (`/export/frigate`) for `FRIGATE_SHARE_CLIENT` (default: the local network), the same way you would in the web UI, so the footage can be browsed from a Mac or PC (`nfs://<server>/export/frigate`). Reused if it already exists; never removed. OMV's pending changes are applied only if nothing else was waiting in the UI, otherwise you are told to press Apply. |

The recordings are plain MP4 files in `recordings/<date>/<hour>/<camera>/<minute.second>.mp4`; the
date and hour in the folder names are UTC. The code is `lib/recordings.sh` and
`host/omv-share-recordings.py`.

### Host protection (optional, off by default)

Three things worth having on a machine that holds the recordings. None is installed unless you ask,
all are saved in `deploy.env` (so `--auto` keeps them), setting one back to empty/`false` removes
what it installed, and none can stop the rest of the deploy.

| Setting | What it does |
|---|---|
| `CONFIG_BACKUP_DIR=/srv/.../backup` | A nightly (03:30) archive of this server's own configuration: the compose file, Frigate config, `.cam`, `.telegram`, `deploy.env`, the `edge-*` units, `fstab`, `exports`, `mdadm.conf`, the OpenMediaVault config, Tailscale state, the Home Assistant folder and the MQTT accounts. No recordings, and not Home Assistant's history database. Newest `CONFIG_BACKUP_KEEP` (default 14) are kept; one is written at deploy time. |
| `MD_ALERT=true` | Gives the software-RAID monitor (`mdmonitor`) a local alert program, so a failed disk or a degraded array lands in the system log (tag `md-alert`) and `/var/log/md-alert.log`. |
| `CPU_NO_TURBO=true` | Keeps an Intel CPU out of turbo boost, which holds a small box (an M720q, say) at roughly 8-15 W instead of bursting higher. A oneshot unit, `edge-cpu-no-turbo.service`, writes `1` to `/sys/devices/system/cpu/intel_pstate/no_turbo` at every boot (and the deploy applies it right away). Only where that file exists; otherwise the deploy says so and does nothing. Back to `false` removes the unit and lets turbo work again at once. It costs peak CPU speed, so check the detector and camera load afterwards. |

```bash
sudo CONFIG_BACKUP_DIR=/srv/dev-disk-by-label-main/config-backup MD_ALERT=true ./deploy-edge-server.sh
sudo CPU_NO_TURBO=true ./deploy-edge-server.sh   # no turbo boost
```

The backup archive holds the camera logins, the bot token and Home Assistant's own logins, so the folder is created root-only
(`0700`, archives `0600`). Put it on **another disk** than the system disk: the deploy warns if it
is on the same one, and the nightly job refuses to write if the drive it lives on is not mounted
(instead of silently filling the system disk). To restore after a disk failure: reinstall,
extract the newest archive over `/` and run the deploy again.

`MD_ALERT` is applied only where it makes sense: `mdadm` is installed, an array exists in
`/proc/mdstat`, there is a `mdmonitor.service`, and `mdadm.conf` has no `MAILADDR` or `PROGRAM` of
its own (otherwise it says so and leaves RAID alerting alone). It does not send e-mail.

The scripts are `host/config-backup.sh` and `host/md-alert.sh`; the install logic is
`lib/protect.sh`.


### Serial console (optional, asked on a manual run)

A serial console sends the boot messages, the GRUB menu and a login prompt out of the machine's
serial (COM) port, so a headless server can be watched and logged in to from another computer with a
USB serial adapter when the network is down. A manual deploy asks once ("Enable the serial console
on ttyS0?") if the machine has a built-in serial port; a batch or `--auto` run never asks.
Cabling, testing and the Raspberry Pi case are in [`docs/serial-console.md`](docs/serial-console.md).

| Setting | What it does |
|---|---|
| `SERIAL_CONSOLE=true` | Installs it: `/etc/default/grub.d/90-edge-serial.cfg` (kernel `console=tty0 console=ttyS0,115200n8`, GRUB's serial terminal, a visible menu), then `update-grub`, and a `serial-getty@ttyS0` login prompt at the same speed, started at once. The kernel part and the GRUB menu take effect at the next reboot. `false` removes only what the deploy installed; empty (the default) leaves things as they are. |
| `SERIAL_CONSOLE_PORT=auto` | `ttyS0`, `ttyS1`, ... or `auto`: the first built-in port the kernel found. USB serial adapters are not used. |
| `SERIAL_CONSOLE_BAUD=115200` | 9600, 19200, 38400, 57600 or 115200 (8 data bits, no parity, 1 stop bit). Must match the other end. |
| `SERIAL_GRUB_TIMEOUT=5` | Seconds the GRUB menu waits at every boot, so it can be seen and used over the cable. `0` leaves GRUB's own timeout alone (a hidden menu shows nothing on any screen). |

```bash
sudo SERIAL_CONSOLE=true ./deploy-edge-server.sh                     # first COM port, 115200
sudo SERIAL_CONSOLE=true SERIAL_CONSOLE_BAUD=9600 ./deploy-edge-server.sh
```

Without GRUB (a Raspberry Pi) only the login prompt is installed; the kernel console is one word in
the boot command line, see the guide. The code is `lib/serial.sh`.

### Glances for Home Assistant (optional, `INSTALL_GLANCES`)

[Glances](https://nicolargo.github.io/glances/) is a small system monitor. Home Assistant's built-in
**Glances** integration reads CPU, memory, disk, temperature and GPU figures from its REST API, so the
NVR needs no Home Assistant account or token. The deploy runs it as one more compose service named `glances`.

```bash
sudo INSTALL_GLANCES=true ./deploy-edge-server.sh   # or auto / false
```

| Setting | Meaning |
|---|---|
| `INSTALL_GLANCES` | `auto` (default): on when a Home Assistant address was configured (`HA_HOST` set to something other than the classic default). `true` / `false` force it. Saved in `deploy.env`. A classic-mode box whose Home Assistant sits at the old default address therefore needs `INSTALL_GLANCES=true` once |
| `GLANCES_PORT` | Published port, default `61208` |
| `GLANCES_HOSTNAME` | Host name Glances reports (this changes the entity names in Home Assistant), default this machine's short name |
| `GLANCES_IMAGE` | Must be a Glances 4.x tag; the default is pinned in `lib/config.sh` (`GLANCES_DEFAULT_IMAGE`). Not saved, so a newer pin in the repo reaches the node on the next deploy. Do not use `latest`: Glances 5 serves API v5, which the integration does not read |

What it is and what it exposes:

- The image is `nicolargo/glances:4.x-full`, REST API only (`-w --disable-webui`), no web page. The host's `/` is mounted **read-only** at `/rootfs`.
  The container has no Docker socket, no host PID namespace, no privileges, `cap_drop: [ALL]`, a read-only root file system, a 256 MB memory limit and a health check on `/api/4/status`.
  It publishes the port (it does not use host networking), so the Docker firewall rule applies: only the local subnet and Tailscale can reach it.
  The deploy does not add a rule for it. On OpenMediaVault there is no such rule, so close the port in OMV's firewall if the network is not trusted.
- **The API has no login.** Anyone who can reach the port can read the host's load, disks, sensors and process names. Keep it on the LAN and Tailscale.
- The config is `/opt/edge-server/glances/glances.conf` (root-owned, mode 644, mounted read-only). It hides the per-container file mounts, loop devices and `lo`. A file you edited is kept on redeploys; the new template is written next to it as `glances.conf.new`.
- Per-container figures would need the Docker socket, which is deliberately not given. Use Frigate's own stats for those.
- If a container named `glances` made by hand exists, the deploy removes it and logs that, then starts the compose-managed one on the same port. Nothing is stored in it.
- `INSTALL_GLANCES=false` removes the service on the next deploy (the config file stays).

Home Assistant: **Settings > Devices & services > Add > Glances**, host = the NVR's address (for example `203.0.113.20`), port `61208`, no SSL.
The deploy summary prints this line with your address.

Things to know: the first CPU reading after a start is `0.0 %`, so do not treat a 0 as a failure. The GPU figure jumps around; do not alert on it.

### Job processor (optional, `INSTALL_PROCESSOR=true`)

This node can host the control plane of [processor](https://github.com/realsystem/processor), a durable job queue. Workers on other machines poll it over Tailscale, for example a GPU machine at home that runs Ollama. Nothing is opened to the internet, and the GPU machine accepts no incoming connections.

```bash
sudo INSTALL_PROCESSOR=true ./deploy-edge-server.sh
```

| Setting | Default | |
|---|---|---|
| `INSTALL_PROCESSOR` | `false` | |
| `PROCESSOR_IMAGE` | pinned per release (`ghcr.io/realsystem/processor-control-plane:sha-…`) | |
| `PROCESSOR_PORT` | `8090` | |
| `PROCESSOR_BIND` | this node's Tailscale address | Other addresses to publish on, space-separated |
| `PROCESSOR_WORKER_AUTH` | `signature` | Per-worker Ed25519 keys; `token` or `any` to use the shared `WORKER_TOKEN` |
| `PROCESSOR_ADMIN_EMAIL` | `owner@edge.local` | Web UI login; the password is in `/opt/edge-server/.processor` |
| `PROCESSOR_REGISTRY_TOKEN` | | A GitHub token with `read:packages`, needed while the image is private |

The queue lives in `/opt/edge-server/processor`. The generated secrets live in `/opt/edge-server/.processor` (root only) and are kept across deploys. With the bot installed, `/status` shows the queue and the online workers. The watcher alerts when jobs have waited `PROCESSOR_ALERT_MINUTES` (default 30) with no worker online. The deploy creates the bot's API key.

**Adding the GPU worker** (on the GPU machine, which must be on the same tailnet):

```bash
docker run -d --name processor-worker --restart unless-stopped --network host \
  -e CONTROL_PLANE_URL=http://<this node's Tailscale name>:8090 \
  -e WORKER_ID=gpu-1 -e WORKER_KEY_FILE=/keys/worker.pem \
  -e WORKER_CAPABILITIES=llm.chat,ollama_chat \
  -e LLM_BASE_URL=http://127.0.0.1:11434 -e LLM_DEFAULT_MODEL=qwen2.5:14b -e JOB_TIMEOUT=10m \
  -v processor-worker-keys:/keys ghcr.io/realsystem/processor-worker:sha-aa7e243
docker logs processor-worker 2>&1 | grep "public key"
```

Then register the logged key on this node:

```bash
cd /opt/edge-server && sudo docker compose exec processor ./server -register-worker-key gpu-1=<key> -capabilities llm.chat,ollama_chat
```

An API key for another client: `sudo docker compose exec processor ./server -create-api-key owner@edge.local -api-key-name <name>`. Job options such as idempotency keys, sensitive jobs and `llm.chat` are described in processor's `docs/job-options.md`.

#### Asking the node (`/ask`, Autonomy M7)

With the job processor installed and a GPU worker attached, `/ask <question>` answers questions about this node, for example `/ask why are detections slow?`.

- **What it reads:** the assistant reads `/status`, the audit log and the Frigate cameras.
- **Where the model runs:** it asks a model on your GPU machine (an `llm.chat` job), and answers in a minute or two. Node data counts as *site* data: it can go to your own machines, never to a cloud model.
- **It never acts by itself.** If restarting one service would likely help, it says so:
  - With the default policy it has no grant, so it tells you which `/restart` to run.
  - If you give `agent:node-assistant` a grant at autonomy level A1 in your policy bundle, its restart proposals wait in `/pending` for `/approve`.
- **Stopping it:** `/suspend agent:node-assistant` stops it and withdraws anything it proposed.

| Setting (in `.telegram`) | |
|---|---|
| `LLM_MODEL` | Model for `/ask`, e.g. `qwen2.5:14b` (default: the worker's `LLM_DEFAULT_MODEL`) |
| `MODELS_CONFIG` | A routing file instead, e.g. to add a cloud model for public questions (format: autonomy `ops/models.example.yaml`) |
| `MODEL_REVIEW=true` | An LLM also reviews `/restart`, `/reboot` and `/redeploy` before they run. It can only flag them in the audit log as "escalate", never block your own commands. Without a model the review is skipped. |

## 6. Post-Deployment

| Service | URL |
|---------|-----|
| Frigate | `https://<ip>:8971` (login, see below) |
| Home Assistant (if installed) | `http://<ip>:8123` |
| MQTT (if installed) | `<ip>:1883` |

### Frigate login

Only port 8971 is reachable from the network: HTTPS with a login, and a certificate of Frigate's own
that the browser warns about once. Port 5000 (and the RTSP restream, 8554) has no login and answers
only on the server itself, for Home Assistant on the host's network, the bot and the health checks.
A Home Assistant on this server uses `http://127.0.0.1:5000` (host network) or
`http://frigate:5000`; one on another machine uses `https://<ip>:8971` with a Frigate user.

Frigate makes the user `admin` at its first start and writes the password into its log once:
`sudo docker logs frigate 2>&1 | grep 'Password:'`. If it is gone, or forgotten, set a new one
through the port without a login, which SSH can reach:

```bash
ssh -L 5000:127.0.0.1:5000 <user>@<ip>    # leave it open, then open http://localhost:5000
```

and there *Settings > Users > Reset Password*. A `bootstrap.cfg` from before this needs
`FRIGATE_PORT = 8971`.

Get Tailscale auth key: [admin console](https://login.tailscale.com/admin/settings/keys)

## Management

```bash
cd /opt/edge-server

# Logs
docker compose logs -f

# Restart
sudo systemctl restart edge-server

# Update
docker compose pull && docker compose up -d
```

### Fleet file (`fleet.yaml`, optional)

One small YAML file can describe the whole setup: sites, nodes with their roles, the
Telegram operators. It is the first step of the design in
[`docs/design/edge-system.md`](docs/design/edge-system.md). **Nothing changes unless you use
it**: without `--config` the script reads the environment, `.telegram`, `.cam` and
`deploy.env` exactly as before.

```bash
# look at what a file would do on this machine; changes nothing, needs no root
./deploy-edge-server.sh --config fleet.yaml --node my-node --check
# deploy from it
sudo ./deploy-edge-server.sh --config fleet.yaml --node my-node
```

- **Start from your server:** `sudo ./deploy-edge-server.sh --write-config fleet.yaml --node my-node`
  writes a one-node file from the current settings (no secrets). If the Telegram bot has been
  watching a Home Assistant, it is written as a second node so the check keeps working.
  Deploying that file should change nothing except the node's name in `/status`.
  Otherwise copy `examples/fleet.minimal.yaml` or `examples/fleet.two-site.yaml`.
- **Checked before anything changes.** Unknown settings, duplicate keys, unknown roles, an
  `alert_order` that misses a node, a newer `schema_version` than this release understands
  and so on are reported with their line numbers, and a bad file stops the deploy with
  nothing touched. `examples/fleet.schema.json` is the same format as a JSON Schema for your
  editor; CI checks the examples against it.
- **Order of precedence:** command-line flags, then environment variables, then the node's
  entry and its site in the file, then `deploy.env` from the last run (`--auto`), then
  built-in defaults.
- **Roles** set what is installed: `nvr` (Frigate, cameras), `power` (the Victron and Renogy
  add-ons with the Bluetooth addresses under `power:`), `ha` (the Home Assistant container).
  `base` is always on. `--role nvr,ha` replaces the node's roles for one run.
  The `archive` and `agent` roles belong to later phases of the design; this release
  accepts them in the file, says so, and ignores them. A node without `nvr`, or an
  `ha-addon` node, cannot be deployed by this script yet.
- **`--auto` and `/redeploy`** keep using the last file that deployed successfully (saved as
  `/opt/edge-server/fleet.yaml` with the node name; the one before it as `fleet.yaml.prev`).
  A run without flags on such a server uses the saved file too, so it can never flip the
  node's roles. `--classic` forgets the saved file and goes back to settings from the
  environment; what the file produced stays in `deploy.env`.
- **Names are labels.** Node and site names appear in bot replies (`/status` says
  `Edge server (my-node)`). They never become paths, container names or systemd units.
- Needs `python3-yaml`; the script installs it when run as root.

#### Several nodes: signed heartbeats and `/fleet`

With two or more nodes in the file, each node's bot also talks to the others: every minute
it sends a small signed heartbeat over Tailscale (and over the site LAN to nodes at the same
site) and answers theirs. Nothing is set up for a one-node file or without a fleet file.

1. **Deploy each node** (`--config fleet.yaml --node <name>`). The deploy makes the node's
   Ed25519 signing key (`/opt/edge-server/node.key`, root-only, never copied out or
   replaced) and prints its public half; it is also in `/opt/edge-server/node.pub`.
2. **Put each public key into the file** under `nodes.<name>.public_key`, copy the same
   file to every node and deploy again (or `/redeploy`). `--check` warns about nodes
   without a key; the others refuse a message they cannot verify.
3. **`/fleet` in Telegram** shows, per other node, the last contact and which paths
   (Tailscale, LAN) worked, its `edge_server` version, whether it has the same fleet file
   (by hash), its clock offset and any messages refused.

How it is kept safe: a message is accepted only if it is addressed to the node, comes from
a node in the file, has a valid signature, is fresh (not expired, not from the future,
never valid longer than 10 minutes) and has an id not seen before; seen ids are kept on
disk, so a restart does not reopen replays. Every answer is a signed acknowledgement. A
message never runs anything. The port is `fleet.control_port` (default 7443), published
only on the node's own LAN and Tailscale addresses; the existing Docker firewall already
limits those to the local network and Tailscale. The deploy also starts Docker after
`tailscaled`, so the Tailscale address exists when the container starts at boot.
Alerts ("node down", "site unreachable") come in a later phase; this one only observes.

#### Signed registry (optional): owner-signed fleet file and components

Instead of a plain `fleet.yaml` the deploy also takes an **Autonomy registry**: the same
file plus owner keys, components and revocations, signed with the `autonomy` tool from
[`autonomy-core`](https://github.com/realsystem/autonomy/tree/main/core) (`pip install
"autonomy-core[cli] @ https://github.com/realsystem/autonomy/archive/main.tar.gz#subdirectory=core/python"`,
on your own machine).

```bash
autonomy keygen owner-root.pem          # keep offline; it only signs who the owners are
autonomy keygen owner-ops.pem           # signs day-to-day changes
autonomy registry migrate fleet.yaml registry.yaml --root-key owner-root.pem --ops-key owner-ops.pub
autonomy registry sign registry.yaml --key owner-ops.pem   # writes registry.json + registry.sig.json
./deploy-edge-server.sh --config registry.json --node <name> --check
```

Copy both `registry.json` and `registry.sig.json` to every node and deploy with
`--config registry.json` (`--auto` and `/redeploy` keep using them). The node's bot checks
the signature: the first registry it accepts fixes the owner root key (compare the
fingerprint `/fleet` shows with `autonomy fingerprint owner-root.pub`); after that it only
accepts registries signed under that root with a higher `serial`, and keeps the last valid
one if an update is refused (`/fleet` then shows a warning). Node keys then come only from
the verified registry.

Components the registry lists for a node (`autonomy registry add-component registry.yaml
--manifest autonomy.manifest.json --key <its public key> --cells <node>`, then sign and
deploy) may send it signed `health.reported` messages; `/fleet` shows their status.
Unknown and revoked ones (`autonomy registry revoke`) are refused. Adding a component needs
no new software on the node, only the newly signed registry.

#### Governed host actions and `/audit`

Where `/reboot` is set up, `/restart`, `/reboot` and `/redeploy` run through the Autonomy
policy decision point and action gateway ([`autonomy-core`](https://github.com/realsystem/autonomy/tree/main/core)):
the authenticator-checked command becomes a proposal by `owner:ops`, the policy check
decides, and only the gateway writes the request for the host helpers, at most once per
Telegram message. Every step is a signed, hash-chained record in `bot-state/audit.jsonl`;
`/audit` shows the last ones and whether the chain is intact. An owner-signed policy
bundle in `bot-state/policy-bundle.json` can forbid actions (Cedar policies need
`cedarpy` in the image; without it a bundle with policies denies everything). Without
`autonomy-core` the bot keeps its direct path.

**Approvals and emergency controls** (Autonomy M6). `/reboot` and `/redeploy` are R2: the
policy check requires an approval, which your authenticator code in a private chat
provides (the node's approval service signs it, bound to that exact action). Actions
proposed by components wait in `/pending` until you `/approve <id> <code>` (private chat,
allowed user, unexpired, same parameters) or `/deny <id>`. `/suspend <all|cell|component>
[reason]` and `/hold [reason]` stop automatic actions at once, need no code, survive
restarts and work without internet; your own commands keep working. `/resume [scope]
<code>` lifts them. Everything is in `/audit`.

**Checked before, verified after** (Autonomy M8). Before the policy check, each command is
evaluated: an unknown service is refused, and an irreversible R2 action goes for approval.
After the host helper reports back, the bot checks that the action actually took effect,
where it can without trusting the helper. After `/reboot` it checks the host's boot time;
after `/restart frigate` it checks Frigate's own uptime (`/api/stats`). Other actions use
the helper's job result. It checks every 30 s until the action's window closes (30 min for
a reboot, 10 min for Frigate). If the action was reported done but did not take effect,
you get a warning and the audit log gets `action.verified: contradicted` and
`incident.opened`. If it could not be confirmed or checked, you are told too. Confirmed
results appear only in `/audit`.

## Files

**Orchestrator (runs on laptop):**
- `bootstrap.sh` — Python deployment orchestrator with progress display, rollback support

**Target scripts (run on the Ubuntu or Debian server via SSH):**
- `initial-setup.sh` — Optional first step: static IP, formatting an external drive, a full `apt upgrade` (the deploy installs Docker and everything else itself)
- `deploy-edge-server.sh` — Deploy the stack (Frigate, Tailscale, firewall, Telegram bot; optional Home Assistant, MQTT). An outline that runs the steps in `lib/` (one file per area; `lib/os/` holds what differs between Ubuntu and Debian)
- `bmc/` + `lib/bmc.sh` — the DIY BMC appliance and its deploy step (`--bmc`), see [bmc/README.md](bmc/README.md)
- `tools/fleet.py` — reads and checks the optional `fleet.yaml` (or signed registry) for the deploy script (`examples/fleet.*.yaml`)
- `telegram-bot/governance.py` — host actions through the Autonomy policy check and action gateway, with an audit log (`/audit`)
- `telegram-bot/controlplane.py` — signed heartbeats between the nodes of a fleet (only used with two or more nodes); built on [`autonomy-core`](https://github.com/realsystem/autonomy/tree/main/core), and speaks Autonomy envelopes to peers that support them
- `secrets.sh` — Encrypted secrets management on target

**Plugins:**
- `plugins/victron-shunt/` — Victron Smart Shunt BLE monitor
- `plugins/renogy-rover/` — Renogy Rover MPPT BLE monitor
- `plugins/nut-power/` — NUT-based power loss monitor

**Configuration:**
- `bootstrap.cfg.example` — Configuration template
- `DEPLOYMENT.md` — Detailed deployment reference

## Plugin Installation

### Victron Smart Shunt

```bash
# Local CLI testing
make victron-setup
make victron-scan        # Find devices
victron-shunt read --address XX:XX:XX:XX:XX:XX --key YOUR_KEY

# Install as systemd service
make victron-install
sudo nano /etc/victron-shunt/config.yaml  # Add address and key
sudo systemctl restart victron-shunt
```

### Renogy Rover MPPT

```bash
# Local CLI testing
make renogy-setup
make renogy-scan         # Find BT-2 modules
renogy-rover read --address XX:XX:XX:XX:XX:XX

# Install as systemd service
make renogy-install
sudo nano /etc/renogy-rover/config.yaml  # Add address
sudo systemctl restart renogy-rover
```

### NUT Power Monitor

```bash
# Install on laptop (auto-shutdown on power loss)
make nut-install
make nut-status          # Check battery status
```

### Uninstalling add-ons

```bash
sudo ./deploy-edge-server.sh --uninstall
```

Like the install, it asks about each add-on that is installed (Victron Smart
Shunt, Renogy Rover, power loss monitor) and leaves the others alone. For the
two Bluetooth add-ons it also asks whether to delete the saved configuration
(device key, MQTT password); by default it is kept so a reinstall can reuse it.
Shared packages (bluez, NUT) stay installed. The add-on's setting in
`deploy.env` is switched off, so `--auto` / `/redeploy` does not bring it back.

For scripted use, answer in advance with `VICTRON_UNINSTALL`, `RENOGY_UNINSTALL`,
`NUT_POWER_UNINSTALL` (`true` removes, `false` keeps) and `REMOVE_ADDON_CONFIG`.
Each plugin also has its own `plugins/<name>/uninstall.sh`. Home Assistant, MQTT
and the Telegram bot are controlled by their `INSTALL_*` settings, not this option.

## Development

```bash
# Setup (creates venv and installs dependencies)
make setup

# Run Python tests
make pytest

# Run all tests
make test-scripts   # Shell script tests
make pytest         # Python unit tests
make test           # Docker integration tests

# Same lint/type/coverage checks as CI
make ci-local

# Plugin tests
make victron-test
make renogy-test

# HA Integration test (local Docker)
make ha-test         # Start HA + MQTT + simulator
make ha-test-stop    # Stop test environment
```

### CI

`.github/workflows/test.yml` runs on every push/PR to `main` using only
GitHub-hosted runners and GitHub's own actions (no external services):

| Job | What it checks |
|-----|----------------|
| Python tests | `pytest` on 3.10–3.13 with branch coverage (fails under 85%); the suite also exercises `secrets.sh`, the deploy scripts' generated configs and the NUT poller |
| Python lint & types | black, ruff, mypy |
| Plugin tests | victron-shunt and renogy-rover tests + ruff (fails under 75% coverage) |
| Shell lint & tests | `bash -n`, ShellCheck on every script, `tests/test-scripts.sh` |
| Docker Compose | `docker compose config` for every compose file |
| Integration | starts the lite stack and checks Mosquitto + Frigate |
| Ansible collection lint | yamllint, ansible-lint (production profile), syntax check, build |
| Ansible collection on a real machine | `ansible/tests/converge.sh` makes the runner an edge server: install, second run without a change, a firewall rule removed, a forgotten role refused, verify |

Coverage is shown in each run's job summary and the HTML report is attached
as the `coverage-core` artifact.

## Secrets

Secrets are stored in `~/.edge-server-secrets/secrets.enc` (AES-256 encrypted).

Supported secrets:
- `TAILSCALE_AUTH_KEY` — Tailscale auth key
- `MQTT_USER` / `MQTT_PASS` — MQTT broker credentials
- `REOLINK_USER` / `REOLINK_PASS` — Camera credentials
- `EXTERNAL_DRIVE_UUID` — Storage drive UUID

```bash
./secrets.sh list      # Show stored keys
./secrets.sh get KEY   # Get a value
./secrets.sh set K V   # Set a value
./secrets.sh edit      # Edit all secrets
```

## License

Apache License 2.0, see [LICENSE](LICENSE).
