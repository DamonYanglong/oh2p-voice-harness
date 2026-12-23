#!/usr/bin/env python3
"""OH2P v2.3: persistent audio reader, intent router (native XiaoAi + Home AI platform), acknowledged playback."""
import asyncio
from dataclasses import dataclass, field
import json
import os
import queue
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time

from backends import OpenCodeBackend, create_backend
from audio import duration_s
from convlog import ConversationLog
from delegation import Delegator, announcement
from fastlane import DelegateSniffer, StreamingChatClient, needs_agent, sentences_from_deltas, speaker_tag
from guards import CircuitBreaker, UsageMeter
from realtime import VOICE_INSTRUCTIONS, TurnResult, engine_from_env
from router import IntentRouter
from voiceprint import VoiceprintManager


def load_dotenv(path):
    if not os.path.exists(path):
        return
    with open(path, 'r', encoding='utf-8') as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'sidecar.env'))

BRIDGE_HOST = os.environ.get('BRIDGE_HOST', 'oh2p')
BRIDGE_PORT = int(os.environ.get('BRIDGE_PORT', '9936'))
BRIDGE_TOKEN = os.environ.get('BRIDGE_TOKEN', '')
OC_BASE = os.environ.get('OC_BASE', 'http://127.0.0.1:4096')
TTS_VOICE = os.environ.get('TTS_VOICE', 'zh-CN-XiaoxiaoNeural')
ASR_ENGINE = os.environ.get('ASR_ENGINE', 'auto').strip().lower()
SENSEVOICE_DIR = os.environ.get(
    'SENSEVOICE_DIR',
    os.path.expanduser('~/voice-harness/models/sensevoice'),
)
ASR_PROMPT = os.environ.get(
    'ASR_PROMPT',
    '以下是普通话简体中文家庭语音指令：小爱同学、客厅窗帘、主卧窗帘、空调、电视、灯光、闹钟、倒计时、家庭备忘、家庭日程、购物清单、打开、关闭、关上、拉上、拉开、播放、声音大一点、声音小一点。',
)
SESSION_FILE = os.path.expanduser('~/.voice_session_id')
METRICS_FILE = os.path.expanduser(os.environ.get('METRICS_FILE', '~/.voice_metrics.jsonl'))
# The bridge stops capture after this much trailing silence; used to estimate when speech ended.
BRIDGE_SILENCE_S = float(os.environ.get('BRIDGE_SILENCE_S', '1.2'))
MAGIC, SAMPLE_RATE, MAX_FRAME = 0x53504231, 16000, 65536
MIN_AUDIO_BYTES, MAX_AUDIO_BYTES, SPEAK_CHUNK = 9600, 16000 * 2 * 32, 1920
# Spoken immediately when a turn is handed to the slow agent, so the user knows we heard them.
ACK_PHRASE = os.environ.get('ACK_PHRASE', '好的，我看看。')
KEEPALIVE_SILENCE = b'\0' * 9600  # 300 ms of 16 kHz s16le silence while waiting for the agent
PREBUFFER_BYTES = 6400            # 200 ms buffered before playback starts, against jitter
# How long a turn waits for the agent before promising to report back later (P3).
AGENT_INLINE_WAIT_S = float(os.environ.get('AGENT_INLINE_WAIT_S', '12'))
REALTIME_TOOL_WAIT_S = float(os.environ.get('REALTIME_TOOL_WAIT_S', '6'))
REALTIME_DAILY_LIMIT_S = float(os.environ.get('REALTIME_DAILY_LIMIT_S', '0'))
REALTIME_USAGE_FILE = os.environ.get('REALTIME_USAGE_FILE', '~/.voice_realtime_usage.json')
CONVERSATION_LOG = os.environ.get('CONVERSATION_LOG', '~/.voice_conversations.jsonl')
AGENT_LATER = '这个要多花点时间，好了我第一时间告诉你。'
AGENT_FAILED = '抱歉，管家那边没办成，稍后再试一次吧。'
NETWORK_GLITCH = '抱歉，刚才网络断了一下，你再说一遍好吗。'
TOOL_LATER = '已经交给管家在后台处理，需要一点时间，完成后会主动告诉用户。'


def log(*args):
    print(time.strftime('[%Y-%m-%d %H:%M:%S]'), *args, flush=True)


class Cancelled(Exception):
    pass


