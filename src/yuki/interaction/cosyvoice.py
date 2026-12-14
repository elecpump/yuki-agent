"""CosyVoice 3 adapter for Yuki's mono PCM stream."""

import sys
from collections.abc import Iterator
from pathlib import Path

import numpy as np

from yuki.config import TtsConfig
from yuki.interaction.audio_output import NATIVE_SAMPLE_RATES
from yuki.interaction.tts import _LocalTTSModel
from yuki.interaction.tts_controller import EmotionMapper
from yuki.logger import get_logger

logger = get_logger("yuki.interaction.cosyvoice")

_TONES = {
    "joy": "开心",
    "anger": "生气",
    "sadness": "伤心",
    "anxiety": "紧张",
    "love": "温柔",
    "tired": "疲惫",
}


def _instruction(vector: list[float] | None) -> str:
    mapper = EmotionMapper()
    tone = next((tone for key, tone in _TONES.items() if mapper.map(key) == vector), "自然")
    return f"You are a helpful assistant. 请用{tone}的语气说话。<|endofprompt|>"


def _load_wav(path: str, target_sr: int):
    # torchaudio 2.9+ delegates WAV decoding to TorchCodec and external FFmpeg DLLs.
    import soundfile
    import torch
    import torchaudio

    samples, rate = soundfile.read(path, dtype="float32", always_2d=True)
    mono = torch.from_numpy(samples.T).mean(dim=0, keepdim=True)
    return torchaudio.functional.resample(mono, rate, target_sr)


def _unmasked_decode(module, args, kwargs):
    # SDK sends only a one-token mask on cached steps. Transformers 5 pads it
    # with zeros, hiding the prompt. Single-utterance synthesis has no padding.
    if kwargs.get("past_key_values") is not None:
        kwargs["attention_mask"] = None
    return args, kwargs


def _prepare_voice(model, reference: str) -> None:
    model.model.llm.llm.model.register_forward_pre_hook(_unmasked_decode, with_kwargs=True)
    # Cache the expensive ONNX reference features once. The SDK also caches the
    # prompt, so each tone needs its own text tokens with shared audio tensors.
    base = _instruction(None)
    model.add_zero_shot_spk(base, reference, base)
    frontend = model.frontend
    for emotion in _TONES:
        prompt = _instruction(EmotionMapper().map(emotion))
        tokens, length = frontend._extract_text_token(prompt)
        frontend.spk2info[prompt] = dict(
            frontend.spk2info[base], prompt_text=tokens, prompt_text_len=length
        )


def _trim_padding(chunks: Iterator[bytes], continuation: bool) -> Iterator[bytes]:
    """Remove excess quiet margins, never shorten a pause inside an utterance."""
    frame = NATIVE_SAMPLE_RATES["cosyvoice3"] // 100  # 10 ms
    keep_tail = (10 if continuation else 19) * frame * 2
    pending = b""
    first = True
    for pcm in chunks:
        samples = np.frombuffer(pcm, dtype=np.int16)
        count = len(samples) // frame
        if not count:
            yield pending + pcm
            pending = b""
            continue
        frames = samples[:count * frame].reshape(count, frame).astype(np.float32)
        # Roughly -40 dBFS. The vocoder sometimes starts with a 10-20 ms
        # transient followed by several hundred milliseconds of quiet.
        voiced = np.mean(frames * frames, axis=1) > 330**2
        active = np.flatnonzero(voiced)
        if not active.size:
            yield pending + pcm
            pending = b""
            continue
        start = 0
        if first:
            onset = int(active[0])
            if onset < 5 and voiced[:5].sum() <= 2 and active[-1] >= 5:
                onset = int(active[active >= 5][0])
            start = max(0, onset - 8) * frame * 2
        first = False
        end = (int(active[-1]) + 1) * frame * 2 + keep_tail
        yield pending + pcm[start:end]
        # Only withhold excess silence. If another chunk arrives, this was
        # an internal pause and its samples must be restored verbatim.
        pending = pcm[end:]


