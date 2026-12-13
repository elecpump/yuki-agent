"""Local single-speaker verification. Never persist microphone samples."""

import json
import os
import time
from pathlib import Path

import numpy as np

# Cosine cutoffs are starting points, not probabilities.
THRESHOLDS = {"relaxed": 0.30, "standard": 0.40, "strict": 0.50}
REQUIRED = 3


def unit(values) -> np.ndarray:
    vector = np.asarray(values, dtype=np.float32)
    norm = np.linalg.norm(vector)
    if vector.shape != (192,) or not np.isfinite(norm) or norm < 1e-8:
        raise ValueError("Invalid CAM++ embedding")
    return vector / norm


class CampPlus:
    def __init__(self, path: Path):
        self.path = path
        self.session = None

    def __call__(self, samples: np.ndarray) -> np.ndarray:
        import onnxruntime as ort
        import torch
        from torchaudio.compliance import kaldi

        if self.session is None:
            options = ort.SessionOptions()
            options.intra_op_num_threads = 2
            self.session = ort.InferenceSession(
                str(self.path), options, providers=["CPUExecutionProvider"]
            )
        features = kaldi.fbank(
            torch.tensor(samples, dtype=torch.float32).view(1, -1),
            num_mel_bins=80,
            sample_frequency=16000,
            dither=0,
        )
        features -= features.mean(0, keepdim=True)
        inputs = {self.session.get_inputs()[0].name: features.unsqueeze(0).numpy()}
        return self.session.run(None, inputs)[0].reshape(-1)


class Voiceprint:
    """Commands and results are serialized by the pipeline, extraction runs off-lock."""

    def __init__(self, path: Path, extract, clock=time.monotonic):
        self.path = path
        self.extract = extract
        self.clock = clock
        self.profile = None
        self.level = "standard"
        self.mode = "idle"
        self.deadline = 0.0
        self.draft: list[np.ndarray] = []
        self.score = None
        self.message = ""
        self.broken = False
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved["level"] not in THRESHOLDS:
                raise ValueError("Unknown level")
            self.profile = unit(saved["embedding"])
            self.level = saved["level"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            self.broken = True

    @property
    def filtering(self) -> bool:
        return self.profile is not None or self.broken or self.mode != "idle"

    def status(self) -> dict:
        return {
            "enrolled": self.profile is not None,
            "broken": self.broken,
            "mode": self.mode,
            "count": len(self.draft),
            "required": REQUIRED,
            "level": self.level,
            "threshold": THRESHOLDS[self.level],
            "score": self.score,
            "message": self.message,
        }

    def stop(self) -> None:
        self.draft.clear()
        self.score = None
        self.mode = "idle"
        self.message = ""

    def _save(self, vector: np.ndarray, level: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(
                json.dumps({"embedding": vector.tolist(), "level": level}), encoding="utf-8"
            )
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)
        self.profile = vector
        self.level = level
        self.broken = False

    def command(self, action: str, level: str | None = None) -> None:
        if action == "cancel":
            self.stop()
        elif action == "save" and self.mode == "enroll" and len(self.draft) == REQUIRED:
            self._save(unit(np.mean(self.draft, axis=0)), self.level)
            self.stop()
        elif self.mode != "idle":
            raise ValueError("请先完成或取消当前操作")
        elif action == "delete":
            self.path.unlink(missing_ok=True)
            self.profile = None
            self.broken = False
            self.stop()
        elif action == "level" and self.profile is not None and level in THRESHOLDS:
            self._save(self.profile, level)
            self.stop()
        elif action == "enroll" or (action == "test" and self.profile is not None):
            self.stop()
            self.mode = action
            self.deadline = self.clock() + 120
        else:
            raise ValueError("声纹操作不可用")

    def measure(self, samples: np.ndarray) -> np.ndarray | None:
        if len(samples) < 16000 * (3 if self.mode == "enroll" else 0.6):
            return None
        return unit(self.extract(samples))

    def accept(self, vector: np.ndarray | None) -> bool:
        self.score = None
        if vector is None:
            self.message = "语音太短，请说得长一些"
            return False
        if self.mode == "enroll":
            if len(self.draft) < REQUIRED:
                if (
                    self.draft
                    and vector @ unit(np.mean(self.draft, axis=0)) < THRESHOLDS["relaxed"]
                ):
                    self.message = "与之前的声音差异较大，请在安静处重读"
                    return False
                self.draft.append(vector)
                self.message = ""
            return False
        if self.profile is None:
            return False
        self.score = float(vector @ self.profile)
        passed = self.score >= THRESHOLDS[self.level]
        self.message = "匹配通过" if passed else "未匹配"
        return self.mode == "idle" and passed
