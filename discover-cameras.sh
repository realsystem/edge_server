#!/usr/bin/env bash
#===============================================================================
# Find ONVIF cameras on the network and add new ones to Frigate.
#
# Usage:
#   sudo ./discover-cameras.sh                 # add new cameras, restart Frigate
#   sudo ./discover-cameras.sh --dry-run       # only show what would be added
#   sudo ./discover-cameras.sh --host 192.168.1.50 [--host ...]
#   sudo ./discover-cameras.sh --verbose       # trace every step (debugging)
#   sudo ./discover-cameras.sh --sync          # a password in .cam changed: tell Frigate
#
# Camera logins are read from .cam, one per line: "IP user:pass" for one camera,
# plain "user:pass" as the fallback (first line only). Each camera is tried once.
# The file is looked up in:
#   $CAM_CREDENTIALS_FILE, ./.cam next to this script, $EDGE_SERVER_DIR/.cam
#===============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${EDGE_SERVER_DIR:-/opt/edge-server}"
CONFIG="$APP_DIR/frigate/config.yml"

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo (the Frigate config is readable by root only)" >&2
    exit 1
fi

apply=(--apply)
sync=false
args=()
for arg in "$@"; do
    case "$arg" in
        --dry-run) apply=() ;;
        --sync) sync=true ;;
        -h|--help)
            sed -n '3,15p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *) args+=("$arg") ;;
    esac
done

cred_file=""
for candidate in "${CAM_CREDENTIALS_FILE:-}" "$SCRIPT_DIR/.cam" "$APP_DIR/.cam"; do
    if [[ -n "$candidate" && -f "$candidate" ]]; then
        cred_file="$candidate"
        break
    fi
done
if [[ -z "$cred_file" && "$sync" == "true" ]]; then
    cred_file="$APP_DIR/.cam" # made from the logins in the Frigate config
elif [[ -z "$cred_file" ]]; then
    echo "No .cam file found. Create $APP_DIR/.cam with one 'IP user:password' per line" >&2
    echo "(and chmod 600 it), then run this again. If the cameras are already in Frigate:" >&2
    echo "sudo $0 --sync makes it from their logins." >&2
    exit 1
fi

if [[ ! -f "$CONFIG" ]]; then
    echo "Frigate config not found: $CONFIG (run deploy-edge-server.sh first)" >&2
    exit 1
fi

if [[ "$sync" == "true" ]]; then
    ((${#apply[@]} > 0)) || { echo "--sync and --dry-run do not go together" >&2; exit 1; }
    apply=(--sync)
    # Two different files: which one is right is not ours to guess
    if [[ -f "$APP_DIR/.cam" ]] && ! cmp -s "$cred_file" "$APP_DIR/.cam"; then
        echo "$cred_file and $APP_DIR/.cam differ. Keep the right one as $APP_DIR/.cam and delete the other." >&2
        exit 1
    fi
fi
# config.yml gets placeholders that only work when the container sees the password files
if ((${#apply[@]} > 0)) && ! grep -q 'frigate-secrets:/run/secrets' "$APP_DIR/docker-compose.yml" 2> /dev/null; then
    echo "This server was deployed by an older version: run deploy-edge-server.sh first" >&2
    exit 1
fi

# What Frigate reads at start-up: its config and the camera passwords
state() { { cat "$CONFIG" "$APP_DIR"/frigate-secrets/FRIGATE_* 2> /dev/null || true; } | sha256sum; }

before=$(state)
rc=0
python3 "$SCRIPT_DIR/tools/camera_discovery.py" \
    --credentials "$cred_file" --config "$CONFIG" "${apply[@]}" "${args[@]}" || rc=$?
after=$(state)

if [[ "$before" != "$after" ]]; then
    echo "Restarting Frigate..."
    (cd "$APP_DIR" && docker compose restart frigate)
    echo "Done. Open Frigate at http://$(hostname -I | awk '{print $1}'):5000"
fi
exit "$rc"
