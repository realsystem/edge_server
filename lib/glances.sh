# shellcheck shell=bash
# Glances: CPU, memory, disk, GPU and temperature readings that Home Assistant's built-in
# Glances integration pulls from this machine (HA connects to us: no Home Assistant
# credentials are stored here). Optional; the compose block is in lib/stack.sh.
#
#   INSTALL_GLANCES=auto   (default) on when a Home Assistant address was configured for this
#                          node (HA_HOST from the fleet file, the environment or deploy.env;
#                          not the address classic installs always had), off otherwise
#   INSTALL_GLANCES=true   always on        INSTALL_GLANCES=false   off: the container goes away
#                          on the next deploy, the config file stays
#   GLANCES_PORT           published port (default 61208, what HA's integration expects)
#   GLANCES_HOSTNAME       the host name Glances reports (default: this machine's)
#   GLANCES_IMAGE          pinned to Glances 4.x in config.sh: HA's integration was checked against
#                          REST API v4, and "latest" is 5.x with API v5
#
# What it exposes: read-only views of the host's file systems (the container only reports
# usage, it serves no files), via a published port. The Docker firewall rule (local network and
# Tailscale only) therefore applies; the API has no login, as with Frigate's port 5000.
# Not mounted: the Docker socket (that would be root on the host), pid: host, privileges.

GLANCES_API_PORT=61208  # inside the container; GLANCES_PORT is the host side

# Decide whether Glances runs: sets GLANCES_ACTIVE, and checks the settings it uses.
resolve_glances() {
    local want="${INSTALL_GLANCES:-auto}" ha="${HA_HOST:-}"
    GLANCES_ACTIVE=false
    case "$want" in
        auto | true | false) ;;
        *)
            warn "INSTALL_GLANCES must be auto, true or false, not '$want': using auto"
            want=auto
            ;;
    esac
    if [[ ! "$GLANCES_IMAGE" =~ ^[a-z0-9][a-z0-9./_-]*:4\.[0-9A-Za-z._-]+$ ]]; then
        warn "GLANCES_IMAGE '$GLANCES_IMAGE' is not a Glances 4.x tag (Home Assistant's integration was checked against API v4; 'latest' is 5.x): using $GLANCES_DEFAULT_IMAGE"
        GLANCES_IMAGE="$GLANCES_DEFAULT_IMAGE"
    fi
    if [[ ! "$GLANCES_PORT" =~ ^[0-9]{2,5}$ ]] || ((GLANCES_PORT < 1024 || GLANCES_PORT > 65535)); then
        warn "GLANCES_PORT '$GLANCES_PORT' is not a port between 1024 and 65535: using 61208"
        GLANCES_PORT=61208
    fi
    if [[ -z "$GLANCES_HOSTNAME" ]]; then
        GLANCES_HOSTNAME=$(hostname -s 2> /dev/null) || GLANCES_HOSTNAME=""
    fi
    if [[ ! "$GLANCES_HOSTNAME" =~ ^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$ ]]; then
        [[ -z "$GLANCES_HOSTNAME" ]] || warn "GLANCES_HOSTNAME '$GLANCES_HOSTNAME' is not a plain host name: using 'edge-node'"
        GLANCES_HOSTNAME="edge-node"
    fi
    if [[ ! "$TIMEZONE" =~ ^[A-Za-z0-9_+/-]+$ ]]; then
        GLANCES_TIMEZONE="UTC"
    else
        GLANCES_TIMEZONE="$TIMEZONE"
    fi

    case "$want" in
        true) GLANCES_ACTIVE=true ;;
        false) GLANCES_ACTIVE=false ;;
        auto)
            # Without a fleet file or a setting, HA_HOST is the address every pre-fleet install
            # was given: that is not "configured", so classic deployments do not change.
            if [[ -n "$ha" && "$ha" != "$LEGACY_HA_HOST" ]]; then
                GLANCES_ACTIVE=true
            fi
            ;;
    esac
    if [[ "$GLANCES_ACTIVE" == "true" ]]; then
        info "Glances on port $GLANCES_PORT for Home Assistant (INSTALL_GLANCES=$want)"
    elif [[ "$want" == "false" && -f "$APP_DIR/docker-compose.yml" ]] && grep -q '^  glances:' "$APP_DIR/docker-compose.yml"; then
        info "Glances is off (INSTALL_GLANCES=false): the container is removed, its config stays"
    fi
}

