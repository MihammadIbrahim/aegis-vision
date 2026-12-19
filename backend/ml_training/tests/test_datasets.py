import io
import json
from pathlib import Path

import numpy as np
import pytest
import torch
from PIL import Image

from data_utils.cctv_augment import CctvAugmentConfig, CctvClipAugmenter, cctv_image_transform
from data_utils.common import split_items, stable_split
from data_utils.convert_bgmod_parquet import MappingError
from data_utils.reid_datasets import (
    PKSampler,
    ReidDataset,
    ReidFormatError,
    ReidItem,
    ReidSplits,
    drop_duplicate_images,
    holdout_identities,
    move_test_identities_to_train,
    parse_cuhk03,
    parse_cuhksysu,
    parse_market1501,
    parse_msmt17,
    parse_reid_dataset,
    relabel,
    train_transform,
)
from training_scripts.train_reid_extractor import LeakageError, check_content_leakage, gather_data
from data_utils.video_clips import ClipDataset, ClipSpec, VideoClipReader, list_videos, make_balanced_sampler, split_counts
from data_utils.weapon_dataset import (
    AnnotatedImage,
    Box,
    convert_dataset,
    parse_coco,
    parse_voc,
    read_yolo_split,
    sequence_key,
    verify_layout,
    write_yolo_dataset,
)

# --- splits -------------------------------------------------------------------------------------------


def test_hashed_splits_are_deterministic_and_disjoint() -> None:
    names = [f"video_{i}.mp4" for i in range(300)]
    first = split_items(names, (0.7, 0.15, 0.15), seed=7)
    second = split_items(reversed(names), (0.7, 0.15, 0.15), seed=7)
    assert first == second
    assert set(first["train"]) & set(first["val"]) == set() and set(first["val"]) & set(first["test"]) == set()
    assert 180 < len(first["train"]) < 240  # roughly 70 %
    assert stable_split("x", (0.5, 0.5), 1) in (0, 1)
    with pytest.raises(ValueError):
        stable_split("x", (0.5, 0.6), 1)


# --- weapon datasets --------------------------------------------------------------------------------------


def test_voc_to_yolo_conversion_maps_classes_keeps_negatives_and_writes_data_yaml(voc_dataset: Path, tmp_path: Path) -> None:
    out = tmp_path / "yolo"
    report = convert_dataset(voc_dataset, "voc", out, class_names=["handgun", "knife"], class_map={"pistol": "handgun", "knife": "knife"}, ratios=(0.5, 0.25, 0.25), seed=1)
    assert sum(report.images.values()) == 6 and report.dropped_labels == {"wallet": 2}
    assert sum(report.negatives.values()) == 2  # "d" has nothing; "e" has only a wallet
    layout = verify_layout(out)
    assert set(layout) == {"train", "val", "test"} and sum(v["images"] for v in layout.values()) == 6
    everything = [item for split in ("train", "val", "test") for item in read_yolo_split(out, split)]  # type: ignore[arg-type]
    boxes = {b.label for item in everything for b in item.boxes}
    assert boxes == {"handgun", "knife"}
    pistol = next(item for item in everything if item.path.name.endswith("__a.jpg")).boxes[0]
    assert all(item.path.name.startswith("voc__") for item in everything)  # every file carries its source tag
    assert (round(pistol.x1), round(pistol.y1), round(pistol.x2), round(pistol.y2)) == (10, 10, 40, 30)  # round-trips through normalised text
    # the same seed gives the same split on a second conversion
    again = convert_dataset(voc_dataset, "voc", tmp_path / "yolo2", class_names=["handgun", "knife"], class_map={"pistol": "handgun", "knife": "knife"}, ratios=(0.5, 0.25, 0.25), seed=1)
    assert again.images == report.images


def test_coco_parser_reads_boxes_and_sizes(coco_dataset: Path, tmp_path: Path) -> None:
    items = parse_coco(coco_dataset / "instances_train.json", coco_dataset / "images")
    assert len(items) == 3 and sum(len(i.boxes) for i in items) == 3
    gun = next(b for i in items for b in i.boxes if b.label == "gun")
    assert (gun.x1, gun.y1, gun.x2, gun.y2) == (10, 10, 30, 25)
    report = write_yolo_dataset(items, tmp_path / "out", class_names=["handgun"], class_map={"gun": "handgun"}, ratios=(1.0,))
    assert report.boxes == {"train": 2} and report.dropped_labels == {"person": 1} and report.negatives == {"train": 1}


