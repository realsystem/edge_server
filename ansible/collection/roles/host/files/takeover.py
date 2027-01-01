"""Taking over an installation made by hand: what would the role change that somebody chose?

Input on standard input, JSON: app_dir, settings {NAME: value}, containers [names] and telegram [names] as
the role would set them. Compares them with deploy.env and .telegram of the last run by hand. Prints one line per
difference; values only of settings that are not secret. Exit 0 always: the caller decides.
"""

import json
import os
import re
import subprocess
import sys

SECRET = {"MQTT_PASS", "VICTRON_KEY"}
# Unset here means "find out" or "whatever this version ships": no choice to preserve
SKIP_IF_EMPTY = {
    "HOST_TYPE", "TIMEZONE", "FRIGATE_IMAGE", "PROCESSOR_IMAGE", "ENABLE_HWACCEL",
    "FRIGATE_DETECTOR", "GLANCES_HOSTNAME", "REDEPLOY_ENABLED",
}  # fmt: skip
# Decided elsewhere: whether a component goes needs its own confirmation, and the role writes its own file
OWN = {"INSTALL_FRIGATE", "INSTALL_MQTT", "INSTALL_HOMEASSISTANT", "INSTALL_TELEGRAM_BOT", "INSTALL_GLANCES", "HEARTBEAT_URL_FILE"}
# What an empty value in deploy.env stood for
MEANT = {"FRIGATE_OBJECTS": "people", "FRIGATE_RECORD_MODE": "motion", "FRIGATE_RECORD_DAYS": "14", "FRIGATE_ALERT_DAYS": "10"}

q = json.load(sys.stdin)
saved_file = os.path.join(q["app_dir"], "deploy.env")
if os.path.exists(saved_file):
    names = sorted(set(q["settings"]) - OWN)
    script = 'source "$1" || exit 1; shift; for n; do if [[ -v $n ]]; then printf "%s=%s\\0" "$n" "${!n}"; fi; done'
    r = subprocess.run(["/bin/bash", "-c", script, "-", saved_file, *names], capture_output=True, env={"PATH": "/usr/bin:/bin"})
    if r.returncode:
        sys.exit(f"cannot read {saved_file}")
    saved = dict(x.split("=", 1) for x in r.stdout.decode().split("\0") if x)
    for name in names:
        new = str(q["settings"][name])
        old = saved.get(name, "") or MEANT.get(name, "")
        if name == "FIREWALL_ALLOW":
            gone = {re.sub("/tcp$", "", e) for e in old.split()} - {re.sub("/tcp$", "", e) for e in new.split()}
            if gone:
                print(f"FIREWALL_ALLOW loses {' '.join(sorted(gone))}")
        elif old in ("", "auto", new) or (old == "false" and not new) or (not new and name in SKIP_IF_EMPTY):
            continue
        elif name in SECRET:
            print(f"{name} is another one than now")
        else:
            print(f"{name} is '{old}' now and would become '{new}'")

compose = os.path.join(q["app_dir"], "docker-compose.yml")
if "glances" not in q["containers"] and os.path.exists(compose):
    with open(compose) as f:
        if re.search(r"^  glances:$", f.read(), re.M):
            print("Glances runs now and would be removed (edge_server_install_glances)")

telegram = os.path.join(q["app_dir"], ".telegram")
if q["telegram"] and os.path.exists(telegram):
    with open(telegram) as f:
        names = {m[1] for m in (re.match(r"([A-Za-z_][A-Za-z0-9_]*)=\S", line) for line in f) if m}
    names = {"OWNER_TOTP_SECRET" if n == "REBOOT_TOTP_SECRET" else n for n in names}
    for name in sorted(names - set(q["telegram"])):
        print(f".telegram has {name}, which would be lost")
