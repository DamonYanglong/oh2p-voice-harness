"""Small PCM helpers shared by the realtime engine and probes (16-bit little-endian mono)."""
import numpy as np


class Resampler:
    """Streaming linear-interpolation resampler for s16le mono PCM.

    Keeps the last input sample and the fractional read position between calls, so
    chunk boundaries do not click. Linear interpolation is adequate for speech going
    24 kHz -> 16 kHz; it is O(n) per chunk.
    """

    def __init__(self, in_rate, out_rate):
        if in_rate <= 0 or out_rate <= 0:
            raise ValueError('sample rates must be positive')
        self.in_rate, self.out_rate = in_rate, out_rate
        self.step = in_rate / out_rate
        self._pos = 0.0           # next output position, relative to the start of `_carry`
        self._carry = np.zeros(0, dtype=np.float64)
        self._odd = b''

    def process(self, pcm):
        if self.in_rate == self.out_rate:
            data, self._odd = self._odd + pcm, b''
            if len(data) % 2:
                data, self._odd = data[:-1], data[-1:]
            return data
        data = self._odd + pcm
        if len(data) % 2:
            data, self._odd = data[:-1], data[-1:]
        else:
            self._odd = b''
        if not data:
            return b''
        samples = np.concatenate([self._carry, np.frombuffer(data, dtype='<i2').astype(np.float64)])
        last = len(samples) - 1
        if last < 1:
            self._carry = samples
            return b''
        count = int(np.floor((last - self._pos) / self.step)) + 1 if self._pos <= last else 0
        positions = self._pos + self.step * np.arange(count)
        out = np.interp(positions, np.arange(len(samples)), samples)
        self._pos = self._pos + self.step * count - last
        self._carry = samples[-1:]
        return np.clip(np.round(out), -32768, 32767).astype('<i2').tobytes()


def chunks(pcm, size):
    """Split bytes into fixed-size pieces (the last may be shorter)."""
    for offset in range(0, len(pcm), size):
        yield pcm[offset:offset + size]


def duration_s(pcm, rate=16000):
    """Duration of s16le mono PCM in seconds."""
    return len(pcm) / (2 * rate)
