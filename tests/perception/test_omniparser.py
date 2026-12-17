import sys
from unittest.mock import Mock

import pytest
from PIL import Image

from yuki.perception.omniparser import OmniParserDetector, OmniParserDeviceUnavailable


def test_detector_reports_missing_optional_dependency(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "torch", None)
    detector = OmniParserDetector(model_path=tmp_path / "model.pt")

    with pytest.raises(ImportError, match="requires compatible torch and torchvision"):
        detector.detect(Image.new("RGB", (640, 320)))


def test_detector_reports_missing_checkpoint(tmp_path):
    pytest.importorskip("torch")
    pytest.importorskip("torchvision")
    detector = OmniParserDetector(model_path=tmp_path / "missing.pt")

    with pytest.raises(FileNotFoundError, match="OmniParser checkpoint missing"):
        detector.detect(Image.new("RGB", (640, 320)))


def test_cuda_availability_is_checked_lazily_without_cpu_fallback(monkeypatch, tmp_path):
    torch = pytest.importorskip("torch")
    pytest.importorskip("torchvision")
    availability = Mock(return_value=False)
    load = Mock()
    monkeypatch.setattr(torch.cuda, "is_available", availability)
    monkeypatch.setattr(torch.jit, "load", load)
    model_path = tmp_path / "model.pt"
    model_path.touch()

    detector = OmniParserDetector(model_path=model_path, device="cuda")

    availability.assert_not_called()
    with pytest.raises(OmniParserDeviceUnavailable, match="CUDA is unavailable"):
        detector.warmup()
    availability.assert_called_once_with()
    load.assert_not_called()


def test_warmup_runs_detection_with_a_synthetic_screenshot(monkeypatch, tmp_path):
    detector = OmniParserDetector(model_path=tmp_path / "model.pt", image_size=640)
    detect = Mock()
    monkeypatch.setattr(detector, "detect", detect)

    assert detector.warmup() is None

    assert detect.call_count == 2
    screenshot = detect.call_args.args[0]
    assert screenshot.mode == "RGB"
    assert screenshot.size == (640, 360)
    assert screenshot.getpixel((0, 0)) != screenshot.getpixel((639, 359))


@pytest.mark.parametrize(("image_size", "device"), [(640, "cpu"), (1280, "cpu"), (640, "cuda")])
def test_detector_loads_once_and_returns_boxes_in_screenshot_pixels(
    monkeypatch, tmp_path, image_size, device
):
    torch = pytest.importorskip("torch")
    pytest.importorskip("torchvision")
    transfers = []
    if device == "cuda":
        # Verify that CUDA is requested without making the test depend on a GPU.
        monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
        to = torch.Tensor.to

        def record_transfer(tensor, *args, **kwargs):
            if kwargs.get("device") == "cuda":
                transfers.append(kwargs["device"])
                kwargs["device"] = "cpu"
            return to(tensor, *args, **kwargs)

        monkeypatch.setattr(torch.Tensor, "to", record_transfer)

    grid = image_size // 8
    logits = torch.full((1, 1, grid, grid), -20.0)
    ltrb = torch.ones((1, 4, grid, grid))
    logits[0, 0, 4, 4] = 2.0
    ltrb[0, :, 4, 4] = torch.tensor([0.5, 0.5, 2.5, 0.5])
    logits[0, 0, 4, 5] = 1.0  # A lower-scored duplicate.
    ltrb[0, :, 4, 5] = torch.tensor([1.5, 0.5, 1.5, 0.5])
    logits[0, 0, grid // 2 + 5, 12] = 4.0  # Fully within the letterbox padding.
    logits[0, 0, 10, 10] = -1.0  # Below the configured confidence threshold.
    last_row, last_column = grid // 2 - 1, grid - 1
    logits[0, 0, last_row, last_column] = 1.0
    ltrb[0, :, last_row, last_column] = torch.tensor([0.5, 0.5, 2.5, 2.5])

    class FakeModel:
        def eval(self):
            return self

        def __call__(self, inputs):
            assert inputs.shape == (1, 3, image_size, image_size)
            assert inputs.device.type == "cpu"
            assert inputs[0, :, 0, 0].tolist() == [1.0, 0.0, 0.0]
            assert inputs[0, 0, image_size // 2, 0].item() == pytest.approx(114 / 255)
            return (
                logits,
                ltrb,
                torch.full((1, 1, grid // 2, grid // 2), -20.0),
                torch.ones((1, 4, grid // 2, grid // 2)),
                torch.full((1, 1, grid // 4, grid // 4), -20.0),
                torch.ones((1, 4, grid // 4, grid // 4)),
            )

    calls = []

    def load(path, *, map_location):
        calls.append((path, map_location))
        return FakeModel()

    monkeypatch.setattr(torch.jit, "load", load)
    model_path = tmp_path / "model.pt"
    model_path.touch()
    detector = OmniParserDetector(
        model_path=model_path, confidence_threshold=0.5, image_size=image_size, device=device
    )
    width, height = image_size // 2, image_size // 4
    screenshot = Image.new("RGBA", (width, height), (255, 0, 0, 255))

    assert calls == []
    detections = detector.detect(screenshot)
    assert detector.detect(screenshot) == detections
    assert calls == [(str(model_path), device)]
    if device == "cuda":
        assert transfers == ["cuda", "cuda"]
    assert detections == [
        {
            "label": "interactable",
            "bbox": [16.0, 16.0, 28.0, 20.0],
            "confidence": pytest.approx(0.8808, abs=1e-4),
        },
        {
            "label": "interactable",
            "bbox": [width - 4, height - 4, width, height],
            "confidence": pytest.approx(0.7311, abs=1e-4),
        },
    ]
