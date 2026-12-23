"""Conversation log (P5): one JSONL line per finished exchange, shared by all engines.

Used to warm-start the fast lane after a restart and to give a new realtime session a
short recap, so switching engines or restarting does not make the assistant forget.
"""
import json
import os
import threading
import time


class ConversationLog:
    def __init__(self, path, max_bytes=2_000_000):
        self.path = os.path.expanduser(path)
        self.max_bytes = max_bytes
        self.lock = threading.Lock()

    def append(self, user, assistant, engine='', speaker=''):
        if not (user or '').strip() or not (assistant or '').strip():
            return
        row = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'engine': engine,
               'speaker': speaker, 'user': user.strip(), 'assistant': assistant.strip()}
        with self.lock:
            try:
                if os.path.exists(self.path) and os.path.getsize(self.path) > self.max_bytes:
                    os.replace(self.path, self.path + '.1')
                with open(self.path, 'a', encoding='utf-8') as f:
                    f.write(json.dumps(row, ensure_ascii=False) + '\n')
            except OSError:
                pass

    def recent(self, n=6):
        """Last n exchanges, oldest first. Corrupt lines are skipped."""
        with self.lock:
            try:
                with open(self.path, encoding='utf-8') as f:
                    lines = f.readlines()[-n * 2:]
            except OSError:
                return []
        rows = []
        for line in lines:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        return rows[-n:]

    def as_messages(self, n=6):
        msgs = []
        for row in self.recent(n):
            msgs += [{'role': 'user', 'content': row['user']}, {'role': 'assistant', 'content': row['assistant']}]
        return msgs

    def recap(self, n=4, max_chars=400):
        """Short plain-text recap for a realtime session's instructions."""
        parts = [f"用户：{r['user']} 助手：{r['assistant']}" for r in self.recent(n)]
        text = '；'.join(parts)
        return text[-max_chars:] if text else ''
