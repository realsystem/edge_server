# shellcheck shell=bash
# Optional outside-monitor heartbeat (ops/heartbeat/install.sh), off unless asked for:
#
#   HEARTBEAT=true             install the sender (systemd timer + edge-heartbeat) on this machine
#   HEARTBEAT_URL_FILE=PATH    file with the monitor's push URL: a root-owned file, mode 600
#   HEARTBEAT_NAME=LABEL       label in the heartbeat message (default: the host name)
#   HEARTBEAT_URL_KEY=KEY      only when the file has several KEY=URL lines (kuma-provision.sh --urls-out)
#
# The URL is a secret. The deploy never reads, prints or logs it, never puts it on a command line
# and never saves it: the file's path goes to install.sh (--url-file), and deploy.env keeps only
# the path, the name and the key. Setting HEARTBEAT back to false removes the sender, but only a
# sender this deploy installed (a marker file says so); one installed by hand is left alone.
# Nothing here ever stops the rest of the deploy.

HEARTBEAT_INSTALL_SCRIPT="${HEARTBEAT_INSTALL_SCRIPT:-}"  # overridable for tests

heartbeat_marker() { echo "$APP_DIR/heartbeat.managed"; }

install_heartbeat() {
    local want="${HEARTBEAT:-false}" file="${HEARTBEAT_URL_FILE:-}" name="${HEARTBEAT_NAME:-}"
    local key="${HEARTBEAT_URL_KEY:-}" installer mode owner marker
    marker=$(heartbeat_marker)
    installer="${HEARTBEAT_INSTALL_SCRIPT:-$EDGE_SCRIPT_DIR/ops/heartbeat/install.sh}"

    case "$want" in
        true | false | "") ;;
        *)
            warn "HEARTBEAT must be true or false, not '$want': heartbeat left as it is"
            return 0
            ;;
    esac
    if [[ "$want" != "true" ]]; then
        if [[ -f "$marker" ]]; then
            if [[ -f "$installer" ]] && bash "$installer" --uninstall &> /dev/null; then
                rm -f "$marker"
                info "Heartbeat sender removed (HEARTBEAT is not true)"
            else
                warn "HEARTBEAT is not true but the sender could not be removed: run 'sudo ops/heartbeat/install.sh --uninstall'"
            fi
        fi
        return 0
    fi

    if [[ -z "$file" ]]; then
        warn "HEARTBEAT=true needs HEARTBEAT_URL_FILE (a file with the monitor's push URL): no heartbeat sender"
        return 0
    fi
    # the path is handed to install.sh as a word: plain characters only
    if [[ ! "$file" =~ ^/[A-Za-z0-9._/@+-]+$ || "$file" == *..* ]]; then
        warn "HEARTBEAT_URL_FILE must be an absolute path of letters, digits and . _ / @ + - : no heartbeat sender"
        return 0
    fi
    if [[ ! -f "$file" || ! -r "$file" ]]; then
        warn "HEARTBEAT_URL_FILE $file is not a readable file: no heartbeat sender (an installed one keeps running)"
        return 0
    fi
    mode=$(stat -c '%a' "$file" 2> /dev/null) || mode=""
    owner=$(stat -c '%u' "$file" 2> /dev/null) || owner=""
    if [[ "$mode" != "600" && "$mode" != "400" ]]; then
        warn "HEARTBEAT_URL_FILE $file has mode ${mode:-unknown}: it holds a secret, so it must be 600 (chmod 600 $file). No heartbeat sender"
        return 0
    fi
    if [[ "$owner" != "0" && "$owner" != "$EUID" ]]; then
        warn "HEARTBEAT_URL_FILE $file is not owned by root (or the user running the deploy): no heartbeat sender"
        return 0
    fi
    if [[ -n "$name" && ! "$name" =~ ^[A-Za-z0-9._\ -]+$ ]]; then
        warn "HEARTBEAT_NAME may only contain letters, digits, space, . _ - : no heartbeat sender"
        return 0
    fi
    if [[ -n "$key" && ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
        warn "HEARTBEAT_URL_KEY may only contain letters, digits and _ : no heartbeat sender"
        return 0
    fi
    if [[ ! -f "$installer" ]]; then
        warn "ops/heartbeat/install.sh not found next to the deploy script: no heartbeat sender"
        return 0
    fi

    local args=(--url-file "$file")
    [[ -z "$name" ]] || args+=(--name "$name")
    [[ -z "$key" ]] || args+=(--url-key "$key")
    info "Installing the heartbeat sender..."
    # HEARTBEAT_URL is never passed on: the file is the only source
    if env -u HEARTBEAT_URL bash "$installer" "${args[@]}"; then
        mkdir -p "$APP_DIR"
        printf 'installed by deploy-edge-server.sh; HEARTBEAT=false removes it\n' > "$marker"
        success "Heartbeat sender installed (timer edge-heartbeat.timer)"
    else
        warn "The heartbeat sender did not install: see the lines above, or 'journalctl -u edge-heartbeat'"
    fi
}
