# shellcheck shell=bash
# Optional serial console, so a headless server can be watched and logged in to from another
# computer over a serial cable (boot messages, the GRUB menu, a login prompt) when the network
# is down. Off unless asked for; asked about on a manual run when the machine has a real port.
#
#  SERIAL_CONSOLE=true|false   true installs it, false removes what this script installed,
#      empty (the default) leaves things as they are. A manual run asks when it finds a port.
#  SERIAL_CONSOLE_PORT=auto    ttyS0, ttyS1, ... or auto: the first built-in port the kernel
#      found (a 16550 UART, e.g. a COM port). USB serial adapters are not used here.
#  SERIAL_CONSOLE_BAUD=115200  9600, 19200, 38400, 57600 or 115200. Data bits 8, no parity, 1 stop.
#  SERIAL_GRUB_TIMEOUT=5       seconds the GRUB menu stays up, so it can be seen (and used) over
#      the cable. 0 leaves the GRUB timeout as it is (a hidden menu shows nothing on any screen).
#
# What it writes (each marked as ours, so only our own files are ever removed):
#  - /etc/default/grub.d/90-edge-serial.cfg   kernel console= on the screen and the serial port, and
#    GRUB's own serial terminal. Takes effect at the next boot; update-grub is run for it.
#  - serial-getty@PORT drop-in   a login prompt on the port at that fixed speed, started now.
# Raspberry Pi and other machines without GRUB: only the login prompt is installed; the kernel
# console is a line in the boot command line (see docs/serial-console.md).
#
# All four settings are saved in deploy.env, so --auto keeps them. Nothing here ever stops
# the rest of the deploy.

SERIAL_DRIVER_FILE="${SERIAL_DRIVER_FILE:-/proc/tty/driver/serial}"  # overridable for tests
GRUB_DEFAULT_DIR="${GRUB_DEFAULT_DIR:-/etc/default/grub.d}"          # overridable for tests

# The first built-in serial port the kernel found, as ttyS0 etc. Empty when there is none.
# (The driver file lists every UART slot; unused ones say "uart:unknown".)
serial_detect_port() {
    local line num
    [[ -r "$SERIAL_DRIVER_FILE" ]] || return 0
    while IFS= read -r line; do
        line="${line%$'\r'}"
        [[ "$line" =~ ^([0-9]+):\ uart:([^ ]+) ]] || continue
        num="${BASH_REMATCH[1]}"
        [[ "${BASH_REMATCH[2]}" == "unknown" ]] && continue
        echo "ttyS$num"
        return 0
    done < "$SERIAL_DRIVER_FILE"
    return 0
}

# Manual runs: ask once. Batch runs and runs where SERIAL_CONSOLE is already set do not ask.
resolve_serial_console_choice() {
    local port answer
    [[ -n "${SERIAL_CONSOLE:-}" ]] && return 0
    [[ "$BATCH_MODE" == "true" ]] && return 0
    port="${SERIAL_CONSOLE_PORT:-auto}"
    [[ "$port" == "auto" ]] && port=$(serial_detect_port)
    [[ -n "$port" ]] || return 0 # no port on this machine: nothing to ask

    echo
    echo "Serial console:"
    echo "  This machine has a serial port ($port). A serial console sends the boot messages and a"
    echo "  login prompt out of it, so you can reach the machine from another computer with a"
    echo "  USB serial adapter when the network is down. Speed ${SERIAL_CONSOLE_BAUD:-115200}, 8N1."
    echo "  It changes the kernel boot options and GRUB (the menu then waits ${SERIAL_GRUB_TIMEOUT:-5} s at boot)."
    read -rp "Enable the serial console on $port? [y/N]: " answer || answer=""
    answer="${answer%$'\r'}"
    case "${answer,,}" in
        y | yes) SERIAL_CONSOLE=true ;;
        *) SERIAL_CONSOLE=false ;;
    esac
}

# Write a file only when its content differs. Returns 0 if it wrote (changed), 1 if it was the same.
serial_write_if_changed() {
    local file="$1" content="$2"
    if [[ -f "$file" ]] && [[ "$(cat "$file")" == "$content" ]]; then
        return 1
    fi
    printf '%s\n' "$content" > "$file"
    return 0
}

serial_update_grub() {
    if command -v update-grub &> /dev/null; then
        update-grub &> /dev/null || warn "update-grub failed: the kernel console takes effect only once it succeeds"
    elif command -v grub-mkconfig &> /dev/null && [[ -d /boot/grub ]]; then
        grub-mkconfig -o /boot/grub/grub.cfg &> /dev/null || warn "grub-mkconfig failed: the kernel console takes effect only once it succeeds"
    else
        return 1
    fi
}

