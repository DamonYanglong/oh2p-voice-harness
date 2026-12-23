#!/usr/bin/env python3
"""Summarize voice turn metrics (JSONL written by voice_sidecar) into P50/P90 per stage.

Usage: python3 latency_report.py [~/.voice_metrics.jsonl] [--since 2026-12-22]
"""
import json
import os
import sys

STAGES = ('ttfa_est', 'end_to_first_chunk', 'asr', 'native', 'voiceprint', 'think', 'tts_first')


def percentile(values, p):
    """Nearest-rank percentile; values must be non-empty. O(n log n)."""
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * p // 100))
    return ordered[int(rank) - 1]


def summarize(rows):
    """Return {stage: {n, p50, p90, max}} over successful turns only."""
    report = {}
    ok = [r for r in rows if r.get('outcome') == 'ok']
    for stage in STAGES:
        values = [r['durations'][stage] for r in ok if stage in r.get('durations', {})]
        if values:
            report[stage] = dict(n=len(values), p50=percentile(values, 50),
                                 p90=percentile(values, 90), max=max(values))
    report['outcomes'] = {}
    for r in rows:
        report['outcomes'][r.get('outcome')] = report['outcomes'].get(r.get('outcome'), 0) + 1
    return report


def load(path, since=''):
    rows = []
    with open(os.path.expanduser(path), encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get('ts', '') >= since:
                rows.append(row)
    return rows


def main(argv):
    args = [a for a in argv if not a.startswith('--')]
    since = ''
    if '--since' in argv:
        since = argv[argv.index('--since') + 1]
        args = [a for a in args if a != since]
    path = args[0] if args else '~/.voice_metrics.jsonl'
    print(json.dumps(summarize(load(path, since)), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main(sys.argv[1:])
