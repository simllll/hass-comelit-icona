# Comelit ICONA Bridge protocol reference

Reverse-engineered notes for the ICONA Bridge protocol as spoken by Comelit ViP
intercoms over **TCP/UDP port 64100**. Verified live against a **6742W "Mini ViP
handsfree Wifi"** (server-info `model: MnWi`, firmware `2.3.1`). Cross-references
the community 6701W notes (antoiba86) where behaviour differs.

> This documents the *local* protocol only. It exists so the integration is
> maintainable and portable across firmware; see "Firmware differences" for why
> a heavy protocol-abstraction layer is **not** needed.

## 1. Framing

Every message is an 8-byte header + body:

```
00 06            magic (constant)
LL LL            body length   (uint16, little-endian)
RR RR            request id    (uint16, little-endian)
00 00            padding
```

- **JSON body**: starts with `{` (0x7B). UTF-8, compact.
- **Binary body**: channel-management (`request id == 0`) or VIP signalling.

## 2. Channels

Open a channel with a COMMAND packet, use it, close with END.

| Name | wire type id | purpose |
|------|:-----------:|---------|
| `UAUT` | 7  | authentication / activation |
| `UCFG` | 2  | configuration (`get-configuration`) |
| `INFO` | 20 | `server-info` |
| `CTPP` | 16 | call/door control **and local call signalling** |
| `CSPB` | 17 | secondary control (opened alongside CTPP) |
| `PUSH` | 2  | push-token enrollment |
| `FRCG` | 7  | face recognition: parameters + monitor notifications (see §11) |
| `UADM` | ?  | admin (create user / generate code) — needs admin auth |
| `RTPC` | — | device-initiated: RTP control for video |
| `UDPM` | — | device-initiated: UDP media negotiation for video |

Channel open (COMMAND `0xABCD`):
```
cd ab            MessageType.COMMAND (LE16)
01 00            sequence = 1 (LE16)
TT TT TT TT      channel type id (LE32)
<name ascii>     e.g. "CTPP"
RR RR            request id (LE16)
00               trailing byte
[ 00  LEN(LE32)  <extra ascii> 00 ]   optional additional-data (e.g. apt addr)
```
The device echoes the request id as the channel's server id (used as the header
`request id` for subsequent data frames on that channel). Close = END `0x01EF`.

## 3. Authentication

On `UAUT`: `{"message":"access","user-token":"<32hex>","message-type":"request","message-id":2}`
→ `{"response-code":200,"response-string":"Access Granted"}`.

## 4. Configuration

On `UCFG`: `{"message":"get-configuration","addressbooks":"all","message-type":"request","message-id":3}`.
Returns `vip.apt-address`, `vip.apt-subaddress` (per identity!), and
`vip.user-parameters.{entrance,actuator,opendoor,rtsp-camera}-address-book`.

## 5. Activation — minting a dedicated token (no admin auth)

Create a user + code in the device web UI (`http://<ip>:8080/users.html`), then on
`UAUT` (the code is the credential — **no prior auth**):
```json
{"message":"user-cloud-activation","cloud-activation-code":"<CODE>",
 "description":"Home Assistant","message-type":"request","message-id":42}
```
→ `{"response-code":200,"response-string":"Success","user-token":"<32hex>"}`.

The subaddress for the new identity is read afterwards from `get-configuration`.
(Admin messages `activate-user` / `admin-fast-activation` on `UADM` require admin
auth — not used here.)

## 6. Door / actuator open (CTPP)

Open `CTPP` (extra-data = `apt-address`+`apt-subaddress`), send the init, then
`OPEN_DOOR` (`0x1800`) / `OPEN_DOOR_CONFIRM` (`0x1820`); actuators use a
`0x18..45BE` init variant. Addresses built from `apt-address` + `output-index`.

## 7. Local doorbell events (held CTPP registration)

Hold a `CTPP` registration and the device delivers incoming calls over it — **no
cloud**. Sequence:

1. Open `CTPP` with extra-data `apt-address`+`apt-subaddress` (e.g. `00000B061`).
   **The subaddress must match the authenticated identity.**
2. Send the init (`0x18C0`, flags `0x0011 0x0040`, addresses, our init timestamp).
3. Device replies `0x1800` (ACK) then `0x1860`/action `0x0010` (registration
   renewal).
