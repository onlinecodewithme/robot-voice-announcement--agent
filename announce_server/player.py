"""Low-latency speaker output with a small adaptive jitter buffer.

Audio arrives from the network in 20 ms frames on the asyncio thread and is
played by a PortAudio callback on its own thread. The buffer:

* primes to ``target_ms`` before playing, to absorb network jitter;
* when it grows past ``target_ms + slack``, it skips *quiet* chunks so latency
  falls back down without cutting speech;
* hard-trims the oldest audio if it ever passes ``max_ms``.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import threading

import numpy as np
import sounddevice as sd

log = logging.getLogger("announce.player")

SAMPLE_RATE = 48000


def make_chime(channels: int, volume: float = 0.35) -> np.ndarray:
    """Two-tone "ding-dong" chime (E5 then C5), 0.6 s, int16."""
    def tone(freq: float, dur: float) -> np.ndarray:
        t = np.arange(int(SAMPLE_RATE * dur)) / SAMPLE_RATE
        env = np.exp(-t * 6.0) * np.minimum(1.0, t / 0.005)  # 5 ms attack, decay
        sig = np.sin(2 * np.pi * freq * t) + 0.25 * np.sin(2 * np.pi * 2 * freq * t)
        return sig * env

    sig = np.concatenate([tone(659.25, 0.25), tone(523.25, 0.35)]) * volume
    pcm = (np.clip(sig, -1, 1) * 32767).astype(np.int16)
    return np.repeat(pcm[:, None], channels, axis=1)


class SpeakerPlayer:
    def __init__(
        self,
        device=None,
        channels: int = 2,
        gain: float = 1.0,
        target_ms: int = 60,
        slack_ms: int = 60,
        max_ms: int = 1000,
        latency: float | str = 0.05,
        silence_threshold: int = 300,
        chime: bool = True,
    ):
        self.device = device
        self.channels = channels
        self.gain = gain
        self.latency = latency
        self.silence_threshold = silence_threshold
        self._target = SAMPLE_RATE * target_ms // 1000
        self._slack = SAMPLE_RATE * slack_ms // 1000
        self._max = SAMPLE_RATE * max_ms // 1000
        self._chime_pcm = make_chime(channels)
        self.chime_enabled = chime

        self._lock = threading.Lock()
        self._chunks: collections.deque[tuple[np.ndarray, bool]] = collections.deque()
        self._offset = 0          # samples already consumed from _chunks[0]
        self._buffered = 0        # samples waiting in _chunks (minus _offset)
        self._priming = True
        self._ending = False
        self._chime: np.ndarray | None = None
        self._chime_pos = 0

        self._stream: sd.OutputStream | None = None
        self._close_task: asyncio.Task | None = None
        self.stats = {"underruns": 0, "dropped_quiet_ms": 0, "dropped_overflow_ms": 0}

    # ------------------------------------------------------------ lifecycle
    def begin(self, chime: bool | None = None) -> None:
        """Start a new announcement: flush old audio, open the device, chime.

        ``chime``: None = as configured, True = always, False = never.
        ``gain`` is read on every chunk, so changing it takes effect at once.
        """
        if chime is None:
            chime = self.chime_enabled
        if self._close_task and not self._close_task.done():
            self._close_task.cancel()
        with self._lock:
            self._chunks.clear()
            self._offset = self._buffered = 0
            self._priming = True
            self._ending = False
            self._chime = None
            if chime and self.gain > 0:
                self._chime = np.clip(self._chime_pcm.astype(np.float32) * self.gain,
                                      -32768, 32767).astype(np.int16)
            self._chime_pos = 0
            self.stats = {k: 0 for k in self.stats}
        if self._stream is None:
            self._stream = sd.OutputStream(
                samplerate=SAMPLE_RATE,
                channels=self.channels,
                dtype="int16",
                device=self.device,
                blocksize=SAMPLE_RATE // 100,  # 10 ms
                latency=self.latency,
                callback=self._callback,
            )
            self._stream.start()
            log.info("speaker opened: %s (latency %.0f ms)",
                     self._stream.device, self._stream.latency * 1000)

    def feed(self, pcm: np.ndarray) -> None:
        """Queue int16 PCM shaped (samples, channels)."""
        gain = self.gain
        if gain == 0:
            pcm = np.zeros_like(pcm)
        elif gain != 1.0:
            pcm = np.clip(pcm.astype(np.float32) * gain, -32768, 32767).astype(np.int16)
        quiet = int(np.abs(pcm).max(initial=0)) < self.silence_threshold
        with self._lock:
            self._chunks.append((pcm, quiet))
            self._buffered += len(pcm)
            # Hard cap (not while the chime plays: the start of speech queues up then).
            if self._chime is None:
                while self._buffered > self._max and len(self._chunks) > 1:
                    old, _ = self._chunks.popleft()
                    dropped = len(old) - self._offset
                    self._buffered -= dropped
                    self._offset = 0
                    self.stats["dropped_overflow_ms"] += dropped * 1000 // SAMPLE_RATE

    def end(self) -> None:
        """No more audio for this announcement: play out what is queued, then close."""
        with self._lock:
            self._ending = True
        loop = asyncio.get_running_loop()
        self._close_task = loop.create_task(self._close_when_drained())

    async def _close_when_drained(self) -> None:
        try:
            for _ in range(300):  # at most ~3 s
                with self._lock:
                    if self._buffered == 0 and self._chime is None:
                        break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.15)  # let the device play its own last block
            self.close()
        except asyncio.CancelledError:
            pass

    def close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None
            log.info("speaker closed (stats %s)", self.stats)

    def play_chime(self) -> bool:
        """Play only the chime (volume test). False when muted or at volume 0."""
        if self.gain <= 0:
            return False
        self.begin(chime=True)
        self.end()
        return True

    @property
    def buffered_ms(self) -> int:
        return self._buffered * 1000 // SAMPLE_RATE

    # ------------------------------------------------------- audio thread
    def _callback(self, outdata, frames, time_info, status) -> None:
        filled = 0
        with self._lock:
            if self._chime is not None:
                n = min(frames, len(self._chime) - self._chime_pos)
                outdata[:n] = self._chime[self._chime_pos:self._chime_pos + n]
                self._chime_pos += n
                filled = n
                if self._chime_pos >= len(self._chime):
                    self._chime = None

            if self._priming and (self._buffered >= self._target or self._ending):
                self._priming = False

            if not self._priming:
                while filled < frames and self._chunks:
                    chunk, quiet = self._chunks[0]
                    if (self._offset == 0 and quiet and len(self._chunks) > 1
                            and self._buffered > self._target + self._slack):
                        self._chunks.popleft()  # catch up on latency during a pause
                        self._buffered -= len(chunk)
                        self.stats["dropped_quiet_ms"] += len(chunk) * 1000 // SAMPLE_RATE
                        continue
                    n = min(frames - filled, len(chunk) - self._offset)
                    outdata[filled:filled + n] = chunk[self._offset:self._offset + n]
                    filled += n
                    self._offset += n
                    self._buffered -= n
                    if self._offset >= len(chunk):
                        self._chunks.popleft()
                        self._offset = 0
                if filled < frames and not self._ending and self._chime is None:
                    self._priming = True  # underrun: re-prime to absorb the jitter
                    self.stats["underruns"] += 1

        if filled < frames:
            outdata[filled:] = 0
