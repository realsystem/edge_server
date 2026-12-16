# shellcheck shell=bash
# The DIY BMC appliance (bmc/): a Raspberry Pi that watches Linux hosts on the LAN and recovers them
# through ATX optocouplers, Wake-on-LAN or a relay (see bmc/README.md). A Pi like this runs no
# Frigate, no Docker and no Telegram bot, so it has its own short deploy:
#
#   sudo ./deploy-edge-server.sh --bmc --bmc-config my-bmc.yaml
#
# Settings (environment variables; --bmc and --bmc-config set the first two):
#   DEPLOY_PROFILE=full|bmc    bmc: deploy only this appliance (default full: everything else, unchanged)
#   BMC_CONFIG_FILE=PATH       the daemon's config.yaml (bmc/config.example.yaml), without secrets. Installed as
#                              /etc/diy-bmc/config.yaml; a copy is kept so later runs need no flag. Without it
#                              the appliance is installed but not started.
#   BMC_API_TOKEN              the REST API token. Default: the one in /etc/diy-bmc/api-token, else a new random one
#   BMC_MQTT_PASSWORD          the MQTT password (only when the config has mqtt enabled with a username)
#   BMC_HW_WATCHDOG=true       have systemd feed the Pi's hardware watchdog (default true)
#   BMC_SER2NET=false          true: serial-over-LAN with ser2net (needs BMC_SERIAL_DEVICE, a /dev/serial/by-id path)
#   BMC_SERIAL_LISTEN=127.0.0.1  the address ser2net listens on (it is a root console with no login: keep it local)
#
# The token and the password are secrets: they live in root:diy-bmc files (mode 640), are never put on a
# command line, in the log, in deploy.env or in config.yaml. A token the deploy generates is shown once, at the end.
# An /etc/diy-bmc/config.yaml that was edited by hand is never overwritten (the new one goes to config.yaml.new).

BMC_CHANGED=false          # the daemon, its unit or its config changed: restart
BMC_REBOOT_NEEDED=false    # a boot setting was added: the hardware watchdog needs one reboot
BMC_TOKEN_GENERATED=""     # a token made by this run, for the summary
BMC_READ_TOKEN_GENERATED=""  # the read-only token, if this run made it
BMC_SOURCE=""              # the config.yaml to install
BMC_HTTP_ENABLED=false BMC_HTTP_PORT=8080 BMC_MQTT_AUTH=false BMC_DRY_RUN=true

# What the last deploy on this machine was (deploy.env), "" when unknown.
saved_deploy_profile() {
    sed -n "s/^\[\[ -v DEPLOY_PROFILE \]\] || DEPLOY_PROFILE=//p" "$SETTINGS_FILE" 2> /dev/null | tail -n 1 || true
}

# python3-yaml reads the config. A fresh image may have no package lists yet.
bmc_require_yaml() {
    python3 -c 'import yaml' 2> /dev/null && return 0
    info "Installing python3-yaml (needed to read the BMC config)..."
    apt-get update -qq || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-yaml
    python3 -c 'import yaml' 2> /dev/null || fatal "python3-yaml is missing and could not be installed"
}

bmc_daemon_script() { echo "$EDGE_SCRIPT_DIR/bmc/bmc_daemon.py"; }

is_raspberry_pi() {
    tr -d '\0' < "${PI_MODEL_FILE:-/proc/device-tree/model}" 2> /dev/null | grep -q "Raspberry Pi"
}

# Group of a secret or config file: the service user reads it, nobody else.
bmc_protect() {
    local file="$1" mode="$2"
    chmod "$mode" "$file"
    if getent group "$BMC_USER" > /dev/null 2>&1; then
        chgrp "$BMC_USER" "$file" 2> /dev/null || true
    fi
}

# Copy SRC to DST with MODE when it differs; a change means the service has to restart.
bmc_install() {
    local src="$1" dst="$2" mode="$3"
    if [[ -f "$dst" ]] && cmp -s "$src" "$dst"; then
        chmod "$mode" "$dst"
        return 0
    fi
    install -m "$mode" "$src" "$dst"
    BMC_CHANGED=true
}

