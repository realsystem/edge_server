"""Print as JSON what the role needs to know to decide: the state of the last run and the host's own.

Arguments: state file, application folder, marker of an unfinished run, checkout.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys

state_file, app_dir, unfinished, checkout = sys.argv[1:]
out = {"unreadable": False, "state": {}, "unfinished": os.path.exists(unfinished), "compose": "", "head": "", "images": {}}
try:
    with open(state_file) as f:
        state = json.load(f)
    if not all(isinstance(state[k], t) for k, t in (("version", str), ("salt", str), ("compose", str), ("settings", dict), ("components", dict))):
        raise ValueError
    out["state"] = state
except FileNotFoundError:
    pass
except (OSError, ValueError, KeyError, TypeError):
    out["unreadable"] = True
try:
    with open(f"{app_dir}/docker-compose.yml", "rb") as f:
        out["compose"] = hashlib.sha256(f.read()).hexdigest()
except OSError:
    pass
if os.path.isdir(f"{checkout}/.git"):
    r = subprocess.run(["git", "-C", checkout, "rev-parse", "HEAD"], capture_output=True, text=True)
    out["head"] = r.stdout.strip()
r = subprocess.run(["docker", "ps", "--format", "{{.Names}} {{.Image}}"], capture_output=True, text=True) if shutil.which("docker") else None
if r and r.returncode == 0:
    out["images"] = dict(line.split(" ", 1) for line in r.stdout.splitlines())
print(json.dumps(out))
