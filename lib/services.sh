# shellcheck shell=bash
# systemd units on the host: the stack itself, its health check and the helpers
# (firewall for Docker ports, image cleanup, SMART, snapshots); starting the stack;
# and the summary at the end of a deploy.

# The Docker rule: only the local network and Tailscale reach Docker's published ports.
# Not on OpenMediaVault: the rule covers every container on the host, not just this stack's.
install_docker_firewall_helper() {
    local dir="$SYSTEMD_DIR"
    cat > "$APP_DIR/docker-firewall.sh" << 'SCRIPT'
#!/usr/bin/env bash
# Only the local network and Tailscale may reach the ports Docker publishes
# (Frigate's web UI and RTSP restream have no login on these ports).
set -euo pipefail
LOCAL_SUBNET="__LOCAL_SUBNET__"
ALLOW=(__ALLOW__) # FIREWALL_ALLOW as ADDRESS,PORT,PROTOCOL; the port is the published one, not the container's
# PORT,PROTOCOL of those that belong to their listed addresses only: all but this stack's own, where the list adds
# to the local network as it does in UFW. They may be published before or after this runs.
ONLY=(__ONLY__)
CHAIN=EDGE-DOCKER-INPUT

iptables -w -N DOCKER-USER 2> /dev/null || true # Docker creates it; harmless if it exists
iptables -w -N "$CHAIN" 2> /dev/null || true
iptables -w -F "$CHAIN"
iptables -w -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
for entry in ${ALLOW[@]+"${ALLOW[@]}"}; do
    IFS=, read -r address port proto <<< "$entry"
    iptables -w -A "$CHAIN" -s "$address" -p "$proto" -m conntrack --ctorigdstport "$port" -j RETURN
done
iptables -w -A "$CHAIN" -s "$LOCAL_SUBNET" -j RETURN
iptables -w -A "$CHAIN" -i tailscale0 -j RETURN
iptables -w -A "$CHAIN" -i docker0 -j RETURN   # containers talking out and to each other
iptables -w -A "$CHAIN" -i br+ -j RETURN
iptables -w -A "$CHAIN" -j DROP
iptables -w -C DOCKER-USER -j "$CHAIN" 2> /dev/null || iptables -w -I DOCKER-USER 1 -j "$CHAIN"

# The ports in ONLY, closed for everybody else. In the mangle table, which comes before the filter table: there
# Tailscale accepts whatever comes over its interface, and whether before DOCKER-USER depends on who started last.
# The list has IPv4 addresses only, so over IPv6 these ports are closed. Docker hands IPv6 connections on (FORWARD)
# or takes them itself (docker-proxy, INPUT).
closed_ports() { # TOOL HOOK...
    local tool=$1 entry address port proto from
    shift
    "$tool" -w -t mangle -N "$CHAIN" 2> /dev/null || true
    "$tool" -w -t mangle -F "$CHAIN"
    if ((${#ONLY[@]} > 0)); then
        "$tool" -w -t mangle -A "$CHAIN" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
        for from in lo docker0 br-+; do # this machine and its containers
            "$tool" -w -t mangle -A "$CHAIN" -i "$from" -j RETURN
        done
    fi
    for entry in ${ALLOW[@]+"${ALLOW[@]}"}; do
        IFS=, read -r address port proto <<< "$entry"
        [[ "$tool" == iptables && " ${ONLY[*]} " == *" $port,$proto "* ]] || continue
        "$tool" -w -t mangle -A "$CHAIN" -s "$address" -p "$proto" -m conntrack --ctorigdstport "$port" -j RETURN
    done
    for entry in ${ONLY[@]+"${ONLY[@]}"}; do
        IFS=, read -r port proto <<< "$entry"
        # DNAT: published here, not a connection to another machine that this one only forwards
        "$tool" -w -t mangle -A "$CHAIN" -p "$proto" -m conntrack --ctstate DNAT --ctorigdstport "$port" -j DROP
        [[ "$tool" == iptables ]] \
            || "$tool" -w -t mangle -A "$CHAIN" -p "$proto" -m addrtype --dst-type LOCAL -m conntrack --ctorigdstport "$port" -j DROP
    done
    for from in "$@"; do
        "$tool" -w -t mangle -C "$from" -j "$CHAIN" 2> /dev/null || "$tool" -w -t mangle -I "$from" 1 -j "$CHAIN"
    done
}
closed_ports iptables FORWARD
if ip6tables -w -t mangle -S > /dev/null 2>&1; then # else no IPv6 on this machine
    closed_ports ip6tables FORWARD INPUT
fi
SCRIPT
    local entry allow="" only="" own=" 8971 1883 8123 $GLANCES_PORT $PROCESSOR_PORT $CONTROL_PORT "
    local -a entries
    IFS=' ' read -ra entries <<< "${FIREWALL_ALLOW//$'\n'/ }"
    for entry in ${entries[@]+"${entries[@]}"}; do
        parse_firewall_entry "$entry" || continue # configure_firewall has warned
        allow+="${allow:+ }$FW_ADDRESS,$FW_PORT,$FW_PROTO"
        [[ "$own" == *" $FW_PORT "* || " $only " == *" $FW_PORT,$FW_PROTO "* ]] || only+="${only:+ }$FW_PORT,$FW_PROTO"
    done
    sed -i -e "s|__LOCAL_SUBNET__|${LOCAL_SUBNET}|" -e "s|__ALLOW__|${allow}|" -e "s|__ONLY__|${only}|" "$APP_DIR/docker-firewall.sh"
    chmod 700 "$APP_DIR/docker-firewall.sh"

    cat > "$dir/edge-docker-firewall.service" << UNIT
[Unit]
Description=Restrict Docker published ports to the local network and Tailscale
# Before Docker starts the containers, so that no port is open for a moment at boot. Docker keeps the rules it finds.
Before=docker.service
After=ufw.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$APP_DIR/docker-firewall.sh

[Install]
WantedBy=multi-user.target docker.service
UNIT
}

# Host-side helpers, each a small script plus a systemd unit:
#  - edge-docker-firewall: Docker publishes ports around UFW, so the "allow from
#    the local network" rules do not apply to them. This puts the same rule in
#    Docker's own DOCKER-USER chain.
#  - edge-docker-clean (weekly): remove images nothing uses, so updates do not
#    slowly fill the disk.
#  - edge-smart (every 6 h): disk health for the Telegram bot (it cannot read
#    SMART from inside its locked-down container).
#  - edge-snapshot (every 10 min): firewall rules, open ports, SSH settings and
#    service state for /diag, for the same reason.
install_host_helpers() {
    local dir="$SYSTEMD_DIR" script_dir containers
    script_dir="$EDGE_SCRIPT_DIR"
    containers=$(stack_containers)
    mkdir -p "$dir" "$APP_DIR"
    local firewall=true
    platform_is_omv && firewall=false
    if [[ "$firewall" == "true" ]]; then
        resolve_local_subnet
        info "Installing the Docker firewall, image cleanup and disk health timers..."
        install_docker_firewall_helper
    else
        info "Installing the image cleanup and disk health timers (no Docker firewall rule on OpenMediaVault)..."
    fi

    cat > "$APP_DIR/docker-clean.sh" << 'SCRIPT'
#!/usr/bin/env bash
# Remove images nothing uses (old Frigate versions after an upgrade).
# Only while the whole stack is running, so a stopped container never loses its image.
set -euo pipefail
for c in __CONTAINERS__; do
    if [[ "$(docker inspect -f '{{.State.Running}}' "$c" 2> /dev/null)" != "true" ]]; then
        echo "$c is not running - skipping cleanup"
        exit 0
    fi
done
docker image prune -af --filter "until=336h"
docker builder prune -f --filter "until=168h"
SCRIPT
    sed -i "s|__CONTAINERS__|${containers}|" "$APP_DIR/docker-clean.sh"
    chmod 700 "$APP_DIR/docker-clean.sh"

    cat > "$dir/edge-docker-clean.service" << UNIT
[Unit]
Description=Remove unused Docker images
After=docker.service

[Service]
Type=oneshot
Nice=19
ExecStart=$APP_DIR/docker-clean.sh
UNIT
    cat > "$dir/edge-docker-clean.timer" << 'UNIT'
[Unit]
Description=Remove unused Docker images weekly

[Timer]
OnCalendar=Sun *-*-* 04:30:00
RandomizedDelaySec=30min
Persistent=true

[Install]
WantedBy=timers.target
UNIT

    local smart=false
    if [[ "$INSTALL_TELEGRAM_BOT" == "true" && -f "$script_dir/telegram-bot/smart-report.py" ]]; then
        smart=true
        install -m 755 "$script_dir/telegram-bot/smart-report.py" "$APP_DIR/smart-report.py"
        mkdir -p "$APP_DIR/bot-status"
        chmod 755 "$APP_DIR/bot-status"
        cat > "$dir/edge-smart.service" << UNIT
[Unit]
Description=Write disk health for the Telegram bot
After=local-fs.target

[Service]
Type=oneshot
Nice=19
ExecStart=$APP_DIR/smart-report.py $APP_DIR/bot-status/disks.json
UNIT
        cat > "$dir/edge-smart.timer" << 'UNIT'
[Unit]
Description=Write disk health every 6 hours

[Timer]
OnBootSec=3min
OnUnitActiveSec=6h
AccuracySec=5min

[Install]
WantedBy=timers.target
UNIT
    else
        if [[ -f "$dir/edge-smart.timer" ]]; then
            systemctl disable --now edge-smart.timer &> /dev/null || true
        fi
        rm -f "$dir/edge-smart.service" "$dir/edge-smart.timer" "$APP_DIR/smart-report.py"
    fi

    local snapshot=false
    if [[ "$INSTALL_TELEGRAM_BOT" == "true" && -f "$script_dir/telegram-bot/host-snapshot.sh" ]]; then
        snapshot=true
        install -m 755 "$script_dir/telegram-bot/host-snapshot.sh" "$APP_DIR/host-snapshot.sh"
        mkdir -p "$APP_DIR/bot-status"
        chmod 755 "$APP_DIR/bot-status"
        cat > "$dir/edge-snapshot.service" << UNIT
[Unit]
Description=Write a network and firewall snapshot for the Telegram bot

[Service]
Type=oneshot
Nice=19
ExecStart=$APP_DIR/host-snapshot.sh $APP_DIR/bot-status/host-snapshot.txt
UNIT
        cat > "$dir/edge-snapshot.timer" << 'UNIT'
[Unit]
Description=Write the network and firewall snapshot every 10 minutes

[Timer]
OnBootSec=4min
OnUnitActiveSec=10min
AccuracySec=1min

[Install]
WantedBy=timers.target
UNIT
    else
        if [[ -f "$dir/edge-snapshot.timer" ]]; then
            systemctl disable --now edge-snapshot.timer &> /dev/null || true
        fi
        rm -f "$dir/edge-snapshot.service" "$dir/edge-snapshot.timer" "$APP_DIR/host-snapshot.sh"
    fi

    chmod 644 "$dir"/edge-docker-*.service "$dir"/edge-docker-clean.timer
    systemctl daemon-reload
    # restart, not just "enable --now": the unit stays active after it has run once, so
    # without this a changed LOCAL_SUBNET would not reach Docker's chain until a reboot
    if [[ "$firewall" == "true" ]]; then
        systemctl enable edge-docker-firewall.service
        systemctl restart edge-docker-firewall.service
    fi
    systemctl enable --now edge-docker-clean.timer
    if [[ "$smart" == "true" ]]; then
        chmod 644 "$dir/edge-smart.service" "$dir/edge-smart.timer"
        systemctl enable --now edge-smart.timer
        systemctl start --no-block edge-smart.service || true # first report now, not in 3 minutes
    fi
    if [[ "$snapshot" == "true" ]]; then
        chmod 644 "$dir/edge-snapshot.service" "$dir/edge-snapshot.timer"
        systemctl enable --now edge-snapshot.timer
        systemctl start --no-block edge-snapshot.service || true
    fi
}

# Names of the containers this deployment runs
stack_containers() {
    local containers=""
    [[ "$INSTALL_FRIGATE" != "false" ]] && containers="frigate"
    [[ "$INSTALL_MQTT" == "true" ]] && containers="$containers mosquitto"
    [[ "$INSTALL_HOMEASSISTANT" == "true" ]] && containers="$containers homeassistant"
    [[ "$INSTALL_TELEGRAM_BOT" == "true" ]] && containers="$containers telegram-bot"
    [[ "${PROCESSOR_ACTIVE:-false}" == "true" ]] && containers="$containers processor"
    [[ "${GLANCES_ACTIVE:-false}" == "true" ]] && containers="$containers glances"
    echo "${containers# }"
}

create_systemd_service() {
    info "Creating systemd service for auto-start..."
    local firewall_unit=" edge-docker-firewall.service"
    platform_is_omv && firewall_unit=""

    cat > /etc/systemd/system/edge-server.service << EOF
[Unit]
Description=Edge Server Docker Compose Stack
Documentation=https://docs.frigate.video
After=network-online.target docker.service${firewall_unit}
Wants=network-online.target${firewall_unit}
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=${APP_DIR}
# No "compose pull" here: after a reboot the stack must start without internet.
# Images are pulled when you run the deploy script.
ExecStart=/usr/bin/docker compose up -d --remove-orphans
ExecStop=/usr/bin/docker compose down
ExecReload=/usr/bin/docker compose up -d --remove-orphans
TimeoutStartSec=300
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF

    # Create timer for periodic health checks
    cat > /etc/systemd/system/edge-server-health.service << EOF
[Unit]
Description=Edge Server Health Check
After=edge-server.service

[Service]
Type=oneshot
ExecStart=${APP_DIR}/health-check.sh
EOF

    cat > /etc/systemd/system/edge-server-health.timer << 'EOF'
[Unit]
Description=Run Edge Server Health Check every 5 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=5min
AccuracySec=1min

[Install]
WantedBy=timers.target
EOF

    # Create health check script
    cat > "$APP_DIR/health-check.sh" << 'EOF'
#!/usr/bin/env bash
# Edge Server Health Check

set -euo pipefail

COMPOSE_DIR="__APP_DIR__"
STORAGE_MOUNT="__STORAGE_MOUNT__"
CONTAINERS=(__CONTAINERS__)
LOG_FILE="${EDGE_HEALTH_LOG:-/var/log/edge-server-health.log}"
# A stack that needs more than this many restarts in an hour is not being repaired by one more
RESTART_LIMIT=3
RESTART_LOG="${EDGE_HEALTH_STATE:-$COMPOSE_DIR/health-restarts}"

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG_FILE"
}

# Epoch seconds of the stack restarts in the last hour, one per line
recent_restarts() {
    local cutoff t
    cutoff=$(( $(date +%s) - 3600 ))
    [[ -f "$RESTART_LOG" ]] || return 0
    while read -r t; do
        if [[ "$t" =~ ^[0-9]+$ ]] && (( t > cutoff )); then
            echo "$t"
        fi
    done < "$RESTART_LOG"
    return 0
}

# chrony's network hook marks every time server offline when the cable comes back before DHCP has answered, and a
# port with a fixed second address gets no second event: the clock would then stay alone until the next restart.
if command -v chronyc > /dev/null && [[ -n "$(ip route show default 2>/dev/null)" ]]; then
    activity=$(chronyc -n activity 2>/dev/null || true)
    if grep -q '^0 sources online' <<< "$activity" && grep -qE '^[1-9][0-9]* sources? offline' <<< "$activity"; then
        if chronyc online > /dev/null 2>&1; then
            log "The clock had no time server although the network is up - switched them on again"
        else
            log "The clock has no time server and chronyc could not switch them on"
        fi
    fi
fi

# A recordings disk with "nofail" that does not come up: the server starts without it and Frigate records onto the
# system disk. The bot reads this file (watch_storage).
missing="${EDGE_HEALTH_STATUS:-$COMPOSE_DIR/bot-status}/storage-missing"
if findmnt --fstab -n "$STORAGE_MOUNT" > /dev/null 2>&1 && ! mountpoint -q "$STORAGE_MOUNT"; then
    log "WARNING: $STORAGE_MOUNT is not mounted, recordings go to the system disk"
    [[ ! -d "${missing%/*}" ]] || echo "$STORAGE_MOUNT" > "$missing"
else
    rm -f "$missing"
fi

cd "$COMPOSE_DIR"

# Check each container that is part of this deployment
for container in "${CONTAINERS[@]}"; do
    status=$(docker inspect -f '{{.State.Status}}' "$container" 2>/dev/null || echo "missing")
    if [[ "$status" == "restarting" ]]; then
        log "Container $container is in a restart loop"
    elif [[ "$status" != "running" ]]; then
        recent=$(recent_restarts)
        count=$(printf '%s' "$recent" | grep -c . || true)
        if (( count >= RESTART_LIMIT )); then
            log "Container $container is $status - NOT restarting the stack: $count restarts in the last hour (limit $RESTART_LIMIT), it needs a look"
            exit 0
        fi
        { [[ -z "$recent" ]] || printf '%s\n' "$recent"; date +%s; } > "$RESTART_LOG.new"
        mv "$RESTART_LOG.new" "$RESTART_LOG"
        log "Container $container is $status - restarting stack"
        docker compose up -d --remove-orphans
        exit 0
    fi
done

# Check disk space on storage
if [[ -d "$STORAGE_MOUNT" ]]; then
    used_percent=$(df "$STORAGE_MOUNT" 2>/dev/null | awk 'NR==2 {print $5}' | tr -d '%')
    if [[ -n "$used_percent" ]] && [[ "$used_percent" -gt 90 ]]; then
        log "WARNING: Storage at ${used_percent}% capacity"
    fi
fi

log "Health check passed - all containers running"
EOF

    local containers
    containers=$(stack_containers)
    sed -i -e "s|__APP_DIR__|${APP_DIR}|" -e "s|__STORAGE_MOUNT__|${STORAGE_MOUNT}|" \
        -e "s|__CONTAINERS__|${containers}|" "$APP_DIR/health-check.sh"
    chmod +x "$APP_DIR/health-check.sh"

    # Reload and enable services
    systemctl daemon-reload
    systemctl enable edge-server.service
    systemctl enable edge-server-health.timer

    success "Systemd services created and enabled"
}

start_services() {
    info "Starting application stack..."

    cd "$APP_DIR" || fatal "Cannot enter $APP_DIR"

    # Pull images (the Telegram bot image is built locally, there is nothing to pull)
    local -a pullable
    mapfile -t pullable < <(docker compose config --services | grep -vx telegram-bot || true)
    local -a policy=()
    [[ "$PULL_IMAGES" != "missing" ]] || policy=(--policy missing)
    # without a name it would pull everything, the bot's local image too
    if ((${#pullable[@]} > 0)) && ! docker compose pull "${policy[@]}" "${pullable[@]}"; then
        # The containers still run as before; the file must say the same, or the next boot looks for
        # the image that could not be pulled
        [[ ! -f docker-compose.yml.previous ]] || mv docker-compose.yml.previous docker-compose.yml
        fatal "Could not pull the images (see above): no container was changed"
    fi
    rm -f docker-compose.yml.previous

    # Start stack. --remove-orphans stops and removes services that were
    # turned off (e.g. Home Assistant/Mosquitto); their data stays on disk.
    migrate_handmade_glances
    docker compose up -d --remove-orphans
    glances_wait_healthy

    # Frigate only reads its config at start-up. Only when this run changed the file: a restart is a gap
    # in the recordings
    if [[ "$INSTALL_FRIGATE" != "false" && -n "${FRIGATE_CONFIG_HASH_BEFORE:-}" && -f "$APP_DIR/frigate/config.yml" ]]; then
        local hash_now
        hash_now=$(sha256sum "$APP_DIR/frigate/config.yml" | cut -d' ' -f1)
        if [[ "$hash_now" != "$FRIGATE_CONFIG_HASH_BEFORE" ]]; then
            info "Frigate config changed - restarting Frigate"
            docker compose restart frigate
        fi
    fi

    # The bot code is mounted and its token comes from .telegram: recreate it
    # when either changed
    if [[ "$INSTALL_TELEGRAM_BOT" == "true" && "$TELEGRAM_CHANGED" == "true" ]]; then
        info "Telegram bot files changed - recreating the bot"
        docker compose up -d --force-recreate --no-deps telegram-bot
    fi

    processor_bot_key

    # Wait for containers to start
    sleep 10

    # Show status
    docker compose ps

    # Start health check timer
    systemctl start edge-server-health.timer

    success "Services started"
}

show_summary() {
    local ip_addr
    ip_addr=$(hostname -I | awk '{print $1}')

    echo
    echo "=============================================================================="
    echo "Edge Server Deployment Complete"
    echo "=============================================================================="
    echo
    if [[ -n "${DISCOVERY_WARNING:-}" ]]; then
        echo "WARNING: ${DISCOVERY_WARNING}"
        echo
    fi
    echo "Access URLs (replace with Tailscale IP for remote access):"
    if [[ "$INSTALL_FRIGATE" != "false" ]]; then
        echo "  - Frigate NVR:    https://${ip_addr}:8971 (login; the browser warns about its own certificate)"
        echo "    no password yet? README: Frigate login"
    fi
    [[ "$INSTALL_HOMEASSISTANT" == "true" ]] && echo "  - Home Assistant: http://${ip_addr}:8123"
    [[ "$INSTALL_TELEGRAM_BOT" == "true" ]] && echo "  - Telegram bot:   send /status or /diag to your bot"
    if [[ "${GLANCES_ACTIVE:-false}" == "true" ]]; then
        echo "  - Glances API:    http://${ip_addr}:${GLANCES_PORT} (readings for Home Assistant; no login, local network and Tailscale only)"
        echo "    HA: Settings > Devices & services > Add > Glances, host ${ip_addr}, port ${GLANCES_PORT}, no SSL"
        platform_is_omv && echo "    (OpenMediaVault: the deploy adds no firewall rule; restrict port ${GLANCES_PORT} in OMV if needed)"
    fi
    if [[ "$CONTROL_ACTIVE" == "true" ]]; then
        echo
        echo "Fleet: this node (${FLEET_NODE}) signs its messages with a key made on this machine."
        echo "  public key: ${NODE_PUBLIC_KEY}"
        echo "  Put it under nodes.${FLEET_NODE}.public_key in fleet.yaml, copy the file to every"
        echo "  node and deploy again (or /redeploy) so the others accept this node's messages."
        echo "  /fleet in Telegram shows who has been heard from."
    fi
    if [[ "${PROCESSOR_ACTIVE:-false}" == "true" ]]; then
        echo
        echo "Job processor: http://${PROCESSOR_PUBLISH%% *}:${PROCESSOR_PORT} (web UI login ${PROCESSOR_ADMIN_EMAIL}; password in ${APP_DIR}/.processor)"
        echo "  Add a GPU worker (README: Job processor). The worker logs its public key; register it here:"
        echo "    cd ${APP_DIR} && docker compose exec processor ./server -register-worker-key gpu-1=<key> -capabilities llm.chat"
        echo "  API key for another client:"
        echo "    docker compose exec processor ./server -create-api-key ${PROCESSOR_ADMIN_EMAIL} -api-key-name <name>"
    fi
    if [[ "$INSTALL_MQTT" == "true" ]]; then
        echo "  - MQTT Broker:    mqtt://${ip_addr}:1883"
        echo "    user ${MQTT_USER}; to see the password: sudo grep MQTT_PASS= ${SETTINGS_FILE}"
    fi
    echo
    echo "Configuration Files:"
    echo "  - Docker Compose:  ${APP_DIR}/docker-compose.yml"
    [[ "$INSTALL_FRIGATE" != "false" ]] && echo "  - Frigate Config:  ${APP_DIR}/frigate/config.yml"
    [[ "$INSTALL_HOMEASSISTANT" == "true" ]] && echo "  - HA Config:       ${APP_DIR}/ha-config/configuration.yaml"
    [[ "$INSTALL_MQTT" == "true" ]] && echo "  - Mosquitto:       ${APP_DIR}/mosquitto/config/mosquitto.conf"
    echo
    if [[ "$INSTALL_FRIGATE" != "false" ]]; then
        echo "Storage:"
        echo "  - Video Storage:   ${STORAGE_MOUNT}/frigate"
        echo
    fi
    echo "Management Commands:"
    echo "  - View logs:       cd ${APP_DIR} && docker compose logs -f"
    echo "  - Restart stack:   sudo systemctl restart edge-server"
    echo "  - Stack status:    cd ${APP_DIR} && docker compose ps"
    echo "  - Update images:   cd ${APP_DIR} && docker compose pull && docker compose up -d"
    if systemctl is-enabled victron-shunt &>/dev/null; then
        echo ""
        echo "Victron Smart Shunt:"
        echo "  - View logs:       journalctl -u victron-shunt -f"
        echo "  - MQTT topics:     victron/smartshunt/voltage, current, soc, power"
        echo "  - Config:          /etc/victron-shunt/config.yaml"
    fi
    if platform_is_omv; then
        echo
        echo "OpenMediaVault: left to OMV, not changed by this deploy:"
        echo "  - firewall (no UFW, no Docker rule): the ports above are open to every network; restrict them in OMV if needed"
        echo "  - network, system time zone, drive mounts, automatic updates"
    fi
    echo
    echo "Next Steps:"
    if [[ "$INSTALL_FRIGATE" != "false" && "$(frigate_active_cameras "$APP_DIR/frigate/config.yml")" == "0" ]]; then
        echo "  - Add your cameras: https://${ip_addr}:8971, Settings > Camera management > Add New Camera"
    fi
    if [[ "$INSTALL_HOMEASSISTANT" == "true" ]]; then
        echo "  - Complete Home Assistant onboarding at http://${ip_addr}:8123"
    fi
    if [[ -z "$TAILSCALE_AUTH_KEY" ]]; then
        echo "  - Authenticate Tailscale: sudo tailscale up"
    else
        echo "  - Verify Tailscale: tailscale status"
    fi
    echo
    echo "Log file: ${LOG_FILE}"
    echo "=============================================================================="
}
