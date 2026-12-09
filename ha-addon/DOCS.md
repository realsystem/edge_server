# Autonomy node (Home Assistant add-on)

The bot of a Home Assistant OS node, packaged as an add-on. HAOS cannot run our deploy scripts, so this is the `ha-addon` packaging described in `docs/design/edge-system.md`: the same bot as on an edge server, with its own Telegram bot and its own owner TOTP secret, and a helper that does /restart, /logs and /reboot through the Supervisor instead of systemd.

## Options

| Option | What |
|---|---|
| `telegram_bot_token` | A bot made for this node with @BotFather (not the edge server's bot) |
| `allowed_ids` | Your numeric Telegram user id (send /id to the bot) |
| `owner_totp_secret` | From `python3 telegram-bot/bot.py --totp-setup`; one authenticator entry per node. Empty leaves /reboot, /restart and peer commands off |
| `node` | This node's name in the fleet file, e.g. `pi-1` (empty = runs alone) |
| `restart_addons` | Add-on slugs `/restart` and `/logs` may name besides `core`, e.g. `core_mosquitto` |
| `peer_grants` | What fleet peers may ask of this node, e.g. `edge-1:restart=core,reboot`; empty = nothing |
| `fleet_file` | The fleet file, default `/share/autonomy/fleet.yaml` (the add-on reads `/share`) |
| `field_station_url` | Optional. Where this node's Autonomy Field Station add-on serves its read-only status, e.g. `http://<station hostname>:8099/status.json` (the hostname is on the station add-on's Info page). Turns on `/farm` and the "Field Station not reporting" alert |
| `release_repo` | GitHub `owner/repo` whose release tags `/redeploy` installs, default `realsystem/edge_server` |

On first start the add-on creates the node's signing key and prints its public key in the log; add it to the fleet file as this node's `public_key`.

## Permissions

`hassio_api: true` with `hassio_role: manager`, and `homeassistant_api: true`. If the Supervisor answers 403 to a reboot or a restart, change `hassio_role` to `admin` in `config.yaml` and report it: the role needed for `/host/reboot` was not confirmed on a real node when this was written.

## Notes

- Add-on options are visible to the Supervisor and can end up in backups: encrypt your Home Assistant backups.
- `/redeploy <code>` updates this add-on (same authenticator code, replay record and audit as `/reboot`). It reads the newest release tag (`vX.Y`) of `release_repo` on GitHub, requires green CI on it, reloads the Supervisor's add-on stores and updates only if the store offers exactly that release: **the add-on's `version` in the store must be `X.Y` for tag `vX.Y`**. Otherwise it says why and changes nothing. The Supervisor replaces the container, and the new one reports the result. There is no automatic rollback: a version that does not start cannot report, and its peers see the node go silent. Restore from the partial backup Home Assistant makes of add-ons before updating, if enabled.
- The update needs the add-on to be installed from a store repository that publishes versions (not a copy in `/addons/local`, which the Supervisor never offers updates for).
- No Frigate and no camera checks (`FRIGATE_URL` is empty); /status shows Home Assistant, the host and the Supervisor-restartable names.
