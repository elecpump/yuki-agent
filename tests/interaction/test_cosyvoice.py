from unittest.mock import MagicMock

import numpy as np
import pytest

from yuki.config import TtsConfig
from yuki.interaction.cosyvoice import CosyVoice3Model
from yuki.interaction.tts import TtsUnavailableError
from yuki.interaction.tts_controller import EmotionMapper


def test_default_backend_missing_files(tmp_path):
    config = TtsConfig(enabled=True, cosyvoice_model_dir=str(tmp_path))
    assert config.backend == "cosyvoice3"
    model = CosyVoice3Model(config)
    with pytest.raises(TtsUnavailableError, match="Missing CosyVoice"):
        model.load()
    assert model.health()["degraded"]


def test_stream_converts_rate_and_keeps_reference_and_tone(tmp_path):
    pytest.importorskip("soxr")
    for name in (
        "cosyvoice3.yaml",
        "flow.pt",
        "llm.pt",
        "hift.pt",
        "campplus.onnx",
        "speech_tokenizer_v3.onnx",
        "CosyVoice-BlankEN/config.json",
        "voice.wav",
    ):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.touch()
    config = TtsConfig(
        enabled=True,
        cosyvoice_model_dir=str(tmp_path),
        reference_audio_path=str(tmp_path / "voice.wav"),
    )

    class SDK:
        sample_rate = 24000

        def __init__(self):
            self.model = MagicMock()
            self.frontend = MagicMock()
            self.frontend._extract_text_token.return_value = (1, 2)
            self.frontend.spk2info = {}

        def add_zero_shot_spk(self, prompt, reference, key):
            self.frontend.spk2info[key] = {}

        def inference_instruct2(self, text, instruction, reference, stream, zero_shot_spk_id):
            assert zero_shot_spk_id == instruction
            assert stream and text == "你好"
            assert "温柔" in instruction and instruction.endswith("<|endofprompt|>")
            assert reference == config.reference_audio_path
            for _ in range(2):
                yield {"tts_speech": np.full((1, 12000), 0.5, dtype=np.float32)}

    model = CosyVoice3Model(config, model_factory=lambda **kwargs: SDK())
    chunks = list(model.synthesize_stream("你好", EmotionMapper().map("love")))
    assert len(chunks) >= 2
    pcm = np.frombuffer(b"".join(chunks), dtype=np.int16)
    assert len(pcm) == 22050
    assert abs(int(pcm[12000]) - 16384) <= 1
    model.unload()
    assert not model.health()["loaded"]


def test_cached_decode_retains_prompt_context():
    from yuki.interaction.cosyvoice import _unmasked_decode

    kwargs = {"past_key_values": object(), "attention_mask": [1]}
    _, updated = _unmasked_decode(None, (), kwargs)
    assert updated["attention_mask"] is None
