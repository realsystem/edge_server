# shellcheck shell=bash
# What Frigate is told to do: hardware decoding, the object detector, which objects are tracked
# and how long recordings are kept. The choices are made here (asked on a manual run, taken from
# the environment or detected on a batch run); tools/frigate_config.py writes them into
# config.yml, a new one or the one that already holds the cameras.
#
#   ENABLE_HWACCEL      auto (default) | true | false     VA-API decoding on the Intel GPU
#   FRIGATE_DETECTOR    auto (default) | openvino-gpu | openvino-cpu | cpu   (openvino = openvino-gpu)
#   FRIGATE_OBJECTS     people (default) | common | all | a comma separated list of labels
#   FRIGATE_RECORD_MODE motion (default) | continuous (24/7)
#   FRIGATE_RECORD_DAYS days to keep that footage, default 14
#   FRIGATE_ALERT_DAYS  days to keep alert and detection clips, default 10
#   FRIGATE_CONFIG_MERGE=false  leave an existing config.yml alone (the new one goes to config.yml.new)

FRIGATE_GB_PER_CAMERA_HOUR="${FRIGATE_GB_PER_CAMERA_HOUR:-2.5}" # one 2560x1920 stream, 24/7

# One timestamped backup of config.yml per run, taken before the first change of the run, so the
# file you get back is the one you started with (camera discovery uses the same name).
frigate_backup_once() {
    local cfg="$1" bak
    [[ -f "$cfg" ]] || return 0
    FRIGATE_BACKUP_STAMP="${FRIGATE_BACKUP_STAMP:-$(date +%Y%m%d%H%M%S)}"
    export FRIGATE_BACKUP_STAMP
    bak="${cfg}.bak.${FRIGATE_BACKUP_STAMP}"
    [[ -e "$bak" ]] || cp -p "$cfg" "$bak"
}

# What the graphics device is: "intel", "other" (any other vendor, or not told) or "none".
frigate_gpu_kind() {
    local file vendor=""
    [[ -e "$DRI_DEVICE" ]] || {
        echo none
        return 0
    }
    file="${DRI_VENDOR_FILE:-/sys/class/drm/$(basename "$DRI_DEVICE")/device/vendor}"
    vendor=$({ tr -d '[:space:]' < "$file"; } 2> /dev/null) || vendor=""
    if [[ "${vendor#0x}" == "8086" ]]; then echo intel; else echo other; fi
}

# VA-API decoding can work: an Intel GPU, and `vainfo` (when installed) agrees.
frigate_vaapi_works() {
    [[ -e "$DRI_DEVICE" ]] || return 1
    if command -v vainfo > /dev/null 2>&1; then
        vainfo --display drm --device "$DRI_DEVICE" > /dev/null 2>&1
        return
    fi
    [[ "$(frigate_gpu_kind)" == "intel" ]]
}

# The detector auto picks: the Intel GPU, else OpenVINO on the CPU (x86), else Frigate's own.
frigate_auto_detector() {
    if [[ "$(frigate_gpu_kind)" == "intel" ]]; then
        echo openvino-gpu
    elif [[ "$(uname -m 2> /dev/null)" == "x86_64" ]]; then
        echo openvino-cpu
    else
        echo cpu
    fi
}

