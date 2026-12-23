import io
import json
import unittest
from fastlane import (DELEGATE_MARK, DelegateSniffer, SentenceChunker, StreamingChatClient,
                      needs_agent, sentences_from_deltas)


def sse(*deltas, done=True):
    lines = [b': keep-alive\n']
    for d in deltas:
        lines.append(b'data: ' + json.dumps({'choices': [{'delta': {'content': d}}]}).encode() + b'\n')
        lines.append(b'\n')
    if done:
        lines.append(b'data: [DONE]\n')
    return io.BytesIO(b''.join(lines))


class Opener:
    def __init__(self, stream):
        self.stream, self.requests = stream, []

    def __call__(self, request, timeout):
        self.requests.append(request)
        return self.stream


class StreamingChatClientTests(unittest.TestCase):
    def test_stream_yields_deltas_and_sends_history(self):
        opener = Opener(sse('你', '好。', ''))
        client = StreamingChatClient('https://x/v4/', 'k', 'm', opener=opener)
        client.commit('上一句', '上一答')
        self.assertEqual(list(client.stream('你好')), ['你', '好。'])
        body = json.loads(opener.requests[0].data)
        self.assertTrue(body['stream'])
        self.assertEqual([m['role'] for m in body['messages']], ['system', 'user', 'assistant', 'user'])
        self.assertEqual(opener.requests[0].full_url, 'https://x/v4/chat/completions')

    def test_history_is_bounded(self):
        client = StreamingChatClient('https://x', 'k', 'm', history_turns=2, opener=Opener(sse()))
        for i in range(5):
            client.commit(f'q{i}', f'a{i}')
        self.assertEqual(len(client.history), 4)
        self.assertEqual(client.history[0]['content'], 'q3')

    def test_from_env_requires_all_settings(self):
        import os
        saved = {k: os.environ.pop(k, None) for k in ('FAST_LLM_BASE_URL', 'FAST_LLM_API_KEY', 'FAST_LLM_MODEL')}
        try:
            self.assertIsNone(StreamingChatClient.from_env())
            os.environ.update(FAST_LLM_BASE_URL='https://x', FAST_LLM_API_KEY='k')
            self.assertIsNone(StreamingChatClient.from_env())
            os.environ['FAST_LLM_MODEL'] = 'm'
            self.assertIsNotNone(StreamingChatClient.from_env())
        finally:
            for k, v in saved.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


class DelegateSnifferTests(unittest.TestCase):
    def test_detects_marker_split_across_deltas(self):
        sniff = DelegateSniffer(['<<', '转', '交>>'])
        self.assertTrue(sniff.delegate)
        self.assertEqual(list(sniff.rest()), [])

    def test_normal_answer_passes_through_with_prefix(self):
        sniff = DelegateSniffer(['<', '这不是转交', '。'])
        self.assertFalse(sniff.delegate)
        self.assertEqual(''.join(sniff.rest()), '<这不是转交。')

    def test_empty_stream(self):
        sniff = DelegateSniffer([])
        self.assertFalse(sniff.delegate)
        self.assertEqual(list(sniff.rest()), [])

    def test_marker_with_leading_whitespace(self):
        self.assertTrue(DelegateSniffer(['  ', DELEGATE_MARK]).delegate)


class SentenceChunkerTests(unittest.TestCase):
    def test_first_sentence_cut_early_at_comma(self):
        out = list(sentences_from_deltas(['天空是蓝色的，', '因为瑞利散射会让短波长的光散射得更多。']))
        self.assertEqual(out, ['天空是蓝色的，', '因为瑞利散射会让短波长的光散射得更多。'])

    def test_later_short_clauses_are_merged(self):
        chunker = SentenceChunker()
        self.assertEqual(chunker.feed('好的，'), [])
        self.assertEqual(chunker.feed('你好呀，'), ['好的，你好呀，'])
        self.assertEqual(chunker.feed('是的，对'), [])
        self.assertEqual(chunker.feed('。'), ['是的，对。'])

    def test_long_text_without_punctuation_is_split(self):
        chunker = SentenceChunker(max_len=10)
        out = chunker.feed('一二三四五六七八九十十一')
        self.assertEqual(out, ['一二三四五六七八九十'])
        self.assertEqual(chunker.flush(), ['十一'])

    def test_whitespace_only_produces_nothing(self):
        self.assertEqual(list(sentences_from_deltas(['  ', '\n', ' '])), [])

    def test_on_text_sees_every_delta(self):
        seen = []
        list(sentences_from_deltas(['a', 'b。'], on_text=seen.append))
        self.assertEqual(seen, ['a', 'b。'])


class NeedsAgentTests(unittest.TestCase):
    def test_tool_requests_go_to_agent(self):
        self.assertTrue(needs_agent('帮我查一下明天的日程'))
        self.assertTrue(needs_agent('把客厅窗帘打开然后开空调'))
        self.assertTrue(needs_agent('讲个笑话', reason='explicit_assistant'))

    def test_chat_stays_on_fast_lane(self):
        self.assertFalse(needs_agent('为什么天空是蓝色的'))
        self.assertFalse(needs_agent('讲个笑话'))


if __name__ == '__main__':
    unittest.main()
