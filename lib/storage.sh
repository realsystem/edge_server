# shellcheck shell=bash
# Where Frigate keeps its recordings: an external drive (fstab entry and mount), or on
# OpenMediaVault a folder on a file system OMV mounts (lib/platform.sh).
#
# The drive is one that already has a file system (EXTERNAL_DRIVE_UUID), or one the deploy
# formats itself when told to, twice (EXTERNAL_DRIVE_DEVICE + FORMAT_EXTERNAL_DRIVE, see
# config.sh): external_drive_plan decides and refuses (called from preflight_checks, before any
# change), format_external_drive does it (called from configure_storage).

readonly DRIVE_LABEL="nvr-storage"  # the label initial-setup.sh uses too

# /dev/sdb -> /dev/sdb1, /dev/nvme0n1 -> /dev/nvme0n1p1
drive_partition() {
    if [[ "$1" =~ [0-9]$ ]]; then echo "${1}p1"; else echo "${1}1"; fi
}

# Decide what the two format settings ask for. Sets DRIVE_PLAN to "format", "ready" (a drive
# this deploy prepared earlier: EXTERNAL_DRIVE_UUID is taken from it) or "" (nothing to do).
# Anything unsafe stops the deploy with the reason; nothing is changed here.
external_drive_plan() {
    local dev="$EXTERNAL_DRIVE_DEVICE" confirm="$FORMAT_EXTERNAL_DRIVE" name kind line uuid=""
    local mounted root_src root_disks found existing
    DRIVE_PLAN=""
    [[ -n "$dev" || -n "$confirm" ]] || return 0
    if platform_is_omv; then
        warn "EXTERNAL_DRIVE_DEVICE and FORMAT_EXTERNAL_DRIVE are ignored on OpenMediaVault: format the drive in its web UI"
        return 0
    fi
    [[ -n "$dev" ]] || fatal "FORMAT_EXTERNAL_DRIVE is set but EXTERNAL_DRIVE_DEVICE is not: nothing was formatted"
    if [[ ! "$dev" =~ ^/dev/(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme[0-9]+n[0-9]+)$ ]]; then
        fatal "EXTERNAL_DRIVE_DEVICE '$dev' must be a whole disk such as /dev/sdb or /dev/nvme1n1 (not a partition or a link)"
    fi
    kind=$(lsblk -ndo TYPE "$dev" 2> /dev/null) || kind=""
    [[ "$kind" == "disk" ]] || fatal "EXTERNAL_DRIVE_DEVICE $dev is not a disk on this machine (lsblk says '${kind:-nothing}')"

    # A drive this deploy prepared before: use it, never format it again (re-running is safe)
    found=$(lsblk -nro LABEL,UUID "$dev" 2> /dev/null | awk -v l="$DRIVE_LABEL" '$1 == l && $2 != "" {print $2; exit}') || found=""
    if [[ -n "$found" ]]; then
        if [[ -n "$EXTERNAL_DRIVE_UUID" && "$EXTERNAL_DRIVE_UUID" != "$found" ]]; then
            fatal "$dev already holds the drive $found but EXTERNAL_DRIVE_UUID is $EXTERNAL_DRIVE_UUID: fix one of them"
        fi
        EXTERNAL_DRIVE_UUID="$found"
        DRIVE_PLAN="ready"
        info "$dev is already prepared (label $DRIVE_LABEL, UUID $found): not formatting it again"
        return 0
    fi

    if [[ -z "$confirm" ]]; then
        warn "EXTERNAL_DRIVE_DEVICE=$dev is set without FORMAT_EXTERNAL_DRIVE: nothing is formatted (to mount a drive that already has a file system, give EXTERNAL_DRIVE_UUID)"
        return 0
    fi
    [[ "$confirm" == "yes-erase-$dev" ]] \
        || fatal "FORMAT_EXTERNAL_DRIVE must be exactly yes-erase-$dev to erase $dev (got '$confirm'): nothing was formatted"

    # Never a disk that is in use, and never the system disk
    mounted=$(lsblk -nro MOUNTPOINT "$dev" 2> /dev/null | awk 'NF' | head -n 1) || mounted=""
    root_src=$(findmnt -no SOURCE / 2> /dev/null | head -n 1) || root_src=""
    root_disks=""
    [[ -z "$root_src" ]] || root_disks=$(lsblk -nsro NAME,TYPE "$root_src" 2> /dev/null | awk '$2 == "disk" {print "/dev/" $1}') || root_disks=""
    for name in $root_disks; do
        [[ "$name" != "$dev" ]] || fatal "$dev is the system disk (it holds /): refusing to format it"
    done
    [[ -z "$mounted" ]] || fatal "$dev (or a partition of it) is in use at $mounted: unmount it first. Nothing was formatted"

    # Never over data, unless that was said too
    existing=$(lsblk -nro FSTYPE "$dev" 2> /dev/null | awk 'NF {print; exit}') || existing=""
    line=$(lsblk -ndo PTTYPE "$dev" 2> /dev/null | awk 'NF {print; exit}') || line=""
    if [[ -n "$existing" || -n "$line" ]]; then
        if [[ "$EXTERNAL_DRIVE_ERASE_EXISTING" != "true" ]]; then
            fatal "$dev already has data (${existing:+file system $existing}${existing:+${line:+, }}${line:+partition table $line}): refusing. Set EXTERNAL_DRIVE_ERASE_EXISTING=true to erase that too, or mount it with EXTERNAL_DRIVE_UUID"
        fi
        warn "$dev has ${existing:+file system $existing }${line:+partition table $line }and EXTERNAL_DRIVE_ERASE_EXISTING=true: it will be erased"
    fi

    # A drive that EXTERNAL_DRIVE_UUID already points at would no longer be the recordings drive
    if [[ -n "$EXTERNAL_DRIVE_UUID" ]]; then
        if blkid -U "$EXTERNAL_DRIVE_UUID" &> /dev/null; then
            fatal "EXTERNAL_DRIVE_UUID $EXTERNAL_DRIVE_UUID is a drive that exists: formatting $dev as well would be ambiguous. Unset one"
        fi
        warn "EXTERNAL_DRIVE_UUID $EXTERNAL_DRIVE_UUID is not on this machine: it is replaced by the new drive's UUID"
    fi

    # Mounting over a folder that already holds recordings would hide them
    if ! mountpoint -q "$STORAGE_MOUNT" 2> /dev/null; then
        uuid=$(find "$STORAGE_MOUNT" -mindepth 1 -type f -print -quit 2> /dev/null) || uuid=""
        if [[ -n "$uuid" ]]; then
            fatal "$STORAGE_MOUNT already holds files on the system disk; the new drive would hide them. Mount it on another folder (EDGE_STORAGE_DIR=/mnt/recordings STORAGE_MIGRATE=true moves the recordings across), or move them first"
        fi
    fi
    DRIVE_PLAN="format"
}

