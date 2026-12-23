"""Sidecar-level tests for the full assistant pipeline: realtime -> fast lane -> agent."""
import json
import os
import struct
import tempfile
import threading
import time
import unittest

import voice_sidecar
from convlog import ConversationLog
from guards import UsageMeter
from realtime import RealtimeFailure, ToolCall
from voice_sidecar import ACK_PHRASE, AGENT_LATER, MIN_AUDIO_BYTES, NETWORK_GLITCH, TOOL_LATER, Sidecar


class Socket:
    def __init__(self):
        self.frames = []

    def sendall(self, data):
        _, kind, turn, size = struct.unpack('>IBQI', data[:17])
        self.frames.append((kind, turn, json.loads(data[17:]) if kind == 4 else size))

    def close(self):
        pass


class FakeRealtime:
    name = 'fake_rt'

    def __init__(self):
        self.instructions = 'base'
        self.turns, self.tool_outputs = [], []
        self.warmups = 0
        self.script = lambda on_tool, result: [b'\1\0' * 3200]  # 200 ms of audio
        self.fail_after = None   # raise after this many chunks (0 = before any audio)

    def warmup(self):
        self.warmups += 1
        return True

    def close_if_idle(self):
        pass

    def stream_turn(self, pcm, check, on_tool, result):
        self.turns.append(pcm)
        chunks = self.script(on_tool, result)
        for i, chunk in enumerate(chunks):
            if self.fail_after is not None and i >= self.fail_after:
                raise RealtimeFailure('socket closed')
            check()
            result.audio_bytes += len(chunk)
            yield chunk
        if self.fail_after is not None and self.fail_after >= len(chunks):
            raise RealtimeFailure('socket closed')
        result.reply_text = result.reply_text or '实时回答。'


class FakeFast:
    model = 'fake'
    history_turns = 6

    def __init__(self):
        self.history, self.calls = [], []
        self.deltas = ['快车道回答。']

    def stream(self, text, speaker_tag=''):
        self.calls.append(text)
        yield from self.deltas

    def commit(self, user_text, reply):
        pass


