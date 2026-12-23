"""Pluggable assistant backends: Home Assistant Assist, OpenAI+HA tools, and OpenCode."""
import json
import os
import time
import urllib.error
import urllib.request

DEFAULT_SYSTEM_PROMPT = (
    '你是运行在家庭音箱里的智能家庭管家。请用自然口语简短回答，通常一到三句；'
    '不要使用 Markdown、表情或主动复述历史。需要控制家电或查日程/待办时直接调用工具。'
)


def _http_json(url, method='GET', body=None, headers=None, timeout=20):
    hdrs = {'Content-Type': 'application/json'}
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode('utf-8') if body is not None else None
    req = urllib.request.Request(url, method=method, data=data, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw.decode('utf-8')) if raw else {}


class AssistantBackend:
    name = 'base'

    def ask(self, job, text, check_fn, speaker=None):
        raise NotImplementedError


class HomeAssistantBackend(AssistantBackend):
    """Calls Home Assistant's native /api/conversation/process Assist pipeline."""

    name = 'ha_assist'

    def __init__(self, url=None, token=None, agent_id=None, language='zh-cn', http_fn=None):
        self.url = (url or os.environ.get('HA_URL', 'http://127.0.0.1:8123')).rstrip('/')
        self.token = token if token is not None else os.environ.get('HA_TOKEN', '')
        self.agent_id = agent_id if agent_id is not None else os.environ.get('HA_AGENT_ID', '')
        self.language = os.environ.get('HA_LANGUAGE', language)
        self.http_fn = http_fn or _http_json
        self.conversation_id = None

    def ask(self, job, text, check_fn, speaker=None):
        if not self.token:
            raise RuntimeError('HA_TOKEN is not configured')
        check_fn(job)
        payload = {'text': text, 'language': self.language}
        if self.conversation_id:
            payload['conversation_id'] = self.conversation_id
        if self.agent_id:
            payload['agent_id'] = self.agent_id
        headers = {'Authorization': f'Bearer {self.token}'}
        result = self.http_fn(
            f'{self.url}/api/conversation/process',
            method='POST',
            body=payload,
            headers=headers,
            timeout=60,
        )
        check_fn(job)
        if result.get('conversation_id'):
            self.conversation_id = result['conversation_id']
        speech = (
            (result.get('response') or {})
            .get('speech', {})
            .get('plain', {})
            .get('speech', '')
        )
        return speech.strip() or '好的，已经处理好了。'


