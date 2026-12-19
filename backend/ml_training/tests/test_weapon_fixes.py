"""Weapon-detection pre-training fixes: content-hash dedupe and split-leakage proof, case-insensitive and strict label
mapping, location-based VOC pairing with real image sizes, and false-alarm-capped threshold calibration (CPU only)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

from data_utils.common import load_config
from data_utils.weapon_dataset import (
    AnnotatedImage,
    Box,
    DatasetFormatError,
    UnknownLabelError,
    _image_size,
    check_split_leakage,
    convert_dataset,
    dedupe_by_content,
    parse_voc,
    read_yolo_split,
    verify_layout,
    write_yolo_dataset,
)
from evaluation.metrics_detection import GroundTruth, Prediction, best_threshold_by_f1, calibrate_thresholds
from training_scripts.train_weapon_detector import prepare

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
NAMES = ["handgun", "knife"]
MAP = {"pistol": "handgun", "knife": "knife"}


def _jpg(path: Path, *, seed: int, size: tuple[int, int] = (96, 64)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    cv2.imwrite(str(path), rng.integers(0, 255, (size[1], size[0], 3), dtype=np.uint8))
    return path


def _xml(path: Path, filename: str, objects: list[tuple[str, int, int, int, int]], size: tuple[int, int] = (96, 64)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(
        f"<object><name>{n}</name><bndbox><xmin>{a}</xmin><ymin>{b}</ymin><xmax>{c}</xmax><ymax>{d}</ymax></bndbox></object>"
        for n, a, b, c, d in objects
    )
    path.write_text(
        f"<annotation><filename>{filename}</filename><size><width>{size[0]}</width><height>{size[1]}</height></size>{body}</annotation>",
        encoding="utf-8",
    )
    return path


def _voc_source(root: Path, objects: dict[str, list[tuple[str, int, int, int, int]]], *, seed: int = 0) -> Path:
    for index, (stem, boxes) in enumerate(objects.items()):
        _jpg(root / "images" / f"{stem}.jpg", seed=seed + index)
        _xml(root / "annotations" / f"{stem}.xml", f"{stem}.jpg", boxes)
    return root


def _config(tmp_path: Path, sources: list[dict[str, object]], **extra: object) -> dict[str, object]:
    return {"dataset_root": str(tmp_path / "out"), "classes": NAMES, "split_ratios": [0.6, 0.2, 0.2], "seed": 3, "sources": sources, **extra}


def _all_hashes(root: Path) -> dict[str, set[str]]:
    from data_utils.common import sha256_of

    return {s: {sha256_of(p) for p in (root / "images" / s).iterdir()} for s in ("train", "val", "test")}


# --- 1. cross-source content-hash dedupe and the leakage proof ---------------------------------------------------


def test_prepare_keeps_one_copy_of_a_picture_shipped_by_two_sources_and_proves_no_split_overlap(tmp_path: Path) -> None:
    objects = {f"img{i:02d}": [("pistol", 10, 10, 40, 30)] if i % 2 else [("knife", 5, 5, 20, 40)] for i in range(20)}
    first = _voc_source(tmp_path / "OD", objects)
    second = tmp_path / "Sohas"
    shutil.copytree(first, second)  # the same 20 pictures, byte for byte, under another dataset's name
    for i in range(20, 25):  # plus 5 pictures only the second source has
        _jpg(second / "images" / f"img{i:02d}.jpg", seed=1000 + i)
        _xml(second / "annotations" / f"img{i:02d}.xml", f"img{i:02d}.jpg", [("knife", 1, 1, 20, 20)])
    config = _config(tmp_path, [{"path": str(first), "format": "voc", "class_map": MAP}, {"path": str(second), "format": "voc", "class_map": MAP}])
    summary = prepare(config)
    assert summary["dedupe"]["removed"] == 20 and summary["dedupe"]["removed_cross_source"] == 20
    assert summary["dedupe"]["removed_per_source"] == {"Sohas": 20} and summary["dedupe"]["unique"] == 25
    assert summary["images_written_this_run"] == 25 == summary["images_on_disk"]
    leakage = summary["leakage"]
    assert leakage["leak_free"] and set(leakage["cross_split_overlap"].values()) == {0}
    assert set(leakage["duplicates_within_split"].values()) == {0}
    hashes = _all_hashes(tmp_path / "out")  # independent check of the written layout
    assert not (hashes["train"] & hashes["val"]) and not (hashes["train"] & hashes["test"]) and not (hashes["val"] & hashes["test"])
    report = json.loads((tmp_path / "out" / "conversion_report.json").read_text(encoding="utf-8"))
    assert report["dedupe"]["removed"] == 20 and report["leakage"]["leak_free"] is True
    verify_layout(tmp_path / "out", check_leakage=True)  # passes


def test_a_source_that_ships_one_picture_in_its_train_and_test_folders_cannot_leak(tmp_path: Path) -> None:
    src = tmp_path / "gdd"
    for split in ("train", "test"):
        _jpg(src / "images" / split / "frame_0001.jpg", seed=7)  # identical bytes in both published splits
        (src / "labels" / split).mkdir(parents=True, exist_ok=True)
        (src / "labels" / split / "frame_0001.txt").write_text("0 0.5 0.5 0.2 0.2\n", encoding="utf-8")
    _jpg(src / "images" / "train" / "frame_0500.jpg", seed=8)
    source = {"path": str(src), "format": "yolo", "source_names": ["gun", "person"], "class_map": {"gun": "handgun"}, "respect_source_splits": True}
    without = _config(tmp_path, [source], dedupe_by_content=False)
    with pytest.raises(DatasetFormatError, match="leakage"):
        prepare(without)  # the copy lands in train AND test: the post-prepare proof refuses it
    leaked = json.loads((tmp_path / "out" / "conversion_report.json").read_text(encoding="utf-8"))
    assert leaked["leakage"]["leak_free"] is False and leaked["leakage"]["cross_split_overlap"]["train-test"] == 1
    shutil.rmtree(tmp_path / "out")
    summary = prepare(_config(tmp_path, [source]))  # default: dedupe on
    assert summary["dedupe"]["removed"] == 1 and summary["dedupe"]["removed_cross_source"] == 0
    assert summary["leakage"]["leak_free"] and summary["images_on_disk"] == 2


def test_dedupe_keeps_the_labelled_copy_over_an_unlabelled_one(tmp_path: Path) -> None:
    picture = _jpg(tmp_path / "a" / "x.jpg", seed=1)
    twin = tmp_path / "b" / "y.jpg"
    twin.parent.mkdir()
    shutil.copy2(picture, twin)
    negative_first = ("first", [AnnotatedImage(twin, 96, 64, [Box("wallet", 1, 1, 9, 9)])], MAP)
    positive_second = ("second", [AnnotatedImage(picture, 96, 64, [Box("Pistol", 1, 1, 30, 30)])], MAP)
    kept, report = dedupe_by_content([negative_first, positive_second])
    assert kept == [[], positive_second[1]]  # a weapon picture is never kept as a "negative" copy
    assert report.removed == 1 and report.label_conflicts == 1 and report.examples[0]["label_conflict"] is True


def test_the_leakage_check_and_stale_files_are_errors(tmp_path: Path) -> None:
    source = _voc_source(tmp_path / "voc", {"a": [("pistol", 1, 1, 20, 20)], "b": []})
    config = _config(tmp_path, [{"path": str(source), "format": "voc", "class_map": MAP}])
    prepare(config)
    out = tmp_path / "out"
    some = next(p for s in ("train", "val", "test") for p in (out / "images" / s).iterdir())
    other_split = next(s for s in ("train", "val", "test") if s != some.parent.name)
    shutil.copy2(some.resolve(), out / "images" / other_split / "planted.jpg")
    result = check_split_leakage(out)
    assert result["leak_free"] is False and sum(result["cross_split_overlap"].values()) == 1
    with pytest.raises(DatasetFormatError):
        check_split_leakage(out, raise_on_leak=True)
    with pytest.raises(DatasetFormatError):
        verify_layout(out, check_leakage=True)
    (out / "images" / other_split / "planted.jpg").unlink()
    _jpg(out / "images" / "train" / "left_from_an_old_run.jpg", seed=99)  # no label file either
    assert verify_layout(out)["train"]["missing_label_files"] == 1  # counted, no longer a crash
    with pytest.raises(DatasetFormatError, match="earlier prepare"):
        prepare(config)  # a re-run into a folder holding files it did not write


def test_two_sources_with_one_tag_are_refused(tmp_path: Path) -> None:
    a = _voc_source(tmp_path / "x" / "data", {"a": []})
    b = _voc_source(tmp_path / "y" / "data", {"b": []}, seed=5)
    with pytest.raises(ValueError, match="tag"):
        prepare(_config(tmp_path, [{"path": str(a), "format": "voc", "class_map": MAP}, {"path": str(b), "format": "voc", "class_map": MAP}]))


# --- 2. case-insensitive mapping, ignore_labels and the strict guard -----------------------------------------------


def test_labels_are_mapped_case_insensitively(tmp_path: Path) -> None:
    source = _voc_source(tmp_path / "voc", {"a": [("Pistol", 10, 10, 40, 30)], "b": [(" KNIFE ", 5, 5, 20, 40)], "c": [("PISTOL", 1, 1, 9, 9)]})
    report = convert_dataset(source, "voc", tmp_path / "out", class_names=NAMES, class_map=MAP, ratios=(1.0,))
    assert report.dropped_labels == {} and report.boxes == {"train": 3} and report.negatives == {}
    labels = {b.label for item in read_yolo_split(tmp_path / "out", "train") for b in item.boxes}
    assert labels == {"handgun", "knife"}  # the old exact-match lookup turned all three into negatives


def test_strict_labels_fail_loudly_on_an_unmapped_label_and_write_nothing(tmp_path: Path) -> None:
    clean = _voc_source(tmp_path / "clean", {"a": [("pistol", 1, 1, 20, 20)], "b": [("Billete", 1, 1, 20, 20)]})
    odd = _voc_source(tmp_path / "odd", {"c": [("Revolver", 1, 1, 20, 20)]}, seed=9)
    sources = [{"path": str(clean), "format": "voc", "class_map": MAP}, {"path": str(odd), "format": "voc", "class_map": MAP}]
    with pytest.raises(UnknownLabelError, match="revolver"):
        prepare(_config(tmp_path, sources, strict_labels=True, ignore_labels=["billete"]))
    assert not (tmp_path / "out").exists()  # checked across every source before the first file is written
    # the same label without strict mode is dropped as before (backward compatible), and the image becomes a negative
    report = write_yolo_dataset(parse_voc(odd), tmp_path / "loose", class_names=NAMES, class_map=MAP, ratios=(1.0,))
    assert report.dropped_labels == {"Revolver": 1} and report.negatives == {"train": 1}
    with pytest.raises(UnknownLabelError):
        write_yolo_dataset(parse_voc(odd), tmp_path / "strict", class_names=NAMES, class_map=MAP, ratios=(1.0,), strict_labels=True)
    # ignore_labels (any case) keeps a look-alike object as a hard negative under strict mode
    summary = prepare(_config(tmp_path, sources[:1], strict_labels=True, ignore_labels=["BILLETE"]))
    only = next(iter(summary["sources"].values()))
    assert only["ignored_labels"] == {"Billete": 1} and sum(only["negatives"].values()) == 1


def test_a_class_map_that_maps_one_label_two_ways_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="both"):
        write_yolo_dataset([], tmp_path / "out", class_names=NAMES, class_map={"Gun": "handgun", "gun": "knife"}, ratios=(1.0,))


def test_the_shipped_weapon_config_is_strict_ram_safe_and_capped() -> None:
    config = load_config(CONFIGS / "weapon_yolo11.yaml")
    assert config["strict_labels"] is True and config["dedupe_by_content"] is True
    assert config["workers"] == 2 and config["batch"] == 16 and config["cache"] is False
    assert config["eval"]["max_fp_per_1000_negatives"] == 20.0
    assert config["classes"] == ["handgun", "knife"]
    ignored = {label.lower() for label in config["ignore_labels"]}
    assert {"billete", "monedero", "tarjeta", "smartphone", "person"} <= ignored  # OD/Sohas look-alikes, GDD persons
    for source in config["sources"]:  # no weapon label is ignored by mistake
        assert not ({k.lower() for k in source["class_map"]} & ignored)
    assert "max_fp_per_1000_negatives" not in (load_config(CONFIGS / "human_yolo.yaml").get("eval") or {})


# --- 3. VOC pairing by location and real image sizes ------------------------------------------------------------


def test_same_named_files_in_two_folders_pair_with_their_own_image(tmp_path: Path) -> None:
    root = tmp_path / "voc"
    for folder, label, seed in (("pistols", "pistol", 1), ("knives", "knife", 2)):  # XML next to its image
        _jpg(root / folder / "0001.jpg", seed=seed)
        _xml(root / folder / "0001.xml", "0001.jpg", [(label, 1, 1, 20, 20)])
    for folder, label, seed in (("guns", "pistol", 3), ("blades", "knife", 4)):  # mirrored annotations/ ↔ images/
        _jpg(root / "images" / folder / "0002.jpg", seed=seed)
        _xml(root / "annotations" / folder / "0002.xml", "0002.jpg", [(label, 1, 1, 20, 20)])
    items = {item.path.relative_to(root).as_posix(): item.boxes[0].label for item in parse_voc(root)}
    assert items == {
        "pistols/0001.jpg": "pistol", "knives/0001.jpg": "knife",
        "images/guns/0002.jpg": "pistol", "images/blades/0002.jpg": "knife",
    }  # the old name-only index paired both 0001.xml files with the same picture


def test_an_ambiguous_bare_name_is_an_error_and_a_unique_one_still_pairs(tmp_path: Path) -> None:
    root = tmp_path / "voc"
    _jpg(root / "cam_a" / "0001.jpg", seed=1)
    _jpg(root / "cam_b" / "0001.jpg", seed=2)
    _xml(root / "notes" / "0001.xml", "0001.jpg", [("pistol", 1, 1, 20, 20)])
    with pytest.raises(DatasetFormatError, match="matches 2 images"):
        parse_voc(root)
    unique = tmp_path / "voc2"
    _jpg(unique / "pictures" / "x.jpg", seed=3)
    _xml(unique / "notes" / "x.xml", "x.jpg", [("pistol", 1, 1, 20, 20)])
    assert [i.path.name for i in parse_voc(unique)] == ["x.jpg"]
    twice = tmp_path / "voc3"
    _jpg(twice / "images" / "y.jpg", seed=4)
    _xml(twice / "images" / "y.xml", "y.jpg", [])
    _xml(twice / "annotations" / "y.xml", "y.jpg", [])
    with pytest.raises(DatasetFormatError, match="both annotate"):
        parse_voc(twice)


def test_sizes_come_from_the_image_not_the_xml(tmp_path: Path) -> None:
    root = tmp_path / "voc"
    _jpg(root / "images" / "zero.jpg", seed=1)
    _xml(root / "annotations" / "zero.xml", "zero.jpg", [("pistol", 10, 10, 40, 30)], size=(0, 0))
    _jpg(root / "images" / "wrong.jpg", seed=2)
    _xml(root / "annotations" / "wrong.xml", "wrong.jpg", [("knife", 10, 10, 40, 30)], size=(640, 480))
    (root / "images" / "broken.jpg").write_bytes(b"not a jpeg at all")
    _xml(root / "annotations" / "broken.xml", "broken.jpg", [("pistol", 1, 1, 5, 5)])
    _jpg(root / "images" / "outside.jpg", seed=3)
    _xml(root / "annotations" / "outside.xml", "outside.jpg", [("pistol", 200, 200, 300, 300)])
    _xml(root / "annotations" / "orphan.xml", "orphan.jpg", [("pistol", 1, 1, 5, 5)])
    report = convert_dataset(root, "voc", tmp_path / "out", class_names=NAMES, class_map=MAP, ratios=(1.0,))
    items = {i.path.name: i for i in parse_voc(root)}
    assert set(items) == {"zero.jpg", "wrong.jpg", "outside.jpg"}  # the unreadable image is dropped, not fatal
    assert all((i.width, i.height) == (96, 64) for i in items.values())
    counts = report.parse["counts"]
    assert counts["unreadable_image"] == 1 and counts["xml_without_image"] == 1
    assert counts["xml_size_missing_or_zero"] == 1 and counts["xml_size_mismatch"] == 1
    # the weapon box that misses the 96x64 picture would leave a weapon unlabelled: the image is left out entirely
    assert report.boxes_outside_image == 1 and report.images_dropped_bad_box == 1 and report.images == {"train": 2}
    label = (tmp_path / "out" / "labels" / "train" / "voc__train__images__zero.txt").read_text(encoding="utf-8").split()
    assert [float(v) for v in label[1:]] == pytest.approx([25 / 96, 20 / 64, 30 / 96, 20 / 64], abs=1e-6)  # real size


def test_image_size_reads_the_header_and_applies_exif_rotation_like_cv2(tmp_path: Path) -> None:
    plain = _jpg(tmp_path / "plain.jpg", seed=1, size=(120, 50))
    rotated = tmp_path / "rotated.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6  # "rotate 90° clockwise to display"
    Image.fromarray(np.zeros((50, 120, 3), np.uint8)).save(rotated, exif=exif)
    for path in (plain, rotated):
        decoded = cv2.imread(str(path))
        assert _image_size(path) == (decoded.shape[1], decoded.shape[0])
    assert _image_size(rotated) == (50, 120)
    (tmp_path / "bad.png").write_bytes(b"\x89PNG broken")
    with pytest.raises(DatasetFormatError):
        _image_size(tmp_path / "bad.png")


# --- 4. false-alarm-capped thresholds ------------------------------------------------------------------------------


def _one_class_case() -> tuple[list[Prediction], list[GroundTruth], list[str]]:
    """10 knives (6 found at 0.9, 4 at 0.5); 100 empty frames, 30 with a 0.3 false knife and 3 with a 0.6 one."""
    box = (10.0, 10.0, 30.0, 30.0)
    truths = [GroundTruth(f"p{i}", "knife", box) for i in range(10)]
    preds = [Prediction(f"p{i}", "knife", 0.9 if i < 6 else 0.5, box) for i in range(10)]
    preds += [Prediction(f"n{i}", "knife", 0.3, box) for i in range(30)]
    preds += [Prediction(f"n{i}", "knife", 0.6, box) for i in range(30, 33)]
    return preds, truths, [f"p{i}" for i in range(10)] + [f"n{i}" for i in range(100)]


def test_the_cap_moves_the_threshold_to_the_best_f1_that_respects_it() -> None:
    preds, truths, ids = _one_class_case()
    free = calibrate_thresholds(preds, truths, class_names=["knife"], image_ids=ids)
    assert free.thresholds() == {"knife": best_threshold_by_f1(preds, truths, label="knife")[0]} == {"knife": 0.35}
    assert free.combined_fp_per_1000_negatives == pytest.approx(30.0) and free.cap_met  # no cap asked for
    capped = calibrate_thresholds(preds, truths, class_names=["knife"], image_ids=ids, max_fp_per_1000_negatives=20.0)
    choice = capped.per_class["knife"]
    assert choice.threshold == 0.65 and choice.fp_per_1000_negatives == 0.0 and choice.cap_met and capped.cap_met
    assert choice.f1 == pytest.approx(0.75)  # the best F1 among thresholds with <= 20 alarms per 1,000 empty frames
    impossible = calibrate_thresholds(preds, truths, class_names=["knife"], image_ids=ids[:10], max_fp_per_1000_negatives=20.0)
    assert impossible.cap_met is False and impossible.notes  # no negative frames: the cap cannot be verified


def test_the_cap_holds_for_all_classes_together() -> None:
    """Each class alone gives 15 alarms / 1,000 empty frames (under a cap of 20) but on different frames: 30 together."""
    box = (10.0, 10.0, 30.0, 30.0)
    truths, preds = [], []
    for name, prefix, fp_frames in (("handgun", "h", range(0, 3)), ("knife", "k", range(100, 103))):
        truths += [GroundTruth(f"{prefix}{i}", name, box) for i in range(10)]
        preds += [Prediction(f"{prefix}{i}", name, 0.9 if i < 5 else 0.5, box) for i in range(10)]
        preds += [Prediction(f"n{i}", name, 0.6, box) for i in fp_frames]
    ids = [f"h{i}" for i in range(10)] + [f"k{i}" for i in range(10)] + [f"n{i}" for i in range(200)]
    free = calibrate_thresholds(preds, truths, class_names=NAMES, image_ids=ids)
    assert free.combined_fp_per_1000_negatives == pytest.approx(30.0)
    capped = calibrate_thresholds(preds, truths, class_names=NAMES, image_ids=ids, max_fp_per_1000_negatives=20.0)
    assert capped.cap_met and capped.combined_fp_per_1000_negatives == pytest.approx(15.0)
    raised = [n for n in NAMES if capped.per_class[n].threshold > 0.6]
    assert len(raised) == 1  # only one class pays for the shared budget; the other keeps its best-F1 threshold
    kept = next(n for n in NAMES if n not in raised)
    assert capped.per_class[kept].threshold == free.per_class[kept].threshold


def test_evaluate_weights_applies_the_cap_and_reports_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import evaluation.evaluate_weapons as ew

    items = [AnnotatedImage(_jpg(tmp_path / "src" / f"p{i}.jpg", seed=i), 96, 64, [Box("knife", 10, 10, 30, 30)]) for i in range(10)]
    items += [AnnotatedImage(_jpg(tmp_path / "src" / f"n{i}.jpg", seed=100 + i), 96, 64, []) for i in range(100)]
    root = tmp_path / "yolo"
    write_yolo_dataset(items, root, class_names=NAMES, class_map={"knife": "knife"}, ratios=(1.0,), source_root=tmp_path / "src", source_tag="t")
    preds, _, _ = _one_class_case()

    def fake_predict(weights: Path, images: list[Path], **_: object) -> tuple[list[Prediction], list[float]]:
        by_stem = {p.name.split("__")[-1].split(".")[0]: p.name for p in images}
        return [Prediction(by_stem[p.image_id], p.label, p.score, p.box) for p in preds], [1.0] * len(images)

    monkeypatch.setattr(ew, "predict_pt", fake_predict)
    plain = ew.evaluate_weights(Path("best.pt"), root / "data.yaml", split="train", score_threshold=None)
    assert plain["class_thresholds"] == {"knife": 0.35} and "fp_cap" not in plain  # unchanged without a cap
    capped = ew.evaluate_weights(Path("best.pt"), root / "data.yaml", split="train", score_threshold=None, max_fp_per_1000_negatives=20.0)
    assert capped["class_thresholds"] == {"knife": 0.65}
    assert capped["fp_cap"]["cap_met"] is True and capped["fp_cap"]["measured_fp_per_1000_negatives"] == 0.0
    assert capped["per_class_best_threshold"]["knife"]["cap_met"] is True
    fixed = ew.evaluate_weights(Path("best.pt"), root / "data.yaml", split="train", score_threshold=0.35, class_thresholds={"knife": 0.35}, max_fp_per_1000_negatives=20.0)
    assert fixed["fp_cap"]["cap_met"] is False and fixed["fp_cap"]["measured_fp_per_1000_negatives"] == 30.0  # reported on test


def test_detector_training_passes_the_cap_to_val_and_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import evaluation.evaluate_weapons as ew
    import training_scripts._ultralytics_common as uc

    run_dir = tmp_path / "run"
    (run_dir / "weights").mkdir(parents=True)
    data_yaml = tmp_path / "data.yaml"
    data_yaml.write_text("names: [handgun, knife]\n", encoding="utf-8")

    class FakeModel:
        def train(self, **_: object) -> object:
            return type("R", (), {"save_dir": str(run_dir), "epoch": 1})()

    calls: list[dict[str, object]] = []

    def fake_eval(weights: Path, data: Path, **kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        cap = kwargs.get("max_fp_per_1000_negatives")
        report: dict[str, object] = {"chosen_threshold": 0.5, "per_class_best_threshold": {"knife": {"threshold": 0.65}}, "mAP50": 0.0, "mAP50_95": 0.0, "false_positives_per_1000_negative_frames": 0.0}
        if cap is not None:
            report["fp_cap"] = {"cap_met": True, "measured_fp_per_1000_negatives": 0.0}
        return report

    monkeypatch.setattr(uc, "load_detector", lambda name: FakeModel())
    monkeypatch.setattr(ew, "evaluate_weights", fake_eval)
    base = {"model": "yolo11n.yaml", "data": str(data_yaml), "device": "cpu", "deterministic": False}
    summary = uc.train_detector({**base, "eval": {"score_threshold": "auto", "max_fp_per_1000_negatives": 20.0}})
    assert [c["max_fp_per_1000_negatives"] for c in calls] == [20.0, 20.0] and summary["max_fp_per_1000_negatives"] == 20.0
    assert summary["class_thresholds"] == {"knife": 0.65}
    calls.clear()
    shutil.rmtree(run_dir / "weights")
    (run_dir / "weights").mkdir()
    summary = uc.train_detector({**base, "eval": {"score_threshold": "auto"}})  # human_yolo.yaml: no cap, as before
    assert [c["max_fp_per_1000_negatives"] for c in calls] == [None, None] and summary["max_fp_per_1000_negatives"] is None


@pytest.mark.slow
def test_thresholds_can_be_validated_on_the_exported_onnx_graph(tmp_path: Path) -> None:
    """Exports an untrained yolo11n (no download) and scores a split through the ONNX manifest path with the cap."""
    from argparse import Namespace

    from ultralytics import YOLO

    import evaluation.evaluate_weapons as ew
    from export.export_to_onnx import export_detector

    import ultralytics

    # a real 2-class head (renaming the classes of the 80-class COCO head is rejected by our decoder, correctly)
    spec = Path(ultralytics.__file__).parent / "cfg" / "models" / "11" / "yolo11.yaml"
    two_class = tmp_path / "yolo11n.yaml"  # the "n" in the name selects the nano scale
    two_class.write_text(spec.read_text(encoding="utf-8").replace("nc: 80", "nc: 2"), encoding="utf-8")
    model = YOLO(str(two_class))
    model.model.names = {0: "handgun", 1: "knife"}
    model.save(str(tmp_path / "best.pt"))
    args = Namespace(task="weapon", checkpoint=tmp_path / "best.pt", out=tmp_path / "export", name="weapon-smoke", version="0.0.1", architecture="", imgsz=320, tolerance=1e-3, no_simplify=False, dataset_notes="", notes="")
    export_detector(args)
    items = [AnnotatedImage(_jpg(tmp_path / "src" / f"p{i}.jpg", seed=i), 96, 64, [Box("knife", 10, 10, 40, 40)]) for i in range(3)]
    items += [AnnotatedImage(_jpg(tmp_path / "src" / f"n{i}.jpg", seed=50 + i), 96, 64, []) for i in range(3)]
    root = tmp_path / "yolo"
    write_yolo_dataset(items, root, class_names=NAMES, class_map={"knife": "knife"}, ratios=(1.0,), source_root=tmp_path / "src", source_tag="t")
    manifest = tmp_path / "export" / "weapon-smoke.manifest.json"
    out = tmp_path / "val_onnx.json"
    code = ew.main(["--weights", str(manifest), "--data", str(root / "data.yaml"), "--split", "train", "--threshold", "auto",
                    "--max-fp-per-1000", "20", "--providers", "CPUExecutionProvider", "--out", str(out)])
    report = json.loads(out.read_text(encoding="utf-8"))
    assert code == 0 and report["weights"].endswith(".manifest.json") and report["images"] == 6
    assert report["negative_images"] == 3 and "fp_cap" in report and report["latency_ms_mean"] > 0
    assert set(report["fp_cap"]["calibration"]["per_class"]) == {"knife"}  # only classes present in the split