# Turn the settings (or their defaults) into HWACCEL_ACTIVE, DETECTOR_ACTIVE, FRIGATE_OBJECTS_ACTIVE,
# RECORD_MODE_ACTIVE, RECORD_DAYS_ACTIVE and ALERT_DAYS_ACTIVE, and say what was chosen. Asks
# nothing: the questions are in resolve_frigate_choices.
frigate_effective() {
    local hw="${ENABLE_HWACCEL:-auto}" det="${FRIGATE_DETECTOR:-auto}"
    case "$hw" in
        true | false) ;;
        auto | "") hw=auto ;;
        *)
            warn "ENABLE_HWACCEL=$hw is not auto, true or false - using auto"
            hw=auto
            ;;
    esac
    if [[ "$hw" == "auto" ]]; then
        if frigate_vaapi_works; then
            HWACCEL_ACTIVE=true
            info "Hardware decoding: on (auto: the GPU supports VA-API; ENABLE_HWACCEL=false turns it off)"
        else
            HWACCEL_ACTIVE=false
            info "Hardware decoding: off (auto: no GPU with working VA-API found; ENABLE_HWACCEL=true forces it)"
        fi
    elif [[ "$hw" == "true" ]]; then
        if [[ -e "$DRI_DEVICE" ]]; then
            HWACCEL_ACTIVE=true
            info "Hardware decoding: on (ENABLE_HWACCEL=true)"
        else
            HWACCEL_ACTIVE=false
            warn "ENABLE_HWACCEL=true but no /dev/dri/renderD128 - using software decoding"
        fi
    else
        HWACCEL_ACTIVE=false
        info "Hardware decoding: off (ENABLE_HWACCEL=false)"
    fi

    case "$det" in
        auto | "")
            DETECTOR_ACTIVE=$(frigate_auto_detector)
            info "Object detector: $DETECTOR_ACTIVE (auto; FRIGATE_DETECTOR=cpu|openvino-gpu|openvino-cpu changes it)"
            ;;
        openvino) DETECTOR_ACTIVE=openvino-gpu ;;
        cpu | openvino-gpu | openvino-cpu) DETECTOR_ACTIVE="$det" ;;
        *)
            warn "FRIGATE_DETECTOR=$det is not auto, cpu, openvino-gpu or openvino-cpu - using auto"
            DETECTOR_ACTIVE=$(frigate_auto_detector)
            ;;
    esac
    if [[ "$DETECTOR_ACTIVE" == "openvino-gpu" && ! -e "$DRI_DEVICE" ]]; then
        warn "FRIGATE_DETECTOR=${det} but no /dev/dri/renderD128 - using the cpu detector"
        DETECTOR_ACTIVE=cpu
    fi
    [[ "$det" == "auto" || "$det" == "" ]] || info "Object detector: $DETECTOR_ACTIVE (FRIGATE_DETECTOR=$det)"

    FRIGATE_OBJECTS_ACTIVE="${FRIGATE_OBJECTS:-people}"
    RECORD_MODE_ACTIVE="${FRIGATE_RECORD_MODE:-motion}"
    case "$RECORD_MODE_ACTIVE" in
        motion | continuous) ;;
        24/7 | 24x7) RECORD_MODE_ACTIVE=continuous ;;
        *)
            warn "FRIGATE_RECORD_MODE=$RECORD_MODE_ACTIVE is not motion or continuous - using motion"
            RECORD_MODE_ACTIVE=motion
            ;;
    esac
    RECORD_DAYS_ACTIVE="${FRIGATE_RECORD_DAYS:-14}"
    ALERT_DAYS_ACTIVE="${FRIGATE_ALERT_DAYS:-10}"
    if [[ ! "$RECORD_DAYS_ACTIVE" =~ ^[0-9]{1,4}$ ]]; then
        warn "FRIGATE_RECORD_DAYS=$RECORD_DAYS_ACTIVE is not a number of days - using 14"
        RECORD_DAYS_ACTIVE=14
    fi
    if [[ ! "$ALERT_DAYS_ACTIVE" =~ ^[0-9]{1,4}$ ]]; then
        warn "FRIGATE_ALERT_DAYS=$ALERT_DAYS_ACTIVE is not a number of days - using 10"
        ALERT_DAYS_ACTIVE=10
    fi
    info "Tracking: $FRIGATE_OBJECTS_ACTIVE; recording: $RECORD_MODE_ACTIVE for $RECORD_DAYS_ACTIVE days, alerts $ALERT_DAYS_ACTIVE days"
}

#-------------------------------------------------------------------------------
# How much disk the recordings need
#-------------------------------------------------------------------------------

# Cameras with their own "IP user:pass" line in the .cam file
frigate_camera_count() {
    local candidate
    for candidate in "${CAM_CREDENTIALS_FILE:-}" "${EDGE_SCRIPT_DIR:-.}/.cam" "$APP_DIR/.cam"; do
        if [[ -n "$candidate" && -f "$candidate" ]]; then
            grep -cE '^[[:space:]]*[0-9]+(\.[0-9]+){3}[[:space:]]' "$candidate" || true
            return 0
        fi
    done
    echo 0
}

