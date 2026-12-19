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
"wallet", "card" in Sohas) are dropped or kept as negatives. Labels are compared case-insensitively
(``label.strip().lower()``: ``Pistol``, ``PISTOL`` and ``pistol`` are one label). With ``strict_labels`` every source label
must be either mapped or listed in ``ignore_labels``; anything else is an error before a single file is written, so a
misspelt or unexpected weapon label can never silently turn a weapon image into a "negative".

VOC XML files are paired with their image by location, never by bare file name alone: the same folder first, then the
mirrored folder (``annotations/x/1.xml`` ↔ ``images/x/1.jpg``), and a bare-name match only when it is unique in the
source (an ambiguous one is an error). Image sizes always come from the image file itself (header only, EXIF rotation
applied exactly as ``cv2.imread`` and ultralytics apply it), never from the XML ``<size>`` tag, which is often 0 or stale.

Several sources can ship the very same picture (OD-WeaponDetection and Sohas come from the same group).
``dedupe_by_content`` keeps one copy per SHA-256 of the file bytes across every source, before any split is chosen,
and ``check_split_leakage`` re-hashes the written layout and proves that no picture sits in two splits.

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

from data_utils.common import Split, sha256_of, stable_split

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
SourceFormat = Literal["yolo", "coco", "voc"]
_EXAMPLES_PER_KIND = 10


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


class UnknownLabelError(DatasetFormatError):
    """A source label that is neither in ``class_map`` nor in ``ignore_labels`` while ``strict_labels`` is on."""


@dataclass
class ParseStats:
    """What a parser skipped or doubted, with a few example paths per kind (written to ``conversion_report.json``)."""

    counts: dict[str, int] = field(default_factory=dict)
    examples: dict[str, list[str]] = field(default_factory=dict)

    def add(self, kind: str, example: object | None = None) -> None:
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if example is not None:
            shown = self.examples.setdefault(kind, [])
            if len(shown) < _EXAMPLES_PER_KIND:
                shown.append(str(example))

    def as_dict(self) -> dict[str, object]:
        return {"counts": dict(self.counts), "examples": {k: list(v) for k, v in self.examples.items()}}


# --- Labels ----------------------------------------------------------------------------------------------


def normalize_label(label: str) -> str:
    """The comparison form of a dataset label: ``" Pistol "`` → ``"pistol"``."""
    return str(label).strip().lower()


def normalized_class_map(class_map: Mapping[str, str]) -> dict[str, str]:
    """``class_map`` keyed by ``normalize_label``; two spellings of one label that map to different classes is an
    error (``{Gun: handgun, gun: knife}``)."""
    out: dict[str, str] = {}
    for source_label, target in class_map.items():
        key = normalize_label(source_label)
        if key in out and out[key] != target:
            raise ValueError(f"class_map maps {key!r} (case-insensitively) to both {out[key]!r} and {target!r}")
        out[key] = target
    return out


def find_unknown_labels(items: Iterable[AnnotatedImage], class_map: Mapping[str, str], ignore_labels: Iterable[str] = ()) -> dict[str, int]:
    """Box labels (normalised) that are neither mapped nor ignored, with their counts."""
    mapped = set(normalized_class_map(class_map))
    ignored = {normalize_label(label) for label in ignore_labels}
    unknown: dict[str, int] = {}
    for item in items:
        for box in item.boxes:
            key = normalize_label(box.label)
            if key not in mapped and key not in ignored:
                unknown[key] = unknown.get(key, 0) + 1
    return unknown


def unknown_label_message(unknown: Mapping[str, Mapping[str, int]]) -> str:
    listed = "; ".join(f"{source}: {dict(sorted(labels.items()))}" for source, labels in unknown.items())
    return (
        f"unmapped labels with strict_labels on ({listed}). Add each one to that source's class_map (a weapon) or to "
        "ignore_labels (a harmless object such as a phone or wallet); nothing was written."
    )


# --- Parsers -------------------------------------------------------------------------------------------

