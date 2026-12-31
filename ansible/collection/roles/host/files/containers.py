"""Are exactly the wanted containers of the stack up and healthy?

Up means for ten seconds: one that ends at once and is started again and again is not.

Arguments: wanted names, separated by commas; names that may only run when they are wanted.
"""

import json
import subprocess
import sys
import time
from calendar import timegm

wanted, optional = (set(filter(None, a.split(","))) for a in sys.argv[1:3])
r = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True)
if r.returncode:
    sys.exit(f"docker does not answer: {r.stderr.strip()[:200]}")
present = set(r.stdout.split())
problems = [f"{name} runs but is not wanted" for name in sorted(present & optional - wanted)]
for name in sorted(wanted):
    if name not in present:
        problems.append(f"{name} is missing")
        continue
    r = subprocess.run(["docker", "inspect", "-f", "{{json .State}}", name], capture_output=True, text=True)
    state = json.loads(r.stdout or "{}")
    health = (state.get("Health") or {}).get("Status", "healthy")
    if state.get("Status") != "running" or health != "healthy":
        problems.append(f"{name} is {state.get('Status')}, {health}")
    elif time.time() - timegm(time.strptime(state["StartedAt"][:19], "%Y-%m-%dT%H:%M:%S")) < 10:
        problems.append(f"{name} has only just started")
if problems:
    sys.exit("; ".join(problems))
