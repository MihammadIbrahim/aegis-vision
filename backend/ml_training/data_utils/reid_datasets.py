"""Person re-identification datasets, the PK sampler and the crop transforms.

Parsers return ``(image path, person id, camera id)`` triples for the standard protocol splits:

* **Market-1501** (``bounding_box_train``, ``query``, ``bounding_box_test``): file names
  ``0002_c1s1_000451_01.jpg`` → pid 2, camera 1. pid ``-1`` (junk) is dropped everywhere; pid ``0``
  (distractors) is dropped from train but kept in the gallery, as the protocol requires.
* **MSMT17** (``train/``, ``test/`` with ``list_train.txt``, ``list_val.txt``, ``list_query.txt``,
  ``list_gallery.txt``): each line ``relative/path.jpg pid``; the camera is the third ``_`` field of the
  file name (``0000_000_01_0303morning_0015_0.jpg`` → camera 1).
  With ``skip_missing=True`` list entries whose image is absent are dropped and counted (``ReidSplits.missing``), for
  partial copies (e.g. a test-only download).
* **CUHK03** in the new-protocol release (``cuhk03-np/{detected,labeled}/{bounding_box_train,query,
  bounding_box_test}``): names ``1_001_1_02.png`` → camera pair 1, person 1, camera 1 of the pair. The
  pid is unique across pairs as ``pair * 1000 + person``; the camera id as ``(pair - 1) * 2 + (cam - 1)``.
  Also the torchreid-style release (``images_{detected,labeled}/`` + ``splits_new_{detected,labeled}.json``): the
  JSON chooses the new-protocol train / query / gallery images; pid and camera come from the file name as above, so
  detected and labeled crops of one person share a pid.
* **CUHK-SYSU** person crops (``cropped_images/p<pid>_s<scene>_<n>.jpg``): training only (the scene stands in for
  the camera); identities with fewer than ``min_images_per_id`` images are dropped (PK batches need pairs).

``holdout_identities`` carves a validation query/gallery out of the **training** identities, so the
published test set is never used to pick epochs or thresholds. With ``val_sources`` only real (non-synthetic) images
of those sources can become validation images; every other image of a held-out identity leaves training too.
``move_test_identities_to_train`` gives a fixed fraction of a test set's identities to training (all their images),
for a dataset whose training split is missing; the remaining identities stay a disjoint benchmark.

Training transforms: resize to 256×128 (OpenCV, ``resize_interpolation``: the runtime's rule), flip, pad-and-random-crop, colour jitter, CCTV photometric
augmentation, ImageNet normalisation, Random Erasing. ``PKSampler`` builds batches of P identities ×
K images each, which batch-hard triplet loss needs.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
import torch
from PIL import Image
from torch.utils.data import Dataset, Sampler
from torchvision import transforms as T

from data_utils.cctv_augment import CctvAugmentConfig, cctv_image_transform
from data_utils.common import stable_split

IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)
ReidLayout = Literal["market1501", "msmt17", "cuhk03", "cuhksysu"]


@dataclass(frozen=True)
class ReidItem:
    path: Path
    pid: int
    camid: int
    source: str = ""  # the data source (config name) the image came from
    synthetic: bool = False  # generated / edited image (e.g. background replaced): never a validation or test image


@dataclass
class ReidSplits:
    train: list[ReidItem]
    query: list[ReidItem]
    gallery: list[ReidItem]
    missing: dict[str, int] = field(default_factory=dict)  # list entries without an image file (skip_missing)

    def summary(self) -> dict[str, dict[str, int]]:
        def stats(items: Sequence[ReidItem]) -> dict[str, int]:
            return {"images": len(items), "identities": len({i.pid for i in items}), "cameras": len({i.camid for i in items})}

        return {"train": stats(self.train), "query": stats(self.query), "gallery": stats(self.gallery)}


class ReidFormatError(ValueError):
    pass


_MARKET = re.compile(r"^(-?\d+)_c(\d+)")
_CUHK = re.compile(r"^(\d+)_(\d+)_(\d+)_(\d+)")


def _market_dir(folder: Path, *, drop_junk: bool = True, drop_distractors: bool = False) -> list[ReidItem]:
    if not folder.is_dir():
        raise ReidFormatError(f"{folder} not found")
    items = []
    for path in sorted(folder.glob("*.jpg")) + sorted(folder.glob("*.png")):
        match = _MARKET.match(path.name)
        if not match:
            continue
        pid, camid = int(match.group(1)), int(match.group(2))
        if pid == -1 and drop_junk:
            continue
        if pid == 0 and drop_distractors:
            continue
        items.append(ReidItem(path, pid, camid))
    return items


def parse_market1501(root: Path, *, train_only: bool = False) -> ReidSplits:
    """``train_only``: only ``bounding_box_train`` is read (a copy without a labelled query / gallery)."""
    root = Path(root)
    if (root / "Market-1501-v15.09.15").is_dir():
        root = root / "Market-1501-v15.09.15"
    train = _market_dir(root / "bounding_box_train", drop_distractors=True)
    if train_only:
        return ReidSplits(train=train, query=[], gallery=[])
    return ReidSplits(train=train, query=_market_dir(root / "query"), gallery=_market_dir(root / "bounding_box_test"))


def _msmt_list(root: Path, subdir: str, list_file: str, missing: dict[str, int] | None = None) -> list[ReidItem]:
    path = root / list_file
    if not path.is_file():
        raise ReidFormatError(f"{path} not found")
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        relative, pid = parts[0], int(parts[1])
        image = root / subdir / relative
        if missing is not None and not image.is_file():
            missing[list_file] = missing.get(list_file, 0) + 1
            continue
        name_parts = Path(relative).name.split("_")
        camid = int(name_parts[2]) if len(name_parts) > 2 and name_parts[2].isdigit() else 0
        items.append(ReidItem(image, pid, camid))
    return items


def parse_msmt17(root: Path, *, combine_train_val: bool = True, skip_missing: bool = False) -> ReidSplits:
    root = Path(root)
    missing: dict[str, int] | None = {} if skip_missing else None
    train = _msmt_list(root, "train", "list_train.txt", missing)
    if combine_train_val and (root / "list_val.txt").is_file():
        train += _msmt_list(root, "train", "list_val.txt", missing)
    query, gallery = _msmt_list(root, "test", "list_query.txt", missing), _msmt_list(root, "test", "list_gallery.txt", missing)
    return ReidSplits(train=train, query=query, gallery=gallery, missing=missing or {})


def _cuhk_dir(folder: Path) -> list[ReidItem]:
    if not folder.is_dir():
        raise ReidFormatError(f"{folder} not found")
    items = []
    for path in sorted(folder.glob("*.png")) + sorted(folder.glob("*.jpg")):
        match = _CUHK.match(path.name)
        if not match:
            continue
        pair, person, cam = int(match.group(1)), int(match.group(2)), int(match.group(3))
        items.append(ReidItem(path, pair * 1000 + person, (pair - 1) * 2 + (cam - 1)))
    return items


def _cuhk_split_items(root: Path, variant: str, entries: Sequence[Sequence[object]]) -> list[ReidItem]:
    images = root / f"images_{variant}"
    items = []
    for entry in entries:
        name = str(entry[0]).replace("\\", "/").rsplit("/", 1)[-1]  # the JSON keeps the original Windows paths
        match = _CUHK.match(name)
        if not match:
            raise ReidFormatError(f"unexpected CUHK03 file name {name!r}")
        path = images / name
        if not path.is_file():
            raise ReidFormatError(f"{path} listed in splits_new_{variant}.json but not found")
        pair, person, cam = int(match.group(1)), int(match.group(2)), int(match.group(3))
        items.append(ReidItem(path, pair * 1000 + person, (pair - 1) * 2 + (cam - 1)))
    return items


def parse_cuhk03(root: Path, *, variant: Literal["detected", "labeled"] = "detected") -> ReidSplits:
    root = Path(root)
    split_file = root / f"splits_new_{variant}.json"
    if split_file.is_file():  # torchreid-style release: images_<variant>/ + the new-protocol split
        split = json.loads(split_file.read_text(encoding="utf-8"))
        split = split[0] if isinstance(split, list) else split
        return ReidSplits(**{key: _cuhk_split_items(root, variant, split[key]) for key in ("train", "query", "gallery")})
    base = root / variant if (root / variant).is_dir() else root
    return ReidSplits(train=_cuhk_dir(base / "bounding_box_train"), query=_cuhk_dir(base / "query"), gallery=_cuhk_dir(base / "bounding_box_test"))


_SYSU = re.compile(r"^p(\d+)_s(\d+)")


def parse_cuhksysu(root: Path, *, min_images_per_id: int = 2) -> ReidSplits:
    """CUHK-SYSU person crops, training only. The scene id stands in for the camera (each scene is one photo or
    video frame). Identities with fewer than ``min_images_per_id`` images are dropped and counted in ``missing``."""
    root = Path(root)
    folder = root / "cropped_images" if (root / "cropped_images").is_dir() else root
    if not folder.is_dir():
        raise ReidFormatError(f"{folder} not found")
    by_pid: dict[int, list[ReidItem]] = {}
    for path in sorted(folder.glob("*.jpg")) + sorted(folder.glob("*.png")):
        match = _SYSU.match(path.name)
        if match:
            pid = int(match.group(1))
            by_pid.setdefault(pid, []).append(ReidItem(path, pid, int(match.group(2))))
    train = [item for items in by_pid.values() if len(items) >= min_images_per_id for item in items]
    dropped = sum(1 for items in by_pid.values() if len(items) < min_images_per_id)
    return ReidSplits(train=train, query=[], gallery=[], missing={"identities_below_min_images": dropped} if dropped else {})


def parse_reid_dataset(root: Path, layout: ReidLayout, **kwargs: object) -> ReidSplits:
    if layout == "market1501":
        return parse_market1501(root, **kwargs)  # type: ignore[arg-type]
    if layout == "msmt17":
        return parse_msmt17(root, **kwargs)  # type: ignore[arg-type]
    if layout == "cuhk03":
        return parse_cuhk03(root, **kwargs)  # type: ignore[arg-type]
    if layout == "cuhksysu":
        return parse_cuhksysu(root, **kwargs)  # type: ignore[arg-type]
    raise ValueError(f"unknown Re-ID layout {layout!r}")


def move_test_identities_to_train(splits: ReidSplits, fraction: float, seed: int, *, key: str = "") -> ReidSplits:
    """A fixed ``fraction`` of the test identities (query ∪ gallery) moves to training with all their images; the
    others stay the benchmark. Decided per identity from a hash of ``key:pid`` and the seed, so it never changes."""
    if not 0 < fraction < 1:
        raise ValueError("fraction must be in (0, 1)")
    pids = {i.pid for i in splits.query} | {i.pid for i in splits.gallery}
    moved = {pid for pid in pids if stable_split(f"{key}:{pid}", (1 - fraction, fraction), seed) == 1}
    test_images = list(splits.query) + list(splits.gallery)
    return ReidSplits(
        train=list(splits.train) + [i for i in test_images if i.pid in moved],
        query=[i for i in splits.query if i.pid not in moved],
        gallery=[i for i in splits.gallery if i.pid not in moved],
        missing=dict(splits.missing),
    )


def _cached_digests(paths: Sequence[Path], cache_path: Path | None) -> dict[Path, str]:
    cache: dict[str, list[object]] = {}
    if cache_path is not None and cache_path.is_file():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    digests, changed = {}, False
    for path in paths:
        stat = path.stat()
        entry = cache.get(str(path))
        if entry and entry[0] == stat.st_size and entry[1] == stat.st_mtime_ns:
            digests[path] = str(entry[2])
        else:
            digests[path] = file_digest(path)
            cache[str(path)] = [stat.st_size, stat.st_mtime_ns, digests[path]]
            changed = True
    if cache_path is not None and changed:
        cache_path.write_text(json.dumps(cache), encoding="utf-8")
    return digests


def drop_duplicate_images(splits: ReidSplits, *, cache_path: Path | None = None) -> tuple[ReidSplits, dict[str, int]]:
    """Byte-identical image files inside one dataset. The same crop filed under **different** people has no knowable
    identity: every copy is dropped. Copies under one person keep a single file (train, then gallery, then query), so a
    query never meets its own copy in the gallery. Run before any identity split."""
    ordered = [("train", i) for i in splits.train] + [("gallery", i) for i in splits.gallery] + [("query", i) for i in splits.query]
    digests = _cached_digests(sorted({i.path for _, i in ordered}), cache_path)
    groups: dict[str, list[tuple[str, ReidItem]]] = {}
    for split, item in ordered:
        groups.setdefault(digests[item.path], []).append((split, item))
    drop: set[tuple[str, Path]] = set()
    report = {"duplicate_groups": 0, "cross_identity_groups": 0, "dropped_cross_identity": 0, "dropped_same_identity": 0}
    for members in groups.values():
        if len(members) < 2:
            continue
        report["duplicate_groups"] += 1
        if len({item.pid for _, item in members}) > 1:
            report["cross_identity_groups"] += 1
            report["dropped_cross_identity"] += len(members)
            drop.update((split, item.path) for split, item in members)
        else:
            report["dropped_same_identity"] += len(members) - 1
            drop.update((split, item.path) for split, item in members[1:])

    def keep(split: str, items: Sequence[ReidItem]) -> list[ReidItem]:
        return [i for i in items if (split, i.path) not in drop]

    missing = {**splits.missing, **{k: v for k, v in report.items() if v}}
    return ReidSplits(train=keep("train", splits.train), query=keep("query", splits.query), gallery=keep("gallery", splits.gallery), missing=missing), report


def holdout_identities(
    train: Sequence[ReidItem], fraction: float, seed: int, *, val_sources: Iterable[str] | None = None
) -> tuple[list[ReidItem], list[ReidItem], list[ReidItem]]:
    """Splits training identities into (train, val_query, val_gallery). For each held-out identity,
    the first image of each camera is a query and the rest are gallery, so every query has a
    cross-camera match when the identity was seen by two cameras.

    ``val_sources``: only identities with a real (non-synthetic) image from one of these sources can be held out,
    only those images become validation images, and every other image of a held-out identity (synthetic copies,
    other sources) is dropped from training as well, so no held-out person is ever trained on."""
    if not 0 <= fraction < 1:
        raise ValueError("fraction must be in [0, 1)")
    allowed = None if val_sources is None else set(val_sources)

    def eligible(item: ReidItem) -> bool:
        return allowed is None or (item.source in allowed and not item.synthetic)

    pids = sorted({i.pid for i in train if eligible(i)})
    held = {pid for pid in pids if stable_split(str(pid), (1 - fraction, fraction), seed) == 1}
    kept = [i for i in train if i.pid not in held]
    query, gallery = [], []
    seen: set[tuple[int, int]] = set()
    for item in sorted((i for i in train if i.pid in held and eligible(i)), key=lambda i: str(i.path)):
        key = (item.pid, item.camid)
        if key not in seen:
            seen.add(key)
            query.append(item)
        else:
            gallery.append(item)
    return kept, query, gallery


def relabel(items: Sequence[ReidItem]) -> tuple[list[ReidItem], dict[int, int]]:
    """Maps person ids to 0..N-1 for the classifier head."""
    mapping = {pid: index for index, pid in enumerate(sorted({i.pid for i in items}))}
    return [replace(i, pid=mapping[i.pid]) for i in items], mapping


def file_digest(path: Path) -> str:
    return hashlib.sha1(Path(path).read_bytes()).hexdigest()


def content_overlap(train: Iterable[ReidItem], test: Iterable[ReidItem]) -> dict[str, object]:
    """Byte-identical images shared by the training and test sides (the same file under another name or id)."""
    train_hashes: dict[str, Path] = {}
    for item in train:
        train_hashes.setdefault(file_digest(item.path), item.path)
    shared = []
    test_count = 0
    for item in test:
        test_count += 1
        digest = file_digest(item.path)
        if digest in train_hashes:
            shared.append((str(train_hashes[digest]), str(item.path)))
    return {"train_files": len(train_hashes), "test_files": test_count, "shared": len(shared), "examples": shared[:10]}


# --- Transforms and dataset --------------------------------------------------------------------------------------


class _Albumentations:
    def __init__(self, cfg: CctvAugmentConfig) -> None:
        self._tf = cctv_image_transform(cfg, geometric=False)

    def __call__(self, image: Image.Image) -> Image.Image:
        return Image.fromarray(self._tf(image=np.asarray(image))["image"])


def resize_interpolation(src_w: int, src_h: int, dst_w: int, dst_h: int) -> int:
    """The project's one resize rule for Re-ID crops, used in training, evaluation and both runtimes: area averaging
    when the crop shrinks (no aliasing on large CCTV crops), bilinear when it grows. ``cv_inference`` uses the same
    OpenCV calls; ``core_api`` (Pillow) uses BOX / BILINEAR, the Pillow equivalents."""
    return cv2.INTER_AREA if dst_w * dst_h < src_w * src_h else cv2.INTER_LINEAR


class CvResize:
    """``T.Resize((height, width))`` replaced by OpenCV with ``resize_interpolation``, so the training crops are resized
    exactly like the runtime's."""

    def __init__(self, height: int, width: int) -> None:
        self.height, self.width = height, width

    def __call__(self, image: Image.Image) -> Image.Image:
        array = np.asarray(image)
        h, w = array.shape[:2]
        if (w, h) == (self.width, self.height):
            return image
        flag = resize_interpolation(w, h, self.width, self.height)
        return Image.fromarray(cv2.resize(array, (self.width, self.height), interpolation=flag))