# The Glances settings the Home Assistant integration needs. Host file systems appear under
# /rootfs (that is where the host's / is mounted), so Docker's per-container mounts, snap
# loops and loopback devices are hidden: without these rules HA gets a sensor for each.
glances_conf_template() {
    cat << 'EOF'
[global]
check_update=false

[fs]
# Host file systems are mounted under /rootfs; hide Docker's per-container file mounts
hide=/etc/.*,/usr/.*,/rootfs/boot.*,/rootfs/snap/.*

[diskio]
hide=loop.*

[network]
hide=lo
EOF
}

# $APP_DIR/glances/glances.conf, mounted read-only. A file someone edited is kept and the
# current template goes next to it as glances.conf.new, as with the Frigate config.
write_glances_config() {
    [[ "${GLANCES_ACTIVE:-false}" == "true" ]] || return 0
    local dir="$APP_DIR/glances" cfg tmp
    cfg="$dir/glances.conf"
    mkdir -p "$dir"
    chmod 755 "$dir"
    if [[ -d "$cfg" ]]; then
        # Docker makes an empty directory when a bind-mount source is missing
        rmdir "$cfg" 2> /dev/null || true
    fi
    tmp=$(mktemp)
    glances_conf_template > "$tmp"
    if [[ ! -e "$cfg" ]]; then
        install -m 644 "$tmp" "$cfg"
        rm -f "$cfg.new"
    elif cmp -s "$tmp" "$cfg"; then
        chmod 644 "$cfg"
        rm -f "$cfg.new"
    else
        install -m 644 "$tmp" "$cfg.new"
        warn "Kept your edited $cfg; the current template is in $cfg.new"
    fi
    rm -f "$tmp"
}

# The service block of docker-compose.yml. The placeholders are filled in by create_app_stack.
glances_compose_block() {
    cat << 'EOF'
  #-----------------------------------------------------------------------------
  # Glances: system readings for Home Assistant's Glances integration (REST API v4,
  # no web UI). A published port, so the Docker firewall rule (local network and
  # Tailscale only) applies; no login. No Docker socket, no pid: host, not privileged.
  #-----------------------------------------------------------------------------
  glances:
    image: __GLANCES_IMAGE__
    container_name: glances
    hostname: __GLANCES_HOSTNAME__
    restart: unless-stopped
    logging: *default-logging
    read_only: true
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    environment:
      - "GLANCES_OPT=-w --disable-webui -C /etc/glances/glances.conf"
      - TZ=__GLANCES_TIMEZONE__
    volumes:
      - /:/rootfs:ro
      - /etc/os-release:/etc/os-release:ro
      - ./glances/glances.conf:/etc/glances/glances.conf:ro
    tmpfs:
      - /tmp
    mem_limit: 256m
    ports:
      - "__GLANCES_PORT__:61208"
    healthcheck:
      # Glances' first CPU reading is 0.0 %: only the API being up is checked here
      test: ["CMD-SHELL", "wget -q -O /dev/null http://127.0.0.1:61208/api/4/status || curl -fsS -o /dev/null http://127.0.0.1:61208/api/4/status || python3 -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:61208/api/4/status', timeout=5)\""]
      interval: 60s
      timeout: 10s
      retries: 3
      start_period: 30s

EOF
}

# A container named glances that was started by hand (docker run) would make compose fail on
# the name, so it is removed before `compose up` takes over with the same port and settings.
# One that compose manages is left to compose (and to --remove-orphans when Glances is off).
migrate_handmade_glances() {
    [[ "${GLANCES_ACTIVE:-false}" == "true" ]] || return 0
    command -v docker &> /dev/null || return 0
    local service
    service=$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.service" }}' glances 2> /dev/null) || return 0
    [[ -z "$service" ]] || return 0
    info "A container named glances exists outside docker compose (started by hand): replacing it with the compose-managed one"
    docker rm -f glances &> /dev/null || warn "Could not remove the hand-made glances container: remove it with 'docker rm -f glances'"
}

# After `compose up`: say whether Glances answers. Never stops the deploy.
glances_wait_healthy() {
    [[ "${GLANCES_ACTIVE:-false}" == "true" ]] || return 0
    command -v docker &> /dev/null || return 0
    local tries state=""
    for tries in $(seq 1 12); do
        state=$(docker inspect -f '{{ .State.Health.Status }}' glances 2> /dev/null) || state=""
        [[ "$state" != "healthy" ]] || break
        [[ "$tries" -eq 12 ]] || sleep 5
    done
    if [[ "$state" == "healthy" ]]; then
        success "Glances is up on port $GLANCES_PORT (the first CPU reading is 0.0 %: normal, HA shows real values after its next poll)"
    else
        warn "Glances is not healthy yet (${state:-no container}): check 'docker logs glances'. If it dies on the read-only file system, remove 'read_only: true' from its block in $APP_DIR/docker-compose.yml"
    fi
}
