import base64
import json
import unittest

import numpy as np

from realtime import (DELEGATE_TOOL, GeminiLiveAdapter, OpenAIRealtimeAdapter, RealtimeEngine,
                      RealtimeFailure, TurnResult, engine_from_env)


def pcm24k(ms, value=1000):
    return (np.ones(24 * ms) * value).astype('<i2').tobytes()


class FakeTransport:
    """Scripted server: `react(message_dict, transport)` may enqueue replies."""

    def __init__(self, react):
        self.react = react
        self.sent = []
        self.inbox = []
        self.closed = False

    def send(self, text):
        msg = json.loads(text)
        self.sent.append(msg)
        self.react(msg, self)

    def push(self, obj):
        self.inbox.append(json.dumps(obj))

    def recv(self, timeout):
        return self.inbox.pop(0) if self.inbox else None

    def close(self):
        self.closed = True


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def gemini_server(tool=False, error=False):
    state = {'tool_done': False}

    def react(msg, t):
        if 'setup' in msg:
            t.push({'setupComplete': {}})
        elif msg.get('realtimeInput', {}).get('activityEnd') is not None:
            if error:
                t.push({'error': {'code': 500, 'message': 'boom'}})
                return
            t.push({'serverContent': {'inputTranscription': {'text': '今天冷吗'}}})
            if tool:
                t.push({'toolCall': {'functionCalls': [{'id': 'c1', 'name': 'delegate_task',
                                                        'args': {'goal': '查天气'}}]}})
                return
            reply(t)
        elif 'toolResponse' in msg:
            state['tool_done'] = True
            reply(t)

    def reply(t):
        for _ in range(2):
            t.push({'serverContent': {'modelTurn': {'parts': [
                {'inlineData': {'mimeType': 'audio/pcm;rate=24000', 'data': base64.b64encode(pcm24k(60)).decode()}}]}}})
        t.push({'serverContent': {'outputTranscription': {'text': '有点冷。'}}})
        t.push({'serverContent': {'turnComplete': True}})
    return react, state


def run(engine, pcm=b'\0' * 9600, on_tool=lambda call: 'ok', check=lambda: None):
    result = TurnResult()
    audio = b''.join(engine.stream_turn(pcm, check, on_tool, result))
    return audio, result


class GeminiAdapterTests(unittest.TestCase):
    def make(self, **kw):
        react, state = gemini_server(**kw)
        transports = []

        def connect():
            transports.append(FakeTransport(react))
            return transports[-1]
        clock = Clock()
        return RealtimeEngine(GeminiLiveAdapter(model='gemini-4-live'), connect, clock=clock), transports, state, clock

    def test_setup_declares_tool_and_manual_activity(self):
        setup = GeminiLiveAdapter().setup_message('hi', [DELEGATE_TOOL])['setup']
        self.assertEqual(setup['model'], 'models/gemini-4-live')
        self.assertTrue(setup['realtimeInputConfig']['automaticActivityDetection']['disabled'])
        decl = setup['tools'][0]['functionDeclarations'][0]
        self.assertEqual(decl['name'], 'delegate_task')
        self.assertEqual(decl['parameters']['required'], ['goal'])
        self.assertEqual(setup['generationConfig']['responseModalities'], ['AUDIO'])

    def test_turn_streams_resampled_audio_and_transcripts(self):
        engine, transports, _, _ = self.make()
        audio, result = run(engine, pcm=b'\0' * 9600)   # 300 ms -> three 100 ms chunks
        sent = transports[0].sent
        kinds = [next(iter(m.get('realtimeInput', {'setup': 1}))) for m in sent]
        self.assertEqual(kinds, ['setup', 'activityStart', 'audio', 'audio', 'audio', 'activityEnd'])
        self.assertEqual(sent[2]['realtimeInput']['audio']['mimeType'], 'audio/pcm;rate=16000')
        self.assertAlmostEqual(len(audio) / 32000, 0.12, delta=0.003)   # 2 x 60 ms at 16 kHz
        self.assertEqual(result.user_text, '今天冷吗')
        self.assertEqual(result.reply_text, '有点冷。')

    def test_tool_call_round_trip(self):
        engine, transports, state, _ = self.make(tool=True)
        calls = []
        audio, result = run(engine, on_tool=lambda c: calls.append(c) or '明天零下三度')
        self.assertEqual([c.args for c in calls], [{'goal': '查天气'}])
        response = transports[0].sent[-1]['toolResponse']['functionResponses'][0]
        self.assertEqual(response, {'id': 'c1', 'name': 'delegate_task', 'response': {'result': '明天零下三度'}})
        self.assertTrue(state['tool_done'])
        self.assertGreater(len(audio), 0)

    def test_server_error_raises_and_closes_session(self):
        engine, transports, _, _ = self.make(error=True)
        with self.assertRaises(RealtimeFailure):
            run(engine)
        self.assertTrue(transports[0].closed)
        self.assertIsNone(engine.transport)

    def test_session_reused_then_closed_when_idle(self):
        engine, transports, _, clock = self.make()
        run(engine)
        clock.t += 10
        run(engine)
        self.assertEqual(len(transports), 1)
        clock.t += 61
        engine.close_if_idle()
        self.assertTrue(transports[0].closed)
        run(engine)
        self.assertEqual(len(transports), 2)

    def test_no_audio_times_out(self):
        clock = Clock()

        def react(msg, t):
            if 'setup' in msg:
                t.push({'setupComplete': {}})

        class SlowTransport(FakeTransport):
            def recv(self, timeout):
                clock.t += timeout
                return super().recv(timeout)
        engine = RealtimeEngine(GeminiLiveAdapter(), lambda: SlowTransport(react), clock=clock,
                                first_audio_timeout=1.0)
        with self.assertRaises(RealtimeFailure):
            run(engine)

    def test_cancel_mid_stream_closes_session(self):
        engine, transports, _, _ = self.make()
        result = TurnResult()
        calls = {'n': 0}

        class Stop(Exception):
            pass

        def check():
            calls['n'] += 1
            if calls['n'] > 3:
                raise Stop()
        with self.assertRaises(Stop):
            for _ in engine.stream_turn(b'\0' * 3200, check, lambda c: 'ok', result):
                pass
        self.assertTrue(transports[0].closed)

    def test_setup_rejected(self):
        def react(msg, t):
            t.push({'error': {'message': 'bad model'}})
        engine = RealtimeEngine(GeminiLiveAdapter(), lambda: FakeTransport(react))
        self.assertFalse(engine.warmup())
        with self.assertRaises(RealtimeFailure):
            run(engine)