def _accelerate(model) -> None:
    if model.device.type != "cuda":
        return
    import torch

    if model.fp16:
        # Autocast otherwise converts the same linear weights on every decode step.
        for network in (model.llm.llm.model.model.layers, model.flow.decoder.estimator):
            for layer in network.modules():
                if isinstance(layer, torch.nn.Linear):
                    layer.half()
    try:
        from yuki.interaction.cosyvoice_graph import install_decode_graph

        install_decode_graph(model.llm, model.fp16)
    except Exception:
        logger.warning("CosyVoice CUDA graph unavailable, using SDK decoding", exc_info=True)


class CosyVoice3Model(_LocalTTSModel):
    def __init__(self, config: TtsConfig, *, warmup_inference: bool = False, **kwargs) -> None:
        super().__init__(config, **kwargs)
        self._warmup_inference = warmup_inference

    @property
    def estimated_vram_mb(self) -> int:
        return 4096 if self._config.cosyvoice_fp16 else 6144

    def _validate_config(self) -> None:
        root = Path(self._config.cosyvoice_model_dir)
        required = (
            "cosyvoice3.yaml",
            "llm.pt",
            "flow.pt",
            "hift.pt",
            "campplus.onnx",
            "speech_tokenizer_v3.onnx",
            "CosyVoice-BlankEN/config.json",
        )
        for path in [Path(self._config.reference_audio_path), *(root / f for f in required)]:
            if not path.is_file():
                raise ValueError(f"Missing CosyVoice 3 file: {path}")

    def _create_model(self):
        factory = self._model_factory
        if factory is None:
            sdk = Path("checkpoints/CosyVoice").resolve()
            for path in (sdk, sdk / "third_party/Matcha-TTS"):
                if path.is_dir() and str(path) not in sys.path:
                    sys.path.append(str(path))
            from cosyvoice.cli import frontend
            from cosyvoice.cli.cosyvoice import CosyVoice3

            frontend.load_wav = _load_wav
            factory = CosyVoice3
        model = factory(
            model_dir=self._config.cosyvoice_model_dir, fp16=self._config.cosyvoice_fp16
        )
        if model.sample_rate != NATIVE_SAMPLE_RATES["cosyvoice3"]:
            raise ValueError(f"Unexpected CosyVoice sample rate: {model.sample_rate}")
        _prepare_voice(model, self._config.reference_audio_path)
        if self._model_factory is None and self._config.cosyvoice_cuda_graph:
            _accelerate(model.model)
        if self._warmup_inference:
            # Drain the generator so the SDK releases all per-utterance state.
            for _ in self._stream(
                model, "你好，今天过得怎么样？", _instruction(None),
                self._config.reference_audio_path, False,
            ):
                pass
        return model

    def synthesize_stream(
        self,
        text: str,
        emotion_vector: list[float] | None = None,
        ref_audio: str | None = None,
        lang: str | None = None,
        *,
        presegmented: bool = False,
    ) -> Iterator[bytes]:
        model = self._load()
        return self._stream(
            model,
            text,
            _instruction(emotion_vector),
            ref_audio or self._config.reference_audio_path,
            presegmented,
        )

    def _stream(
        self, model, text: str, instruction: str, reference: str, presegmented: bool
    ) -> Iterator[bytes]:
        continuation = False
        if presegmented:
            # Keep SDK normalization but pass exactly one VoiceStream part to inference.
            # Wetext treats a trailing comma as a sentence end even mid-reply.
            continuation = text.rstrip().endswith(("，", ",", "、"))
            text = model.frontend.text_normalize(text, split=False)
            if continuation and text.endswith("。"):
                text = text[:-1] + "，"
            if not any(char.isalnum() for char in text):
                return
        # SDK doubles this value while streaming and leaves it high on the next turn.
        model.model.token_hop_len = 25
        speaker = instruction if reference == self._config.reference_audio_path else ""
        chunks = model.inference_instruct2(
            text, instruction, reference, zero_shot_spk_id=speaker,
            stream=True, text_frontend=not presegmented,
        )
        pcm = self._pcm_chunks(chunks)
        yield from _trim_padding(pcm, continuation) if presegmented else pcm

    def _pcm_chunks(self, chunks) -> Iterator[bytes]:
        for chunk in chunks:
            samples = np.asarray(chunk["tts_speech"], dtype=np.float32)
            if samples.size:
                yield self._tensor_to_pcm(samples * 32768)