# KEY=value lines of `bmc_daemon.py --print-settings` for the config at $1 (no secrets).
bmc_read_settings() {
    local line key
    while IFS= read -r line; do
        key=${line%%=*}
        case "$key" in
            http_enabled) BMC_HTTP_ENABLED=${line#*=} ;;
            http_port) BMC_HTTP_PORT=${line#*=} ;;
            mqtt_auth) BMC_MQTT_AUTH=${line#*=} ;;
            dry_run) BMC_DRY_RUN=${line#*=} ;;
        esac
    done < <(python3 "$(bmc_daemon_script)" --config "$1" --check-config --skip-secret-files --print-settings 2> /dev/null)
}

# Which config.yaml this run installs: the one given, else the copy of the last run, else none
# (a config.yaml already in /etc/diy-bmc is simply left alone).
bmc_resolve_source() {
    local kept="$APP_DIR/bmc/config.source.yaml"
    BMC_SOURCE=""
    if [[ -n "$BMC_CONFIG_FILE" ]]; then
        [[ -f "$BMC_CONFIG_FILE" && -r "$BMC_CONFIG_FILE" ]] \
            || fatal "BMC_CONFIG_FILE $BMC_CONFIG_FILE is not a readable file"
        BMC_SOURCE=$(realpath "$BMC_CONFIG_FILE")
    elif [[ -f "$kept" ]]; then
        BMC_SOURCE="$kept"
    fi
}

bmc_require_root() { [[ $EUID -eq 0 ]] || fatal "This script must be run as root (use sudo)"; }  # tests replace it

bmc_preflight() {
    info "Running pre-flight checks for the BMC appliance..."
    bmc_require_root
    [[ "$DEPLOY_PROFILE" == "bmc" || "$DEPLOY_PROFILE" == "full" ]] \
        || fatal "DEPLOY_PROFILE must be full or bmc, not '$DEPLOY_PROFILE'"
    [[ "$FLEET_ACTIVE" != "true" ]] \
        || fatal "The BMC appliance is not part of a fleet file yet: run it without --config (or --classic first)"
    os_require
    success "OS: $OS_PRETTY_NAME"
    command -v systemctl > /dev/null 2>&1 || fatal "systemd is required"
    [[ -r "$(bmc_daemon_script)" ]] \
        || fatal "bmc/bmc_daemon.py is missing next to the deploy script: copy the whole edge_server folder"
    info "Testing internet connectivity..."
    check_internet
    local free_space
    free_space=$(df -BG / | awk 'NR==2 {gsub("G",""); print $4}')
    [[ "$free_space" -ge 1 ]] || fatal "Insufficient disk space: ${free_space}GB available, need at least 1GB"
    if ! is_raspberry_pi; then
        warn "This does not look like a Raspberry Pi: GPIO cannot be driven here, keep dry_run: true in the config"
    fi
    case "$BMC_HW_WATCHDOG" in true | false) ;; *) fatal "BMC_HW_WATCHDOG must be true or false, not '$BMC_HW_WATCHDOG'" ;; esac
    case "$BMC_SER2NET" in true | false) ;; *) fatal "BMC_SER2NET must be true or false, not '$BMC_SER2NET'" ;; esac
    [[ "$BMC_SERIAL_LISTEN" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] \
        || fatal "BMC_SERIAL_LISTEN '$BMC_SERIAL_LISTEN' is not an IPv4 address"
    if [[ -n "$BMC_SERIAL_DEVICE" ]] && [[ ! "$BMC_SERIAL_DEVICE" =~ ^/dev/[A-Za-z0-9._/:@+-]+$ || "$BMC_SERIAL_DEVICE" == *..* ]]; then
        fatal "BMC_SERIAL_DEVICE '$BMC_SERIAL_DEVICE' is not a /dev path of plain characters"
    fi

    # python3-yaml first: the config is checked before anything else changes
    bmc_require_yaml
    bmc_resolve_source
    local check="$BMC_SOURCE"
    [[ -n "$check" ]] || check="$BMC_ETC_DIR/config.yaml"
    if [[ -f "$check" ]]; then
        python3 "$(bmc_daemon_script)" --config "$check" --check-config --skip-secret-files \
            || fatal "$check is not a valid BMC config: nothing has been changed"
        bmc_read_settings "$check"
    else
        warn "No BMC config (BMC_CONFIG_FILE): the appliance will be installed but not started"
    fi

    # MQTT with a login needs its password now: an unattended run cannot ask later
    if [[ "$BMC_MQTT_AUTH" == "true" && -z "$BMC_MQTT_PASSWORD" && ! -s "$BMC_ETC_DIR/mqtt-password" ]]; then
        if [[ "$BATCH_MODE" == "true" ]]; then
            fatal "The config enables MQTT with a username: set BMC_MQTT_PASSWORD (or create $BMC_ETC_DIR/mqtt-password)"
        fi
        read -rsp "MQTT password for the BMC: " BMC_MQTT_PASSWORD
        echo
        [[ -n "$BMC_MQTT_PASSWORD" ]] || fatal "An MQTT password is needed (mqtt.username is set in the config)"
    fi
    if [[ -z "$TAILSCALE_AUTH_KEY" && "$BATCH_MODE" != "true" ]]; then
        read -rp "Enter Tailscale auth key (or press Enter to skip Tailscale setup): " TAILSCALE_AUTH_KEY
    fi
    success "Pre-flight checks completed"
}

