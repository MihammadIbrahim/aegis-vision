"""Weapon-detection datasets: parsing, conversion to the YOLO layout and deterministic splitting.

Public weapon datasets come in three annotation formats. All are converted to one layout that
``ultralytics`` reads directly and that our own evaluation code reads too:

    <root>/
      images/{train,val,test}/<name>.jpg
      labels/{train,val,test}/<name>.txt      "class_index cx cy w h" normalised to 0–1; empty file =
                                             negative image (no weapon); kept on purpose
      data.yaml                               names, paths

Supported sources (``convert_dataset``):
* ``yolo``: already ``images/`` + ``labels/`` (flat or pre-split), e.g. YouTube-GDD, Roboflow exports.
* ``coco``: one COCO JSON per split or one for all (``instances*.json``).
* ``voc``: Pascal VOC XML next to the images, e.g. OD-WeaponDetection ("Weapons and similar handled
  objects"), Sohas_weapon.

Class names are **mapped** through ``class_map`` in the config (dataset label → project class), so
"pistol" and "handgun" from different datasets become one class, and classes outside the map (e.g.
"wallet", "card" in Sohas) are dropped or kept as negatives.

Splitting is by **sequence**, not by frame (``sequence_key``): frames cut from one video (``clip7_frame_0012``,
``clip7_frame_0013`` …, or the same folder) are grouped, and each group is hashed into one split
(``common.stable_split``), so near-identical neighbouring frames never sit in train and test at once. Pure frame
numbers are grouped in windows of ``sequence_window`` consecutive numbers. A source's own train/val/test folders are
kept when ``respect_source_splits`` is on. The test split is never used for training or model selection.

Output names are ``<source tag>__<split>__<path inside the source>``, so two datasets that both ship ``0001.jpg`` can
never overwrite each other's image or label file; a name collision inside one conversion is an error, never a silent
overwrite.

Licences: each dataset's licence and citation are listed in ``datasets/README.md``; nothing is
downloaded by this module.
"""

from __future__ import annotations

import json
import re
import shutil
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

from data_utils.common import Split, stable_split

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
SourceFormat = Literal["yolo", "coco", "voc"]


@dataclass(frozen=True)
class Box:
    """One object: class name as in the source dataset, box in pixels (x1, y1, x2, y2)."""

    label: str
    x1: float
    y1: float
    x2: float
    y2: float


@dataclass
class AnnotatedImage:
    path: Path
    width: int
    height: int
    boxes: list[Box] = field(default_factory=list)
    split_hint: Split | None = None  # when the source is already split


class DatasetFormatError(ValueError):
    pass


# --- Parsers -------------------------------------------------------------------------------------------


def _image_size(path: Path) -> tuple[int, int]:
    import cv2

    image = cv2.imread(str(path))
    if image is None:
        raise DatasetFormatError(f"cannot read image {path}")
    return int(image.shape[1]), int(image.shape[0])


def _split_from_path(path: Path) -> Split | None:
    for part in path.parts:
        lowered = part.lower()
        if lowered in ("train", "training"):
            return "train"
        if lowered in ("val", "valid", "validation"):
            return "val"
        if lowered == "test":
            return "test"
    return None


def parse_yolo(root: Path, names: Sequence[str]) -> list[AnnotatedImage]:
    """``root/images/**`` with ``root/labels/**`` mirroring the path, YOLO text labels."""
    images_dir, labels_dir = root / "images", root / "labels"
    if not images_dir.is_dir():
        raise DatasetFormatError(f"{images_dir} not found")
    items: list[AnnotatedImage] = []
    for image_path in sorted(p for p in images_dir.rglob("*") if p.suffix.lower() in IMAGE_SUFFIXES):
        relative = image_path.relative_to(images_dir).with_suffix(".txt")
        label_path = labels_dir / relative
        width, height = _image_size(image_path)
        boxes: list[Box] = []
        if label_path.is_file():
            for line in label_path.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) < 5:
                    continue
                index = int(float(parts[0]))
                if index < 0 or index >= len(names):
                    raise DatasetFormatError(f"{label_path}: class index {index} outside names ({len(names)})")
                cx, cy, w, h = (float(v) for v in parts[1:5])
                boxes.append(
                    Box(names[index], (cx - w / 2) * width, (cy - h / 2) * height, (cx + w / 2) * width, (cy + h / 2) * height)
                )
        items.append(AnnotatedImage(image_path, width, height, boxes, _split_from_path(relative)))
    return items


