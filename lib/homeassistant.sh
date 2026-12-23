# shellcheck shell=bash
# The optional Home Assistant container (INSTALL_HOMEASSISTANT) and the extra accounts of the
# optional MQTT broker (INSTALL_MQTT). The defaults are what classic installs always had.
#
#   HOMEASSISTANT_IMAGE     default ghcr.io/home-assistant/home-assistant:stable, which every
#                           deploy may upgrade; name a version to decide that yourself
#   HOMEASSISTANT_NETWORK   bridge (default) or host. host lets Home Assistant see mDNS and
#                           broadcasts on the local network, which discovery needs. The broker is
#                           then 127.0.0.1, not "mosquitto"
#   HOMEASSISTANT_DEVICES   device paths to pass in, space-separated, e.g. a Zigbee stick as
#                           /dev/serial/by-id/usb-... (the same path inside the container)
#
# Extra MQTT accounts live hashed in $APP_DIR/mqtt-users (host/mqtt-user.sh writes it): each
# deploy recreates the broker's password file from MQTT_USER and then adds these.

# Check the settings: sets HOMEASSISTANT_DEVICES_ACTIVE to the devices that are really there.
resolve_homeassistant() {
    local dev
    local -a wanted
    HOMEASSISTANT_DEVICES_ACTIVE=()
    [[ "$INSTALL_HOMEASSISTANT" == "true" ]] || return 0
    if [[ ! "$HOMEASSISTANT_IMAGE" =~ ^[a-z0-9][A-Za-z0-9./:@_-]*$ ]]; then
        warn "HOMEASSISTANT_IMAGE '$HOMEASSISTANT_IMAGE' is not an image name: using $HOMEASSISTANT_DEFAULT_IMAGE"
        HOMEASSISTANT_IMAGE="$HOMEASSISTANT_DEFAULT_IMAGE"
    fi
    case "$HOMEASSISTANT_NETWORK" in
        bridge | host) ;;
        *)
            warn "HOMEASSISTANT_NETWORK must be bridge or host, not '$HOMEASSISTANT_NETWORK': using bridge"
            HOMEASSISTANT_NETWORK=bridge
            ;;
    esac
    IFS=' ' read -ra wanted <<< "$HOMEASSISTANT_DEVICES"
    for dev in "${wanted[@]}"; do
        if [[ ! "$dev" =~ ^/dev/[A-Za-z0-9._/+-]+$ || "$dev" == *..* ]]; then
            warn "HOMEASSISTANT_DEVICES: '$dev' is not a path under /dev: ignored"
        elif [[ ! -e "${DEVICE_ROOT:-}$dev" ]]; then
            # a device that is not there makes `docker compose up` fail outright
            warn "HOMEASSISTANT_DEVICES: $dev is not connected: Home Assistant starts without it. Plug it in and deploy again."
        else
            HOMEASSISTANT_DEVICES_ACTIVE+=("$dev")
        fi
    done
}

homeassistant_compose_block() {
    local dev
    cat << EOF
  #-----------------------------------------------------------------------------
  # Home Assistant Core
  #-----------------------------------------------------------------------------
  homeassistant:
    image: ${HOMEASSISTANT_IMAGE}
    container_name: homeassistant
    restart: unless-stopped
    logging: *default-logging
EOF
    if [[ "$HOMEASSISTANT_NETWORK" == "host" ]]; then
        # no published port: the UFW rule for 8123 applies (lib/network.sh)
        printf '    network_mode: host\n'
    else
        printf '    ports:\n      - "8123:8123"\n'
    fi
    cat << 'EOF'
    privileged: true
    environment:
      - TZ=${TIMEZONE:-America/Los_Angeles}
    volumes:
      - ./ha-config:/config
      - /etc/localtime:/etc/localtime:ro
EOF
    if ((${#HOMEASSISTANT_DEVICES_ACTIVE[@]} > 0)); then
        # The comment matters: without a GPU, create_app_stack deletes every bare "devices:" line
        printf '    devices:  # HOMEASSISTANT_DEVICES\n'
        for dev in "${HOMEASSISTANT_DEVICES_ACTIVE[@]}"; do
            printf '      - "%s:%s"\n' "$dev" "$dev"
        done
    fi
    if [[ "$INSTALL_MQTT" == "true" ]]; then
        printf '    depends_on:\n      - mosquitto\n'
    fi
    echo
}

# Add the accounts from $APP_DIR/mqtt-users to the broker's password file (just recreated with
# MQTT_USER in it). A line for MQTT_USER is skipped: the deploy setting decides that password.
mqtt_add_extra_users() {
    local users="$APP_DIR/mqtt-users" passwd="$APP_DIR/mosquitto/config/passwd" name hash count=0
    [[ -s "$users" ]] || return 0
    while IFS=: read -r name hash; do
        [[ -n "$name" && "$name" != "#"* ]] || continue
        if [[ ! "$name" =~ ^[A-Za-z0-9._-]+$ || ! "$hash" =~ ^\$[0-9a-z]+\$ ]]; then
            warn "mqtt-users: a line is not NAME:HASH, ignored (add accounts with host/mqtt-user.sh)"
        elif [[ "$name" == "$MQTT_USER" ]]; then
            warn "mqtt-users: '$name' is the deploy's own MQTT_USER, ignored"
        else
            printf '%s:%s\n' "$name" "$hash" >> "$passwd"
            count=$((count + 1))
        fi
    done < "$users"
    info "MQTT accounts besides $MQTT_USER: $count"
}