_EXIF_ORIENTATION = 0x0112


def _image_size(path: Path) -> tuple[int, int]:
    """``(width, height)`` of the image as decoders present it, read from the file header without decoding pixels.

    EXIF orientations 5–8 (rotated 90°) swap width and height, exactly as ``cv2.imread`` and ultralytics' loader do, so
    normalised YOLO labels refer to the pixels training actually sees."""
    from PIL import Image

    try:
        with Image.open(path) as image:
            width, height = image.size
            orientation = image.getexif().get(_EXIF_ORIENTATION, 1)
    except (OSError, ValueError, SyntaxError) as error:  # PIL.UnidentifiedImageError is an OSError
        raise DatasetFormatError(f"cannot read image {path}: {error}") from error
    if width <= 0 or height <= 0:
        raise DatasetFormatError(f"image {path} reports an empty size {width}x{height}")
    return (int(height), int(width)) if orientation in (5, 6, 7, 8) else (int(width), int(height))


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


def parse_yolo(root: Path, names: Sequence[str], *, stats: ParseStats | None = None) -> list[AnnotatedImage]:
    """``root/images/**`` with ``root/labels/**`` mirroring the path, YOLO text labels. Unreadable images are skipped
    and counted in ``stats`` (``unreadable_image``)."""
    stats = stats if stats is not None else ParseStats()
    images_dir, labels_dir = root / "images", root / "labels"
    if not images_dir.is_dir():
        raise DatasetFormatError(f"{images_dir} not found")
    items: list[AnnotatedImage] = []
    for image_path in sorted(p for p in images_dir.rglob("*") if p.suffix.lower() in IMAGE_SUFFIXES):
        relative = image_path.relative_to(images_dir).with_suffix(".txt")
        label_path = labels_dir / relative
        try:
            width, height = _image_size(image_path)
        except DatasetFormatError:
            stats.add("unreadable_image", image_path)
            continue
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


# Folders that only say "these are the images / the annotations": ignored when an XML is paired with the image in the
# mirrored folder (``annotations/pistol/1.xml`` ↔ ``images/pistol/1.jpg``). Split folders (train/test) are NOT ignored:
# ``train/1.jpg`` and ``test/1.jpg`` are different pictures.
_PAIRING_CONTAINER_DIRS = {"images", "image", "imgs", "img", "jpegimages", "annotations", "annotation", "annots", "xml",
                           "xmls", "labels", "label"}


def _pair_key(relative_parent: Path, stem: str) -> tuple[str, ...]:
    kept = [part.lower() for part in relative_parent.parts if part.lower() not in _PAIRING_CONTAINER_DIRS]
    return (*kept, stem.lower())


