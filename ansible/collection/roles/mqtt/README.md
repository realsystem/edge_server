# mqtt

Mosquitto MQTT broker on an edge_server host. Apply it before [`host`](../host/README.md), which installs it.

```yaml
edge_server_mqtt_user: edge
edge_server_mqtt_pass: "{{ vault_mqtt_pass }}"
```

All options, with types and defaults: [meta/argument_specs.yml](meta/argument_specs.yml), or
`ansible-doc -t role realsystem.edge_server.mqtt`.

A new password reaches the running broker without a restart, and Frigate, which restarts for it. Accounts made with `host/mqtt-user.sh` stay.
Adding or removing the broker recreates Frigate and Home Assistant once, because they are started after it.

`verify` checks that the broker accepts the account and refuses a wrong password and a client without an account.