bmc_install_packages() {
    local -a packages=(
        ca-certificates curl openssl iputils-ping python3 python3-yaml python3-aiohttp
        python3-paho-mqtt python3-libgpiod ufw unattended-upgrades
    )
    [[ "$BMC_SER2NET" != "true" ]] || packages+=(ser2net)
    info "Updating package lists..."
    apt-get update -qq
    info "Installing packages for the BMC..."
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${packages[@]}"
    configure_unattended_upgrades
    success "Packages installed"
}

bmc_create_user() {
    getent group gpio > /dev/null 2>&1 || groupadd --system gpio
    if ! id -u "$BMC_USER" > /dev/null 2>&1; then
        useradd --system --user-group --home-dir /var/lib/diy-bmc --no-create-home \
            --shell /usr/sbin/nologin "$BMC_USER"
        info "Created the system user $BMC_USER"
    fi
    id -nG "$BMC_USER" 2> /dev/null | tr ' ' '\n' | grep -qx gpio || usermod -aG gpio "$BMC_USER"
}

# config.yaml: installed when new or unchanged since the last deploy; an edited one is kept.
bmc_install_config() {
    local dst="$BMC_ETC_DIR/config.yaml" sumfile="$BMC_ETC_DIR/.config.yaml.sha256" kept="$APP_DIR/bmc/config.source.yaml"
    local now="" then=""
    if [[ -z "$BMC_SOURCE" ]]; then
        [[ -f "$dst" ]] || return 0
        info "Keeping $dst"
        return 0
    fi
    if [[ "$BMC_SOURCE" != "$kept" ]]; then
        mkdir -p "$APP_DIR/bmc"
        install -m 600 "$BMC_SOURCE" "$kept"
    fi
    if [[ ! -f "$dst" ]]; then
        install -m 640 "$BMC_SOURCE" "$dst"
        BMC_CHANGED=true
    elif cmp -s "$BMC_SOURCE" "$dst"; then
        :
    else
        now=$(sha256sum "$dst" | awk '{print $1}')
        then=$(cat "$sumfile" 2> /dev/null || true)
        if [[ -n "$then" && "$now" == "$then" ]]; then
            install -m 640 "$BMC_SOURCE" "$dst"
            BMC_CHANGED=true
            info "Updated $dst from $BMC_SOURCE"
        else
            install -m 640 "$BMC_SOURCE" "$dst.new"
            bmc_protect "$dst.new" 640
            warn "$dst was edited by hand and is kept. The config you gave is $dst.new: compare and move it over when you want it."
        fi
    fi
    bmc_protect "$dst" 640
    sha256sum "$dst" | awk '{print $1}' > "$sumfile"
}