@dataclass
class Job:
    turn: int
    epoch: str
    generation: int
    pcm: bytes = b''
    cancelled: threading.Event = field(default_factory=threading.Event)
    playback_done: threading.Event = field(default_factory=threading.Event)
    playback_started: threading.Event = field(default_factory=threading.Event)
    playback_error: str = ''
    native_exec_done: threading.Event = field(default_factory=threading.Event)
    native_exec_ok: bool = False
    native_exec_error: str = ''
    engine: str = ''
    marks: dict = field(default_factory=dict)
    text: str = ''
    reply: str = ''
    metrics_written: bool = False


class SenseVoiceASR:
    """Fast local Chinese/English ASR via sherpa-onnx SenseVoice-Small (int8)."""

    name = 'sensevoice'

    def __init__(self, model_dir=SENSEVOICE_DIR, num_threads=4):
        import sherpa_onnx
        model = os.path.join(model_dir, 'model.int8.onnx')
        tokens = os.path.join(model_dir, 'tokens.txt')
        log('loading sensevoice int8', model_dir)
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=model,
            tokens=tokens,
            num_threads=num_threads,
            use_itn=True,
            language='zh',
        )

    def transcribe_pcm(self, pcm):
        import numpy as np
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
        # Trim leading/trailing silence with 160ms pad to avoid hallucinations and speed up decode
        frame = 320
        n = len(samples) // frame
        if n > 0:
            rms = np.sqrt(np.mean(samples[:n * frame].reshape(n, frame) ** 2, axis=1))
            active = np.where(rms >= 0.01)[0]
            if len(active) == 0:
                return ''
            start = max(0, int(active[0]) - 8) * frame
            end = min(len(samples), (int(active[-1]) + 9) * frame)
            samples = samples[start:end]
        stream = self.recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        self.recognizer.decode_stream(stream)
        return (stream.result.text or '').strip()


