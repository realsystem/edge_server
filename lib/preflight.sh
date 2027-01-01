# shellcheck shell=bash
# Checks and questions before anything on the machine is changed.

# Stops with the reason (and what to look at) when the package mirror cannot be reached.
# Any HTTP answer counts as reachable: a mirror that is busy is not a missing network.
check_internet() {
    local url err rc
    url=$(os_archive_url)
    if ! command -v curl > /dev/null 2>&1; then
        fatal "curl is not installed (apt-get install -y curl), so the connection to $url could not be tested"
    fi
    err=$(curl -sS --connect-timeout 10 -o /dev/null "$url" 2>&1) && return 0
    rc=$?
    warn "Could not reach $url (curl exit $rc): ${err:-no message}"
    case $rc in
        6) warn "Name lookup failed: the network is up but DNS is not. Check 'resolvectl status' and the DNS server your router hands out." ;;
        7) warn "Connection refused or no route: check 'ip route' for a default route and that the ethernet link is up ('ip -br addr')." ;;
        28) warn "Timed out: the link is up but nothing came back. Check the router, a proxy or a firewall in front of this machine." ;;
        35 | 51 | 58 | 60) warn "TLS failed: check the clock with 'timedatectl' (a dead clock battery makes every certificate look expired)." ;;
    esac
    fatal "No internet connectivity - cannot proceed"
}

preflight_checks() {
    info "Running pre-flight checks..."
    case "$INSTALL_FRIGATE" in
        true | false) ;;
        *) fatal "INSTALL_FRIGATE must be true or false, not '$INSTALL_FRIGATE'" ;;
    esac

    # Must run as root
    if [[ $EUID -ne 0 ]]; then
        fatal "This script must be run as root (use sudo)"
    fi

    # Ubuntu or Debian (lib/os.sh); anything else stops here, before any change
    os_require
    success "OS: $OS_PRETTY_NAME"
    check_platform # OpenMediaVault: what is left to OMV, and what must exist already

    # Check internet connectivity
    info "Testing internet connectivity..."
    check_internet
    success "Internet connectivity confirmed"

    # Check available disk space (need at least 10GB free on /)
    local free_space
    free_space=$(df -BG / | awk 'NR==2 {gsub("G",""); print $4}')
    if [[ "$free_space" -lt 10 ]]; then
        fatal "Insufficient disk space: ${free_space}GB available, need at least 10GB"
    fi
    success "Disk space check passed (${free_space}GB available)"

    # Check memory (need at least 2GB)
    local total_mem
    total_mem=$(awk '/MemTotal/ {print int($2/1024/1024)}' /proc/meminfo)
    if [[ "$total_mem" -lt 2 ]]; then
        warn "Low memory detected: ${total_mem}GB - performance may be impacted"
    else
        success "Memory check passed (${total_mem}GB available)"
    fi

    # Laptop or server: decides the power settings and the power loss monitor (lib/host.sh)
    resolve_host_type

    # An extra drive to format unattended (EXTERNAL_DRIVE_DEVICE): every refusal happens here,
    # before anything on the machine is changed. Nothing without both settings.
    [[ "$INSTALL_FRIGATE" == "false" ]] || external_drive_plan

    # Where the recordings go: a drive to mount, or on OpenMediaVault a folder on its file systems
    if [[ "$INSTALL_FRIGATE" == "false" ]]; then
        info "INSTALL_FRIGATE=false: no Frigate, so no drive for recordings"
    elif platform_is_omv; then
        choose_omv_storage
    elif [[ -z "$EXTERNAL_DRIVE_UUID" && -z "$DRIVE_PLAN" ]] && [[ "$BATCH_MODE" != "true" ]]; then
        info "Available block devices:"
        lsblk -o NAME,UUID,SIZE,FSTYPE,MOUNTPOINT
        echo
        echo "A disk with no usable UUID (an old NAS disk, say) can be repartitioned and formatted here."
        read -rp "Enter UUID for external storage drive, f to repartition a disk (or press Enter to skip): " EXTERNAL_DRIVE_UUID
        if [[ "$EXTERNAL_DRIVE_UUID" =~ ^[Ff]$ ]]; then
            EXTERNAL_DRIVE_UUID=""
            choose_drive_to_format
        fi
    fi

    # What Frigate detects and keeps (lib/frigate.sh): asked on a manual run, set by environment variables otherwise
    [[ "$INSTALL_FRIGATE" == "false" ]] || resolve_frigate_choices

    # Optional serial console (lib/serial.sh): asked once, only where the machine has a serial port
    resolve_serial_console_choice

    # Prompt for MQTT password if not set
    if [[ "$INSTALL_MQTT" == "true" ]] && [[ -z "$MQTT_PASS" ]]; then
        if [[ "$BATCH_MODE" == "true" ]]; then
            MQTT_PASS=$(openssl rand -base64 16)
            info "Generated random MQTT password"
        else
            read -rsp "Enter MQTT password for user '$MQTT_USER': " MQTT_PASS
            echo
            if [[ -z "$MQTT_PASS" ]]; then
                MQTT_PASS=$(openssl rand -base64 16)
                # Never shown or logged; the summary says where it is kept
                warn "Generated random MQTT password (kept in $SETTINGS_FILE, readable by root)"
            fi
        fi
    fi

    # Prompt for Tailscale auth key if not set
    if [[ -z "$TAILSCALE_AUTH_KEY" ]] && [[ "$BATCH_MODE" != "true" ]]; then
        read -rp "Enter Tailscale auth key (or press Enter to skip Tailscale setup): " TAILSCALE_AUTH_KEY
    fi

    success "Pre-flight checks completed"
}