4. **Answer every renewal** with a `0x1800` + `0x1820` ACK pair whose timestamp is
   **`init_ts + 0x01010000`** (6742W). Failing this → the device retransmits and
   eventually drops.
5. Keep the socket open (the device is quiet between renewals — don't self-timeout).

VIP frame layout: `prefix(LE16) ts(LE32) action(BE16) flags(BE16) … FFFFFFFF
caller\0 callee\0\0`.

Ring/event frames (device → client):

| prefix | action | meaning |
|:------:|:------:|---------|
| `0x18C0` | `0x0028` | incoming call (ring) |
| `0x1860` | `0x0001` | IN_ALERTING (ring) |
| `0x1840` | `0x0000` | call ended unanswered (missed call) |
| `0x1860` | `0x0003` | door opened / FSM |
| `0x1860` | `0x0010` | registration renewal (answer with ACK pair) |

The **caller** VIP address in the frame identifies the source: an entrance panel
(e.g. `00000100`) vs the apartment's own floor/"Etagen" station (`apt-address` +
sub, e.g. `00000B060`).

**Floor-call origin tag (6741W).** On kit/single-house firmware the floor-door
ring carries the **entrance panel's** address as the caller — byte-identical to a
building-door ring — so the address alone cannot distinguish them. The only
stable discriminator is a **two-ASCII-byte tag immediately before the
`FF FF FF FF` marker** in the `0x18C0` frame: `PP` = entrance panel, `FF` = floor
door ("fuoriporta"). `parse_ctpp_message` exposes this as `call_tag`; when it is
`FF` the integration reports the caller as the apartment's own address so the
floor-call routing / "Floor call" entity fires (issue #45).

**Addressing differs by system mode.** Apartment-block systems (e.g. 6742W,
`model: MnWi`) use plain numeric addresses (`00000100`). **Kit / single-house
mode** (e.g. 6741W, `model: MSVF`) uses an **`S` mode prefix** in the
configuration address book (`SB100001` entrance, `SB000001` apartment,
`SBIO0255` actuator), but the ring frame reports the caller **without** that
prefix (`B100001`). So caller↔address-book comparisons must tolerate a
dropped-prefix mismatch — the integration matches by equality / either-direction
prefix / either-direction suffix (`address_matches`).

> **Identity matters:** the wall-monitor token (`local-monitor-dev`) is already
> held by the physical monitor, so a duplicate registration is kicked. Use a
> dedicated app-class identity (see §5). The official app registers then closes
> and relies on push — an always-on HA client instead *holds* the registration.

## 8. Cloud push events (fallback)

`push-info` on `PUSH` enrolls a push token (`os-type`, `device-token`,
`bundle-id`, `apt-address`). The device then delivers rings via Comelit cloud →
FCM/APNS (requires internet). Payload: `event: "incoming-event"`, body
"Incoming call received", `data` with `call-id` + `connection-info`
(direct `ip:64100` + cloud mqtt/stun). Used as automatic fallback when the local
held registration can't be established.

## 9. Video (on-demand)

Video is negotiated on `CTPP` and delivered as **H.264 RTP over UDP**, wrapped in
the ICONA header: `[ICONA 8B][RTP 12B][H.264]`, payload type 99, FU-A/STAP-A/single
NALs. Sequence: `call_init 0x18C0/0x0028` → `codec 0x1840/0x0008` →
`rtpc_link 0x1840/0x000A` → `video_config 0x1840/0x001A`; the device opens `RTPC`
+ `UDPM` channels and streams UDP media (`intercom:64100 → client:<udp port>`).
Depacketise (reorder by RTP seq, reassemble FU-A) → Annex-B H.264 → 320×240.
No RTSP URL is exposed unless `rtsp-camera-address-book` is populated.

## 10. Calls, audio and video on a 6741W (MSVF, fw 2.1.0)

Notes from an independent client tested live against a **Mini ViP 6741W** (kit mode,
`model: MSVF`, firmware `2.1.0`), cross-checked against a capture of the **official
Android app 7.5.2** (PCAPdroid) and the symbol names of the app's native library
`libvipcomelit.so` (C++ symbols are not stripped). Addresses below are kit-mode
(`SB…`); tokens, serials and IDs from the capture are omitted.

### 10.1 VIP payload layout

The 16-bit field after the timestamp (`action` in this codebase) is the **payload
length**, counting a 2-byte payload **type** and the payload. The payload is then
zero-padded to a **4-byte boundary** before `FF FF FF FF`:

| message | len | type | payload | padding |
|---|---|---|---|---|
| peer/accept (voice status) | `000e` | `0070` | `caller\0` + flag + `00` | 2 |
| rtpc_link | `000a` | `0011` | 8 bytes | 2 |
| video_config | `001a` | `0011` | 24 bytes | 2 |
| CALL_END (device) | `0003` | `000e` | `00` | 1 |
| call ack | `0008` | `0003` | 6 bytes | 0 |

An empty `0x1840` (len `0000`) is a bare request; the device uses it as keepalive.

### 10.2 What the messages mean

From the app's symbol names (`CallFsm::start_audiorx` → `csp_send_mediareq`,
`CallFsm::start_videorx` → `csp_send_mediareq26`, `CallFsm::start_fonica` →
`csp_send_voicestatus`, `CallFsm::handle_mediareq` → `RtpDispatcher::startAudioTX`):