# $1 = file, $2 = value ("-" read from stdin is not used: the value never reaches a command line
# except as a bash builtin's argument)
bmc_write_secret() {
    local file="$1" value="$2" tmp
    tmp=$(umask 077 && mktemp "$file.XXXXXX")
    printf '%s\n' "$value" > "$tmp"
    bmc_protect "$tmp" 640
    mv "$tmp" "$file"
}

bmc_install_secrets() {
    local token="$BMC_ETC_DIR/api-token" pw="$BMC_ETC_DIR/mqtt-password" current=""
    if [[ -n "$BMC_API_TOKEN" ]]; then
        current=$(cat "$token" 2> /dev/null || true)
        [[ "$current" == "$BMC_API_TOKEN" ]] || bmc_write_secret "$token" "$BMC_API_TOKEN"
    elif [[ ! -s "$token" ]]; then
        BMC_TOKEN_GENERATED=$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')
        bmc_write_secret "$token" "$BMC_TOKEN_GENERATED"
        info "Made a new API token (shown at the end, stored in $token)"
    fi
    bmc_protect "$token" 640
    # A second token that can only read (status, audit): for dashboards and people who must not
    # be able to power-cycle a host. Never replaced once it exists.
    local rtoken="$BMC_ETC_DIR/read-token"
    if [[ ! -s "$rtoken" ]]; then
        BMC_READ_TOKEN_GENERATED=$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')
        bmc_write_secret "$rtoken" "$BMC_READ_TOKEN_GENERATED"
        info "Made a read-only API token (shown at the end, stored in $rtoken)"
    fi
    bmc_protect "$rtoken" 640
    if [[ -n "$BMC_MQTT_PASSWORD" ]]; then
        current=$(cat "$pw" 2> /dev/null || true)
        [[ "$current" == "$BMC_MQTT_PASSWORD" ]] || bmc_write_secret "$pw" "$BMC_MQTT_PASSWORD"
        bmc_protect "$pw" 640
    fi
}

# Have systemd feed the Pi's hardware watchdog, so a frozen Pi resets itself. A reboot is needed
# only when the boot config had to change.
bmc_hw_watchdog() {
    [[ "$BMC_HW_WATCHDOG" == "true" ]] || return 0
    local dir="${SYSTEMD_CONF_DIR:-/etc/systemd/system.conf.d}" file tmp cfg=""
    file="$dir/10-diy-bmc-watchdog.conf"
    mkdir -p "$dir"
    tmp=$(mktemp)
    printf '# Written by deploy-edge-server.sh (BMC_HW_WATCHDOG)\n[Manager]\nRuntimeWatchdogSec=15s\nRebootWatchdogSec=2min\n' > "$tmp"
    if ! cmp -s "$tmp" "$file" 2> /dev/null; then
        install -m 644 "$tmp" "$file"
        systemctl daemon-reexec || warn "systemctl daemon-reexec failed: the watchdog starts at the next boot"
        info "Hardware watchdog: systemd now feeds /dev/watchdog every 15 s"
    fi
    rm -f "$tmp"
    if is_raspberry_pi; then
        for cfg in "${BOOT_CONFIG_FILE:-/boot/firmware/config.txt}" /boot/config.txt; do
            [[ -f "$cfg" ]] && break
            cfg=""
        done
        if [[ -n "$cfg" ]] && ! grep -qE '^[[:space:]]*dtparam=watchdog=on' "$cfg"; then
            printf '\n# diy-bmc: hardware watchdog\ndtparam=watchdog=on\n' >> "$cfg"
            BMC_REBOOT_NEEDED=true
            info "Added dtparam=watchdog=on to $cfg"
        fi
        if [[ ! -e /dev/watchdog && "$BMC_REBOOT_NEEDED" != "true" ]]; then
            warn "/dev/watchdog does not exist: the hardware watchdog is not active (check 'dmesg | grep -i wdt')"
        fi
    fi
}

