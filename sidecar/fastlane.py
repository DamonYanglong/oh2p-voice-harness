"""Fast lane for voice turns: streaming chat LLM, sentence chunking and agent hand-off.

The fast lane answers small talk and knowledge questions directly from a streaming
OpenAI-compatible chat API (e.g. Zhipu GLM) so the first sentence can be spoken while
the rest is still being generated. Requests that need tools (home control, memos,
schedules, look-ups) are handed to the slower agent backend (openclaw).
"""
import json
import os
import re
import urllib.request

DELEGATE_MARK = '<<转交>>'

VOICE_PROMPT = (
    '你是家里音箱上的语音助手。用自然的中文口语回答，通常一到三句，先说结论；'
    '不要使用 Markdown、列表、表情或英文缩写。'
    '如果用户的请求需要操作家电、查询或修改日程/备忘/待办/购物清单、查实时信息（新闻、股价、路况），'
    '或需要调用任何工具，你必须只输出' + DELEGATE_MARK + '这几个字符，不要输出别的内容。'
)

# Requests that clearly need tools go straight to the agent; everything else tries the fast lane.
AGENT_RE = re.compile(
    r'(帮我查|查一下|查查|搜一下|记一下|帮我记|记住|备忘|待办|清单|日程|安排|提醒我|'
    r'模式|场景|顺便|并且|然后|同时|新闻|股价|路况|快递|'
    r'打开|开启|关闭|关掉|关上|拉上|拉开|调到|调成|调高|调低|空调|窗帘|灯|电视|扫地)'
)


def needs_agent(text, reason=''):
    """True when a turn should skip the fast lane and go to the agent backend."""
    if reason == 'explicit_assistant':
        return True
    normalized = re.sub(r'[\s，,。.!！?？]+', '', text)
    return bool(AGENT_RE.search(normalized))


def speaker_tag(speaker):
    """Prompt prefix naming the recognised family member (same wording as the openclaw backend)."""
    if speaker is None or not getattr(speaker, 'has_profiles', False):
        return ''
    if speaker.matched:
        return f'[当前说话人：{speaker.name}（声纹置信度 {speaker.score:.2f}）]\n'
    return '[当前说话人：未匹配到已录入家庭成员，可能是访客或环境较吵]\n'


def _default_opener(request, timeout):
    return urllib.request.urlopen(request, timeout=timeout)


class StreamingChatClient:
    """Minimal OpenAI-compatible streaming chat client with a short rolling history."""

    name = 'fastlane'

    def __init__(self, base_url, api_key, model, system_prompt=VOICE_PROMPT,
                 history_turns=6, timeout=20, max_tokens=300, opener=None):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.model = model
        self.system_prompt = system_prompt
        self.history_turns = history_turns
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.opener = opener or _default_opener
        self.history = []

    @classmethod
    def from_env(cls):
        """Build from FAST_LLM_* variables; returns None when the fast lane is not configured."""
        base = os.environ.get('FAST_LLM_BASE_URL', '').strip()
        key = os.environ.get('FAST_LLM_API_KEY', '').strip()
        model = os.environ.get('FAST_LLM_MODEL', '').strip()
        if not (base and key and model):
            return None
        return cls(base, key, model)

    def messages(self, text, speaker_tag=''):
        msgs = [{'role': 'system', 'content': self.system_prompt}]
        msgs.extend(self.history[-2 * self.history_turns:])
        msgs.append({'role': 'user', 'content': speaker_tag + text})
        return msgs

    def stream(self, text, speaker_tag=''):
        """Yield text deltas as they arrive. Raises on HTTP or protocol errors."""
        body = json.dumps({
            'model': self.model, 'messages': self.messages(text, speaker_tag),
            'stream': True, 'temperature': 0.6, 'max_tokens': self.max_tokens,
        }).encode('utf-8')
        request = urllib.request.Request(
            self.base_url + '/chat/completions', method='POST', data=body,
            headers={'Content-Type': 'application/json', 'Accept': 'text/event-stream',
                     'Authorization': f'Bearer {self.api_key}'})
        with self.opener(request, self.timeout) as response:
            for raw in response:
                line = raw.decode('utf-8', errors='replace').strip()
                if not line.startswith('data:'):
                    continue
                data = line[5:].strip()
                if data == '[DONE]':
                    return
                choices = json.loads(data).get('choices') or [{}]
                delta = (choices[0].get('delta') or {}).get('content') or ''
                if delta:
                    yield delta

    def commit(self, user_text, reply):
        """Remember a completed exchange (only real answers, not hand-offs)."""
        self.history += [{'role': 'user', 'content': user_text}, {'role': 'assistant', 'content': reply}]
        self.history = self.history[-2 * self.history_turns:]


class DelegateSniffer:
    """Peeks at the start of a delta stream to detect the hand-off marker.

    After construction, `delegate` tells whether the model asked to hand off, and
    `rest()` yields the full stream (buffered prefix included) when it did not.
    """

    def __init__(self, deltas):
        self._it = iter(deltas)
        self._buffer = ''
        self.delegate = False
        for delta in self._it:
            self._buffer += delta
            probe = self._buffer.lstrip()
            if probe.startswith(DELEGATE_MARK):
                self.delegate = True
                return
            if len(probe) >= len(DELEGATE_MARK) or not DELEGATE_MARK.startswith(probe):
                return

    def rest(self):
        if self.delegate:
            return
        if self._buffer:
            yield self._buffer
        yield from self._it


class SentenceChunker:
    """Turns a stream of text deltas into speakable sentences as early as possible.

    Strong punctuation always ends a sentence. Weak punctuation ends one once it is long
    enough, with a lower bar for the first sentence to cut time-to-first-audio.
    """

    STRONG = '。！？!?；;\n'
    WEAK = '，,、：:'

    def __init__(self, first_min=6, min_len=14, max_len=60):
        self.first_min, self.min_len, self.max_len = first_min, min_len, max_len
        self.buffer = ''
        self.emitted = 0

    def _take(self, end):
        piece, self.buffer = self.buffer[:end].strip(), self.buffer[end:]
        if piece:
            self.emitted += 1
            return [piece]
        return []

    def feed(self, delta):
        out = []
        for ch in delta:
            self.buffer += ch
            size = len(self.buffer.strip())
            if ch in self.STRONG:
                out += self._take(len(self.buffer))
            elif ch in self.WEAK and size >= (self.first_min if self.emitted == 0 else self.min_len):
                out += self._take(len(self.buffer))
            elif size >= self.max_len:
                out += self._take(len(self.buffer))
        return out

    def flush(self):
        return self._take(len(self.buffer))


def sentences_from_deltas(deltas, chunker=None, on_text=None):
    """Generator: deltas -> sentences. `on_text` receives every delta (for history/metrics)."""
    chunker = chunker or SentenceChunker()
    for delta in deltas:
        if on_text:
            on_text(delta)
        yield from chunker.feed(delta)
    yield from chunker.flush()
