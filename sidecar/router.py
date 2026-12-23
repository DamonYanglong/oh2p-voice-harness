"""Fast intent router separating native XiaoAi commands from Home AI assistant turns."""
from dataclasses import dataclass
import json
import os
import re

EXIT_PHRASES = {
    '再见', '结束对话', '停止对话', '退出语音', '不用了',
    '没有了再见', '没事了再见', '谢谢再见', '好的再见', '好再见',
}

EXPLICIT_NATIVE_PREFIXES = (
    '让小爱同学', '叫小爱同学', '用小爱同学',
    '让小爱', '叫小爱', '用小爱', '小爱帮我',
)

EXPLICIT_ASSISTANT_PREFIXES = (
    '问一下管家', '问下管家', '问管家', '家庭管家',
    '问一下大模型', '问下大模型', '问大模型',
    '问一下助手', '问下助手', '问助手',
    '管家', '大模型',
)

ENROLL_VOICE_RE = re.compile(
    r'(?:记住我的声音|录(?:入|一下)?(?:我的)?声纹|注册(?:我的)?声纹|学习我的声音)'
    r'[，,。.\s]*(?:我(?:叫|是))?\s*([^\s，,。.!！?？]{1,10})'
)
DELETE_VOICE_RE = re.compile(
    r'(?:删除|删掉|忘记|清除)\s*([^\s，,。.!！?？]{1,10}?)\s*的(?:声纹|声音)'
)
LIST_VOICE_RE = re.compile(
    r'(?:你认识谁的声音|声纹列表|录了谁的声纹|有哪些声纹|已录入.*声纹)'
)

ASSISTANT_PRIORITY_RE = re.compile(
    r'(顺便|并且|然后|同时|另外|模式|场景|'
    r'帮我查|帮我记|记一下|记住|备忘|待办|清单|日程|安排|'
    r'为什么|怎么(办|做|写|用|回事|解决|设置|弄|算|理解|实现|处理|这么|那么)|'
    r'如何|区别|分析|总结|翻译|解释|介绍|推荐|规划|写一|代码)'
)

NATIVE_PATTERNS = [
    # Alarms and countdown timers
    re.compile(r'(设|定|建|加|开|取消|删除|删掉|关闭|查看).{0,14}(闹钟|倒计时)|倒计时|叫我起床|叫醒我|\d+点.{0,4}叫我|[一二两三四五六七八九十]+点.{0,4}叫我'),
    # Music, media playback, and speaker volume
    re.compile(r'^(播放|放一首|放首歌|来一首|听一首|想听|唱一首|放点|来点).{0,18}$'),
    re.compile(r'^(下一首|上一首|切歌|换一首|暂停|暂停播放|继续播放|停止播放|别放了|关掉音乐|关闭音乐|静音|取消静音)$'),
    re.compile(r'(音量|声音)(调|大|小|高|低|设|开|关)|^(大点声|小点声|声音大一点|声音小一点)$'),
    # Quick time / date / basic weather queries
    re.compile(r'^(现在)?几点(了|钟了)?$|^今天(几号|星期几|周几|什么日期)$|^(今天|明天|后天)?.{0,4}天气(怎么样|如何)?$'),
    # Concise single-step smart home control (e.g. "关上窗帘", "打开客厅灯", "你把客厅的窗帘关上", "把空调调到26度")
    re.compile(r'^(?:你|请|麻烦|帮我|给我)?(打开|开启|关闭|关掉|关上|拉上|拉开|调亮|调暗).{1,12}$'),
    re.compile(r'^(?:你|请|麻烦|帮我|给我)?把.{1,10}(打开|开启|关掉|关上|关闭|拉上|拉开|调到|调成|调高|调低).{0,6}$'),
]


@dataclass(frozen=True)
class RouteDecision:
    target: str   # 'exit' | 'native' | 'assistant'
    text: str
    reason: str


class IntentRouter:
    def __init__(self, native_enabled=None, config_path=None):
        if native_enabled is None:
            native_enabled = os.environ.get('NATIVE_ROUTING', '1').strip().lower() not in ('0', 'false', 'off', 'no')
        self.native_enabled = native_enabled
        self.native_patterns = list(NATIVE_PATTERNS)
        self.assistant_patterns = [ASSISTANT_PRIORITY_RE]
        cfg = config_path or os.environ.get('ROUTER_CONFIG')
        if cfg and os.path.exists(cfg):
            self._load_config(cfg)

    def _load_config(self, path):
        with open(path, 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        for pattern in data.get('native_patterns') or []:
            self.native_patterns.append(re.compile(pattern))
        for pattern in data.get('assistant_patterns') or []:
            self.assistant_patterns.append(re.compile(pattern))

    @staticmethod
    def wants_exit(text):
        normalized = re.sub(r'[\s，,。.!！?？]+', '', text)
        return normalized in EXIT_PHRASES

    @staticmethod
    def _strip_prefix(text, prefixes):
        cleaned = text.strip()
        for prefix in prefixes:
            if cleaned.startswith(prefix):
                rest = cleaned[len(prefix):].lstrip(' ，,：:、。')
                if rest:
                    return rest
        return None

    def route(self, text):
        raw = text.strip()
        if not raw:
            return RouteDecision('exit', '', 'empty')
        if self.wants_exit(raw):
            return RouteDecision('exit', raw, 'exit_phrase')

        m_enroll = ENROLL_VOICE_RE.search(raw)
        if m_enroll:
            return RouteDecision('enroll_voice', m_enroll.group(1).strip(), 'enroll_voiceprint')
        m_del = DELETE_VOICE_RE.search(raw)
        if m_del:
            return RouteDecision('delete_voice', m_del.group(1).strip(), 'delete_voiceprint')
        if LIST_VOICE_RE.search(raw):
            return RouteDecision('list_voices', '', 'list_voiceprints')

        if not self.native_enabled:
            return RouteDecision('assistant', raw, 'native_disabled')

        explicit_native = self._strip_prefix(raw, EXPLICIT_NATIVE_PREFIXES)
        if explicit_native is not None:
            return RouteDecision('native', explicit_native, 'explicit_native')

        explicit_assistant = self._strip_prefix(raw, EXPLICIT_ASSISTANT_PREFIXES)
        if explicit_assistant is not None:
            return RouteDecision('assistant', explicit_assistant, 'explicit_assistant')

        normalized = re.sub(r'[\s，,。.!！?？]+', '', raw)
        for pattern in self.assistant_patterns:
            if pattern.search(normalized):
                return RouteDecision('assistant', raw, 'assistant_priority')

        if len(normalized) <= 24:
            for pattern in self.native_patterns:
                if pattern.search(normalized):
                    return RouteDecision('native', raw, 'native_fastpath')

        return RouteDecision('assistant', raw, 'default_assistant')