def parse_coco(json_path: Path, images_dir: Path, split_hint: Split | None = None) -> list[AnnotatedImage]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    categories = {c["id"]: c["name"] for c in data.get("categories", [])}
    by_image: dict[int, AnnotatedImage] = {}
    for image in data.get("images", []):
        path = images_dir / image["file_name"]
        by_image[image["id"]] = AnnotatedImage(path, int(image["width"]), int(image["height"]), [], split_hint)
    for annotation in data.get("annotations", []):
        item = by_image.get(annotation["image_id"])
        if item is None or annotation.get("iscrowd"):
            continue
        x, y, w, h = annotation["bbox"]
        if w <= 0 or h <= 0:
            continue
        item.boxes.append(Box(categories[annotation["category_id"]], x, y, x + w, y + h))
    return [item for item in by_image.values() if item.path.is_file()]


def parse_voc(root: Path) -> list[AnnotatedImage]:
    """Pascal VOC: ``*.xml`` files anywhere under ``root`` (``annotations/`` and ``images/`` in
    OD-WeaponDetection; XML next to images in Sohas)."""
    items: list[AnnotatedImage] = []
    xml_files = sorted(root.rglob("*.xml"))
    if not xml_files:
        raise DatasetFormatError(f"no VOC XML files under {root}")
    image_index = {p.name: p for p in root.rglob("*") if p.suffix.lower() in IMAGE_SUFFIXES}
    for xml_path in xml_files:
        tree = ET.parse(xml_path)
        node = tree.getroot()
        filename = node.findtext("filename") or xml_path.with_suffix(".jpg").name
        image_path = image_index.get(filename) or image_index.get(xml_path.stem + ".jpg") or image_index.get(xml_path.stem + ".png")
        if image_path is None:
            continue
        size = node.find("size")
        if size is not None and size.findtext("width") and size.findtext("height"):
            width, height = int(float(size.findtext("width"))), int(float(size.findtext("height")))  # type: ignore[arg-type]
        else:
            width, height = _image_size(image_path)
        boxes = []
        for obj in node.findall("object"):
            name = (obj.findtext("name") or "").strip()
            bndbox = obj.find("bndbox")
            if not name or bndbox is None:
                continue
            x1, y1, x2, y2 = (float(bndbox.findtext(k) or 0) for k in ("xmin", "ymin", "xmax", "ymax"))
            if x2 > x1 and y2 > y1:
                boxes.append(Box(name, x1, y1, x2, y2))
        items.append(AnnotatedImage(image_path, width, height, boxes, _split_from_path(xml_path.relative_to(root))))
    return items


# --- Conversion -------------------------------------------------------------------------------------------


def _yolo_line(box: Box, class_index: int, width: int, height: int) -> str:
    x1, y1 = max(0.0, box.x1), max(0.0, box.y1)
    x2, y2 = min(float(width), box.x2), min(float(height), box.y2)
    cx, cy = (x1 + x2) / 2 / width, (y1 + y2) / 2 / height
    w, h = (x2 - x1) / width, (y2 - y1) / height
    return f"{class_index} {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}"


@dataclass
class ConversionReport:
    images: dict[str, int] = field(default_factory=dict)
    boxes: dict[str, int] = field(default_factory=dict)
    negatives: dict[str, int] = field(default_factory=dict)
    dropped_labels: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {"images": self.images, "boxes": self.boxes, "negatives": self.negatives, "dropped_labels": self.dropped_labels}


_LAYOUT_DIRS = {"images", "labels", "annotations", "annotation", "jpegimages", "train", "training", "val", "valid",
                "validation", "test"}
_TRAILING_NUMBER = re.compile(r"^(?P<prefix>.*?)(?P<number>\d+)$")
SplitBy = Literal["sequence", "file"]


def slug(text: str) -> str:
    """A file-name-safe tag: letters, digits, ``-``, ``.`` and single ``_`` (``__`` is the name separator)."""
    cleaned = re.sub(r"_{2,}", "_", re.sub(r"[^A-Za-z0-9._-]+", "-", text)).strip("-._")
    return cleaned or "source"


