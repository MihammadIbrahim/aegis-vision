"""Weapon-detector evaluation with the project's own metrics, for a ``.pt`` (ultralytics) or an
exported ``.onnx`` + manifest (our NumPy decoder, as the runtime decodes it).

    python -m evaluation.evaluate_weapons --weights runs/weapon_yolo11m/weights/best.pt \
        --data datasets/weapons_yolo/data.yaml --split test --threshold 0.4
    python -m evaluation.evaluate_weapons --weights export/weapon_yolo11m/weapon_yolo11m.manifest.json \
        --data datasets/weapons_yolo/data.yaml --split test --threshold 0.4

Reports per class: precision, recall, F1 (at the threshold), AP@0.50, AP@0.50:0.95; mAP; the number
of negative images and the false-positive rate per 1,000 negative frames; and inference latency
(ms/frame, mean and p95, measured). ``--threshold auto`` picks the threshold with the best F1 on the
split being evaluated: use that on **val** only, then pass the value explicitly for **test**.

``--max-fp-per-1000 20`` makes ``auto`` maximise F1 **under a false-alarm ceiling**: at most 20 alarm frames per 1,000
frames without any weapon (phones, wallets, empty scenes), counting every class together
(``metrics_detection.calibrate_thresholds``). With a fixed threshold it only reports whether the ceiling holds.

Validate the thresholds on the exported graph before deploying (the runtime runs ONNX, not ultralytics):

    python -m evaluation.evaluate_weapons --weights export/weapon_yolo11m/weapon_yolo11m.manifest.json \
        --data datasets/weapons_yolo/data.yaml --split val --threshold auto --max-fp-per-1000 20 \
        --providers CUDAExecutionProvider,CPUExecutionProvider
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import yaml

from data_utils.weapon_dataset import read_yolo_split
from evaluation.metrics_detection import GroundTruth, Prediction, best_threshold_by_f1, calibrate_thresholds, evaluate_detections

RAW_SCORE = 0.001  # keep everything for AP; thresholds are applied by the metrics


def _ground_truth(data_yaml: Path, split: str) -> tuple[list[GroundTruth], list[str], list[Path], list[str]]:
    root = data_yaml.parent
    items = read_yolo_split(root, split)  # type: ignore[arg-type]
    data = yaml.safe_load(data_yaml.read_text(encoding="utf-8"))
    names = list(data["names"].values()) if isinstance(data["names"], dict) else list(data["names"])
    truths = [GroundTruth(item.path.name, box.label, (box.x1, box.y1, box.x2, box.y2)) for item in items for box in item.boxes]
    return truths, [item.path.name for item in items], [item.path for item in items], names


def predict_pt(weights: Path, images: Sequence[Path], *, nms_iou: float, device: Any, imgsz: int | None) -> tuple[list[Prediction], list[float]]:
    from ultralytics import RTDETR, YOLO

    model = RTDETR(str(weights)) if weights.name.lower().startswith("rtdetr") else YOLO(str(weights))
    predictions, latencies = [], []
    kwargs: dict[str, Any] = {"conf": RAW_SCORE, "iou": nms_iou, "device": device, "verbose": False, "max_det": 300}
    if imgsz:
        kwargs["imgsz"] = imgsz
    for path in images:
        started = time.perf_counter()
        result = model.predict(str(path), **kwargs)[0]
        latencies.append((time.perf_counter() - started) * 1000)
        names = result.names
        for box, score, cls in zip(result.boxes.xyxy.cpu().numpy(), result.boxes.conf.cpu().numpy(), result.boxes.cls.cpu().numpy(), strict=True):
            predictions.append(Prediction(path.name, names[int(cls)], float(score), tuple(map(float, box))))  # type: ignore[arg-type]
    return predictions, latencies


def predict_onnx(manifest_path: Path, images: Sequence[Path], *, nms_iou: float, providers: list[str] | None) -> tuple[list[Prediction], list[float]]:
    from export.onnx_detect import OnnxDetector

    detector = OnnxDetector(manifest_path, score_threshold=RAW_SCORE, nms_iou=nms_iou, providers=providers)
    predictions, latencies = [], []
    for path in images:
        image = cv2.imread(str(path))
        if image is None:
            continue
        started = time.perf_counter()
        boxes = detector.detect(image)
        latencies.append((time.perf_counter() - started) * 1000)
        predictions += [Prediction(path.name, b.label, b.score, (b.x1, b.y1, b.x2, b.y2)) for b in boxes]
    return predictions, latencies


def evaluate_weights(
    weights: Path,
    data_yaml: Path,
    *,
    split: str,
    score_threshold: float | None,
    nms_iou: float = 0.6,
    device: Any = "cpu",
    imgsz: int | None = None,
    providers: list[str] | None = None,
    class_thresholds: dict[str, float] | None = None,
    max_fp_per_1000_negatives: float | None = None,
) -> dict[str, Any]:
    """Scores one split. ``score_threshold=None`` (val only) picks a threshold per class by F1 — only for classes that
    have ground truth in the split — plus their mean as the single fallback; ``class_thresholds`` applies calibrated
    per-class operating points (the runtime's behaviour) when scoring test.

    ``max_fp_per_1000_negatives`` (default off): with ``score_threshold=None`` the per-class choice maximises F1 under
    that false-alarm ceiling (``calibrate_thresholds``); in every case the report gains ``fp_cap`` saying whether the
    measured rate on this split respects it."""
    truths, image_ids, paths, names = _ground_truth(data_yaml, split)
    if weights.suffix == ".json":
        predictions, latencies = predict_onnx(weights, paths, nms_iou=nms_iou, providers=providers)
    else:
        predictions, latencies = predict_pt(weights, paths, nms_iou=nms_iou, device=device, imgsz=imgsz)
    chosen = score_threshold
    per_class_best: dict[str, tuple[float, float]] = {}
    calibration = None
    if chosen is None and max_fp_per_1000_negatives is None:
        for name in names:
            if any(t.label == name for t in truths):  # a class absent from the split has no meaningful best threshold
                per_class_best[name] = best_threshold_by_f1(predictions, truths, label=name)
        chosen = float(np.mean([t for t, _ in per_class_best.values()])) if per_class_best else 0.25
        class_thresholds = {name: t for name, (t, _) in per_class_best.items()}
    elif chosen is None:
        calibration = calibrate_thresholds(
            predictions, truths, class_names=names, image_ids=image_ids, max_fp_per_1000_negatives=max_fp_per_1000_negatives
        )
        per_class_best = {name: (c.threshold, c.f1) for name, c in calibration.per_class.items()}
        chosen = float(np.mean([t for t, _ in per_class_best.values()])) if per_class_best else 0.25
        class_thresholds = calibration.thresholds()
    report = evaluate_detections(
        predictions, truths, class_names=names, image_ids=image_ids, score_threshold=chosen, class_thresholds=class_thresholds
    )
    out = report.as_dict()
    out.update(
        {
            "split": split,
            "images": len(image_ids),
            "weights": str(weights),
            "chosen_threshold": round(chosen, 4),
            "per_class_best_threshold": {k: {"threshold": t, "f1": round(f, 4)} for k, (t, f) in per_class_best.items()},
            "class_thresholds": dict(class_thresholds or {}),
            "latency_ms_mean": round(float(np.mean(latencies)), 2) if latencies else None,
            "latency_ms_p95": round(float(np.percentile(latencies, 95)), 2) if latencies else None,
        }
    )
    if max_fp_per_1000_negatives is not None:
        measured = float(report.false_positives_per_1000_negative_frames)
        out["fp_cap"] = {
            "max_fp_per_1000_negatives": float(max_fp_per_1000_negatives),
            "measured_fp_per_1000_negatives": round(measured, 2),
            "negative_images": report.negative_images,
            # measured with the fallback threshold for classes absent from the split too, i.e. what the runtime does
            "cap_met": report.negative_images > 0 and measured <= float(max_fp_per_1000_negatives) + 1e-9,
            "calibration": calibration.as_dict() if calibration is not None else None,
        }
        if calibration is not None:
            for name, c in calibration.per_class.items():
                out["per_class_best_threshold"][name].update({"fp_per_1000_negatives": round(c.fp_per_1000_negatives, 2), "cap_met": c.cap_met})
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--weights", type=Path, required=True, help="best.pt, or <name>.manifest.json next to the ONNX file")
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--split", default="test", choices=["train", "val", "test"])
    parser.add_argument("--threshold", default="auto", help="score threshold, or auto (val only)")
    parser.add_argument("--class-thresholds", type=json.loads, default=None, help='per-class thresholds from val, e.g. \'{"handgun": 0.4, "knife": 0.35}\'')
    parser.add_argument("--nms-iou", type=float, default=0.6)
    parser.add_argument("--device", default="cpu")
    parser.add_argument("--imgsz", type=int)
    parser.add_argument("--max-fp-per-1000", type=float, default=None, help="false-alarm ceiling per 1,000 negative frames (auto thresholds respect it; fixed ones are checked)")
    parser.add_argument("--providers", default=None, help="ONNX Runtime providers for a manifest, comma-separated (default CPUExecutionProvider)")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    threshold = None if args.threshold == "auto" else float(args.threshold)
    if threshold is None and args.split == "test":
        print("refusing: choose the threshold on val (--split val --threshold auto), then pass it for test", file=sys.stderr)
        return 2
    providers = [p.strip() for p in args.providers.split(",") if p.strip()] if args.providers else None
    report = evaluate_weights(
        args.weights,
        args.data,
        split=args.split,
        score_threshold=threshold,
        nms_iou=args.nms_iou,
        device=args.device,
        imgsz=args.imgsz,
        providers=providers,
        class_thresholds=args.class_thresholds,
        max_fp_per_1000_negatives=args.max_fp_per_1000,
    )
    text = json.dumps(report, indent=2)
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
