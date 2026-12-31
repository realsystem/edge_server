# shellcheck shell=bash
# The local network the server sits on, and the UFW firewall built from it.

# Print "NETWORK INTERFACE KIND" for the local network the server sits on: the connected
# network of the ethernet interface (en*, eth*; the one with the default route if there
# are several), else of the default-route interface (KIND "fallback"). Docker bridges,
# Tailscale and the like are never used. Fails when nothing is found.
detect_local_subnet() {
    local IFS=$' \t\n'
    local net dev defdev="" wired_dev="" wired_net="" via_dev="" via_net=""
    # awk reads to the end: leaving early would kill ip with SIGPIPE, and pipefail the deploy
    defdev=$(ip -4 -o route show default 2> /dev/null \
        | awk '!d {for (i = 1; i < NF; i++) if ($i == "dev") {d = $(i + 1); break}} END {print d}')
    while read -r net _ dev _; do
        [[ "$net" =~ ^[0-9]+(\.[0-9]+){3}/[0-9]+$ && -n "$dev" ]] || continue
        if [[ "$dev" =~ ^(en|eth) ]]; then
            if [[ -z "$wired_dev" || "$dev" == "$defdev" && "$wired_dev" != "$defdev" ]]; then
                wired_dev=$dev
                wired_net=$net
            fi
        elif [[ -n "$defdev" && "$dev" == "$defdev" && ! "$dev" =~ ^(docker|br-|veth|virbr|tailscale|lo) ]]; then
            via_dev=$dev
            via_net=$net
        fi
    done < <(ip -4 -o route show scope link proto kernel 2> /dev/null)
    if [[ -n "$wired_net" ]]; then
        echo "$wired_net $wired_dev wired"
    elif [[ -n "$via_net" ]]; then
        echo "$via_net $via_dev fallback"
    else
        return 1
    fi
}

# Make LOCAL_SUBNET a valid IPv4 network (CIDR): keep the one that was set, or detect it.
resolve_local_subnet() {
    local IFS=$' \t\n'
    local found net dev kind
    if [[ -z "$LOCAL_SUBNET" ]]; then
        if ! found=$(detect_local_subnet); then
            fatal "Cannot tell the local network from the ethernet interface (is the cable plugged in?). Set it by hand: sudo LOCAL_SUBNET=10.0.0.0/24 ./deploy-edge-server.sh"
        fi
        read -r net dev kind <<< "$found"
        LOCAL_SUBNET=$net
        if [[ "$kind" == "wired" ]]; then
            info "Local network $LOCAL_SUBNET (detected on $dev)"
        else
            warn "No ethernet interface found: using $LOCAL_SUBNET of $dev, which has the default route"
        fi
    else
        info "Local network $LOCAL_SUBNET (set by LOCAL_SUBNET)"
    fi
    [[ "$LOCAL_SUBNET" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/([0-9]|[12][0-9]|3[0-2])$ ]] \
        || fatal "LOCAL_SUBNET '$LOCAL_SUBNET' is not an IPv4 network like 10.0.0.0/24"
}

# Network boot: a client asks for DHCP (port 67) before it has an address, so these rules name the
# interface of the local network, not its addresses.
pxe_interface() {
    # Reads to the end, see detect_local_subnet
    ip -4 -o route show scope link proto kernel 2> /dev/null \
        | awk -v net="$LOCAL_SUBNET" '!d && $1 == net {for (i = 1; i < NF; i++) if ($i == "dev") {d = $(i + 1); break}} END {print d}'
}

configure_pxe_firewall() {
    local port dev=$1
    if [[ -z "$dev" ]]; then
        warn "PXE_FIREWALL: no interface has the network $LOCAL_SUBNET - network boot ports stay closed"
        return 0
    fi
    if [[ ! "$PXE_HTTP_PORT" =~ ^[1-9][0-9]{0,4}$ ]] || ((PXE_HTTP_PORT > 65535)); then
        warn "PXE_HTTP_PORT '$PXE_HTTP_PORT' is not a port: using 8069"
        PXE_HTTP_PORT=8069
    fi
    for port in 67 69 4011; do
        ufw allow in on "$dev" to any port "$port" proto udp comment 'Network boot'
    done
    ufw allow in on "$dev" to any port "$PXE_HTTP_PORT" proto tcp comment 'Network boot'
}

