"""Weapon detection with a model trained in ``ml_training`` (YOLO11 or RT-DETR via ultralytics) and
exported to ONNX with a manifest (pre-processing and decoding: ``ultralytics_onnx.py``).

Detections carry the model's class name (``handgun``, ``knife`` …). ``EventRules.class_map`` maps those labels to
the ``WEAPON`` alert type (HIGH priority in Core API). Per-class thresholds calibrated on the validation split
travel in the manifest (``score_<label>``, else ``score``) and are used unless the settings override them; the
rules apply the same values (``rule_thresholds``).
"""

from __future__ import annotations

from src.detectors.ultralytics_onnx import UltralyticsDecoder, UltralyticsOnnxDetector, letterbox, nms_per_class
from src.manifest import Task

__all__ = ["UltralyticsDecoder", "WeaponOnnxDetector", "letterbox", "nms_per_class"]


class WeaponOnnxDetector(UltralyticsOnnxDetector):
    """``Detector`` for weapons (manifest task ``weapon_detection``)."""

    task: Task = "weapon_detection"
    purpose = "Weapon detection"
