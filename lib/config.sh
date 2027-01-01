# shellcheck shell=bash
# Defaults for every setting. Each one is VAR="${VAR:-default}", so an environment
# variable, the fleet file or the saved deploy.env (all read before this file) wins.

# Tailscale auth key (generate at https://login.tailscale.com/admin/settings/keys)
# Leave empty to skip Tailscale setup or set interactively
TAILSCALE_AUTH_KEY="${TAILSCALE_AUTH_KEY:-}"

# External storage UUID for Frigate video retention
# Find with: lsblk -o NAME,UUID,SIZE,MOUNTPOINT
# Leave empty to be prompted during installation
EXTERNAL_DRIVE_UUID="${EXTERNAL_DRIVE_UUID:-}"
# Format an empty extra drive for the recordings without anyone present (lib/storage.sh). Never
# by default, and never saved in deploy.env: it takes BOTH of these, and the second one must
# repeat the first, e.g. EXTERNAL_DRIVE_DEVICE=/dev/sdb FORMAT_EXTERNAL_DRIVE=yes-erase-/dev/sdb.
# A device that is mounted, holds the system, or already has a file system or partition table is
# refused unless EXTERNAL_DRIVE_ERASE_EXISTING=true says that data may go too. The new drive's
# UUID becomes EXTERNAL_DRIVE_UUID (saved), so later runs only mount it.
EXTERNAL_DRIVE_DEVICE="${EXTERNAL_DRIVE_DEVICE:-}"
FORMAT_EXTERNAL_DRIVE="${FORMAT_EXTERNAL_DRIVE:-}"
EXTERNAL_DRIVE_ERASE_EXISTING="${EXTERNAL_DRIVE_ERASE_EXISTING:-false}"
DRIVE_PLAN=""  # what external_drive_plan decided: format, ready (already prepared) or empty

# Files the deploy edits on the host (variables so tests can point them elsewhere)
FSTAB_FILE="${FSTAB_FILE:-/etc/fstab}"
APT_CONF_DIR="${APT_CONF_DIR:-/etc/apt/apt.conf.d}"

# Storage mount point
STORAGE_MOUNT="${EDGE_STORAGE_DIR:-/mnt/storage}"

# Application directory
APP_DIR="${EDGE_SERVER_DIR:-/opt/edge-server}"
SOURCE_DIR="$APP_DIR/source"  # checkout that --auto updates and deploys from

# Local subnet for firewall rules (CIDR notation)
# Empty (the default) = use the network of the ethernet interface, detected on every
# deploy (resolve_local_subnet). Set it, e.g. LOCAL_SUBNET=10.0.0.0/24, to pin one.
LOCAL_SUBNET="${LOCAL_SUBNET:-}"
LOCAL_SUBNET_REQUEST="$LOCAL_SUBNET"  # what gets saved for --auto: empty = keep detecting

# Timezone: TIMEZONE, else the one this machine is already set to (an install that
# was deployed before keeps its zone), else UTC. A fleet file sets it per site.
system_timezone() {
    local tz=""
    tz=$(timedatectl show -p Timezone --value 2> /dev/null) || tz=""
    [[ -n "$tz" ]] || tz=$(head -n 1 /etc/timezone 2> /dev/null) || tz=""
    if [[ "$tz" =~ ^[A-Za-z][A-Za-z0-9_+/-]*$ && "$tz" != "n/a" ]]; then
        echo "$tz"
    else
        echo UTC
    fi
}
TIMEZONE="${TIMEZONE:-$(system_timezone)}"