# Size in GB of the disk the recordings will be on (empty when unknown)
frigate_storage_gb() {
    local dir="$STORAGE_MOUNT" dev size=""
    if mountpoint -q "$STORAGE_MOUNT" 2> /dev/null; then
        size=$(df -BG --output=size "$STORAGE_MOUNT" 2> /dev/null | awk 'NR==2 {gsub("G",""); print $1}')
    elif [[ -n "${EXTERNAL_DRIVE_UUID:-}" ]] && dev=$(blkid -U "$EXTERNAL_DRIVE_UUID" 2> /dev/null); then
        size=$(lsblk -bndo SIZE "$dev" 2> /dev/null | awk 'NR==1 {printf "%d", $1/1000000000}')
    else
        while [[ ! -d "$dir" && "$dir" != "/" ]]; do dir=$(dirname "$dir"); done
        size=$(df -BG --output=size "$dir" 2> /dev/null | awk 'NR==2 {gsub("G",""); print $1}')
    fi
    [[ "$size" =~ ^[0-9]+$ ]] && echo "$size"
    return 0
}

# One line: what 24/7 recording costs and how long the disk holds it. Sets RECORD_FIT_DAYS.
frigate_disk_estimate() {
    local cams cap per_day
    cams=$(frigate_camera_count)
    cap=$(frigate_storage_gb) || cap=""
    RECORD_FIT_DAYS=""
    local n="$cams" who="$cams camera(s)"
    if [[ "$cams" -lt 1 ]]; then
        n=1
        who="one camera"
    fi
    per_day=$(awk -v n="$n" -v r="$FRIGATE_GB_PER_CAMERA_HOUR" 'BEGIN {printf "%d", n*r*24}')
    if [[ -n "$cap" && "$per_day" -gt 0 ]]; then
        RECORD_FIT_DAYS=$(awk -v c="$cap" -v d="$per_day" 'BEGIN {printf "%.1f", c/d}')
        echo "24/7 recording takes about ${per_day} GB a day for ${who} (about ${FRIGATE_GB_PER_CAMERA_HOUR} GB an hour each at 2560x1920); this disk (${cap} GB) holds about ${RECORD_FIT_DAYS} days of it"
    else
        echo "24/7 recording takes about ${per_day} GB a day for ${who} (about ${FRIGATE_GB_PER_CAMERA_HOUR} GB an hour each at 2560x1920)"
    fi
}

# Warn when 24/7 for the chosen days cannot fit.
frigate_disk_warning() {
    [[ "${RECORD_MODE_ACTIVE:-motion}" == "continuous" ]] || return 0
    local line
    line=$(frigate_disk_estimate)
    if [[ -n "$RECORD_FIT_DAYS" ]] && awk -v f="$RECORD_FIT_DAYS" -v d="$RECORD_DAYS_ACTIVE" 'BEGIN {exit !(f < d)}'; then
        warn "Recording 24/7 for $RECORD_DAYS_ACTIVE days will not fit: $line. Frigate deletes the oldest recordings first"
    else
        info "$line"
    fi
}

#-------------------------------------------------------------------------------
# Questions (manual runs only; every answer has an environment variable for batch runs)
#-------------------------------------------------------------------------------

resolve_frigate_choices() {
    local answer detected
    if [[ "$BATCH_MODE" != "true" ]]; then
        if [[ -z "${FRIGATE_DETECTOR:-}" ]]; then
            detected=$(frigate_auto_detector)
            echo
            echo "Object detector (what finds people and animals in the video):"
            echo "  auto          pick the best for this machine: $detected"
            echo "  openvino-gpu  Intel graphics, fastest   openvino-cpu  any x86 processor   cpu  Frigate's own, slowest"
            read -rp "Object detector [auto]: " answer || answer=""
            FRIGATE_DETECTOR="${answer:-auto}"
        fi
        if [[ -z "${FRIGATE_OBJECTS:-}" ]]; then
            echo
            echo "What should Frigate detect?"
            echo "  1) people only"
            echo "  2) people + vehicles + animals (person, car, motorcycle, bicycle, bus, dog, cat, horse, cow, sheep, bird, bear)"
            echo "  3) everything the model knows (discovery mode: many more alerts)"
            echo "  4) a list you type"
            read -rp "Choice [1]: " answer || answer=""
            case "${answer:-1}" in
                2) FRIGATE_OBJECTS=common ;;
                3) FRIGATE_OBJECTS=all ;;
                4)
                    read -rp "Labels, comma separated (e.g. person,dog,truck): " answer || answer=""
                    FRIGATE_OBJECTS="${answer:-person}"
                    ;;
                *) FRIGATE_OBJECTS=people ;;
            esac
        fi
        if [[ -z "${FRIGATE_RECORD_MODE:-}" ]]; then
            echo
            echo "Recordings:"
            echo "  1) motion only: keep the footage where something moved"
            echo "  2) 24/7: keep everything"
            echo "  $(frigate_disk_estimate)"
            read -rp "Choice [1]: " answer || answer=""
            case "${answer:-1}" in
                2) FRIGATE_RECORD_MODE=continuous ;;
                *) FRIGATE_RECORD_MODE=motion ;;
            esac
            if [[ -z "${FRIGATE_RECORD_DAYS:-}" ]]; then
                read -rp "Days to keep that footage [14]: " answer || answer=""
                FRIGATE_RECORD_DAYS="${answer:-14}"
            fi
            if [[ -z "${FRIGATE_ALERT_DAYS:-}" ]]; then
                read -rp "Days to keep alerts and detections [10]: " answer || answer=""
                FRIGATE_ALERT_DAYS="${answer:-10}"
            fi
        fi
    fi
    frigate_effective
    frigate_disk_warning
}