# Serial-over-LAN. Opt-in, because ser2net.yaml needs the adapter's path.
bmc_ser2net() {
    [[ "$BMC_SER2NET" == "true" ]] || return 0
    local dst="${SER2NET_CONFIG:-/etc/ser2net.yaml}" src="$EDGE_SCRIPT_DIR/bmc/ser2net.yaml" tmp
    if [[ -z "$BMC_SERIAL_DEVICE" ]]; then
        warn "BMC_SER2NET=true needs BMC_SERIAL_DEVICE (ls -l /dev/serial/by-id/): ser2net is installed but not configured"
        return 0
    fi
    tmp=$(mktemp)
    {
        echo "# Written by deploy-edge-server.sh (BMC_SER2NET); edit bmc/ser2net.yaml or the settings, not this copy"
        sed -e "s|/dev/serial/by-id/usb-REPLACE_WITH_YOUR_ADAPTER-if00-port0|$BMC_SERIAL_DEVICE|" \
            -e "s|tcp,127.0.0.1,2000|tcp,$BMC_SERIAL_LISTEN,2000|" "$src"
    } > "$tmp"
    if ! cmp -s "$tmp" "$dst" 2> /dev/null; then
        if [[ -f "$dst" ]] && ! grep -q 'deploy-edge-server.sh (BMC_SER2NET)' "$dst" && [[ ! -f "$dst.orig" ]]; then
            cp -p "$dst" "$dst.orig"
            info "Kept the old $dst as $dst.orig"
        fi
        install -m 644 "$tmp" "$dst"
        systemctl enable ser2net > /dev/null 2>&1 || true
        systemctl restart ser2net || warn "ser2net did not start: check $dst and 'journalctl -u ser2net'"
        info "Serial-over-LAN: $BMC_SERIAL_DEVICE on $BMC_SERIAL_LISTEN:2000"
    fi
    rm -f "$tmp"
}

# SSH and the API from the local network and Tailscale, nothing else.
bmc_firewall() {
    resolve_local_subnet
    info "Configuring UFW firewall..."
    ufw --force reset > /dev/null
    ufw default deny incoming
    ufw default allow outgoing
    ufw allow ssh comment 'SSH'
    if [[ "$BMC_HTTP_ENABLED" == "true" ]]; then
        ufw allow from "$LOCAL_SUBNET" to any port "$BMC_HTTP_PORT" proto tcp comment 'diy-bmc API'
    fi
    ufw allow in on tailscale0 comment 'Tailscale'
    ufw --force enable
    success "Firewall configured"
}

# True when the service runs and (if the API is on) answers with its token.
bmc_verify() {
    local deadline=$((SECONDS + BMC_VERIFY_TIMEOUT)) token
    token=$(cat "$BMC_ETC_DIR/api-token" 2> /dev/null || true)
    while ((SECONDS < deadline)); do
        if systemctl is-active --quiet diy-bmc; then
            [[ "$BMC_HTTP_ENABLED" == "true" ]] || return 0
            if printf 'header = "Authorization: Bearer %s"\n' "$token" \
                | curl -fsS -m 3 -K - -o /dev/null "http://127.0.0.1:$BMC_HTTP_PORT/api/status" 2> /dev/null; then
                return 0
            fi
        fi
        sleep "${BMC_VERIFY_POLL:-2}"
    done
    journalctl -u diy-bmc -n 20 --no-pager 2> /dev/null | while IFS= read -r line; do warn "diy-bmc: $line"; done
    return 1
}

bmc_start_service() {
    systemctl daemon-reload
    if [[ ! -f "$BMC_ETC_DIR/config.yaml" ]]; then
        warn "No $BMC_ETC_DIR/config.yaml yet: the service is installed but not started."
        warn "Copy bmc/config.example.yaml, edit it, then: sudo ./deploy-edge-server.sh --bmc --bmc-config FILE"
        return 0
    fi
    python3 "$(bmc_daemon_script)" --config "$BMC_ETC_DIR/config.yaml" --check-config \
        || fatal "The installed $BMC_ETC_DIR/config.yaml (or a secret file next to it) is not valid: the service was not touched"
    bmc_read_settings "$BMC_ETC_DIR/config.yaml"
    systemctl enable diy-bmc > /dev/null 2>&1
    if [[ "$BMC_CHANGED" == "true" ]] || ! systemctl is-active --quiet diy-bmc; then
        systemctl restart diy-bmc
    fi
    bmc_verify || fatal "diy-bmc did not come up: 'journalctl -u diy-bmc -n 50' shows why"
    success "diy-bmc is running"
}