class _ImageIndex:
    """Every image under a VOC source, indexed three ways for ``_pair_image``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.by_dir: dict[tuple[Path, str], list[Path]] = {}  # (folder, lower-case name or stem)
        self.by_key: dict[tuple[str, ...], list[Path]] = {}  # mirrored-folder key
        self.by_name: dict[str, list[Path]] = {}  # lower-case bare name or stem anywhere in the source
        for path in sorted(p for p in root.rglob("*") if p.suffix.lower() in IMAGE_SUFFIXES and p.is_file()):
            relative = path.relative_to(root)
            for token in {path.name.lower(), path.stem.lower()}:
                self.by_dir.setdefault((path.parent, token), []).append(path)
                self.by_name.setdefault(token, []).append(path)
            self.by_key.setdefault(_pair_key(relative.parent, path.stem), []).append(path)


def _unique(matches: list[Path], xml_path: Path, what: str) -> Path | None:
    distinct = sorted(set(matches))
    if len(distinct) > 1:
        shown = ", ".join(str(p) for p in distinct[:4])
        raise DatasetFormatError(
            f"{xml_path}: {what} matches {len(distinct)} images ({shown}); keep each XML next to its image or in the "
            "mirrored annotations/ folder so the pairing is unambiguous"
        )
    return distinct[0] if distinct else None


def _pair_image(xml_path: Path, tag_name: str, index: _ImageIndex) -> Path | None:
    """The image an XML annotates, by location first (see module docstring). ``tag_name`` is the XML ``<filename>``."""
    stem = xml_path.stem
    tokens = [stem.lower()] + ([tag_name.lower()] if tag_name else [])
    # 1. same folder: the XML's own stem first (how pairs are physically named), then its <filename> tag
    for token in tokens:
        found = _unique(index.by_dir.get((xml_path.parent, token), []), xml_path, f"{token!r} in its own folder")
        if found is not None:
            return found
    # 2. mirrored folder: annotations/<sub>/x.xml ↔ images/<sub>/x.jpg
    relative_parent = xml_path.parent.relative_to(index.root)
    for name in [stem] + ([Path(tag_name).stem] if tag_name else []):
        found = _unique(index.by_key.get(_pair_key(relative_parent, name), []), xml_path, f"{name!r} in the mirrored folder")
        if found is not None:
            return found
    # 3. bare name anywhere in the source, only when unique (an ambiguous bare name is an error, never a guess)
    for token in reversed(tokens):  # the tag names the exact file; the stem is the last resort
        found = _unique(index.by_name.get(token, []), xml_path, f"the bare name {token!r}")
        if found is not None:
            return found
    return None


def _xml_size(node: ET.Element) -> tuple[int, int] | None:
    size = node.find("size")
    if size is None:
        return None
    try:
        width, height = int(float(size.findtext("width") or 0)), int(float(size.findtext("height") or 0))
    except ValueError:
        return None
    return (width, height) if width > 0 and height > 0 else None


def parse_voc(root: Path, *, stats: ParseStats | None = None) -> list[AnnotatedImage]:
    """Pascal VOC: ``*.xml`` files anywhere under ``root`` (``annotations/`` and ``images/`` in
    OD-WeaponDetection; XML next to images in Sohas).

    Pairing is by location (``_pair_image``); two XML files claiming one image, or a bare name that matches several
    images, is a ``DatasetFormatError``. ``width`` / ``height`` are read from the image (``_image_size``); an XML
    ``<size>`` that is missing, 0 or different is only counted in ``stats``. XML files without an image, unreadable
    images, malformed XML and malformed boxes are skipped and counted."""
    stats = stats if stats is not None else ParseStats()
    items: list[AnnotatedImage] = []
    xml_files = sorted(root.rglob("*.xml"))
    if not xml_files:
        raise DatasetFormatError(f"no VOC XML files under {root}")
    index = _ImageIndex(root)
    claimed: dict[Path, Path] = {}
    for xml_path in xml_files:
        try:
            node = ET.parse(xml_path).getroot()
        except ET.ParseError:
            stats.add("malformed_xml", xml_path)
            continue
        tag_name = Path((node.findtext("filename") or "").strip().replace("\\", "/")).name
        image_path = _pair_image(xml_path, tag_name, index)
        if image_path is None:
            stats.add("xml_without_image", xml_path)
            continue
        if image_path in claimed:
            raise DatasetFormatError(f"{claimed[image_path]} and {xml_path} both annotate {image_path}")
        claimed[image_path] = xml_path
        try:
            width, height = _image_size(image_path)
        except DatasetFormatError:
            stats.add("unreadable_image", image_path)
            continue
        declared = _xml_size(node)
        if declared is None:
            stats.add("xml_size_missing_or_zero", xml_path)
        elif declared == (height, width) and width != height:
            stats.add("xml_size_rotated", xml_path)  # EXIF-rotated photo: boxes may need checking by eye
        elif declared != (width, height):
            stats.add("xml_size_mismatch", f"{xml_path}: xml {declared[0]}x{declared[1]}, image {width}x{height}")
        boxes = []
        for obj in node.findall("object"):
            name = (obj.findtext("name") or "").strip()
            bndbox = obj.find("bndbox")
            if not name or bndbox is None:
                stats.add("object_without_name_or_box", xml_path)
                continue
            try:
                x1, y1, x2, y2 = (float(bndbox.findtext(k) or 0) for k in ("xmin", "ymin", "xmax", "ymax"))
            except ValueError:
                stats.add("malformed_box", xml_path)
                continue
            if x2 > x1 and y2 > y1:
                boxes.append(Box(name, x1, y1, x2, y2))
            else:
                stats.add("empty_box", xml_path)
        split_hint = _split_from_path(xml_path.relative_to(root)) or _split_from_path(image_path.relative_to(root))
        items.append(AnnotatedImage(image_path, width, height, boxes, split_hint))
        stats.add("paired")
    return items


# --- Conversion -------------------------------------------------------------------------------------------


def _yolo_line(box: Box, class_index: int, width: int, height: int) -> str | None:
    """The normalised label line, or ``None`` when the box lies entirely outside the image once clipped."""
    x1, y1 = max(0.0, box.x1), max(0.0, box.y1)
    x2, y2 = min(float(width), box.x2), min(float(height), box.y2)
    if x2 <= x1 or y2 <= y1:
        return None
    cx, cy = (x1 + x2) / 2 / width, (y1 + y2) / 2 / height
    w, h = (x2 - x1) / width, (y2 - y1) / height
    return f"{class_index} {cx:.6f} {cy:.6f} {w:.6f} {h:.6f}"


@dataclass
class ConversionReport:
    images: dict[str, int] = field(default_factory=dict)
    boxes: dict[str, int] = field(default_factory=dict)
    negatives: dict[str, int] = field(default_factory=dict)
    dropped_labels: dict[str, int] = field(default_factory=dict)  # every unmapped label, ignored ones included
    ignored_labels: dict[str, int] = field(default_factory=dict)  # the subset listed in ignore_labels
    boxes_outside_image: int = 0
    images_dropped_bad_box: int = 0
    parse: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "images": self.images,
            "boxes": self.boxes,
            "negatives": self.negatives,
            "dropped_labels": self.dropped_labels,
            "ignored_labels": self.ignored_labels,
            "boxes_outside_image": self.boxes_outside_image,
            "images_dropped_bad_box": self.images_dropped_bad_box,
            "parse": self.parse,
        }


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
    strict_labels: bool = False,
    ignore_labels: Iterable[str] = (),
) -> ConversionReport:
    """Writes the YOLO layout and ``data.yaml``. ``class_map`` maps source labels to project class
    names, case-insensitively (anything not in it is dropped; an image left without boxes becomes a negative).
    With ``strict_labels`` a label that is neither mapped nor in ``ignore_labels`` raises ``UnknownLabelError``
    before anything is written.

    Files are named ``<source_tag>__<split>__<path inside source_root>``; ``split_by="sequence"`` (default) keeps every
    frame of one video / sequence in one split (see ``sequence_key``)."""
    if split_by not in ("sequence", "file"):
        raise ValueError("split_by must be 'sequence' or 'file'")
    index_of = {name: i for i, name in enumerate(class_names)}
    lookup = normalized_class_map(class_map)
    for mapped in lookup.values():
        if mapped not in index_of:
            raise ValueError(f"class_map target {mapped!r} is not in class_names {list(class_names)}")
    ignored = {normalize_label(label) for label in ignore_labels}
    items = list(items)
    if strict_labels:
        unknown = find_unknown_labels(items, lookup, ignored)
        if unknown:
            raise UnknownLabelError(unknown_label_message({source_tag: unknown}))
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
        outside = 0
        for box in item.boxes:
            target = lookup.get(normalize_label(box.label))
            if target is None:
                report.dropped_labels[box.label] = report.dropped_labels.get(box.label, 0) + 1
                if normalize_label(box.label) in ignored:
                    report.ignored_labels[box.label] = report.ignored_labels.get(box.label, 0) + 1
                continue
            line = _yolo_line(box, index_of[target], item.width, item.height)
            if line is None:
                outside += 1
            else:
                lines.append(line)
        if outside:
            # a weapon box that misses the image means the annotation does not fit this picture: writing the image
            # would leave that weapon unlabelled (a false "background" sample), so the whole image is left out
            report.boxes_outside_image += outside
            report.images_dropped_bad_box += 1
            continue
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
    source folder's name) prefixes every output file, so sources never collide. Several sources that may share
    pictures should go through ``training_scripts.train_weapon_detector.prepare``, which removes cross-source
    duplicates (``dedupe_by_content``) before writing."""
    stats = ParseStats()
    items, root = parse_source(source, fmt, source_names=source_names, images_dir=images_dir, stats=stats)
    report = write_yolo_dataset(
        items,
        out_root,
        class_names=class_names,
        class_map=class_map,
        source_tag=source_tag or source.name,
        source_root=root,
        **kwargs,  # type: ignore[arg-type]
    )
    report.parse = stats.as_dict()
    return report


