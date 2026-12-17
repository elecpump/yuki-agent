from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from PIL import Image, ImageDraw

if TYPE_CHECKING:
    import torch


_STRIDES = (8, 16, 32)
_NMS_IOU_THRESHOLD = 0.45


class OmniParserDeviceUnavailable(RuntimeError):
    """The requested inference device is unavailable."""


class OmniParserDetector:
    """Detect candidate interactable regions with OmniParser v2's icon_detect_v3."""

    def __init__(
        self,
        *,
        model_path: str | Path,
        confidence_threshold: float = 0.10,
        image_size: int = 960,
        device: str = "cpu",
    ) -> None:
        if image_size <= 0 or image_size % 32:
            raise ValueError("OmniParser image_size must be a positive multiple of 32")
        if device not in {"cpu", "cuda"}:
            raise ValueError("OmniParser device must be 'cpu' or 'cuda'")
        self._model_path = Path(model_path).expanduser()
        self._confidence_threshold = confidence_threshold
        self._image_size = image_size
        self._device = device
        self._model: torch.jit.ScriptModule | None = None
        self._load_lock = threading.Lock()

    def warmup(self) -> None:
        """Load the model and run detection on a synthetic screenshot."""
        width = self._image_size
        height = width * 9 // 16
        screenshot = Image.new("RGB", (width, height), "#f0f0f0")
        draw = ImageDraw.Draw(screenshot)
        draw.rectangle((0, 0, width, height // 8), fill="#23374e")
        draw.text((width // 16, height // 4), "File   Edit   View", fill="black")
        self.detect(screenshot)
        # TorchScript specializes the profiled graph on the second call.
        self.detect(screenshot)

    def detect(self, image: Image.Image) -> list[dict]:
        """Return boxes in the supplied screenshot's xyxy pixel coordinates."""
        width, height = image.size
        if not width or not height:
            raise ValueError("OmniParser requires a nonempty screenshot")

        try:
            import torch
            from torchvision.ops import nms
        except (ImportError, OSError, RuntimeError) as exc:
            raise ImportError("OmniParser requires compatible torch and torchvision") from exc

        model = self._load_model(torch)
        scale = self._image_size / max(width, height)
        resized_size = (max(1, round(width * scale)), max(1, round(height * scale)))
        resized = image.convert("RGB").resize(resized_size, Image.Resampling.BILINEAR)
        canvas = Image.new("RGB", (self._image_size, self._image_size), (114, 114, 114))
        canvas.paste(resized, (0, 0))

        with torch.inference_mode():
            inputs = torch.from_numpy(np.array(canvas)).permute(2, 0, 1).unsqueeze(0)
            inputs = inputs.to(device=self._device, dtype=torch.float32).div_(255)
            outputs = model(inputs)
            boxes, scores = self._decode(torch, outputs)

            # The screenshot is aligned to the top-left of the model's square input.
            boxes.div_(scale)
            boxes[:, 0::2].clamp_(0, width)
            boxes[:, 1::2].clamp_(0, height)
            valid = (boxes[:, 2] > boxes[:, 0]) & (boxes[:, 3] > boxes[:, 1])
            boxes, scores = boxes[valid], scores[valid]
            keep = nms(boxes, scores, _NMS_IOU_THRESHOLD)
            return [
                {"label": "interactable", "bbox": box, "confidence": score}
                for box, score in zip(boxes[keep].tolist(), scores[keep].tolist(), strict=True)
            ]

    def _load_model(self, torch) -> torch.jit.ScriptModule:
        with self._load_lock:
            if self._model is None:
                if not self._model_path.is_file():
                    raise FileNotFoundError(f"OmniParser checkpoint missing: {self._model_path}")
                if self._device == "cuda" and not torch.cuda.is_available():
                    raise OmniParserDeviceUnavailable("PyTorch reports CUDA is unavailable")
                try:
                    self._model = torch.jit.load(
                        str(self._model_path), map_location=self._device
                    ).eval()
                except (OSError, RuntimeError, ValueError) as exc:
                    raise RuntimeError(
                        f"Could not load OmniParser icon_detect_v3 checkpoint: {self._model_path}"
                    ) from exc
            return self._model

    def _decode(
        self, torch, outputs: tuple[torch.Tensor, ...]
    ) -> tuple[torch.Tensor, torch.Tensor]:
        boxes, scores = [], []
        # Each head contains one class logit and four distances in grid-cell units.
        for index, stride in enumerate(_STRIDES):
            confidence = outputs[2 * index][0, 0].sigmoid()
            rows, columns = torch.where(confidence > self._confidence_threshold)
            left, top, right, bottom = outputs[2 * index + 1][0, :, rows, columns]
            cx, cy = columns + 0.5, rows + 0.5
            boxes.append(
                torch.stack((cx - left, cy - top, cx + right, cy + bottom), dim=1) * stride
            )
            scores.append(confidence[rows, columns])
        return torch.cat(boxes), torch.cat(scores)