- **Type `0x0011` is a media request**: `[medium] [transport] [IPv4, 4 bytes] [channel LE16] …`.
  Medium `0x18` = audio, `0x14` = video; the high bit means *stop* (`0x98`, `0x94`,
  `0x9c` = audio+video). So `encode_rtpc_link` is the **audio RX request** (on RTPC1)
  and `encode_video_config` the video request. The device's own `0x18` request (its
  "RTPC link") names the channel the app sends its **microphone** audio to.
- **Type `0x0070` is the voice status** — the app's handset button. Flag `01` = voice
  on, `00` = off. After "on" the panel switches its microphone on (the red LED next to
  the "conversation" icon lights up) and sends PCMA ~2 s later. The renewal variant
  `0x1860/0x0070` with flag `00` therefore switches voice **off**.
- `ComelitEngine::sysVipRequestRxAudio` only acts in the incoming-ringing state
  (`CallFsm::st_in_alerting`): it is the "listen before answering" feature.

### 10.3 Call limits

- Without voice status "on" the panel ends the call (`0x1840`, len 3, type `0x000e`)
  after **30 s**.
- With voice on it ends it **~90 s after voice on** (measured: on at 10.5 s, first
  audio 12.4 s, CALL_END 101 s). Switching voice off again does not shorten it.
- The app's 52 s capture has no CALL_END and no renewal at all.

### 10.4 Outbound "look at the door" with audio on the 6741W

The working order (as in the app capture):

1. call init, UDPM, codec exchange (skip device `0x1860`/`0x1800`, as `_run_codec_exchange` does)
2. open RTPC1/RTPC2, send the audio request (`rtpc_link`)
3. ACK the device's `0x1840/0x000A`, then send `video_config`
4. send peer/accept (voice on) — **padded** (§10.1)

Result: PCMA (PT 8, 172-byte RTP, 50/s) on RTPC1 over TCP, no 30 s limit.

Two things break this on the 6741W:

- An **unpadded** peer/accept is silently dropped (no ACK; the device's ACK counter
  stays at our previous sequence number).
- The **empty `0x1840` "HANGUP/ZERO"** sent before peer/accept. The app 7.5.2 capture
  never sends it, and after it this panel rejects the voice status. Your 6742W PCAP
  shows the app sending it, so this is probably model- or firmware-dependent.

### 10.5 The counter field and ACKs

The 4 "timestamp" bytes behave like a sequence/ack pair:
`[tag lo] [tag hi] [sender's sequence] [last sequence seen from the peer]`; the high
bit of the tag marks the side. The device ACKs our frames with the same tag (bit
flipped) and the two sequence bytes swapped. It accepts an ACK from us only if it
carries **its** tag (bit flipped) and **its** sequence (+1 if the request had a
payload, like a TCP ack), e.g. keepalive `ca13 6e0e` → ACK `4a13 0e6e`,
`a67f 6f0e 000a…` → `267f 0e70` (both accepted live). After a re-establish the device
still sends requests with the previous session's tag (seen: `0x1860/0x000A`); an ACK
built from our own (new) call counter was not accepted and the device kept
retransmitting until we ACKed with its tag.

### 10.6 Video formats

