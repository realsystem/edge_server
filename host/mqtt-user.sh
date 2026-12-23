#!/usr/bin/env bash
# Extra accounts for the MQTT broker of an edge server (INSTALL_MQTT=true). Run as root:
#
#   mqtt-user.sh add NAME      asks for the password (or reads one line from standard input)
#   mqtt-user.sh remove NAME
#   mqtt-user.sh list
#
# Accounts are kept hashed in /opt/edge-server/mqtt-users, which a deploy adds to the broker's
# password file. A running broker gets the change at once. The deploy's own account (MQTT_USER)
# is not changed here.
set -euo pipefail

APP="${EDGE_SERVER_DIR:-/opt/edge-server}"
USERS="$APP/mqtt-users"
PASSWD="$APP/mosquitto/config/passwd"
IMAGE="eclipse-mosquitto:2"

die() {
    echo "mqtt-user: $*" >&2
    exit 1
}

has() { # FILE NAME
    [[ -f "$1" ]] && awk -F: -v n="$2" '$1 == n { f = 1 } END { exit !f }' "$1"
}

# Rewrite FILE without the account, plus LINE if there is one
update() { # FILE NAME LINE
    {
        if [[ -f "$1" ]]; then awk -F: -v n="$2" '$1 != n' "$1"; fi
        if [[ -n "$3" ]]; then printf '%s\n' "$3"; fi
    } > "$WORK/new"
    chmod 600 "$WORK/new"
    if [[ "$1" == "$PASSWD" ]]; then chown "${MOSQUITTO_OWNER:-1883:1883}" "$WORK/new"; fi
    mv "$WORK/new" "$1"
}

action="${1:-}"
name="${2:-}"
case "$action" in
    list)
        if [[ -f "$USERS" ]]; then cut -d: -f1 "$USERS"; fi
        exit 0
        ;;
    add | remove) ;;
    *) die "usage: $0 add NAME | remove NAME | list" ;;
esac
[[ "$name" =~ ^[A-Za-z0-9._-]{1,64}$ ]] || die "NAME may only have letters, digits, dot, dash and underscore"
[[ -d "$APP" ]] || die "$APP does not exist: deploy the edge server first"
if has "$PASSWD" "$name" && ! has "$USERS" "$name"; then
    die "'$name' is the deploy's own account: change MQTT_USER / MQTT_PASS and deploy instead"
fi

umask 077
WORK=$(mktemp -d "$APP/.mqtt-user.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

line=""
if [[ "$action" == "add" ]]; then
    if [[ -t 0 ]]; then
        read -rsp "Password for '$name': " password
        echo >&2
    else
        IFS= read -r password || [[ -n "$password" ]] || die "no password on standard input"
    fi
    [[ -n "$password" ]] || die "the password is empty"
    # Typed at the tool's two prompts, so that the password is never in a process list. (Its -U,
    # which hashes a file, cuts a password at the first colon.)
    printf '%s\n%s\n' "$password" "$password" \
        | docker run --rm -i -v "$WORK:/work" "$IMAGE" mosquitto_passwd -c /work/hash "$name" > /dev/null \
        || die "could not hash the password: nothing changed"
    line=$(head -n 1 "$WORK/hash" 2> /dev/null) || line=""
    [[ "$line" =~ ^[^:]+:\$[0-9a-z]+\$ && "${line%%:*}" == "$name" ]] || die "the password was not hashed: nothing changed"
elif ! has "$USERS" "$name"; then
    die "there is no account '$name'"
fi

update "$USERS" "$name" "$line"
# without a password file the next deploy makes one, with this account in it
if [[ -f "$PASSWD" ]]; then update "$PASSWD" "$name" "$line"; fi

if [[ "$(docker inspect -f '{{.State.Running}}' mosquitto 2> /dev/null || true)" == "true" ]]; then
    docker kill --signal HUP mosquitto > /dev/null || die "saved, but the broker did not reload: restart mosquitto"
fi
echo "$action: $name"
