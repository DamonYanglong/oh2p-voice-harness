import unittest
from latency_report import percentile, summarize


class LatencyReportTests(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        self.assertEqual(percentile([3, 1, 2], 50), 2)
        self.assertEqual(percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90), 9)
        self.assertEqual(percentile([7], 90), 7)

    def test_summary_ignores_failed_turns_but_counts_outcomes(self):
        rows = [dict(outcome='ok', durations=dict(ttfa_est=12.0, asr=4.0)),
                dict(outcome='ok', durations=dict(ttfa_est=14.0, asr=5.0)),
                dict(outcome='cancelled', durations=dict(asr=1.0))]
        report = summarize(rows)
        self.assertEqual(report['ttfa_est']['n'], 2)
        self.assertEqual(report['asr']['max'], 5.0)
        self.assertEqual(report['outcomes'], {'ok': 2, 'cancelled': 1})

    def test_empty_input(self):
        self.assertEqual(summarize([]), {'outcomes': {}})


if __name__ == '__main__':
    unittest.main()
