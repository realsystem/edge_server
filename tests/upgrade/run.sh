#!/usr/bin/env bash
# The whole life of the camera passwords on a stand-in server, with the real deploy script, the real
# Frigate and five cameras (RTSP servers that check the login). All logins here are made up.
#
#   tests/upgrade/run.sh [--keep]     needs Docker on Linux, about 15 GB, and commits (it tests HEAD)
#   --keep leaves the server up, and its images for a faster next run
#
# OLD (default 01c0bd1, before the password files) -> MID (1ffc87b) -> HEAD, then --sync without a .cam,
# another deploy, a changed password, and back to OLD with the config backup.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
OLD="${OLD:-01c0bd1}"
MID="${MID:-1ffc87b}"
NAME=edge-upgrade
NET=edge-upgrade
SUBNET=10.77.0
CAMS=(side_entrance front_left side_yard front_right front_center)
PASSWORDS=('Alpha1#x' 'Br{2}avo' 'Char@lie3' 'Delta4+%z' 'Echo5555')
FRIGATE=ghcr.io/blakeblackshear/frigate:0.18.2
WORK=$(mktemp -d)
failed=0

cleanup() {
    local i
    for i in "${!CAMS[@]}"; do docker rm -f "$NAME-cam$i" > /dev/null 2>&1 || true; done
    docker rm -f "$NAME" "$NAME-telegram" > /dev/null 2>&1 || true
    docker network rm "$NET" > /dev/null 2>&1 || true
    docker volume rm "$NAME-storage" > /dev/null 2>&1 || true
    rm -rf "$WORK"
}
if [[ "${1:-}" == "--keep" ]]; then trap 'rm -rf "$WORK"' EXIT; else trap 'cleanup; docker volume rm "$NAME-docker" "$NAME-containerd" > /dev/null' EXIT; fi

