# WebRTC Announcement Server

Push-to-talk paging over WebRTC. A web, Android, iOS or C++ app holds an
**Announce** button, streams the microphone to this server, and the server plays
it live on the local speakers. Each announcement starts with a 2 s lead-in (chime on the speakers,
countdown ring in the app), then goes live. Measured latency from sending to the speaker output is
about 170–200 ms on a LAN (60 ms jitter buffer, 50 ms sound-card buffer, codec and network).

```
 app (mic) ──HTTP POST SDP offer──▶  announce_server  ──▶ jitter buffer ──▶ speakers
           ◀──── SDP answer ───────   (aiohttp+aiortc)
           ════ Opus over SRTP/UDP ═══▶
           ──HTTP DELETE on release──▶
```

* Signaling is [WHIP](https://www.rfc-editor.org/rfc/rfc9725) (`application/sdp`), plus a JSON variant.
* One announcer at a time (`reject` → HTTP 409, or `preempt`).
* Speaker volume and mute controllable from client apps (`/api/v1/volume`), saved across restarts.
* Attention chime, max duration, idle timeout for vanished clients, bearer-token auth, optional HTTPS.
* Integration guide for app developers: see the shared *Announcement Audio Server — Integration Guide*.

## Install

```bash
python3 -m virtualenv .venv            # or: python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`requirements.txt` pins `cryptography<47`. Newer wheels bundle OpenSSL 4.x, and with
it the aiortc DTLS handshake times out after ICE connects.

## Run

```bash
cp deploy/announce.env.example announce.env   # edit tokens, port, sink
./run.sh                                       # or: .venv/bin/python -m announce_server --help
```

Open `https://<host>:<port>/` for the sample web app: hold-to-talk button (or Space bar),
speaker busy/idle status, mic level meter and an event log. Browsers allow microphone
access only on `https://` or `localhost`, so serve it with `ANNOUNCE_CERT`/`ANNOUNCE_KEY`.
A self-signed certificate for the LAN IP:

```bash
mkdir -p deploy/certs && openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -subj "/CN=announce-server" -addext "subjectAltName=IP:192.168.1.110,DNS:localhost" \
  -keyout deploy/certs/key.pem -out deploy/certs/cert.pem
```

Browsers show a warning for it once ("Advanced → Proceed").

Choose the speaker:

```bash
pactl list short sinks                 # then ANNOUNCE_PULSE_SINK=<name>
.venv/bin/python -m announce_server --list-devices   # or ANNOUNCE_DEVICE=<index|name>
```

Run as a service (starts at boot):

```bash
mkdir -p ~/.config/systemd/user && cp deploy/announce-server.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now announce-server
sudo loginctl enable-linger $USER
journalctl --user -u announce-server -f
```

## Test without an app

```bash
.venv/bin/python clients/python/announce_client.py http://localhost:8080 --token T --tone 3
.venv/bin/python clients/python/announce_client.py http://localhost:8080 --token T --whip --file speech.wav
.venv/bin/python clients/python/announce_client.py http://localhost:8080 --token T --mic --duration 10
```

## Volume control

Client apps set the speaker volume over the same API (same bearer token):

```bash
curl -H "Authorization: Bearer T" https://host:8443/api/v1/volume                       # {"volume": 70, "muted": false}
curl -X PUT -H "Authorization: Bearer T" -H "Content-Type: application/json" \
     -d '{"volume": 60, "muted": false}' https://host:8443/api/v1/volume               # either field may be omitted
curl -X POST -H "Authorization: Bearer T" https://host:8443/api/v1/volume/test          # chime at the current level
```

Volume 0–100 follows a squared curve (50 = −12 dB, 25 = −24 dB) and scales only this
server's output, on top of `ANNOUNCE_GAIN` (the gain at 100). Changes apply mid-announcement
and are saved to `state.json`. The sample page has a slider, mute and test button; the web SDK
has `getVolume()`, `setVolume({volume, muted})` and `testVolume()`.

## Echo in the room

The server adds no echo: a recording of its output shows each sound exactly once. If the
person announcing can hear the speakers, they hear their own voice again about 0.2 s later,
and their microphone can pick the speakers up and send it round again. Announce from out
of earshot or with a headset. Browser echo cancellation cannot help here, because the
browser never plays this audio itself.

## Configuration

All options are CLI flags or `ANNOUNCE_*` environment variables (`--help` lists them).

| Variable | Default | Meaning |
| --- | --- | --- |
| `ANNOUNCE_TOKENS` | empty (no auth) | Comma-separated bearer tokens |
| `ANNOUNCE_PORT` / `ANNOUNCE_HOST` | `8080` / `0.0.0.0` | Listen address |
| `ANNOUNCE_CERT` / `ANNOUNCE_KEY` | — | Enable HTTPS |
| `ANNOUNCE_PULSE_SINK` / `ANNOUNCE_DEVICE` | system default | Output device |
| `ANNOUNCE_GAIN` | `1.0` | Gain at volume 100 |
| `ANNOUNCE_VOLUME` | `100` | Initial volume when nothing is saved yet |
| `ANNOUNCE_STATE_FILE` | `./state.json` | Where volume and mute are saved; empty = don't persist |
| `ANNOUNCE_CHIME` | `1` | Chime before each announcement |
| `ANNOUNCE_BUSY_POLICY` | `reject` | `reject` or `preempt` |
| `ANNOUNCE_LEAD_IN` | `2` | Seconds of chime/countdown before going live; mic audio is discarded meanwhile |
| `ANNOUNCE_MAX_DURATION` | `120` | Seconds per announcement |
| `ANNOUNCE_IDLE_TIMEOUT` | `5` | Seconds without audio before ending |
| `ANNOUNCE_JITTER_MS` | `60` | Jitter buffer target |
| `ANNOUNCE_OUTPUT_LATENCY` | `0.05` | Sound-card buffer (raise if you hear clicks) |
| `ANNOUNCE_ICE_SERVERS` | — | STUN/TURN URLs, only for NAT setups |
| `ANNOUNCE_CORS_ORIGIN` | `*` | Allowed browser origin |

## Layout

```
announce_server/      server (aiohttp signaling, aiortc media, speaker player, test page)
clients/web/          announce-client.js — drop-in browser SDK (also served at /sdk/announce-client.js)
clients/python/       reference / test client
clients/gstreamer/    GStreamer webrtcbin interop test (needs gstreamer1.0-nice)
deploy/               env template and systemd unit
```
