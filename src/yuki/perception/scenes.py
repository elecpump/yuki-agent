"""Bounded, in-memory keyframes for apps explicitly selected for change detection."""

import base64
import io
import time
from collections import deque

from PIL import Image, ImageChops, ImageStat


def signature(image: Image.Image) -> Image.Image:
    return image.resize((96, 54), Image.Resampling.BOX).convert("RGB")


def changed(previous: Image.Image, current: Image.Image, threshold: float) -> bool:
    diff = ImageChops.difference(previous, current)
    # A subtitle change can occupy too little of the full frame to trigger a sample.
    lower = diff.crop((8, 36, 88, 52))
    return any(max(ImageStat.Stat(region).mean) >= threshold * 255 for region in (diff, lower))


class SceneHistory:
    """Owned by a single capture target. Store at most two reduced images."""

    def __init__(self, threshold: float, ttl_s: float = 30.0) -> None:
        self.threshold = threshold
        self.ttl_s = ttl_s
        self._frames: deque[tuple[float, Image.Image, Image.Image]] = deque(maxlen=2)

    def expire(self, now: float) -> None:
        while self._frames and now - self._frames[0][0] >= self.ttl_s:
            self._frames.popleft()

    def next_expiry(self) -> float | None:
        now = time.monotonic()
        self.expire(now)
        return self._frames[0][0] + self.ttl_s - now if self._frames else None

    def baseline(self) -> Image.Image | None:
        self.expire(time.monotonic())
        return self._frames[-1][1] if self._frames else None

    def add(self, sample: Image.Image, image: Image.Image) -> None:
        self._frames.append((time.monotonic(), sample, image))

    def previous(self, png: bytes) -> dict:
        now = time.monotonic()
        self.expire(now)
        if not self._frames:
            return {}
        with Image.open(io.BytesIO(png)) as image:
            current = signature(image)
        for ts, sample, reduced in reversed(self._frames):
            if changed(sample, current, self.threshold):
                output = io.BytesIO()
                reduced.save(output, format="PNG", compress_level=1)
                return {
                    "previous_png": base64.b64encode(output.getvalue()).decode("ascii"),
                    "previous_age_s": round(now - ts, 1),
                }
        return {}