install_serial_console() {
    local want="${SERIAL_CONSOLE:-}" port="${SERIAL_CONSOLE_PORT:-auto}" baud="${SERIAL_CONSOLE_BAUD:-115200}"
    local timeout="${SERIAL_GRUB_TIMEOUT:-5}" dir="$SYSTEMD_DIR" grub_file="$GRUB_DEFAULT_DIR/90-edge-serial.cfg"
    local getty_dir grub_text getty_text agetty unit grub_changed=false have_grub=true unit_num

    case "$want" in
        true | false | "") ;;
        *)
            warn "SERIAL_CONSOLE must be true or false, not '$want': serial console left as it is"
            return 0
            ;;
    esac
    [[ -z "$want" ]] && return 0

    if [[ "$want" == "false" ]]; then
        remove_serial_console
        return 0
    fi

    if [[ "$port" == "auto" ]]; then
        port=$(serial_detect_port)
        if [[ -z "$port" ]]; then
            info "SERIAL_CONSOLE skipped: no built-in serial port found (USB serial adapters are not used here)"
            return 0
        fi
    fi
    # the port ends up in a systemd unit name and a GRUB line: plain names only
    if [[ ! "$port" =~ ^ttyS[0-9]+$ ]]; then
        warn "SERIAL_CONSOLE_PORT '$port' must be auto or a name like ttyS0: no serial console"
        return 0
    fi
    case "$baud" in
        9600 | 19200 | 38400 | 57600 | 115200) ;;
        *)
            warn "SERIAL_CONSOLE_BAUD '$baud' must be 9600, 19200, 38400, 57600 or 115200: no serial console"
            return 0
            ;;
    esac
    if [[ ! "$timeout" =~ ^[0-9]+$ ]]; then
        warn "SERIAL_GRUB_TIMEOUT '$timeout' is not a number of seconds: using 5"
        timeout=5
    fi
    unit_num="${port#ttyS}"
    unit="serial-getty@$port.service"
    getty_dir="$dir/$unit.d"

    info "Installing the serial console on $port at $baud baud..."

    # Kernel console and GRUB, where GRUB is used. Several console= arguments: the last one is
    # /dev/console; the screen stays a console too.
    if command -v update-grub &> /dev/null || command -v grub-mkconfig &> /dev/null; then
        mkdir -p "$GRUB_DEFAULT_DIR"
        grub_text="$PROTECT_MARK
GRUB_CMDLINE_LINUX=\"\${GRUB_CMDLINE_LINUX:+\$GRUB_CMDLINE_LINUX }console=tty0 console=$port,${baud}n8\"
GRUB_TERMINAL=\"console serial\"
GRUB_SERIAL_COMMAND=\"serial --speed=$baud --unit=$unit_num --word=8 --parity=no --stop=1\""
        if ((timeout > 0)); then
            grub_text="$grub_text
GRUB_TIMEOUT_STYLE=menu
GRUB_TIMEOUT=$timeout"
        fi
        if serial_write_if_changed "$grub_file" "$grub_text"; then
            grub_changed=true
        fi
        if [[ "$grub_changed" == "true" ]]; then
            if serial_update_grub; then
                info "GRUB updated: kernel console and GRUB menu on $port at the next boot"
            else
                warn "Could not run update-grub: the kernel console is not set yet"
            fi
        fi
    else
        have_grub=false
        info "No GRUB here: the kernel console is not set (a login prompt is still installed; see docs/serial-console.md)"
    fi

    # The login prompt, at a fixed speed so it matches the other end from the first second
    # (the kernel's own default for the port is 9600 until the next boot).
    agetty=$(command -v agetty 2> /dev/null || echo /sbin/agetty)
    mkdir -p "$getty_dir"
    getty_text="$PROTECT_MARK
[Service]
ExecStart=
ExecStart=-$agetty -o '-p -- \\u' --noreset --noclear $baud - \${TERM}"
    serial_write_if_changed "$getty_dir/edge-serial.conf" "$getty_text" || true
    systemctl daemon-reload &> /dev/null || true
    systemctl enable "$unit" &> /dev/null || warn "Could not enable $unit"
    # restart, not start: picks up a changed speed
    if systemctl restart "$unit" &> /dev/null; then
        if [[ "$have_grub" == "true" ]]; then
            success "Serial console installed: login prompt on $port now at $baud baud; boot messages and the GRUB menu after the next reboot"
        else
            success "Serial login prompt installed on $port at $baud baud (no GRUB: kernel console not set)"
        fi
    else
        warn "Serial console installed, but $unit did not start: see 'journalctl -u $unit'"
    fi
}

# SERIAL_CONSOLE=false: take away only what we put there.
remove_serial_console() {
    local dir="$SYSTEMD_DIR" grub_file="$GRUB_DEFAULT_DIR/90-edge-serial.cfg" file removed=false
    for file in "$dir"/serial-getty@*.service.d/edge-serial.conf; do
        [[ -f "$file" ]] || continue
        grep -qF "$PROTECT_MARK" "$file" || continue
        local unit_dir unit
        unit_dir=$(dirname "$file")
        unit=$(basename "$unit_dir")
        unit="${unit%.d}"
        systemctl disable --now "$unit" &> /dev/null || true
        rm -f "$file"
        rmdir "$unit_dir" 2> /dev/null || true
        removed=true
    done
    if [[ -f "$grub_file" ]] && grep -qF "$PROTECT_MARK" "$grub_file"; then
        rm -f "$grub_file"
        serial_update_grub || true
        removed=true
    fi
    if [[ "$removed" == "true" ]]; then
        systemctl daemon-reload &> /dev/null || true
        info "Serial console switched off (SERIAL_CONSOLE is false); the kernel console is gone after the next reboot"
    fi
}