def parse_source(
    source: Path,
    fmt: SourceFormat,
    *,
    source_names: Sequence[str] | None = None,
    images_dir: Path | None = None,
    stats: ParseStats | None = None,
) -> tuple[list[AnnotatedImage], Path]:
    """The annotated images of one source and the root their output names are made relative to."""
    root = images_dir if (fmt == "coco" and images_dir is not None) else (source if source.is_dir() else source.parent)
    if fmt == "yolo":
        if not source_names:
            raise ValueError("source_names (the source dataset's class list) is required for yolo input")
        items = parse_yolo(source, source_names, stats=stats)
    elif fmt == "coco":
        json_files = sorted(source.rglob("*.json")) if source.is_dir() else [source]
        items = []
        for json_file in json_files:
            hint = _split_from_path(json_file.relative_to(source if source.is_dir() else source.parent))
            items.extend(parse_coco(json_file, images_dir or (source if source.is_dir() else source.parent), hint))
    elif fmt == "voc":
        items = parse_voc(source, stats=stats)
    else:
        raise ValueError(f"unknown format {fmt}")
    return items, root


# --- Duplicates and leakage ---------------------------------------------------------------------------------


@dataclass
class DedupeReport:
    images: int = 0
    unique: int = 0
    removed: int = 0
    removed_cross_source: int = 0  # copies whose kept twin came from another source
    removed_per_source: dict[str, int] = field(default_factory=dict)
    label_conflicts: int = 0  # identical pictures whose copies disagree on the mapped labels (positive copy kept)
    examples: list[dict[str, object]] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "images": self.images,
            "unique": self.unique,
            "removed": self.removed,
            "removed_cross_source": self.removed_cross_source,
            "removed_per_source": dict(self.removed_per_source),
            "label_conflicts": self.label_conflicts,
            "examples": list(self.examples),
        }