say() { printf '\n== %s\n' "$*"; }
ok() { echo "  ok    $*"; }
bad() { echo "  FAIL  $*"; failed=$((failed + 1)); }
check() { local what="$1"; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
on() { docker exec "$NAME" "$@"; }
edge() { docker exec -u edge -w /home/edge/edge_server "$NAME" bash -c "$1"; } # as the owner types it

camera() { # number password: (re)start one camera that accepts only this login
    local dir="$WORK/cam$1" ip="$SUBNET.$((18 + $1))" hash
    hash=$(printf '%s' "$2" | openssl dgst -sha256 -binary | base64) # plain text allows few characters
    mkdir -p "$dir"
    cat > "$dir/mediamtx.yml" << YML
rtspAddress: :554
rtmp: no
hls: no
webrtc: no
srt: no
authInternalUsers:
  - {user: admin, pass: 'sha256:$hash', permissions: [{action: read}]}
  - {user: any, pass: '', ips: ['127.0.0.1'], permissions: [{action: publish}]}
paths:
  main:
    runOnInit: ffmpeg -loglevel error -re -f lavfi -i testsrc=size=1280x720:rate=5 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -g 10 -f rtsp rtsp://127.0.0.1:554/main
    runOnInitRestart: yes
  sub:
    runOnInit: ffmpeg -loglevel error -re -f lavfi -i testsrc=size=640x480:rate=5 -c:v libx264 -preset ultrafast -pix_fmt yuv420p -g 10 -f rtsp rtsp://127.0.0.1:554/sub
    runOnInitRestart: yes
YML
    docker rm -f "$NAME-cam$1" > /dev/null 2>&1 || true
    docker run -d --name "$NAME-cam$1" --network "$NET" --ip "$ip" \
        -v "$dir/mediamtx.yml:/mediamtx.yml:ro" bluenviron/mediamtx:latest-ffmpeg > /dev/null
}

working() { # how many cameras give Frigate video
    on curl -fs -m 5 http://127.0.0.1:5000/api/stats 2> /dev/null | python3 -c '
import json, sys
try: print(sum(c.get("camera_fps", 0) > 1 for c in json.load(sys.stdin)["cameras"].values()))
except Exception: print("no answer")'
}
wait_for() { # count: until so many cameras work, and still do 10 s later
    local end=$((SECONDS + 150)) n=""
    while ((SECONDS < end)); do
        n=$(working)
        if [[ "$n" == "$1" ]]; then sleep 10; n=$(working); [[ "$n" == "$1" ]] && return 0; fi
        sleep 3
    done
    echo "        cameras with video: $n, expected $1"
    return 1
}
deploy() { # ref [settings]
    edge "git checkout -q --detach $1"
    if ! edge "sudo ${2:-} ./deploy-edge-server.sh --auto-apply" > "$WORK/deploy.log" 2>&1; then
        bad "deploy of $1"
        tail -n 25 "$WORK/deploy.log"
        exit 1
    fi
    ok "deploy of $1"
}
config_sum() { on sha256sum /opt/edge-server/frigate/config.yml; }
started() { on docker inspect -f '{{.State.StartedAt}}' frigate; }
leaks() { # stdin contains one of the passwords
    local text p
    text=$(cat)
    for p in "${PASSWORDS[@]}" 'New#6{y}' 'Br{{2}}avo'; do [[ "$text" == *"$p"* ]] && return 0; done
    return 1
}
clean() { ! leaks; }

say "Stand-in server and five cameras"
cleanup; WORK=$(mktemp -d)
docker build -q -t "$NAME" "$HERE" > /dev/null
docker network create --subnet "$SUBNET.0/24" "$NET" > /dev/null
for i in "${!CAMS[@]}"; do camera "$i" "${PASSWORDS[$i]}"; done
docker run -d --name "$NAME-telegram" --network "$NET" --ip "$SUBNET.5" \
    -v "$REPO/lab/telegram-mock/server.py:/server.py:ro" python:3.12-slim python /server.py > /dev/null
docker run -d --name "$NAME" --hostname "$NAME" --privileged --cgroupns=private --network "$NET" --ip "$SUBNET.51" \
    --tmpfs /run --tmpfs /run/lock -v "$NAME-docker:/var/lib/docker" -v "$NAME-containerd:/var/lib/containerd" \
    -v "$NAME-storage:/mnt/storage" "$NAME" > /dev/null
for _ in {1..30}; do on systemctl is-system-running 2> /dev/null | grep -qE "running|degraded" && break; sleep 1; done
# From a run with --keep only the images stay: its containers would start before the deploy
on rm -rf /var/lib/docker/containers /var/lib/docker/network
# Docker's own DNS needs NAT rules in there, which the Docker installed by the deploy replaces
on bash -c 'echo nameserver 1.1.1.1 > /etc/resolv.conf'
git -C "$REPO" bundle create -q "$WORK/repo.bundle" HEAD
docker cp -q "$WORK/repo.bundle" "$NAME:/srv/repo.bundle"
docker exec -u edge "$NAME" bash -c 'git -c advice.detachedHead=false clone -q /srv/repo.bundle ~/edge_server; git -C ~/edge_server rev-parse --short HEAD'
HEAD_REF=$(git -C "$REPO" rev-parse --short HEAD)
docker exec -i -u edge "$NAME" bash -c 'umask 077; cat > ~/edge_server/.telegram' << ENV
TELEGRAM_BOT_TOKEN=123456789:labmocktokenaaaaaaaaaaaaaaaaaaaaaaaa
TELEGRAM_ALLOWED_IDS=1
TELEGRAM_API_URL=http://$SUBNET.5:8081
ENV

for i in "${!CAMS[@]}"; do
    check "camera $i runs" test "$(docker inspect -f '{{.State.Running}}' "$NAME-cam$i")" = true
done

say "Old version $OLD, standard settings, cameras typed into config.yml, no .cam"
deploy "$OLD" "HA_HOST=$SUBNET.51 INSTALL_GLANCES=true GLANCES_HOSTNAME=stand-in INSTALL_HOMEASSISTANT=true \
HOMEASSISTANT_NETWORK=host HOMEASSISTANT_IMAGE=ghcr.io/home-assistant/home-assistant:2026.11.3 \
INSTALL_MQTT=true MQTT_USER=homeassistant MQTT_PASS=made-up-mqtt PXE_FIREWALL=true \
CONFIG_BACKUP_DIR=/mnt/storage/config-backup EDGE_STORAGE_DIR=/mnt/storage FRIGATE_IMAGE=$FRIGATE \
HOST_TYPE=server ENABLE_HWACCEL=false FRIGATE_DETECTOR=openvino-cpu"
{
    for i in "${!CAMS[@]}"; do
        p="${PASSWORDS[$i]//\{/\{\{}"; p="${p//\}/\}\}}"
        url="rtsp://admin:$p@$SUBNET.$((18 + i)):554"
        printf '  %s:\n    ffmpeg:\n      inputs:\n        - path: "%s/main"\n          roles: [record]\n' "${CAMS[$i]}" "$url"
        printf '        - path: "%s/sub"\n          roles: [detect]\n    detect: {width: 640, height: 480, fps: 5}\n' "$url"
    done
} > "$WORK/cameras"
docker cp -q "$WORK/cameras" "$NAME:/srv/cameras"
on sed -i '/^cameras:/r /srv/cameras' /opt/edge-server/frigate/config.yml
on docker restart frigate > /dev/null
check "five cameras give video" wait_for 5

say "Version $MID, which stopped at 'No .cam file found'"
deploy "$MID"
before=$(config_sum)
rc=0; out=$(edge "sudo ./discover-cameras.sh --sync" 2>&1) || rc=$?
check "the reported failure is reproduced" test "$rc:$(grep -c 'No .cam file' <<< "$out")" = 1:1

say "This version, $HEAD_REF"
deploy "$HEAD_REF"
check "the deploy leaves config.yml alone" test "$(config_sum)" = "$before"
check "the deploy makes no .cam" on test ! -e /opt/edge-server/.cam
check "five cameras give video" wait_for 5

say "discover-cameras.sh --sync, no .cam"
rc=0; out=$(edge "sudo ./discover-cameras.sh --sync" 2>&1) || rc=$?
printf '%s\n' "        ${out//$'\n'/$'\n'        }"
check "exit code 0" test "$rc" = 0
check "no password in the output" clean <<< "$out"
check ".cam is root-only" test "$(on stat -c '%a %U' /opt/edge-server/.cam)" = "600 root"
check ".cam has five cameras" test "$(on grep -c '^10\.' /opt/edge-server/.cam)" = 5
check "no .cam in the checkout" on test ! -e /home/edge/edge_server/.cam
check "ten placeholders in config.yml" test "$(on grep -c '{FRIGATE_CAM_' /opt/edge-server/frigate/config.yml)" = 10
check "no password in config.yml" clean < <(on cat /opt/edge-server/frigate/config.yml)
check "five cameras give video" wait_for 5

say "--sync again"
before=$(started)
edge "sudo ./discover-cameras.sh --sync" | sed 's/^/        /'
check "Frigate was not restarted" test "$(started)" = "$before"

say "The next deploy, now with a .cam"
before=$(config_sum)
deploy "$HEAD_REF"
check "config.yml unchanged" test "$(config_sum)" = "$before"
check "no password in the deploy log" clean < <(on cat /var/log/edge-server-deploy.log)
grep -iE "camera" "$WORK/deploy.log" | grep -E "WARN|config:" | sort -u | sed 's/^/        /' || true
check "five cameras give video" wait_for 5
check "all containers run" test -z "$(on docker ps -a --filter status=exited --filter status=restarting -q)"

say "A new password on one camera"
camera 0 'New#6{y}'
check "that camera stops, four go on" wait_for 4
on sed -i "s/^$SUBNET.18 .*/$SUBNET.18 admin:New#6{y}/" /opt/edge-server/.cam
edge "sudo ./discover-cameras.sh --sync" | sed 's/^/        /'
check "five cameras give video" wait_for 5
camera 0 "${PASSWORDS[0]}"

say "Back to $OLD with the config.yml backup"
# shellcheck disable=SC2016 # expands on the stand-in server
on bash -c 'cp -p "$(ls -tr /opt/edge-server/frigate/config.yml.bak.* | xargs grep -L FRIGATE_CAM_ | tail -1)" /opt/edge-server/frigate/config.yml'
deploy "$OLD"
check "five cameras give video" wait_for 5

echo
if ((failed)); then echo "$failed check(s) failed"; exit 1; fi
echo "All checks passed"
