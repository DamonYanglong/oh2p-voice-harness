import json
import os
import struct
import tempfile
import threading
import time
import unittest
import voice_sidecar
from voice_sidecar import Sidecar, Job, Cancelled, MIN_AUDIO_BYTES


class Socket:
    def __init__(self):
        self.frames = []

    def sendall(self, data):
        _, kind, turn, size = struct.unpack('>IBQI', data[:17])
        self.frames.append((kind, turn, json.loads(data[17:]) if kind == 4 else size))

    def close(self):
        pass


class SidecarTests(unittest.TestCase):
    def setUp(self):
        self.s = Sidecar(model=object())
        self.s.s = Socket()
        self.s.on_event(dict(event='welcome', protocol=2, sample_rate=16000, epoch='test'))
        self.prepare(1)

    def prepare(self, turn):
        self.s.on_event(dict(event='prepare', turn=turn, epoch='test', activation=0))
        return self.s.job

    def controls(self):
        return [data for kind, turn, data in self.s.s.frames if kind == 4]

    def test_short_audio_and_empty_asr_release_turn(self):
        self.s.job.pcm = b'\0' * 100
        self.s.handle_turn(self.s.job)
        self.assertEqual(self.controls()[-1]['reason'], 'short_audio')
        self.s.job.pcm = b'\0' * MIN_AUDIO_BYTES
        self.s.asr = lambda pcm: ''
        self.s.handle_turn(self.s.job)
        self.assertEqual(self.controls()[-1]['reason'], 'empty_transcript')

    def test_new_wakeup_cancels_worker_without_blocking_reader(self):
        old = self.s.job
        old.pcm = b'\0' * MIN_AUDIO_BYTES
        entered, release = threading.Event(), threading.Event()
        def asr(pcm):
            entered.set()
            release.wait(2)
            return 'obsolete'
        self.s.asr = asr
        outcome = []
        def run():
            try:
                self.s.handle_turn(old)
            except Cancelled:
                outcome.append('cancelled')
        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(entered.wait(1))
        new = self.prepare(2)
        self.s.on_audio(2, b'\0' * 1920)
        self.assertEqual(len(self.s.audio), 1920)
        self.assertTrue(old.cancelled.is_set())
        release.set()
        worker.join(1)
        self.assertEqual(outcome, ['cancelled'])
        self.assertEqual(self.controls(), [])

    def test_continuation_waits_for_device_ack(self):
        job = self.s.job
        job.playback_started.set()
        result = []
        def run():
            try:
                self.s.speak(job, b'\0' * 1920)
                result.append('done')
            except Exception as exc:
                result.append(type(exc).__name__)
        worker = threading.Thread(target=run)
        worker.start()
        deadline = time.monotonic() + 1
        while not any(c['op'] == 'play_end' for c in self.controls()) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(any(c['op'] == 'finish' for c in self.controls()))
        self.s.on_event(dict(event='playback_done', turn=1, epoch='test'))
        worker.join(1)
        self.assertEqual(result, ['done'])
        self.assertEqual(self.controls()[-1]['op'], 'finish')

    def test_stale_job_cannot_write_to_reconnected_socket(self):
        job = self.s.job
        self.s.generation += 1
        with self.assertRaises(Cancelled):
            self.s.control(job, 'finish', **{'continue': True})
        self.assertEqual(self.controls(), [])

    def test_harness_reply_matching_uses_ids_not_clock(self):
        job = self.s.job
        self.s.sid = 'ses_test'
        polls = 0
        def api(method, path, body=None, timeout=15):
            nonlocal polls
            if method == 'POST':
                return {}
            if path.endswith('/message'):
                polls += 1
                return {'data': [{'id': 'old', 'type': 'assistant'}] +
                        ([{'id': 'new', 'type': 'assistant', 'time': {'created': 1}}] if polls > 1 else [])}
            return {'data': {'time': {'completed': 2}, 'content': [{'type': 'text', 'text': 'new response'}]}}
        self.s._oc = api
        self.assertEqual(self.s.think(job, 'hello'), 'new response')

    def read_metrics(self, path):
        with open(path, encoding='utf-8') as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_turn_metrics_record_stage_timeline(self):
        with tempfile.TemporaryDirectory() as directory:
            voice_sidecar.METRICS_FILE = os.path.join(directory, 'metrics.jsonl')
            self.s.on_event(dict(event='capture_stopping', turn=1, epoch='test', reason='silence'))
            job = self.s.job
            job.pcm = b'\0' * MIN_AUDIO_BYTES
            self.s.asr = lambda pcm: '为什么天空是蓝色的'
            self.s.think = lambda job, text, speaker=None: '因为瑞利散射。'
            def tts(job, text):
                self.s.mark(job, 'tts_first_done')
                return b'\0' * 3840
            self.s.tts_pcm = tts
            self.s.speak = lambda job, pcm, continue_dialog=True: self.s.mark(job, 'first_chunk_sent')
            outcome = self.s.handle_turn(job)
            self.s.finish_metrics(job, outcome)
            [row] = self.read_metrics(voice_sidecar.METRICS_FILE)
        self.assertEqual(row['outcome'], 'ok')
        for name in ('capture_stopping', 'asr_done', 'route_done', 'voiceprint_done', 'think_done',
                     'tts_first_done', 'first_chunk_sent'):
            self.assertIn(name, row['marks'])
        for name in ('asr', 'think', 'tts_first', 'ttfa_est'):
            self.assertIn(name, row['durations'])
        self.assertEqual(row['text_chars'], 9)
        self.assertEqual(row['reply_chars'], 7)

    def test_cancelled_turn_metrics_written_once(self):
        with tempfile.TemporaryDirectory() as directory:
            voice_sidecar.METRICS_FILE = os.path.join(directory, 'metrics.jsonl')
            self.s.finish_metrics(self.s.job, 'cancelled')
            self.s.finish_metrics(self.s.job, 'error')
            rows = self.read_metrics(voice_sidecar.METRICS_FILE)
        self.assertEqual([r['outcome'] for r in rows], ['cancelled'])

    def test_metrics_failure_never_breaks_turn(self):
        voice_sidecar.METRICS_FILE = '/nonexistent-dir/metrics.jsonl'
        self.s.finish_metrics(self.s.job, 'ok')

    def test_short_audio_outcome_label(self):
        self.s.job.pcm = b'\0' * 100
        self.assertEqual(self.s.handle_turn(self.s.job), 'short_audio')

    def test_polite_goodbye_ends_without_matching_quoted_requests(self):
        self.assertTrue(self.s.wants_exit('没有了,再见!'))
        self.assertTrue(self.s.wants_exit('谢谢，再见。'))
        self.assertFalse(self.s.wants_exit('不要结束对话'))
        self.assertFalse(self.s.wants_exit('再见用英语怎么说'))


if __name__ == '__main__':
    unittest.main()
