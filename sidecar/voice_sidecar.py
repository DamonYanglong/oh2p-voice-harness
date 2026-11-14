#!/usr/bin/env python3
"""OH2P v2: persistent audio reader, serialized harness worker, acknowledged playback.

The backend retains its OpenCode session. A new wakeup cancels obsolete speech
output; it does not forcibly terminate tools already running inside the harness.
"""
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
import urllib.request

BRIDGE_HOST = os.environ.get('BRIDGE_HOST', 'oh2p')
BRIDGE_PORT = int(os.environ.get('BRIDGE_PORT', '9936'))
OC_BASE = os.environ.get('OC_BASE', 'http://127.0.0.1:4096')
TTS_VOICE = os.environ.get('TTS_VOICE', 'zh-CN-XiaoxiaoNeural')
SESSION_FILE = os.path.expanduser('~/.voice_session_id')
MAGIC, SAMPLE_RATE, MAX_FRAME = 0x53504231, 16000, 65536
MIN_AUDIO_BYTES, MAX_AUDIO_BYTES, SPEAK_CHUNK = 9600, 16000 * 2 * 32, 1920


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


class Sidecar:
    def __init__(self, model=None):
        if model is None:
            from faster_whisper import WhisperModel
            log('loading whisper small(int8)')
            model = WhisperModel('small', device='cpu', compute_type='int8')
        self.model = model
        self.lock = threading.RLock()
        self.send_lock = threading.Lock()
        self.jobs = queue.Queue(maxsize=1)
        self.s = None
        self.epoch = None
        self.generation = 0
        self.job = None
        self.audio = bytearray()
        self.sid = None
        log('sidecar v2 ready')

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
        self.send(4, 0, b'{"op":"hello","role":"controller","version":2}')
        log('bridge connected', BRIDGE_HOST, BRIDGE_PORT)

    def on_event(self, ev):
        kind, turn = ev.get('event'), ev.get('turn')
        if kind == 'welcome':
            if ev.get('protocol') != 2 or ev.get('sample_rate') != SAMPLE_RATE:
                raise ValueError('incompatible bridge protocol')
            with self.lock:
                self.epoch = ev['epoch']
            log('bridge epoch', self.epoch)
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
            return
        with self.lock:
            job = self.job
            if job is None or job.turn != turn:
                return
            if kind == 'cancel' or kind == 'finished' and not ev.get('continue'):
                job.cancelled.set()
                self.audio.clear()
                log(kind, turn, ev.get('reason'))
            elif kind == 'end':
                job.pcm, self.audio = bytes(self.audio), bytearray()
            elif kind == 'playback_started':
                job.playback_started.set()
            elif kind in ('playback_done', 'playback_error'):
                job.playback_error = ev.get('reason', '') if kind == 'playback_error' else ''
                job.playback_done.set()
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

    def _oc(self, method, path, body=None, timeout=15):
        req = urllib.request.Request(
            OC_BASE + path, method=method,
            data=json.dumps(body or {}).encode() if method == 'POST' else None,
            headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read() or b'{}')

    def init_session(self):
        if os.path.exists(SESSION_FILE):
            with open(SESSION_FILE) as f:
                sid = f.read().strip()
            if sid:
                try:
                    self._oc('GET', f'/api/session/{sid}', timeout=8)
                    return sid
                except Exception:
                    log('previous harness session unavailable')
        result = self._oc('POST', '/api/session', {})
        def find_id(obj):
            if isinstance(obj, dict):
                value = obj.get('id')
                if isinstance(value, str) and value.startswith('ses_'):
                    return value
                for value in obj.values():
                    found = find_id(value)
                    if found:
                        return found
            if isinstance(obj, list):
                for value in obj:
                    found = find_id(value)
                    if found:
                        return found
        sid = find_id(result)
        if not sid:
            raise RuntimeError('session API did not return a session ID')
        tmp = SESSION_FILE + '.tmp'
        with open(tmp, 'w') as f:
            f.write(sid)
        os.replace(tmp, SESSION_FILE)
        return sid

    def think(self, job, text):
        if not self.sid:
            self.sid = self.init_session()
        self.check(job)
        before = self._oc('GET', f'/api/session/{self.sid}/message')
        seen = {m.get('id') for m in before.get('data') or []}
        self.check(job)
        prompt = ('[语音交互要求：这是用户通过音箱说的话。请用自然口语简短回答，通常一到三句；'
                  '不要使用 Markdown、表情或主动复述历史。需要详细解释时再展开。]\n用户说：' + text)
        start = time.monotonic()
        self._oc('POST', f'/api/session/{self.sid}/prompt', {'prompt': {'text': prompt}}, timeout=30)
        deadline = start + 90
        # Finish observing a submitted harness turn before submitting the next.
        # Superseded output is discarded; harness tools are not forcibly killed.
        while time.monotonic() < deadline:
            listing = self._oc('GET', f'/api/session/{self.sid}/message')
            for message in listing.get('data') or []:
                if message.get('type') != 'assistant' or message.get('id') in seen or not message.get('id'):
                    continue
                detail = self._oc('GET', f"/api/session/{self.sid}/message/{message['id']}").get('data') or {}
                if not (detail.get('time') or {}).get('completed'):
                    continue
                reply = ' '.join(c['text'] for c in detail.get('content') or []
                                 if c.get('type') == 'text' and c.get('text'))
                if reply:
                    log('harness', job.turn, f'{time.monotonic()-start:.1f}s', repr(reply[:120]))
                    self.check(job)
                    return reply
            time.sleep(0.3)
        raise TimeoutError('harness response exceeded 90 seconds')

    def asr(self, pcm):
        import numpy as np
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
        segments, _ = self.model.transcribe(samples, language='zh', vad_filter=True,
                                             beam_size=1, condition_on_previous_text=False)
        return ''.join(segment.text for segment in segments).strip()

    @staticmethod
    def wants_exit(text):
        normalized = re.sub(r'[\s，,。.!！?？]+', '', text)
        return normalized in {'再见', '结束对话', '停止对话', '退出语音', '不用了',
                              '没有了再见', '没事了再见', '谢谢再见', '好的再见', '好再见'}

    @staticmethod
    def spoken_text(text):
        text = re.sub(r'```[\s\S]*?```', '代码详情已留在会话中。', text)
        text = re.sub(r'[*#`_]', '', text)
        text = re.sub(r'\s+', ' ', text).strip()
        if len(text) > 260:
            end = max(text.rfind(mark, 0, 240) for mark in '。！？')
            text = text[:end+1] if end > 60 else text[:240] + '。'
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
            result = subprocess.run(['ffmpeg', '-loglevel', 'error', '-i', mp3,
                                     '-f', 's16le', '-ar', '16000', '-ac', '1', '-'],
                                    capture_output=True, timeout=15, check=True)
            if not result.stdout or len(result.stdout) > 16000 * 2 * 70:
                raise ValueError('invalid TTS duration')
            return result.stdout

    def wait_event(self, job, event, timeout):
        deadline = time.monotonic() + timeout
        while not event.wait(0.05):
            self.check(job)
            if time.monotonic() > deadline:
                raise TimeoutError('device playback acknowledgement timed out')
        self.check(job)
        if job.playback_error:
            raise RuntimeError(job.playback_error)

    def speak(self, job, pcm, continue_dialog=True):
        self.control(job, 'play_start')
        self.wait_event(job, job.playback_started, 5)
        start = time.monotonic()
        for offset in range(0, len(pcm), SPEAK_CHUNK):
            self.check(job)
            self.send(3, job.turn, pcm[offset:offset + SPEAK_CHUNK], job)
            remaining = start + (offset + min(SPEAK_CHUNK, len(pcm)-offset)) / 32000 - time.monotonic()
            if remaining > 0 and job.cancelled.wait(remaining):
                raise Cancelled()
        self.control(job, 'play_end')
        self.wait_event(job, job.playback_done, 15)
        log('playback acknowledged', job.turn)
        self.control(job, 'finish', **{'continue': continue_dialog}, reason='reply_complete')

    def handle_turn(self, job):
        self.check(job)
        if len(job.pcm) < MIN_AUDIO_BYTES:
            self.control(job, 'finish', **{'continue': False}, reason='short_audio')
            return
        started = time.monotonic()
        text = self.asr(job.pcm)
        self.check(job)
        log('ASR', job.turn, f'{time.monotonic()-started:.1f}s', repr(text))
        if not text:
            self.control(job, 'finish', **{'continue': False}, reason='empty_transcript')
            return
        end = self.wants_exit(text)
        reply = '好的，需要时再叫我。' if end else self.think(job, text)
        self.check(job)
        audio = self.tts_pcm(job, self.spoken_text(reply))
        log('reply ready', job.turn, len(audio), 'bytes')
        self.speak(job, audio, not end)

    def worker(self):
        while True:
            job = self.jobs.get()
            try:
                self.handle_turn(job)
            except Cancelled:
                log('discarded superseded output', job.turn)
            except Exception as error:
                log('turn failed', job.turn, type(error).__name__, str(error)[:160])
                try:
                    self.control(job, 'cancel', reason='backend_error')
                except (OSError, Cancelled):
                    pass
            finally:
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
                        payload = bytes(buf[17:17+length])
                        del buf[:17+length]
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