def test_identically_named_files_from_two_sources_never_overwrite_each_other(voc_dataset: Path, tmp_path: Path) -> None:
    """Two datasets both ship a.jpg … f.jpg with different boxes: both keep their own label file."""
    import shutil

    second = tmp_path / "other_source"
    shutil.copytree(voc_dataset, second)
    for xml in (second / "annotations").glob("*.xml"):  # every box of the second source is a knife
        xml.write_text(xml.read_text(encoding="utf-8").replace("<name>pistol</name>", "<name>knife</name>"), encoding="utf-8")
    out = tmp_path / "merged"
    kwargs = {"class_names": ["handgun", "knife"], "class_map": {"pistol": "handgun", "knife": "knife"}, "ratios": (1.0,)}
    convert_dataset(voc_dataset, "voc", out, **kwargs)  # type: ignore[arg-type]
    convert_dataset(second, "voc", out, **kwargs)  # type: ignore[arg-type]
    labels = {p.name: p.read_text(encoding="utf-8") for p in (out / "labels" / "train").glob("*.txt")}
    assert len(labels) == 12  # 6 + 6: nothing overwritten
    assert labels["voc__train__images__a.txt"].startswith("0 ")  # handgun in the first source
    assert labels["other_source__train__images__a.txt"].startswith("1 ")  # knife in the second


def test_a_name_collision_inside_one_conversion_is_an_error(tmp_path: Path) -> None:
    from data_utils.weapon_dataset import DatasetFormatError

    first, second = tmp_path / "x" / "a.jpg", tmp_path / "y" / "a.jpg"
    items = [AnnotatedImage(first, 10, 10, [Box("gun", 1, 1, 5, 5)]), AnnotatedImage(second, 10, 10, [])]
    with pytest.raises(DatasetFormatError):  # both flatten to the same name when no source root is known
        write_yolo_dataset(items, tmp_path / "out", class_names=["handgun"], class_map={"gun": "handgun"}, ratios=(1.0,))


def test_sequence_split_keeps_every_frame_of_a_video_in_one_split(tmp_path: Path) -> None:
    assert sequence_key(Path("images/train/clip7_frame_0012.jpg")) == sequence_key(Path("images/train/clip7_frame_0099.jpg"))
    assert sequence_key(Path("clip7_frame_0012.jpg")) != sequence_key(Path("clip8_frame_0012.jpg"))
    assert sequence_key(Path("0001.jpg")) == sequence_key(Path("0042.jpg")) != sequence_key(Path("0142.jpg"))
    assert sequence_key(Path("video3/000001.jpg")) != sequence_key(Path("video4/000001.jpg"))  # folder = sequence
    assert sequence_key(Path("cam1-2024/x_1.jpg"), pattern=r"(?P<seq>cam\d+)") == "cam1"
    # 20 videos × 30 consecutive frames: with sequence splitting no video spans two splits
    items = []
    for video in range(20):
        for frame in range(30):
            path = tmp_path / "src" / f"vid{video:02d}_frame_{frame:04d}.jpg"
            items.append(AnnotatedImage(path, 10, 10, [Box("gun", 1, 1, 5, 5)]))
    out = tmp_path / "out"
    report = write_yolo_dataset(items, out, class_names=["handgun"], class_map={"gun": "handgun"}, ratios=(0.6, 0.2, 0.2), seed=3, source_root=tmp_path / "src", source_tag="gdd")
    assert sum(report.images.values()) == 600 and len(report.images) == 3
    split_of_video: dict[str, set[str]] = {}
    for split in ("train", "val", "test"):
        for label in (out / "labels" / split).glob("*.txt"):
            split_of_video.setdefault(label.name.split("__")[2][:5], set()).add(split)
    assert len(split_of_video) == 20 and all(len(splits) == 1 for splits in split_of_video.values())
    # per-frame hashing (the old behaviour) scatters the frames of a video across splits
    leaky = write_yolo_dataset(items, tmp_path / "leaky", class_names=["handgun"], class_map={"gun": "handgun"}, ratios=(0.6, 0.2, 0.2), seed=3, source_root=tmp_path / "src", split_by="file")
    assert sum(leaky.images.values()) == 600


