import threading
import time
import unittest

from delegation import Delegator, announcement


class DelegatorTests(unittest.TestCase):
    def test_fast_result_returned_inline_and_not_announced(self):
        d = Delegator(lambda goal, ctx: f'{goal}好了', inline_wait_s=1)
        item = d.submit('关灯')
        self.assertEqual(item.result, '关灯好了')
        time.sleep(0.05)
        self.assertEqual(d.pop_ready(), [])

    def test_slow_result_is_announced_later(self):
        release = threading.Event()
        d = Delegator(lambda goal, ctx: release.wait(2) and '明天有雨', inline_wait_s=0.05)
        self.assertIsNone(d.submit('查天气'))
        self.assertEqual(d.busy(), 1)
        release.set()
        deadline = time.monotonic() + 2
        while d.busy() and time.monotonic() < deadline:
            time.sleep(0.01)
        [item] = d.pop_ready()
        self.assertEqual(announcement(item), '对了，刚才让我办的“查天气”有结果了：明天有雨')
        self.assertEqual(d.pop_ready(), [])

    def test_errors_are_captured_not_raised(self):
        def boom(goal, ctx):
            raise TimeoutError('openclaw 90s')
        d = Delegator(boom, inline_wait_s=1)
        item = d.submit('订闹钟。')
        self.assertIn('TimeoutError', item.error)
        self.assertEqual(announcement(item), '对了，刚才让我办的“订闹钟”没办成，可以稍后再试一次。')

    def test_pending_limit(self):
        release = threading.Event()
        d = Delegator(lambda g, c: release.wait(2) and 'x', inline_wait_s=0, max_pending=1)
        d.submit('a')
        with self.assertRaises(RuntimeError):
            d.submit('b')
        release.set()

    def test_stale_results_are_dropped(self):
        now = [0.0]
        release = threading.Event()
        d = Delegator(lambda g, c: release.wait(2) and 'x', inline_wait_s=0, keep_s=60, clock=lambda: now[0])
        d.submit('a')
        release.set()
        while d.busy():
            time.sleep(0.01)
        now[0] = 61
        self.assertEqual(d.pop_ready(), [])

    def test_empty_result_announcement(self):
        d = Delegator(lambda g, c: '', inline_wait_s=1)
        self.assertEqual(announcement(d.submit('浇花')), '对了，刚才让我办的“浇花”有结果了：已经办好了。')


if __name__ == '__main__':
    unittest.main()
