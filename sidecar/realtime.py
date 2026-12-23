"""Realtime speech-to-speech engine (P2) with provider adapters.

The engine sends one captured utterance (16 kHz s16le mono) to a realtime voice model
and yields the spoken reply as 16 kHz PCM chunks while it streams in. It keeps one
session warm across follow-up turns and closes it when idle.

Adapters translate between the engine's events and each vendor's WebSocket messages:
- GeminiLiveAdapter: Gemini Live API (BidiGenerateContent), manual activity markers.
- OpenAIRealtimeAdapter: OpenAI-Realtime-style event protocol, which Zhipu GLM-Realtime
  follows (session.update / input_audio_buffer.* / response.*). Vendor dialects differ in
  session fields and output rate, so those are configurable.

NOTE: wire formats were written from vendor docs and are covered by mock tests only;
verify against the live service before enabling (see docs/实时语音改造方案.md, P2).
"""
import base64
import json
import os
import threading
import time
from dataclasses import dataclass, field

from audio import Resampler, chunks

INPUT_RATE = 16000
SEND_CHUNK = 3200  # 100 ms of 16 kHz s16le

DELEGATE_TOOL = {
    'name': 'delegate_task',
    'description': ('需要操作家电、查询或修改日程/备忘/待办/购物清单、查询实时信息，'
                    '或需要任何你自己做不到的事情时调用。goal 写清楚用户想办成什么。'),
    'parameters': {'goal': '用户想办成的事，用一句完整的中文描述'},
}

VOICE_INSTRUCTIONS = (
    '你是家里音箱上的语音助手，用自然、简短的中文口语回答，一般一到三句，先说结论。'
    '不要念出符号或列表。需要办事时调用 delegate_task 工具，'
    '工具返回后用一句话把结果告诉用户。'
)


@dataclass
class AudioOut:
    pcm: bytes
    rate: int


@dataclass
class Transcript:
    role: str      # 'user' | 'assistant'
    text: str
    final: bool = False


@dataclass
class ToolCall:
    call_id: str
    name: str
    args: dict


@dataclass
class TurnDone:
    pass


@dataclass
class Interrupted:
    pass


@dataclass
class RealtimeError:
    message: str
    retriable: bool = True


class RealtimeFailure(Exception):
    """Raised when the realtime service cannot serve a turn (caller should fall back)."""


@dataclass
class TurnResult:
    user_text: str = ''
    reply_text: str = ''
    tool_calls: list = field(default_factory=list)
    audio_bytes: int = 0
    interrupted: bool = False


def _b64(pcm):
    return base64.b64encode(pcm).decode('ascii')


