"""Pre-training fixes of D-031 that have no natural home in the other test files: legacy fight-run pre-processing,
the pretrained-weights guard, flip TTA baked into the Re-ID export, and per-class detector thresholds."""

from __future__ import annotations

from pathlib import Path

import pytest
import torch

from evaluation.evaluate_violence import clip_config
from evaluation.metrics_detection import GroundTruth, Prediction, evaluate_detections
from export.export_to_onnx import calibrated_class_thresholds
from models.reid_models import PretrainedWeightsError, ReidModel, ReidModelSpec, ReidOnnxWrapper, check_pretrained

# --- fight ------------------------------------------------------------------------------------------------------------


def test_runs_made_before_letterbox_keep_their_centre_crop_and_8_fps() -> None:
    legacy = clip_config({"clip": {"clip_len": 16, "size": 160}})
    assert (legacy["resize_mode"], legacy["target_fps"], legacy["resize_short"]) == ("center_crop", 8.0, 182)
    current = clip_config({"clip": {"clip_len": 16, "size": 224, "resize_mode": "letterbox", "target_fps": 5.0}})
    assert (current["resize_mode"], current["target_fps"], current["size"]) == ("letterbox", 5.0, 224)


# --- Re-ID ------------------------------------------------------------------------------------------------------------


def test_pretrained_backbones_fail_fast_instead_of_training_from_random_weights(tmp_path: Path) -> None:
    with pytest.raises(PretrainedWeightsError, match="pretrained_path"):
        check_pretrained(ReidModelSpec(backbone="osnet_x1_0", pretrained=True))
    with pytest.raises(PretrainedWeightsError, match="does not exist"):
        check_pretrained(ReidModelSpec(backbone="osnet_x1_0", pretrained_path=str(tmp_path / "no.pth")))
    weights = tmp_path / "osnet_x1_0_imagenet.pth"
    weights.write_bytes(b"stub")
    assert str(weights) in check_pretrained(ReidModelSpec(backbone="osnet_x1_0", pretrained_path=str(weights)))
    assert "torchvision" in check_pretrained(ReidModelSpec(backbone="resnet50_ibn_a", pretrained=True))
    assert "random initialisation" in check_pretrained(ReidModelSpec(backbone="osnet_x0_5", pretrained=False))


def test_reid_export_bakes_in_the_flip_tta_used_to_calibrate_the_bands() -> None:
    torch.manual_seed(0)
    model = ReidModel(ReidModelSpec(backbone="osnet_x0_5", num_classes=4, pretrained=False))
    images = torch.rand(2, 3, 128, 64)
    mirrored = torch.flip(images, dims=[3])
    with torch.no_grad():
        tta = ReidOnnxWrapper(model, flip_mean=True)
        a, b = tta(images), tta(mirrored)
        plain = ReidOnnxWrapper(model, flip_mean=False)
        expected = torch.nn.functional.normalize(plain(images) + plain(mirrored), dim=1)
    assert torch.allclose(a, b, atol=1e-5)  # mirror-invariant: a person walking left or right embeds the same
    assert torch.allclose(a, expected, atol=1e-5)  # = normalize(f(x) + f(mirror x)), as evaluate_reid computed
    assert torch.allclose(a.norm(dim=1), torch.ones(2), atol=1e-5)


# --- detectors --------------------------------------------------------------------------------------------------------


def test_per_class_thresholds_are_applied_in_evaluation_and_carried_into_the_manifest() -> None:
    truths = [GroundTruth("a", "knife", (0, 0, 10, 10)), GroundTruth("b", "handgun", (0, 0, 10, 10))]
    predictions = [Prediction("a", "knife", 0.55, (0, 0, 10, 10)), Prediction("b", "handgun", 0.7, (0, 0, 10, 10))]
    report = evaluate_detections(
        predictions, truths, class_names=["handgun", "knife"], image_ids=["a", "b"], score_threshold=0.6,
        class_thresholds={"knife": 0.5, "handgun": 0.8},
    )
    assert report.per_class["knife"].recall == 1.0  # 0.55 clears knife's calibrated 0.5 (the global 0.6 would drop it)
    assert report.per_class["handgun"].recall == 0.0  # 0.7 is below handgun's calibrated 0.8

    summary = {"class_thresholds": {"knife": 0.55, "handgun": 0.8}}
    assert calibrated_class_thresholds({}, summary) == {"knife": 0.55, "handgun": 0.8}
    from_val = {"val": {"per_class_best_threshold": {"knife": {"threshold": 0.45, "f1": 0.9}}}}
    assert calibrated_class_thresholds({}, from_val) == {"knife": 0.45}
    assert calibrated_class_thresholds({}, {}) == {}