class Sidecar:
    def __init__(self, model=None, router=None, backend=None, voiceprint=None, fast=None, realtime=None,
                 convlog=None, usage=None):
        self.asr_engine = 'custom'
        if model is None:
            sv_model = os.path.join(SENSEVOICE_DIR, 'model.int8.onnx')
            sv_tokens = os.path.join(SENSEVOICE_DIR, 'tokens.txt')
            if ASR_ENGINE in ('auto', 'sensevoice') and os.path.exists(sv_model) and os.path.exists(sv_tokens):
                model = SenseVoiceASR(SENSEVOICE_DIR)
                self.asr_engine = 'sensevoice'
            else:
                from faster_whisper import WhisperModel
                log('loading whisper small(int8)')
                model = WhisperModel('small', device='cpu', compute_type='int8')
                self.asr_engine = 'whisper'
        self.model = model
        self.router = router or IntentRouter()
        self.backend = backend or create_backend()
        self.voiceprint = voiceprint if voiceprint is not None else VoiceprintManager()
        self.fast = fast if fast is not None else StreamingChatClient.from_env()
        self.tts_cache = {}
        self.convlog = convlog or ConversationLog(CONVERSATION_LOG)
        self.realtime = realtime if realtime is not None else engine_from_env()
        if self.realtime is not None:
            self.realtime.instructions = self._realtime_instructions
        self.realtime_breaker = CircuitBreaker()
        self.usage = usage or UsageMeter(REALTIME_USAGE_FILE, REALTIME_DAILY_LIMIT_S)
        self.delegator = Delegator(self._run_agent, inline_wait_s=AGENT_INLINE_WAIT_S)
        if self.fast is not None and hasattr(self.fast, 'history'):
            self.fast.history = self.convlog.as_messages(getattr(self.fast, 'history_turns', 6))
        self.lock = threading.RLock()
        self.send_lock = threading.Lock()
        self.jobs = queue.Queue(maxsize=1)
        self.s = None
        self.epoch = None
        self.capabilities = set()
        self.generation = 0
        self.job = None
        self.audio = bytearray()
        self.enrolling_name = None
        self.enrolling_until = 0.0
        log('sidecar v2.3 ready', 'asr=' + self.asr_engine,
            'backend=' + getattr(self.backend, 'name', 'custom'),
            'native_routing=' + str(self.router.native_enabled),
            'voiceprint=' + str(self.voiceprint.enabled),
            'speakers=' + str(len(self.voiceprint.list_speakers())),
            'fastlane=' + (getattr(self.fast, 'model', 'custom') if self.fast else 'off'),
            'realtime=' + (self.realtime.name if self.realtime else 'off'))

    @property
    def sid(self):
        return getattr(self.backend, 'sid', None)

    @sid.setter
    def sid(self, value):
        if hasattr(self.backend, 'sid'):
            self.backend.sid = value

    @property
    def _oc(self):
        return self.backend._oc

    @_oc.setter
    def _oc(self, fn):
        if not isinstance(self.backend, OpenCodeBackend):
            self.backend = OpenCodeBackend(base_url=OC_BASE, session_file=SESSION_FILE)
        self.backend._oc = fn

    @staticmethod
    def frame(kind, turn, payload):
        if len(payload) > MAX_FRAME:
            raise ValueError('frame too large')
        return struct.pack('>IBQI', MAGIC, kind, turn, len(payload)) + payload

    def active(self, job):
        with self.lock:
            return (self.job is job and not job.cancelled.is_set() and
                    job.epoch == self.epoch and job.generation == self.generation)

    def check(self, job):
        if not self.active(job):
            raise Cancelled()

    def send(self, kind, turn, payload, job=None):
        with self.send_lock:
            if job is not None:
                self.check(job)
            with self.lock:
                sock = self.s
            if sock is None:
                raise OSError('bridge disconnected')
            sock.sendall(self.frame(kind, turn, payload))

    def control(self, job, op, **values):
        self.send(4, job.turn, json.dumps(dict(op=op, epoch=job.epoch, **values)).encode(), job)

    def disconnect(self):
        with self.lock:
            if self.job:
                self.job.cancelled.set()
            sock, self.s = self.s, None
            self.epoch = None
            self.capabilities = set()
            self.audio.clear()
            self.generation += 1
        if sock:
            sock.close()

    def connect(self):
        self.disconnect()
        sock = socket.create_connection((BRIDGE_HOST, BRIDGE_PORT), timeout=8)
        sock.settimeout(1)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self.lock:
            self.s = sock
        hello = {'op': 'hello', 'role': 'controller', 'version': 2}
        if BRIDGE_TOKEN:
            hello['token'] = BRIDGE_TOKEN
        self.send(4, 0, json.dumps(hello).encode())
        log('bridge connected', BRIDGE_HOST, BRIDGE_PORT)

    def on_event(self, ev):
        kind, turn = ev.get('event'), ev.get('turn')
        if kind == 'welcome':
            if ev.get('protocol') != 2 or ev.get('sample_rate') != SAMPLE_RATE:
                raise ValueError('incompatible bridge protocol')
            with self.lock:
                self.epoch = ev['epoch']
                self.capabilities = set(ev.get('capabilities') or [])
            log('bridge epoch', self.epoch, 'caps', sorted(self.capabilities))
            return
        if ev.get('epoch') != self.epoch:
            return
        if kind == 'prepare':
            with self.lock:
                if self.job:
                    self.job.cancelled.set()
                self.job = Job(turn, self.epoch, self.generation)
                self.audio = bytearray()
            log('listening turn', turn, 'activation', ev.get('activation'))
            if self.realtime is not None and self.realtime_breaker.allow() and self.usage.allow():
                # Open the realtime session while the user is still speaking.
                threading.Thread(target=self.realtime.warmup, name='realtime-warmup', daemon=True).start()
            return
        with self.lock:
            job = self.job
            if job is None or job.turn != turn:
                return
            if kind == 'cancel' or (kind == 'finished' and not ev.get('continue') and ev.get('reason') != 'native_exec'):
                job.cancelled.set()
                self.audio.clear()
                log(kind, turn, ev.get('reason'))
            elif kind == 'end':
                job.pcm, self.audio = bytes(self.audio), bytearray()
                self.mark(job, 'end')
            elif kind == 'capture_stopping':
                self.mark(job, 'capture_stopping')
            elif kind == 'playback_started':
                job.playback_started.set()
            elif kind in ('playback_done', 'playback_error'):
                job.playback_error = ev.get('reason', '') if kind == 'playback_error' else ''
                job.playback_done.set()
            elif kind == 'native_exec_done':
                job.native_exec_ok = bool(ev.get('ok'))
                job.native_exec_error = ev.get('reason', '')
                job.native_exec_done.set()
        if kind == 'end':
            if len(job.pcm) < MIN_AUDIO_BYTES or not ev.get('speech', True):
                self.control(job, 'finish', **{'continue': False}, reason='no_speech')
                return
            try:
                self.jobs.put_nowait(job)
            except queue.Full:
                try:
                    old = self.jobs.get_nowait()
                    old.cancelled.set()
                except queue.Empty:
                    pass
                self.jobs.put_nowait(job)

    def on_audio(self, turn, data):
        with self.lock:
            job = self.job
            if job is None or job.turn != turn or job.cancelled.is_set():
                return
            if len(data) % 2 or len(self.audio) + len(data) > MAX_AUDIO_BYTES:
                raise ValueError('invalid or excessive capture data')
            self.audio.extend(data)

    def think(self, job, text, speaker=None, check=None):
        """Ask the agent backend. `check` defaults to cancelling with the turn."""
        check_fn = check or self.check
        start = time.monotonic()
        try:
            reply = self.backend.ask(job, text, check_fn, speaker=speaker)
        except TypeError:
            reply = self.backend.ask(job, text, check_fn)
        log('backend', getattr(self.backend, 'name', 'custom'), job.turn,
            f'{time.monotonic()-start:.1f}s', repr(reply[:120]))
        return reply

    def _run_agent(self, goal, context):
        """Delegator worker: agent call detached from the turn, so a new wake-up won't cancel it."""
        return self.think(context['job'], goal, speaker=context.get('speaker'), check=lambda job: None)

    def _realtime_instructions(self):
        recap = self.convlog.recap()
        return VOICE_INSTRUCTIONS + (f'\n最近的对话：{recap}' if recap else '')

    def asr(self, pcm):
        if hasattr(self.model, 'transcribe_pcm'):
            return self.model.transcribe_pcm(pcm)
        import numpy as np
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
        segments, _ = self.model.transcribe(
            samples, language='zh', vad_filter=True,
            beam_size=1, condition_on_previous_text=False,
            initial_prompt=ASR_PROMPT or None,
        )
        return ''.join(segment.text for segment in segments).strip()

    @staticmethod
    def split_sentences(text):
        text = text.strip()
        if len(text) <= 45:
            return [text] if text else []
        parts = [p.strip() for p in re.split(r'(?<=[。！？!?])', text) if p.strip()]
        merged = []
        for p in parts:
            if merged and len(merged[-1]) < 12:
                merged[-1] += p
            else:
                merged.append(p)
        return merged or [text]

    @staticmethod
    def wants_exit(text):
        return IntentRouter.wants_exit(text)

    @staticmethod
    def spoken_text(text):
        text = re.sub(r'```[\s\S]*?```', '代码详情已留在会话中。', text)
        text = re.sub(r'[*#`_]', '', text)
        text = re.sub(r'\s+', ' ', text).strip()
        if len(text) > 260:
            end = max(text.rfind(mark, 0, 240) for mark in '。！？')
            text = text[:end + 1] if end > 60 else text[:240] + '。'
        return text

    def tts_pcm(self, job, text):
        import edge_tts
        with tempfile.TemporaryDirectory(prefix='oh2p-tts-') as directory:
            mp3 = os.path.join(directory, 'reply.mp3')

            async def synth():
                task = asyncio.create_task(edge_tts.Communicate(text, TTS_VOICE).save(mp3))
                try:
                    deadline = time.monotonic() + 25
                    while not task.done():
                        self.check(job)
                        if time.monotonic() > deadline:
                            raise TimeoutError('TTS timed out')
                        await asyncio.sleep(0.1)
                    await task
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

            asyncio.run(synth())
            self.check(job)
            result = subprocess.run(
                ['ffmpeg', '-loglevel', 'error', '-i', mp3, '-f', 's16le', '-ar', '16000', '-ac', '1', '-'],
                capture_output=True, timeout=15, check=True,
            )
            if not result.stdout or len(result.stdout) > 16000 * 2 * 70:
                raise ValueError('invalid TTS duration')
            self.mark(job, 'tts_first_done')
            return result.stdout

    def wait_event(self, job, event, timeout, check_playback_err=True):
        deadline = time.monotonic() + timeout
        while not event.wait(0.05):
            self.check(job)
            if time.monotonic() > deadline:
                raise TimeoutError('device acknowledgement timed out')
        self.check(job)
        if check_playback_err and job.playback_error:
            raise RuntimeError(job.playback_error)

    def try_native_exec(self, job, text):
        with self.lock:
            supported = 'native_exec' in self.capabilities
        if not supported:
            return False
        self.control(job, 'native_exec', text=text)
        self.wait_event(job, job.native_exec_done, 12, check_playback_err=False)
        if job.native_exec_ok:
            log('native_exec handled turn', job.turn, repr(text))
            return True
        log('native_exec failed, falling back to assistant', job.turn, job.native_exec_error)
        return False

    def _stream_pcm(self, job, pcm, start, sent_bytes):
        for offset in range(0, len(pcm), SPEAK_CHUNK):
            self.check(job)
            chunk = pcm[offset:offset + SPEAK_CHUNK]
            self.send(3, job.turn, chunk, job)
            self.mark(job, 'first_chunk_sent')
            sent_bytes += len(chunk)
            remaining = start + sent_bytes / 32000 - time.monotonic()
            if remaining > 0 and job.cancelled.wait(remaining):
                raise Cancelled()
        return sent_bytes

    def speak(self, job, pcm, continue_dialog=True):
        self.control(job, 'play_start')
        self.wait_event(job, job.playback_started, 5)
        self.mark(job, 'playback_started')
        self._stream_pcm(job, pcm, time.monotonic(), 0)
        self.control(job, 'play_end')
        self.wait_event(job, job.playback_done, 15)
        self.mark(job, 'playback_done')
        log('playback acknowledged', job.turn)
        self.control(job, 'finish', **{'continue': continue_dialog}, reason='reply_complete')

    def speak_text(self, job, text, continue_dialog=True):
        sentences = self.split_sentences(self.spoken_text(text))
        if not sentences:
            self.control(job, 'finish', **{'continue': continue_dialog}, reason='empty_reply')
            return
        self.mark(job, 'first_sentence')
        if len(sentences) == 1:
            audio = self.tts_pcm(job, sentences[0])
            log('reply ready', job.turn, len(audio), 'bytes')
            self.speak(job, audio, continue_dialog=continue_dialog)
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1) as pool:
            first_audio = self.tts_pcm(job, sentences[0])
            log('reply chunk 1 ready', job.turn, len(first_audio), 'bytes')
            next_future = pool.submit(self.tts_pcm, job, sentences[1])
            self.control(job, 'play_start')
            self.wait_event(job, job.playback_started, 5)
            self.mark(job, 'playback_started')
            start = time.monotonic()
            sent = self._stream_pcm(job, first_audio, start, 0)
            for idx in range(1, len(sentences)):
                audio = next_future.result()
                if idx + 1 < len(sentences):
                    next_future = pool.submit(self.tts_pcm, job, sentences[idx + 1])
                sent = self._stream_pcm(job, audio, start, sent)
            self.control(job, 'play_end')
            self.wait_event(job, job.playback_done, 15)
            self.mark(job, 'playback_done')
            log('playback acknowledged', job.turn)
            self.control(job, 'finish', **{'continue': continue_dialog}, reason='reply_complete')

    def _synth(self, job, text):
        """TTS with a tiny cache for fixed phrases such as the hand-off acknowledgement."""
        if text in self.tts_cache:
            self.mark(job, 'tts_first_done')
            return self.tts_cache[text]
        audio = self.tts_pcm(job, text)
        if text == ACK_PHRASE:
            self.tts_cache[text] = audio
        return audio

    def speak_stream(self, job, sentences, continue_dialog=True):
        """Synthesize and play sentences as they arrive (see play_stream)."""
        self.play_stream(job, self._synth_iter(job, sentences), continue_dialog=continue_dialog)

    def _synth_iter(self, job, sentences):
        for sentence in sentences:
            self.check(job)
            text = self.spoken_text(sentence)
            if text:
                self.mark(job, 'first_sentence')
                yield self._synth(job, text)

    def play_stream(self, job, audio_items, continue_dialog=True, prebuffer_bytes=PREBUFFER_BYTES):
        """Play 16 kHz PCM items as soon as they are produced.

        A producer thread drains `audio_items` (which may block on an LLM, a realtime
        session or the agent); this thread starts playback once `prebuffer_bytes` are
        ready and keeps the device fed with silence while later audio is still coming.
        """
        audio_q = queue.Queue()
        done = object()

        def produce():
            try:
                for item in audio_items:
                    if item:
                        audio_q.put(item)
                audio_q.put(done)
            except BaseException as error:  # handed to the playback thread
                audio_q.put(error)

        threading.Thread(target=produce, name=f'audio-{job.turn}', daemon=True).start()
        started, start, sent = False, 0.0, 0
        pending, finished = [], False
        while not finished:
            try:
                item = audio_q.get(timeout=0.3)
            except queue.Empty:
                self.check(job)
                if started:
                    sent = self._stream_pcm(job, KEEPALIVE_SILENCE, start, sent)
                continue
            if isinstance(item, BaseException):
                raise item
            if item is done:
                finished = True
            else:
                pending.append(item)
            if not started and (finished or sum(map(len, pending)) >= prebuffer_bytes) and pending:
                self.control(job, 'play_start')
                self.wait_event(job, job.playback_started, 5)
                self.mark(job, 'playback_started')
                started, start = True, time.monotonic()
            if started:
                for piece in pending:
                    sent = self._stream_pcm(job, piece, start, sent)
                pending = []
        if not started:
            self.control(job, 'finish', **{'continue': continue_dialog}, reason='empty_reply')
            return
        self.control(job, 'play_end')
        self.wait_event(job, job.playback_done, 15)
        self.mark(job, 'playback_done')
        log('playback acknowledged', job.turn)
        self.control(job, 'finish', **{'continue': continue_dialog}, reason='reply_complete')

    def _first_token_marked(self, job, deltas):
        for delta in deltas:
            self.mark(job, 'llm_first_token')
            self.check(job)
            yield delta

    def _realtime_usable(self):
        return self.realtime is not None and self.realtime_breaker.allow() and self.usage.allow()

    def _realtime_tool(self, job, text, speaker, call):
        """Run a realtime model's delegate_task call through the delegator."""
        goal = str(call.args.get('goal') or text)
        log('realtime tool', job.turn, call.name, repr(goal[:80]))
        try:
            item = self.delegator.submit(goal, {'job': job, 'speaker': speaker}, wait_s=REALTIME_TOOL_WAIT_S)
        except RuntimeError:
            return '管家现在太忙，请稍后再试。'
        if item is None:
            return TOOL_LATER
        return item.result if not item.error else '办理失败：' + item.error

    def _realtime_audio(self, job, text, speaker):
        """Yield the realtime model's reply. Raises on service failure."""
        result = TurnResult()
        try:
            for pcm in self.realtime.stream_turn(job.pcm, lambda: self.check(job),
                                                 lambda call: self._realtime_tool(job, text, speaker, call), result):
                self.mark(job, 'realtime_first_audio')
                yield pcm
        finally:
            self.usage.add(duration_s(job.pcm) + result.audio_bytes / 32000)
        job.reply = result.reply_text
        job.engine = 'realtime'

    def _fast_audio(self, job, text, speaker):
        """Yield the fast lane's reply; returns False when the agent should take over."""
        try:
            sniff = DelegateSniffer(self._first_token_marked(job, self.fast.stream(text, speaker_tag(speaker))))
        except Cancelled:
            raise
        except Exception as error:
            log('fast lane unavailable, using agent', job.turn, type(error).__name__, str(error)[:120])
            return False
        if sniff.delegate:
            log('fast lane handed off', job.turn)
            return False
        parts = []
        yield from self._synth_iter(job, sentences_from_deltas(sniff.rest(), on_text=parts.append))
        job.reply = ''.join(parts)
        job.engine = 'fast'
        self.fast.commit(text, job.reply)
        return True

    def _agent_sentences(self, job, text, speaker):
        """Acknowledge, wait a bounded time for the agent, otherwise promise a later report."""
        yield ACK_PHRASE
        job.engine = 'agent'
        try:
            item = self.delegator.submit(text, {'job': job, 'speaker': speaker}, wait_s=AGENT_INLINE_WAIT_S)
        except RuntimeError:
            item = None
        self.mark(job, 'think_done')
        if item is None:
            job.engine = 'agent_later'
            reply = AGENT_LATER
        else:
            reply = item.result if not item.error else AGENT_FAILED
        job.reply = reply
        yield from self.split_sentences(self.spoken_text(reply))

    def _assistant_audio(self, job, text, reason, speaker, announcements):
        """Producer for one assistant turn: realtime -> fast lane -> agent, in one playback."""
        for sentence in announcements:
            yield self._synth(job, sentence)
        if not needs_agent(text, reason):
            if self._realtime_usable():
                played = False
                try:
                    for pcm in self._realtime_audio(job, text, speaker):
                        played = True
                        yield pcm
                    self.realtime_breaker.success()
                    return
                except Cancelled:
                    raise
                except Exception as error:
                    self.realtime_breaker.failure()
                    log('realtime failed', job.turn, type(error).__name__, str(error)[:120],
                        'breaker=' + self.realtime_breaker.state())
                    if played:
                        job.engine = 'realtime_broken'
                        yield self._synth(job, NETWORK_GLITCH)
                        return
            if self.fast is not None:
                handled = yield from self._fast_audio(job, text, speaker)
                if handled:
                    return
        yield from self._synth_iter(job, self._agent_sentences(job, text, speaker))

    def _finish_enrollment_step(self, job, name):
        ok, count, msg = self.voiceprint.enroll(name, job.pcm)
        log('voiceprint enroll', name, ok, count)
        if ok and count < 3:
            self.enrolling_name = name
            self.enrolling_until = time.monotonic() + 60
            msg = f'好的，已录入{name}第{count}条声纹，请随便再说一句。'
        elif ok:
            self.enrolling_name = None
            self.enrolling_until = 0.0
            msg = f'太好了，{name}的声纹已经录满{count}条样本，以后我就能稳稳认出你了。'
        self.speak_text(job, msg, continue_dialog=True)

    def handle_turn(self, job):
        """Run one turn and return an outcome label for latency metrics."""
        self.check(job)
        if len(job.pcm) < MIN_AUDIO_BYTES:
            self.control(job, 'finish', **{'continue': False}, reason='short_audio')
            return 'short_audio'
        started = time.monotonic()
        self.mark(job, 'asr_start')
        text = self.asr(job.pcm)
        self.mark(job, 'asr_done')
        job.text = text
        self.check(job)
        log('ASR', job.turn, f'{time.monotonic()-started:.2f}s', repr(text))
        if not text:
            self.control(job, 'finish', **{'continue': False}, reason='empty_transcript')
            return 'empty_transcript'
        decision = self.router.route(text)
        self.mark(job, 'route_done')
        log('route', job.turn, decision.target, decision.reason, repr(decision.text))
        if decision.target == 'exit':
            self.enrolling_name = None
            self.speak_text(job, '好的，需要时再叫我。', continue_dialog=False)
            return 'exit'
        if decision.target == 'enroll_voice':
            self._finish_enrollment_step(job, decision.text)
            return 'voice_admin'
        if self.enrolling_name and time.monotonic() < self.enrolling_until and decision.target == 'assistant':
            self._finish_enrollment_step(job, self.enrolling_name)
            return 'voice_admin'
        self.enrolling_name = None
        if decision.target == 'delete_voice':
            removed = self.voiceprint.remove(decision.text)
            msg = f'好的，已经删除{decision.text}的声纹。' if removed else f'我这边还没有记录{decision.text}的声纹。'
            log('voiceprint delete', decision.text, removed)
            self.speak_text(job, msg, continue_dialog=True)
            return 'voice_admin'
        if decision.target == 'list_voices':
            speakers = self.voiceprint.list_speakers()
            if not speakers:
                msg = '目前还没有录入任何人的声纹。你可以对我说，记住我的声音，我是某某。'
            else:
                names = '、'.join(f'{n}' for n, _ in speakers)
                msg = f'目前我认识{names}的声音。'
            self.speak_text(job, msg, continue_dialog=True)
            return 'voice_admin'
        if decision.target == 'native':
            handled = self.try_native_exec(job, decision.text)
            self.mark(job, 'native_done')
            if handled:
                return 'native'
        speaker = self.voiceprint.identify(job.pcm)
        self.mark(job, 'voiceprint_done')
        if speaker.has_profiles:
            log('speaker', job.turn, speaker.name or 'unknown', f'score={speaker.score:.2f}', f'matched={speaker.matched}')
        if self.fast is not None or self.realtime is not None:
            announcements = [announcement(item) for item in self.delegator.pop_ready()]
            self.play_stream(job, self._assistant_audio(job, decision.text, decision.reason, speaker, announcements))
            log('reply', job.turn, job.engine, repr(job.reply[:120]))
            self.convlog.append(job.text, job.reply, engine=job.engine,
                                speaker=speaker.name if getattr(speaker, 'matched', False) else '')
            return job.engine or 'empty'
        if speaker.has_profiles:
            reply = self.think(job, decision.text, speaker=speaker)
        else:
            reply = self.think(job, decision.text)
        self.mark(job, 'think_done')
        job.reply = reply
        self.check(job)
        self.speak_text(job, reply, continue_dialog=True)
        return 'ok'

    @staticmethod
    def mark(job, name):
        """Record the first wall-clock time a stage is reached in this turn."""
        job.marks.setdefault(name, time.time())

    def finish_metrics(self, job, outcome):
        """Append one JSONL row per turn. Metrics must never break a conversation."""
        if job.metrics_written:
            return
        job.metrics_written = True
        m = job.marks

        def span(a, b):
            return round(m[b] - m[a], 3) if a in m and b in m else None

        durations = {
            'asr': span('asr_start', 'asr_done'),
            'native': span('route_done', 'native_done'),
            'voiceprint': span('native_done' if 'native_done' in m else 'route_done', 'voiceprint_done'),
            'think': span('voiceprint_done', 'think_done'),
            'llm_ttft': span('voiceprint_done', 'llm_first_token'),
            'realtime_first_audio': span('voiceprint_done', 'realtime_first_audio'),
            'tts_first': span('first_sentence', 'tts_first_done'),
            'end_to_first_chunk': span('end', 'first_chunk_sent'),
        }
        if 'capture_stopping' in m and 'first_chunk_sent' in m:
            durations['ttfa_est'] = round(m['first_chunk_sent'] - m['capture_stopping'] + BRIDGE_SILENCE_S, 3)
        row = dict(ts=time.strftime('%Y-%m-%dT%H:%M:%S%z'), turn=job.turn, epoch=job.epoch, outcome=outcome,
                   backend=getattr(self.backend, 'name', 'custom'), asr=self.asr_engine, engine=job.engine,
                   text_chars=len(job.text), reply_chars=len(job.reply),
                   marks={k: round(v, 3) for k, v in m.items()},
                   durations={k: v for k, v in durations.items() if v is not None})
        try:
            with open(METRICS_FILE, 'a', encoding='utf-8') as f:
                f.write(json.dumps(row, ensure_ascii=False) + '\n')
        except OSError as error:
            log('metrics write failed', type(error).__name__, str(error)[:120])

    def worker(self):
        while True:
            job = self.jobs.get()
            outcome = 'error'
            try:
                outcome = self.handle_turn(job)
            except Cancelled:
                outcome = 'cancelled'
                log('discarded superseded output', job.turn)
            except Exception as error:
                outcome = 'error:' + type(error).__name__
                log('turn failed', job.turn, type(error).__name__, str(error)[:160])
                try:
                    self.control(job, 'cancel', reason='backend_error')
                except (OSError, Cancelled):
                    pass
            finally:
                self.finish_metrics(job, outcome)
                self.jobs.task_done()

    def run(self):
        threading.Thread(target=self.worker, name='harness-worker', daemon=True).start()
        while True:
            try:
                self.connect()
                buf = bytearray()
                ping_at = time.monotonic()
                while True:
                    if time.monotonic() - ping_at >= 5:
                        self.send(4, 0, b'{"op":"ping"}')
                        ping_at = time.monotonic()
                        if self.realtime is not None:
                            self.realtime.close_if_idle()
                    try:
                        data = self.s.recv(65536)
                    except socket.timeout:
                        continue
                    if not data:
                        raise OSError('bridge closed')
                    buf.extend(data)
                    while len(buf) >= 17:
                        magic, kind, turn, length = struct.unpack('>IBQI', buf[:17])
                        if magic != MAGIC or length > MAX_FRAME:
                            raise ValueError('invalid frame')
                        if len(buf) < 17 + length:
                            break
                        payload = bytes(buf[17:17 + length])
                        del buf[:17 + length]
                        if kind == 1:
                            self.on_event(json.loads(payload))
                        elif kind == 2:
                            self.on_audio(turn, payload)
            except (OSError, ValueError, Cancelled) as error:
                log('bridge reconnect', type(error).__name__, str(error)[:120])
                self.disconnect()
                time.sleep(2)


if __name__ == '__main__':
    Sidecar().run()
