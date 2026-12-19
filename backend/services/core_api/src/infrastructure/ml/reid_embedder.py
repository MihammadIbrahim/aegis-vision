"""The Re-ID appearance model for Person Search by photo (decision D-024).

The same ONNX model and manifest format as the vision workers (``services/cv_inference``, task
``person_reid``): a person photo becomes a 512-number unit vector, compared with the observations the
workers recorded. The model comes from ``ml_training`` (GPU training, not part of this repository's
built artefacts); until ``REID_MODEL_MANIFEST`` points to one, photo search answers 503
``REID_MODEL_UNAVAILABLE`` and search by an observation still works.

Pre-processing matches training and the workers (decision D-031, ``preprocess_photo``): the photo is decoded with its
EXIF orientation applied (a phone photo taken upright stays upright), stretched to the manifest's input shape
(``[batch, 3, height, width]``) with OpenCV area averaging when it shrinks and bilinear when it grows (the workers'
``resize_interpolation``; Pillow ``BOX`` / ``BILINEAR`` only when OpenCV is not installed), put in the manifest's
``color_order`` and normalised with its scale, mean and std. A manifest whose export parity check failed is refused.
A manifest with ``embedding_tta: hflip_mean`` averages the mirror image inside the graph. ``version`` (``<name>-<version>``) is what the workers
record with each observation, so searches compare only vectors of the same model. ``bands`` are the manifest's
calibrated ``likely_match`` / ``uncertain``.
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DIMENSION = 512

try:  # the workers' resize (decision D-031); Pillow is the fallback when OpenCV is not installed
    import cv2 as _cv2
except ImportError:  # pragma: no cover - depends on the installation
    _cv2 = None


class ReIdModelUnavailable(Exception):
    """No usable Re-ID model is configured on this server."""


@dataclass(frozen=True, slots=True)
class Thresholds:
    likely: float
    uncertain: float


def preprocess_photo(
    image_bytes: bytes,
    size: tuple[int, int],
    *,
    scale: float = 1 / 255,
    mean: Any = (0.485, 0.456, 0.406),
    std: Any = (0.229, 0.224, 0.225),
    color_order: str = "RGB",
    use_cv2: bool = True,
) -> Any:
    """Photo bytes to the model's ``(1, 3, height, width)`` float32 tensor; ``size`` is ``(width, height)``.

    Same steps as ``services/cv_inference`` ``PersonReIdOnnxEmbedder.preprocess`` (decision D-031): the whole photo is
    stretched to the input size (no letterbox, no crop), area averaging when it shrinks, bilinear when it grows."""
    import numpy as np
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            rgb = ImageOps.exif_transpose(image).convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise ValueError("The photo cannot be read as an image.") from error
    width, height = size
    shrinking = width * height < rgb.size[0] * rgb.size[1]
    if rgb.size == (width, height):
        array = np.asarray(rgb, dtype=np.uint8)
    elif use_cv2 and _cv2 is not None:
        interpolation = _cv2.INTER_AREA if shrinking else _cv2.INTER_LINEAR
        array = _cv2.resize(np.asarray(rgb, dtype=np.uint8), (width, height), interpolation=interpolation)
    else:
        array = np.asarray(rgb.resize((width, height), Image.Resampling.BOX if shrinking else Image.Resampling.BILINEAR))
    if str(color_order).upper() == "BGR":
        array = array[:, :, ::-1]
    normalised = (array.astype(np.float32) * float(scale) - np.asarray(mean, np.float32)) / np.asarray(std, np.float32)
    return np.ascontiguousarray(normalised.transpose(2, 0, 1)[None])


class OnnxReIdEmbedder:
    def __init__(self, manifest_path: str | Path) -> None:
        try:
            import numpy as np
            import onnxruntime as ort  # type: ignore[import-untyped]
        except ImportError as error:  # pragma: no cover - depends on the installation
            raise ReIdModelUnavailable("onnxruntime and numpy are needed for photo search.") from error
        path = Path(manifest_path)
        try:
            manifest: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ReIdModelUnavailable("The Re-ID model manifest cannot be read.") from error
        if manifest.get("task") != "person_reid":
            raise ReIdModelUnavailable("The manifest does not describe a Re-ID model.")
        if (manifest.get("export") or {}).get("parity_passed") is False:
            raise ReIdModelUnavailable("The Re-ID model failed its export parity check; it is not used.")
        model = path.parent / str(manifest.get("file", ""))
        try:
            data = model.read_bytes()
        except OSError as error:
            raise ReIdModelUnavailable("The Re-ID model file is missing.") from error
        if hashlib.sha256(data).hexdigest() != manifest.get("sha256"):
            raise ReIdModelUnavailable("The Re-ID model file does not match its manifest.")
        spec = manifest["input"]
        try:
            height, width = (int(v) for v in spec["shape"][-2:])
        except (KeyError, TypeError, ValueError) as error:
            raise ReIdModelUnavailable("The Re-ID manifest's input shape has no fixed height and width.") from error
        self._np = np
        self._session = ort.InferenceSession(data, providers=["CPUExecutionProvider"])
        self._input = str(spec["name"])
        self._size = (width, height)
        self._mean = np.asarray(spec.get("mean", [0.485, 0.456, 0.406]), np.float32)
        self._std = np.asarray(spec.get("std", [0.229, 0.224, 0.225]), np.float32)
        self._scale = float(spec.get("scale", 1 / 255))
        self._color_order = str(spec.get("color_order", "RGB")).upper()
        if self._color_order not in ("RGB", "BGR"):
            raise ReIdModelUnavailable("The Re-ID manifest's colour order must be RGB or BGR.")
        self.version = f"{manifest.get('name', 'reid')}-{manifest.get('version', '?')}"
        thresholds = manifest.get("thresholds", {})
        self.thresholds = Thresholds(
            float(thresholds.get("likely_match", 0.75)), float(thresholds.get("uncertain", 0.55))
        )
        if int(manifest["output"]["shape"][-1]) != DIMENSION:
            raise ReIdModelUnavailable(f"The Re-ID model must give {DIMENSION} numbers.")

    def embed(self, image_bytes: bytes) -> list[float]:
        np = self._np
        tensor = preprocess_photo(
            image_bytes, self._size, scale=self._scale, mean=self._mean, std=self._std, color_order=self._color_order
        )
        vector = np.asarray(self._session.run(None, {self._input: tensor})[0], dtype=np.float32).reshape(-1)
        if vector.shape[0] != DIMENSION or not np.isfinite(vector).all():
            raise ReIdModelUnavailable("The Re-ID model returned an unexpected result.")
        norm = float(np.linalg.norm(vector))
        return [float(v) for v in (vector / norm if norm > 0 else vector)]


_CACHE: dict[str, OnnxReIdEmbedder] = {}


def load_embedder(manifest_path: str | None) -> OnnxReIdEmbedder:
    if not manifest_path:
        raise ReIdModelUnavailable("No Re-ID model is configured (REID_MODEL_MANIFEST).")
    if manifest_path not in _CACHE:
        _CACHE[manifest_path] = OnnxReIdEmbedder(manifest_path)
    return _CACHE[manifest_path]
