"""HTTP signaling + WebRTC receive side of the announcement server.

Signaling follows WHIP (RFC 9725): the client POSTs an SDP offer and gets the
SDP answer back, then DELETEs the session URL when the user releases the
button. A JSON variant of the same exchange is offered for convenience.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import av
from aiohttp import web
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError

from . import compat
from .player import SpeakerPlayer

compat.apply()
log = logging.getLogger("announce")

API = "/api/v1"
STATIC_DIR = Path(__file__).parent / "static"
SDK_DIR = Path(__file__).resolve().parent.parent / "clients" / "web"


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8080
    tokens: list[str] = field(default_factory=list)
    busy_policy: str = "reject"          # reject | preempt
    max_duration: float = 120.0          # seconds per announcement
    lead_in: float = 2.0                 # seconds after connecting: chime plays, mic audio is discarded
    connect_timeout: float = 15.0        # offer accepted -> media must flow by then
    idle_timeout: float = 5.0            # no audio packets for this long -> end
    ice_servers: list[str] = field(default_factory=list)
    cors_origin: str = "*"
    gain: float = 1.0                    # gain at volume 100
    volume: int = 100                    # initial volume when no saved state
    state_file: str | None = None        # where volume/mute persist across restarts
    cert: str | None = None
    key: str | None = None


class ApiError(web.HTTPException):
    def __init__(self, status: int, code: str, message: str, **extra):
        self.status_code = status
        super().__init__(
            text=json.dumps({"error": code, "message": message, **extra}),
            content_type="application/json",
        )


@dataclass
class Session:
    id: str
    pc: RTCPeerConnection
    client: dict
    remote: str
    created: float = field(default_factory=time.time)
    connected_at: float | None = None
    audio_started: float | None = None
    open_at: float | None = None          # mic audio is played from this time on
    ended: bool = False
    end_reason: str | None = None
    tasks: list[asyncio.Task] = field(default_factory=list)

    def info(self) -> dict:
        now = time.time()
        return {
            "id": self.id,
            "client": self.client,
            "state": ("connecting" if not self.audio_started
                      else "lead-in" if now < (self.open_at or 0) else "playing"),
            "started_at": self.created,
            "duration_s": round(now - (self.audio_started or now), 1),
        }


class AnnounceServer:
    def __init__(self, cfg: Config, player: SpeakerPlayer):
        self.cfg = cfg
        self.player = player
        self.active: Session | None = None
        self._lock = asyncio.Lock()
        self.volume = max(0, min(100, int(cfg.volume)))
        self.muted = False
        self._load_state()
        self._apply_volume()

    # ------------------------------------------------------------ volume
    def _apply_volume(self) -> None:
        # Squared curve: the slider feels even to the ear (50 = -12 dB, 25 = -24 dB).
        self.player.gain = 0.0 if self.muted else self.cfg.gain * (self.volume / 100) ** 2

    def volume_info(self) -> dict:
        return {"volume": self.volume, "muted": self.muted}

    def _load_state(self) -> None:
        path = self.cfg.state_file
        if not path or not os.path.exists(path):
            return
        try:
            with open(path) as f:
                state = json.load(f)
            self.volume = max(0, min(100, int(state.get("volume", self.volume))))
            self.muted = bool(state.get("muted", False))
            log.info("restored volume %d%s from %s", self.volume, " (muted)" if self.muted else "", path)
        except (OSError, ValueError, TypeError) as exc:
            log.warning("ignoring unreadable state file %s: %s", path, exc)

    def _save_state(self) -> None:
        path = self.cfg.state_file
        if not path:
            return
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.volume_info(), f)
            os.replace(tmp, path)
        except OSError as exc:
            log.warning("could not save state to %s: %s", path, exc)

    # ------------------------------------------------------------ helpers
    def _check_auth(self, request: web.Request) -> None:
        if not self.cfg.tokens:
            return
        header = request.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else request.query.get("token", "")
        if not any(secrets.compare_digest(token, t) for t in self.cfg.tokens):
            raise ApiError(401, "unauthorized", "Missing or invalid bearer token.")

    def _rtc_config(self) -> RTCConfiguration:
        return RTCConfiguration(iceServers=[RTCIceServer(urls=u) for u in self.cfg.ice_servers])

    def _busy_error(self) -> ApiError:
        return ApiError(409, "busy", "Another announcement is in progress.",
                        active=self.active.info() if self.active else None,
                        retry_after_s=1)

    # ------------------------------------------------------------ routes
    async def create_session(self, request: web.Request) -> web.Response:
        self._check_auth(request)

        whip = request.content_type == "application/sdp"
        client: dict = {}
        if whip:
            sdp = await request.text()
            if request.headers.get("X-Client-Name"):
                client["name"] = request.headers["X-Client-Name"][:100]
        elif request.content_type == "application/json":
            try:
                body = await request.json()
            except json.JSONDecodeError:
                raise ApiError(400, "bad_request", "Body is not valid JSON.")
            sdp = body.get("sdp", "")
            if body.get("type", "offer") != "offer":
                raise ApiError(400, "bad_request", "type must be 'offer'.")
            if isinstance(body.get("client"), dict):
                client = {k: str(v)[:100] for k, v in body["client"].items()}
        else:
            raise ApiError(415, "unsupported_media_type",
                           "Send Content-Type application/sdp (WHIP) or application/json.")

        if "m=audio" not in sdp:
            raise ApiError(400, "bad_offer", "The SDP offer has no audio section.")
        if "a=candidate" not in sdp:
            raise ApiError(400, "bad_offer",
                           "The SDP offer has no ICE candidates. Wait for ICE gathering to "
                           "complete before sending the offer (trickle ICE is not supported).")

        async with self._lock:
            if self.active and not self.active.ended:
                if self.cfg.busy_policy == "preempt":
                    await self._end(self.active, "preempted")
                else:
                    raise self._busy_error()

            sid = uuid.uuid4().hex
            pc = RTCPeerConnection(self._rtc_config())
            session = Session(sid, pc, client, request.remote or "?")
            self.active = session
            self._wire(session)
            try:
                await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
                await pc.setLocalDescription(await pc.createAnswer())
            except Exception as exc:  # malformed SDP, no common codec, ...
                await self._end(session, "bad-offer")
                raise ApiError(400, "bad_offer", f"Could not negotiate: {exc}")

        session.tasks.append(asyncio.create_task(self._watchdog(session)))
        log.info("session %s created from %s client=%s", sid[:8], session.remote, client or "-")

        location = f"{API}/announce/{sid}"
        answer = pc.localDescription.sdp
        lead_in_ms = int(self.cfg.lead_in * 1000)
        if whip:
            return web.Response(status=201, text=answer, content_type="application/sdp",
                                headers={"Location": location, "X-Lead-In-Ms": str(lead_in_ms)})
        return web.json_response(
            {"id": sid, "type": "answer", "sdp": answer, "location": location,
             "lead_in_ms": lead_in_ms, "max_duration_s": self.cfg.max_duration},
            status=201, headers={"Location": location, "X-Lead-In-Ms": str(lead_in_ms)})

    async def delete_session(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        sid = request.match_info["sid"]
        if not self.active or self.active.id != sid:
            raise ApiError(404, "not_found", "No such active session.")
        await self._end(self.active, "client-ended")
        return web.Response(status=200)

    async def patch_session(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        raise ApiError(405, "trickle_not_supported",
                       "Trickle ICE is not supported; send a complete offer.")

    async def status(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        a = self.active if self.active and not self.active.ended else None
        return web.json_response({
            "busy": a is not None,
            "active": a.info() if a else None,
            "busy_policy": self.cfg.busy_policy,
            "max_duration_s": self.cfg.max_duration,
            **self.volume_info(),
        })

    async def get_volume(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        return web.json_response(self.volume_info())

    async def set_volume(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ApiError(400, "bad_request", "Body must be JSON, e.g. {\"volume\": 70}.")
        if not isinstance(body, dict) or not ({"volume", "muted"} & body.keys()):
            raise ApiError(400, "bad_request", "Send at least one of: volume (0-100), muted (true/false).")
        volume, muted = self.volume, self.muted
        if "volume" in body:
            v = body["volume"]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100:
                raise ApiError(400, "bad_request", "volume must be a number from 0 to 100.")
            volume = round(v)
        if "muted" in body:
            if not isinstance(body["muted"], bool):
                raise ApiError(400, "bad_request", "muted must be true or false.")
            muted = body["muted"]
        self.volume, self.muted = volume, muted
        self._apply_volume()
        self._save_state()
        log.info("volume set to %d%s by %s (%s)", self.volume, " (muted)" if self.muted else "",
                 request.remote, request.headers.get("X-Client-Name", "-")[:100])
        return web.json_response(self.volume_info())

    async def test_volume(self, request: web.Request) -> web.Response:
        self._check_auth(request)
        if self.active and not self.active.ended:
            raise self._busy_error()
        if not self.player.play_chime():
            raise ApiError(409, "muted", "Volume is 0 or muted; nothing to play.", **self.volume_info())
        return web.json_response({"played": True, **self.volume_info()})

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    # ------------------------------------------------------------ media
    def _wire(self, s: Session) -> None:
        @s.pc.on("track")
        def on_track(track):
            if track.kind == "audio":
                s.tasks.append(asyncio.create_task(self._consume_audio(s, track)))
            else:
                s.tasks.append(asyncio.create_task(self._discard(track)))

        @s.pc.on("connectionstatechange")
        async def on_state():
            state = s.pc.connectionState
            log.info("session %s connection %s", s.id[:8], state)
            if state == "connected" and s.connected_at is None:
                # The client starts its lead-in countdown at the same moment.
                s.connected_at = time.time()
            if state in ("failed", "closed"):
                await self._end(s, f"connection-{state}")

    async def _consume_audio(self, s: Session, track) -> None:
        layout = "stereo" if self.player.channels == 2 else "mono"
        resampler = av.AudioResampler(format="s16", layout=layout, rate=48000)
        reason = "track-ended"
        try:
            while True:
                timeout = self.cfg.idle_timeout if s.audio_started else self.cfg.connect_timeout
                frame = await asyncio.wait_for(track.recv(), timeout)
                if s.ended:
                    return
                now = time.time()
                if not s.audio_started:
                    s.audio_started = now
                    # Open 100 ms early so the first syllable after the countdown is never clipped.
                    s.open_at = (s.connected_at or now) + max(0.0, self.cfg.lead_in - 0.1)
                    log.info("session %s audio started (%s Hz, %s), lead-in %.1f s", s.id[:8],
                             frame.sample_rate, frame.layout.name, self.cfg.lead_in)
                    self.player.begin()
                if now < s.open_at:
                    continue  # lead-in: the chime is playing; drop mic audio so nothing queues up
                for out in resampler.resample(frame):
                    self.player.feed(out.to_ndarray().reshape(-1, self.player.channels))
        except asyncio.TimeoutError:
            reason = "idle-timeout"
        except MediaStreamError:
            pass
        except asyncio.CancelledError:
            return
        except Exception:
            log.exception("session %s audio error", s.id[:8])
            reason = "audio-error"
        await self._end(s, reason)

    @staticmethod
    async def _discard(track) -> None:
        try:
            while True:
                await track.recv()
        except (MediaStreamError, asyncio.CancelledError):
            pass

    async def _watchdog(self, s: Session) -> None:
        try:
            deadline = time.time() + self.cfg.connect_timeout
            while not s.audio_started:
                if time.time() > deadline:
                    await self._end(s, "connect-timeout")
                    return
                await asyncio.sleep(0.1)
            await asyncio.sleep(max(0.0, self.cfg.max_duration - (time.time() - s.audio_started)))
            await self._end(s, "max-duration")
        except asyncio.CancelledError:
            pass

    async def _end(self, s: Session, reason: str) -> None:
        if s.ended:
            return
        s.ended = True
        s.end_reason = reason
        if self.active is s:
            self.active = None
        me = asyncio.current_task()
        for t in s.tasks:
            if t is not me:
                t.cancel()
        if s.audio_started:
            self.player.end()
        await s.pc.close()
        played = time.time() - s.audio_started if s.audio_started else 0.0
        log.info("session %s ended: %s (audio %.1f s)", s.id[:8], reason, played)

    async def shutdown(self, app=None) -> None:
        if self.active:
            await self._end(self.active, "server-shutdown")
        self.player.close()


# ---------------------------------------------------------------- app
def build_app(server: AnnounceServer) -> web.Application:
    cfg = server.cfg

    @web.middleware
    async def cors(request: web.Request, handler):
        if request.method == "OPTIONS":
            resp = web.Response(status=204)
        else:
            try:
                resp = await handler(request)
            except web.HTTPException as exc:
                resp = exc
        resp.headers["Access-Control-Allow-Origin"] = cfg.cors_origin
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-Client-Name"
        resp.headers["Access-Control-Expose-Headers"] = "Location, X-Lead-In-Ms"
        if isinstance(resp, web.HTTPException):
            raise resp
        return resp

    app = web.Application(middlewares=[cors])
    app.router.add_post(f"{API}/announce", server.create_session)
    app.router.add_delete(f"{API}/announce/{{sid}}", server.delete_session)
    app.router.add_patch(f"{API}/announce/{{sid}}", server.patch_session)
    app.router.add_get(f"{API}/status", server.status)
    app.router.add_get(f"{API}/volume", server.get_volume)
    app.router.add_put(f"{API}/volume", server.set_volume)
    app.router.add_post(f"{API}/volume/test", server.test_volume)
    app.router.add_get("/healthz", server.health)
    app.router.add_get("/", lambda r: web.FileResponse(STATIC_DIR / "index.html"))
    app.router.add_get("/sdk/announce-client.js",
                       lambda r: web.FileResponse(SDK_DIR / "announce-client.js"))
    app.on_shutdown.append(server.shutdown)
    return app
