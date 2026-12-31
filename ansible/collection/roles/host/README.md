# host

What the components of an edge_server host share: version, firewall, time zone, backups, and the one run of
`deploy-edge-server.sh`. Apply it **last**, after the roles of the components.

```yaml
- hosts: edge_servers
  become: true
  roles:
    - realsystem.edge_server.frigate
    - realsystem.edge_server.mqtt
    - realsystem.edge_server.host
```

```yaml
# for the host or its group
edge_server_version: "0000000000000000000000000000000000000000"   # full commit id
edge_server_mqtt_pass: "{{ vault_mqtt_pass }}"
edge_server_firewall_allow:
  - {address: 192.0.2.7, port: 9100, proto: tcp, service: metrics}
```

All options, with types and defaults: [meta/argument_specs.yml](meta/argument_specs.yml), or
`ansible-doc -t role realsystem.edge_server.host`.

## How it behaves

- **The inventory is the truth.** An option you leave out has its default, whatever was set on the host before. The deploy
  script is run without `--auto` (which installs the newest release) and without `--auto-apply` (which would fill gaps with
  the values of the last run).
- **The script runs only when it has to**: another version or setting, a failed check, a changed `docker-compose.yml`, or a run
  that did not finish. Otherwise nothing changes and nothing restarts. The reason is shown, and `--check` shows it without
  running anything.
- **A change of one component restarts only that one.** Images that are on the host are not fetched again, so a moving tag like
  `stable` stays where it is until you set `edge_server_pull_images: always`.
- **`/var/lib/realsystem/edge_server.json`** records, after the checks passed, the version, the settings that are not secret, and per component
  its version, image and a salted checksum of its settings. A damaged file is kept as `*.unreadable-<time>`, and the script runs again.
- **A failed run** leaves the old containers running unless it came to restarting them. The next run tries again. The script's
  backup of the configuration is in `/opt/edge-server/backups`. There is no automatic rollback: set the old version again.
- **`validate`** checks the components too when their `validate` ran before it in the same run. Alone it checks the host.
- **`verify`** checks the firewall, the systemd units and that exactly the wanted containers run.

## Taking a component away

Removing its role is not enough, because that can be a mistake: the run stops and changes nothing. Confirm it once:

```yaml
edge_server_remove_components: [homeassistant]
```

Its container is removed. Its configuration, database and recordings stay in `/opt/edge-server` and on the drive, and are used again when
the role comes back.

## Firewall

This role owns UFW on the host. The local network always reaches Frigate (8971), MQTT (1883) and Home Assistant (8123) where they are
installed, and SSH is open; that comes from the deploy script. `edge_server_firewall_allow` is for everything else, also other software
on the host. A rule that is in neither is removed, also one made by hand. Ports published by Docker bypass UFW, so the same
list goes into Docker's own chains:

| Port | Without an entry | With entries |
|---|---|---|
| 8971, 1883, 8123, the add-ons' own | the local network and Tailscale | those and the listed addresses |
| published by another container | the local network and Tailscale | **only** the listed addresses, IPv4 only |
| any other program | closed | the listed addresses |

Name the published port (`8080` of `-p 8080:80`). The container may be created before or after this role runs. Connections that
are open when an entry changes stay open.

## Updates from elsewhere are off

`REDEPLOY_ENABLED=false` is always set: `deploy-edge-server.sh --auto` refuses, and `validate` stops at cron jobs and units that
run the deploy script.

## Taking over an installation made by hand

1. Run `validate` of all roles. It lists every setting that would change and every line of `.telegram` that would be lost (names only, for
   secrets). Put them in the inventory, or accept them with `edge_server_takeover_allow_changes: true`.
2. Run the roles. `host` uses its own checkout in `/opt/realsystem/edge_server`. Frigate's and Home Assistant's configuration, MQTT accounts from
   `host/mqtt-user.sh` and the recordings stay.
3. Delete the old checkout. It is not used any more, and its `.telegram` still holds the bot's token.

The first run may recreate Frigate and Home Assistant once.

## Limits

- Bluetooth add-ons that are switched off are not uninstalled (`deploy-edge-server.sh --uninstall` does that).
- The host must be this stack's own: the role resets UFW and manages Docker's published ports for every container on it.
- Not supported: OpenMediaVault, fleet files, the BMC appliance. `validate` says so.