# Optional services (off by default). Turning one off on an existing server
# removes its container but keeps its data directory, so it can be re-enabled.
INSTALL_HOMEASSISTANT="${INSTALL_HOMEASSISTANT:-false}"
INSTALL_MQTT="${INSTALL_MQTT:-false}"
# Open the firewall for a network boot server on this host (its own software sets it up, for example
# `./deploy pxe-server` of github.com/realsystem/homelab). Every deploy resets UFW, so it is a setting.
PXE_FIREWALL="${PXE_FIREWALL:-false}"
PXE_HTTP_PORT="${PXE_HTTP_PORT:-8069}"
# Ports of other software on this host: "ADDRESS:PORT[/tcp|/udp] ...", an IPv4 address or network each
FIREWALL_ALLOW="${FIREWALL_ALLOW:-}"
# false: no Frigate on this server (its container is removed, its configuration and recordings stay)
INSTALL_FRIGATE="${INSTALL_FRIGATE:-true}"
# Which images a deploy fetches. always: also a newer build of a tag that is already here (:stable), which
# restarts that container. missing: only images that are not here, so a deploy touches nothing else
PULL_IMAGES="${PULL_IMAGES:-always}"
# Home Assistant container: image, network and devices (lib/homeassistant.sh)
HOMEASSISTANT_DEFAULT_IMAGE="ghcr.io/home-assistant/home-assistant:stable"
HOMEASSISTANT_IMAGE="${HOMEASSISTANT_IMAGE:-$HOMEASSISTANT_DEFAULT_IMAGE}"
HOMEASSISTANT_NETWORK="${HOMEASSISTANT_NETWORK:-bridge}"
HOMEASSISTANT_DEVICES="${HOMEASSISTANT_DEVICES:-}"
HOMEASSISTANT_DEVICES_ACTIVE=()
# Job processor control plane (github.com/realsystem/processor): a durable job queue that
# workers elsewhere (a GPU machine at home, say) poll over Tailscale. Off by default.
# Its port is published on this node's Tailscale address only (PROCESSOR_BIND overrides).
INSTALL_PROCESSOR="${INSTALL_PROCESSOR:-false}"
PROCESSOR_IMAGE="${PROCESSOR_IMAGE:-ghcr.io/realsystem/processor-control-plane:sha-aa7e243}"
PROCESSOR_PORT="${PROCESSOR_PORT:-8090}"
PROCESSOR_BIND="${PROCESSOR_BIND:-}"
PROCESSOR_ADMIN_EMAIL="${PROCESSOR_ADMIN_EMAIL:-owner@edge.local}"
PROCESSOR_WORKER_AUTH="${PROCESSOR_WORKER_AUTH:-signature}"
# Glances (lib/glances.sh): system readings that Home Assistant's built-in Glances integration
# pulls from this machine. auto: on when a Home Assistant address was configured for this node
# (a fleet file, HA_HOST in the environment); classic installs without one are unchanged.
# The image is pinned to Glances 4.x on purpose: HA's integration was checked against REST API v4
# and "latest" is 5.x. It is the one place to change the version, and is not saved in
# deploy.env, so a new pin reaches nodes on their next deploy.
INSTALL_GLANCES="${INSTALL_GLANCES:-auto}"
GLANCES_DEFAULT_IMAGE="nicolargo/glances:4.5.10-full"
GLANCES_IMAGE="${GLANCES_IMAGE:-$GLANCES_DEFAULT_IMAGE}"
GLANCES_PORT="${GLANCES_PORT:-61208}"
GLANCES_HOSTNAME="${GLANCES_HOSTNAME:-}"
GLANCES_ACTIVE=false
# What Frigate does (lib/frigate.sh). Empty means "not chosen": a manual run asks, a batch run
# takes the default shown. Every one is saved in deploy.env, so --auto repeats the answer.
#   ENABLE_HWACCEL        auto: Intel VA-API decoding when the GPU supports it | true | false
#   FRIGATE_DETECTOR      auto: OpenVINO on the Intel GPU, else on the CPU (x86), else cpu
#                         | openvino-gpu | openvino-cpu | cpu   ("openvino" = openvino-gpu)
#   FRIGATE_OBJECTS       people | common (people, vehicles, animals) | all | person,dog,...
#   FRIGATE_RECORD_MODE   motion | continuous (24/7), kept FRIGATE_RECORD_DAYS days (14);
#                         alerts and detections FRIGATE_ALERT_DAYS days (10)
ENABLE_HWACCEL="${ENABLE_HWACCEL:-}"
DRI_DEVICE="${DRI_DEVICE:-/dev/dri/renderD128}"  # overridable for tests
FRIGATE_DETECTOR="${FRIGATE_DETECTOR:-}"
FRIGATE_OBJECTS="${FRIGATE_OBJECTS:-}"
FRIGATE_RECORD_MODE="${FRIGATE_RECORD_MODE:-}"
FRIGATE_RECORD_DAYS="${FRIGATE_RECORD_DAYS:-}"
FRIGATE_ALERT_DAYS="${FRIGATE_ALERT_DAYS:-}"
# false: leave an existing config.yml alone (the new settings go to config.yml.new only)
FRIGATE_CONFIG_MERGE="${FRIGATE_CONFIG_MERGE:-true}"

