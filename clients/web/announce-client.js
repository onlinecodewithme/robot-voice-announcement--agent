/**
 * AnnounceClient — push-to-talk client for the WebRTC announcement server.
 *
 *   import { AnnounceClient } from "./announce-client.js";
 *   const client = new AnnounceClient({ serverUrl: "https://speaker.local:8443", token: "..." });
 *   button.onpointerdown = () => client.start();
 *   button.onpointerup   = () => client.stop();
 *
 * States reported through onStateChange:
 *   idle → connecting → chime → live → stopping → idle      (or → error)
 * "chime" lasts client.leadInMs (2 s by default): the speakers play the attention tone
 * and the server discards microphone audio. Show a countdown; the user speaks at "live".
 */

export class AnnounceError extends Error {
  constructor(code, message, status, details) {
    super(message);
    this.code = code;       // "busy", "unauthorized", "mic_denied", "network", "ice_failed", ...
    this.status = status;   // HTTP status when the server answered
    this.details = details; // server JSON body when present
  }
}

export class AnnounceClient {
  constructor({
    serverUrl,
    token = "",
    clientName = "web",
    iceServers = [],
    iceGatheringTimeoutMs = 2000,
    audioConstraints = { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    onStateChange = () => {},
  }) {
    this.serverUrl = serverUrl.replace(/\/+$/, "");
    this.token = token;
    this.clientName = clientName;
    this.iceServers = iceServers;
    this.iceGatheringTimeoutMs = iceGatheringTimeoutMs;
    this.audioConstraints = audioConstraints;
    this.onStateChange = onStateChange;
    this.state = "idle";
    this.leadInMs = 0;
    this._pc = null;
    this._stream = null;
    this._location = null;
    this._stopRequested = false;
  }

  _setState(state, error) {
    this.state = state;
    this.onStateChange(state, error);
  }

  _headers(extra = {}) {
    return this.token ? { Authorization: `Bearer ${this.token}`, ...extra } : extra;
  }

  /** The microphone MediaStream once warmUp()/start() has opened it (e.g. for a level meter). */
  get mediaStream() {
    return this._stream;
  }

  /** Ask for the microphone ahead of time so the first press is instant. */
  async warmUp() {
    if (!this._stream) {
      this._stream = await navigator.mediaDevices.getUserMedia({ audio: this.audioConstraints });
      this._stream.getAudioTracks().forEach((t) => (t.enabled = false));
    }
  }

  /** Start an announcement. Resolves when the user can speak (state "live"). */
  async start() {
    if (["connecting", "chime", "live"].includes(this.state)) return;
    this._stopRequested = false;
    this._setState("connecting");
    try {
      try {
        await this.warmUp();
      } catch (e) {
        throw new AnnounceError("mic_denied", `Microphone unavailable: ${e.message}`);
      }
      const track = this._stream.getAudioTracks()[0];
      track.enabled = true;

      const pc = new RTCPeerConnection({ iceServers: this.iceServers });
      this._pc = pc;
      pc.addTransceiver(track, { direction: "sendonly", streams: [this._stream] });
      await pc.setLocalDescription(await pc.createOffer());
      await this._waitForIceGathering(pc);

      let res;
      try {
        res = await fetch(`${this.serverUrl}/api/v1/announce`, {
          method: "POST",
          headers: this._headers({ "Content-Type": "application/json" }),
          body: JSON.stringify({
            type: "offer",
            sdp: pc.localDescription.sdp,
            client: { name: this.clientName, platform: "web" },
          }),
        });
      } catch (e) {
        throw new AnnounceError("network", `Server unreachable: ${e.message}`);
      }
      const body = await res.json().catch(() => ({}));
      if (res.status !== 201) {
        throw new AnnounceError(body.error || "http_error", body.message || `HTTP ${res.status}`, res.status, body);
      }
      this._location = body.location;
      await pc.setRemoteDescription({ type: "answer", sdp: body.sdp });
      await this._waitForConnected(pc);
      const lost = (code, message) => {
        if (this.state !== "live" && this.state !== "chime") return;
        this._teardown();
        this._setState("error", new AnnounceError(code, message));
      };
      let disconnectTimer = null;
      pc.onconnectionstatechange = () => {
        clearTimeout(disconnectTimer);
        if (["failed", "closed"].includes(pc.connectionState)) {
          lost("connection_lost", "Connection to the speaker was lost.");
        } else if (pc.connectionState === "disconnected") {
          disconnectTimer = setTimeout(() => lost("connection_lost", "Connection to the speaker was lost."), 3000);
        }
      };
      // The server cuts announcements off at max_duration_s; end in step with it.
      this._limitTimer = setTimeout(
        () => lost("max_duration", "The announcement reached its time limit."),
        (body.max_duration_s || 120) * 1000,
      );
      // Lead-in: the server plays the chime and drops mic audio until it ends.
      this.leadInMs = Number(body.lead_in_ms ?? 0);
      if (this._stopRequested) {
        this._setState("chime"); // released while connecting: end right away
        return await this.stop();
      }
      if (this.leadInMs > 0) {
        this._setState("chime");
        await new Promise((resolve) => {
          this._leadInDone = resolve;
          this._leadInTimer = setTimeout(resolve, this.leadInMs);
        });
        if (this.state !== "chime") return; // released or lost during the lead-in
      }
      this._setState("live");
    } catch (e) {
      await this._teardown();
      const err = e instanceof AnnounceError ? e : new AnnounceError("unknown", e.message);
      this._setState("error", err);
      throw err;
    }
  }

  /** End the announcement (button released). Safe to call at any time. */
  async stop() {
    this._stopRequested = true;
    if (this.state !== "live" && this.state !== "chime") return; // start() calls stop() once connected
    this._setState("stopping");
    await this._teardown();
    this._setState("idle");
  }

  // ------------------------------------------------------------ speaker volume
  /** Resolves to { volume: 0-100, muted: boolean }. */
  getVolume() {
    return this._api("GET", "/api/v1/volume");
  }

  /** Change the speaker volume and/or mute: setVolume({ volume: 70 }), setVolume({ muted: true }). */
  setVolume({ volume, muted } = {}) {
    const body = {};
    if (volume !== undefined) body.volume = volume;
    if (muted !== undefined) body.muted = muted;
    return this._api("PUT", "/api/v1/volume", body);
  }

  /** Play the chime at the current volume. Rejects with code "busy" or "muted". */
  testVolume() {
    return this._api("POST", "/api/v1/volume/test");
  }

  async _api(method, path, body) {
    let res;
    try {
      res = await fetch(`${this.serverUrl}${path}`, {
        method,
        headers: this._headers({ "X-Client-Name": this.clientName, ...(body ? { "Content-Type": "application/json" } : {}) }),
        body: body ? JSON.stringify(body) : undefined,
      });
    } catch (e) {
      throw new AnnounceError("network", `Server unreachable: ${e.message}`);
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new AnnounceError(data.error || "http_error", data.message || `HTTP ${res.status}`, res.status, data);
    return data;
  }

  /** Release the microphone completely (e.g. when leaving the page). */
  dispose() {
    this._cleanup();
    this._stream?.getTracks().forEach((t) => t.stop());
    this._stream = null;
  }

  async _teardown() {
    const location = this._location;
    this._cleanup();
    if (location) {
      await fetch(`${this.serverUrl}${location}`, { method: "DELETE", headers: this._headers(), keepalive: true })
        .catch(() => {}); // the server also times out on its own
    }
  }

  _cleanup() {
    clearTimeout(this._limitTimer);
    clearTimeout(this._leadInTimer);
    this._leadInDone?.(); // wake a start() waiting on the lead-in
    this._leadInDone = null;
    this._stream?.getAudioTracks().forEach((t) => (t.enabled = false));
    if (this._pc) {
      this._pc.onconnectionstatechange = null;
      this._pc.close();
    }
    this._pc = null;
    this._location = null;
  }

  _waitForIceGathering(pc) {
    if (pc.iceGatheringState === "complete") return Promise.resolve();
    return new Promise((resolve) => {
      const done = () => { pc.removeEventListener("icegatheringstatechange", check); resolve(); };
      const check = () => pc.iceGatheringState === "complete" && done();
      pc.addEventListener("icegatheringstatechange", check);
      setTimeout(done, this.iceGatheringTimeoutMs); // go with what we have
    });
  }

  _waitForConnected(pc, timeoutMs = 10000) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new AnnounceError("ice_failed", "Timed out connecting to the speaker.")), timeoutMs);
      const check = () => {
        if (pc.connectionState === "connected") { clearTimeout(timer); resolve(); }
        else if (pc.connectionState === "failed") {
          clearTimeout(timer);
          reject(new AnnounceError("ice_failed", "Could not establish a media connection."));
        }
      };
      pc.onconnectionstatechange = check;
      check();
    });
  }
}