def glm_server(tool=False):
    def react(msg, t):
        kind = msg.get('type')
        if kind == 'session.update':
            t.push({'type': 'session.updated'})
        elif kind == 'response.create' and not tool:
            t.push({'type': 'conversation.item.input_audio_transcription.completed', 'transcript': '讲个笑话'})
            t.push({'type': 'response.audio.delta', 'delta': base64.b64encode(pcm24k(90)).decode()})
            t.push({'type': 'response.audio_transcript.delta', 'delta': '好呀。'})
            t.push({'type': 'response.done', 'response': {'output': [{'type': 'message'}]}})
        elif kind == 'response.create' and tool:
            t.push({'type': 'response.function_call_arguments.done', 'call_id': 'f1',
                    'name': 'delegate_task', 'arguments': '{"goal": "关灯"}'})
            t.push({'type': 'response.done', 'response': {'output': [{'type': 'function_call'}]}})
        elif kind == 'conversation.item.create':
            t.push({'type': 'response.audio.delta', 'delta': base64.b64encode(pcm24k(30)).decode()})
            t.push({'type': 'response.done', 'response': {'output': [{'type': 'message'}]}})
    return react


class OpenAIRealtimeAdapterTests(unittest.TestCase):
    def test_glm_session_fields_tools_and_overrides(self):
        adapter = OpenAIRealtimeAdapter('glm', session_overrides={'model': 'glm-realtime-flash'})
        session = adapter.session_message('说中文', [DELEGATE_TOOL])['session']
        self.assertEqual(session['turn_detection'], {'type': 'client_vad'})
        self.assertEqual(session['model'], 'glm-realtime-flash')
        self.assertEqual(session['tools'][0]['type'], 'function')
        self.assertEqual(session['instructions'], '说中文')

    def test_turn_commits_and_streams(self):
        transports = []
        engine = RealtimeEngine(OpenAIRealtimeAdapter('glm'),
                                lambda: transports.append(FakeTransport(glm_server())) or transports[-1])
        audio, result = run(engine, pcm=b'\0' * 6400)
        kinds = [m['type'] for m in transports[0].sent]
        self.assertEqual(kinds, ['session.update', 'input_audio_buffer.clear', 'input_audio_buffer.append',
                                 'input_audio_buffer.append', 'input_audio_buffer.commit', 'response.create'])
        self.assertAlmostEqual(len(audio) / 32000, 0.09, delta=0.003)
        self.assertEqual((result.user_text, result.reply_text), ('讲个笑话', '好呀。'))

    def test_tool_only_response_does_not_end_turn(self):
        transports = []
        engine = RealtimeEngine(OpenAIRealtimeAdapter('glm'),
                                lambda: transports.append(FakeTransport(glm_server(tool=True))) or transports[-1])
        audio, result = run(engine, on_tool=lambda c: '灯已关')
        item = [m for m in transports[0].sent if m['type'] == 'conversation.item.create'][0]['item']
        self.assertEqual(item, {'type': 'function_call_output', 'call_id': 'f1', 'output': '灯已关'})
        self.assertEqual(result.tool_calls[0].args, {'goal': '关灯'})
        self.assertGreater(len(audio), 0)

    def test_malformed_tool_arguments_are_kept_raw(self):
        [call] = OpenAIRealtimeAdapter().parse(json.dumps(
            {'type': 'response.function_call_arguments.done', 'call_id': 'x', 'name': 'n', 'arguments': '{bad'}))
        self.assertEqual(call.args, {'raw': '{bad'})

    def test_unknown_dialect(self):
        with self.assertRaises(ValueError):
            OpenAIRealtimeAdapter('nope')


class EngineFromEnvTests(unittest.TestCase):
    def test_unconfigured_returns_none(self):
        self.assertIsNone(engine_from_env({}))
        self.assertIsNone(engine_from_env({'REALTIME_PROVIDER': 'glm'}))

    def test_providers(self):
        gemini = engine_from_env({'REALTIME_PROVIDER': 'gemini', 'REALTIME_API_KEY': 'k'})
        self.assertEqual(gemini.name, 'gemini_live')
        glm = engine_from_env({'REALTIME_PROVIDER': 'glm', 'REALTIME_API_KEY': 'k',
                               'REALTIME_MODEL': 'glm-realtime-flash'})
        self.assertEqual(glm.adapter.session_overrides['model'], 'glm-realtime-flash')
        with self.assertRaises(ValueError):
            engine_from_env({'REALTIME_PROVIDER': 'x', 'REALTIME_API_KEY': 'k'})


if __name__ == '__main__':
    unittest.main()