class OpenAICompatibleBackend(AssistantBackend):
    """Calls any OpenAI-compatible LLM API, optionally exposing Home Assistant tools."""

    name = 'openai'

    def __init__(self, base_url=None, api_key=None, model=None, ha_url=None, ha_token=None, http_fn=None):
        self.base_url = (base_url or os.environ.get('LLM_BASE_URL', 'https://api.openai.com/v1')).rstrip('/')
        self.api_key = api_key if api_key is not None else os.environ.get('LLM_API_KEY', '')
        self.model = model or os.environ.get('LLM_MODEL', 'gpt-4o-mini')
        self.ha_url = (ha_url or os.environ.get('HA_URL', 'http://127.0.0.1:8123')).rstrip('/')
        self.ha_token = ha_token if ha_token is not None else os.environ.get('HA_TOKEN', '')
        self.http_fn = http_fn or _http_json
        self.history = [{'role': 'system', 'content': os.environ.get('SYSTEM_PROMPT', DEFAULT_SYSTEM_PROMPT)}]

    def _ha_headers(self):
        return {'Authorization': f'Bearer {self.ha_token}'}

    def _ha_tools(self):
        if not self.ha_token:
            return None
        return [
            {
                'type': 'function',
                'function': {
                    'name': 'ha_list_states',
                    'description': '查询 Home Assistant 中设备或传感器当前状态，可按关键词过滤。',
                    'parameters': {
                        'type': 'object',
                        'properties': {'keyword': {'type': 'string'}},
                    },
                },
            },
            {
                'type': 'function',
                'function': {
                    'name': 'ha_call_service',
                    'description': '调用 Home Assistant 服务控制设备或添加待办（如 light/turn_on, climate/set_temperature, todo/add_item）。',
                    'parameters': {
                        'type': 'object',
                        'properties': {
                            'domain': {'type': 'string'},
                            'service': {'type': 'string'},
                            'service_data': {'type': 'object'},
                        },
                        'required': ['domain', 'service'],
                    },
                },
            },
        ]

    def _exec_tool(self, name, args):
        if name == 'ha_list_states':
            states = self.http_fn(f'{self.ha_url}/api/states', headers=self._ha_headers(), timeout=15)
            kw = (args.get('keyword') or '').lower()
            matched = []
            for st in states if isinstance(states, list) else []:
                eid = st.get('entity_id', '')
                fname = (st.get('attributes') or {}).get('friendly_name', '')
                if not kw or kw in eid.lower() or kw in str(fname).lower():
                    matched.append({'entity_id': eid, 'name': fname, 'state': st.get('state')})
                if len(matched) >= 30:
                    break
            return json.dumps(matched, ensure_ascii=False)
        if name == 'ha_call_service':
            domain = args['domain']
            service = args['service']
            if domain in ('lock', 'alarm_control_panel'):
                return json.dumps({'error': '高危安全设备禁止直接语音操控'}, ensure_ascii=False)
            data = args.get('service_data') or {}
            res = self.http_fn(
                f'{self.ha_url}/api/services/{domain}/{service}',
                method='POST',
                body=data,
                headers=self._ha_headers(),
                timeout=15,
            )
            return json.dumps({'ok': True, 'updated': len(res) if isinstance(res, list) else 1}, ensure_ascii=False)
        return json.dumps({'error': f'unknown tool: {name}'})

    def ask(self, job, text, check_fn, speaker=None):
        if not self.api_key:
            raise RuntimeError('LLM_API_KEY is not configured')
        check_fn(job)
        messages = list(self.history) + [{'role': 'user', 'content': text}]
        tools = self._ha_tools()
        headers = {'Authorization': f'Bearer {self.api_key}'}
        for _ in range(4):
            body = {'model': self.model, 'messages': messages, 'temperature': 0.5, 'max_tokens': 400}
            if tools:
                body['tools'] = tools
            resp = self.http_fn(f'{self.base_url}/chat/completions', method='POST', body=body, headers=headers, timeout=60)
            check_fn(job)
            msg = resp['choices'][0]['message']
            tool_calls = msg.get('tool_calls') or []
            if not tool_calls:
                reply = (msg.get('content') or '').strip()
                self.history.append({'role': 'user', 'content': text})
                self.history.append({'role': 'assistant', 'content': reply})
                if len(self.history) > 21:
                    self.history = [self.history[0]] + self.history[-16:]
                return reply
            messages.append(msg)
            for tc in tool_calls:
                fn = tc.get('function') or {}
                raw_args = fn.get('arguments') or '{}'
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                try:
                    out = self._exec_tool(fn.get('name', ''), args)
                except Exception as exc:
                    out = json.dumps({'error': str(exc)}, ensure_ascii=False)
                messages.append({'role': 'tool', 'tool_call_id': tc.get('id', ''), 'content': out})
        raise TimeoutError('tool loop exceeded max rounds')