def relative_name(path: Path, root: Path | None) -> Path:
    """``path`` relative to the source root when it lies inside it (else just its name)."""
    if root is not None:
        try:
            return path.resolve().relative_to(root.resolve())
        except ValueError:
            pass
    return Path(path.name)


def sequence_key(relative: Path, *, window: int = 100, pattern: str | None = None) -> str:
    """The video / sequence a frame belongs to, used as the split unit.

    * ``pattern``: a regular expression with a named group ``seq`` matched against the relative path (e.g.
      ``r"(?P<seq>[^/]+)/frame_\\d+"``); the match is the key.
    * otherwise: the folders inside the source (layout folders such as ``images`` or ``train`` ignored), plus the file
      stem with its trailing frame number replaced by ``number // window``. ``clip7_frame_0012`` and
      ``clip7_frame_0013`` share a key; ``0001`` … ``0099`` share one; a stem without a trailing number is its own key.
    """
    text = relative.as_posix()
    if pattern:
        match = re.search(pattern, text)
        if match and match.groupdict().get("seq"):
            return match.group("seq")
    folders = [part for part in relative.parent.parts if part.lower() not in _LAYOUT_DIRS]
    stem = relative.stem
    found = _TRAILING_NUMBER.match(stem)
    if found:
        stem = f"{found.group('prefix')}#{int(found.group('number')) // max(1, window)}"
    return "/".join([*folders, stem])


def write_yolo_dataset(
    items: Iterable[AnnotatedImage],
    out_root: Path,
    *,
    class_names: Sequence[str],
    class_map: Mapping[str, str],
    ratios: Sequence[float] = (0.8, 0.1, 0.1),
    seed: int = 42,
    keep_negatives: bool = True,
    link: bool = True,
    respect_source_splits: bool = True,
    source_tag: str = "src",
    source_root: Path | None = None,
    split_by: SplitBy = "sequence",
    sequence_window: int = 100,
    sequence_pattern: str | None = None,
) -> ConversionReport:
    """Writes the YOLO layout and ``data.yaml``. ``class_map`` maps source labels to project class
    names (anything not in it is dropped; an image left without boxes becomes a negative).

    Files are named ``<source_tag>__<split>__<path inside source_root>``; ``split_by="sequence"`` (default) keeps every
    frame of one video / sequence in one split (see ``sequence_key``)."""
    if split_by not in ("sequence", "file"):
        raise ValueError("split_by must be 'sequence' or 'file'")
    index_of = {name: i for i, name in enumerate(class_names)}
    for mapped in class_map.values():
        if mapped not in index_of:
            raise ValueError(f"class_map target {mapped!r} is not in class_names {list(class_names)}")
    tag = slug(source_tag)
    report = ConversionReport()
    splits: tuple[Split, ...] = ("train", "val", "test")
    for folder in splits[: len(ratios)]:
        (out_root / "images" / folder).mkdir(parents=True, exist_ok=True)
        (out_root / "labels" / folder).mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    for item in items:
        relative = relative_name(item.path, source_root)
        if respect_source_splits and item.split_hint:
            split: Split = item.split_hint
        else:
            unit = sequence_key(relative, window=sequence_window, pattern=sequence_pattern) if split_by == "sequence" else relative.as_posix()
            split = splits[stable_split(f"{tag}:{unit}", ratios, seed)]
        lines = []
        for box in item.boxes:
            target = class_map.get(box.label)
            if target is None:
                report.dropped_labels[box.label] = report.dropped_labels.get(box.label, 0) + 1
                continue
            lines.append(_yolo_line(box, index_of[target], item.width, item.height))
        if not lines and not keep_negatives:
            continue
        flat = "__".join(slug(part) for part in relative.with_suffix("").parts)
        name = f"{tag}__{split}__{flat}"
        key = f"{split}/{name}"
        if key in written and written[key] != item.path:
            raise DatasetFormatError(f"two source images map to the same output name {name}: {written[key]} and {item.path}")
        written[key] = item.path
        destination = out_root / "images" / split / f"{name}{item.path.suffix.lower()}"
        if destination.is_symlink() or destination.exists():
            destination.unlink()  # a re-run replaces this source's own file, never another source's
        if link:
            try:
                destination.symlink_to(item.path.resolve())
            except OSError:
                shutil.copy2(item.path, destination)
        else:
            shutil.copy2(item.path, destination)
        (out_root / "labels" / split / f"{name}.txt").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        report.images[split] = report.images.get(split, 0) + 1
        report.boxes[split] = report.boxes.get(split, 0) + len(lines)
        if not lines:
            report.negatives[split] = report.negatives.get(split, 0) + 1
    write_data_yaml(out_root, class_names)
    return report


