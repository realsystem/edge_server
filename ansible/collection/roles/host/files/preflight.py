"""Can edge_server be installed or updated on this host? Changes nothing.

Input on standard input, JSON: app_dir, state_files (the first is the state), checkout and timezone.
Prints JSON: takeover (true when somebody installed by hand and this role never ran) and components (what
this host has: in its compose file or in the state). Exits with 1 and all the reasons when something is
in the way.
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys

q = json.load(sys.stdin)
problems = []


def run(*argv):
    env = {"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"}
    return subprocess.run(argv, capture_output=True, text=True, env=env)


def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


if os.geteuid() != 0:
    sys.exit("This role needs root: run the play with become")

os_id = dict(re.findall(r'^(\w+)="?([^"\n]*)', read("/etc/os-release"), re.M))
if os_id.get("ID") not in ("ubuntu", "debian"):
    problems.append(f"only Ubuntu and Debian are supported, not {os_id.get('PRETTY_NAME', 'this system')}")
if os.path.exists("/etc/openmediavault/config.xml"):
    problems.append("this is OpenMediaVault, which owns its firewall: use the deploy script by hand there")
if os.path.exists(f"{q['app_dir']}/fleet.yaml"):
    problems.append("this host is deployed from a fleet file, which would win over the inventory: run 'deploy-edge-server.sh --classic' first")
if re.search(r"DEPLOY_PROFILE=bmc$", read(f"{q['app_dir']}/deploy.env"), re.M):
    problems.append("this host is deployed as a BMC appliance (--bmc), not as an edge server")

free = shutil.disk_usage("/").free // 2**30
if free < 10:
    problems.append(f"only {free} GB free on /, the deploy script needs 10")
if q["timezone"] and not (re.fullmatch(r"[A-Za-z][A-Za-z0-9_+/-]*", q["timezone"]) and os.path.isfile(f"/usr/share/zoneinfo/{q['timezone']}")):
    problems.append(f"unknown time zone '{q['timezone']}'")

checkout = q["checkout"]
if os.path.isdir(checkout) and os.listdir(checkout):
    if not os.path.isdir(f"{checkout}/.git"):
        problems.append(f"{checkout} is not a git checkout: move it away")
    else:
        r = run("git", "-C", checkout, "status", "--porcelain")
        if r.returncode:
            problems.append(f"git cannot read {checkout}: {r.stderr.strip()[:200]}")
        elif r.stdout:
            files = ", ".join(line[3:] for line in r.stdout.splitlines()[:5])
            problems.append(f"{checkout} has local changes ({files}): commit them to the repository or remove them")

# Something else that updates this host on its own would undo what the inventory says. (The watcher
# for Telegram's /redeploy is not one: the deploy script removes it.)
for top in ("/etc/crontab", "/etc/cron.d", "/etc/cron.daily", "/etc/cron.hourly", "/etc/cron.weekly", "/var/spool/cron", "/etc/systemd/system"):
    walk = [(os.path.dirname(top), [], [os.path.basename(top)])] if os.path.isfile(top) else os.walk(top)
    for folder, _, names in walk:
        for name in names:
            if name != "edge-redeploy.service" and re.search(r"^[^#\n]*deploy-edge-server\.sh", read(os.path.join(folder, name)), re.M):
                problems.append(f"{folder}/{name} runs deploy-edge-server.sh by itself: remove it, this role decides the version")

if problems:
    sys.exit("; ".join(problems))

SERVICES = {"frigate": "frigate", "homeassistant": "homeassistant", "mosquitto": "mqtt", "telegram-bot": "telegram_bot"}
installed = {SERVICES[name] for name in re.findall(r"^  ([a-z-]+):$", read(f"{q['app_dir']}/docker-compose.yml"), re.M) if name in SERVICES}
try:
    installed |= set(json.loads(read(q["state_files"][0]))["components"]) - {"host"}
except (ValueError, KeyError, TypeError):
    pass  # none yet, or unreadable: state.yml deals with that
# A state that was put aside as unreadable is a trace of this role too
ours = [path for name in q["state_files"] for path in glob.glob(glob.escape(name) + "*")]
takeover = os.path.isdir(q["app_dir"]) and not ours
print(json.dumps({"takeover": takeover, "components": sorted(installed)}))
