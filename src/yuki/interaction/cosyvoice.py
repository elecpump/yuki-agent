"""CosyVoice 3 adapter for Yuki's mono PCM stream."""

import sys
from collections.abc import Iterator
from pathlib import Path

import numpy as np

from yuki.interaction.audio_output import TTS_SAMPLE_RATE
from yuki.interaction.tts import _LocalTTSModel
from yuki.interaction.tts_controller import EmotionMapper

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


class CosyVoice3Model(_LocalTTSModel):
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
        _prepare_voice(model, self._config.reference_audio_path)
        return model

    def synthesize_stream(
        self,
        text: str,
        emotion_vector: list[float] | None = None,
        ref_audio: str | None = None,
        lang: str | None = None,
    ) -> Iterator[bytes]:
        model = self._load()
        return self._stream(
            model,
            text,
            _instruction(emotion_vector),
            ref_audio or self._config.reference_audio_path,
        )

    def _stream(self, model, text: str, instruction: str, reference: str) -> Iterator[bytes]:
        import soxr

        resampler = soxr.ResampleStream(model.sample_rate, TTS_SAMPLE_RATE, 1, dtype="float32")
        # SDK doubles this value while streaming and leaves it high on the next turn.
        model.model.token_hop_len = 25
        speaker = instruction if reference == self._config.reference_audio_path else ""
        chunks = model.inference_instruct2(
            text, instruction, reference, zero_shot_spk_id=speaker, stream=True
        )
        for chunk in chunks:
            samples = np.asarray(chunk["tts_speech"], dtype=np.float32).reshape(-1)
            audio = resampler.resample_chunk(samples)
            if audio.size:
                yield self._tensor_to_pcm(audio * 32768)
        tail = resampler.resample_chunk(np.empty(0, dtype=np.float32), last=True)
        if tail.size:
            yield self._tensor_to_pcm(tail * 32768)
