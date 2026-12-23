import unittest

import numpy as np

from aec_probe import analyze

RATE = 16000
rng = np.random.default_rng(7)


def noise(seconds, amp=3000):
    return rng.normal(0, amp, int(RATE * seconds))


class EchoProbeTests(unittest.TestCase):
    def test_strong_echo_found_with_delay(self):
        ref = noise(2)
        delay = int(0.12 * RATE)
        cap = np.concatenate([np.zeros(delay), 0.6 * ref[:-delay]]) + noise(2, 200)
        r = analyze(ref, cap)
        self.assertAlmostEqual(r['delay_ms'], 120, delta=1)
        self.assertGreater(r['correlation'], 0.9)
        self.assertTrue(r['verdict'].startswith('strong echo'))

    def test_cancelled_echo_is_uncorrelated(self):
        r = analyze(noise(2), noise(2, 500))
        self.assertLess(r['correlation'], 0.1)
        self.assertTrue(r['verdict'].startswith('echo removed'))

    def test_silence_and_short_input(self):
        self.assertEqual(analyze(np.zeros(RATE), noise(1))['verdict'], 'silent input')
        with self.assertRaises(ValueError):
            analyze(noise(0.05), noise(0.05))


if __name__ == '__main__':
    unittest.main()
