#!/usr/bin/env python3
"""Echo probe (P0/P4): does the speaker's uplink audio still contain its own playback?

Barge-in only works if the microphone stream (speech.usock PCM, already processed by the
device's front end) has the speaker's own output removed. Record two 16 kHz s16le mono
files while the speaker plays a known test signal and nobody talks:

  reference.pcm  the exact PCM that was sent to the speaker
  capture.pcm    the uplink PCM captured at the same time

Then run:  python3 aec_probe.py reference.pcm capture.pcm

The probe finds the echo delay by cross-correlation and measures how much of the capture
is explained by a scaled, delayed copy of the reference. High correlation means echo is
still present and the assistant would interrupt itself.
"""
import json
import sys

import numpy as np

RATE = 16000


def load(path):
    with open(path, 'rb') as f:
        data = f.read()
    return np.frombuffer(data[: len(data) - len(data) % 2], dtype='<i2').astype(np.float64)


def analyze(reference, capture, max_delay_s=0.5, rate=RATE):
    """Return delay_ms, correlation (0..1) and echo_db (capture energy explained by echo).

    Uses FFT cross-correlation, O(n log n).
    """
    n = min(len(reference), len(capture))
    if n < rate // 10:
        raise ValueError('need at least 100 ms of audio')
    ref = reference[:n] - reference[:n].mean()
    cap = capture[:n] - capture[:n].mean()
    if not ref.any() or not cap.any():
        return dict(delay_ms=0.0, correlation=0.0, echo_db=-120.0, verdict='silent input')
    size = 1 << (2 * n - 1).bit_length()
    xcorr = np.fft.irfft(np.fft.rfft(cap, size) * np.conj(np.fft.rfft(ref, size)), size)
    max_lag = min(int(max_delay_s * rate), n - 1)
    lags = np.arange(0, max_lag + 1)
    lag = int(lags[np.argmax(np.abs(xcorr[lags]))])
    aligned_ref, aligned_cap = ref[: n - lag], cap[lag:]
    denom = np.sqrt(np.dot(aligned_ref, aligned_ref) * np.dot(aligned_cap, aligned_cap))
    corr = float(abs(np.dot(aligned_ref, aligned_cap)) / denom) if denom else 0.0
    gain = np.dot(aligned_ref, aligned_cap) / np.dot(aligned_ref, aligned_ref)
    residual = aligned_cap - gain * aligned_ref
    explained = max(np.dot(aligned_cap, aligned_cap) - np.dot(residual, residual), 1e-9)
    echo_db = float(10 * np.log10(explained / max(np.dot(aligned_cap, aligned_cap), 1e-9)))
    if corr < 0.1:
        verdict = 'echo removed: barge-in by listening during playback is feasible'
    elif corr < 0.3:
        verdict = 'weak echo: feasible with a higher barge-in threshold'
    else:
        verdict = 'strong echo: use wake-word barge-in only'
    return dict(delay_ms=round(lag * 1000 / rate, 1), correlation=round(corr, 3),
                echo_db=round(echo_db, 1), verdict=verdict)


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    print(json.dumps(analyze(load(argv[0]), load(argv[1])), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
