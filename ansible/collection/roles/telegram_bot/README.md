# telegram_bot

The Telegram bot of an edge_server host. Apply it before [`host`](../host/README.md), which installs it. It needs neither
Frigate nor Home Assistant: alone it reports the host's own state.

```yaml
edge_server_telegram_bot_token: "{{ vault_telegram_bot_token }}"
edge_server_telegram_allowed_ids: [1001]
edge_server_telegram_owner_totp_secret: "{{ vault_telegram_totp }}"   # for /reboot, /restart and /logs
```

All options, with types and defaults: [meta/argument_specs.yml](meta/argument_specs.yml), or
`ansible-doc -t role realsystem.edge_server.telegram_bot`.

**One bot and one authenticator secret per host.** Two hosts with the same token take each other's messages.

**`/redeploy` is off.** The inventory decides the version, so the bot answers that the server is managed elsewhere. `/reboot`, `/restart` and
`/logs` work with the authenticator code.

`verify` checks that the container runs, that the units behind `/reboot`, `/restart` and `/logs` exist exactly when there is an authenticator secret,
and that Telegram knows the token (`getMe`, asked from inside the container). It sends no message.
