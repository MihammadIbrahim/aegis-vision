"""Fight / violence detection from clips, with a model trained in ``ml_training`` (Video Swin, MViT
or R(2+1)D, exported to ONNX with a manifest).

Three parts:
* ``FrameRingBuffer``: the recent sampled frames per camera, with their capture times.
* ``ViolenceOnnxClassifier`` (``ClipDetector``): prepares each frame exactly as the training loader did
  (manifest ``resize_mode``: ``letterbox`` = the whole frame fitted into ``crop`` × ``crop`` and centred, padded
  with the mean colour, ``INTER_AREA`` when shrinking; or the legacy ``short_side_center_crop``), RGB, Kinetics
  mean/std, runs the clip through the network and returns the violence probability. Its ``threshold`` is the
  manifest's calibrated ``violence_probability``; a manifest without one is refused.
* ``TemporalDetectorAdapter`` (``Detector``): lets the clip model run inside the unchanged frame pipeline. Each
  sampled frame is prepared once and buffered with its timestamp; every ``infer_every`` sampled frames a clip of
  ``clip_len`` frames spaced ``1 / target_fps`` apart (the training frame rate, taken from the manifest) is picked
  by timestamp, ending at the newest frame, and classified. So motion speed matches training whatever
  ``CV_SAMPLE_FPS`` is. The latest probability is reported as a whole-frame ``Detection`` labelled
  ``fight_violence`` with the clip's ``observation`` number; ``EventRules`` counts distinct observations (not
  frames repeating a cached result) towards ``min_consecutive_frames``, then applies the cooldown, and Core API
  makes it a HIGH-priority ``FIGHT_VIOLENCE`` alert.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from uuid import UUID

import cv2
import numpy as np

from src.detectors.base_detector import ClipPrediction, DetectorError
from src.manifest import ModelManifest, load_model
from src.model_loader import Device, ModelAdapter
from src.schemas import BoundingBox, Detection, Frame, ModelInfo

logger = logging.getLogger(__name__)

VIOLENCE_LABEL = "fight_violence"
NORMAL_LABEL = "normal"


class FrameRingBuffer:
    """Keeps each camera's recent items (prepared frames) with their capture times, oldest first, covering at
    least ``span_seconds`` (and at least ``min_items`` items)."""

    def __init__(self, clip_len: int, *, span_seconds: float = 0.0, max_items: int = 256) -> None:
        if clip_len < 2:
            raise ValueError("clip_len must be at least 2")
        self.clip_len = clip_len
        self.span_seconds = span_seconds
        self.max_items = max(max_items, clip_len)
        self._buffers: dict[UUID, deque[tuple[datetime, np.ndarray]]] = {}
        self._pushed: dict[UUID, int] = {}

    def push(self, camera_id: UUID, timestamp: datetime, item: np.ndarray) -> None:
        buffer = self._buffers.setdefault(camera_id, deque(maxlen=self.max_items))
        if buffer and timestamp < buffer[-1][0]:
            buffer.clear()  # the clock went backwards (a new source): never mix two timelines in one clip
        buffer.append((timestamp, item))
        # Keep one item older than the span so the oldest clip position always has a neighbour.
        while len(buffer) > self.clip_len and (timestamp - buffer[1][0]).total_seconds() >= self.span_seconds:
            buffer.popleft()
        self._pushed[camera_id] = self._pushed.get(camera_id, 0) + 1

    def items(self, camera_id: UUID) -> list[tuple[datetime, np.ndarray]]:
        return list(self._buffers.get(camera_id, ()))

    def pushed(self, camera_id: UUID) -> int:
        return self._pushed.get(camera_id, 0)

    def reset(self, camera_id: UUID | None = None) -> None:
        if camera_id is None:
            self._buffers.clear()
            self._pushed.clear()
        else:
            self._buffers.pop(camera_id, None)
            self._pushed.pop(camera_id, None)


def resample(times: Sequence[float], clip_len: int, fps: float) -> list[int] | None:
    """Indices of the ``clip_len`` items nearest to ``t_end - k / fps`` (k = clip_len-1 … 0), where ``t_end`` is the
    newest time: a clip at the training frame rate. ``None`` until the items cover the clip's duration (within half
    a frame interval)."""
    if len(times) < 2:
        return None
    span = (clip_len - 1) / fps
    end = times[-1]
    if end - times[0] < span - 0.5 / fps:
        return None
    array = np.asarray(times, dtype=np.float64)
    targets = end - (clip_len - 1 - np.arange(clip_len)) / fps
    return [int(np.abs(array - t).argmin()) for t in targets]


def letterbox_square(image: np.ndarray, size: int, pad: Sequence[int]) -> np.ndarray:
    """The whole frame scaled to fit ``size`` × ``size``, centred, the rest filled with ``pad``. Identical to the
    training loader's ``ml_training/data_utils/video_clips.py::letterbox_frames`` (rounding, interpolation and
    placement), so serving sees what training saw."""
    h, w = image.shape[:2]
    scale = size / max(h, w)
    new_w, new_h = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
    out = np.empty((size, size, 3), dtype=image.dtype)
    out[:] = np.asarray(pad, dtype=image.dtype)
    top, left = (size - new_h) // 2, (size - new_w) // 2
    resized = cv2.resize(image, (new_w, new_h), interpolation=interpolation) if (new_w, new_h) != (w, h) else image
    out[top : top + new_h, left : left + new_w] = resized
    return out


def _resize_short(image: np.ndarray, short: int) -> np.ndarray:
    h, w = image.shape[:2]
    scale = short / min(h, w)
    new_w, new_h = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    if (new_w, new_h) == (w, h):
        return image
    return cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)


def _center_crop(image: np.ndarray, size: int) -> np.ndarray:
    h, w = image.shape[:2]
    size = min(size, h, w)
    y, x = (h - size) // 2, (w - size) // 2
    return image[y : y + size, x : x + size]


class ViolenceOnnxClassifier:
    """``ClipDetector``: a sequence of ``clip_len`` frames → one ``ClipPrediction`` for ``fight_violence``."""

    def __init__(self, manifest_path: Path | str, *, device: Device = "cpu", verify_checksum: bool = True, adapter: ModelAdapter | None = None) -> None:
        if adapter is None:
            self.manifest, loaded = load_model(manifest_path, expected_task="violence_classification", device=device, verify_checksum=verify_checksum)
            self.adapter: ModelAdapter = loaded
        else:
            self.manifest = ModelManifest.load(manifest_path)
            self.adapter = adapter
        spec = self.manifest.input
        if spec.layout != "NCTHW" or self.manifest.output.format != "softmax-probabilities":
            raise DetectorError("The manifest does not describe a clip classifier (NCTHW input, softmax output).")
        if "violence" not in self.manifest.class_labels:
            raise DetectorError("The manifest's class labels must include 'violence'.")
        self.info: ModelInfo = ModelInfo(
            name=self.manifest.name,
            version=self.manifest.version,
            labels=(VIOLENCE_LABEL,),
            synthetic=False,
            license=self.manifest.license,
            source=self.manifest.model_info().source,
        )
        if "violence_probability" not in self.manifest.thresholds:
            raise DetectorError("The manifest has no calibrated violence_probability threshold; re-export the model.")
        if not spec.target_fps:
            raise DetectorError("The manifest has no target_fps: the clip frame rate of training is unknown.")
        self.clip_length = int(spec.clip_len or spec.shape[2])
        self.target_fps = float(spec.target_fps)
        self.threshold = float(self.manifest.thresholds["violence_probability"])
        self._size = int(spec.crop or spec.shape[-1])
        self._resize_short = int(spec.resize_short or self._size)
        self._mean = np.asarray(spec.mean, np.float32)
        self._std = np.asarray(spec.std, np.float32)
        # Letterbox padding = the mean colour (normalises to 0), as in training (``video_clips.pad_colour``).
        self._pad = tuple(int(np.clip(round(m / spec.scale), 0, 255)) for m in spec.mean)
        self._violence_index = self.manifest.class_labels.index("violence")

    @property
    def clip_len(self) -> int:  # the ClipDetector protocol's name
        return self.clip_length

    def prepare(self, image: np.ndarray) -> np.ndarray:
        """One BGR frame → (size, size, 3) uint8 in the model's colour order (buffered small; normalised later)."""
        spec = self.manifest.input
        rgb = image[:, :, ::-1] if spec.color_order == "RGB" else image
        if spec.resize_mode == "letterbox":
            pad = self._pad if spec.color_order == "RGB" else self._pad[::-1]
            square = letterbox_square(np.ascontiguousarray(rgb), self._size, pad)
        else:
            square = _center_crop(_resize_short(rgb, self._resize_short), self._size)
            if square.shape[0] != self._size or square.shape[1] != self._size:
                square = cv2.resize(square, (self._size, self._size), interpolation=cv2.INTER_LINEAR)
        return np.ascontiguousarray(square)

    def tensor(self, prepared: Sequence[np.ndarray]) -> np.ndarray:
        if len(prepared) != self.clip_length:
            raise DetectorError(f"A clip needs exactly {self.clip_length} frames, got {len(prepared)}.")
        spec = self.manifest.input
        clip = (np.stack(prepared).astype(np.float32) * spec.scale - self._mean) / self._std  # T, H, W, 3
        return np.ascontiguousarray(clip.transpose(3, 0, 1, 2)[None])  # 1, 3, T, H, W

    def preprocess(self, frames: Sequence[Frame]) -> np.ndarray:
        return self.tensor([self.prepare(frame.image) for frame in frames])

    def probability(self, tensor: np.ndarray) -> float:
        try:
            outputs = self.adapter.run({self.manifest.input.name: tensor})
        except Exception as error:
            raise DetectorError(f"Violence classification failed: {type(error).__name__}") from error
        if not outputs:
            raise DetectorError("The model returned no output.")
        probabilities = np.asarray(outputs[0], dtype=np.float64)
        if probabilities.shape != (1, len(self.manifest.class_labels)) or not np.isfinite(probabilities).all():
            raise DetectorError(f"Unexpected classifier output {probabilities.shape}.")
        return float(np.clip(probabilities[0, self._violence_index], 0.0, 1.0))

    def classify(self, frames: Sequence[Frame]) -> list[ClipPrediction]:
        probability = self.probability(self.preprocess(frames))
        return [ClipPrediction(VIOLENCE_LABEL, probability, frames[0].index, frames[-1].index)]

    def close(self) -> None:
        self.adapter.close()


