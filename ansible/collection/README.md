# realsystem.edge_server

Installs, updates and checks an [edge_server](https://github.com/realsystem/edge_server) host with Ansible. It runs the
repository's own `deploy-edge-server.sh`; what the script does is in the [README of the
repository](https://github.com/realsystem/edge_server#readme).

```bash
ansible-galaxy collection install 'git+https://github.com/realsystem/edge_server.git#/ansible/collection/,<commit>'
```

| Role | What it is |
|---|---|
| [`frigate`](roles/frigate/README.md) | Frigate NVR: detector, recordings, drive |
| [`homeassistant`](roles/homeassistant/README.md) | Home Assistant in a container |
| [`mqtt`](roles/mqtt/README.md) | Mosquitto broker with one account |
| [`telegram_bot`](roles/telegram_bot/README.md) | The host's Telegram bot |
| [`host`](roles/host/README.md) | Version, firewall, time zone, backups. **Always last**: it installs all of the above |

A host may have any combination. A component is on because its role is applied; there is no other switch. The component
roles only check their settings and hand them over (as the fact `edge_server__components`, without secrets). `host` then runs the deploy
script once, and only if something changed. A role that is missing on a host that has the component stops the run.

Every role has three entry points: `main`, `validate` (checks input and host, changes nothing) and `verify` (checks what is
deployed, changes nothing). Set the options for the host or its group, not on the role: `host` reads the secrets of the others.

A complete example is in [`ansible/examples`](https://github.com/realsystem/edge_server/tree/main/ansible/examples).
Needs ansible-core 2.17 or newer. License: Apache-2.0.
