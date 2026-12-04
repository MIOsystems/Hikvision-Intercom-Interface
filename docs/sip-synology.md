# Local SIP gateway on Synology

The gateway immediately responds to an incoming call with `100 Trying` and `180 Ringing`. The intercom plays its configured ringback tone. When the intercom sends `CANCEL`, the gateway acknowledges it with `200 OK` and ends the INVITE transaction with `487 Request Terminated`. If the gateway never receives a CANCEL, it expires the call after five minutes with `480 Temporarily Unavailable`. The gateway uses IPv4/UDP.

The development branch is based on version `3.0.35` from `doorbell/config.yaml`, upstream commit [`ad6bbbb0340fd2ad7940e3efa435602338c1da6e`](https://github.com/pergolafabio/Hikvision-Addons/commit/ad6bbbb0340fd2ad7940e3efa435602338c1da6e). The fork's image is tagged `hikvision-intercom-interface:3.0.35-sip.1`.

## Architecture and image

Check the NAS architecture by running `uname -m` over SSH. Use the matching Docker image. The Dockerfile includes the SDK libraries for the architecture selected at build time.

| `uname -m` output | Docker platform | `BUILD_ARCH` |
|---|---|---|
| `x86_64` | `linux/amd64` | `amd64` |
| `aarch64` | `linux/arm64` | `aarch64` |

Build from the repository root on a Linux Docker host or with Docker Desktop in Linux container mode. For x86-64, run the following.

```sh
docker build --platform linux/amd64 --build-arg BUILD_ARCH=amd64 \
  -t hikvision-intercom-interface:3.0.35-sip.1 ./hikvision-doorbell
docker image inspect --format '{{.Os}}/{{.Architecture}}' hikvision-intercom-interface:3.0.35-sip.1
python3 hikvision-doorbell/tests/sip_docker_smoke.py hikvision-intercom-interface:3.0.35-sip.1
docker save -o hikvision-intercom-interface_3.0.35-sip.1_amd64.tar \
  hikvision-intercom-interface:3.0.35-sip.1
```

For ARM64, use `--platform linux/arm64 --build-arg BUILD_ARCH=aarch64` and change the export file name. Build and test on the target architecture when possible. To build for a different architecture when Docker has emulation available, run `docker buildx build --load` with the same arguments. Import the archive under **Image** in Container Manager or run `docker load -i <image.tar>` over SSH.

## Configuration

Copy your existing configuration. Keep the doorbell names and broker settings to preserve the existing MQTT topics and Home Assistant entities. Add a top-level `sip` object to the copy of `options.json`. The example shows the defaults.

```json
{
  "sip": {
    "enabled": false,
    "bind_address": "0.0.0.0",
    "port": 5060,
    "allowed_ips": [],
    "call_state": false,
    "debug": false
  }
}
```

- Set `enabled` to `true`. With host networking, set `bind_address` to the NAS IPv4 address on the camera VLAN. Keep port 5060 while the intercom sends its INVITE to that port.
- Leave `allowed_ips` empty to use the literal IPv4 addresses from `doorbells[].ip`. Supply a list to limit the gateway to specific intercoms. To drive MQTT Call State, the source address of the INVITE must match `doorbells[].ip`.
- With `call_state: false`, SIP provides ringback while the existing Call State sources stay active. Set `call_state: true` to update the selected doorbells' Call State from SIP transitions to `ringing` and `idle`. The existing ISAPI status button still reports the result in its attributes.
- The SDK publishes the physical button in the `device_number` attribute. The attribute can arrive before or after the SIP status change. Automations that need a specific button still depend on the SDK event. Check the sequence in Home Assistant during acceptance testing.
- For protocol debugging, set `debug` to `true` and `system.log_level` to `DEBUG`. Logs include SIP headers and any SDP. Turn off protocol debugging after testing.

Environment-based configurations can use `SIP__ENABLED`, `SIP__BIND_ADDRESS`, `SIP__PORT`, `SIP__ALLOWED_IPS` (JSON list), `SIP__CALL_STATE` and `SIP__DEBUG`. See [development.env.example](../hikvision-doorbell/development.env.example). Values in `/data/options.json` take precedence over the corresponding environment variables.

## Container replacement and acceptance testing

[compose.sip.yaml](../compose.sip.yaml) uses host networking and reads the usual configuration under `/data`. Copy the Compose file to a project directory on the NAS. Add `HIKVISION_CONFIG_DIR=./config` to its `.env` file and save the configuration copy to `config/options.json`. If the existing deployment uses environment variables, give the service an `env_file` and use the volume for persistent files as needed. Carry over media or snapshot mounts from the current container if you use them.

Host networking lets the process bind directly to the NAS address on the camera VLAN and see the original source IP. Keep the NAS address configured as the intercom's Main Station. To keep an existing Docker bridge network, remove `network_mode: host` and publish UDP 5060 on the camera VLAN address using `ports: ["${HIKVISION_LAN_IP}:5060:5060/udp"]`. In this mode, set `bind_address` to `0.0.0.0` and verify in the SIP log that Docker preserves the intercom's source address. The gateway drops traffic from sources outside its allowlist. See [Docker host networking](https://docs.docker.com/engine/network/drivers/host/) and [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/).

1. Record the current image, container name, network settings and mounts. Back up the configuration and volumes. Keep the existing container and image available for rollback. See [Synology's backup instructions](https://kb.synology.com/en-global/DSM/tutorial/How_do_I_back_up_Docker_containers).
2. Validate the new project with `docker compose -f compose.sip.yaml config --quiet`. Stop the standalone `sip_test.py` before the new listener takes UDP port 5060 on the camera VLAN. Stop the old container before starting the new instance with the same MQTT entities and SDK connection.
3. Start the new project in Container Manager or with `docker compose -f compose.sip.yaml up -d --pull never`. Look for `SIP gateway listening` in `docker compose -f compose.sip.yaml logs -f doorbell`. If the port is occupied, the application logs the bind failure and uses its existing Call State sources.
4. Press each physical button. Verify prompt ringback, the SDK's `device_number` attribute and the normal return to `idle` after the ring duration when SIP Call State is enabled. Check MQTT discovery and door controls. Repeat this acceptance test after a firmware update.

To roll back, run `docker compose -f compose.sip.yaml stop` and start the old container with its original configuration. If that deployment used the standalone SIP test script, restart it after the new gateway has released the UDP port.

## Development and testing

Create a Python virtual environment in `hikvision-doorbell`, install `requirements.txt` and run `python -m pytest -q tests/test_sip.py tests/test_sip_integration.py` from that directory. These tests use simulated messages and require no physical intercom. The Docker smoke test exercises the real entry point, UDP traffic, `SIGTERM` and the default disabled mode. Some upstream tests require the native SDK and a reachable physical device.

The implementation follows [RFC 3261](https://www.rfc-editor.org/rfc/rfc3261) and the symmetric response routing from [RFC 3581](https://www.rfc-editor.org/rfc/rfc3581). The message flow was also validated against the local YATE capture. The MIT-licensed [tunfie SIP gateway](https://github.com/tunfie/hikvision-local-doorbell) served as an architecture reference. This implementation was written independently.