def test_detector_training_finds_the_prepared_data_yaml_without_a_data_key(tmp_path: Path) -> None:
    from training_scripts._ultralytics_common import data_yaml_of

    assert data_yaml_of({"dataset_root": str(tmp_path / "weapons_yolo")}) == (tmp_path / "weapons_yolo" / "data.yaml").resolve()
    assert data_yaml_of({"data": str(tmp_path / "custom.yaml"), "dataset_root": "ignored"}) == (tmp_path / "custom.yaml").resolve()
    with pytest.raises(ValueError):
        data_yaml_of({})
    for name in ("weapon_yolo11.yaml", "human_yolo.yaml"):  # the shipped configs resolve without a data key
        from data_utils.common import load_config

        config = load_config(Path(__file__).resolve().parents[1] / "configs" / name)
        assert data_yaml_of(config).name == "data.yaml"
    assert load_config(Path(__file__).resolve().parents[1] / "configs" / "human_yolo.yaml")["imgsz"] == 640


def test_voc_parser_requires_annotations(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        parse_voc(tmp_path)


# --- video clips ---------------------------------------------------------------------------------------------


def test_rwf_layout_keeps_published_val_as_test_and_slices_a_val_from_train(rwf_dataset: Path) -> None:
    items = list_videos(rwf_dataset, "rwf2000")
    counts = split_counts(items)
    assert counts["test"] == {"violence": 2, "normal": 2}
    assert counts.get("train", {}).get("violence", 0) + counts.get("val", {}).get("violence", 0) == 4
    assert all(i.label == (1 if i.path.name.startswith("Fight_") else 0) for i in items)


def test_frame_rate_normalisation_and_both_backends_agree(rwf_dataset: Path) -> None:
    video = next(rwf_dataset.rglob("*_0.avi"))  # 60 frames at 15 fps
    cv_reader = VideoClipReader(backend="opencv")
    meta = cv_reader.meta(video)
    assert (meta.frames, meta.fps) == (60, 15.0)
    indices = cv_reader.frame_indices(meta, 0, 8, target_fps=7.5)
    assert indices == [0, 2, 4, 6, 8, 10, 12, 14]  # every second frame covers the same wall-clock span
    assert cv_reader.frame_indices(meta, 55, 8, 7.5)[-1] == 59  # padded with the last frame, never past the end
    clip = cv_reader.read_frames(video, indices)
    assert clip.shape == (8, 64, 96, 3) and clip.dtype == np.uint8
    auto = VideoClipReader()
    if auto.backend == "decord":
        other = auto.read_frames(video, indices)
        assert other.shape == clip.shape and abs(int(other.mean()) - int(clip.mean())) <= 2  # codecs differ by rounding only


def test_clip_dataset_shapes_sampling_and_augmentation(rwf_dataset: Path) -> None:
    items = list_videos(rwf_dataset, "rwf2000")
    spec = ClipSpec(clip_len=8, target_fps=10, size=48, resize_short=56, windows_per_video_eval=3, clip_stride_seconds=0.5)
    train = ClipDataset([i for i in items if i.split in ("train", "val")], spec, train=True, augment=CctvAugmentConfig(), seed=3)
    clip, label, video = train[0]
    assert clip.shape == (3, 8, 48, 48) and clip.dtype == torch.float32 and label in (0, 1) and video == 0
    train.set_epoch(1)
    assert not torch.equal(train[0][0], clip)  # a different random window / augmentation per epoch
    evaluation = ClipDataset([i for i in items if i.split == "test"], spec, train=False)
    assert 4 <= len(evaluation) <= 4 * 3 and len(set(evaluation.video_of)) == 4  # windows_per_video_eval is a maximum
    assert evaluation[0][0].shape == (3, 8, 48, 48)
    sampler = make_balanced_sampler(train.labels, seed=0)
    assert len(list(sampler)) == len(train)
    frames = np.random.default_rng(0).integers(0, 255, (4, 32, 32, 3), dtype=np.uint8)
    out = CctvClipAugmenter(CctvAugmentConfig(perspective_p=1.0, low_light_p=1.0))(frames)
    assert out.shape == frames.shape and out.dtype == np.uint8
    assert cctv_image_transform()(image=frames[0])["image"].shape == (32, 32, 3)


def test_other_layouts(tmp_path: Path) -> None:
    from tests.conftest import write_clip

    for folder, base in (("Violence", 200), ("NonViolence", 10)):
        (tmp_path / "rlvs" / folder).mkdir(parents=True)
        for n in range(6):
            write_clip(tmp_path / "rlvs" / folder / f"{folder}_{n}.avi", frames=12, fps=12, base=base + n)
    items = list_videos(tmp_path / "rlvs", "rlvs", ratios=(0.5, 0.25, 0.25))
    assert len(items) == 12 and {i.split for i in items} <= {"train", "val", "test"}
    for folder in ("Fighting", "Normal_Videos_event", "Shoplifting"):
        (tmp_path / "ucf" / folder).mkdir(parents=True)
        write_clip(tmp_path / "ucf" / folder / f"{folder}001.avi", frames=60, fps=12, base=5)
    write_clip(tmp_path / "ucf" / "Fighting" / "Fighting002.avi", frames=12, fps=12, base=9)  # never annotated
    # Without the temporal annotations a UCF violence video is only a weak, whole-video label: it is left out.
    ucf = list_videos(tmp_path / "ucf", "ucfcrime")
    assert {(i.path.parent.name, i.label) for i in ucf} == {("Normal_Videos_event", 0)}  # Shoplifting excluded
    notes = tmp_path / "Temporal_Anomaly_Annotation_for_Testing_Videos.txt"
    notes.write_text("Fighting001.avi  Fighting  40  55  -1  -1\nNormal_Videos_event001.avi  Normal  -1  -1  -1  -1\n")
    ucf = list_videos(tmp_path / "ucf", "ucfcrime", ucf_annotations=notes)
    assert {(i.path.name, i.label, i.segments) for i in ucf} == {
        ("Fighting001.avi", 1, ((40, 55),)),
        ("Normal_Videos_event001.avi", 0, ()),
    }
    spec = ClipSpec(clip_len=4, target_fps=12, size=32, windows_per_video_eval=10, clip_stride_seconds=1 / 12)
    fight = ClipDataset([i for i in ucf if i.label == 1], spec, train=False)
    centres = [s.start_frame + 2 for s in fight.samples]  # clip of 4 frames at full rate: centre = start + 4 // 2
    assert centres and all(40 <= c <= 55 for c in centres)  # every evaluation window shows the annotated fight


# --- Re-ID datasets -------------------------------------------------------------------------------------------------


def test_market_parser_follows_the_protocol(market_dataset: Path) -> None:
    splits = parse_market1501(market_dataset)
    assert splits.summary()["train"] == {"images": 24, "identities": 6, "cameras": 2}
    assert all(i.pid not in (0, -1) for i in splits.train)
    gallery_pids = {i.pid for i in splits.gallery}
    assert 0 in gallery_pids and -1 not in gallery_pids  # distractors kept, junk dropped
    assert {i.camid for i in splits.query} == {1}
    train, query, gallery = holdout_identities(splits.train, 0.34, seed=0)
    held = {i.pid for i in query}
    assert held and held.isdisjoint({i.pid for i in train})
    assert all(q.pid in {g.pid for g in gallery} for q in query)
    relabelled, mapping = relabel(train)
    assert set(mapping.values()) == set(range(len(mapping))) and {i.pid for i in relabelled} == set(range(len(mapping)))


def test_msmt17_and_cuhk03_parsers(tmp_path: Path) -> None:
    root = tmp_path / "msmt"
    (root / "train" / "0001").mkdir(parents=True)
    (root / "test" / "0002").mkdir(parents=True)
    (root / "train" / "0001" / "0001_000_01_0303morning_0015_0.jpg").touch()
    (root / "test" / "0002" / "0002_000_05_0303morning_0015_0.jpg").touch()
    (root / "list_train.txt").write_text("0001/0001_000_01_0303morning_0015_0.jpg 1\n")
    (root / "list_val.txt").write_text("")
    (root / "list_query.txt").write_text("0002/0002_000_05_0303morning_0015_0.jpg 2\n")
    (root / "list_gallery.txt").write_text("0002/0002_000_05_0303morning_0015_0.jpg 2\n")
    msmt = parse_msmt17(root)
    assert msmt.train[0].camid == 1 and msmt.query[0].camid == 5 and msmt.query[0].pid == 2
    cuhk = tmp_path / "cuhk03-np" / "detected"
    for folder in ("bounding_box_train", "query", "bounding_box_test"):
        (cuhk / folder).mkdir(parents=True)
    (cuhk / "bounding_box_train" / "1_001_1_01.png").touch()
    (cuhk / "bounding_box_train" / "2_001_2_01.png").touch()
    (cuhk / "query" / "3_005_1_01.png").touch()
    (cuhk / "bounding_box_test" / "3_005_2_01.png").touch()
    splits = parse_cuhk03(tmp_path / "cuhk03-np")
    assert [(i.pid, i.camid) for i in splits.train] == [(1001, 0), (2001, 3)]  # pair 1 cam 1 → 0; pair 2 cam 2 → 3
    assert splits.query[0].pid == splits.gallery[0].pid == 3005


def _write_image(path: Path, seed: int, size: tuple[int, int] = (64, 128)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(np.random.default_rng(seed).integers(0, 255, (size[1], size[0], 3), dtype=np.uint8)).save(path)


def test_partial_msmt17_cuhk03_json_cuhksysu_and_train_only_market(tmp_path: Path) -> None:
    msmt = tmp_path / "msmt"
    (msmt / "test" / "0002").mkdir(parents=True)
    (msmt / "test" / "0002" / "0002_000_05_0303morning_0015_0.jpg").touch()
    (msmt / "test" / "0002" / "0002_001_06_0303morning_0016_0_ex.jpg").touch()
    (msmt / "list_train.txt").write_text("0001/0001_000_01_0303morning_0015_0.jpg 1\n")  # train/ images absent
    (msmt / "list_val.txt").write_text("")
    (msmt / "list_query.txt").write_text("0002/0002_000_05_0303morning_0015_0.jpg 2\n0002/0002_009_05_x_0_0.jpg 2\n")
    (msmt / "list_gallery.txt").write_text("0002/0002_001_06_0303morning_0016_0_ex.jpg 2\n")
    listed = parse_reid_dataset(msmt, "msmt17")  # without skip_missing, absent files stay listed (complete copies)
    assert len(listed.train) == 1 and not listed.train[0].path.is_file()
    with pytest.raises(ReidFormatError):
        parse_msmt17(tmp_path / "nowhere")
    partial = parse_msmt17(msmt, skip_missing=True)
    assert partial.train == [] and len(partial.query) == 1 and partial.gallery[0].camid == 6
    assert partial.missing == {"list_train.txt": 1, "list_query.txt": 1}

    cuhk = tmp_path / "CUHK03"
    for variant in ("detected", "labeled"):
        for name in ("1_001_1_01.png", "1_001_2_06.png", "1_003_1_01.png", "1_003_2_06.png"):
            (cuhk / f"images_{variant}").mkdir(parents=True, exist_ok=True)
            (cuhk / f"images_{variant}" / name).touch()
        split = {"train": [[f".\\data\\cuhk03\\images_{variant}\\1_001_1_01.png", 0, 1], [f".\\data\\cuhk03\\images_{variant}\\1_001_2_06.png", 0, 2]],
                 "query": [[f".\\data\\cuhk03\\images_{variant}\\1_003_1_01.png", 3, 1]], "gallery": [[f".\\data\\cuhk03\\images_{variant}\\1_003_2_06.png", 3, 2]]}
        (cuhk / f"splits_new_{variant}.json").write_text(json.dumps([split]))
    detected, labeled = parse_cuhk03(cuhk, variant="detected"), parse_cuhk03(cuhk, variant="labeled")
    assert [(i.pid, i.camid) for i in detected.train] == [(1001, 0), (1001, 1)] and detected.query[0].pid == 1003
    assert {i.pid for i in labeled.train} == {i.pid for i in detected.train}  # same people, same ids
    assert detected.train[0].path.parent.name == "images_detected"

    sysu = tmp_path / "CUHK-SYSU" / "cropped_images"
    sysu.mkdir(parents=True)
    for name in ("p1_s10_1.jpg", "p1_s11_2.jpg", "p2_s12_1.jpg", "p3_s13_1.jpg", "p3_s14_2.jpg", "p3_s15_3.jpg"):
        (sysu / name).touch()
    crops = parse_cuhksysu(sysu.parent)
    assert {i.pid for i in crops.train} == {1, 3} and crops.query == [] and crops.missing == {"identities_below_min_images": 1}
    assert {i.camid for i in crops.train if i.pid == 3} == {13, 14, 15}

    market = tmp_path / "Market-1501" / "bounding_box_train"
    market.mkdir(parents=True)
    (market / "0002_c1_016620005.jpg").touch()
    only = parse_market1501(market.parent, train_only=True)
    assert len(only.train) == 1 and only.train[0].camid == 1 and only.query == only.gallery == []


def test_test_identity_split_and_source_aware_holdout() -> None:
    query = [ReidItem(Path(f"q{p}.jpg"), p, 1) for p in range(40)]
    gallery = [ReidItem(Path(f"g{p}_{n}.jpg"), p, 2) for p in range(40) for n in range(2)]
    moved = move_test_identities_to_train(ReidSplits([], query, gallery), 0.5, seed=1, key="msmt17")
    train_pids, test_pids = {i.pid for i in moved.train}, {i.pid for i in moved.query + moved.gallery}
    assert train_pids and test_pids and train_pids.isdisjoint(test_pids) and train_pids | test_pids == set(range(40))
    assert move_test_identities_to_train(ReidSplits([], query, gallery), 0.5, seed=1, key="msmt17").train == moved.train
    items = []
    for pid in range(60):
        items += [ReidItem(Path(f"real{pid}_c{c}.jpg"), pid, c, source="market") for c in (1, 2)]
        items += [ReidItem(Path(f"bg{pid}.png"), pid, 1, source="bgmod", synthetic=True)]
    items += [ReidItem(Path(f"sysu{pid}_{n}.jpg"), 1000 + pid, 7, source="sysu") for pid in range(60) for n in range(2)]
    kept, val_q, val_g = holdout_identities(items, 0.3, seed=0, val_sources=["market"])
    held = {i.pid for i in val_q + val_g}
    assert held and all(i.source == "market" and not i.synthetic for i in val_q + val_g)
    assert held.isdisjoint({i.pid for i in kept})  # the synthetic copies of a held-out person left training too
    assert all(i.pid < 1000 for i in val_q + val_g)  # CUHK-SYSU-like source never held out


def test_drop_duplicate_images_removes_ambiguous_crops(tmp_path: Path) -> None:
    for name, seed in (("a.jpg", 1), ("b.jpg", 1), ("c.jpg", 2), ("d.jpg", 2), ("e.jpg", 3), ("f.jpg", 4)):
        _write_image(tmp_path / name, seed)
    item = lambda name, pid: ReidItem(tmp_path / name, pid, 1)  # noqa: E731
    splits = ReidSplits(train=[item("a.jpg", 1)], query=[item("c.jpg", 5), item("e.jpg", 6)], gallery=[item("b.jpg", 2), item("d.jpg", 5), item("f.jpg", 6)])
    cache = tmp_path / "cache.json"
    clean, report = drop_duplicate_images(splits, cache_path=cache)
    assert report == {"duplicate_groups": 2, "cross_identity_groups": 1, "dropped_cross_identity": 2, "dropped_same_identity": 1}
    assert clean.train == [] and [i.path.name for i in clean.gallery] == ["d.jpg", "f.jpg"] and [i.path.name for i in clean.query] == ["e.jpg"]
    assert cache.is_file() and drop_duplicate_images(splits, cache_path=cache)[1] == report  # cached digests give the same answer


def _sources_config(root: Path, **overrides: object) -> dict:
    sources = [
        {"name": "msmt17", "root": str(root / "MSMT17"), "layout": "msmt17", "skip_missing": True, "test_identities_to_train": 0.5},
        {"name": "market1501", "root": str(root / "Market-1501"), "layout": "market1501", "train_only": True, "namespace": "market1501"},
        {"name": "market1501_bgmod", "root": str(root / "BgMod"), "layout": "market1501", "train_only": True, "namespace": "market1501", "synthetic": True, "holdout": False, "subset_of": "market1501"},
        {"name": "cuhksysu", "root": str(root / "CUHK-SYSU"), "layout": "cuhksysu", "train_only": True, "holdout": False},
    ]
    return {"seed": 3, "data": {"holdout_identity_fraction": 0.3, "test_sets": ["msmt17"], "sources": sources, **overrides}}


def _make_sources(root: Path) -> None:
    lines_q, lines_g = [], []
    for pid in range(30):
        for n, cam in enumerate((1, 2, 3)):
            name = f"{pid:04d}/{pid:04d}_{n:03d}_{cam:02d}_0303morning_0001_0.jpg"
            _write_image(root / "MSMT17" / "test" / name, seed=pid * 10 + n)
            (lines_q if n == 0 else lines_g).append(f"{name} {pid}")
    (root / "MSMT17" / "list_train.txt").write_text("")
    (root / "MSMT17" / "list_query.txt").write_text("\n".join(lines_q))
    (root / "MSMT17" / "list_gallery.txt").write_text("\n".join(lines_g))
    for pid in range(2, 42, 2):
        for cam in (1, 2):
            _write_image(root / "Market-1501" / "bounding_box_train" / f"{pid:04d}_c{cam}_00{pid}.jpg", seed=1000 + pid * 3 + cam)
        _write_image(root / "BgMod" / "bounding_box_train" / f"{pid:04d}_c1_bgmod_{pid}.png", seed=5000 + pid)
    for pid in range(1, 21):
        for n in (1, 2):
            _write_image(root / "CUHK-SYSU" / "cropped_images" / f"p{pid}_s{pid * 10 + n}_{n}.jpg", seed=9000 + pid * 3 + n)


def test_gather_sources_enforces_the_leakage_guards(tmp_path: Path) -> None:
    _make_sources(tmp_path)
    train, val_q, val_g, tests, info = gather_data(_sources_config(tmp_path))
    val = val_q + val_g
    assert list(tests) == ["msmt17"] and tests["msmt17"]["query"] and tests["msmt17"]["gallery"]
    assert val and all(i.source in ("msmt17", "market1501") and not i.synthetic for i in val)
    test_pids = {i.pid for i in tests["msmt17"]["query"] + tests["msmt17"]["gallery"]}
    assert test_pids.isdisjoint({i.pid for i in train}) and test_pids.isdisjoint({i.pid for i in val})
    market_ids = {i.pid for i in train + val if i.source == "market1501"}
    assert {i.pid for i in train if i.source == "market1501_bgmod"} <= market_ids  # shared namespace
    assert not ({i.pid for i in val} & {i.pid for i in train if i.source == "market1501_bgmod"})  # held-out copies dropped
    assert info["sources"]["cuhksysu"]["in_validation"] is False and info["sources"]["market1501_bgmod"]["synthetic"] is True
    assert check_content_leakage(train, val, tests)["shared"] == 0

    # A training source that shares a namespace with a test source drops that source's test people when told to.
    config = _sources_config(tmp_path)
    test_pid_names = sorted({i.path.parent.name for i in tests["msmt17"]["query"]})
    extra = tmp_path / "MSMT17_copy"
    for folder in test_pid_names[:2]:
        for image in (tmp_path / "MSMT17" / "test" / folder).iterdir():
            (extra / "test" / folder).mkdir(parents=True, exist_ok=True)
            (extra / "test" / folder / image.name).write_bytes(image.read_bytes()[:-1] + b"\x00")
    lines = [f"{folder}/{image.name} {int(folder)}" for folder in test_pid_names[:2] for image in sorted((extra / "test" / folder).iterdir())]
    for name in ("list_query.txt", "list_val.txt", "list_gallery.txt"):
        (extra / name).write_text("")
    (extra / "list_train.txt").write_text("\n".join(lines))
    (extra / "train").symlink_to(extra / "test")
    copy = {"name": "msmt17_copy", "root": str(extra), "layout": "msmt17", "namespace": "msmt17", "train_only": True}
    with pytest.raises(LeakageError):
        gather_data({**config, "data": {**config["data"], "sources": config["data"]["sources"] + [copy]}})
    copy["exclude_test_identities_of"] = ["msmt17"]
    _, _, _, _, guarded = gather_data({**config, "data": {**config["data"], "sources": config["data"]["sources"] + [copy]}})
    assert guarded["sources"]["msmt17_copy"]["excluded_test_identities"] == 2 and guarded["sources"]["msmt17_copy"]["train_images"] == 0

    # A byte-identical copy of a test image on the training side is refused.
    leaked = tests["msmt17"]["gallery"][0].path
    (tmp_path / "CUHK-SYSU" / "cropped_images" / "p99_s1_1.jpg").write_bytes(leaked.read_bytes())
    (tmp_path / "CUHK-SYSU" / "cropped_images" / "p99_s2_2.jpg").write_bytes(b"other")
    train, val_q, val_g, tests, _ = gather_data(_sources_config(tmp_path))
    with pytest.raises(LeakageError):
        check_content_leakage(train, val_q + val_g, tests)

    # A synthetic identity that is not a Market identity is refused.
    _write_image(tmp_path / "BgMod" / "bounding_box_train" / "0777_c1_bgmod_1.png", seed=1)
    with pytest.raises(LeakageError):
        gather_data(_sources_config(tmp_path))


def test_bgmod_converter_restores_market_ids_from_pixels(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from data_utils.convert_bgmod_parquet import convert

    market, rng = tmp_path / "market", np.random.default_rng(0)
    originals = {}
    for market_pid in (2, 7, 11):
        for cam in (1, 2):
            for n in range(2):
                path = market / f"{market_pid:04d}_c{cam}_{n:09d}.jpg"
                path.parent.mkdir(parents=True, exist_ok=True)
                Image.fromarray(rng.integers(0, 255, (128, 64, 3), dtype=np.uint8)).save(path, quality=95)
                originals[(market_pid, cam, n)] = np.asarray(Image.open(path).convert("RGB"))  # decoded pixels

    def edited(array: np.ndarray, colour: int) -> bytes:
        out = array.copy()
        mask = np.ones(out.shape[:2], bool)
        mask[20:108, 12:52] = False  # the "person" keeps its pixels
        out[mask] = colour
        buffer = io.BytesIO()
        Image.fromarray(out).save(buffer, format="PNG")
        return buffer.getvalue()

    renumber = {11: 0, 2: 1, 7: 2}  # the release renumbers people (not in id order)
    rows = [{"image": {"bytes": edited(a, c), "path": None}, "pid": renumber[p], "camid": cam - 1} for (p, cam, n), a in originals.items() for c in (0, 128, 255)]
    data = tmp_path / "data"
    data.mkdir()
    pq.write_table(pa.Table.from_pylist(rows), data / "bounding_box_train-00000-of-00001.parquet", row_group_size=7)
    other = [{"image": {"bytes": edited(rng.integers(0, 255, (128, 64, 3), dtype=np.uint8), 0), "path": None}, "pid": 0, "camid": 0} for _ in range(4)]
    pq.write_table(pa.Table.from_pylist(other), data / "query-00000-of-00001.parquet", row_group_size=1)

    report = convert(data, market, tmp_path / "out", fraction=0.5, seed=0, votes=3, probe=4)
    assert report["mapping"] == {"0": 11, "1": 2, "2": 7} and report["unmapped_identities"] == 0
    assert report["test_probe"] == {"probed": 4, "confident_matches": 0, "max_score": report["test_probe"]["max_score"]}
    written = sorted((tmp_path / "out" / "bounding_box_train").iterdir())
    assert written and len(written) == report["written_images"]
    assert {int(p.name[:4]) for p in written} <= {2, 7, 11} and all(p.suffix == ".png" for p in written)
    assert convert(data, market, tmp_path / "out", fraction=0.5, seed=0, votes=3, probe=4)["finished_at"] == report["finished_at"]  # idempotent

    # Market's test people in the training copy are refused by the probe.
    pq.write_table(pa.Table.from_pylist([{"image": {"bytes": edited(originals[(2, 1, 0)], 0), "path": None}, "pid": 0, "camid": 0}]), data / "query-00000-of-00001.parquet")
    with pytest.raises(MappingError):
        convert(data, market, tmp_path / "out2", fraction=0.5, seed=0, votes=3, probe=4)


def test_pk_sampler_and_train_transform(market_dataset: Path) -> None:
    splits = parse_market1501(market_dataset)
    items, _ = relabel(splits.train)
    sampler = PKSampler([i.pid for i in items], p=3, k=4, seed=0)
    indices = list(sampler)
    assert len(indices) == len(sampler) == 6 // 3 * 12
    for start in range(0, len(indices), 12):
        batch = [items[i].pid for i in indices[start : start + 12]]
        assert len(set(batch)) == 3 and all(batch.count(pid) == 4 for pid in set(batch))
    sampler.set_epoch(1)
    assert list(sampler) != indices
    with pytest.raises(ValueError):
        PKSampler([0, 0, 1, 1], p=3, k=2)
    tensor, pid, camid = ReidDataset(items, train_transform(256, 128))[0]
    assert tensor.shape == (3, 256, 128) and isinstance(pid, int) and camid in (1, 2)