class GeminiLiveAdapter:
    """Gemini Live API over raw WebSocket. Turn boundaries are marked by the client."""

    name = 'gemini_live'
    output_rate = 24000

    def __init__(self, model='gemini-4-live', voice=None, language='cmn-CN'):
        self.model = model
        self.voice = voice
        self.language = language

    def setup_message(self, instructions, tools):
        generation = {'responseModalities': ['AUDIO']}
        speech = {}
        if self.voice:
            speech['voiceConfig'] = {'prebuiltVoiceConfig': {'voiceName': self.voice}}
        if self.language:
            speech['languageCode'] = self.language
        if speech:
            generation['speechConfig'] = speech
        setup = {
            'model': f'models/{self.model}',
            'generationConfig': generation,
            'systemInstruction': {'parts': [{'text': instructions}]},
            'realtimeInputConfig': {'automaticActivityDetection': {'disabled': True}},
            'inputAudioTranscription': {},
            'outputAudioTranscription': {},
        }
        if tools:
            setup['tools'] = [{'functionDeclarations': [{
                'name': t['name'], 'description': t['description'],
                'parameters': {'type': 'OBJECT', 'required': list(t['parameters']),
                               'properties': {k: {'type': 'STRING', 'description': v}
                                              for k, v in t['parameters'].items()}},
            } for t in tools]}]
        return {'setup': setup}

    def open(self, transport, instructions, tools, timeout):
        transport.send(json.dumps(self.setup_message(instructions, tools)))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = transport.recv(0.2)
            if raw is None:
                continue
            msg = json.loads(raw)
            if 'setupComplete' in msg:
                return
            if 'error' in msg:
                raise RealtimeFailure(f"setup rejected: {msg['error']}")
        raise RealtimeFailure('setup timed out')

    def begin_input(self, transport):
        transport.send(json.dumps({'realtimeInput': {'activityStart': {}}}))

    def send_audio(self, transport, pcm):
        transport.send(json.dumps({'realtimeInput': {
            'audio': {'data': _b64(pcm), 'mimeType': f'audio/pcm;rate={INPUT_RATE}'}}}))

    def end_input(self, transport):
        transport.send(json.dumps({'realtimeInput': {'activityEnd': {}}}))

    def send_tool_result(self, transport, call, output):
        transport.send(json.dumps({'toolResponse': {'functionResponses': [
            {'id': call.call_id, 'name': call.name, 'response': {'result': output}}]}}))

    def parse(self, raw):
        msg = json.loads(raw)
        events = []
        content = msg.get('serverContent') or {}
        for part in (content.get('modelTurn') or {}).get('parts') or []:
            data = (part.get('inlineData') or {}).get('data')
            if data:
                events.append(AudioOut(base64.b64decode(data), self.output_rate))
        if (content.get('inputTranscription') or {}).get('text'):
            events.append(Transcript('user', content['inputTranscription']['text']))
        if (content.get('outputTranscription') or {}).get('text'):
            events.append(Transcript('assistant', content['outputTranscription']['text']))
        if content.get('interrupted'):
            events.append(Interrupted())
        for fc in (msg.get('toolCall') or {}).get('functionCalls') or []:
            events.append(ToolCall(fc.get('id', ''), fc.get('name', ''), fc.get('args') or {}))
        if content.get('turnComplete'):
            events.append(TurnDone())
        if 'goAway' in msg:
            events.append(RealtimeError('server going away', retriable=True))
        if 'error' in msg:
            events.append(RealtimeError(str(msg['error']), retriable=False))
        return events


class OpenAIRealtimeAdapter:
    """OpenAI-Realtime-style protocol (used by Zhipu GLM-Realtime and others)."""

    name = 'openai_realtime'

    DIALECTS = {
        # Zhipu GLM-Realtime: client commits the buffer; e2e speech output.
        'glm': {'input_audio_format': 'pcm', 'output_audio_format': 'pcm',
                'turn_detection': {'type': 'client_vad'},
                'beta_fields': {'chat_mode': 'audio', 'tts_source': 'e2e'}},
        'openai': {'input_audio_format': 'pcm16', 'output_audio_format': 'pcm16',
                   'turn_detection': None},
    }

    def __init__(self, dialect='glm', output_rate=24000, session_overrides=None, voice=None):
        if dialect not in self.DIALECTS:
            raise ValueError(f'unknown dialect: {dialect}')
        self.dialect = dialect
        self.output_rate = output_rate
        self.session_overrides = session_overrides or {}
        self.voice = voice

    def session_message(self, instructions, tools):
        session = dict(self.DIALECTS[self.dialect])
        session['instructions'] = instructions
        if self.voice:
            session['voice'] = self.voice
        if tools:
            session['tools'] = [{
                'type': 'function', 'name': t['name'], 'description': t['description'],
                'parameters': {'type': 'object', 'required': list(t['parameters']),
                               'properties': {k: {'type': 'string', 'description': v}
                                              for k, v in t['parameters'].items()}},
            } for t in tools]
        session.update(self.session_overrides)
        return {'type': 'session.update', 'session': session}

    def open(self, transport, instructions, tools, timeout):
        transport.send(json.dumps(self.session_message(instructions, tools)))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = transport.recv(0.2)
            if raw is None:
                continue
            msg = json.loads(raw)
            if msg.get('type') == 'session.updated':
                return
            if msg.get('type') == 'error':
                raise RealtimeFailure(f"session rejected: {msg.get('error')}")
        raise RealtimeFailure('session.update timed out')

    def begin_input(self, transport):
        transport.send(json.dumps({'type': 'input_audio_buffer.clear'}))

    def send_audio(self, transport, pcm):
        transport.send(json.dumps({'type': 'input_audio_buffer.append', 'audio': _b64(pcm),
                                   'client_timestamp': int(time.time() * 1000)}))

    def end_input(self, transport):
        transport.send(json.dumps({'type': 'input_audio_buffer.commit'}))
        transport.send(json.dumps({'type': 'response.create'}))

    def send_tool_result(self, transport, call, output):
        transport.send(json.dumps({'type': 'conversation.item.create', 'item': {
            'type': 'function_call_output', 'call_id': call.call_id, 'output': output}}))
        transport.send(json.dumps({'type': 'response.create'}))

    def parse(self, raw):
        msg = json.loads(raw)
        kind = msg.get('type', '')
        if kind == 'response.audio.delta' and msg.get('delta'):
            return [AudioOut(base64.b64decode(msg['delta']), self.output_rate)]
        if kind == 'response.audio_transcript.delta' and msg.get('delta'):
            return [Transcript('assistant', msg['delta'])]
        if kind == 'conversation.item.input_audio_transcription.completed':
            return [Transcript('user', msg.get('transcript', ''), final=True)]
        if kind == 'response.function_call_arguments.done':
            try:
                args = json.loads(msg.get('arguments') or '{}')
            except json.JSONDecodeError:
                args = {'raw': msg.get('arguments')}
            return [ToolCall(msg.get('call_id', ''), msg.get('name', ''), args)]
        if kind == 'response.done':
            # A response that only issued a tool call is not the end of the turn.
            output = (msg.get('response') or {}).get('output') or []
            if output and all(o.get('type') == 'function_call' for o in output):
                return []
            return [TurnDone()]
        if kind == 'input_audio_buffer.speech_started':
            return [Interrupted()]
        if kind == 'error':
            return [RealtimeError(str(msg.get('error')), retriable=False)]
        return []


