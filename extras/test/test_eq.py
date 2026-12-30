"""Measurement test for the equalizer: push known tones through it and check the
gain at each band matches the slider, the flat setting is a true bypass, the
auto headroom trim prevents clipping, and the CPU cost is negligible.

usage: .venv\\Scripts\\python extras\\test\\test_eq.py
"""
import math
import pathlib
import struct
import sys
import time

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
import loopcast as lc  # noqa: E402

RATE = lc.SAMPLE_RATE
CHUNK = lc.FRAMES_PER_CHUNK


def tone(hz, seconds, amp=8000):
    n = int(RATE * seconds)
    t = np.arange(n) / RATE
    x = (amp * np.sin(2 * math.pi * hz * t)).astype(np.int16)
    return np.repeat(x[:, None], 2, axis=1).tobytes()


def run(eq, pcm):
    out = b"".join(eq.process(pcm[i:i + CHUNK * 4]) for i in range(0, len(pcm), CHUNK * 4))
    return np.frombuffer(out, dtype=np.int16).reshape(-1, 2)[:, 0].astype(float)


def rms_db(a, b):
    """Gain in dB of b relative to a over the steady middle third (skips the FIR delay)."""
    n = len(a)
    sl = slice(n // 3, 2 * n // 3)
    ra = math.sqrt(np.mean(a[sl] ** 2)); rb = math.sqrt(np.mean(b[sl] ** 2))
    return 20 * math.log10(rb / ra)


def main():
    failures = []
    # 1) flat = bypass, byte-identical
    eq = lc.Equalizer()
    pcm = tone(1000, 1.0)
    if eq.process(pcm) != pcm:
        failures.append("flat EQ is not a byte-identical bypass")
    print("flat bypass:", "ok" if eq.process(pcm) is pcm or eq.process(pcm) == pcm else "FAIL")

    # 2) each band: +6 dB on one slider -> that tone rises ~6 dB relative to the
    #    headroom trim; a tone two octaves away should move much less.
    print("band  set   measured(at band)  measured(2 oct away)")
    for i, hz in enumerate(lc.EQ_BANDS_HZ):
        gains = [0.0] * 10; gains[i] = 6.0
        eq = lc.Equalizer(); eq.set_gains(gains)
        ref = np.frombuffer(tone(hz, 1.0), dtype=np.int16).reshape(-1, 2)[:, 0].astype(float)
        got = run(eq, tone(hz, 1.0))
        at = rms_db(ref, got) - eq.preamp_db          # undo the automatic trim to read the band gain
        far_hz = hz / 4 if i >= 5 else hz * 4
        eq2 = lc.Equalizer(); eq2.set_gains(gains)
        ref2 = np.frombuffer(tone(far_hz, 1.0), dtype=np.int16).reshape(-1, 2)[:, 0].astype(float)
        far = rms_db(ref2, run(eq2, tone(far_hz, 1.0))) - eq2.preamp_db
        print(f"{hz:5}  +6   {at:+6.2f} dB            {far:+6.2f} dB")
        if abs(at - 6.0) > 1.0:
            failures.append(f"{hz} Hz band: set +6 dB, measured {at:+.2f} dB")
        if far > 2.0:
            failures.append(f"{hz} Hz band leaks {far:+.2f} dB two octaves away")

    # 3) headroom: full-scale tone with +12 dB boost must not clip
    gains = [12.0] * 10
    eq = lc.Equalizer(); eq.set_gains(gains)
    loud = tone(1000, 1.0, amp=32000)
    got = run(eq, loud)
    peak = float(np.abs(got[len(got) // 3: 2 * len(got) // 3]).max())
    print(f"all bands +12 dB on a near-full-scale tone: trim {eq.preamp_db:+.1f} dB, output peak {peak:.0f} (limit 32767)")
    if peak > 32767 * 1.001:
        failures.append("clipping despite headroom trim")

    # 4) cost
    eq = lc.Equalizer(); eq.set_gains(lc.EQ_PRESETS["Bass boost"])
    pcm = tone(440, 1.0)
    t0 = time.perf_counter(); run(eq, pcm); dt = time.perf_counter() - t0
    print(f"CPU: {dt * 1000:.1f} ms per second of audio ({dt * 100:.1f}% of one core)")
    if dt > 0.2:
        failures.append(f"EQ too slow: {dt * 1000:.0f} ms per second of audio")

    if failures:
        print("\nFAIL"); [print(" -", f) for f in failures]; return 1
    print("\nPASS"); return 0


if __name__ == "__main__":
    sys.exit(main())
