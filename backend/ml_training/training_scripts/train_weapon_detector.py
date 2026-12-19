"""Weapon detection: train YOLO11 or RT-DETR with ultralytics on a converted dataset.

    # 1. Convert / split a dataset once (see datasets/README.md for sources)
    python -m training_scripts.train_weapon_detector prepare --config configs/weapon_yolo11.yaml

    # 2. Train (RTX 5080 16 GB, 14 GiB host RAM, no swap: batch 16, workers 2 at 640 px for yolo11m)
    python -m training_scripts.train_weapon_detector train --config configs/weapon_yolo11.yaml \
        model=yolo11m.pt epochs=100 batch=16 device=0

The run directory holds ``weights/best.pt``, ``weights/last.pt``, ultralytics' plots, our
``metrics_test.json`` (per-class precision / recall / F1, AP@0.50, AP@0.50:0.95, false positives per
1,000 negative frames, latency) and ``summary.json``. Export with ``export.export_to_onnx``.

``prepare`` parses every source first, then (in this order, before writing a single file): checks every label
(``strict_labels`` / ``ignore_labels``), removes pictures shipped twice (SHA-256 of the bytes, across all sources), and
only then splits and writes. Afterwards it re-hashes the written layout and refuses (``DatasetFormatError``) if one
picture sits in two splits or the folder holds files this run did not write. ``conversion_report.json`` records the
parse, dedupe and leakage figures either way.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from data_utils.common import load_config
from data_utils.weapon_dataset import (
    DatasetFormatError,
    ParseStats,
    UnknownLabelError,
    unknown_label_message,
    check_split_leakage,
    dedupe_by_content,
    find_unknown_labels,
    normalized_class_map,
    parse_source,
    verify_layout,
    write_yolo_dataset,
)
from training_scripts._ultralytics_common import train_detector

logger = logging.getLogger(__name__)


def prepare(config: dict[str, Any]) -> dict[str, object]:
    """Converts every entry of ``config['sources']`` into the YOLO layout at ``config['dataset_root']``.

    Config keys (all optional): ``strict_labels`` (default false), ``ignore_labels`` (global list; a source can add its
    own), ``dedupe_by_content`` (default true)."""
    out_root = Path(str(config["dataset_root"]))
    class_names = list(config["classes"])
    strict = bool(config.get("strict_labels", False))
    dedupe = bool(config.get("dedupe_by_content", True))
    global_ignore = [str(label) for label in (config.get("ignore_labels") or [])]
    parsed: list[dict[str, Any]] = []
    for source in config.get("sources", []):
        tag = str(source.get("tag") or Path(source["path"]).name)
        if any(p["tag"] == tag for p in parsed):
            raise ValueError(f"two sources share the tag {tag!r}; give one a distinct 'tag' so output names cannot collide")
        stats = ParseStats()
        items, root = parse_source(
            Path(source["path"]),
            source["format"],
            source_names=source.get("source_names"),
            images_dir=Path(source["images_dir"]) if source.get("images_dir") else None,
            stats=stats,
        )
        parsed.append(
            {
                "source": source,
                "tag": tag,
                "items": items,
                "root": root,
                "stats": stats,
                "class_map": normalized_class_map(dict(source["class_map"])),
                "ignore": [*global_ignore, *[str(label) for label in (source.get("ignore_labels") or [])]],
            }
        )
    if strict:  # every source is checked before anything is written
        unknown = {p["tag"]: found for p in parsed if (found := find_unknown_labels(p["items"], p["class_map"], p["ignore"]))}
        if unknown:
            raise UnknownLabelError(unknown_label_message(unknown))
    if dedupe:
        kept, dedupe_report = dedupe_by_content([(p["tag"], p["items"], p["class_map"]) for p in parsed])
        dedupe_summary: dict[str, object] = {"enabled": True, **dedupe_report.as_dict()}
    else:
        kept = [p["items"] for p in parsed]
        dedupe_summary = {"enabled": False}
    reports: dict[str, object] = {}
    written = 0
    for p, items in zip(parsed, kept, strict=True):
        source = p["source"]
        report = write_yolo_dataset(
            items,
            out_root,
            class_names=class_names,
            class_map=p["class_map"],
            ratios=tuple(config.get("split_ratios", (0.8, 0.1, 0.1))),
            seed=int(config.get("seed", 42)),
            keep_negatives=bool(source.get("keep_negatives", True)),
            respect_source_splits=bool(source.get("respect_source_splits", True)),
            source_tag=p["tag"],
            source_root=p["root"],
            split_by=source.get("split_by", "sequence"),
            sequence_window=int(source.get("sequence_window", 100)),
            sequence_pattern=source.get("sequence_pattern"),
            strict_labels=strict,
            ignore_labels=p["ignore"],
        )
        report.parse = p["stats"].as_dict()
        written += sum(report.images.values())
        reports[source["path"]] = {**report.as_dict(), "parsed_images": len(p["items"]), "kept_after_dedupe": len(items)}
    layout = verify_layout(out_root)
    leakage = check_split_leakage(out_root)
    on_disk = sum(v["images"] for v in layout.values())
    summary: dict[str, object] = {
        "sources": reports,
        "strict_labels": strict,
        "dedupe": dedupe_summary,
        "leakage": leakage,
        "layout": layout,
        "images_written_this_run": written,
        "images_on_disk": on_disk,
        "data_yaml": str(out_root / "data.yaml"),
    }
    (out_root / "conversion_report.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    if not leakage["leak_free"]:
        raise DatasetFormatError(f"split leakage after prepare: {leakage['cross_split_overlap']} (see {out_root / 'conversion_report.json'})")
    if on_disk != written:
        raise DatasetFormatError(
            f"{out_root} holds {on_disk} images but this run wrote {written}: files from an earlier prepare are still there. "
            "Move the old dataset_root aside (or delete it) and run prepare again."
        )
    logger.info("prepare: %d images written, %s removed as duplicates, leak-free", written, dedupe_summary.get("removed", 0))
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["prepare", "train", "verify"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("overrides", nargs="*", help="key=value overrides, e.g. epochs=50 model=yolo11l.pt")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config(args.config, args.overrides)
    if args.command == "prepare":
        print(json.dumps(prepare(config), indent=2))
        return 0
    if args.command == "verify":
        root = Path(str(config["dataset_root"]))
        leakage = check_split_leakage(root)
        print(json.dumps({"layout": verify_layout(root), "leakage": leakage}, indent=2))
        return 0 if leakage["leak_free"] else 1
    summary = train_detector(config, config_path=args.config)
    print(json.dumps({k: summary[k] for k in ("run_dir", "best_weights", "chosen_score_threshold")}, indent=2))
    print(json.dumps(summary["test"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
