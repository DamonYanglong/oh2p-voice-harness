import unittest

import numpy as np

from audio import Resampler, chunks, duration_s


def tone(freq, rate, seconds, amp=8000):
    t = np.arange(int(rate * seconds)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype('<i2').tobytes()


class ResamplerTests(unittest.TestCase):
    def test_24k_to_16k_keeps_duration(self):
        out = Resampler(24000, 16000).process(tone(440, 24000, 1.0))
        self.assertAlmostEqual(duration_s(out), 1.0, delta=0.002)

    def test_chunked_equals_one_shot(self):
        pcm = tone(300, 24000, 0.5)
        whole = Resampler(24000, 16000).process(pcm)
        r = Resampler(24000, 16000)
        pieces = b''.join(r.process(c) for c in chunks(pcm, 997))  # odd size splits samples
        self.assertEqual(len(pieces), len(whole))
        diff = np.abs(np.frombuffer(pieces, '<i2').astype(int) - np.frombuffer(whole, '<i2').astype(int))
        self.assertLessEqual(diff.max(), 1)

    def test_tone_frequency_preserved(self):
        out = np.frombuffer(Resampler(24000, 16000).process(tone(500, 24000, 1.0)), '<i2').astype(float)
        spectrum = np.abs(np.fft.rfft(out))
        peak_hz = np.argmax(spectrum) * 16000 / len(out)
        self.assertAlmostEqual(peak_hz, 500, delta=3)

    def test_same_rate_passthrough_and_odd_bytes(self):
        r = Resampler(16000, 16000)
        self.assertEqual(r.process(b'\x01\x02\x03'), b'\x01\x02')
        self.assertEqual(r.process(b'\x04'), b'\x03\x04')

    def test_empty_and_tiny_inputs(self):
        r = Resampler(24000, 16000)
        self.assertEqual(r.process(b''), b'')
        self.assertEqual(r.process(b'\x00\x00'), b'')  # single sample is carried

    def test_invalid_rates(self):
        with self.assertRaises(ValueError):
            Resampler(0, 16000)

    def test_clipping_safe(self):
        loud = (np.ones(2400) * 32767).astype('<i2').tobytes()
        out = np.frombuffer(Resampler(24000, 16000).process(loud), '<i2')
        self.assertEqual(out.max(), 32767)


if __name__ == '__main__':
    unittest.main()