| request | delivered |
|---|---|
| main 640×480, second 320×240, 15 fps (as `encode_video_config`) | 320×240, ~10 fps |
| app "HD": main 800×480, second 800×480, rate field `1000`, 16 fps | **640×240 fields, 16 fps** |

The HD stream is interlaced fields: display at 4:3 (stretch vertically). Sending the
HD request mid-call (as the app does when switching) only raised the frame rate here;
requesting it at call setup changes the resolution. The 4 bytes after `ffff` are the
"rate" field (`0` / `1000`).

### 10.7 Small things

- Device-initiated channel open: `cdab 0100 <type LE32> <4-char name> <req_id LE16> 01`,
  so the id is at offset 12.
- UDP control: the app's sequence byte starts at `0xF0`; the panel answers with byte 10
  = `01` and the same sequence. Against this panel our (byte-identical) UDP control
  packets from a Linux host were never answered, so media fell back to TCP — unclear why.

## 11. Face recognition (FRCG)

Monitors with face recognition list `face-recognition-channel` in
`server-info.capabilities` (e.g. 6741W `MSVF`). The official app opens `FRCG`
(wire type 7) on every session, after CTPP/CSPB, and asks the parameters:
```json
{"message":"rcg-get-params","message-type":"request","message-id":121}
```
The monitor replies, then sends a `rcg-params-result` notification with
`parameters.enable` (bool) and `parameters.threshold` (int) (seen on a 6741W,
firmware 2.1.0). When a face is detected at a call it pushes, on the same
channel (PCAP of the Android app on a 6701W, firmware 2.1.0):
```json
{"message":"rcg-detected-recognition","message-type":"notification","message-id":1,
 "data":{"session-id":"...","external-id":"unknown","recognized":false,"activated":false,
         "similarity":"3.079382","confidence":"...",
         "image-url":"https://eps.cloud.comelitgroup.com/servicerest/facerecognition/getfaceimagebykey/v1/<key>.jpeg",
         "box":{"width":"...","height":"...","top":"...","left":"..."}}}
{"message":"rcg-detected-image","message-type":"notification","message-id":2,
 "image":{"path":"/etc/comelit/recognition/detected/unknown/<timestamp>.jpg",
          "external-id":"unknown","changed":true}}
```
Numbers arrive as strings. The match is made with Comelit's cloud (the image
URL points there), so it needs internet on the monitor. The integration relays
these as `comelit_intercom_face` events when the "Face recognition events"
option is on; the image URL is not forwarded. Sources: mnestrud/antoiba86 6701W
protocol reference (PCAP), davidebr90/pycomeca (6741W), grdw/viper-client.

**Verified on a 6741W (`MSVF`, firmware 2.1.0)** through the integration's
shared connection (HA identity, no app session open):
- `rcg-get-params` gets a `response-code: 200` reply, then
  `rcg-params-result` with `{"enable": true, "threshold": 95}`;
- an enrolled person ringing produced, about 6 s after the ring:
  ```json
  {"message":"rcg-detected-recognition","message-type":"notification","message-id":1,
   "notification-code":200,"notification-string":"Recognition Detected",
   "data":{"session-id":"114671927","external-id":"alice","recognized":true,
           "activated":true,"similarity":"99.8128","confidence":"99.9732",
           "image-url":"<omitted>", ...}}
  ```
  `external-id` is the name given to the face on the monitor/app (lowercase
  here; anonymised above). In this test `activated: true` came with the
  monitor's own lock release (several `0x1860/0x0003` VIP messages followed
  on CTPP), but it is no proof of it: after the lock-release action was
  removed for every face on the monitor, later recognitions still reported
  `activated: true`. No `rcg-detected-image` was received in that test.

## Firmware differences (why no heavy abstraction layer)

The core protocol (framing, channels, auth, config, door open, VIP signalling,
video) is **identical** across 6701W and 6742W. Known deltas are small and
parameterisable:

| aspect | 6701W (antoiba) | 6742W (`MnWi`) |
|--------|-----------------|----------------|
| CTPP renewal ACK increment | `0x01000000` | **`0x01010000`** |
| capabilities | local | `cloudnext-device`, `push-notifications-channel`, `fast-activation-channel` |
| events | local CTPP only | local CTPP **or** cloud FCM |

Recommendation: keep one client and **parameterise the few differing constants**
(e.g. the ACK increment) rather than maintaining separate protocol
implementations. Capability-gate optional features from `server-info.capabilities`.
