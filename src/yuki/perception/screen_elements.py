import base64
from concurrent.futures import Future
from copy import deepcopy
from io import BytesIO
from threading import Event, Lock, Thread

from PIL import Image

from yuki.config import OmniParserConfig
from yuki.logger import get_logger
from yuki.perception.omniparser import OmniParserDetector, OmniParserDeviceUnavailable
from yuki.startup import Startup

logger = get_logger("yuki.perception.screen_elements")
_MAX_ELEMENTS = 24


class ScreenElements:
    """Run a single local detector job at a time and reuse the last frame's result."""

    def __init__(self, config: OmniParserConfig, *, startup: Startup | None = None) -> None:
        self._detector = OmniParserDetector(
            model_path=config.model_path,
            image_size=config.image_size,
            confidence_threshold=config.confidence_threshold,
            device=config.device,
        )
        self._timeout_s = config.timeout_ms / 1000.0
        self._lock = Lock()
        self._frame_key: tuple | None = None
        self._job: Future[dict] | None = None
        self._warmup_done = Event()
        if config.warmup and startup is not None:
            startup.defer("omniparser", self._warmup)
        elif config.warmup:
            Thread(target=self._warmup, name="yuki-omniparser-warmup", daemon=True).start()
        else:
            self._warmup_done.set()

    def extract(self, frame: dict) -> dict:
        result = {
            "source": "omniparser",
            "frame_id": frame.get("frame_id"),
            "hwnd": frame.get("hwnd"),
            "frame_ts": frame.get("ts"),
            "elements": [],
        }
        png = frame.get("png")
        if not png or result["frame_id"] is None:
            return {**result, "degraded": True, "reason": "no_frame"}
        if not self._warmup_done.is_set():
            return {**result, "degraded": True, "reason": "omniparser_warming_up"}

        key = (result["frame_id"], result["hwnd"], result["frame_ts"])
        with self._lock:
            job = self._job
            if self._frame_key != key or job is None:
                if job is not None and not job.done():
                    return {**result, "degraded": True, "reason": "omniparser_busy"}
                job = self._job = Future()
                self._frame_key = key
                Thread(
                    target=self._detect, args=(job, png), name="yuki-omniparser", daemon=True
                ).start()

        try:
            return {**result, **deepcopy(job.result(timeout=self._timeout_s))}
        except TimeoutError:
            return {**result, "degraded": True, "reason": "omniparser_timeout"}

    def _warmup(self) -> bool:
        try:
            self._detector.warmup()
            return True
        except Exception:
            logger.warning("omniparser warmup failed", exc_info=True)
            return False
        finally:
            self._warmup_done.set()

    def _detect(self, job: Future[dict], png: bytes | str) -> None:
        try:
            raw = png if isinstance(png, bytes) else base64.b64decode(png)
            with Image.open(BytesIO(raw)) as image:
                rgb = image.convert("RGB")
        except (ValueError, TypeError, OSError, Image.DecompressionBombError):
            job.set_result({"degraded": True, "reason": "decode_failed"})
            return

        try:
            elements = self._detector.detect(rgb)
        except FileNotFoundError:
            job.set_result({"degraded": True, "reason": "omniparser_model_missing"})
        except ImportError:
            job.set_result({"degraded": True, "reason": "omniparser_dependencies_missing"})
        except OmniParserDeviceUnavailable:
            job.set_result({"degraded": True, "reason": "omniparser_device_unavailable"})
        except Exception:
            logger.warning("omniparser detection failed", exc_info=True)
            job.set_result({"degraded": True, "reason": "omniparser_failed"})
        else:
            job.set_result({
                "width": rgb.width,
                "height": rgb.height,
                "elements": elements[:_MAX_ELEMENTS],
                "element_count": len(elements),
                "degraded": False,
            })