def train_transform(height: int = 256, width: int = 128, *, cctv: CctvAugmentConfig | None = CctvAugmentConfig(), random_erasing: float = 0.5) -> T.Compose:
    steps: list[object] = [
        CvResize(height, width),
        T.RandomHorizontalFlip(),
        T.Pad(10),
        T.RandomCrop((height, width)),
        T.ColorJitter(brightness=0.2, contrast=0.15, saturation=0.1, hue=0.0),
    ]
    if cctv is not None:
        steps.append(_Albumentations(cctv))
    steps += [T.ToTensor(), T.Normalize(IMAGENET_MEAN, IMAGENET_STD), T.RandomErasing(p=random_erasing, value="random")]
    return T.Compose(steps)  # type: ignore[arg-type]


def eval_transform(height: int = 256, width: int = 128) -> T.Compose:
    return T.Compose([CvResize(height, width), T.ToTensor(), T.Normalize(IMAGENET_MEAN, IMAGENET_STD)])


class ReidDataset(Dataset[tuple[torch.Tensor, int, int]]):
    def __init__(self, items: Sequence[ReidItem], transform: T.Compose) -> None:
        self.items = list(items)
        self.transform = transform

    def __len__(self) -> int:
        return len(self.items)

    def __getitem__(self, index: int) -> tuple[torch.Tensor, int, int]:
        item = self.items[index]
        with Image.open(item.path) as image:
            tensor = self.transform(image.convert("RGB"))
        return tensor, item.pid, item.camid


