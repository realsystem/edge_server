# homeassistant

Home Assistant in a container on an edge_server host. Apply it before [`host`](../host/README.md), which installs it.

```yaml
edge_server_homeassistant_image: ghcr.io/home-assistant/home-assistant:2026.12.1
edge_server_homeassistant_network: host        # finds devices on the local network
edge_server_homeassistant_devices: [/dev/serial/by-id/usb-Example_Zigbee_Stick-if00-port0]
```

All options, with types and defaults: [meta/argument_specs.yml](meta/argument_specs.yml), or
`ansible-doc -t role realsystem.edge_server.homeassistant`.

Name a version as the image. The default is `stable`, which stays at the build the host already has until
`edge_server_pull_images: always` or another image is set.

`validate` stops when a device is not plugged in. `verify` checks that Home Assistant answers on port 8123. Its configuration folder is made on the
first installation and never touched again.
