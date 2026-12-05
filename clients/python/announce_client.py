#!/usr/bin/env python3
"""Reference / test client for the announcement server.

Examples:
  python announce_client.py http://localhost:8080 --tone 3            # 3 s test tone
  python announce_client.py http://localhost:8080 --file speech.wav   # play a file
  python announce_client.py http://localhost:8080 --mic --duration 10 # live microphone (PulseAudio)
  python announce_client.py http://localhost:8080 --whip --tone 2     # use raw WHIP signaling

Speaker volume (no announcement is made):
  python announce_client.py http://localhost:8080 --get-volume
  python announce_client.py http://localhost:8080 --set-volume 60 --test-volume
  python announce_client.py http://localhost:8080 --mute             # or --unmute
"""

from __future__ import annotations

import argparse
import asyncio
import fractions
import json
import sys
import time

import aiohttp
import numpy as np
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaPlayer
from av import AudioFrame


class ToneTrack(MediaStreamTrack):
    """440 Hz beeps, 20 ms frames, paced in real time."""
    kind = "audio"

    def __init__(self, freq: float = 440.0, volume: float = 0.2):
        super().__init__()
        self.freq, self.volume = freq, volume
        self.pts = 0
        self.start = None

    async def recv(self) -> AudioFrame:
        rate, n = 48000, 960
        if self.start is None:
            self.start = time.time()
        wait = self.start + self.pts / rate - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        t = (np.arange(n) + self.pts) / rate
        on = (t % 1.0) < 0.6  # 0.6 s beep, 0.4 s pause
        pcm = (np.sin(2 * np.pi * self.freq * t) * self.volume * 32767 * on).astype(np.int16)
        frame = AudioFrame.from_ndarray(pcm.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate, frame.pts, frame.time_base = rate, self.pts, fractions.Fraction(1, rate)
        self.pts += n
        return frame


class LeadInGate(MediaStreamTrack):
    """Sends silence until open() is called, then the real source.

    The server discards audio during its lead-in (while the chime plays), so a
    real app keeps the user waiting; this does the same for files and tones.
    """
    kind = "audio"

    def __init__(self, source: MediaStreamTrack):
        super().__init__()
        self.source = source
        self.is_open = False
        self.pts = 0
        self.start = None

    def open(self) -> None:
        self.is_open = True

    async def recv(self) -> AudioFrame:
        if self.is_open:
            frame = await self.source.recv()
        else:
            rate, n = 48000, 960
            if self.start is None:
                self.start = time.time()
            wait = self.start + self.pts / rate - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            frame = AudioFrame.from_ndarray(np.zeros((1, n), np.int16), format="s16", layout="mono")
            frame.sample_rate = rate
        # One continuous timeline across the switch.
        frame.pts, frame.time_base = self.pts, fractions.Fraction(1, frame.sample_rate)
        self.pts += frame.samples
        return frame


async def wait_gathering(pc: RTCPeerConnection) -> None:
    # aiortc gathers candidates inside setLocalDescription, so this returns at once.
    while pc.iceGatheringState != "complete":
        await asyncio.sleep(0.05)


async def volume(args) -> int:
    headers = {"X-Client-Name": args.name}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"
    url = args.server.rstrip("/") + "/api/v1/volume"
    change = {}
    if args.set_volume is not None:
        change["volume"] = args.set_volume
    if args.mute or args.unmute:
        change["muted"] = bool(args.mute)
    async with aiohttp.ClientSession(headers=headers) as http:
        calls = [("PUT", url, change)] if change else []
        if args.get_volume or not (change or args.test_volume):
            calls.append(("GET", url, None))
        if args.test_volume:
            calls.append(("POST", url + "/test", None))
        for method, u, body in calls:
            async with http.request(method, u, json=body, ssl=False) as res:
                print(f"{method} {u.split('/api/v1')[1]}: HTTP {res.status} {await res.text()}")
                if res.status >= 400:
                    return 1
    return 0


async def run(args) -> int:
    if args.mic:
        source = MediaPlayer("default", format="pulse")
        track = source.audio
    elif args.file:
        source = MediaPlayer(args.file)
        track = source.audio
    else:
        track = ToneTrack()
    gate = LeadInGate(track)

    pc = RTCPeerConnection()
    pc.addTransceiver(gate, direction="sendonly")
    await pc.setLocalDescription(await pc.createOffer())
    await wait_gathering(pc)

    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    base = args.server.rstrip("/")
    async with aiohttp.ClientSession() as http:
        if args.whip:
            req = http.post(f"{base}/api/v1/announce", data=pc.localDescription.sdp,
                            headers={**headers, "Content-Type": "application/sdp",
                                     "X-Client-Name": args.name}, ssl=False)
        else:
            req = http.post(f"{base}/api/v1/announce", ssl=False, headers=headers,
                            json={"type": "offer", "sdp": pc.localDescription.sdp,
                                  "client": {"name": args.name, "platform": "python"}})
        async with req as res:
            text = await res.text()
            if res.status != 201:
                print(f"server refused: HTTP {res.status} {text}", file=sys.stderr)
                await pc.close()
                return 1
            location = res.headers["Location"]
            lead_in = int(res.headers.get("X-Lead-In-Ms", 0)) / 1000
            answer = text if args.whip else json.loads(text)["sdp"]
        await pc.setRemoteDescription(RTCSessionDescription(sdp=answer, type="answer"))
        for _ in range(200):  # the lead-in clock starts once connected
            if pc.connectionState in ("connected", "failed", "closed"):
                break
            await asyncio.sleep(0.05)
        print(f"session {location} — {pc.connectionState}, lead-in {lead_in:.1f} s", flush=True)
        await asyncio.sleep(lead_in)
        gate.open()
        print("live — sending audio", flush=True)

        duration = args.tone if not (args.mic or args.file) else args.duration
        ended = asyncio.Event()
        if args.file:
            track.on("ended", ended.set)
        try:
            await asyncio.wait_for(ended.wait(), timeout=duration)
        except asyncio.TimeoutError:
            pass

        async with http.delete(f"{base}{location}", headers=headers, ssl=False) as res:
            print(f"ended: HTTP {res.status}")
    await pc.close()
    return 0


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("server", help="e.g. http://192.168.1.20:8080")
    p.add_argument("--token", default="")
    p.add_argument("--name", default="python-client")
    p.add_argument("--whip", action="store_true", help="raw application/sdp signaling")
    src = p.add_mutually_exclusive_group()
    src.add_argument("--tone", type=float, default=3.0, help="seconds of test tone (default)")
    src.add_argument("--file", help="audio file to send")
    src.add_argument("--mic", action="store_true", help="send the default PulseAudio microphone")
    p.add_argument("--duration", type=float, default=600, help="max seconds for --mic/--file")
    vol = p.add_argument_group("speaker volume (instead of announcing)")
    vol.add_argument("--get-volume", action="store_true")
    vol.add_argument("--set-volume", type=int, metavar="0-100")
    mute = vol.add_mutually_exclusive_group()
    mute.add_argument("--mute", action="store_true")
    mute.add_argument("--unmute", action="store_true")
    vol.add_argument("--test-volume", action="store_true", help="play the chime at the current volume")
    args = p.parse_args()
    volume_mode = args.get_volume or args.set_volume is not None or args.mute or args.unmute or args.test_volume
    sys.exit(asyncio.run(volume(args) if volume_mode else run(args)))


if __name__ == "__main__":
    main()
