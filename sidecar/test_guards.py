import json
import os
import tempfile
import unittest

from convlog import ConversationLog
from guards import CircuitBreaker, UsageMeter


class CircuitBreakerTests(unittest.TestCase):
    def test_opens_after_threshold_and_recovers(self):
        now = [0.0]
        cb = CircuitBreaker(threshold=2, cooldown_s=100, clock=lambda: now[0])
        cb.failure()
        self.assertTrue(cb.allow())
        cb.failure()
        self.assertFalse(cb.allow())
        self.assertEqual(cb.state(), 'open')
        now[0] = 100
        self.assertTrue(cb.allow())

    def test_success_resets_count(self):
        cb = CircuitBreaker(threshold=2)
        cb.failure()
        cb.success()
        cb.failure()
        self.assertTrue(cb.allow())


class UsageMeterTests(unittest.TestCase):
    def test_budget_persists_and_rolls_over(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'usage.json')
            day = ['2026-12-23']
            m = UsageMeter(path, daily_limit_s=60, today=lambda: day[0])
            m.add(45)
            self.assertTrue(m.allow())
            m.add(20)
            self.assertFalse(m.allow())
            again = UsageMeter(path, daily_limit_s=60, today=lambda: day[0])
            self.assertFalse(again.allow())
            day[0] = '2026-12-24'
            self.assertTrue(again.allow())

    def test_zero_limit_disables_budget_and_negative_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            m = UsageMeter(os.path.join(d, 'u.json'), daily_limit_s=0)
            m.add(-5)
            m.add(10 ** 6)
            self.assertTrue(m.allow())

    def test_unwritable_path_still_counts(self):
        m = UsageMeter('/nonexistent-dir/u.json', daily_limit_s=10)
        m.add(11)
        self.assertFalse(m.allow())


class ConversationLogTests(unittest.TestCase):
    def test_append_recent_messages_and_recap(self):
        with tempfile.TemporaryDirectory() as d:
            log = ConversationLog(os.path.join(d, 'c.jsonl'))
            for i in range(5):
                log.append(f'问{i}', f'答{i}', engine='fast')
            log.append('', '空问题不记')
            self.assertEqual([r['user'] for r in log.recent(3)], ['问2', '问3', '问4'])
            self.assertEqual(log.as_messages(1), [{'role': 'user', 'content': '问4'},
                                                  {'role': 'assistant', 'content': '答4'}])
            self.assertTrue(log.recap(1).startswith('用户：问4'))

    def test_rotation_and_corrupt_lines(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'c.jsonl')
            log = ConversationLog(path, max_bytes=50)
            log.append('一', '二')
            log.append('三', '四')
            self.assertTrue(os.path.exists(path + '.1'))
            with open(path, 'a', encoding='utf-8') as f:
                f.write('{broken\n')
            self.assertEqual([r['user'] for r in log.recent()], ['三'])

    def test_missing_file(self):
        self.assertEqual(ConversationLog('/nonexistent/c.jsonl').recent(), [])
        self.assertEqual(ConversationLog('/nonexistent/c.jsonl').recap(), '')


if __name__ == '__main__':
    unittest.main()
