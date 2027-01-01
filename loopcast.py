"""
LoopCast - stream whatever your Windows laptop is playing to a Sonos speaker.

How it works
  1. Captures the laptop's default output device with WASAPI loopback.
  2. Encodes the PCM (raw WAV, or MP3 via lameenc).
  3. Serves it as a never-ending stream over HTTP on the LAN.
  4. Tells the chosen Sonos player (via its UPnP API) to tune into that stream.

Sonos players have no Bluetooth *receiver* (Ray/Beam/Five/One), so WiFi
streaming is the only way to get arbitrary laptop audio onto them.

Delay: our side (capture + encode + HTTP) is well under 100 ms. The delay you
hear is the Sonos player's own network-stream buffer, which it fills before it
starts playing and then holds for the life of the stream. The only lever we
have is the stream format (how many *seconds* of audio its byte-count buffer
holds) and prefilling that buffer with silence so playback starts right away.
"""

import array
import json
import math
import os
import queue
import socket
import struct
import threading
import time
import tkinter as tk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import ttk

import lameenc
import numpy as np
import pyaudiowpatch as pa
import soco

try:
    import comtypes
    from pycaw.pycaw import AudioUtilities
except Exception:  # noqa: BLE001  (pycaw is Windows-only; keep the rest importable)
    comtypes = None
    AudioUtilities = None

APP_NAME = "LoopCast"
APP_VERSION = "1.5.0"
APP_AUTHOR = "Michael Colby"
APP_URL = "https://github.com/mgcolby/LoopCast"
HTTP_PORT = 5555
SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_SAMPLE = 2
FRAMES_PER_CHUNK = 1152          # one MP3 frame at 48 kHz (24 ms)
BITRATE_KBPS = 320
CLIENT_QUEUE_SECONDS = 0.75      # per-client backlog before we drop; also caps delay creep after a stall
DEBUG = bool(os.environ.get("LOOPCAST_DEBUG"))
MAX_COMPENSATION_DB = 40.0       # never boost more than this; below ~1% Windows volume we warn instead

# Measured on a Sonos Ray (S2 97.1), laptop silent, real-time paced stream:
#   WAV over http://            -> PLAYING after ~0.5 s, ~0.2 s of audio buffered
#   MP3 over x-rincon-mp3radio  -> PLAYING after ~5 s,   ~4.9 s of audio buffered
# The buffered seconds ARE the delay you hear. Prefilling MP3 with silence makes
# it start instantly without changing that delay; WAV needs none.


# --------------------------------------------------------------------------- #
# Codecs
# --------------------------------------------------------------------------- #
class WavCodec:
    """Raw 16-bit PCM in a WAV wrapper with a 'huge file' header. No encoder delay."""

    name = "wav"
    label = "Low delay (WAV)"
    path = "/stream.wav"
    content_type = "audio/wav"
    uri_scheme = "http"
    bytes_per_second = SAMPLE_RATE * CHANNELS * BYTES_PER_SAMPLE
    prefill_seconds = 0.0

    def header(self):
        data_size = 0xFFFFFFFF - 36
        return b"RIFF" + struct.pack("<I", data_size + 36) + b"WAVE" + b"fmt " + struct.pack(
            "<IHHIIHH", 16, 1, CHANNELS, SAMPLE_RATE,
            SAMPLE_RATE * CHANNELS * BYTES_PER_SAMPLE, CHANNELS * BYTES_PER_SAMPLE, 16,
        ) + b"data" + struct.pack("<I", data_size)

    def encode(self, pcm):
        return pcm

    def silence(self, seconds):
        frames = int(seconds * SAMPLE_RATE)
        return b"\x00" * (frames * CHANNELS * BYTES_PER_SAMPLE)


class Mp3Codec:
    """MP3 via LAME. ~1/8 the bandwidth of WAV; a few frames of encoder delay."""

    name = "mp3"
    label = "Robust (MP3, ~5 s delay)"
    path = "/stream.mp3"
    content_type = "audio/mpeg"
    uri_scheme = "x-rincon-mp3radio"
    bytes_per_second = BITRATE_KBPS * 1000 // 8
    # Sonos radio mode gates on BOTH ~2.5 s of wall time and ~4.9 s of audio. A 2 s
    # prefill hits both together: PLAYING in ~3 s instead of ~5.5 s, same 4.9 s delay.
    # (4.5 s was tried and made the delay 7 s, since it over-filled the buffer.)
    prefill_seconds = 2.0

    def __init__(self):
        self._enc = self._new_encoder()

    @staticmethod
    def _new_encoder():
        enc = lameenc.Encoder()
        enc.set_bit_rate(BITRATE_KBPS)
        enc.set_in_sample_rate(SAMPLE_RATE)
        enc.set_channels(CHANNELS)
        enc.set_quality(2)   # high quality; 320 kbps is near-transparent
        return enc

    def header(self):
        return b""

    def encode(self, pcm):
        return self._enc.encode(pcm)

    def silence(self, seconds):
        # Encode with a throwaway encoder so the live stream's state is untouched.
        enc = self._new_encoder()
        chunk = b"\x00" * (FRAMES_PER_CHUNK * CHANNELS * BYTES_PER_SAMPLE)
        n = int(seconds * SAMPLE_RATE / FRAMES_PER_CHUNK)
        return b"".join(enc.encode(chunk) for _ in range(n)) + enc.flush()


# (MP3 over plain http:// was tried: Sonos still buffers ~5 s for it, so no gain.)
CODECS = {c.name: c for c in (WavCodec, Mp3Codec)}
for _c in CODECS.values():
    _c.file_mode = _c.uri_scheme == "http"   # file mode: Sonos buffer is tiny, so WE add the cushion
DEFAULT_BUFFER_SECONDS = 1.0                 # cushion prefilled on connect for file-mode codecs
BUFFER_CHOICES = [0.3, 0.5, 1.0, 1.5, 2.0, 3.0]


