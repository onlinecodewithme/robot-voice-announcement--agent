"""Entry point: python -m announce_server [options]

Every option can also be set by an environment variable (shown in --help).
"""

from __future__ import annotations

import argparse
import logging
import os
import ssl
from pathlib import Path


def env(name: str, default=None):
    return os.environ.get(f"ANNOUNCE_{name}", default)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="announce_server",
                                description="WebRTC push-to-talk announcement server")
    p.add_argument("--host", default=env("HOST", "0.0.0.0"), help="[ANNOUNCE_HOST]")
    p.add_argument("--port", type=int, default=int(env("PORT", 8080)), help="[ANNOUNCE_PORT]")
    p.add_argument("--tokens", default=env("TOKENS", ""),
                   help="comma-separated bearer tokens; empty = no auth [ANNOUNCE_TOKENS]")
    p.add_argument("--busy-policy", choices=["reject", "preempt"], default=env("BUSY_POLICY", "reject"),
                   help="what a new announcer gets while one is live [ANNOUNCE_BUSY_POLICY]")
    p.add_argument("--max-duration", type=float, default=float(env("MAX_DURATION", 120)),
                   help="seconds before an announcement is cut off [ANNOUNCE_MAX_DURATION]")
    p.add_argument("--lead-in", type=float, default=float(env("LEAD_IN", 2.0)),
                   help="seconds between connecting and going live; the chime plays and mic audio "
                        "is discarded meanwhile; 0 = live at once [ANNOUNCE_LEAD_IN]")
    p.add_argument("--idle-timeout", type=float, default=float(env("IDLE_TIMEOUT", 5)),
                   help="seconds without audio packets before ending [ANNOUNCE_IDLE_TIMEOUT]")
    p.add_argument("--ice-servers", default=env("ICE_SERVERS", ""),
                   help="comma-separated STUN/TURN URLs for the server side [ANNOUNCE_ICE_SERVERS]")
    p.add_argument("--cors-origin", default=env("CORS_ORIGIN", "*"), help="[ANNOUNCE_CORS_ORIGIN]")
    p.add_argument("--cert", default=env("CERT"), help="TLS certificate (PEM) [ANNOUNCE_CERT]")
    p.add_argument("--key", default=env("KEY"), help="TLS private key (PEM) [ANNOUNCE_KEY]")
    p.add_argument("--device", default=env("DEVICE"),
                   help="sounddevice output name or index (see --list-devices) [ANNOUNCE_DEVICE]")
    p.add_argument("--pulse-sink", default=env("PULSE_SINK"),
                   help="PulseAudio sink name to play on (see `pactl list short sinks`) [ANNOUNCE_PULSE_SINK]")
    p.add_argument("--channels", type=int, choices=[1, 2], default=int(env("CHANNELS", 2)),
                   help="[ANNOUNCE_CHANNELS]")
    p.add_argument("--gain", type=float, default=float(env("GAIN", 1.0)),
                   help="linear gain at volume 100 [ANNOUNCE_GAIN]")
    p.add_argument("--volume", type=int, default=int(env("VOLUME", 100)),
                   help="initial volume 0-100 when no state is saved [ANNOUNCE_VOLUME]")
    p.add_argument("--state-file", default=env("STATE_FILE", str(Path(__file__).resolve().parent.parent / "state.json")),
                   help="where volume and mute are saved; empty = do not persist [ANNOUNCE_STATE_FILE]")
    p.add_argument("--jitter-ms", type=int, default=int(env("JITTER_MS", 60)),
                   help="jitter buffer target in ms [ANNOUNCE_JITTER_MS]")
    p.add_argument("--output-latency", type=float, default=float(env("OUTPUT_LATENCY", 0.05)),
                   help="sound card buffer in seconds; raise it if you hear clicks [ANNOUNCE_OUTPUT_LATENCY]")
    p.add_argument("--no-chime", action="store_true", default=env("CHIME", "1") == "0",
                   help="do not play the attention chime [ANNOUNCE_CHIME=0]")
    p.add_argument("--list-devices", action="store_true", help="print output devices and exit")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.verbose:
        for noisy in ("aioice", "aiortc"):
            logging.getLogger(noisy).setLevel(logging.WARNING)

    # Must be set before PortAudio connects to PulseAudio.
    if args.pulse_sink:
        os.environ["PULSE_SINK"] = args.pulse_sink

    import sounddevice as sd
    from aiohttp import web

    from .player import SpeakerPlayer
    from .server import AnnounceServer, Config, build_app

    if args.list_devices:
        print(sd.query_devices())
        return

    device = args.device
    if device is not None and device.isdigit():
        device = int(device)

    cfg = Config(
        host=args.host, port=args.port,
        tokens=[t.strip() for t in args.tokens.split(",") if t.strip()],
        busy_policy=args.busy_policy, max_duration=args.max_duration,
        idle_timeout=args.idle_timeout, lead_in=args.lead_in,
        ice_servers=[u.strip() for u in args.ice_servers.split(",") if u.strip()],
        cors_origin=args.cors_origin, cert=args.cert, key=args.key,
        gain=args.gain, volume=args.volume, state_file=args.state_file or None,
    )
    log = logging.getLogger("announce")
    if not cfg.tokens:
        log.warning("no ANNOUNCE_TOKENS set: anyone on the network can make announcements")

    player = SpeakerPlayer(device=device, channels=args.channels,
                           target_ms=args.jitter_ms, latency=args.output_latency, chime=not args.no_chime)
    app = build_app(AnnounceServer(cfg, player))

    ssl_ctx = None
    if cfg.cert and cfg.key:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(cfg.cert, cfg.key)
    scheme = "https" if ssl_ctx else "http"
    log.info("listening on %s://%s:%d (output: %s%s)", scheme, cfg.host, cfg.port,
             device if device is not None else "default",
             f", pulse sink {args.pulse_sink}" if args.pulse_sink else "")
    web.run_app(app, host=cfg.host, port=cfg.port, ssl_context=ssl_ctx, print=None)


if __name__ == "__main__":
    main()
