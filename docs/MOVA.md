# MOVA LiDAX local-cloud services

The MOVA LiDAX Ultra 2000 AWD (`mova.mower.g2584a`) uses more than one cloud. The mower command/state broker is only
the first service to replace. Keep the other services direct until each substitute is proven.

## Proven starting point

Version 0.6.8, commit `99fc446093840ea94b1fd2d43ffb59c8654f93c7`, works on a LiDAX with firmware `4.3.6_0480`.
The mower accepted the MOVAhome app's shared client certificate and key on TCP 19974. All eight setup checks passed,
60 entities appeared through MQTT discovery, and live battery, activity, totals, Wi-Fi and map data arrived with all
write options off.

The current add-on replaces this connection:

```text
mower -> 20000.mt.sg.iot.mova-tech.com:19974 (MQTT/TLS, Dreame private CA)
```

It does not by itself replace the app HTTPS API, Tencent video provisioning, STUN or P2P media.

## Service map measured on the LiDAX

| Service | Evidence | Initial treatment |
| --- | --- | --- |
| MOVA MQTT broker, `20000.mt.sg.iot.mova-tech.com:19974` | Live local mower session and state/map reads | Replace with this add-on |
| MOVA HTTPS API, `sg.iot.mova-tech.com:13267` | `lox/homeassistant-mova` request shapes | Relay first, implement locally second |
| Tencent IoT Hub, TCP 8883 | Certificate `*.ap-guangzhou.iothub.tencentdevices.com`, with Singapore and other regions in SANs | Keep direct for video provisioning |
| Tencent STUN, UDP 20002 | STUN Binding Success with MAPPED-ADDRESS, RESPONSE-ORIGIN and OTHER-ADDRESS | Keep direct; a local STUN server is a later independent step |
| Tencent XP2P media | Existing integration can negotiate a direct LAN peer route | Leave peer-to-peer; do not proxy unnecessarily |

The observed Tencent leaf SHA-256 was `8aff669b40f9f130f86c584900dde62d6bf1e7de576d33fd91e671b195416d85`.
The STUN server also advertised an alternate address. These are public service certificates and endpoints, not the
Dreame private CA used by the mower broker.

## HTTPS API relay on 13267

`cloud_api` adds a transparent HTTPS relay for the app's known calls. It is **off by default** and changes no existing
listener when off. Enable it only after the basic mower session works:

```yaml
cloud_api: true
api_port: 13267
api_tls_cert_file: ""
api_tls_key_file: ""
```

Empty API certificate paths reuse the mower broker chain. That chain has `CN=client` and no SAN, which the mower
accepts; MOVAhome's app may require a hostname-appropriate certificate instead. Set both API paths to a separate chain
and key under `/ssl` when needed. The app API uses public PKI, so the Dreame private broker root is a separate trust
question from Tencent's DigiCert chain.

The relay:

- preserves the request target, form or JSON body, `authorization`, `dreame-auth`, `dreame-meta`, `dreame-rlc`,
  `tenant-id`, `user-agent` and content type;
- checks the upstream certificate and hostname against the system trust store;
- resolves the vendor through public DNS-over-HTTPS, avoiding the LAN DNS override and credential leaks to a local
  impersonator;
- returns unknown paths as 404 and upstream failures as 502/503 without logging credentials;
- records request and response JSON in the existing secret-masking relay recordings, including form fields converted
  to JSON for learning;
- accepts request and response bodies up to 16 MiB, including chunked responses.

Known paths are:

```text
/dreame-auth/oauth/token
/dreame-user-iot/iotuserbind/device/listV2
/dreame-user-iot/iotuserbind/device/info
/dreame-user-iot/iotstatus/props
/dreame-user-iot/iotmqttdomain/v2/list
/dreame-user-iot/iotuserdata/getDeviceData
/dreame-user-iot/iotfile/getDownloadUrl
/dreame-iot-com-<shard>/device/sendCommand
/dreame-third-video/tx/user/accesstoken
/dreame-third-video/tx/mgr/dev/getIdentity
/dreame-third-video/tx/dev/getP2PInfo
```

The MOVA shard is `20000`. The `getDeviceData` response carries chunked map/track data. TX provisioning returns the
Tencent access token, device identity and XP2P information used by the existing camera integration.

**Relay mode is not yet full local app control.** MOVAhome commands sent through the vendor HTTPS API normally continue
to the vendor MQTT broker. In `mode: local`, the mower is connected to this add-on instead, so those commands need a
local `sendCommand` implementation. In broker `mode: relay`, the vendor path remains intact and the relay lets us learn
app behavior first. Camera task 400 likewise needs a working local command path before local video can start.

## Next slices

1. Implement `sendCommand` locally for property reads and the existing command envelopes, preserving mower
   acknowledgements and error codes. Then the app no longer needs the vendor broker for basic control.
2. Return local `listV2`, device info and MQTT domain data from the configured mower identity. Relay OAuth initially;
   a local password grant can follow after its exact response fields are captured.
3. Serve map/file responses locally or relay them until object naming and expiry behavior are proven.
4. Keep Tencent TX provisioning and STUN vendor-backed. Add local replacements only when offline camera tests require
   them. Do not redirect TCP 8883 or UDP 20002 merely because they are vendor connections.

Before enabling the API on the house, add a DNS override for only `sg.iot.mova-tech.com` to the Green. Keep the
existing `20000.mt.sg.iot.mova-tech.com` override and the mower-only DNS DNAT. The API relay adds no production change
until `cloud_api` is enabled and that separate DNS record exists.