install_bmc() {
    bmc_install_packages
    bmc_create_user
    mkdir -p "$BMC_OPT_DIR" "$BMC_ETC_DIR" "$APP_DIR"
    chmod 750 "$BMC_ETC_DIR"
    bmc_protect "$BMC_ETC_DIR" 750
    bmc_install "$(bmc_daemon_script)" "$BMC_OPT_DIR/bmc_daemon.py" 755
    mkdir -p "$SYSTEMD_DIR"
    bmc_install "$EDGE_SCRIPT_DIR/bmc/diy-bmc.service" "$SYSTEMD_DIR/diy-bmc.service" 644
    bmc_install "$EDGE_SCRIPT_DIR/bmc/config.example.yaml" "$BMC_ETC_DIR/config.example.yaml" 644
    bmc_install_config
    bmc_install_secrets
    bmc_hw_watchdog
    bmc_ser2net
}

bmc_summary() {
    local ip_addr
    ip_addr=$(hostname -I 2> /dev/null | awk '{print $1}')
    echo
    echo "=============================================================================="
    echo "BMC appliance deployed"
    echo "=============================================================================="
    echo
    if [[ -f "$BMC_ETC_DIR/config.yaml" ]]; then
        echo "  Config:      $BMC_ETC_DIR/config.yaml   (service: diy-bmc, logs: journalctl -u diy-bmc -f)"
        [[ "$BMC_HTTP_ENABLED" != "true" ]] || echo "  Status page: http://${ip_addr:-<this-pi>}:${BMC_HTTP_PORT}/   (REST API: /api/status, token in $BMC_ETC_DIR/api-token)"
        if [[ "$BMC_DRY_RUN" == "true" ]]; then
            echo "  DRY RUN:     nothing is driven yet. Work through bmc/README.md (checklist A to C), then set"
            echo "               dry_run: false in your config and deploy again."
        fi
    else
        echo "  No config yet: write one from bmc/config.example.yaml and deploy again with"
        echo "               sudo ./deploy-edge-server.sh --bmc --bmc-config FILE"
    fi
    if [[ -n "$BMC_TOKEN_GENERATED" ]]; then
        echo
        echo "  API token (shown once; also in $BMC_ETC_DIR/api-token): $BMC_TOKEN_GENERATED"
        echo "               This one can power-cycle hosts and hold the node."
    fi
    if [[ -n "$BMC_READ_TOKEN_GENERATED" ]]; then
        echo
        echo "  Read-only token (shown once; also in $BMC_ETC_DIR/read-token): $BMC_READ_TOKEN_GENERATED"
        echo "               Status and the audit log only (GET /api/audit)."
    fi
    echo
    echo "  Audit log:   /var/lib/diy-bmc/audit.jsonl (every power action, who asked, how it ended)"
    echo "  Hold:        curl -H 'Authorization: Bearer <token>' -d '{\"hold\":true}' http://${ip_addr:-<this-pi>}:${BMC_HTTP_PORT}/api/hold"
    if [[ "$HEARTBEAT" != "true" ]]; then
        echo
        echo "  WARNING:     Nothing watches this BMC. If it dies, nobody is told. Set HEARTBEAT=true and"
        echo "               HEARTBEAT_URL_FILE=<file> (see lib/heartbeat.sh) and deploy again."
    fi
    if [[ "$BMC_REBOOT_NEEDED" == "true" ]]; then
        echo
        echo "  Reboot once (sudo reboot): the hardware watchdog was enabled in the boot config."
    fi
    echo
}

run_deploy_bmc() {
    info "BMC appliance deployment (DEPLOY_PROFILE=bmc): no Frigate, Docker or Telegram bot on this machine"
    bmc_preflight
    timedatectl set-timezone "$TIMEZONE" 2> /dev/null || true
    install_bmc
    install_tailscale
    bmc_firewall
    bmc_start_service
    install_heartbeat
    save_settings
    bmc_summary
}