# One FIREWALL_ALLOW entry, ADDRESS:PORT[/tcp|/udp], into FW_ADDRESS, FW_PORT and FW_PROTO
parse_firewall_entry() {
    local octet='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
    local re="^(($octet\\.){3}$octet(/(3[0-2]|[12]?[0-9]))?):([1-9][0-9]{0,4})(/(tcp|udp))?\$"
    [[ "$1" =~ $re ]] && ((BASH_REMATCH[7] <= 65535)) || return 1
    FW_ADDRESS="${BASH_REMATCH[1]}"
    FW_PORT="${BASH_REMATCH[7]}"
    FW_PROTO="${BASH_REMATCH[9]:-tcp}"
}

# FIREWALL_ALLOW. Runs between the reset and the enable of UFW, so a bad entry only warns.
# (Ports that Docker publishes bypass UFW: install_docker_firewall_helper opens and closes those.)
configure_extra_firewall() {
    local entry
    local -a entries
    # The deploy script's own IFS has no space
    IFS=' ' read -ra entries <<< "${FIREWALL_ALLOW//$'\n'/ }"
    for entry in "${entries[@]}"; do
        if ! parse_firewall_entry "$entry"; then
            warn "FIREWALL_ALLOW: '$entry' is not ADDRESS:PORT[/tcp|/udp] - skipped"
            continue
        fi
        ufw allow from "$FW_ADDRESS" to any port "$FW_PORT" proto "$FW_PROTO" comment 'FIREWALL_ALLOW' \
            || warn "FIREWALL_ALLOW: ufw refused '$entry'"
    done
}

configure_firewall() {
    if platform_is_omv; then
        warn "OpenMediaVault: UFW is not set up (it can conflict with OMV's firewall settings)"
        [[ -z "${FIREWALL_ALLOW//[[:space:]]/}" ]] \
            || error "FIREWALL_ALLOW has NO effect on OpenMediaVault, nothing is opened or restricted: $FIREWALL_ALLOW. Set these rules in OMV (Network > Firewall)"
        [[ "$INSTALL_FRIGATE" == "false" ]] \
            || warn "Frigate's web UI (port 8971, with login) is open to every network this machine is on: restrict it in OMV (Network > Firewall) if needed"
        return 0
    fi
    resolve_local_subnet
    info "Configuring UFW firewall..."
    # Before the reset: a failure here must not leave the firewall off
    local pxe_dev=""
    if [[ "$PXE_FIREWALL" == "true" ]]; then
        pxe_dev=$(pxe_interface) || pxe_dev=""
    fi

    # Reset to defaults (idempotent)
    ufw --force reset > /dev/null

    # Default policies
    ufw default deny incoming
    ufw default allow outgoing

    # Allow SSH from anywhere (critical for remote access)
    ufw allow ssh comment 'SSH'

    # Allow services from local subnet only. (Docker publishes its ports around
    # UFW; edge-docker-firewall applies the same rule to them, see install_host_helpers.)
    if [[ "$INSTALL_FRIGATE" != "false" ]]; then
        ufw allow from "$LOCAL_SUBNET" to any port 8971 proto tcp comment 'Frigate'
    fi
    if [[ "$INSTALL_MQTT" == "true" ]]; then
        ufw allow from "$LOCAL_SUBNET" to any port 1883 proto tcp comment 'MQTT'
    fi
    if [[ "$INSTALL_HOMEASSISTANT" == "true" ]]; then
        ufw allow from "$LOCAL_SUBNET" to any port 8123 proto tcp comment 'Home Assistant'
        # On the host's network it is behind UFW, for this machine's containers too (the bot's check)
        if [[ "$HOMEASSISTANT_NETWORK" == "host" ]]; then
            ufw allow from 172.16.0.0/12 to any port 8123 proto tcp comment 'Home Assistant (containers)'
        fi
    fi
    if [[ "$PXE_FIREWALL" == "true" ]]; then
        configure_pxe_firewall "$pxe_dev"
    fi
    configure_extra_firewall

    # Allow Tailscale interface
    ufw allow in on tailscale0 comment 'Tailscale'

    # Enable firewall
    ufw --force enable
    ufw status verbose

    success "Firewall configured"
}
