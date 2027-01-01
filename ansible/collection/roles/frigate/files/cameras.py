"""Names of the cameras that are switched on in Frigate, and those that deliver no frames.

Asks Frigate's API on this host. Its configuration contains camera addresses, so only names and
frame rates leave this script.
"""

import json
import sys
import urllib.request

API = "http://127.0.0.1:5000/api/"


def get(path):
    with urllib.request.urlopen(API + path, timeout=15) as r:
        return json.load(r)


try:
    config, stats = get("config").get("cameras") or {}, get("stats").get("cameras") or {}
except (OSError, ValueError) as e:
    sys.exit(f"Frigate's API did not answer: {type(e).__name__}")
on = sorted(name for name, c in config.items() if c.get("enabled", True))
fps = {name: float((stats.get(name) or {}).get("camera_fps") or 0) for name in on}
print(json.dumps({"fps": fps, "silent": [name for name in on if fps[name] <= 0]}))