def dedupe_by_content(sources: Sequence[tuple[str, Sequence[AnnotatedImage], Mapping[str, str]]]) -> tuple[list[list[AnnotatedImage]], DedupeReport]:
    """Keeps one copy of every picture (SHA-256 of the file bytes) across ``sources`` = ``[(tag, items, class_map)]``.

    Runs before any split is chosen, so a picture shipped by two datasets (or twice by one) can only ever land in one
    split. The copy kept is the one with the most mapped boxes (a labelled weapon beats an unlabelled copy of the same
    picture, which would otherwise teach "this weapon is background"), then the earliest source in config order, then
    the earliest file. Returns the kept items per source, in their original order."""
    report = DedupeReport()
    copies: dict[str, list[tuple[int, int, int, frozenset[str]]]] = {}  # digest → (source, item, mapped boxes, labels)
    for s, (_tag, items, class_map) in enumerate(sources):
        lookup = normalized_class_map(class_map)
        for i, item in enumerate(items):
            try:
                digest = sha256_of(item.path)
            except OSError as error:
                raise DatasetFormatError(f"cannot hash {item.path}: {error}") from error
            mapped = [lookup[normalize_label(b.label)] for b in item.boxes if normalize_label(b.label) in lookup]
            copies.setdefault(digest, []).append((s, i, len(mapped), frozenset(mapped)))
            report.images += 1
    keep: set[tuple[int, int]] = set()
    for digest, group in copies.items():
        best = min(group, key=lambda c: (-c[2], c[0], c[1]))
        keep.add((best[0], best[1]))
        if len(group) == 1:
            continue
        conflict = len({c[3] for c in group}) > 1
        report.label_conflicts += int(conflict)
        for s, i, _n, _labels in group:
            if (s, i) == (best[0], best[1]):
                continue
            tag = sources[s][0]
            report.removed += 1
            report.removed_per_source[tag] = report.removed_per_source.get(tag, 0) + 1
            report.removed_cross_source += int(s != best[0])
            if len(report.examples) < _EXAMPLES_PER_KIND:
                report.examples.append(
                    {"sha256": digest, "kept": str(sources[best[0]][1][best[1]].path), "removed": str(sources[s][1][i].path), "label_conflict": conflict}
                )
    report.unique = len(copies)
    kept = [[item for i, item in enumerate(items) if (s, i) in keep] for s, (_tag, items, _map) in enumerate(sources)]
    return kept, report