class WebSocketTransport:
    """Synchronous WebSocket transport (websockets>=13). recv() returns None on timeout."""

    def __init__(self, url, headers=None, proxy=None, open_timeout=8):
        from websockets.sync.client import connect
        kwargs = {'additional_headers': headers or {}, 'open_timeout': open_timeout,
                  'max_size': 8 * 1024 * 1024}
        if proxy is not None:
            kwargs['proxy'] = proxy
        self.ws = connect(url, **kwargs)

    def send(self, text):
        self.ws.send(text)

    def recv(self, timeout):
        try:
            return self.ws.recv(timeout=timeout)
        except TimeoutError:
            return None

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


class RealtimeEngine:
    """Runs one half-duplex realtime turn at a time over a reusable session."""

    def __init__(self, adapter, connect, instructions=VOICE_INSTRUCTIONS, tools=(DELEGATE_TOOL,),
                 idle_close_s=60.0, open_timeout=8.0, first_audio_timeout=8.0, turn_timeout=45.0,
                 clock=time.monotonic):
        self.adapter = adapter
        self.connect = connect            # () -> transport
        self.instructions = instructions  # str or () -> str, evaluated per new session
        self.tools = list(tools)
        self.idle_close_s = idle_close_s
        self.open_timeout = open_timeout
        self.first_audio_timeout = first_audio_timeout
        self.turn_timeout = turn_timeout
        self.clock = clock
        self.lock = threading.Lock()
        self.transport = None
        self.last_used = 0.0

    @property
    def name(self):
        return self.adapter.name

    def _instructions(self):
        return self.instructions() if callable(self.instructions) else self.instructions

    def _ensure(self):
        if self.transport is not None and self.clock() - self.last_used > self.idle_close_s:
            self._close()
        if self.transport is None:
            transport = self.connect()
            try:
                self.adapter.open(transport, self._instructions(), self.tools, self.open_timeout)
            except Exception:
                transport.close()
                raise
            self.transport = transport
        self.last_used = self.clock()
        return self.transport

    def warmup(self):
        """Open the session ahead of the turn (called while the user is still talking)."""
        try:
            with self.lock:
                self._ensure()
            return True
        except Exception:
            return False

    def _close(self):
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    def close(self):
        with self.lock:
            self._close()

    def close_if_idle(self):
        """Close an idle session; never blocks (skips while a turn holds the session)."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            if self.transport is not None and self.clock() - self.last_used > self.idle_close_s:
                self._close()
        finally:
            self.lock.release()

    def stream_turn(self, pcm, check, on_tool, result):
        """Generator yielding 16 kHz reply PCM. Fills `result` with transcripts.

        `check()` raises to cancel; `on_tool(ToolCall) -> str` executes tools.
        Raises RealtimeFailure for service problems; the session is closed on any error.
        """
        with self.lock:
            try:
                transport = self._ensure()
                self.adapter.begin_input(transport)
                for piece in chunks(pcm, SEND_CHUNK):
                    self.adapter.send_audio(transport, piece)
                self.adapter.end_input(transport)
                resampler = None
                started = self.clock()
                got_audio = False
                while True:
                    check()
                    now = self.clock()
                    if not got_audio and now - started > self.first_audio_timeout:
                        raise RealtimeFailure('no reply audio in time')
                    if now - started > self.turn_timeout:
                        raise RealtimeFailure('turn timed out')
                    raw = transport.recv(0.2)
                    if raw is None:
                        continue
                    for event in self.adapter.parse(raw):
                        if isinstance(event, AudioOut):
                            if resampler is None or resampler.in_rate != event.rate:
                                resampler = Resampler(event.rate, INPUT_RATE)
                            out = resampler.process(event.pcm)
                            if out:
                                got_audio = True
                                result.audio_bytes += len(out)
                                yield out
                        elif isinstance(event, Transcript):
                            if event.role == 'user':
                                result.user_text = event.text if event.final else result.user_text + event.text
                            else:
                                result.reply_text += event.text
                        elif isinstance(event, ToolCall):
                            result.tool_calls.append(event)
                            output = on_tool(event)
                            check()
                            self.adapter.send_tool_result(transport, event, output)
                            started = self.clock()   # the model speaks again after the tool
                            got_audio = False
                        elif isinstance(event, Interrupted):
                            result.interrupted = True
                        elif isinstance(event, RealtimeError):
                            raise RealtimeFailure(event.message)
                        elif isinstance(event, TurnDone):
                            self.last_used = self.clock()
                            return
            except GeneratorExit:
                self._close()   # abandoned mid-turn: the session state is unknown
                raise
            except Exception:
                self._close()
                raise


def engine_from_env(env=None):
    """Build a RealtimeEngine from REALTIME_* variables, or None when not configured.

    REALTIME_PROVIDER = gemini | glm | openai
    REALTIME_API_KEY, REALTIME_MODEL, REALTIME_URL (optional override), REALTIME_PROXY,
    REALTIME_VOICE, REALTIME_OUTPUT_RATE, REALTIME_SESSION_JSON (extra session fields).
    """
    env = os.environ if env is None else env
    provider = env.get('REALTIME_PROVIDER', '').strip().lower()
    key = env.get('REALTIME_API_KEY', '').strip()
    if not provider or not key:
        return None
    proxy = env.get('REALTIME_PROXY') or None
    voice = env.get('REALTIME_VOICE') or None
    if provider == 'gemini':
        model = env.get('REALTIME_MODEL', 'gemini-4-live')
        adapter = GeminiLiveAdapter(model=model, voice=voice)
        url = env.get('REALTIME_URL') or (
            'wss://generativelanguage.googleapis.com/ws/'
            'google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key=' + key)
        headers = {}
    elif provider in ('glm', 'openai'):
        overrides = json.loads(env.get('REALTIME_SESSION_JSON') or '{}')
        model = env.get('REALTIME_MODEL', '')
        if model:
            overrides.setdefault('model', model)
        adapter = OpenAIRealtimeAdapter(dialect=provider, voice=voice,
                                        output_rate=int(env.get('REALTIME_OUTPUT_RATE', '24000')),
                                        session_overrides=overrides)
        default_url = ('wss://open.bigmodel.cn/api/paas/v4/realtime' if provider == 'glm'
                       else 'wss://api.openai.com/v1/realtime?model=' + model)
        url = env.get('REALTIME_URL') or default_url
        headers = {'Authorization': f'Bearer {key}'}
    else:
        raise ValueError(f'unknown REALTIME_PROVIDER: {provider}')
    return RealtimeEngine(adapter, lambda: WebSocketTransport(url, headers=headers, proxy=proxy))