#-------------------------------------------------------------------------------
# Writing the choices into config.yml
#-------------------------------------------------------------------------------

# The model's label map, read from the Frigate image, for custom object lists and "everything".
# Prints a file name, or nothing when it cannot be read (no image, no network).
frigate_labelmap() {
    local path=/openvino-model/coco_91cl_bkgr.txt out
    [[ "$DETECTOR_ACTIVE" == "cpu" ]] && path=/labelmap.txt
    case "$FRIGATE_OBJECTS_ACTIVE" in people | person | common) return 0 ;; esac
    command -v docker > /dev/null 2>&1 || return 0
    out=$(mktemp)
    if docker run --rm --entrypoint cat "$FRIGATE_IMAGE" "$path" > "$out" 2> /dev/null && [[ -s "$out" ]]; then
        echo "$out"
    else
        rm -f "$out"
    fi
}

# A string for config.yml: quoted for YAML, braces doubled because Frigate reads {NAME} as a variable
frigate_yaml_string() {
    local s="$1" q="'"
    s="${s//"{"/"{{"}"
    s="${s//"}"/"}}"}"
    printf "'%s'" "${s//$q/$q$q}"
}

# frigate_apply_settings IN OUT: write IN with the settings applied to OUT. Returns 0 when OUT is
# complete (FRIGATE_SETTINGS_CHANGED says what changed, empty when nothing did), 1 when it could
# not be made (a warning says why).
frigate_apply_settings() {
    local in="$1" out="$2" tool="${EDGE_SCRIPT_DIR:-.}/tools/frigate_config.py" labelmap line rc=0 output
    FRIGATE_SETTINGS_CHANGED=""
    if [[ ! -f "$tool" ]] || ! command -v python3 > /dev/null 2>&1; then
        warn "tools/frigate_config.py or python3 missing - Frigate settings (detector, objects, retention) not written"
        return 1
    fi
    labelmap=$(frigate_labelmap) || labelmap=""
    local -a args=(
        --config "$in" --output "$out"
        --hwaccel "$HWACCEL_ACTIVE" --detector "$DETECTOR_ACTIVE"
        --objects "$FRIGATE_OBJECTS_ACTIVE" --record-mode "$RECORD_MODE_ACTIVE"
        --record-days "$RECORD_DAYS_ACTIVE" --alert-days "$ALERT_DAYS_ACTIVE"
    )
    [[ -z "$labelmap" ]] || args+=(--labelmap "$labelmap")
    # The broker's login, by environment (never an argument). Accounts from host/mqtt-user.sh are
    # somebody's own choice for Frigate and stay.
    local -x EDGE_MQTT_USER="" EDGE_MQTT_PASS="" EDGE_MQTT_OTHERS=""
    if [[ "${INSTALL_MQTT:-false}" == "true" && -n "${MQTT_PASS:-}" ]]; then
        EDGE_MQTT_USER="$MQTT_USER"
        EDGE_MQTT_PASS="$MQTT_PASS"
        EDGE_MQTT_OTHERS=$(cut -d: -f1 "$APP_DIR/mqtt-users" 2> /dev/null) || EDGE_MQTT_OTHERS=""
    fi
    output=$(python3 "$tool" "${args[@]}" 2>&1) || rc=$?
    [[ -z "$labelmap" ]] || rm -f "$labelmap"
    while IFS= read -r line; do
        case "$line" in
            "WARN: "*) warn "${line#WARN: }" ;;
            "changed: "*) FRIGATE_SETTINGS_CHANGED="${line#changed: }" ;;
            unchanged | "") ;;
            *) [[ "$rc" -eq 0 ]] || warn "Frigate settings: $line" ;;
        esac
    done <<< "$output"
    if [[ "$rc" -ne 0 ]]; then
        warn "Frigate settings were not applied (the helper refused: see above)"
        return 1
    fi
    [[ -f "$out" ]] || cp -p "$in" "$out"
    return 0
}