class PipelineTests(unittest.TestCase):
    def setUp(self):
        voice_sidecar.METRICS_FILE = '/dev/null'
        self.saved_wait = voice_sidecar.AGENT_INLINE_WAIT_S, voice_sidecar.REALTIME_TOOL_WAIT_S
        self.addCleanup(self.restore)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.rt, self.fast = FakeRealtime(), FakeFast()
        self.log = ConversationLog(os.path.join(self.tmp.name, 'c.jsonl'))
        self.usage = UsageMeter(os.path.join(self.tmp.name, 'u.json'), daily_limit_s=0)
        self.s = Sidecar(model=object(), fast=self.fast, realtime=self.rt, convlog=self.log, usage=self.usage)
        self.s.s = Socket()
        self.s.on_event(dict(event='welcome', protocol=2, sample_rate=16000, epoch='test'))
        self.played, self.spoken, self.agent_calls = [], [], []
        self.agent_release = threading.Event()
        self.agent_release.set()

        def tts(job, text):
            self.spoken.append(text)
            return b'\0' * 1920
        self.s.tts_pcm = tts

        def stream(job, pcm, start, sent):
            self.played.append(pcm)
            return sent + len(pcm)
        self.s._stream_pcm = stream

        def think(job, text, speaker=None, check=None):
            self.agent_calls.append(text)
            self.agent_release.wait(3)
            return f'{text}，办好了。'
        self.s.think = think
        self.turn = 0

    def restore(self):
        voice_sidecar.AGENT_INLINE_WAIT_S, voice_sidecar.REALTIME_TOOL_WAIT_S = self.saved_wait

    def say(self, text):
        self.turn += 1
        self.s.on_event(dict(event='prepare', turn=self.turn, epoch='test', activation=0))
        job = self.s.job
        job.pcm = b'\0' * MIN_AUDIO_BYTES
        job.playback_started.set()
        job.playback_done.set()
        self.s.asr = lambda pcm: text
        return self.s.handle_turn(job)

    def controls(self):
        return [d for kind, turn, d in self.s.s.frames if kind == 4]

    def test_realtime_answers_chat_and_logs(self):
        self.assertEqual(self.say('讲个笑话'), 'realtime')
        self.assertEqual(self.played, [b'\1\0' * 3200])
        self.assertEqual(self.fast.calls, [])
        self.assertEqual(self.log.recent()[-1]['assistant'], '实时回答。')
        self.assertGreater(self.usage.used_s, 0.2)
        self.assertEqual([c['op'] for c in self.controls()], ['play_start', 'play_end', 'finish'])

    def test_prepare_warms_up_realtime(self):
        self.say('讲个笑话')
        deadline = time.monotonic() + 1
        while self.rt.warmups == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.rt.warmups, 1)

    def test_realtime_failure_before_audio_falls_back_to_fast_lane(self):
        self.rt.fail_after = 0
        self.assertEqual(self.say('讲个笑话'), 'fast')
        self.assertEqual(self.spoken, ['快车道回答。'])
        self.rt.fail_after = 0
        self.say('再讲一个')
        self.assertFalse(self.s.realtime_breaker.allow())   # two failures open the breaker
        self.rt.fail_after = None
        self.assertEqual(self.say('第三个'), 'fast')
        self.assertEqual(len(self.rt.turns), 2)

    def test_realtime_failure_mid_reply_apologises(self):
        self.rt.script = lambda on_tool, result: [b'\1\0' * 3200, b'\2\0' * 3200]
        self.rt.fail_after = 1
        self.assertEqual(self.say('讲个笑话'), 'realtime_broken')
        self.assertEqual(self.spoken, [NETWORK_GLITCH])

    def test_realtime_tool_call_uses_agent(self):
        def script(on_tool, result):
            out = on_tool(ToolCall('c1', 'delegate_task', {'goal': '把卧室灯关了'}))
            self.rt.tool_outputs.append(out)
            return [b'\1\0' * 3200]
        self.rt.script = script
        self.assertEqual(self.say('现在外面冷不冷'), 'realtime')
        self.assertEqual(self.agent_calls, ['把卧室灯关了'])
        self.assertEqual(self.rt.tool_outputs, ['把卧室灯关了，办好了。'])

    def test_slow_tool_result_is_announced_next_turn(self):
        voice_sidecar.REALTIME_TOOL_WAIT_S = 0.05
        self.agent_release.clear()

        def script(on_tool, result):
            self.rt.tool_outputs.append(on_tool(ToolCall('c1', 'delegate_task', {'goal': '查快递'})))
            return [b'\1\0' * 3200]
        self.rt.script = script
        self.say('现在外面冷不冷')
        self.assertEqual(self.rt.tool_outputs, [TOOL_LATER])
        self.agent_release.set()
        deadline = time.monotonic() + 2
        while self.s.delegator.busy() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.rt.script = lambda on_tool, result: [b'\1\0' * 3200]
        self.spoken.clear()
        self.say('讲个笑话')
        self.assertEqual(self.spoken, ['对了，刚才让我办的“查快递”有结果了：查快递，办好了。'])

    def test_tool_requests_skip_realtime_and_ack_first(self):
        self.assertEqual(self.say('帮我查一下明天的日程'), 'agent')
        self.assertEqual(self.rt.turns, [])
        self.assertEqual(self.spoken, [ACK_PHRASE, '帮我查一下明天的日程，办好了。'])

    def test_slow_agent_promises_and_reports_later(self):
        voice_sidecar.AGENT_INLINE_WAIT_S = 0.05
        self.agent_release.clear()
        self.assertEqual(self.say('帮我查一下明天的日程'), 'agent_later')
        self.assertEqual(self.spoken[-1], AGENT_LATER)
        self.agent_release.set()
        deadline = time.monotonic() + 2
        while self.s.delegator.busy() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.spoken.clear()
        self.say('讲个笑话')
        self.assertTrue(self.spoken[0].startswith('对了，刚才让我办的“帮我查一下明天的日程”有结果了'))

    def test_budget_exhausted_skips_realtime(self):
        self.s.usage = UsageMeter(os.path.join(self.tmp.name, 'u2.json'), daily_limit_s=1)
        self.s.usage.add(5)
        self.assertEqual(self.say('讲个笑话'), 'fast')
        self.assertEqual(self.rt.turns, [])

    def test_instructions_carry_recent_conversation(self):
        self.log.append('我叫小明', '你好小明')
        self.assertIn('我叫小明', self.rt.instructions())

    def test_fast_history_warm_started_from_log(self):
        self.log.append('问', '答')
        s = Sidecar(model=object(), fast=FakeFast(), convlog=self.log, usage=self.usage)
        self.assertEqual(s.fast.history, [{'role': 'user', 'content': '问'}, {'role': 'assistant', 'content': '答'}])

    def test_realtime_only_without_fast_lane_falls_back_to_agent(self):
        self.s.fast = None
        self.rt.fail_after = 0
        self.assertEqual(self.say('讲个笑话'), 'agent')
        self.assertEqual(self.agent_calls, ['讲个笑话'])


if __name__ == '__main__':
    unittest.main()
