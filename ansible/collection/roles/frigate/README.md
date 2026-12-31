# frigate

Frigate NVR on an edge_server host. Apply it before [`host`](../host/README.md), which installs it.

```yaml
edge_server_frigate_drive_uuid: 11111111-2222-3333-4444-555555555555   # from: lsblk -o NAME,UUID
edge_server_frigate_record_days: 14
```

All options, with types and defaults: [meta/argument_specs.yml](meta/argument_specs.yml), or
`ansible-doc -t role realsystem.edge_server.frigate`.

**Cameras** live in Frigate's `config.yml`, with their passwords, and are set in Frigate's web UI. The role never reads or writes that
file. The deploy script changes its own settings in it: detector, objects, retention and the login of its own MQTT broker.

**The drive** must have a file system. The role never formats anything.

`verify` checks that the container is healthy, the recordings go to the drive, port 8971 demands a login, ports 5000 and 8554 (no
login) are closed to the network, and every camera that is switched on delivers frames. With `edge_server_frigate_verify_from` it also
looks from another host. A camera without frames fails every run until it is repaired or switched off in Frigate, but never
makes the deploy script run again, which would only interrupt the other cameras.