class PKSampler(Sampler[int]):
    """Each batch holds ``p`` identities with ``k`` images each (identities with fewer images are
    sampled with replacement). One epoch visits every identity about once; the order changes every
    epoch from the seed, so runs are repeatable."""

    def __init__(self, pids: Sequence[int], *, p: int, k: int, seed: int = 0) -> None:
        if p < 2 or k < 2:
            raise ValueError("PK sampling needs p >= 2 identities and k >= 2 images each")
        self._by_pid: dict[int, list[int]] = {}
        for index, pid in enumerate(pids):
            self._by_pid.setdefault(pid, []).append(index)
        if len(self._by_pid) < p:
            raise ValueError(f"only {len(self._by_pid)} identities, need at least p={p}")
        self.p, self.k, self._seed, self._epoch = p, k, seed, 0

    def set_epoch(self, epoch: int) -> None:
        self._epoch = epoch

    @property
    def batch_size(self) -> int:
        return self.p * self.k

    def __len__(self) -> int:
        batches = len(self._by_pid) // self.p
        return batches * self.p * self.k

    def __iter__(self) -> Iterator[int]:
        rng = np.random.default_rng(self._seed * 100_003 + self._epoch)
        pids = list(self._by_pid)
        rng.shuffle(pids)
        for start in range(0, len(pids) - self.p + 1, self.p):
            for pid in pids[start : start + self.p]:
                pool = self._by_pid[pid]
                chosen = rng.choice(pool, size=self.k, replace=len(pool) < self.k)
                yield from (int(i) for i in chosen)
