"""Export a trained model to ONNX with a manifest, for ``services/cv_inference/weights/``.

    python -m export.export_to_onnx weapon --checkpoint experiments/runs/weapon_yolo11m/weights/best.pt \
        --out export/weapon_yolo11m --name weapon-yolo11m --version 1.0.0
    python -m export.export_to_onnx fight  --checkpoint experiments/runs/fight_swin3d_t/best.pt --out export/fight_swin3d_t --name fight-swin3d-t --version 1.0.0
    python -m export.export_to_onnx human  --checkpoint experiments/runs/human_yolo11n/weights/best.pt \
        --out export/human-yolo11n --name human-yolo11n --version 1.0.0 --imgsz 640
    python -m export.export_to_onnx reid   --checkpoint experiments/runs/reid_r50ibn_market_msmt/best.pt \
        --out export/reid-r50ibn --name reid-r50ibn --version 1.0.0

Face recognition (decisions D-030, D-031) packages **pretrained** ONNX models instead (no training here): a
face-embedding model (EdgeFace, AdaFace or ArcFace, 112 × 112 aligned faces) and the YuNet face detector
(``face_detection_yunet_2023mar.onnx``, OpenCV Zoo, MIT). The file is checked (ONNX checker, input/output layout),
copied, hashed and run once with ONNX Runtime; the licence and the match threshold must be given explicitly:

    python -m export.export_to_onnx face --checkpoint edgeface_s.onnx --out export/face --name face-edgeface-s \
        --version 1.0.0 --architecture "EdgeFace-S" --license "<the model's licence>" --match-threshold 0.45
    python -m export.export_to_onnx face-detector --checkpoint face_detection_yunet_2023mar.onnx \
        --out export/face --name face-detection-yunet --version 2023mar --license MIT --score-threshold 0.9

Every export: opset 17, a dynamic ``batch`` axis, fixed spatial / temporal shape, ``onnxsim``
simplification, and a numerical parity check of the PyTorch model against ONNX Runtime on random
inputs at batch 1 and 2 (``max |torch − onnx| < tolerance``, default 1e-4). The manifest
(``<name>.manifest.json``) records the input normalisation, output format, class labels, calibrated
thresholds, dataset, training commit/date, test metrics and the parity result. ``metrics_test.json``
and ``summary.json`` are read from the checkpoint's run directory when present.
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import onnx
import torch

from data_utils.common import git_commit, load_json, sha256_of, utc_now
from data_utils.reid_datasets import IMAGENET_MEAN, IMAGENET_STD
from data_utils.video_clips import KINETICS_MEAN, KINETICS_STD
from export.manifest import ExportInfo, InputSpec, ModelManifest, OutputSpec

logger = logging.getLogger("export")
OPSET = 17


class ExportError(RuntimeError):
    pass


# --- Shared steps ----------------------------------------------------------------------------------------------------


def simplify(path: Path) -> bool:
    import onnxsim

    model = onnx.load(str(path))
    simplified, ok = onnxsim.simplify(model)
    if ok:
        onnx.save(simplified, str(path))
    return bool(ok)


def rename_batch_dim(path: Path, input_name: str) -> None:
    """The TorchScript exporter sometimes names the dynamic axis ``unk__N``; call it ``batch``."""
    model = onnx.load(str(path))
    for value in list(model.graph.input) + list(model.graph.output):
        dims = value.type.tensor_type.shape.dim
        if dims and (dims[0].dim_param or dims[0].dim_value == 0):
            dims[0].dim_param = "batch"
    onnx.save(model, str(path))


def parity(path: Path, input_name: str, reference: Any, sample_shape: Sequence[int], *, batches: Sequence[int] = (1, 2), seed: int = 0) -> float:
    """Max absolute difference between ``reference(tensor)`` (NumPy) and ONNX Runtime, over batches."""
    import onnxruntime as ort

    session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    worst = 0.0
    generator = torch.Generator().manual_seed(seed)
    for batch in batches:
        x = torch.rand((batch, *sample_shape), generator=generator)
        expected = np.asarray(reference(x), dtype=np.float32)
        got = np.asarray(session.run(None, {input_name: x.numpy()})[0], dtype=np.float32)
        if expected.shape != got.shape:
            raise ExportError(f"parity: shapes differ {expected.shape} vs {got.shape}")
        worst = max(worst, float(np.abs(expected - got).max()))
    return worst


def torch_export(module: torch.nn.Module, sample: torch.Tensor, path: Path, *, input_name: str, output_name: str) -> None:
    module.eval()
    torch.onnx.export(
        module,
        (sample,),
        str(path),
        input_names=[input_name],
        output_names=[output_name],
        opset_version=OPSET,
        dynamic_axes={input_name: {0: "batch"}, output_name: {0: "batch"}},
        dynamo=False,
    )
    onnx.checker.check_model(str(path))


def run_dir_metrics(checkpoint: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """(metrics_test.json, summary.json) from the run directory, if present."""
    candidates = [checkpoint.parent, checkpoint.parent.parent]
    metrics, summary = {}, {}
    for folder in candidates:
        if not metrics and (folder / "metrics_test.json").is_file():
            metrics = load_json(folder / "metrics_test.json")
        if not summary and (folder / "summary.json").is_file():
            summary = load_json(folder / "summary.json")
    return metrics, summary


def calibrated_class_thresholds(metrics: dict[str, Any], summary: dict[str, Any]) -> dict[str, float]:
    """Per-class score thresholds chosen on **val**: ``summary.json``'s ``class_thresholds`` (or its ``val`` report),
    else whatever ``metrics_test.json`` carried. Empty when the run used one fixed threshold."""
    for source in (summary.get("class_thresholds"), (summary.get("val") or {}).get("per_class_best_threshold"), metrics.get("class_thresholds"), metrics.get("per_class_best_threshold")):
        if source:
            return {label: float(entry["threshold"] if isinstance(entry, dict) else entry) for label, entry in source.items()}
    return {}


def write_manifest(out_dir: Path, onnx_path: Path, *, manifest: ModelManifest) -> Path:
    target = out_dir / f"{onnx_path.stem}.manifest.json"
    manifest.save(target)
    return target


def framework_string(extra: str = "") -> str:
    import torchvision

    base = f"torch {torch.__version__}, torchvision {torchvision.__version__}, onnx {onnx.__version__}"
    return f"{base}, {extra}" if extra else base


# --- Weapon / human detectors (ultralytics) ------------------------------------------------------------------------------


def export_detector(args: argparse.Namespace) -> Path:
    from ultralytics import RTDETR, YOLO

    checkpoint = args.checkpoint.resolve()
    is_rtdetr = checkpoint.name.lower().startswith("rtdetr") or args.architecture.lower().startswith("rtdetr")
    model = RTDETR(str(checkpoint)) if is_rtdetr else YOLO(str(checkpoint))
    imgsz = int(args.imgsz or (model.overrides.get("imgsz") if hasattr(model, "overrides") else None) or 640)
    names = [model.names[i] for i in sorted(model.names)]
    exported = Path(model.export(format="onnx", imgsz=imgsz, opset=OPSET, dynamic=True, simplify=False, half=False, verbose=False))
    onnx_path = args.out / f"{args.name}.onnx"
    args.out.mkdir(parents=True, exist_ok=True)
    shutil.move(str(exported), onnx_path)
    simplified = simplify(onnx_path) if not args.no_simplify else False
    graph = onnx.load(str(onnx_path))
    input_name, output_name = graph.graph.input[0].name, graph.graph.output[0].name
    # Parity against the fused PyTorch model (ultralytics fuses Conv+BN for export).
    torch_model = model.model.float().eval()
    if hasattr(torch_model, "fuse"):
        torch_model.fuse()

    def reference(x: torch.Tensor) -> np.ndarray:
        with torch.no_grad():
            out = torch_model(x)
        return (out[0] if isinstance(out, (tuple, list)) else out).numpy()

    diff = parity(onnx_path, input_name, reference, (3, imgsz, imgsz))
    metrics, summary = run_dir_metrics(checkpoint)
    thresholds = {"nms_iou": float(summary.get("nms_iou", 0.6))}
    if summary.get("chosen_score_threshold") is not None:
        thresholds["score"] = float(summary["chosen_score_threshold"])
    for label, value in calibrated_class_thresholds(metrics, summary).items():
        thresholds[f"score_{label}"] = value
    manifest = ModelManifest(
        name=args.name,
        version=args.version,
        task="weapon_detection" if args.task == "weapon" else "human_detection",
        architecture=args.architecture or ("RT-DETR" if is_rtdetr else f"YOLO ({checkpoint.stem})"),
        framework=framework_string(f"ultralytics {__import__('ultralytics').__version__}"),
        file=onnx_path.name,
        sha256=sha256_of(onnx_path),
        size_bytes=onnx_path.stat().st_size,
        input=InputSpec(name=input_name, shape=["batch", 3, imgsz, imgsz], layout="NCHW", color_order="RGB", scale=1 / 255, mean=[0, 0, 0], std=[1, 1, 1], letterbox_pad_value=114),
        output=OutputSpec(name=output_name, shape=["batch", 4 + len(names), "queries" if is_rtdetr else "anchors"] if not is_rtdetr else ["batch", "queries", 4 + len(names)], format="ultralytics-rtdetr-v1" if is_rtdetr else "ultralytics-detect-v1", box_format="xywh-normalized" if is_rtdetr else "xywh-pixels"),
        class_labels=names,
        thresholds=thresholds,
        dataset={"data_yaml": summary.get("data"), "notes": args.dataset_notes},
        training={"commit": summary.get("git_commit") or git_commit(), "finished_at": summary.get("finished_at"), "run_dir": summary.get("run_dir"), "config": summary.get("config_path"), "checkpoint": str(checkpoint)},
        metrics=metrics,
        export=ExportInfo(opset=OPSET, dynamic_batch=True, simplified=simplified, parity_max_abs_diff=diff, parity_tolerance=args.tolerance, parity_passed=diff < args.tolerance, exported_at=utc_now(), exporter="export.export_to_onnx (ultralytics export + onnxsim)"),
        license="AGPL-3.0 (ultralytics; an Ultralytics Enterprise licence is needed for commercial use). Dataset licences: see datasets/README.md",
        notes=args.notes,
    )
    write_manifest(args.out, onnx_path, manifest=manifest)
    return onnx_path


# --- Fight / violence clip classifier -------------------------------------------------------------------------------------


def export_fight(args: argparse.Namespace) -> Path:
    from evaluation.evaluate_violence import load_fight_checkpoint
    from models.fight_models import FightOnnxWrapper, export_friendly_swin

    checkpoint = args.checkpoint.resolve()
    model, spec, config = load_fight_checkpoint(checkpoint, torch.device("cpu"))
    wrapper = FightOnnxWrapper(model).eval()
    sample = torch.rand(1, 3, spec.clip_len, spec.size, spec.size)
    args.out.mkdir(parents=True, exist_ok=True)
    onnx_path = args.out / f"{args.name}.onnx"
    with export_friendly_swin():
        torch_export(wrapper, sample, onnx_path, input_name="clips", output_name="probabilities")
    rename_batch_dim(onnx_path, "clips")
    simplified = simplify(onnx_path) if not args.no_simplify else False

    def reference(x: torch.Tensor) -> np.ndarray:
        with torch.no_grad():
            return wrapper(x).numpy()

    diff = parity(onnx_path, "clips", reference, (3, spec.clip_len, spec.size, spec.size))
    metrics, summary = run_dir_metrics(checkpoint)
    threshold = summary.get("chosen_threshold", metrics.get("threshold", 0.5))
    manifest = ModelManifest(
        name=args.name,
        version=args.version,
        task="violence_classification",
        architecture=args.architecture or f"{model.spec.backbone} (torchvision, Kinetics-400 pre-trained)",
        framework=framework_string(),
        file=onnx_path.name,
        sha256=sha256_of(onnx_path),
        size_bytes=onnx_path.stat().st_size,
        input=InputSpec(
            name="clips",
            shape=["batch", 3, spec.clip_len, spec.size, spec.size],
            layout="NCTHW",
            color_order="RGB",
            scale=1 / 255,
            mean=list(KINETICS_MEAN),
            std=list(KINETICS_STD),
            clip_len=spec.clip_len,
            target_fps=spec.target_fps,
            resize_short=spec.resize_short if spec.resize_mode == "center_crop" else None,
            crop=spec.size,
            resize_mode="letterbox" if spec.resize_mode == "letterbox" else "short_side_center_crop",
        ),
        output=OutputSpec(name="probabilities", shape=["batch", 2], format="softmax-probabilities"),
        class_labels=["normal", "violence"],
        thresholds={"violence_probability": float(threshold)},
        dataset={"sources": config.get("data"), "videos_per_split": summary.get("videos_per_split"), "notes": args.dataset_notes},
        training={"commit": summary.get("git_commit") or git_commit(), "finished_at": summary.get("finished_at"), "run_dir": summary.get("run_dir"), "config": summary.get("config_path"), "best_epoch": summary.get("best_epoch"), "compute": summary.get("compute"), "checkpoint": str(checkpoint)},
        metrics=metrics,
        export=ExportInfo(opset=OPSET, dynamic_batch=True, simplified=simplified, parity_max_abs_diff=diff, parity_tolerance=args.tolerance, parity_passed=diff < args.tolerance, exported_at=utc_now(), exporter="export.export_to_onnx (torch.onnx + onnxsim)"),
        license="Model code BSD-3-Clause (torchvision); Kinetics-400 pre-training weights per torchvision. Dataset licences: see datasets/README.md",
        notes=args.notes,
    )
    write_manifest(args.out, onnx_path, manifest=manifest)
    return onnx_path


# --- Re-ID embedder ------------------------------------------------------------------------------------------------------------


def export_reid(args: argparse.Namespace) -> Path:
    from evaluation.evaluate_reid import load_reid_checkpoint
    from models.reid_models import ReidOnnxWrapper

    checkpoint = args.checkpoint.resolve()
    model, config = load_reid_checkpoint(checkpoint, torch.device("cpu"))
    # The bands were calibrated with the eval config's flip TTA: bake the same into the graph (see ReidOnnxWrapper).
    flip_mean = bool((config.get("eval") or {}).get("flip_tta", True))
    wrapper = ReidOnnxWrapper(model, flip_mean=flip_mean).eval()
    height, width = model.spec.height, model.spec.width
    args.out.mkdir(parents=True, exist_ok=True)
    onnx_path = args.out / f"{args.name}.onnx"
    torch_export(wrapper, torch.rand(1, 3, height, width), onnx_path, input_name="images", output_name="embeddings")
    rename_batch_dim(onnx_path, "images")
    simplified = simplify(onnx_path) if not args.no_simplify else False

    def reference(x: torch.Tensor) -> np.ndarray:
        with torch.no_grad():
            return wrapper(x).numpy()

    diff = parity(onnx_path, "images", reference, (3, height, width))
    metrics, summary = run_dir_metrics(checkpoint)
    bands = metrics.get("bands") or summary.get("bands_from_val") or {}
    calibration = metrics.get("calibration") or {}
    thresholds = {
        "likely_match": float(bands.get("likely_match", calibration.get("likely_threshold", 0.75))),
        "uncertain": float(bands.get("uncertain", calibration.get("uncertain_threshold", 0.55))),
    }
    manifest = ModelManifest(
        name=args.name,
        version=args.version,
        task="person_reid",
        architecture=args.architecture or f"{model.spec.backbone} + BNNeck ({model.embed_dim}-D)",
        framework=framework_string(),
        file=onnx_path.name,
        sha256=sha256_of(onnx_path),
        size_bytes=onnx_path.stat().st_size,
        input=InputSpec(name="images", shape=["batch", 3, height, width], layout="NCHW", color_order="RGB", scale=1 / 255, mean=list(IMAGENET_MEAN), std=list(IMAGENET_STD)),
        output=OutputSpec(name="embeddings", shape=["batch", model.embed_dim], format="l2-normalized-embedding"),
        class_labels=[],
        thresholds=thresholds,
        dataset={"root": config.get("data", {}).get("root"), "layout": config.get("data", {}).get("layout"), "summary": summary.get("data"), "notes": args.dataset_notes},
        training={"commit": summary.get("git_commit") or git_commit(), "finished_at": summary.get("finished_at"), "run_dir": summary.get("run_dir"), "config": summary.get("config_path"), "best_epoch": summary.get("best_epoch"), "compute": summary.get("compute"), "checkpoint": str(checkpoint)},
        metrics=metrics,
        export=ExportInfo(opset=OPSET, dynamic_batch=True, simplified=simplified, parity_max_abs_diff=diff, parity_tolerance=args.tolerance, parity_passed=diff < args.tolerance, exported_at=utc_now(), exporter="export.export_to_onnx (torch.onnx + onnxsim)"),
        license="OSNet: architecture from Zhou et al. 2019 (MIT in torchreid), trained here; ResNet50-IBN: torchvision ImageNet weights (BSD-3-Clause). Dataset licences: see datasets/README.md",
        notes=args.notes,
        embedding_tta="hflip_mean" if flip_mean else "none",
    )
    write_manifest(args.out, onnx_path, manifest=manifest)
    return onnx_path


# --- Pretrained face models (packaged, not trained) -------------------------------------------------------------------

YUNET_OUTPUTS = tuple(f"{head}_{stride}" for stride in (8, 16, 32) for head in ("cls", "obj", "bbox", "kps"))


def _onnx_io(path: Path) -> tuple[onnx.ModelProto, list[tuple[str, list[int | str]]], list[tuple[str, list[int | str]]]]:
    model = onnx.load(str(path))
    onnx.checker.check_model(model)
    initializers = {i.name for i in model.graph.initializer}

    def dims(value: Any) -> list[int | str]:
        return [d.dim_value if d.HasField("dim_value") else (d.dim_param or "dynamic") for d in value.type.tensor_type.shape.dim]

    inputs = [(v.name, dims(v)) for v in model.graph.input if v.name not in initializers]
    outputs = [(v.name, dims(v)) for v in model.graph.output]
    return model, inputs, outputs


def _packaged(args: argparse.Namespace) -> Path:
    if not args.license or not args.license.strip():
        raise ExportError("--license is required: state the pretrained model's licence (and check it allows this use).")
    source = Path(args.checkpoint)
    if not source.is_file():
        raise ExportError(f"{source} not found")
    args.out.mkdir(parents=True, exist_ok=True)
    target = args.out / f"{args.name}.onnx"
    if source.resolve() != target.resolve():
        shutil.copyfile(source, target)
    return target


def _run_once(path: Path, input_name: str, shape: Sequence[int]) -> list[np.ndarray]:
    import onnxruntime as ort

    session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    sample = np.random.default_rng(0).uniform(0, 1, size=tuple(shape)).astype(np.float32)
    return [np.asarray(o) for o in session.run(None, {input_name: sample})]


def _packaged_export_info(model: onnx.ModelProto, dynamic_batch: bool, tolerance: float) -> ExportInfo:
    opset = next((o.version for o in model.opset_import if o.domain in ("", "ai.onnx")), OPSET)
    return ExportInfo(opset=int(opset), dynamic_batch=dynamic_batch, simplified=False, parity_max_abs_diff=0.0,
                      parity_tolerance=tolerance, parity_passed=True, exported_at=utc_now(),
                      exporter="export.export_to_onnx (pretrained ONNX packaged: checked, hashed, run once)")  # fmt: skip


def package_face_embedding(args: argparse.Namespace) -> Path:
    """A pretrained face-embedding ONNX → ``<name>.onnx`` + manifest (task ``face_embedding``)."""
    if args.match_threshold is None or not -1.0 < args.match_threshold < 1.0:
        raise ExportError("--match-threshold (cosine, e.g. 0.3–0.6) is required: calibrate it on member photos.")
    target = _packaged(args)
    model, inputs, outputs = _onnx_io(target)
    if len(inputs) != 1 or len(outputs) < 1:
        raise ExportError(f"expected one image input and an embedding output, got {inputs} → {outputs}")
    (input_name, shape), (output_name, _) = inputs[0], outputs[0]
    if len(shape) != 4 or shape[1] != 3 or not all(isinstance(v, int) and v > 0 for v in shape[2:]):
        raise ExportError(f"the input must be [batch, 3, height, width] with a fixed size, got {shape}")
    height, width = int(shape[2]), int(shape[3])
    dynamic = not isinstance(shape[0], int) or shape[0] == 0
    result = _run_once(target, input_name, (2 if dynamic else int(shape[0]), 3, height, width))[0]
    dimension = int(result.shape[-1])
    if result.ndim != 2 or not np.isfinite(result).all() or (np.linalg.norm(result, axis=1) == 0).any():
        raise ExportError(f"the model's output {result.shape} is not a usable embedding")
    manifest = ModelManifest(
        name=args.name,
        version=args.version,
        task="face_embedding",
        architecture=args.architecture or "pretrained face embedding",
        framework=framework_string("pretrained ONNX"),
        file=target.name,
        sha256=sha256_of(target),
        size_bytes=target.stat().st_size,
        input=InputSpec(name=input_name, shape=["batch", 3, height, width], layout="NCHW", color_order=args.color_order,
                        scale=1 / 255, mean=[0.5, 0.5, 0.5], std=[0.5, 0.5, 0.5]),  # fmt: skip
        output=OutputSpec(name=output_name, shape=["batch", dimension], format="l2-normalized-embedding"),
        class_labels=[],
        thresholds={"match": float(args.match_threshold)},
        dataset={"notes": args.dataset_notes or "pretrained by its publisher; not trained in this project"},
        training={"commit": git_commit(), "finished_at": None, "source": str(args.checkpoint), "source_url": args.source_url},
        metrics={},
        export=_packaged_export_info(model, dynamic, args.tolerance),
        license=args.license.strip(),
        notes=args.notes or "Faces must be aligned on five landmarks to the ArcFace 112 × 112 template (cv_inference does it).",
    )
    write_manifest(args.out, target, manifest=manifest)
    return target


def package_face_detector(args: argparse.Namespace) -> Path:
    """The YuNet face detector ONNX → ``<name>.onnx`` + manifest (task ``face_detection``, format ``yunet-v2``)."""
    if not 0.0 < args.score_threshold < 1.0:
        raise ExportError("--score-threshold must be in (0, 1)")
    target = _packaged(args)
    model, inputs, outputs = _onnx_io(target)
    names = [name for name, _ in outputs]
    missing = [n for n in YUNET_OUTPUTS if n not in names]
    if len(inputs) != 1 or missing:
        raise ExportError(f"not a YuNet 2023mar model: inputs {inputs}, missing outputs {missing}")
    input_name, shape = inputs[0]
    fixed = [int(v) if isinstance(v, int) and v > 0 else None for v in shape[2:]]
    sample = (1, 3, fixed[0] or 640, fixed[1] or 640)
    produced = dict(zip(names, _run_once(target, input_name, sample), strict=True))
    if any(not np.isfinite(produced[n]).all() for n in YUNET_OUTPUTS):
        raise ExportError("the face detector produced non-finite values")
    manifest = ModelManifest(
        name=args.name,
        version=args.version,
        task="face_detection",
        architecture=args.architecture or "YuNet (OpenCV Zoo face_detection_yunet_2023mar)",
        framework=framework_string("pretrained ONNX"),
        file=target.name,
        sha256=sha256_of(target),
        size_bytes=target.stat().st_size,
        input=InputSpec(name=input_name, shape=[1, 3, fixed[0] or "height", fixed[1] or "width"], layout="NCHW",
                        color_order="BGR", scale=1.0, mean=[0.0, 0.0, 0.0], std=[1.0, 1.0, 1.0]),  # fmt: skip
        output=OutputSpec(name="cls_8", shape=list(dict(outputs)["cls_8"]), format="yunet-v2"),
        class_labels=["face"],
        thresholds={"score": float(args.score_threshold), "nms_iou": 0.3},
        dataset={"notes": args.dataset_notes or "pretrained by OpenCV Zoo (WIDER FACE); not trained in this project"},
        training={"commit": git_commit(), "finished_at": None, "source": str(args.checkpoint), "source_url": args.source_url},
        metrics={},
        export=_packaged_export_info(model, False, args.tolerance),
        license=args.license.strip(),
        notes=args.notes,
    )
    write_manifest(args.out, target, manifest=manifest)
    return target


# --- CLI -----------------------------------------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("task", choices=["weapon", "human", "fight", "reid", "face", "face-detector"])
    parser.add_argument("--checkpoint", type=Path, required=True, help="face / face-detector: the pretrained ONNX file")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--name", required=True, help="file stem and manifest name, e.g. weapon-yolo11m")
    parser.add_argument("--version", required=True)
    parser.add_argument("--architecture", default="")
    parser.add_argument("--imgsz", type=int, help="detectors: export size (default: the training size)")
    parser.add_argument("--tolerance", type=float, default=1e-4)
    parser.add_argument("--no-simplify", action="store_true")
    parser.add_argument("--dataset-notes", default="")
    parser.add_argument("--notes", default="")
    parser.add_argument("--allow-parity-failure", action="store_true")
    parser.add_argument("--license", default="", help="face / face-detector: the pretrained model's licence (required)")
    parser.add_argument("--source-url", default=None, help="face / face-detector: where the file was downloaded from")
    parser.add_argument("--match-threshold", type=float, help="face: cosine similarity for KNOWN (required)")
    parser.add_argument("--color-order", choices=["RGB", "BGR"], default="RGB", help="face: AdaFace expects BGR")
    parser.add_argument("--score-threshold", type=float, default=0.9, help="face-detector: OpenCV's default 0.9")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    exporter = {
        "weapon": export_detector,
        "human": export_detector,
        "fight": export_fight,
        "reid": export_reid,
        "face": package_face_embedding,
        "face-detector": package_face_detector,
    }[args.task]
    onnx_path = exporter(args)
    manifest = ModelManifest.load(args.out / f"{args.name}.manifest.json")
    print(json.dumps({"onnx": str(onnx_path), "manifest": str(args.out / f"{args.name}.manifest.json"), "sha256": manifest.sha256, "parity_max_abs_diff": manifest.export.parity_max_abs_diff, "parity_passed": manifest.export.parity_passed, "simplified": manifest.export.simplified}, indent=2))
    if not manifest.export.parity_passed and not args.allow_parity_failure:
        print(f"parity check failed: {manifest.export.parity_max_abs_diff} >= {args.tolerance}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