# Home Assistant that the bot's /status pings and probes. A fleet file takes it from the
# ha node at this node's site. Without one (classic mode) the check keeps watching the
# address installs made before fleet mode were set up for; HA_HOST= (empty) in the
# environment or in .telegram switches it off, another address replaces it.
LEGACY_HA_HOST="10.0.0.2"
HA_HOST="${HA_HOST-$LEGACY_HA_HOST}"
HA_PORT="${HA_PORT:-8123}"
# Control plane (signed heartbeats between the nodes of a fleet of two or more). Only a
# fleet file turns it on; CONTROL_ACTIVE says it actually got set up on this run.
CONTROL_PLANE="${CONTROL_PLANE:-false}"
CONTROL_PORT="${CONTROL_PORT:-7443}"
CONTROL_ACTIVE=false
CONTROL_PUBLISH=""  # host addresses the control port is published on
NODE_PUBLIC_KEY=""
# Who this machine is in the fleet (labels only: never a path, container or unit name)
EDGE_NODE="${EDGE_NODE:-}"
EDGE_SITE="${EDGE_SITE:-}"
EDGE_OPERATORS="${EDGE_OPERATORS:-}"  # Telegram user ids from the fleet file
EDGE_BOT_ID="${EDGE_BOT_ID:-}"

# Telegram bot (/status, /diag): "auto" installs it when a .telegram file with
# the bot token exists (see README); "false" never installs it.
INSTALL_TELEGRAM_BOT="${INSTALL_TELEGRAM_BOT:-auto}"
INSTALL_TELEGRAM_BOT_REQUEST="$INSTALL_TELEGRAM_BOT"  # prepare_telegram_bot may switch it off
TELEGRAM_IMAGE="edge-telegram-bot:local"
TELEGRAM_CHANGED=false
TELEGRAM_REBOOT_ENABLED=false  # /reboot: needs REBOOT_TOTP_SECRET in .telegram
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"

# Frigate image. Pinned: the stack must come up the same way after every boot,
# so a new upstream release never arrives unattended. To upgrade, change this
# and run the deploy script again.
FRIGATE_IMAGE="${FRIGATE_IMAGE:-ghcr.io/blakeblackshear/frigate:0.18.2}"

# Where --auto gets new code, and whether the new commit must have passed CI
# (GitHub check runs) first. VERIFY_TIMEOUT: seconds to wait for the stack to come up.
REDEPLOY_REPO="${REDEPLOY_REPO:-https://github.com/realsystem/edge_server.git}"
# --auto deploys release tags only: v1.0, v1.2, v2.0.1. Not branches, not commit ids,
# not pre-release names. Deliberately a constant, not a setting.
readonly RELEASE_TAG_REGEX='^v[0-9]+\.[0-9]+(\.[0-9]+)?$'
REDEPLOY_REQUIRE_CI="${REDEPLOY_REQUIRE_CI:-true}"
# false on a host whose versions another tool decides (ansible/collection): no /redeploy watcher,
# the bot says so, and --auto refuses. A plain manual run keeps a saved false.
REDEPLOY_ENABLED="${REDEPLOY_ENABLED:-true}"
VERIFY_TIMEOUT="${VERIFY_TIMEOUT:-300}"
REDEPLOY_LOCK_FILE="${REDEPLOY_LOCK_FILE:-/run/lock/edge-redeploy.lock}"
ROLLED_BACK=false

