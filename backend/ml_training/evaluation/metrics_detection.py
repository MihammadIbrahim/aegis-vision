"""Object-detection metrics computed from raw predictions, independent of any training library.

* ``average_precision``: COCO-style AP with 101-point interpolation at one IoU threshold.
* ``evaluate_detections``: per-class precision, recall, F1 (at the score threshold), AP@0.50 and
  AP@0.50:0.95, their means (mAP), plus the **false-positive rate per 1,000 negative frames** (images
  with no object of any class), which matters more for a security alert system than mAP alone.

Inputs are plain lists so the same code scores ``ultralytics`` ``.pt`` predictions, our own ONNX
decoder's predictions (parity check) and the unit tests.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

import numpy as np

IOU_RANGE = tuple(np.round(np.arange(0.5, 0.96, 0.05), 2).tolist())


@dataclass(frozen=True)
class Prediction:
    image_id: str
    label: str
    score: float
    box: tuple[float, float, float, float]  # x1, y1, x2, y2


@dataclass(frozen=True)
class GroundTruth:
    image_id: str
    label: str
    box: tuple[float, float, float, float]


def box_iou(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """IoU matrix between boxes ``a`` (N×4) and ``b`` (M×4)."""
    if a.size == 0 or b.size == 0:
        return np.zeros((a.shape[0], b.shape[0]), dtype=np.float64)
    lt = np.maximum(a[:, None, :2], b[None, :, :2])
    rb = np.minimum(a[:, None, 2:], b[None, :, 2:])
    wh = np.clip(rb - lt, 0, None)
    inter = wh[..., 0] * wh[..., 1]
    area_a = (a[:, 2] - a[:, 0]) * (a[:, 3] - a[:, 1])
    area_b = (b[:, 2] - b[:, 0]) * (b[:, 3] - b[:, 1])
    return inter / np.clip(area_a[:, None] + area_b[None, :] - inter, 1e-12, None)


def _match(predictions: Sequence[Prediction], truths: Sequence[GroundTruth], iou_threshold: float) -> tuple[np.ndarray, np.ndarray, int]:
    """Greedy matching by descending score, per image. Returns (scores, tp flags, total truths)."""
    by_image: dict[str, list[GroundTruth]] = {}
    for truth in truths:
        by_image.setdefault(truth.image_id, []).append(truth)
    ordered = sorted(predictions, key=lambda p: -p.score)
    scores = np.array([p.score for p in ordered], dtype=np.float64)
    tp = np.zeros(len(ordered), dtype=bool)
    used: dict[str, np.ndarray] = {}
    for index, pred in enumerate(ordered):
        candidates = by_image.get(pred.image_id, [])
        if not candidates:
            continue
        gt_boxes = np.array([t.box for t in candidates], dtype=np.float64)
        ious = box_iou(np.array([pred.box], dtype=np.float64), gt_boxes)[0]
        taken = used.setdefault(pred.image_id, np.zeros(len(candidates), dtype=bool))
        ious[taken] = -1.0
        best = int(np.argmax(ious))
        if ious[best] >= iou_threshold:
            tp[index] = True
            taken[best] = True
    return scores, tp, len(truths)


def average_precision(predictions: Sequence[Prediction], truths: Sequence[GroundTruth], iou_threshold: float = 0.5) -> float:
    """COCO AP: precision made monotonic, sampled at 101 recall points."""
    if not truths:
        return 0.0
    _, tp, total = _match(predictions, truths, iou_threshold)
    if tp.size == 0:
        return 0.0
    cum_tp = np.cumsum(tp)
    cum_fp = np.cumsum(~tp)
    recall = cum_tp / total
    precision = cum_tp / np.maximum(cum_tp + cum_fp, 1e-12)
    for i in range(len(precision) - 2, -1, -1):
        precision[i] = max(precision[i], precision[i + 1])
    recall_points = np.linspace(0, 1, 101)
    indices = np.searchsorted(recall, recall_points, side="left")
    sampled = np.array([precision[i] if i < len(precision) else 0.0 for i in indices])
    return float(sampled.mean())


def precision_recall_f1(predictions: Sequence[Prediction], truths: Sequence[GroundTruth], *, score_threshold: float, iou_threshold: float = 0.5) -> tuple[float, float, float]:
    kept = [p for p in predictions if p.score >= score_threshold]
    _, tp, total = _match(kept, truths, iou_threshold)
    true_positives = int(tp.sum())
    precision = true_positives / len(kept) if kept else 0.0
    recall = true_positives / total if total else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


@dataclass
class ClassMetrics:
    precision: float
    recall: float
    f1: float
    ap50: float
    ap50_95: float
    support: int


@dataclass
class DetectionReport:
    per_class: dict[str, ClassMetrics]
    map50: float
    map50_95: float
    score_threshold: float
    negative_images: int
    false_positive_images: int
    false_positives_per_1000_negative_frames: float
    extra: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "score_threshold": self.score_threshold,
            "mAP50": round(self.map50, 4),
            "mAP50_95": round(self.map50_95, 4),
            "per_class": {
                name: {
                    "precision": round(m.precision, 4),
                    "recall": round(m.recall, 4),
                    "f1": round(m.f1, 4),
                    "AP50": round(m.ap50, 4),
                    "AP50_95": round(m.ap50_95, 4),
                    "support": m.support,
                }
                for name, m in self.per_class.items()
            },
            "negative_images": self.negative_images,
            "false_positive_images": self.false_positive_images,
            "false_positives_per_1000_negative_frames": round(self.false_positives_per_1000_negative_frames, 2),
            **self.extra,
        }


def evaluate_detections(
    predictions: Sequence[Prediction],
    truths: Sequence[GroundTruth],
    *,
    class_names: Sequence[str],
    image_ids: Sequence[str],
    score_threshold: float = 0.25,
    class_thresholds: Mapping[str, float] | None = None,
) -> DetectionReport:
    """``image_ids`` must list every evaluated image, so images without any truth count as
    negatives (an FP on them is an alarm that a security team would have to investigate).
    ``class_thresholds`` (calibrated per class on val) override ``score_threshold`` for their class, exactly as the
    runtime applies them."""
    per_class: dict[str, ClassMetrics] = {}
    thresholds = {name: float((class_thresholds or {}).get(name, score_threshold)) for name in class_names}
    for name in class_names:
        preds = [p for p in predictions if p.label == name]
        gts = [t for t in truths if t.label == name]
        precision, recall, f1 = precision_recall_f1(preds, gts, score_threshold=thresholds[name])
        aps = [average_precision(preds, gts, iou) for iou in IOU_RANGE]
        per_class[name] = ClassMetrics(precision, recall, f1, aps[0], float(np.mean(aps)) if aps else 0.0, len(gts))
    present = [m for m in per_class.values() if m.support > 0]
    map50 = float(np.mean([m.ap50 for m in present])) if present else 0.0
    map50_95 = float(np.mean([m.ap50_95 for m in present])) if present else 0.0
    positive_images = {t.image_id for t in truths}
    negatives = [i for i in image_ids if i not in positive_images]
    fp_images = {
        p.image_id
        for p in predictions
        if p.score >= thresholds.get(p.label, score_threshold) and p.image_id not in positive_images
    }
    rate = 1000.0 * len(fp_images) / len(negatives) if negatives else 0.0
    extra = {f"threshold_{name}": value for name, value in thresholds.items()} if class_thresholds else {}
    return DetectionReport(per_class, map50, map50_95, score_threshold, len(negatives), len(fp_images), rate, extra)


THRESHOLD_CANDIDATES: tuple[float, ...] = tuple(np.round(np.arange(0.05, 0.96, 0.05), 2).tolist())


def best_threshold_by_f1(predictions: Sequence[Prediction], truths: Sequence[GroundTruth], *, label: str, candidates: Sequence[float] = THRESHOLD_CANDIDATES) -> tuple[float, float]:
    """The score threshold with the highest F1 for one class (chosen on the validation split)."""
    preds = [p for p in predictions if p.label == label]
    gts = [t for t in truths if t.label == label]
    best = (float(candidates[0]), -1.0)
    for threshold in candidates:
        f1 = precision_recall_f1(preds, gts, score_threshold=threshold)[2]
        if f1 > best[1]:
            best = (float(threshold), f1)
    return best


# --- Operating points under a false-alarm ceiling -----------------------------------------------------------------


@dataclass(frozen=True)
class ThresholdChoice:
    threshold: float
    precision: float
    recall: float
    f1: float
    fp_per_1000_negatives: float  # this class alone, on negative frames
    cap_met: bool


@dataclass
class ThresholdCalibration:
    """Per-class operating points and the combined false-alarm rate they give on negative frames (any class firing on
    a frame without any object is one false alarm, which is what a guard sees)."""

    per_class: dict[str, ThresholdChoice]
    max_fp_per_1000_negatives: float | None
    negative_images: int
    combined_fp_per_1000_negatives: float
    cap_met: bool
    notes: list[str] = field(default_factory=list)

    def thresholds(self) -> dict[str, float]:
        return {name: choice.threshold for name, choice in self.per_class.items()}

    def as_dict(self) -> dict[str, object]:
        return {
            "max_fp_per_1000_negatives": self.max_fp_per_1000_negatives,
            "negative_images": self.negative_images,
            "combined_fp_per_1000_negatives": round(self.combined_fp_per_1000_negatives, 2),
            "cap_met": self.cap_met,
            "per_class": {
                name: {
                    "threshold": c.threshold,
                    "precision": round(c.precision, 4),
                    "recall": round(c.recall, 4),
                    "f1": round(c.f1, 4),
                    "fp_per_1000_negatives": round(c.fp_per_1000_negatives, 2),
                    "cap_met": c.cap_met,
                }
                for name, c in self.per_class.items()
            },
            "notes": list(self.notes),
        }


def calibrate_thresholds(
    predictions: Sequence[Prediction],
    truths: Sequence[GroundTruth],
    *,
    class_names: Sequence[str],
    image_ids: Sequence[str],
    max_fp_per_1000_negatives: float | None = None,
    candidates: Sequence[float] = THRESHOLD_CANDIDATES,
) -> ThresholdCalibration:
    """Per-class score thresholds that maximise F1 **subject to a false-alarm ceiling** on negative frames.

    Only classes with ground truth in the split are calibrated (as in ``best_threshold_by_f1``). Without a cap the
    choice is exactly ``best_threshold_by_f1``'s (highest F1, lowest threshold on ties). With a cap:

    1. per class, the highest-F1 threshold whose own rate is ``<= cap`` (none feasible: the threshold with the lowest
       rate, then the higher F1; ``cap_met`` false);
    2. the classes fire on the same frames together, so while the **combined** rate (frames where any class fires)
       exceeds the cap, the class whose nearest higher threshold that lowers the combined rate costs the least F1 is
       raised to it (ties: the larger drop); when no higher threshold lowers it, ``cap_met`` is false.

    The cap uses the same definition as ``evaluate_detections`` (images without any ground truth)."""
    if max_fp_per_1000_negatives is not None and max_fp_per_1000_negatives < 0:
        raise ValueError("max_fp_per_1000_negatives must be >= 0")
    steps = sorted(float(c) for c in candidates)
    if not steps:
        raise ValueError("candidates must not be empty")
    positives = {t.image_id for t in truths}
    negatives = [i for i in image_ids if i not in positives]
    negative_set = set(negatives)
    scale = 1000.0 / len(negatives) if negatives else 0.0
    notes: list[str] = []
    cap = max_fp_per_1000_negatives
    if cap is not None and not negatives:
        notes.append("no negative frames in this split: the false-alarm cap cannot be measured and was not applied")
        cap = None

    table: dict[str, list[tuple[float, float, float, frozenset[str]]]] = {}  # class → per step (p, r, f1, fp frames)
    for name in class_names:
        gts = [t for t in truths if t.label == name]
        if not gts:
            continue  # a class absent from the split has no meaningful operating point
        preds = [p for p in predictions if p.label == name]
        rows = []
        for threshold in steps:
            precision, recall, f1 = precision_recall_f1(preds, gts, score_threshold=threshold)
            fp_frames = frozenset(p.image_id for p in preds if p.score >= threshold and p.image_id in negative_set)
            rows.append((precision, recall, f1, fp_frames))
        table[name] = rows

    def rate(frames: frozenset[str] | set[str]) -> float:
        return scale * len(frames)

    chosen: dict[str, int] = {}
    for name, rows in table.items():
        feasible = [i for i, row in enumerate(rows) if cap is None or rate(row[3]) <= cap + 1e-9]
        if feasible:
            chosen[name] = max(feasible, key=lambda i: (rows[i][2], -i))  # highest F1, lowest threshold on ties
        else:
            chosen[name] = min(range(len(rows)), key=lambda i: (rate(rows[i][3]), -rows[i][2], i))

    def combined(selection: Mapping[str, int]) -> set[str]:
        frames: set[str] = set()
        for name, index in selection.items():
            frames |= table[name][index][3]
        return frames

    if cap is not None:
        while rate(combined(chosen)) > cap + 1e-9:
            current = rate(combined(chosen))
            moves = []  # per class: the nearest higher threshold that lowers the combined rate, and its F1 cost
            for name, index in chosen.items():
                for target in range(index + 1, len(steps)):
                    lowered = current - rate(combined({**chosen, name: target}))
                    if lowered > 1e-12:
                        moves.append((table[name][index][2] - table[name][target][2], -lowered, name, target))
                        break
            if not moves:
                notes.append("no higher candidate threshold lowers the combined false-alarm rate: cap not reachable")
                break
            _cost, _gain, name, target = min(moves)  # cheapest in F1, then the largest drop, then by name
            chosen[name] = target

    per_class = {}
    for name, index in chosen.items():
        precision, recall, f1, frames = table[name][index]
        per_class[name] = ThresholdChoice(steps[index], precision, recall, f1, rate(frames), _within(rate(frames), max_fp_per_1000_negatives, cap))
    total = rate(combined(chosen))
    return ThresholdCalibration(
        per_class=per_class,
        max_fp_per_1000_negatives=max_fp_per_1000_negatives,
        negative_images=len(negatives),
        combined_fp_per_1000_negatives=total,
        cap_met=_within(total, max_fp_per_1000_negatives, cap),
        notes=notes,
    )


def _within(value: float, requested: float | None, applied: float | None) -> bool:
    """No cap asked for: met. A cap asked for but not measurable (no negative frames): not met."""
    if requested is None:
        return True
    return applied is not None and value <= applied + 1e-9
