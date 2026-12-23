import json
import os
import struct
import tempfile
import unittest

import voice_sidecar
from convlog import ConversationLog
from guards import UsageMeter
from fastlane import DELEGATE_MARK
from voice_sidecar import ACK_PHRASE, Cancelled, MIN_AUDIO_BYTES, Sidecar


class Socket:
    def __init__(self):
        self.frames = []

    def sendall(self, data):
        _, kind, turn, size = struct.unpack('>IBQI', data[:17])
        self.frames.append((kind, turn, json.loads(data[17:]) if kind == 4 else size))

    def close(self):
        pass


class FakeFast:
    model = 'fake'

    def __init__(self, deltas=None, error=None):
        self.deltas, self.error = deltas or [], error
        self.calls, self.commits = [], []

    def stream(self, text, speaker_tag=''):
        self.calls.append(text)
        if self.error:
            raise self.error
        yield from self.deltas

    def commit(self, user_text, reply):
        self.commits.append((user_text, reply))


class FastLaneTurnTests(unittest.TestCase):
    def setUp(self):
        voice_sidecar.METRICS_FILE = '/dev/null'
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fast = FakeFast()
        self.s = Sidecar(model=object(), fast=self.fast,
                         convlog=ConversationLog(os.path.join(self.tmp.name, 'c.jsonl')),
                         usage=UsageMeter(os.path.join(self.tmp.name, 'u.json')))
        self.s.s = Socket()
        self.s.on_event(dict(event='welcome', protocol=2, sample_rate=16000, epoch='test'))
        self.s.on_event(dict(event='prepare', turn=1, epoch='test', activation=0))
        self.job = self.s.job
        self.job.pcm = b'\0' * MIN_AUDIO_BYTES
        # The device acknowledges immediately in these tests.
        self.job.playback_started.set()
        self.job.playback_done.set()
        self.spoken = []

        def tts(job, text):
            self.spoken.append(text)
            return b'\0' * 1920
        self.s.tts_pcm = tts
        self.s._stream_pcm = lambda job, pcm, start, sent: sent + len(pcm)
        self.agent_calls = []

        def think(job, text, speaker=None, check=None):
            self.agent_calls.append(text)
            return '已经关好了。'
        self.s.think = think

    def controls(self):
        return [d for kind, turn, d in self.s.s.frames if kind == 4]

    def say(self, text):
        self.s.asr = lambda pcm: text
        return self.s.handle_turn(self.job)

    def test_chat_is_answered_by_streaming_llm(self):
        self.fast.deltas = ['天空是蓝色的，', '因为瑞利散射。']
        self.assertEqual(self.say('为什么天空是蓝色的'), 'fast')
        self.assertEqual(self.spoken, ['天空是蓝色的，', '因为瑞利散射。'])
        self.assertEqual(self.agent_calls, [])
        self.assertEqual(self.fast.commits, [('为什么天空是蓝色的', '天空是蓝色的，因为瑞利散射。')])
        ops = [c['op'] for c in self.controls()]
        self.assertEqual(ops, ['play_start', 'play_end', 'finish'])
        self.assertEqual(self.controls()[-1]['reason'], 'reply_complete')

    def test_handoff_marker_goes_to_agent_with_ack(self):
        self.fast.deltas = ['<<', '转交>>']
        self.assertEqual(self.say('讲讲今天有什么安排吧'), 'agent')
        self.assertEqual(self.fast.calls, [])  # '安排' already needs the agent
        self.fast.deltas = [DELEGATE_MARK]
        self.spoken.clear()
        self.job.metrics_written = False
        self.assertEqual(self.say('现在外面冷不冷'), 'agent')
        self.assertEqual(self.fast.calls, ['现在外面冷不冷'])
        self.assertEqual(self.spoken, ['已经关好了。'])  # ack audio came from the cache
        self.assertEqual(self.fast.commits, [])

    def test_ack_is_spoken_first_and_cached(self):
        self.assertEqual(self.say('帮我查一下明天的日程'), 'agent')
        self.assertEqual(self.spoken, [ACK_PHRASE, '已经关好了。'])
        self.assertIn(ACK_PHRASE, self.s.tts_cache)

    def test_fast_lane_error_falls_back_to_agent(self):
        self.fast.error = OSError('connection refused')
        self.assertEqual(self.say('讲个笑话'), 'agent')
        self.assertEqual(self.agent_calls, ['讲个笑话'])

    def test_empty_fast_reply_finishes_turn(self):
        self.fast.deltas = ['  ']
        self.assertEqual(self.say('嗯嗯好的呀'), 'fast')
        self.assertEqual(self.controls()[-1]['reason'], 'empty_reply')

    def test_superseded_turn_stops_streaming(self):
        def deltas():
            yield '第一句话说完了。'
            self.s.on_event(dict(event='prepare', turn=2, epoch='test', activation=0))
            yield '第二句不该播。'
        self.fast.stream = lambda text, speaker_tag='': deltas()
        with self.assertRaises(Cancelled):
            self.say('随便聊聊天气以外的事')
        self.assertNotIn('第二句不该播。', self.spoken)

    def test_fast_lane_off_keeps_v23_behaviour(self):
        self.s.fast = None
        self.s.speak = lambda job, pcm, continue_dialog=True: None
        self.assertEqual(self.say('讲个笑话'), 'ok')
        self.assertEqual(self.agent_calls, ['讲个笑话'])
        self.assertEqual(self.spoken, ['已经关好了。'])


if __name__ == '__main__':
    unittest.main()
