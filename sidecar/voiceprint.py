"""Local speaker verification (voiceprint) powered by sherpa-onnx 3D-Speaker CAM++."""
from array import array
from dataclasses import dataclass
import json
import math
import os
import threading

try:
    import numpy as np
except ImportError:  # pragma: no cover - fallback for lightweight unit-test envs
    np = None

SAMPLE_RATE = 16000
DEFAULT_MODEL_PATH = os.path.expanduser(
    '~/voice-harness/models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx'
)
DEFAULT_STORE_PATH = os.path.expanduser('~/voice-harness/voiceprints/profiles.json')


@dataclass(frozen=True)
class SpeakerMatch:
    name: str
    score: float
    matched: bool
    has_profiles: bool


def _l2_normalize(vec):
    vals = [float(x) for x in vec]
    norm = math.sqrt(sum(x * x for x in vals))
    if norm <= 1e-8:
        return vals
    return [x / norm for x in vals]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _pcm_to_voiced_floats(pcm, rms_threshold=0.012, frame_size=320):
    if np is not None:
        samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
        if len(samples) < frame_size:
            return samples, len(samples), samples
        n_frames = len(samples) // frame_size
        frames = samples[:n_frames * frame_size].reshape(n_frames, frame_size)
        rms = np.sqrt(np.mean(frames * frames, axis=1))
        voiced = frames[rms >= rms_threshold]
        if len(voiced) == 0:
            return samples, len(samples), samples
        out = voiced.reshape(-1)
        return out, len(out), samples

    arr = array('h')
    arr.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    samples = [v / 32768.0 for v in arr]
    if len(samples) < frame_size:
        return samples, len(samples), samples
    voiced = []
    for i in range(0, len(samples) - frame_size + 1, frame_size):
        chunk = samples[i:i + frame_size]
        rms = math.sqrt(sum(v * v for v in chunk) / frame_size)
        if rms >= rms_threshold:
            voiced.extend(chunk)
    if not voiced:
        return samples, len(samples), samples
    return voiced, len(voiced), samples


class VoiceprintManager:
    """Manages local family voiceprints: enroll, identify, list, remove."""

    def __init__(
        self,
        model_path=None,
        store_path=None,
        threshold=None,
        min_seconds=0.8,
        max_samples=10,
        embed_fn=None,
    ):
        self.model_path = model_path or os.environ.get('VOICEPRINT_MODEL', DEFAULT_MODEL_PATH)
        self.store_path = store_path or os.environ.get('VOICEPRINT_STORE', DEFAULT_STORE_PATH)
        self.threshold = float(
            threshold if threshold is not None else os.environ.get('VOICEPRINT_THRESHOLD', '0.48')
        )
        self.min_seconds = min_seconds
        self.max_samples = max_samples
        self._embed_fn = embed_fn
        self._extractor = None
        self._lock = threading.RLock()
        self.enabled = False
        self.profiles = {}  # name -> list[list[float]]
        self._init_extractor()
        self._load()

    def _init_extractor(self):
        if self._embed_fn is not None:
            self.enabled = True
            return
        if os.environ.get('VOICEPRINT_ENABLED', '1').strip().lower() in ('0', 'false', 'off', 'no'):
            return
        if not os.path.exists(self.model_path):
            return
        try:
            import sherpa_onnx
            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=self.model_path,
                num_threads=2,
                provider='cpu',
            )
            self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
            self.enabled = True
        except Exception:
            self._extractor = None
            self.enabled = False

    def _load(self):
        if not self.store_path or not os.path.exists(self.store_path):
            return
        try:
            with open(self.store_path, 'r', encoding='utf-8') as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self.profiles = {
                    str(name): [list(vec) for vec in vecs if vec]
                    for name, vecs in data.items()
                    if isinstance(vecs, list) and vecs
                }
        except Exception:
            self.profiles = {}

    def _save(self):
        if not self.store_path:
            return
        parent = os.path.dirname(self.store_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.store_path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(self.profiles, fh, ensure_ascii=False)
        os.replace(tmp, self.store_path)

    def extract(self, pcm):
        if not self.enabled:
            return None
        voiced, voiced_len, full_samples = _pcm_to_voiced_floats(pcm)
        min_samples = int(SAMPLE_RATE * self.min_seconds)
        if voiced_len < min_samples:
            if len(full_samples) < min_samples:
                return None
            voiced = full_samples
        if self._embed_fn is not None:
            vec = self._embed_fn(voiced)
        else:
            with self._lock:
                stream = self._extractor.create_stream()
                stream.accept_waveform(sample_rate=SAMPLE_RATE, waveform=voiced)
                stream.input_finished()
                vec = self._extractor.compute(stream)
        return _l2_normalize(vec)

    def enroll(self, name, pcm):
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 16:
            return False, 0, '名字不太合适，请再说一遍。'
        if not self.enabled:
            return False, 0, '声纹识别模块当前未启用。'
        vec = self.extract(pcm)
        if vec is None:
            return False, 0, '这句话太短了，请多说几个字，比如“记住我的声音，我是某某，以后请多关照”。'
        with self._lock:
            samples = self.profiles.setdefault(cleaned, [])
            samples.append([round(float(x), 6) for x in vec])
            if len(samples) > self.max_samples:
                self.profiles[cleaned] = samples[-self.max_samples:]
            count = len(self.profiles[cleaned])
            self._save()
        if count < 3:
            return True, count, f'好的，已经记住{cleaned}的声音了，目前有{count}条样本，再多录一两句会更准确。'
        return True, count, f'好的，已经更新了{cleaned}的声纹，目前共有{count}条样本，识别会很稳。'

    def remove(self, name):
        cleaned = name.strip()
        with self._lock:
            if cleaned not in self.profiles:
                return False
            del self.profiles[cleaned]
            self._save()
            return True

    def list_speakers(self):
        with self._lock:
            return [(name, len(vecs)) for name, vecs in self.profiles.items()]

    def identify(self, pcm):
        with self._lock:
            snapshot = {name: list(vecs) for name, vecs in self.profiles.items()}
        if not self.enabled or not snapshot:
            return SpeakerMatch('', 0.0, False, bool(snapshot))
        vec = self.extract(pcm)
        if vec is None:
            return SpeakerMatch('', 0.0, False, True)
        best_name, best_score = '', -1.0
        for name, vecs in snapshot.items():
            dim = len(vecs[0])
            mean_vec = [sum(v[i] for v in vecs) / len(vecs) for i in range(dim)]
            centroid = _l2_normalize(mean_vec)
            centroid_score = _dot(vec, centroid)
            max_sample_score = max(_dot(vec, v) for v in vecs)
            score = 0.7 * centroid_score + 0.3 * max_sample_score
            if score > best_score:
                best_name, best_score = name, score
        return SpeakerMatch(best_name, best_score, best_score >= self.threshold, True)