def check_split_leakage(root: Path, *, splits: Sequence[str] = ("train", "val", "test"), raise_on_leak: bool = False) -> dict[str, object]:
    """Re-hashes every image of the written layout (SHA-256 of the bytes, through symlinks) and counts pictures that
    sit in two splits, and duplicates inside one split. ``raise_on_leak`` makes any cross-split overlap an error."""
    hashes: dict[str, dict[str, list[str]]] = {}
    for split in splits:
        folder = root / "images" / split
        found: dict[str, list[str]] = {}
        if folder.is_dir():
            for path in sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_SUFFIXES):
                try:
                    found.setdefault(sha256_of(path), []).append(path.name)
                except OSError as error:  # e.g. a symlink whose source file was moved
                    raise DatasetFormatError(f"cannot read {path}: {error}") from error
        hashes[split] = found
    overlap: dict[str, int] = {}
    examples: list[dict[str, str]] = []
    for a_index, a in enumerate(splits):
        for b in splits[a_index + 1 :]:
            shared = sorted(set(hashes[a]) & set(hashes[b]))
            overlap[f"{a}-{b}"] = len(shared)
            for digest in shared[: _EXAMPLES_PER_KIND - len(examples)]:
                examples.append({"sha256": digest, a: hashes[a][digest][0], b: hashes[b][digest][0]})
    within = {split: sum(len(names) - 1 for names in found.values()) for split, found in hashes.items()}
    result: dict[str, object] = {
        "images_hashed": {split: sum(len(n) for n in found.values()) for split, found in hashes.items()},
        "cross_split_overlap": overlap,
        "duplicates_within_split": within,
        "leak_free": not any(overlap.values()),
        "examples": examples,
    }
    if raise_on_leak and not result["leak_free"]:
        raise DatasetFormatError(f"the same picture sits in two splits under {root}: {overlap}; examples {examples[:3]}")
    return result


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


def verify_layout(root: Path, *, check_leakage: bool = False) -> dict[str, dict[str, int]]:
    """Counts images, labelled images and negatives per split; raises if the layout is incomplete, and with
    ``check_leakage`` also if one picture sits in two splits (``check_split_leakage``)."""
    if check_leakage:
        check_split_leakage(root, raise_on_leak=True)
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
        # existence first: the old generator read the label before checking it existed, so one missing label file
        # crashed verification instead of being counted in missing_label_files
        present = [labels / (p.stem + ".txt") for p in files if (labels / (p.stem + ".txt")).is_file()]
        negatives = sum(1 for label in present if not label.read_text(encoding="utf-8").strip())
        missing = len(files) - len(present)
        summary[split] = {"images": len(files), "negatives": negatives, "missing_label_files": missing}
    return summary
