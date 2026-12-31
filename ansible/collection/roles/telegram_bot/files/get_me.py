"""Runs inside the bot's container: does Telegram accept the token? No message is sent.

The token comes from the container's own environment, and neither it nor the URL is ever printed.
"""

import json
import os
import sys
import urllib.error
import urllib.request

if os.environ.get("REDEPLOY_ENABLED") != "false":
    sys.exit("its /redeploy command is on, but the inventory decides the version of this host")
api = os.environ.get("TELEGRAM_API_URL", "https://api.telegram.org").rstrip("/")
try:
    with urllib.request.urlopen(f"{api}/bot{os.environ['TELEGRAM_BOT_TOKEN']}/getMe", timeout=15) as r:
        me = json.load(r)
except urllib.error.HTTPError as e:
    sys.exit("Telegram does not know this token" if e.code in (401, 404) else f"Telegram answers with error {e.code}")
except (OSError, ValueError) as e:
    sys.exit(f"no answer from Telegram ({type(e).__name__})")
if me.get("ok") is not True:
    sys.exit("Telegram refuses the token")
print(f"Telegram knows the bot as @{(me.get('result') or {}).get('username', '?')}")
