"""Face detection and alignment for Known / Unknown recognition (decisions D-030, D-031).

* ``YuNetFaceDetector``: the OpenCV Zoo YuNet face detector (``face_detection_yunet_2023mar.onnx``, MIT licence),
  run with ONNX Runtime from a manifest (task ``face_detection``, output format ``yunet-v2``; packaged by
  ``ml_training/export/export_to_onnx.py face-detector``). Decoding follows OpenCV's ``FaceDetectorYN``
  (``modules/objdetect/src/face_detect.cpp``): BGR input, values 0–255, no normalisation; the image is placed in the
  top-left corner of the input and padded with 0; per stride 8 / 16 / 32 and grid cell (row r, column c):
  score = sqrt(clamp(cls) × clamp(obj)), centre = (c + dx, r + dy) × stride, size = exp(dw, dh) × stride,
  landmark k = (c + kx, r + ky) × stride, then NMS. A fixed-size model gets the image scaled to fit; a model with
  a dynamic input gets it padded to a multiple of 32, as OpenCV does.
* ``align_face``: the five landmarks (right eye, left eye, nose tip, right and left mouth corner, as seen from the
  person) are mapped onto the standard ArcFace 112 × 112 template with a least-squares similarity transform
  (Umeyama 1991), then the face is warped to the embedder's input size. EdgeFace, AdaFace and ArcFace models are
  all trained on faces aligned this way.
* ``FaceQuality``: a face is usable only when the detector is confident, the face is at least ``min_face_pixels``
  wide and high in the original image, and it is roughly frontal (eyes far enough apart, nose between them).
  Anything else is *undetermined*: no identity is claimed either way.

``FaceAnalyzer`` combines them, so member photos (enrolment) and live person crops go through exactly the same
detection, quality check, alignment and embedding.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np

from src.detectors.base_detector import DetectorError
from src.detectors.ultralytics_onnx import nms_per_class
from src.manifest import ModelManifest, load_model
from src.model_loader import Device, ModelAdapter
from src.schemas import BoundingBox, ModelInfo

# The ArcFace / InsightFace alignment template for 112 × 112 faces (insightface ``utils/face_align.py``).
ARCFACE_TEMPLATE = np.array(
    [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]],
    dtype=np.float64,
)
STRIDES = (8, 16, 32)


@dataclass(frozen=True, slots=True)
class FaceBox:
    box: BoundingBox
    score: float
    landmarks: np.ndarray  # (5, 2): right eye, left eye, nose tip, right mouth corner, left mouth corner

    @property
    def width(self) -> float:
        return self.box.x2 - self.box.x1

    @property
    def height(self) -> float:
        return self.box.y2 - self.box.y1


class FaceDetector(Protocol):
    def detect(self, image: np.ndarray) -> list[FaceBox]: ...

    def close(self) -> None: ...


class YuNetFaceDetector:
    """``FaceDetector`` from a YuNet ONNX model + manifest. ``adapter`` (and ``output_names``) can be injected."""

    def __init__(
        self,
        manifest_path: Path | str,
        *,
        score_threshold: float | None = None,
        nms_iou: float | None = None,
        max_faces: int = 50,
        device: Device = "cpu",
        verify_checksum: bool = True,
        adapter: ModelAdapter | None = None,
        output_names: Sequence[str] | None = None,
    ) -> None:
        if adapter is None:
            self.manifest, loaded = load_model(
                manifest_path, expected_task="face_detection", device=device, verify_checksum=verify_checksum
            )
            self.adapter: ModelAdapter = loaded
            output_names = [name for name, _ in loaded.output_details()]
        else:
            self.manifest = ModelManifest.load(manifest_path)
            self.adapter = adapter
        if self.manifest.output.format != "yunet-v2":
            raise DetectorError("The manifest does not describe a YuNet face detector (output format yunet-v2).")
        self._names = list(output_names or [])
        needed = {f"{head}_{s}" for head in ("cls", "obj", "bbox", "kps") for s in STRIDES}
        if not needed <= set(self._names):
            raise DetectorError(f"The face detector lacks the YuNet outputs {sorted(needed - set(self._names))}.")
        found = self.manifest.thresholds
        if score_threshold is None and "score" not in found:
            raise DetectorError("The face detector manifest has no calibrated score threshold.")
        self.score_threshold = float(score_threshold if score_threshold is not None else found["score"])
        self.nms_iou = float(nms_iou if nms_iou is not None else found.get("nms_iou", 0.3))
        self.max_faces = max_faces
        shape = self.manifest.input.shape
        self._fixed = (
            (int(shape[-1]), int(shape[-2])) if isinstance(shape[-1], int) and isinstance(shape[-2], int) else None
        )
        self.info: ModelInfo = self.manifest.model_info()

    def _input(self, image: np.ndarray) -> tuple[np.ndarray, float]:
        """The padded BGR float tensor and the scale from the image to it."""
        h, w = image.shape[:2]
        if self._fixed is not None:
            width, height = self._fixed
            scale = min(width / w, height / h)
            new_w, new_h = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
            interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR
            resized = cv2.resize(image, (new_w, new_h), interpolation=interpolation) if scale != 1 else image
        else:
            scale, resized = 1.0, image
            width, height = -(-w // 32) * 32, -(-h // 32) * 32
            new_w, new_h = w, h
        padded = np.zeros((height, width, 3), np.uint8)
        padded[:new_h, :new_w] = resized
        return np.ascontiguousarray(padded.transpose(2, 0, 1)[None], dtype=np.float32), scale

    def detect(self, image: np.ndarray) -> list[FaceBox]:
        if image.ndim != 3 or image.shape[2] != 3 or image.dtype != np.uint8 or min(image.shape[:2]) < 2:
            raise DetectorError("The image must be a non-empty uint8 BGR image.")
        tensor, scale = self._input(image)
        try:
            outputs = self.adapter.run({self.manifest.input.name: tensor})
        except Exception as error:
            raise DetectorError(f"Face detection failed: {type(error).__name__}") from error
        by_name = dict(zip(self._names, outputs, strict=False))
        height, width = tensor.shape[2:]
        boxes, scores, points = [], [], []
        for stride in STRIDES:
            rows, cols = height // stride, width // stride
            cls = np.asarray(by_name[f"cls_{stride}"], np.float32).reshape(-1)
            obj = np.asarray(by_name[f"obj_{stride}"], np.float32).reshape(-1)
            bbox = np.asarray(by_name[f"bbox_{stride}"], np.float32).reshape(-1, 4)
            kps = np.asarray(by_name[f"kps_{stride}"], np.float32).reshape(-1, 10)
            if not (cls.size == obj.size == bbox.shape[0] == kps.shape[0] == rows * cols):
                raise DetectorError(f"Unexpected YuNet output size at stride {stride}.")
            score = np.sqrt(np.clip(cls, 0, 1) * np.clip(obj, 0, 1))
            keep = np.where(score >= self.score_threshold)[0]
            if keep.size == 0:
                continue
            c = (keep % cols).astype(np.float32)
            r = (keep // cols).astype(np.float32)
            cx, cy = (c + bbox[keep, 0]) * stride, (r + bbox[keep, 1]) * stride
            w, h = np.exp(np.clip(bbox[keep, 2], -20, 20)) * stride, np.exp(np.clip(bbox[keep, 3], -20, 20)) * stride
            boxes.append(np.stack([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2], axis=1))
            scores.append(score[keep])
            grid = np.stack([c, r], axis=1)[:, None, :]
            points.append((kps[keep].reshape(-1, 5, 2) + grid) * stride)
        if not boxes:
            return []
        all_boxes = np.concatenate(boxes) / scale
        all_scores = np.concatenate(scores)
        all_points = np.concatenate(points) / scale
        all_boxes[:, [0, 2]] = all_boxes[:, [0, 2]].clip(0, image.shape[1])
        all_boxes[:, [1, 3]] = all_boxes[:, [1, 3]].clip(0, image.shape[0])
        valid = (all_boxes[:, 2] - all_boxes[:, 0] >= 1) & (all_boxes[:, 3] - all_boxes[:, 1] >= 1)
        all_boxes, all_scores, all_points = all_boxes[valid], all_scores[valid], all_points[valid]
        kept = nms_per_class(all_boxes, all_scores, np.zeros(len(all_scores), np.int64), self.nms_iou, self.max_faces)
        return [
            FaceBox(BoundingBox(*map(float, all_boxes[i])), float(all_scores[i]), all_points[i].astype(np.float64))
            for i in kept
        ]

    def close(self) -> None:
        self.adapter.close()


def similarity_transform(source: np.ndarray, target: np.ndarray) -> np.ndarray:
    """The 2 × 3 similarity transform (rotation, uniform scale, translation; no reflection) that maps ``source``
    points onto ``target`` with the least squared error (Umeyama 1991, as ``skimage.transform.SimilarityTransform``
    used by insightface)."""
    src, dst = np.asarray(source, np.float64), np.asarray(target, np.float64)
    src_mean, dst_mean = src.mean(axis=0), dst.mean(axis=0)
    src_c, dst_c = src - src_mean, dst - dst_mean
    covariance = dst_c.T @ src_c / len(src)
    u, singular, vt = np.linalg.svd(covariance)
    d = np.ones(2)
    if np.linalg.det(u) * np.linalg.det(vt) < 0:
        d[1] = -1.0
    rotation = u @ np.diag(d) @ vt
    variance = float((src_c**2).sum() / len(src))
    scale = float((singular * d).sum() / variance) if variance > 0 else 1.0
    translation = dst_mean - scale * rotation @ src_mean
    return np.hstack([scale * rotation, translation[:, None]])


def align_face(image: np.ndarray, landmarks: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """The face warped onto the ArcFace template, scaled to ``size`` (width, height; 112 × 112 for real models)."""
    template = ARCFACE_TEMPLATE * np.array([size[0] / 112.0, size[1] / 112.0])
    matrix = similarity_transform(landmarks, template)
    return cv2.warpAffine(image, matrix, size, flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0)


@dataclass(frozen=True, slots=True)
class FaceQuality:
    min_face_pixels: int = 40  # width and height of the face box in the original image
    min_eye_distance: float = 0.25  # horizontal eye distance / face width (a profile face fails)

    def usable(self, face: FaceBox) -> bool:
        if min(face.width, face.height) < self.min_face_pixels:
            return False
        right_eye, left_eye, nose = face.landmarks[0], face.landmarks[1], face.landmarks[2]
        low, high = sorted((float(right_eye[0]), float(left_eye[0])))
        if high - low < self.min_eye_distance * face.width:
            return False
        return low <= float(nose[0]) <= high


class FaceEmbedderLike(Protocol):
    @property
    def input_size(self) -> tuple[int, int]: ...

    def embed(self, image: np.ndarray) -> np.ndarray: ...


class FaceAnalyzer:
    """Detect → quality check → align → embed, the same for enrolment photos and live person crops."""

    def __init__(self, detector: FaceDetector, embedder: FaceEmbedderLike, quality: FaceQuality | None = None) -> None:
        self.detector = detector
        self.embedder = embedder
        self.quality = quality or FaceQuality()

    def best_face(self, image: np.ndarray) -> FaceBox | None:
        """The largest usable face (detector score already above its threshold), or None."""
        faces = [f for f in self.detector.detect(image) if self.quality.usable(f)]
        return max(faces, key=lambda f: f.width * f.height * f.score, default=None)

    def embed(self, image: np.ndarray) -> np.ndarray | None:
        """The unit vector of the best usable face in ``image``; None when there is no usable face."""
        face = self.best_face(image)
        if face is None:
            return None
        return self.embedder.embed(align_face(image, face.landmarks, self.embedder.input_size))

    def close(self) -> None:
        self.detector.close()