# Partition and format the drive external_drive_plan approved; EXTERNAL_DRIVE_UUID becomes the new
# file system's UUID. The confirmation is not kept anywhere: a later run finds the label and skips.
format_external_drive() {
    external_drive_plan  # again: the machine may have changed since the pre-flight checks
    [[ "$DRIVE_PLAN" == "format" ]] || return 0
    local dev="$EXTERNAL_DRIVE_DEVICE" part uuid="" tries
    part=$(drive_partition "$dev")

    warn "Erasing $dev and formatting it as ext4 (label $DRIVE_LABEL)..."
    wipefs -a "$dev" &> /dev/null || fatal "Could not clear the old signatures on $dev"
    parted "$dev" --script mklabel gpt mkpart primary ext4 0% 100% || fatal "Could not partition $dev"
    udevadm settle &> /dev/null || true
    partprobe "$dev" &> /dev/null || true
    for tries in 1 2 3 4 5 6 7 8 9 10; do
        [[ "$(lsblk -ndo TYPE "$part" 2> /dev/null)" == "part" ]] && break
        [[ "$tries" -lt 10 ]] || fatal "The new partition $part did not appear"
        sleep 1
    done
    mkfs.ext4 -q -L "$DRIVE_LABEL" "$part" || fatal "Could not format $part"
    udevadm settle &> /dev/null || true  # so blkid -U finds the new UUID right away
    uuid=$(blkid -s UUID -o value "$part" 2> /dev/null) || uuid=""
    [[ -n "$uuid" ]] || fatal "Formatted $part but could not read its UUID"
    EXTERNAL_DRIVE_UUID="$uuid"
    success "Formatted $part: UUID $uuid"
}

