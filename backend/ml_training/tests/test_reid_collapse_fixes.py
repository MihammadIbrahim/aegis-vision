"""The fixes for the reid_r50ibn_multi collapse of 2026-12-17: a scale-invariant triplet loss, the triplet ramp, the
collapse guard (exit 3), AdamW, and a resumed run that already stopped going straight to its final evaluation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import torch
import yaml

from data_utils.common import load_checkpoint
from models.losses import BatchHardTripletLoss, ReidCriterion
from training_scripts.train_reid_extractor import COLLAPSE_EXIT_CODE, ReidCollapseError, main, train


def _config(market_dataset: Path, tmp_path: Path, **train_overrides: object) -> dict[str, object]:
    train_cfg = {"epochs": 2, "lr": 1e-3, "warmup_epochs": 0, "workers": 0, "device": "cpu", "precision": "fp32", "eval_every": 1,
                 "center_weight": 5e-4, "optimizer": "adamw", "triplet_normalize": True, "triplet_ramp_epochs": 1, "patience_evals": 5}
    train_cfg.update(train_overrides)
    return {
        "name": "reid_fix", "project": str(tmp_path / "runs"), "exact_run_dir": True, "seed": 1,
        "model": {"backbone": "osnet_x0_5", "embed_dim": 512, "pretrained": False, "height": 128, "width": 64},
        "data": {"root": str(market_dataset), "layout": "market1501", "holdout_identity_fraction": 0.34},
        "sampler": {"p": 2, "k": 2},
        "augment": {"cctv": False, "random_erasing": 0.0},
        "train": train_cfg,
        "eval": {"flip_tta": True, "batch_size": 8},
    }


def test_the_normalised_triplet_cannot_be_lowered_by_shrinking_the_features() -> None:
    torch.manual_seed(0)
    features, targets = torch.randn(8, 16), torch.tensor([0, 0, 1, 1, 2, 2, 3, 3])
    raw, normalised = BatchHardTripletLoss(0.3), BatchHardTripletLoss(0.3, normalize_features=True)
    assert float(raw(features * 1e-6, targets)[0]) < float(raw(features, targets)[0])  # the old recipe's collapse direction
    assert float(raw(features * 1e-6, targets)[0]) == pytest.approx(0.3, abs=1e-4)
    assert float(normalised(features * 1e-3, targets)[0]) == pytest.approx(float(normalised(features, targets)[0]), abs=1e-5)
    criterion = ReidCriterion(4, 16, triplet_normalize=True, center_weight=0.0)
    logits = torch.zeros(8, 4)
    full, parts = criterion(logits, features, targets)
    criterion.triplet_weight = 0.0  # the ramp's first step: CE only
    ce_only, _ = criterion(logits, features, targets)
    assert ce_only.item() == pytest.approx(parts["loss_ce"]) and full.item() > ce_only.item()


def test_adamw_trains_and_an_unknown_optimizer_is_refused(market_dataset: Path, tmp_path: Path) -> None:
    summary = train(_config(market_dataset, tmp_path))
    history = json.loads((Path(summary["run_dir"]) / "history.json").read_text())
    assert [r["epoch"] for r in history] == [0, 1]
    assert history[0]["triplet_weight"] <= 1.0 and history[1]["triplet_weight"] == pytest.approx(1.0)  # ramped over epoch 0
    assert all(r["feature_variance"] > 0 for r in history)
    state = load_checkpoint(Path(summary["run_dir"]) / "last.pt", torch.device("cpu"))
    assert "decoupled_weight_decay" in state["optimizer"]["param_groups"][0] or "amsgrad" in state["optimizer"]["param_groups"][0]
    with pytest.raises(ValueError, match="adamw"):
        train(_config(market_dataset, tmp_path / "bad", optimizer="lamb"))


def test_the_collapse_guard_stops_training_with_its_exit_code(market_dataset: Path, tmp_path: Path) -> None:
    config = _config(market_dataset, tmp_path, collapse_guard={"min_feature_variance": 1e9, "patience_steps": 2})
    with pytest.raises(ReidCollapseError, match="collapsed for 2 steps"):
        train(config)
    path = tmp_path / "collapse.yaml"
    path.write_text(yaml.safe_dump(config))
    assert main(["--config", str(path)]) == COLLAPSE_EXIT_CODE == 3


@pytest.mark.parametrize("case", ["early_stopped", "finished"])
def test_a_resumed_run_that_already_stopped_only_runs_its_final_evaluation(market_dataset: Path, tmp_path: Path, case: str) -> None:
    config = _config(market_dataset, tmp_path)
    run = Path(train(config)["run_dir"])
    (run / "summary.json").unlink()  # as if the final evaluation had been killed
    last = run / "last.pt"
    state = torch.load(last, map_location="cpu", weights_only=False)
    if case == "early_stopped":
        state["epoch"], state["bad_evals"] = 0, 5  # stopped early after epoch 0; one more epoch would be the old bug
        state["history"] = state["history"][:1]
        torch.save(state, last)
        (run / "history.json").write_text(json.dumps(state["history"]))
    summary = train(config, resume=last)
    history = json.loads((run / "history.json").read_text())
    assert len(history) == (1 if case == "early_stopped" else 2)  # no epoch trained after the resume
    assert (run / "summary.json").is_file() and summary["test"]["mAP"] >= 0
