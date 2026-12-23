"""Reliability and cost guards (P5): circuit breaker and daily usage budget."""
import json
import os
import threading
import time


class CircuitBreaker:
    """Skips a flaky dependency for `cooldown_s` after `threshold` consecutive failures."""

    def __init__(self, threshold=2, cooldown_s=300.0, clock=time.monotonic):
        self.threshold, self.cooldown_s, self.clock = threshold, cooldown_s, clock
        self.failures = 0
        self.open_until = 0.0
        self.lock = threading.Lock()

    def allow(self):
        with self.lock:
            return self.clock() >= self.open_until

    def success(self):
        with self.lock:
            self.failures = 0
            self.open_until = 0.0

    def failure(self):
        with self.lock:
            self.failures += 1
            if self.failures >= self.threshold:
                self.open_until = self.clock() + self.cooldown_s
                self.failures = 0

    def state(self):
        return 'open' if not self.allow() else 'closed'


class UsageMeter:
    """Per-day budget in seconds of paid realtime audio, persisted across restarts.

    A limit of 0 disables the budget. The day boundary follows the host's local timezone.
    """

    def __init__(self, path, daily_limit_s=0.0, today=None):
        self.path = os.path.expanduser(path)
        self.daily_limit_s = daily_limit_s
        self.today = today or (lambda: time.strftime('%Y-%m-%d'))
        self.lock = threading.Lock()
        self.day, self.used_s = self.today(), 0.0
        try:
            with open(self.path, encoding='utf-8') as f:
                saved = json.load(f)
            if saved.get('day') == self.day:
                self.used_s = float(saved.get('used_s', 0.0))
        except (OSError, ValueError):
            pass

    def _roll(self):
        day = self.today()
        if day != self.day:
            self.day, self.used_s = day, 0.0

    def allow(self):
        with self.lock:
            self._roll()
            return self.daily_limit_s <= 0 or self.used_s < self.daily_limit_s

    def add(self, seconds):
        with self.lock:
            self._roll()
            self.used_s += max(0.0, seconds)
            tmp = self.path + '.tmp'
            try:
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump({'day': self.day, 'used_s': round(self.used_s, 1)}, f)
                os.replace(tmp, self.path)
            except OSError:
                pass  # budget keeps working in memory