def write_data_yaml(root: Path, class_names: Sequence[str]) -> Path:
    data = {
        "path": str(root.resolve()),
        "train": "images/train",
        "val": "images/val",
        "test": "images/test",
        "nc": len(class_names),
        "names": list(class_names),
    }
    path = root / "data.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def convert_dataset(
    source: Path,
    fmt: SourceFormat,
    out_root: Path,
    *,
    class_names: Sequence[str],
    class_map: Mapping[str, str],
    source_names: Sequence[str] | None = None,
    images_dir: Path | None = None,
    source_tag: str | None = None,
    **kwargs: object,
) -> ConversionReport:
    """Parses one source and writes it into ``out_root`` (see ``write_yolo_dataset``). ``source_tag`` (default: the
    source folder's name) prefixes every output file, so sources never collide."""
    root = images_dir if (fmt == "coco" and images_dir is not None) else (source if source.is_dir() else source.parent)
    if fmt == "yolo":
        if not source_names:
            raise ValueError("source_names (the source dataset's class list) is required for yolo input")
        items = parse_yolo(source, source_names)
    elif fmt == "coco":
        json_files = sorted(source.rglob("*.json")) if source.is_dir() else [source]
        items = []
        for json_file in json_files:
            hint = _split_from_path(json_file.relative_to(source if source.is_dir() else source.parent))
            items.extend(parse_coco(json_file, images_dir or (source if source.is_dir() else source.parent), hint))
    elif fmt == "voc":
        items = parse_voc(source)
    else:
        raise ValueError(f"unknown format {fmt}")
    return write_yolo_dataset(
        items,
        out_root,
        class_names=class_names,
        class_map=class_map,
        source_tag=source_tag or source.name,
        source_root=root,
        **kwargs,  # type: ignore[arg-type]
    )


# --- Reading the converted layout --------------------------------------------------------------------------


def read_yolo_split(root: Path, split: Split) -> list[AnnotatedImage]:
    """Images and labels of one split of a converted dataset, with class names from ``data.yaml``."""
    data = yaml.safe_load((root / "data.yaml").read_text(encoding="utf-8"))
    names = list(data["names"].values()) if isinstance(data["names"], dict) else list(data["names"])
    images_dir = root / "images" / split
    items = []
    for image_path in sorted(p for p in images_dir.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES):
        width, height = _image_size(image_path)
        label_path = root / "labels" / split / (image_path.stem + ".txt")
        boxes = []
        if label_path.is_file():
            for line in label_path.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 5:
                    cx, cy, w, h = (float(v) for v in parts[1:5])
                    boxes.append(Box(names[int(parts[0])], (cx - w / 2) * width, (cy - h / 2) * height, (cx + w / 2) * width, (cy + h / 2) * height))
        items.append(AnnotatedImage(image_path, width, height, boxes, split))
    return items


def verify_layout(root: Path) -> dict[str, dict[str, int]]:
    """Counts images, labelled images and negatives per split; raises if the layout is incomplete."""
    data_yaml = root / "data.yaml"
    if not data_yaml.is_file():
        raise DatasetFormatError(f"{data_yaml} is missing: run convert_dataset first")
    summary: dict[str, dict[str, int]] = {}
    for split in ("train", "val", "test"):
        images = root / "images" / split
        labels = root / "labels" / split
        if not images.is_dir() or not labels.is_dir():
            raise DatasetFormatError(f"split {split!r} is missing images/ or labels/ under {root}")
        files = [p for p in images.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES]
        negatives = sum(1 for p in files if not (labels / (p.stem + ".txt")).read_text(encoding="utf-8").strip() if (labels / (p.stem + ".txt")).is_file())
        missing = sum(1 for p in files if not (labels / (p.stem + ".txt")).is_file())
        summary[split] = {"images": len(files), "negatives": negatives, "missing_label_files": missing}
    return summary