# MQTT credentials (only used when INSTALL_MQTT=true)
MQTT_USER="${MQTT_USER:-admin}"
MQTT_PASS="${MQTT_PASS:-}"

# Batch mode - skip interactive prompts (set to "true" for automated runs)
BATCH_MODE="${BATCH_MODE:-false}"

# Frigate config: kept on re-deploy unless this is "true" (old one is backed up)
FRIGATE_CONFIG_OVERWRITE="${FRIGATE_CONFIG_OVERWRITE:-false}"

# Platform: "omv" (OpenMediaVault: its firewall, network, time zone, drive mounts and
# update settings are left to OMV, see lib/platform.sh), "generic" (plain Ubuntu or
# Debian), or empty to detect. "generic" on OMV deploys as plain Debian anyway.
HOST_PLATFORM="${HOST_PLATFORM:-}"

# What kind of machine this is: "laptop" or "server" (see lib/host.sh). Empty asks on
# a manual run, with the type detected from the hardware as the answer offered; batch
# runs take the detected type. A laptop gets lid/sleep handling and the power loss
# monitor; a server's power settings are left as they are.
HOST_TYPE="${HOST_TYPE:-}"

# Victron Smart Shunt (optional BLE battery monitor)
# Set to "true" to install, or leave empty to be prompted
VICTRON_INSTALL="${VICTRON_INSTALL:-}"
VICTRON_ADDRESS="${VICTRON_ADDRESS:-}"
VICTRON_KEY="${VICTRON_KEY:-}"

# NUT Power Monitor (auto-shutdown on battery)
# Set to "true" to install, or leave empty to be offered it on a laptop with a battery
NUT_POWER_INSTALL="${NUT_POWER_INSTALL:-}"
NUT_SHUTDOWN_DELAY="${NUT_SHUTDOWN_DELAY:-600}"  # Seconds on battery before shutdown
NUT_LOW_BATTERY="${NUT_LOW_BATTERY:-20}"          # Shutdown below this battery %

# Renogy Rover MPPT (optional BLE solar charger monitor)
# Set to "true" to install, or leave empty to be prompted
RENOGY_INSTALL="${RENOGY_INSTALL:-}"
RENOGY_ADDRESS="${RENOGY_ADDRESS:-}"

# Host protection (lib/protect.sh), off unless asked for:
# CONFIG_BACKUP_DIR=/some/folder  nightly backup of this server's configuration there (put it
#   on another disk); the newest CONFIG_BACKUP_KEEP archives are kept.
# MD_ALERT=true  local alert program for the software RAID monitor; only where mdadm arrays
#   exist and mdadm.conf has no MAILADDR/PROGRAM.
CONFIG_BACKUP_DIR="${CONFIG_BACKUP_DIR:-}"
CONFIG_BACKUP_KEEP="${CONFIG_BACKUP_KEEP:-14}"
MD_ALERT="${MD_ALERT:-false}"
# CPU_NO_TURBO=true keeps an Intel CPU out of turbo boost (about 8-15 W instead of bursts above
# that) by writing 1 to intel_pstate/no_turbo at every boot (a oneshot unit). Only where that
# file exists; elsewhere the deploy says so and does nothing. Back to false removes the unit
# and lets turbo work again.
CPU_NO_TURBO="${CPU_NO_TURBO:-false}"