# Ask Frigate itself whether it accepts a config. 0 = accepted, or cannot be told here.
frigate_accepts() {
    local file="$1" scratch
    command -v docker > /dev/null 2>&1 || return 0
    docker image inspect "$FRIGATE_IMAGE" > /dev/null 2>&1 || docker pull -q "$FRIGATE_IMAGE" > /dev/null 2>&1 || return 0
    scratch=$(mktemp)
    cp "$file" "$scratch"
    docker run --rm -v "$scratch:/config/config.yml" --entrypoint python3 "$FRIGATE_IMAGE" \
        -u -m frigate --validate-config > /dev/null 2>&1
    local rc=$?
    rm -f "$scratch"
    return "$rc"
}

# For one day (#99, #100) discover-cameras.sh --sync kept the camera passwords in files of their
# own, with {FRIGATE_CAM_<ip>} in the config. Put them back where Frigate has them: in the config.
restore_camera_passwords() {
    local cfg="$1" dir="$APP_DIR/frigate-secrets"
    if grep -q '{FRIGATE_CAM_' "$cfg"; then
        python3 - "$cfg" "$dir" << 'PY' || fatal "Could not put the camera passwords back into $cfg (nothing changed). Restore a config.yml.bak.* next to it, then deploy again"
import json, os, re, sys

cfg, folder = sys.argv[1:]

def value(match):
    quote, before, name = match.groups()
    with open(os.path.join(folder, name)) as f:
        text = f.read().replace("{", "{{").replace("}", "}}")  # Frigate's escape for braces
    if quote == '"':
        text = json.dumps(text, ensure_ascii=False)[1:-1]
    elif quote == "'":
        text = text.replace("'", "''")
    return quote + before + text

with open(cfg) as f:
    old = f.read()
new = re.sub(r"""(["']?)(rtsp://(?:[^\s{]|\{\{)*)\{(FRIGATE_CAM_\w+)\}""", value, old)
if "{FRIGATE_CAM_" in new:
    sys.exit("a placeholder is left")
tmp = cfg + ".tmp"
with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
    f.write(new)
os.replace(tmp, cfg)
PY
        info "Camera passwords are back in $cfg"
        if head -n 1 "$APP_DIR/.cam" 2> /dev/null | grep -q '^# Camera logins, one per line'; then
            info "$APP_DIR/.cam was made by discover-cameras.sh --sync and is not needed any more: you can delete it"
        fi
    fi
    if [[ -d "$dir" ]]; then
        rm -f "$dir"/FRIGATE_CAM_*
        rmdir "$dir" 2> /dev/null || true
    fi
}

# A config that holds cameras: set the owned settings in it. The candidate is checked with
# Frigate's own validator before it replaces anything; a rejected one is left as config.yml.new.
merge_frigate_settings() {
    local cfg="$1" cand="${1}.merge"
    if [[ "$FRIGATE_CONFIG_MERGE" == "false" ]]; then
        info "FRIGATE_CONFIG_MERGE=false: detector, objects and retention in $cfg left as they are"
        return 0
    fi
    rm -f "$cand"
    frigate_apply_settings "$cfg" "$cand" || {
        rm -f "$cand"
        return 0
    }
    if [[ -z "$FRIGATE_SETTINGS_CHANGED" ]]; then
        rm -f "$cand"
        info "Frigate settings in $cfg already match"
        return 0
    fi
    if ! frigate_accepts "$cand" && frigate_accepts "$cfg"; then
        mv "$cand" "${cfg}.new"
        warn "Frigate rejects the updated settings (${FRIGATE_SETTINGS_CHANGED}): $cfg left as it was, the proposal is in ${cfg}.new"
        return 0
    fi
    frigate_backup_once "$cfg"
    cat "$cand" > "$cfg" # keeps owner and permissions
    rm -f "$cand"
    info "Updated Frigate settings in $cfg (${FRIGATE_SETTINGS_CHANGED}); cameras untouched, backup ${cfg}.bak.${FRIGATE_BACKUP_STAMP}"
}