configure_storage() {
    info "Configuring external storage..."

    # Create mount point
    mkdir -p "$STORAGE_MOUNT"

    if platform_is_omv; then
        # OMV mounts its drives and owns /etc/fstab: no entry, no mount, no formatting here
        mkdir -p "$STORAGE_MOUNT/frigate/recordings" "$STORAGE_MOUNT/frigate/clips"
        info "OpenMediaVault: drive mounts and /etc/fstab left to OMV"
        success "Storage at $STORAGE_MOUNT"
        return 0
    fi

    format_external_drive

    if [[ -z "$EXTERNAL_DRIVE_UUID" ]]; then
        # Often the drive is already mounted there (an fstab entry from an earlier deploy or made
        # by hand): then there is nothing to warn about, only to say where the recordings go.
        local mounted
        mounted=$(findmnt -rno SOURCE,SIZE,AVAIL "$STORAGE_MOUNT" 2> /dev/null | head -n 1) || mounted=""
        if [[ -n "$mounted" ]]; then
            local source size avail
            IFS=" " read -r source size avail <<< "$mounted" # the script sets IFS to newline and tab
            mkdir -p "$STORAGE_MOUNT/frigate/recordings" "$STORAGE_MOUNT/frigate/clips"
            info "Recordings go to $STORAGE_MOUNT: $source is already mounted there ($avail free of $size); no drive UUID needed"
            return 0
        fi
        warn "No external drive UUID specified and nothing is mounted at $STORAGE_MOUNT - skipping storage configuration"
        warn "Video recording will use the system disk at $STORAGE_MOUNT"
        return 0
    fi

    # Verify the UUID exists
    if ! blkid -U "$EXTERNAL_DRIVE_UUID" &> /dev/null; then
        warn "Drive with UUID $EXTERNAL_DRIVE_UUID not found - skipping fstab entry"
        return 0
    fi

    # Add fstab entry if not present
    # A drive this deploy formatted does not need access times written on every read
    local mount_opts="defaults,nofail,x-systemd.device-timeout=10s,x-systemd.mount-timeout=10s"
    [[ -z "$DRIVE_PLAN" ]] || mount_opts="defaults,noatime,nofail,x-systemd.device-timeout=10s,x-systemd.mount-timeout=10s"
    local fstab_entry="UUID=${EXTERNAL_DRIVE_UUID} ${STORAGE_MOUNT} auto ${mount_opts} 0 2"

    if grep -q "UUID=${EXTERNAL_DRIVE_UUID}" "$FSTAB_FILE"; then
        info "fstab entry already exists for UUID ${EXTERNAL_DRIVE_UUID}"
    else
        info "Adding fstab entry..."
        echo "# External storage for Frigate NVR" >> "$FSTAB_FILE"
        echo "$fstab_entry" >> "$FSTAB_FILE"
    fi

    # Mount if not already mounted
    if ! mountpoint -q "$STORAGE_MOUNT"; then
        mount "$STORAGE_MOUNT" || warn "Could not mount $STORAGE_MOUNT - will retry on reboot"
    fi

    # Create Frigate directories
    mkdir -p "$STORAGE_MOUNT/frigate/recordings"
    mkdir -p "$STORAGE_MOUNT/frigate/clips"

    success "Storage configured at $STORAGE_MOUNT"
}
