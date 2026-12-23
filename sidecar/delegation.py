"""Background delegation of slow agent work (P3).

A turn waits a bounded time for the agent (openclaw). If the agent is slower, the turn
ends with a promise and the result is announced at the start of the next conversation,
instead of keeping the user waiting in silence.
"""
import threading
import time
from collections import deque
from dataclasses import dataclass, field


@dataclass
class Delegation:
    goal: str
    started: float
    done: threading.Event = field(default_factory=threading.Event)
    result: str = ''
    error: str = ''
    taken: bool = False   # True once the submitting turn consumed the result itself


class Delegator:
    def __init__(self, run, inline_wait_s=10.0, max_pending=5, keep_s=1800.0, clock=time.monotonic):
        self.run = run                    # (goal: str, context: dict) -> str, may be slow
        self.inline_wait_s = inline_wait_s
        self.max_pending = max_pending
        self.keep_s = keep_s              # results older than this are dropped unannounced
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = []
        self.ready = deque()

    def submit(self, goal, context=None, wait_s=None):
        """Start the work; return the result if it finishes within the wait, else None."""
        item = Delegation(goal, self.clock())
        with self.lock:
            if len(self.pending) >= self.max_pending:
                raise RuntimeError('too many background tasks')
            self.pending.append(item)

        def work():
            try:
                item.result = self.run(goal, context or {}) or ''
            except Exception as error:  # reported to the user later, never raised into a turn
                item.error = f'{type(error).__name__}: {error}'[:200]
            finally:
                item.done.set()
                with self.lock:
                    if item in self.pending:
                        self.pending.remove(item)
                        if not item.taken:
                            self.ready.append(item)

        threading.Thread(target=work, name='delegate', daemon=True).start()
        finished = item.done.wait(self.inline_wait_s if wait_s is None else wait_s)
        with self.lock:
            if finished:
                item.taken = True
                if item in self.ready:
                    self.ready.remove(item)
                return item
            return None

    def pop_ready(self):
        """Finished background results not yet told to the user (newest last)."""
        now = self.clock()
        with self.lock:
            items = [i for i in self.ready if now - i.started <= self.keep_s]
            self.ready.clear()
        return items

    def busy(self):
        with self.lock:
            return len(self.pending)


def announcement(item):
    """One spoken sentence reporting a background result."""
    goal = item.goal.rstrip('。！？.!?')
    if item.error:
        return f'对了，刚才让我办的“{goal}”没办成，可以稍后再试一次。'
    result = item.result.strip() or '已经办好了。'
    return f'对了，刚才让我办的“{goal}”有结果了：{result}'