# --------------------------------------------------------------------------- #
# Audio capture + encode + fan-out
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Equalizer (original implementation: slider curve -> linear-phase FIR -> FFT convolution)
# --------------------------------------------------------------------------- #
EQ_BANDS_HZ = [31, 63, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
EQ_RANGE_DB = 12.0
EQ_PRESETS = {
    "Flat":               [0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    "Bass boost":         [6, 5, 4, 2, 0, 0, 0, 0, 0, 0],
    "Treble boost":       [0, 0, 0, 0, 0, 0, 2, 4, 5, 6],
    "Loudness (quiet listening)": [5, 4, 2, 0, -1, -1, 0, 2, 4, 5],
    "Vocal / podcast":    [-3, -2, 0, 2, 4, 4, 3, 1, 0, -2],
    "Tame harsh video":   [1, 1, 0, 0, 0, -1, -3, -4, -3, -2],
}


class Equalizer:
    """10-band graphic EQ applied to the stream.

    Design: the band gains (dB) are interpolated on a log-frequency axis into a
    smooth magnitude curve, the curve is shifted down so its peak is 0 dB (auto
    preamp: boosts can never clip), and a windowed linear-phase FIR is derived
    from it. Processing is FFT overlap-add, one 8192-point transform pair per
    channel per 24 ms chunk, about 2 % of a core.
    Group delay is (TAPS-1)/2 samples, ~85 ms at 48 kHz.
    """

    TAPS = 8191
    FFT = 16384

    def __init__(self, rate=SAMPLE_RATE, channels=CHANNELS):
        self.rate = rate
        self.channels = channels
        self.gains = [0.0] * len(EQ_BANDS_HZ)
        self.preamp_db = 0.0
        self.enabled = False
        self._H = None
        self._acc = np.zeros((self.FFT, channels), dtype=np.float64)
        self.set_gains(self.gains)

    # -- design -------------------------------------------------------------
    def curve_db(self, gains, freqs):
        """Smooth dB curve through the band gains, evaluated at freqs (Hz)."""
        x = np.log2(np.asarray(EQ_BANDS_HZ, dtype=float))
        g = np.asarray(gains, dtype=float)
        f = np.maximum(np.asarray(freqs, dtype=float), 1.0)
        return np.interp(np.log2(f), x, g, left=g[0], right=g[-1])

    def set_gains(self, gains):
        gains = [float(min(EQ_RANGE_DB, max(-EQ_RANGE_DB, g))) for g in gains]
        self.gains = gains
        if all(abs(g) < 1e-6 for g in gains):
            self.enabled = False
            self.preamp_db = 0.0
            self._H = None
            return
        freqs = np.fft.rfftfreq(self.FFT, 1.0 / self.rate)
        db = self.curve_db(gains, freqs)
        self.preamp_db = -max(0.0, float(db.max()))        # keep the peak at 0 dBFS
        mag = 10.0 ** ((db + self.preamp_db) / 20.0)
        mag[0] = mag[1]                                     # no DC weirdness
        h = np.fft.irfft(mag, n=self.FFT)                   # zero-phase impulse, wrapped
        half = self.TAPS // 2
        h = np.concatenate([h[-half:], h[:half + 1]])       # centre it -> linear phase
        h *= np.hanning(self.TAPS)
        self._H = np.fft.rfft(h, n=self.FFT)[:, None]       # (FFT/2+1, 1) for broadcasting
        self.enabled = True

    # -- processing ---------------------------------------------------------
    def process(self, pcm_bytes):
        """int16 interleaved PCM in, same out. Bypass when flat."""
        H = self._H
        if H is None:
            return pcm_bytes
        x = np.frombuffer(pcm_bytes, dtype=np.int16).reshape(-1, self.channels).astype(np.float64)
        out = np.empty_like(x)
        step = self.FFT - self.TAPS + 1                     # max frames per transform
        for i in range(0, len(x), step):
            blk = x[i:i + step]
            n = len(blk)
            y = np.fft.irfft(np.fft.rfft(blk, n=self.FFT, axis=0) * H, n=self.FFT, axis=0)
            self._acc += y
            out[i:i + n] = self._acc[:n]
            self._acc = np.concatenate([self._acc[n:], np.zeros((n, self.channels))])
        np.clip(out, -32768, 32767, out=out)
        return out.astype(np.int16).tobytes()


class VolumeMonitor:
    """Tracks the default output device's master volume (in dB) and mute state.

    Windows applies the master volume BEFORE the loopback tap, so a slider at 50 %
    hands us a signal ~10 dB down. We capture in float (nothing is lost to the cut)
    and multiply the exact cut back out, so the Sonos always gets full-scale audio
    and the Sonos volume is the only volume that matters.
    """

    def __init__(self):
        self.gain = 1.0
        self.db = 0.0
        self.muted = False
        self.available = AudioUtilities is not None
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        if not self.available or self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name="volume", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None

    def _loop(self):
        comtypes.CoInitialize()
        try:
            while not self._stop.is_set():
                try:
                    ev = AudioUtilities.GetSpeakers().EndpointVolume
                    db = float(ev.GetMasterVolumeLevel())
                    muted = bool(ev.GetMute())
                    comp = min(-db, MAX_COMPENSATION_DB)
                    self.db, self.muted, self.gain = db, muted, 10 ** (comp / 20.0)
                except Exception:  # noqa: BLE001
                    self.gain, self.db, self.muted = 1.0, 0.0, False
                self._stop.wait(0.5)
        finally:
            comtypes.CoUninitialize()


class Client:
    __slots__ = ("queue", "bytes_sent", "connected_at", "dropped", "last_drop_log")

    def __init__(self, maxsize):
        self.queue = queue.Queue(maxsize=maxsize)
        self.bytes_sent = 0
        self.connected_at = time.monotonic()
        self.dropped = 0
        self.last_drop_log = 0.0


class AudioBroadcaster:
    """Captures loopback audio, encodes it, and fans the bytes out to HTTP clients."""

    def __init__(self, on_status, codec, queue_seconds=CLIENT_QUEUE_SECONDS):
        self.on_status = on_status
        self.codec = codec
        self.queue_seconds = queue_seconds
        self._clients = {}
        self._clients_lock = threading.Lock()
        self._pcm_queue = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._threads = []
        self.running = False
        self.volume = VolumeMonitor()
        self.eq = Equalizer()
        self.clipped = 0          # samples clipped after compensation (diagnostic)
        self.measured_delay_s = None   # audio the speaker held when it started playing (= the delay)
        self.target_name = ""

    def lipsync_info(self):
        """What the browser lip-sync script reads from /lipsync.json."""
        eq_s = (Equalizer.TAPS - 1) / 2 / SAMPLE_RATE if self.eq.enabled else 0.0
        base = self.measured_delay_s
        return {
            "app": APP_NAME, "version": APP_VERSION,
            "streaming": bool(self.running),
            "speaker": self.target_name,
            "measured": base is not None,
            "delay_ms": int(round(((base if base is not None else 0.0) + eq_s) * 1000)),
            "eq_ms": int(round(eq_s * 1000)),
        }

    # -- client plumbing -----------------------------------------------------
    def add_client(self):
        chunk_bytes = max(1, self.codec.bytes_per_second * FRAMES_PER_CHUNK // SAMPLE_RATE)
        maxsize = int(self.queue_seconds * self.codec.bytes_per_second / chunk_bytes)
        c = Client(maxsize)
        with self._clients_lock:
            self._clients[id(c)] = c
        return c

    def remove_client(self, c):
        with self._clients_lock:
            self._clients.pop(id(c), None)

    def clients(self):
        with self._clients_lock:
            return list(self._clients.values())

    def client_count(self):
        return len(self.clients())

    def _broadcast(self, data):
        if not data:
            return
        for c in self.clients():
            q = c.queue
            try:
                q.put_nowait(data)
            except queue.Full:
                # Slow consumer: drop the oldest chunk so latency never grows unbounded.
                c.dropped += 1
                now = time.monotonic()
                if now - c.last_drop_log > 5:
                    c.last_drop_log = now
                    log(f"stall: listener not reading for >{self.queue_seconds:.1f}s, dropping audio "
                        f"(total dropped chunks {c.dropped}) - network between laptop and speaker stalled")
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(data)
                except queue.Full:
                    pass

    # -- lifecycle -----------------------------------------------------------
    def start(self):
        if self.running:
            return
        self._stop.clear()
        self.running = True
        self.volume.start()
        self._threads = [
            threading.Thread(target=self._capture_loop, name="capture", daemon=True),
            threading.Thread(target=self._encode_loop, name="encode", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def stop(self):
        self._stop.set()
        self.running = False
        self.volume.stop()
        for t in self._threads:
            t.join(timeout=3)
        self._threads = []
        while not self._pcm_queue.empty():
            try:
                self._pcm_queue.get_nowait()
            except queue.Empty:
                break

    # -- capture -------------------------------------------------------------
    def _find_loopback(self, p):
        """Loopback device that mirrors the current default output device."""
        wasapi = p.get_host_api_info_by_type(pa.paWASAPI)
        default_out = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
        for lb in p.get_loopback_device_info_generator():
            if default_out["name"] in lb["name"]:
                return lb
        for lb in p.get_loopback_device_info_generator():
            return lb
        raise RuntimeError("No WASAPI loopback device found")

    def _capture_loop(self):
        p = pa.PyAudio()
        stream = None
        try:
            lb = self._find_loopback(p)
            self.on_status(f"Capturing: {lb['name']}")
            native_rate = int(lb["defaultSampleRate"])
            native_ch = int(lb["maxInputChannels"]) or CHANNELS

            def callback(in_data, frame_count, time_info, status):
                if self._stop.is_set():
                    return (None, pa.paComplete)
                pcm = self._float_to_int16(in_data, self.volume.gain)
                pcm = self._to_stream_format(pcm, native_ch, native_rate)
                try:
                    self._pcm_queue.put_nowait(pcm)
                except queue.Full:
                    pass
                return (None, pa.paContinue)

            stream = p.open(
                format=pa.paFloat32,
                channels=native_ch,
                rate=native_rate,
                input=True,
                input_device_index=lb["index"],
                frames_per_buffer=FRAMES_PER_CHUNK,
                stream_callback=callback,
            )
            stream.start_stream()
            while not self._stop.is_set() and stream.is_active():
                time.sleep(0.1)
        except Exception as exc:  # noqa: BLE001
            self.on_status(f"Capture error: {exc}")
            self.running = False
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass
            p.terminate()

    def _float_to_int16(self, data, gain):
        """float32 PCM -> int16 bytes with gain applied; counts clipped samples."""
        f = array.array("f")
        f.frombytes(data)
        if gain != 1.0:
            scale = 32767.0 * gain
            out = array.array("h", bytes(len(f) * 2))
            clipped = 0
            for i, v in enumerate(f):
                x = v * scale
                if x > 32767.0:
                    x = 32767.0
                    clipped += 1
                elif x < -32768.0:
                    x = -32768.0
                    clipped += 1
                out[i] = int(x)
            if clipped:
                self.clipped += clipped
            return out.tobytes()
        out = array.array("h", (int(v * 32767.0) if -1.0 <= v <= 1.0 else (32767 if v > 0 else -32768) for v in f))
        return out.tobytes()

    @staticmethod
    def _to_stream_format(data, channels, rate):
        """Coerce captured PCM to 48 kHz stereo int16. Loopback devices are 48k/2ch
        in practice; this guards the odd mono or >2ch endpoint."""
        if channels == CHANNELS and rate == SAMPLE_RATE:
            return data
        n = len(data) // 2
        samples = struct.unpack(f"<{n}h", data)
        frames = [samples[i : i + channels] for i in range(0, n, channels)]
        if channels == 1:
            frames = [(f[0], f[0]) for f in frames]
        else:
            frames = [(f[0], f[1]) for f in frames]
        if rate != SAMPLE_RATE:
            out, ratio = [], rate / SAMPLE_RATE
            total = int(len(frames) / ratio)
            for i in range(total):
                out.append(frames[min(int(i * ratio), len(frames) - 1)])
            frames = out
        flat = [s for f in frames for s in f]
        return struct.pack(f"<{len(flat)}h", *flat)

    # -- encode --------------------------------------------------------------
    def _encode_loop(self):
        """Emit audio at exactly real time.

        WASAPI loopback delivers nothing while no app is rendering, so we must
        synthesise silence, and it must be paced by the wall clock: Sonos plays at
        48 kHz regardless and will stall and rebuffer if we under-deliver. While
        real audio flows we follow the capture clock and re-anchor the schedule;
        only once capture has been quiet for SLACK chunks do we start paying the
        schedule down with silence.
        """
        silence = b"\x00" * (FRAMES_PER_CHUNK * CHANNELS * BYTES_PER_SAMPLE)
        chunk_s = FRAMES_PER_CHUNK / SAMPLE_RATE
        slack = 3                                  # ~72 ms jitter allowance
        emitted = 0
        anchor = time.monotonic()
        gap_start = None                           # when the source last went quiet
        had_audio = False
        while not self._stop.is_set():
            try:
                pcm = self._pcm_queue.get(timeout=chunk_s)
            except queue.Empty:
                pcm = None
            if pcm is not None:
                if gap_start is not None:
                    gap = time.monotonic() - gap_start
                    if gap > 0.3 and had_audio:
                        log(f"source: laptop audio resumed after a {gap:.1f}s silence (the app streamed silence meanwhile)")
                    gap_start = None
                had_audio = True
                self._broadcast(self.codec.encode(self.eq.process(pcm)))
                emitted += 1
                # Real audio is flowing: clear any schedule debt (never run ahead of it).
                anchor = max(anchor, time.monotonic() - emitted * chunk_s)
                continue
            if gap_start is None:
                gap_start = time.monotonic()
            due = int((time.monotonic() - anchor) / chunk_s) - slack
            if due - emitted > int(0.5 / chunk_s):
                # We are >0.5 s behind real time: the capture callback or this thread was starved.
                log(f"stall: laptop side fell {(due - emitted) * chunk_s:.1f}s behind real time (CPU or audio driver hiccup)")
            while emitted < due and not self._stop.is_set():
                self._broadcast(self.codec.encode(self.eq.process(silence)))
                emitted += 1


# --------------------------------------------------------------------------- #
# HTTP stream server
# --------------------------------------------------------------------------- #
def make_handler(broadcaster, prefill_seconds):
    codec = broadcaster.codec

    class StreamHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *args):
            if DEBUG:
                print(f"[http {self.client_address[0]}] " + (fmt % args), flush=True)

        def _debug_request(self):
            if DEBUG:
                hdrs = {k: v for k, v in self.headers.items()
                        if k.lower() in ("range", "user-agent", "icy-metadata", "connection")}
                print(f"[http {self.client_address[0]}] {self.command} {self.path} {hdrs}", flush=True)

        def _ok(self):
            return self.path.split("?")[0] == codec.path

        def _headers(self):
            self.send_response(200)
            self.send_header("Content-Type", codec.content_type)
            self.send_header("icy-name", f"{APP_NAME} - Laptop Audio")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Connection", "close")
            self.end_headers()

        def do_HEAD(self):
            self._debug_request()
            if not self._ok():
                self.send_error(404)
                return
            self._headers()

        def do_GET(self):
            self._debug_request()
            if self.path.split("?")[0] == "/lipsync.json":
                import json as _json
                body = _json.dumps(broadcaster.lipsync_info()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if not self._ok():
                self.send_error(404)
                return
            self._headers()
            c = broadcaster.add_client()
            try:
                head = codec.header()
                if prefill_seconds > 0:
                    head += codec.silence(prefill_seconds)
                if head:
                    self.wfile.write(head)
                    self.wfile.flush()
                    c.bytes_sent += len(head)
                while True:
                    try:
                        data = c.queue.get(timeout=5)
                    except queue.Empty:
                        if not broadcaster.running:
                            break
                        continue
                    self.wfile.write(data)
                    self.wfile.flush()
                    c.bytes_sent += len(data)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError) as exc:
                if DEBUG:
                    print(f"[http {self.client_address[0]}] closed: {exc!r}", flush=True)
            finally:
                broadcaster.remove_client(c)
                if DEBUG:
                    print(f"[http {self.client_address[0]}] disconnected after "
                          f"{time.monotonic() - c.connected_at:.1f}s, {c.bytes_sent} bytes", flush=True)

    return StreamHandler


class _StrictServer(ThreadingHTTPServer):
    # HTTPServer sets allow_reuse_address, which on Windows lets two processes bind the
    # same port and silently splits connections between them. We want bind() to fail.
    allow_reuse_address = False


class StreamServer:
    """Binds the preferred port, or the next free one if another instance holds it."""

    def __init__(self, broadcaster, port=HTTP_PORT, prefill_seconds=None):
        if prefill_seconds is None:
            prefill_seconds = broadcaster.codec.prefill_seconds
        handler = make_handler(broadcaster, prefill_seconds)
        self._server = None
        for candidate in list(range(port, port + 20)) + [0]:
            try:
                self._server = _StrictServer(("0.0.0.0", candidate), handler)
                break
            except OSError:
                continue
        if self._server is None:
            raise RuntimeError("No free port for the audio stream")
        self.port = self._server.server_address[1]
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._server.shutdown()
        self._server.server_close()


def local_ip_for(target_ip):
    """The LAN address this machine uses to reach the speaker (works with VPNs/Tailscale)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target_ip, 1400))
        return s.getsockname()[0]
    finally:
        s.close()


def link_quality(ip, samples=12, timeout=0.6, port=1400):
    """How healthy the path to one speaker is right now: (lost fraction 0..1, median round trip ms).
    Measured with TCP connects to the speaker's own control port: needs no admin rights, sees the
    same WiFi hop the audio takes, and a lost probe is a lost probe (no ICMP guesswork)."""
    rtts, lost = [], 0
    for _ in range(samples):
        t0 = time.monotonic()
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                rtts.append((time.monotonic() - t0) * 1000.0)
        except OSError:
            lost += 1
        time.sleep(0.1)
    rtts.sort()
    return lost / samples, (rtts[len(rtts) // 2] if rtts else float("inf"))


def pick_group_leader(members, coordinator, measure=link_quality):
    """Measure every speaker in a group at the same time. Returns (best, report) where report is
    [(zone, loss, ms), ...]. Best = fewest lost probes, then lowest round trip. The current
    leader keeps the job unless someone is clearly better: 10 points less loss, or less than
    half the round trip. Marginal wins are not worth regrouping for."""
    results = {}

    def probe(z):
        results[z.uid] = measure(z.ip_address)

    threads = [threading.Thread(target=probe, args=(z,), daemon=True) for z in members]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    report = [(z,) + tuple(results.get(z.uid, (1.0, float("inf")))) for z in members]
    cur = next((r for r in report if r[0].uid == coordinator.uid), None)
    top = min(report, key=lambda r: (r[1], r[2]))
    if cur is None or top[0].uid == cur[0].uid:
        return coordinator, report
    clearly_better = cur[1] > top[1] + 0.1 or cur[2] > top[2] * 2 + 20
    return (top[0] if clearly_better else coordinator), report


def stream_uri(codec, ip, port=HTTP_PORT):
    return f"{codec.uri_scheme}://{ip}:{port}{codec.path}"


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.resizable(False, False)
        self.zones = {}
        self.zone = None
        self.broadcaster = None
        self.server = None
        self.settings = load_settings()
        self.eq_gains = list(self.settings.get("eq", {}).get("gains", EQ_PRESETS["Flat"]))
        if len(self.eq_gains) != len(EQ_BANDS_HZ):
            self.eq_gains = list(EQ_PRESETS["Flat"])
        self.eq_window = None
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self.discover)
        self.after(1000, self._poll)

    def _build(self):
        pad = {"padx": 10, "pady": 6}
        frame = ttk.Frame(self, padding=12)
        frame.grid()

        ttk.Label(frame, text="Speaker").grid(row=0, column=0, sticky="w", **pad)
        self.speaker_var = tk.StringVar()
        self.speaker_box = ttk.Combobox(frame, textvariable=self.speaker_var, state="readonly", width=34)
        self.speaker_box.grid(row=0, column=1, sticky="we", **pad)
        self.speaker_box.bind("<<ComboboxSelected>>", lambda _e: self._on_speaker_pick())
        ttk.Button(frame, text="Rescan", command=self.discover, width=8).grid(row=0, column=2, **pad)

        chk = ttk.Frame(frame)
        chk.grid(row=1, column=0, columnspan=3, sticky="w", **pad)
        self.group_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(chk, text="Play on the whole Sonos group this speaker belongs to",
                        variable=self.group_var).grid(row=0, column=0, sticky="w")
        self.lead_var = tk.BooleanVar(value=bool(self.settings.get("best_leader", True)))
        ttk.Checkbutton(chk, text="Let the best-connected speaker lead the group (links measured at Start)",
                        variable=self.lead_var).grid(row=1, column=0, sticky="w", pady=(4, 0))

        ttk.Label(frame, text="Format").grid(row=2, column=0, sticky="w", **pad)
        self.codec_var = tk.StringVar(value=self.settings.get("format", WavCodec.label))
        self.codec_box = ttk.Combobox(frame, textvariable=self.codec_var, state="readonly", width=34,
                                      values=[c.label for c in CODECS.values()])
        self.codec_box.grid(row=2, column=1, sticky="we", **pad)

        ttk.Label(frame, text="Buffer").grid(row=3, column=0, sticky="w", **pad)
        self.buffer_var = tk.StringVar(value=self.settings.get("buffer", f"{DEFAULT_BUFFER_SECONDS:g} s"))
        self.buffer_box = ttk.Combobox(frame, textvariable=self.buffer_var, state="readonly", width=34,
                                       values=[f"{b:g} s" for b in BUFFER_CHOICES])
        self.buffer_box.grid(row=3, column=1, sticky="we", **pad)
        ttk.Label(frame, text="= delay. Bigger survives longer WiFi hiccups.", foreground="#888").grid(
            row=3, column=2, sticky="w", padx=(0, 10))

        ttk.Label(frame, text="Volume").grid(row=4, column=0, sticky="w", **pad)
        self.volume = tk.IntVar(value=25)
        self.volume_scale = ttk.Scale(frame, from_=0, to=100, orient="horizontal",
                                      variable=self.volume, command=self._on_volume)
        self.volume_scale.grid(row=4, column=1, sticky="we", **pad)
        self.volume_label = ttk.Label(frame, text="25", width=4)
        self.volume_label.grid(row=4, column=2, sticky="w", **pad)

        btns = ttk.Frame(frame)
        btns.grid(row=5, column=0, columnspan=3, pady=(10, 4))
        self.toggle_btn = ttk.Button(btns, text="Start streaming", command=self.toggle, width=20)
        self.toggle_btn.grid(row=0, column=0, padx=(0, 8))
        self.eq_btn = ttk.Button(btns, text="Equalizer", command=self.open_eq, width=14)
        self.eq_btn.grid(row=0, column=1, padx=(0, 8))
        ttk.Button(btns, text="About", command=self.open_about, width=8).grid(row=0, column=2)
        self._refresh_eq_button()

        self.status = tk.StringVar(value="Looking for Sonos speakers...")
        ttk.Label(frame, textvariable=self.status, wraplength=420, foreground="#555").grid(
            row=6, column=0, columnspan=3, sticky="w", **pad)

        ttk.Label(frame, text="Laptop audio -> WiFi -> Sonos. Breaking up? Raise the buffer one step, or pick the Robust format.",
                  foreground="#888", wraplength=420).grid(row=7, column=0, columnspan=3, sticky="w", padx=10)

    # -- helpers -------------------------------------------------------------
    def set_status(self, text):
        if text != getattr(self, "_last_status", None):
            self._last_status = text
            log(f"status: {text}")
        self.after(0, lambda: self.status.set(text))

    def _codec(self):
        for c in CODECS.values():
            if c.label == self.codec_var.get():
                return c()
        return WavCodec()

    def _buffer_seconds(self):
        try:
            return float(self.buffer_var.get().split()[0])
        except (ValueError, IndexError):
            return DEFAULT_BUFFER_SECONDS

    @property
    def streaming(self):
        return self.broadcaster is not None and self.broadcaster.running

    def discover(self):
        self.set_status("Looking for Sonos speakers...")
        threading.Thread(target=self._discover_worker, daemon=True).start()

    def _discover_worker(self):
        found = soco.discover(timeout=6) or set()
        zones = {}
        for z in sorted(found, key=lambda z: z.player_name):
            try:
                model = z.get_speaker_info().get("model_name", "")
            except Exception:  # noqa: BLE001
                model = ""
            zones[f"{z.player_name}  ({model})"] = z

        def apply():
            self.zones = zones
            names = list(zones)
            self.speaker_box["values"] = names
            if names:
                current = self.speaker_var.get() or self.settings.get("speaker", "")
                self.speaker_var.set(current if current in names else names[0])
                self._on_speaker_pick()
                self.set_status(f"Found {len(names)} speaker(s). Pick one and press Start.")
            else:
                self.set_status("No Sonos speakers found. Is the laptop on the same WiFi?")
        self.after(0, apply)

    def _on_speaker_pick(self):
        self.zone = self.zones.get(self.speaker_var.get())
        if self.zone is not None:
            try:
                v = self.zone.volume
                self.volume.set(v)
                self.volume_label.config(text=str(v))
            except Exception:  # noqa: BLE001
                pass

    def _on_volume(self, _value):
        v = int(float(_value))
        self.volume_label.config(text=str(v))
        if self.zone is None:
            return
        target = self.zone.group.coordinator if self.group_var.get() else self.zone
        threading.Thread(target=self._set_volume, args=(target, v), daemon=True).start()

    @staticmethod
    def _set_volume(zone, v):
        try:
            zone.volume = v
        except Exception:  # noqa: BLE001
            pass

    def _target_zone(self):
        """Who to tell to play: the group coordinator or the speaker itself."""
        if self.zone is None:
            return None
        if self.group_var.get():
            group = self.zone.group
            if self.lead_var.get():
                return self._best_leader(group)
            return group.coordinator
        if not self.zone.is_coordinator:
            self.zone.unjoin()
        return self.zone

    def _best_leader(self, group):
        """The group leader is the only speaker that pulls the stream, and it re-sends a copy to
        every member over WiFi. If the weakest link leads, the whole group drops. Measure, and
        hand the lead to the strongest speaker when the current one is clearly worse."""
        coord = group.coordinator
        members = [m for m in group.members if getattr(m, "is_visible", True)]
        if len(members) < 2:
            return coord
        self.set_status("Measuring each grouped speaker's WiFi link...")
        best, report = pick_group_leader(members, coord)
        desc = ", ".join(f"{z.player_name} {loss * 100:.0f}% loss {ms:.0f} ms" if ms != float("inf")
                         else f"{z.player_name} unreachable"
                         for z, loss, ms in sorted(report, key=lambda r: r[0].player_name))
        if best.uid == coord.uid:
            log(f"leader: {desc} -> {coord.player_name} keeps leading")
            return coord
        log(f"leader: {desc} -> {best.player_name} leads instead of {coord.player_name}")
        self.set_status(f"Regrouping so {best.player_name} leads (best WiFi link)...")
        try:
            best.unjoin()
        except Exception as exc:  # noqa: BLE001
            log(f"leader: {best.player_name} could not leave the group: {type(exc).__name__}")
            return coord
        for z in members:
            if z.uid != best.uid:
                try:
                    z.join(best)
                except Exception as exc:  # noqa: BLE001
                    log(f"leader: {z.player_name} could not join {best.player_name}: {type(exc).__name__}")
        time.sleep(1.0)
        return best

    # -- start / stop --------------------------------------------------------
    def toggle(self):
        if self.streaming:
            self.stop_stream()
        else:
            self.start_stream()

    def start_stream(self):
        if self.zone is None:
            self.set_status("Pick a speaker first.")
            return
        self.toggle_btn.config(state="disabled")
        self.codec_box.config(state="disabled")
        self.buffer_box.config(state="disabled")
        threading.Thread(target=self._start_worker, daemon=True).start()

    def _start_worker(self):
        try:
            target = self._target_zone()
            ip = local_ip_for(target.ip_address)
            codec = self._codec()
            prefill = self._buffer_seconds() if codec.file_mode else codec.prefill_seconds
            self.broadcaster = AudioBroadcaster(self.set_status, codec, queue_seconds=prefill + 0.75)
            self.broadcaster.eq.set_gains(self.eq_gains)
            self.server = StreamServer(self.broadcaster, prefill_seconds=prefill)
            self._persist()
            self.server.start()
            self.broadcaster.start()
            time.sleep(0.3)
            port = self.server.port
            self._play = (target, stream_uri(codec, ip, port), codec.uri_scheme != "http")
            self._last_resume = 0.0
            log(f"start: {target.player_name} <- {self._play[1]} codec={codec.name} buffer={prefill:g}s")
            self.broadcaster.target_name = target.player_name
            target.play_uri(self._play[1], title=f"{APP_NAME} - Laptop Audio", force_radio=self._play[2])
            threading.Thread(target=self._measure_delay, args=(target, self.broadcaster), daemon=True).start()
            self.after(0, lambda: self.toggle_btn.config(text="Stop streaming", state="normal"))
            self.set_status(f"Streaming to {target.player_name} ({codec.name.upper()}) from {ip}:{port}")
        except Exception as exc:  # noqa: BLE001
            self._teardown()
            self.after(0, lambda: self.toggle_btn.config(text="Start streaming", state="normal"))
            self.after(0, lambda: self.codec_box.config(state="readonly"))
            self.after(0, lambda: self.buffer_box.config(state="readonly"))
            self.set_status(f"Could not start: {exc}")

    def stop_stream(self):
        self.toggle_btn.config(state="disabled")
        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self):
        play = getattr(self, "_play", None)
        self._play = None
        try:
            if self.zone is not None:
                if play is not None:
                    target = play[0]
                else:
                    target = self.zone.group.coordinator if self.group_var.get() else self.zone
                try:
                    target.stop()
                except Exception:  # noqa: BLE001
                    z = self._rebind_target(target)
                    if z is not None:
                        try:
                            z.stop()
                        except Exception:  # noqa: BLE001
                            pass
        finally:
            self._teardown()
            self.after(0, lambda: self.toggle_btn.config(text="Start streaming", state="normal"))
            self.after(0, lambda: self.codec_box.config(state="readonly"))
            self.after(0, lambda: self.buffer_box.config(state="readonly"))
            self.set_status("Stopped.")

    def _teardown(self):
        if self.broadcaster is not None:
            self.broadcaster.stop()
            self.broadcaster = None
        if self.server is not None:
            try:
                self.server.stop()
            except Exception:  # noqa: BLE001
                pass
            self.server = None

    # -- about / licenses ----------------------------------------------------
    def open_about(self):
        w = tk.Toplevel(self)
        w.title(f"About {APP_NAME}")
        w.resizable(False, False)
        f = ttk.Frame(w, padding=16)
        f.grid()
        ttk.Label(f, text=f"{APP_NAME} {APP_VERSION}", font=("Segoe UI", 14, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(f, text="Play your Windows PC's audio on Sonos speakers over WiFi.").grid(row=1, column=0, sticky="w", pady=(2, 10))
        ttk.Label(f, text=f"Copyright (c) 2026 {APP_AUTHOR}. MIT License.").grid(row=2, column=0, sticky="w")
        link = ttk.Label(f, text=APP_URL, foreground="#1a5fb4", cursor="hand2")
        link.grid(row=3, column=0, sticky="w", pady=(0, 10))
        link.bind("<Button-1>", lambda _e: __import__("webbrowser").open(APP_URL))
        ttk.Label(f, text="Built with open-source libraries, each under its own license. "
                          "Sonos is a trademark of Sonos, Inc.; this app is not affiliated with Sonos.",
                  wraplength=420, foreground="#555").grid(row=4, column=0, sticky="w")
        row = ttk.Frame(f)
        row.grid(row=5, column=0, sticky="w", pady=(12, 0))
        ttk.Button(row, text="LoopCast license", command=lambda: self._show_text(
            f"{APP_NAME} license", _read_resource("LICENSE", "MIT License. See the project page."))).grid(row=0, column=0, padx=(0, 8))
        ttk.Button(row, text="Third-party licenses", command=lambda: self._show_text(
            "Third-party licenses", _read_resource("THIRD_PARTY_LICENSES.txt",
            _read_resource("THIRD_PARTY_NOTICES.md", "See THIRD_PARTY_NOTICES.md in the project.")))).grid(row=0, column=1)

    def _show_text(self, title, text):
        w = tk.Toplevel(self)
        w.title(title)
        w.geometry("760x560")
        txt = tk.Text(w, wrap="word", font=("Consolas", 9))
        sb = ttk.Scrollbar(w, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.insert("1.0", text)
        txt.configure(state="disabled")
        txt.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        w.grid_rowconfigure(0, weight=1)
        w.grid_columnconfigure(0, weight=1)

    # -- equalizer -----------------------------------------------------------
    def _persist(self):
        self.settings.update({
            "speaker": self.speaker_var.get(), "format": self.codec_var.get(),
            "buffer": self.buffer_var.get(), "eq": {"gains": self.eq_gains},
            "best_leader": bool(self.lead_var.get()),
        })
        save_settings(self.settings)

    def _refresh_eq_button(self):
        on = any(abs(g) > 1e-6 for g in self.eq_gains)
        self.eq_btn.config(text="Equalizer (on)" if on else "Equalizer")

    def _apply_eq(self):
        if self.broadcaster is not None:
            self.broadcaster.eq.set_gains(self.eq_gains)
        self._refresh_eq_button()
        self._persist()
        if self.eq_window is not None:
            pre = Equalizer().curve_db(self.eq_gains, EQ_BANDS_HZ)
            self.eq_preamp.set(f"Headroom trim: {-max(0.0, float(pre.max())):.1f} dB (automatic, prevents clipping)")

    def open_eq(self):
        if self.eq_window is not None and self.eq_window.winfo_exists():
            self.eq_window.lift()
            return
        w = tk.Toplevel(self)
        w.title("LoopCast Equalizer")
        w.resizable(False, False)
        self.eq_window = w
        frame = ttk.Frame(w, padding=12)
        frame.grid()

        top = ttk.Frame(frame)
        top.grid(row=0, column=0, columnspan=len(EQ_BANDS_HZ), sticky="we", pady=(0, 8))
        ttk.Label(top, text="Preset").grid(row=0, column=0, padx=(0, 6))
        self.eq_preset_var = tk.StringVar(value="Custom")
        preset_box = ttk.Combobox(top, textvariable=self.eq_preset_var, state="readonly", width=26,
                                  values=list(EQ_PRESETS))
        preset_box.grid(row=0, column=1)
        preset_box.bind("<<ComboboxSelected>>", lambda _e: self._eq_load_preset(self.eq_preset_var.get()))
        ttk.Button(top, text="Flat", width=8, command=lambda: self._eq_load_preset("Flat")).grid(row=0, column=2, padx=(8, 0))

        self.eq_scales, self.eq_labels = [], []
        for i, hz in enumerate(EQ_BANDS_HZ):
            var = tk.DoubleVar(value=self.eq_gains[i])
            lab = ttk.Label(frame, text=f"{self.eq_gains[i]:+.0f}", width=4, anchor="center")
            lab.grid(row=1, column=i)
            sc = ttk.Scale(frame, from_=EQ_RANGE_DB, to=-EQ_RANGE_DB, orient="vertical", length=160, variable=var,
                           command=lambda v, i=i: self._eq_slider(i, v))
            sc.grid(row=2, column=i, padx=6)
            ttk.Label(frame, text=f"{hz // 1000}k" if hz >= 1000 else str(hz), anchor="center").grid(row=3, column=i)
            self.eq_scales.append(var)
            self.eq_labels.append(lab)

        self.eq_preamp = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.eq_preamp, foreground="#777").grid(
            row=4, column=0, columnspan=len(EQ_BANDS_HZ), sticky="w", pady=(10, 0))
        ttk.Label(frame, text="Applies to the stream live. dB per band; 0 = untouched. Settings are remembered.",
                  foreground="#999").grid(row=5, column=0, columnspan=len(EQ_BANDS_HZ), sticky="w", pady=(4, 0))
        self._apply_eq()
        self._eq_after = None
        w.protocol("WM_DELETE_WINDOW", lambda: (w.destroy(), setattr(self, "eq_window", None)))

    def _eq_slider(self, i, value):
        v = round(float(value) * 2) / 2.0          # 0.5 dB steps
        self.eq_gains[i] = v
        self.eq_labels[i].config(text=f"{v:+.1f}" if v % 1 else f"{v:+.0f}")
        self.eq_preset_var.set("Custom")
        # debounce the FIR redesign while dragging
        if getattr(self, "_eq_after", None):
            self.after_cancel(self._eq_after)
        self._eq_after = self.after(60, self._apply_eq)

    def _eq_load_preset(self, name):
        gains = EQ_PRESETS.get(name)
        if gains is None:
            return
        self.eq_gains = [float(g) for g in gains]
        for i, g in enumerate(self.eq_gains):
            self.eq_scales[i].set(g)
            self.eq_labels[i].config(text=f"{g:+.0f}")
        self.eq_preset_var.set(name)
        self._apply_eq()

    def _rebind_target(self, old):
        """A speaker that dropped off WiFi often comes back with a new IP. Find it again by name."""
        try:
            found = soco.discover(timeout=5) or set()
        except Exception:  # noqa: BLE001
            found = set()
        for z in found:
            if z.player_name == old.player_name:
                if z.ip_address != old.ip_address:
                    log(f"rebind: {old.player_name} moved {old.ip_address} -> {z.ip_address} (speaker rejoined the network)")
                else:
                    log(f"rebind: {old.player_name} reachable again at {z.ip_address}")
                # refresh every reference we hold
                if self.zone is not None and self.zone.player_name == old.player_name:
                    self.zone = z
                for k, v in list(self.zones.items()):
                    if v.player_name == old.player_name:
                        self.zones[k] = z
                play = getattr(self, "_play", None)
                if play and play[0].player_name == old.player_name:
                    self._play = (z, play[1], play[2])
                return z
        log(f"rebind: {old.player_name} not found on the network right now")
        return None

    def _measure_delay(self, target, bc):
        """Right after a play command: poll fast, and at the first PLAYING take the audio
        the speaker has pulled but not yet played. That is the delay the viewer hears."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < 25 and bc.running:
            try:
                st = target.get_current_transport_info().get("current_transport_state")
            except Exception:  # noqa: BLE001
                st = None
            if st == "PLAYING":
                sent = max((c.bytes_sent for c in bc.clients()), default=0)
                sec = max(0.0, (sent - len(bc.codec.header())) / bc.codec.bytes_per_second)
                bc.measured_delay_s = sec
                log(f"delay: {target.player_name} started playing with {sec:.2f}s buffered "
                    f"(+{bc.lipsync_info()['eq_ms']} ms EQ) -> lip-sync {bc.lipsync_info()['delay_ms']} ms")
                return
            time.sleep(0.2)

    def _poll(self):
        """Watch for the Sonos app stopping the stream from its side."""
        if self.streaming and self.zone is not None:
            threading.Thread(target=self._poll_worker, daemon=True).start()
        self.after(3000, self._poll)

    def _poll_worker(self):
        try:
            bc = self.broadcaster
            play = getattr(self, "_play", None)
            if bc is None or play is None:
                return
            target, uri, radio = play
            info = target.get_current_transport_info()
            state = info.get("current_transport_state")
            clients = bc.client_count()
            if state != getattr(self, "_last_state", None):
                cur_uri = target.get_current_track_info().get("uri", "")
                log(f"sonos: {target.player_name} state={state} status={info.get('current_transport_status')} "
                    f"listeners={clients} uri={cur_uri[:90]}")
                if state == "TRANSITIONING" and getattr(self, "_last_state", None) == "PLAYING":
                    log("stall: speaker is rebuffering (it ran out of audio)")
                self._last_state = state
            if state == "PLAYING":
                vol = bc.volume
                if vol.muted:
                    # Measured: on HDMI outputs the loopback keeps flowing while muted, so muting
                    # Windows is the clean way to silence the laptop. Some drivers differ; say so.
                    note = "  (Windows output muted: laptop silent, stream normally unaffected; if it went quiet, unmute)"
                elif vol.db < -MAX_COMPENSATION_DB:
                    note = f"  Windows volume too low ({vol.db:.0f} dB): raise it above 10%"
                elif vol.db < -0.5:
                    note = f"  (Windows volume {vol.db:.1f} dB, compensating +{min(-vol.db, MAX_COMPENSATION_DB):.1f} dB)"
                else:
                    note = ""
                if bc.measured_delay_s is not None:
                    note = f"  delay {bc.lipsync_info()['delay_ms'] / 1000:.1f} s" + note
                self.set_status(f"Streaming to {target.player_name} ({bc.codec.name.upper()})  "
                                f"state: PLAYING, {clients} listener(s){note}")
            elif state == "STOPPED" and bc.running:
                cur_uri = target.get_current_track_info().get("uri", "")
                if "htastream" in cur_uri or "line-in" in cur_uri or "x-rincon-stream" in cur_uri:
                    self.set_status(f"{target.player_name} switched to its TV/line input. "
                                    f"Turn the TV off and press Start again.")
                elif time.monotonic() - self._last_resume > 10:
                    self._last_resume = time.monotonic()
                    log(f"resume: {target.player_name} stopped on its own, re-issuing play")
                    self.set_status(f"{target.player_name} stopped; restarting the stream...")
                    bc.measured_delay_s = None
                    target.play_uri(uri, title=f"{APP_NAME} - Laptop Audio", force_radio=radio)
                    threading.Thread(target=self._measure_delay, args=(target, bc), daemon=True).start()
            elif state == "PAUSED_PLAYBACK":
                self.set_status(f"{target.player_name} is paused. Press play in the Sonos app or Start again.")
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            now = time.monotonic()
            if now - getattr(self, "_last_rebind", 0) > 10:
                self._last_rebind = now
                log(f"poll: {name} talking to the speaker; looking for it again")
                bc = self.broadcaster
                play = getattr(self, "_play", None)
                if play is not None and bc is not None and bc.running:
                    self.set_status(f"{play[0].player_name} dropped off the network; looking for it...")
                    z = self._rebind_target(play[0])
                    if z is not None:
                        try:
                            st = z.get_current_transport_info().get("current_transport_state")
                            if st != "PLAYING":
                                log(f"resume: {z.player_name} is {st} after rejoining, re-issuing play")
                                bc.measured_delay_s = None
                                z.play_uri(play[1], title=f"{APP_NAME} - Laptop Audio", force_radio=play[2])
                                threading.Thread(target=self._measure_delay, args=(z, bc), daemon=True).start()
                        except Exception as exc2:  # noqa: BLE001
                            log(f"resume after rebind failed: {exc2!r}")

    def on_close(self):
        if self.streaming:
            self._stop_worker()
        self.destroy()


# --------------------------------------------------------------------------- #
# Headless self-test / latency probe
# --------------------------------------------------------------------------- #
def selftest(speaker_name, codec_name="wav", prefill=None, seconds=10):
    """Stream to a named speaker, report when it starts PLAYING and how many seconds
    of audio it had buffered at that moment (= the delay you will hear), then stop."""
    import urllib.request

    codec = CODECS[codec_name]()
    if prefill is None:
        prefill = DEFAULT_BUFFER_SECONDS if codec.file_mode else codec.prefill_seconds
    zones = soco.discover(timeout=6) or set()
    print("speakers:", ", ".join(sorted(z.player_name for z in zones)) or "none")
    zone = next((z for z in zones if z.player_name.lower() == speaker_name.lower()), None)
    if zone is None:
        print(f"speaker '{speaker_name}' not found")
        return 1
    if not zone.is_coordinator:
        zone.unjoin()
    bc = AudioBroadcaster(lambda s: print("status:", s), codec, queue_seconds=prefill + 0.75)
    srv = StreamServer(bc, prefill_seconds=prefill)
    srv.start()
    bc.start()
    time.sleep(0.5)
    ip = local_ip_for(zone.ip_address)
    print(f"serving on {ip}:{srv.port}")
    time.sleep(0.6)
    print(f"windows volume: {bc.volume.db:.1f} dB muted={bc.volume.muted} -> compensation gain x{bc.volume.gain:.2f}")
    with urllib.request.urlopen(f"http://{ip}:{srv.port}{codec.path}", timeout=5) as r:
        print("local fetch ok, bytes:", len(r.read(4096)))
    time.sleep(0.5)
    prev_vol = zone.volume
    zone.volume = 15
    t0 = time.monotonic()
    zone.play_uri(stream_uri(codec, ip, srv.port), title=f"{APP_NAME} selftest",
                  force_radio=(codec.uri_scheme != "http"))
    state, started_at, buffered = None, None, None
    deadline = t0 + seconds
    while time.monotonic() < deadline:
        time.sleep(0.25)
        state = zone.get_current_transport_info()["current_transport_state"]
        if state == "PLAYING" and started_at is None:
            started_at = time.monotonic() - t0
            sent = max((c.bytes_sent for c in bc.clients()), default=0)
            buffered = (sent - len(codec.header())) / codec.bytes_per_second
            print(f"PLAYING after {started_at:.2f}s; Sonos had pulled {buffered:.2f}s of audio "
                  f"(prefill {prefill:.2f}s) -> expected delay ~{buffered:.2f}s")
            break
    if started_at is not None:
        bc.measured_delay_s = buffered
        # Each second: audio handed to the socket vs. audio that exists (prefill + wall time
        # since connect). 'ours' = stuck in our queue; 'inflight' = TCP buffers / not yet read.
        print("timeline after PLAYING (seconds of audio):")
        for _ in range(6):
            time.sleep(1)
            cl = bc.clients()
            if not cl:
                print("  client gone")
                break
            c = max(cl, key=lambda c: c.bytes_sent)
            sent_s = (c.bytes_sent - len(codec.header())) / codec.bytes_per_second
            exist_s = prefill + (time.monotonic() - c.connected_at)
            ours_s = c.queue.qsize() * FRAMES_PER_CHUNK / SAMPLE_RATE
            print(f"  exist={exist_s:5.2f}  sent={sent_s:5.2f}  not_sent={exist_s - sent_s:5.2f}  "
                  f"our_queue={ours_s:4.2f}  pos={zone.get_current_track_info().get('position')}")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/lipsync.json", timeout=3) as r:
            print("lipsync.json:", r.read().decode())
    except Exception as exc:  # noqa: BLE001
        print("lipsync.json failed:", exc)
    print(f"codec={codec.name} final state={state} listeners={bc.client_count()}")
    zone.stop()
    zone.volume = prev_vol
    bc.stop()
    srv.stop()
    print("PASS" if state == "PLAYING" else "FAIL")
    return 0 if state == "PLAYING" else 2


def _base_dir():
    import sys
    return os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))


def _log_path():
    return os.path.join(_base_dir(), "loopcast.log")


def _resource_path(name):
    """A file shipped inside the exe (PyInstaller) or beside the script."""
    import sys
    for base in (getattr(sys, "_MEIPASS", None), _base_dir()):
        if base and os.path.exists(os.path.join(base, name)):
            return os.path.join(base, name)
    return None


def _read_resource(name, fallback):
    path = _resource_path(name)
    if path is None:
        return fallback
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return fallback


def _settings_path():
    return os.path.join(_base_dir(), "loopcast-settings.json")


def load_settings():
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        with open(_settings_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except OSError:
        pass


def log(msg):
    """Timestamped line in loopcast.log beside the exe (and on the console when there is one)."""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(_log_path(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    import sys
    if sys.stdout is not None and not _STDOUT_IS_LOG:
        print(line, flush=True)


_STDOUT_IS_LOG = False


def _ensure_console_output():
    """A --windowed PyInstaller exe has no stdout; send prints to the log beside the exe."""
    import sys
    global _STDOUT_IS_LOG
    if sys.stdout is None or sys.stderr is None:
        _STDOUT_IS_LOG = True
        logf = open(_log_path(), "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stdout or logf
        sys.stderr = sys.stderr or logf


if __name__ == "__main__":
    import sys

    _ensure_console_output()
    log(f"--- {APP_NAME} starting ({'exe' if getattr(sys, 'frozen', False) else 'script'}) ---")
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        # loopcast.py --selftest <Speaker> [wav|mp3] [prefill_seconds]
        codec_name = sys.argv[3] if len(sys.argv) > 3 else "wav"
        prefill = float(sys.argv[4]) if len(sys.argv) > 4 else None
        sys.exit(selftest(sys.argv[2], codec_name, prefill))
    App().mainloop()