# Serial console (lib/serial.sh), off unless asked for: kernel console, GRUB menu and a login prompt
# on a built-in serial port (COM port), for reaching a headless server over a cable. Empty asks on a
# manual run and leaves things alone on a batch run; true installs; false removes what we installed.
SERIAL_CONSOLE="${SERIAL_CONSOLE:-}"
SERIAL_CONSOLE_PORT="${SERIAL_CONSOLE_PORT:-auto}"
SERIAL_CONSOLE_BAUD="${SERIAL_CONSOLE_BAUD:-115200}"
SERIAL_GRUB_TIMEOUT="${SERIAL_GRUB_TIMEOUT:-5}"

# Outside-monitor heartbeat (lib/heartbeat.sh), off unless asked for. HEARTBEAT_URL_FILE is a file
# (mode 600) with the monitor's push URL; only its path, the name and the key are saved in
# deploy.env, never the URL. HEARTBEAT_NAME labels the message; HEARTBEAT_URL_KEY picks a line
# when the file has several.
HEARTBEAT="${HEARTBEAT:-false}"
HEARTBEAT_URL_FILE="${HEARTBEAT_URL_FILE:-}"
HEARTBEAT_NAME="${HEARTBEAT_NAME:-}"
HEARTBEAT_URL_KEY="${HEARTBEAT_URL_KEY:-}"

# Recordings folder (lib/recordings.sh). STORAGE_MIGRATE: when EDGE_STORAGE_DIR changes, move the
# recordings already there to the new folder (true), leave them (false), or ask (empty; batch
# runs leave them with a warning). FRIGATE_SHARE=true publishes the recordings on OpenMediaVault
# as a shared folder with a read-only NFS share for FRIGATE_SHARE_CLIENT (default: the local network).
STORAGE_MIGRATE="${STORAGE_MIGRATE:-}"
FRIGATE_SHARE="${FRIGATE_SHARE:-false}"
FRIGATE_SHARE_CLIENT="${FRIGATE_SHARE_CLIENT:-}"

# Uninstall (--uninstall): "true" removes without asking, "false" skips without
# asking, empty asks. REMOVE_ADDON_CONFIG does the same for the saved settings
# (device key, MQTT password) of the Bluetooth add-ons; they are kept by default.
VICTRON_UNINSTALL="${VICTRON_UNINSTALL:-}"
RENOGY_UNINSTALL="${RENOGY_UNINSTALL:-}"
NUT_POWER_UNINSTALL="${NUT_POWER_UNINSTALL:-}"
REMOVE_ADDON_CONFIG="${REMOVE_ADDON_CONFIG:-}"

# DIY BMC appliance (lib/bmc.sh, bmc/README.md). DEPLOY_PROFILE=bmc deploys only that, on a Raspberry
# Pi: no Frigate, Docker or bot. The default profile, full, is everything else and is unchanged.
DEPLOY_PROFILE_GIVEN="${DEPLOY_PROFILE:+yes}"  # set by the caller, not just the default
DEPLOY_PROFILE="${DEPLOY_PROFILE:-full}"
BMC_CONFIG_FILE="${BMC_CONFIG_FILE:-}"
BMC_API_TOKEN="${BMC_API_TOKEN:-}"        # secrets: never saved in deploy.env
BMC_MQTT_PASSWORD="${BMC_MQTT_PASSWORD:-}"
BMC_HW_WATCHDOG="${BMC_HW_WATCHDOG:-true}"
BMC_SER2NET="${BMC_SER2NET:-false}"
BMC_SERIAL_DEVICE="${BMC_SERIAL_DEVICE:-}"
BMC_SERIAL_LISTEN="${BMC_SERIAL_LISTEN:-127.0.0.1}"
BMC_VERIFY_TIMEOUT="${BMC_VERIFY_TIMEOUT:-60}"
BMC_USER="diy-bmc"
BMC_ETC_DIR="${BMC_ETC_DIR:-/etc/diy-bmc}"   # overridable for tests
BMC_OPT_DIR="${BMC_OPT_DIR:-/opt/diy-bmc}"
