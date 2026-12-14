from unittest.mock import MagicMock

import numpy as np
import pytest

from yuki.config import TtsConfig
from yuki.interaction.cosyvoice import CosyVoice3Model, _trim_padding
from yuki.interaction.tts import TtsUnavailableError
from yuki.interaction.tts_controller import EmotionMapper


def test_default_backend_missing_files(tmp_path):
    config = TtsConfig(enabled=True, cosyvoice_model_dir=str(tmp_path))
    assert config.backend == "cosyvoice3"
    model = CosyVoice3Model(config)
    with pytest.raises(TtsUnavailableError, match="Missing CosyVoice"):
        model.load()
    assert model.health()["degraded"]


@pytest.mark.parametrize("presegmented", [True, False])
def test_stream_preserves_native_pcm_reference_and_tone(tmp_path, presegmented):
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

        def inference_instruct2(
            self, text, instruction, reference, stream, zero_shot_spk_id, text_frontend
        ):
            assert text_frontend is not presegmented
            assert zero_shot_spk_id == instruction
            assert stream and text == ("十二点" if presegmented else "12点")
            assert "温柔" in instruction and instruction.endswith("<|endofprompt|>")
            assert reference == config.reference_audio_path
            for _ in range(2):
                yield {"tts_speech": np.full((1, 12000), 0.5, dtype=np.float32)}

    sdk = SDK()
    sdk.frontend.text_normalize.return_value = "十二点"
    model = CosyVoice3Model(config, model_factory=lambda **kwargs: sdk)
    chunks = list(model.synthesize_stream(
        "12点", EmotionMapper().map("love"), presegmented=presegmented
    ))
    if presegmented:
        sdk.frontend.text_normalize.assert_called_once_with("12点", split=False)
    else:
        sdk.frontend.text_normalize.assert_not_called()
    assert len(chunks) == 2
    pcm = np.frombuffer(b"".join(chunks), dtype=np.int16)
    assert len(pcm) == 24000
    assert abs(int(pcm[12000]) - 16384) <= 1
    model.unload()
    assert not model.health()["loaded"]


def test_cached_decode_retains_prompt_context():
    from yuki.interaction.cosyvoice import _unmasked_decode

    kwargs = {"past_key_values": object(), "attention_mask": [1]}
    _, updated = _unmasked_decode(None, (), kwargs)
    assert updated["attention_mask"] is None


def test_graph_step_restored_after_cancel_and_bypassed_for_long_prompts():
    from yuki.interaction.cosyvoice_graph import _install_step

    class Decoder:
        def __init__(self):
            self.llm = MagicMock()
            self.llm.forward_one_step = lambda: "sdk"

        def inference_wrapper(self, *args):
            yield self.llm.forward_one_step()

    decoder = Decoder()
    _install_step(decoder, lambda: "graph", limit=10)
    prompt = np.zeros((1, 3, 8))
    stream = decoder.inference_wrapper(prompt, 25, 1, 7, "one")
    assert next(stream) == "graph"
    stream.close()
    assert decoder.llm.forward_one_step() == "sdk"
    assert list(decoder.inference_wrapper(prompt, 25, 1, 8, "two")) == ["sdk"]


def test_presegmented_comma_survives_sdk_normalization():
    sdk = MagicMock()
    sdk.frontend.text_normalize.return_value = "提醒你。"
    model = CosyVoice3Model(TtsConfig())
    list(model._stream(sdk, "提醒你，", "tone", "reference", True))
    assert sdk.inference_instruct2.call_args.args[0] == "提醒你，"


def test_warmup_drains_audio_once_before_ready(monkeypatch):
    sdk = MagicMock(sample_rate=24000)
    model = CosyVoice3Model(
        TtsConfig(enabled=True), model_factory=lambda **kwargs: sdk, warmup_inference=True
    )
    monkeypatch.setattr(model, "_validate_config", lambda: None)
    monkeypatch.setattr("yuki.interaction.cosyvoice._prepare_voice", lambda *args: None)
    drained = []

    def generate(*args, **kwargs):
        yield {"tts_speech": np.zeros(4)}
        drained.append(True)

    sdk.inference_instruct2.side_effect = generate
    model.load()
    model.load()
    assert drained == [True]


@pytest.mark.parametrize("continuation, tail_ms", [(True, 100), (False, 190)])
def test_only_outer_padding_is_shortened(continuation, tail_ms):
    silence = bytes(48 * 400)
    speech = np.full(2400, 10000, dtype=np.int16).tobytes()
    chunks = iter([silence + speech + silence, silence + speech + silence])
    result = b"".join(_trim_padding(chunks, continuation))
    assert result == bytes(48 * 80) + speech + silence * 2 + speech + bytes(48 * tail_ms)


def test_initial_click_does_not_keep_long_leading_silence():
    click = np.full(480, 440, dtype=np.int16).tobytes()
    speech = np.full(2400, 5000, dtype=np.int16).tobytes()
    chunks = iter([bytes(48 * 20) + click + bytes(48 * 300) + speech])
    assert b"".join(_trim_padding(chunks, False)) == bytes(48 * 80) + speech