class OpenCodeBackend(AssistantBackend):
    """Existing OpenCode HTTP session harness backend with interruptible polling."""

    name = 'opencode'

    def __init__(self, base_url=None, session_file=None, http_fn=None):
        self.base_url = (base_url or os.environ.get('OC_BASE', 'http://127.0.0.1:4096')).rstrip('/')
        self.session_file = session_file or os.path.expanduser('~/.voice_session_id')
        self.http_fn = http_fn or _http_json
        self.sid = None

    def _oc(self, method, path, body=None, timeout=15):
        return self.http_fn(
            self.base_url + path,
            method=method,
            body=(body or {}) if method == 'POST' else None,
            timeout=timeout,
        )

    def init_session(self):
        if os.path.exists(self.session_file):
            with open(self.session_file, encoding='utf-8') as f:
                sid = f.read().strip()
            if sid:
                try:
                    self._oc('GET', f'/api/session/{sid}', timeout=8)
                    return sid
                except Exception:
                    pass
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
            return None

        sid = find_id(result)
        if not sid:
            raise RuntimeError('session API did not return a session ID')
        tmp = self.session_file + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(sid)
        os.replace(tmp, self.session_file)
        return sid

    def ask(self, job, text, check_fn, speaker=None):
        if not self.sid:
            self.sid = self.init_session()
        check_fn(job)
        before = self._oc('GET', f'/api/session/{self.sid}/message')
        seen = {m.get('id') for m in before.get('data') or []}
        check_fn(job)
        prompt = (
            '[语音交互要求：这是用户通过音箱说的话。请用自然口语简短回答，通常一到三句；'
            '不要使用 Markdown、表情或主动复述历史。需要详细解释时再展开。]\n用户说：' + text
        )
        start = time.monotonic()
        self._oc('POST', f'/api/session/{self.sid}/prompt', {'prompt': {'text': prompt}}, timeout=30)
        deadline = start + 90
        while time.monotonic() < deadline:
            check_fn(job)
            listing = self._oc('GET', f'/api/session/{self.sid}/message')
            for message in listing.get('data') or []:
                if message.get('type') != 'assistant' or message.get('id') in seen or not message.get('id'):
                    continue
                detail = self._oc('GET', f"/api/session/{self.sid}/message/{message['id']}").get('data') or {}
                if not (detail.get('time') or {}).get('completed'):
                    continue
                reply = ' '.join(
                    c['text'] for c in detail.get('content') or []
                    if c.get('type') == 'text' and c.get('text')
                )
                if reply:
                    check_fn(job)
                    return reply
            time.sleep(0.3)
        raise TimeoutError('harness response exceeded 90 seconds')


class OpenClawBackend(AssistantBackend):
    """Calls OpenClaw Gateway's OpenAI-compatible /v1/chat/completions with persistent session."""

    name = 'openclaw'

    def __init__(self, url=None, token=None, model=None, user=None, http_fn=None):
        self.url = (url or os.environ.get('OPENCLAW_URL', 'http://127.0.0.1:18789')).rstrip('/')
        self.token = token if token is not None else os.environ.get('OPENCLAW_TOKEN', '')
        self.model = model or os.environ.get('OPENCLAW_MODEL', 'openclaw:main')
        self.user = user or os.environ.get('OPENCLAW_USER', 'oh2p-speaker')
        self.http_fn = http_fn or _http_json

    def ask(self, job, text, check_fn, speaker=None):
        check_fn(job)
        headers = {}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        speaker_tag = ''
        if speaker is not None and getattr(speaker, 'has_profiles', False):
            if speaker.matched:
                speaker_tag = f'[当前说话人：{speaker.name}（声纹置信度 {speaker.score:.2f}）]\n'
            else:
                speaker_tag = '[当前说话人：未匹配到已录入家庭成员，可能是访客或环境较吵]\n'
        body = {
            'model': self.model,
            'user': self.user,
            'messages': [
                {
                    'role': 'user',
                    'content': (
                        '[语音播报模式：请用自然中文口语简短回复，一到三句，不要使用 Markdown 或表情。]\n'
                        + speaker_tag
                        + text
                    ),
                }
            ],
        }
        resp = self.http_fn(
            f'{self.url}/v1/chat/completions',
            method='POST',
            body=body,
            headers=headers,
            timeout=90,
        )
        check_fn(job)
        msg = (resp.get('choices') or [{}])[0].get('message') or {}
        reply = (msg.get('content') or '').strip()
        return reply or '好的，已经处理好了。'


def create_backend(backend_type=None):
    kind = (backend_type or os.environ.get('BACKEND_TYPE', 'auto')).strip().lower()
    if kind == 'openclaw':
        return OpenClawBackend()
    if kind == 'ha_assist':
        return HomeAssistantBackend()
    if kind == 'openai':
        return OpenAICompatibleBackend()
    if kind == 'opencode':
        return OpenCodeBackend()
    # auto: prefer OpenClaw -> OpenAI+HA -> HA Assist -> OpenCode
    if os.environ.get('OPENCLAW_TOKEN') or os.environ.get('OPENCLAW_URL'):
        return OpenClawBackend()
    if os.environ.get('LLM_API_KEY'):
        return OpenAICompatibleBackend()
    if os.environ.get('HA_TOKEN'):
        return HomeAssistantBackend()
    return OpenCodeBackend()