class TemporalDetectorAdapter:
    """Runs a ``ClipDetector`` inside the per-frame pipeline (see the module docstring)."""

    def __init__(
        self,
        classifier: ViolenceOnnxClassifier,
        *,
        infer_every: int = 4,
        min_report_probability: float = 0.05,
        sample_fps: float | None = None,
    ) -> None:
        if infer_every < 1 or not 0.0 <= min_report_probability <= 1.0:
            raise ValueError("infer_every >= 1 and 0 <= min_report_probability <= 1")
        self.classifier = classifier
        self.info = classifier.info
        span = (classifier.clip_length - 1) / classifier.target_fps
        self.buffer = FrameRingBuffer(classifier.clip_length, span_seconds=span + 1.0 / classifier.target_fps)
        self.infer_every = infer_every
        self.min_report = min_report_probability
        self._last: dict[UUID, tuple[int, float]] = {}  # camera → (observation number, probability)
        self._since: dict[UUID, int] = {}
        self.clips_classified = 0
        if sample_fps is not None and sample_fps < classifier.target_fps * 0.75:
            logger.warning(
                "fight model trained at %.1f fps but the pipeline samples only %.1f fps: clips repeat frames; "
                "set CV_SAMPLE_FPS to at least the model's rate",
                classifier.target_fps,
                sample_fps,
            )

    @property
    def rule_thresholds(self) -> dict[str, float]:
        """The manifest's calibrated ``violence_probability``, applied by ``EventRules``."""
        return {VIOLENCE_LABEL: self.classifier.threshold}

    def detect(self, frame: Frame) -> list[Detection]:
        camera = frame.camera_id
        self.buffer.push(camera, frame.timestamp, self.classifier.prepare(frame.image))
        self._since[camera] = self._since.get(camera, self.infer_every - 1) + 1
        if self._since[camera] >= self.infer_every:
            items = self.buffer.items(camera)
            start = items[0][0]
            picked = resample(
                [(t - start).total_seconds() for t, _ in items], self.classifier.clip_length, self.classifier.target_fps
            )
            if picked is not None:
                probability = self.classifier.probability(self.classifier.tensor([items[i][1] for i in picked]))
                self.clips_classified += 1
                self._last[camera] = (self.clips_classified, probability)
                self._since[camera] = 0
        last = self._last.get(camera)
        if last is None or last[1] < self.min_report:
            return []
        observation, probability = last
        box = BoundingBox(0.0, 0.0, float(frame.width), float(frame.height))
        return [Detection(label=VIOLENCE_LABEL, confidence=probability, box=box, observation=observation)]

    def reset(self) -> None:
        self.buffer.reset()
        self._last.clear()
        self._since.clear()

    def close(self) -> None:
        self.classifier.close()
