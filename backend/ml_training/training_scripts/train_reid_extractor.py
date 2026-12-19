"""Cross-camera person re-identification: train an OSNet-x1.0 or ResNet50-IBN-a embedder with a
BNNeck head and cross-entropy (label smoothing) + batch-hard triplet (+ centre) losses.

    python -m training_scripts.train_reid_extractor --config configs/reid_osnet.yaml train.device=cuda
    python -m training_scripts.train_reid_extractor --config configs/reid_osnet.yaml \
        model.backbone=resnet50_ibn_a sampler.p=16 sampler.k=4

Model selection never touches the published test set: ``data.holdout_identity_fraction`` of the
training identities form a validation query/gallery. ``best.pt`` is the epoch with the best val mAP.
After training: test Rank-1/5/10 and mAP, the cosine bands calibrated on **val** and their precision
measured on **test**, and per-crop latency (``metrics_test.json``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import torch
from torch.utils.data import DataLoader

from data_utils.cctv_augment import CctvAugmentConfig
from data_utils.common import (
    CosineWithWarmup,
    dump_config,
    git_commit,
    load_checkpoint,
    load_config,
    make_run_dir,
    save_checkpoint,
    save_json,
    seed_everything,
    select_compute,
    utc_now,
)
from data_utils.reid_datasets import (
    PKSampler,
    ReidDataset,
    ReidItem,
    content_overlap,
    drop_duplicate_images,
    holdout_identities,
    move_test_identities_to_train,
    parse_reid_dataset,
    relabel,
    train_transform,
)
from evaluation.evaluate_reid import evaluate_split, torch_embedder
from evaluation.metrics_reid import use_cuhk03_single_shot
from models.losses import ReidCriterion
from models.reid_models import ReidModel, ReidModelSpec, check_pretrained

logger = logging.getLogger("train_reid")


class LeakageError(RuntimeError):
    """A test identity or test image also appears on the training / validation side."""


TestSets = dict[str, dict[str, Any]]  # name -> {"query": [...], "gallery": [...], "layout": str}
# Source options each layout's parser takes (``train_only`` is also applied by gather_sources for every layout).
_PARSER_OPTIONS = {"market1501": ("train_only",), "msmt17": ("skip_missing", "combine_train_val"), "cuhk03": ("variant",), "cuhksysu": ("min_images_per_id",)}


COLLAPSE_EXIT_CODE = 3  # watch_and_train_reid.sh halts at once on it (no resume of collapsed weights)


class ReidCollapseError(RuntimeError):
    """The embedding collapsed: every image maps to (nearly) the same point. Training cannot recover from this."""


def gather_data(config: dict[str, Any]) -> tuple[list[ReidItem], list[ReidItem], list[ReidItem], TestSets, dict[str, Any]]:
    """Training items, the validation query / gallery and the test sets. ``data.sources`` (multi-dataset) or the
    single-dataset form ``data.root`` + ``data.layout`` + ``data.extra_train``."""
    if config["data"].get("sources"):
        return gather_sources(config)
    train, val_query, val_gallery, test_query, test_gallery, info = gather_legacy(config)
    return train, val_query, val_gallery, {"main": {"query": test_query, "gallery": test_gallery, "layout": config["data"]["layout"]}}, info


def gather_sources(config: dict[str, Any]) -> tuple[list[ReidItem], list[ReidItem], list[ReidItem], TestSets, dict[str, Any]]:
    """Several datasets in one training set. Per source (``data.sources[*]``):

    * ``name``, ``root``, ``layout`` (+ parser options ``variant``, ``min_images_per_id``, ``skip_missing``,
      ``train_only``); ``optional: true`` skips a missing root;
    * ``namespace``: sources with the same namespace share person and camera ids (the same people, e.g. Market-1501
      and its background-edited copy, or CUHK03 detected and labeled crops); otherwise every source has its own ids;
    * ``synthetic: true``: edited images, never validation or test images; ``holdout: false``: the source's
      identities are never held out for validation (default: true for real images);
    * ``subset_of: <name>``: every identity of this source must also be an identity of that source (checked);
    * ``drop_duplicate_images: true``: byte-identical files inside the source are removed first (all copies when they
      carry different person ids, all but one otherwise; see ``reid_datasets.drop_duplicate_images``);
    * ``test_identities_to_train: f``: a fixed fraction f of the source's test identities joins training;
    * ``exclude_test_identities_of: [<name>, ...]``: training images of people who are test people of those sources
      (listed earlier, same namespace) are dropped, e.g. CUHK03 labeled vs detected splits disagree on two people.

    ``data.test_sets`` names the sources whose query / gallery are the benchmarks (default: all that have one; the
    first is the primary result). Fails with ``LeakageError`` if any test identity is also a training or validation
    identity."""
    data_cfg = config["data"]
    seed = int(config.get("seed", 42))
    pid_ids: dict[tuple[str, int], int] = {}
    cam_ids: dict[tuple[str, int], int] = {}
    train: list[ReidItem] = []
    tests: TestSets = {}
    val_sources: list[str] = []
    per_source: dict[str, Any] = {}

    def remap(items: list[ReidItem], namespace: str, name: str, synthetic: bool) -> list[ReidItem]:
        return [
            ReidItem(i.path, pid_ids.setdefault((namespace, i.pid), len(pid_ids)), cam_ids.setdefault((namespace, i.camid), len(cam_ids)), source=name, synthetic=synthetic)
            for i in items
        ]

    for source in data_cfg["sources"]:
        name, root = source["name"], Path(source["root"])
        if not root.is_dir():
            if source.get("optional", False):
                logger.warning("source %s: %s not found, skipped (optional)", name, root)
                continue
            raise FileNotFoundError(f"source {name}: {root} not found (mark it optional: true to skip)")
        splits = parse_reid_dataset(root, source["layout"], **{k: source[k] for k in _PARSER_OPTIONS.get(source["layout"], ()) if k in source})
        if source.get("drop_duplicate_images"):  # before any identity split: the same crop under two people is unusable
            splits, _ = drop_duplicate_images(splits, cache_path=root / ".reid_sha1_cache.json")
        if source.get("test_identities_to_train"):
            splits = move_test_identities_to_train(splits, float(source["test_identities_to_train"]), seed, key=name)
        synthetic = bool(source.get("synthetic", False))
        namespace = str(source.get("namespace", name))
        items = remap(splits.train, namespace, name, synthetic)
        excluded = 0
        for other in source.get("exclude_test_identities_of") or []:
            if other not in tests:
                raise ValueError(f"source {name}: exclude_test_identities_of {other!r} is not a test source listed before it")
            test_pids = {i.pid for i in tests[other]["query"] + tests[other]["gallery"]}
            excluded += len({i.pid for i in items} & test_pids)
            items = [i for i in items if i.pid not in test_pids]
        if source.get("subset_of"):
            parent = {i.pid for i in train if i.source == source["subset_of"]}
            outside = {i.pid for i in items} - parent
            if not parent or outside:
                raise LeakageError(f"source {name}: {len(outside)} identities are not identities of {source['subset_of']}")
        train += items
        if source.get("holdout", not synthetic) and not synthetic:
            val_sources.append(name)
        has_test = not source.get("train_only", False) and (splits.query or splits.gallery)
        if has_test:
            tests[name] = {"query": remap(splits.query, namespace, name, False), "gallery": remap(splits.gallery, namespace, name, False), "layout": source["layout"]}
        per_source[name] = {
            "train_images": len(items),
            "train_identities": len({i.pid for i in items}),
            "train_cameras": len({i.camid for i in items}),
            "synthetic": synthetic,
            "namespace": namespace,
            "in_validation": name in val_sources,
            "missing": splits.missing,
            "excluded_test_identities": excluded,
            **({"test": {"query": len(splits.query), "gallery": len(splits.gallery), "identities": len({i.pid for i in splits.query} | {i.pid for i in splits.gallery}), "cameras": len({i.camid for i in splits.query} | {i.camid for i in splits.gallery})}} if has_test else {}),
        }

    names = list(data_cfg.get("test_sets") or tests)
    unknown = [n for n in names if n not in tests]
    if unknown:
        raise ValueError(f"data.test_sets {unknown} have no query / gallery (train_only or not loaded)")
    tests = {n: tests[n] for n in names}
    train, val_query, val_gallery = holdout_identities(train, float(data_cfg.get("holdout_identity_fraction", 0.1)), seed, val_sources=val_sources)
    check_disjoint(train, val_query + val_gallery, tests)
    info = {
        "train_images": len(train),
        "train_identities": len({i.pid for i in train}),
        "val_query": len(val_query),
        "val_gallery": len(val_gallery),
        "val_identities": len({i.pid for i in val_query + val_gallery}),
        "validation_sources": val_sources,
        "sources": per_source,
        "test_sets": {n: {"query": len(t["query"]), "gallery": len(t["gallery"]), "identities": len({i.pid for i in t["query"] + t["gallery"]})} for n, t in tests.items()},
    }
    return train, val_query, val_gallery, tests, info


def check_disjoint(train: list[ReidItem], val: list[ReidItem], tests: TestSets) -> dict[str, Any]:
    """Identity-level leakage: no test person is a training or validation person; validation holds no synthetic or
    non-validation-source image."""
    train_pids, val_pids = {i.pid for i in train}, {i.pid for i in val}
    if train_pids & val_pids:
        raise LeakageError(f"{len(train_pids & val_pids)} validation identities are also training identities")
    if any(i.synthetic for i in val):
        raise LeakageError("a synthetic image reached the validation split")
    report = {}
    for name, test in tests.items():
        test_items = test["query"] + test["gallery"]
        if any(i.synthetic for i in test_items):
            raise LeakageError(f"test set {name} holds a synthetic image")
        pids = {i.pid for i in test_items}
        if pids & train_pids or pids & val_pids:
            raise LeakageError(f"test set {name}: {len(pids & train_pids)} identities shared with training, {len(pids & val_pids)} with validation")
        report[name] = {"identities": len(pids), "shared_with_train": 0, "shared_with_val": 0}
    return report


def check_content_leakage(train: list[ReidItem], val: list[ReidItem], tests: TestSets, report_path: Path | None = None) -> dict[str, Any]:
    """Byte-level leakage: no test image file is byte-identical to a training or validation image. Cached in
    ``report_path`` (keyed by the file lists) so a resumed run does not hash everything again."""
    key = hashlib.sha256("\n".join(sorted(str(i.path) for i in train + val) + ["--"] + sorted(str(i.path) for t in tests.values() for i in t["query"] + t["gallery"])).encode()).hexdigest()
    if report_path is not None and report_path.is_file():
        cached = json.loads(report_path.read_text(encoding="utf-8"))
        if cached.get("key") == key:
            return cached
    report = {"key": key, **content_overlap(train + val, [i for t in tests.values() for i in t["query"] + t["gallery"]])}
    if report_path is not None:
        save_json(report, report_path)
    if report["shared"]:
        raise LeakageError(f"{report['shared']} test images are byte-identical to training / validation images, e.g. {report['examples'][:3]}")
    return report


def gather_legacy(config: dict[str, Any]) -> tuple[list[ReidItem], list[ReidItem], list[ReidItem], list[ReidItem], list[ReidItem], dict[str, Any]]:
    data_cfg = config["data"]
    main = parse_reid_dataset(Path(data_cfg["root"]), data_cfg["layout"])
    train = list(main.train)
    offset = max((i.pid for i in train), default=0) + 1
    used_extra = []
    for extra in data_cfg.get("extra_train", []) or []:
        if not Path(extra["root"]).is_dir():
            if extra.get("optional", False):
                logger.warning("extra training set %s not found: skipped (optional)", extra["root"])
                continue
            raise FileNotFoundError(f"extra training set {extra['root']} not found (mark it optional: true to skip)")
        used_extra.append(extra["root"])
        other = parse_reid_dataset(Path(extra["root"]), extra["layout"])
        train += [ReidItem(i.path, i.pid + offset, i.camid + 1000) for i in other.train]  # distinct ids and cameras
        offset = max(i.pid for i in train) + 1
    train, val_query, val_gallery = holdout_identities(train, float(data_cfg.get("holdout_identity_fraction", 0.1)), int(config.get("seed", 42)))
    info = {"train_images": len(train), "train_identities": len({i.pid for i in train}), "val_query": len(val_query), "val_gallery": len(val_gallery), "test": main.summary(), "extra_train": used_extra}
    return train, val_query, val_gallery, list(main.query), list(main.gallery), info


def train(config: dict[str, Any], *, config_path: Path | None = None, resume: Path | None = None) -> dict[str, Any]:
    train_cfg, model_cfg, sampler_cfg, eval_cfg = config.get("train", {}), config.get("model", {}), config.get("sampler", {}), config.get("eval", {})
    seed = int(config.get("seed", 42))
    seed_everything(seed, deterministic=bool(config.get("deterministic", False)))
    compute = select_compute(train_cfg.get("device", "auto"), train_cfg.get("precision", "auto"))
    logger.info("compute: %s", compute.describe())

    train_items, val_query, val_gallery, test_sets, data_info = gather_data(config)
    run_dir = resolve_run_dir(config, resume)
    if config["data"].get("sources") and config["data"].get("content_leakage_check", True):
        leak = check_content_leakage(train_items, val_query + val_gallery, test_sets, run_dir / "leakage_report.json")
        data_info["content_leakage"] = {k: leak[k] for k in ("train_files", "test_files", "shared")}
        logger.info("content leakage check: %s", data_info["content_leakage"])
    train_items, _ = relabel(train_items)
    num_classes = len({i.pid for i in train_items})
    logger.info("data: %s", data_info)
    height, width = int(model_cfg.get("height", 256)), int(model_cfg.get("width", 128))
    augment_cfg = config.get("augment", {}) or {}
    cctv = CctvAugmentConfig(**augment_cfg["cctv"]) if isinstance(augment_cfg.get("cctv"), dict) else (CctvAugmentConfig() if augment_cfg.get("cctv", True) else None)
    dataset = ReidDataset(train_items, train_transform(height, width, cctv=cctv, random_erasing=float(augment_cfg.get("random_erasing", 0.5))))
    sampler = PKSampler([i.pid for i in train_items], p=int(sampler_cfg.get("p", 16)), k=int(sampler_cfg.get("k", 4)), seed=seed)
    workers = int(train_cfg.get("workers", 8))
    eval_workers = int(eval_cfg.get("workers", workers))  # evaluation loaders run while training workers may be alive
    persistent = bool(train_cfg.get("persistent_workers", True)) and workers > 0
    loader = DataLoader(dataset, batch_size=sampler.batch_size, sampler=sampler, num_workers=workers, drop_last=True, pin_memory=compute.device.type == "cuda", persistent_workers=persistent)

    spec = ReidModelSpec(
        backbone=model_cfg.get("backbone", "resnet50_ibn_a"),
        num_classes=num_classes,
        embed_dim=int(model_cfg.get("embed_dim", 512)),
        pretrained=bool(model_cfg.get("pretrained", True)),
        pretrained_path=model_cfg.get("pretrained_path"),
        height=height,
        width=width,
    )
    weights = check_pretrained(spec)  # before any data loading on the GPU: never train from random weights by accident
    config.setdefault("model", {})["backbone"] = spec.backbone  # stored with the checkpoint: export rebuilds this backbone
    logger.info("backbone: %s", weights)
    model = ReidModel(spec).to(compute.device)
    criterion = ReidCriterion(
        num_classes,
        spec.embed_dim,
        label_smoothing=float(train_cfg.get("label_smoothing", 0.1)),
        triplet_margin=train_cfg.get("triplet_margin", 0.3),
        triplet_weight=float(train_cfg.get("triplet_weight", 1.0)),
        center_weight=float(train_cfg.get("center_weight", 0.0005)),
        triplet_normalize=bool(train_cfg.get("triplet_normalize", False)),
    ).to(compute.device)
    lr = float(train_cfg.get("lr", 3.5e-4))
    weight_decay = float(train_cfg.get("weight_decay", 5e-4))
    optimizer_name = str(train_cfg.get("optimizer", "adam")).lower()
    if optimizer_name == "sgd":
        optimizer: torch.optim.Optimizer = torch.optim.SGD(model.parameters(), lr=lr, momentum=0.9, weight_decay=weight_decay, nesterov=True)
    elif optimizer_name == "adamw":  # decoupled decay: a stalled loss cannot march every weight to zero (Adam + L2 does)
        optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)
    elif optimizer_name == "adam":
        optimizer = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=weight_decay)
    else:
        raise ValueError(f"train.optimizer must be sgd, adam or adamw, got {optimizer_name!r}")
    center_optimizer = torch.optim.SGD(criterion.center.parameters(), lr=float(train_cfg.get("center_lr", 0.5))) if criterion.center is not None else None
    epochs = int(train_cfg.get("epochs", 120))
    steps_per_epoch = max(1, len(loader))
    scheduler = CosineWithWarmup(optimizer, warmup_steps=int(float(train_cfg.get("warmup_epochs", 10)) * steps_per_epoch), total_steps=epochs * steps_per_epoch)
    scaler = torch.amp.GradScaler(enabled=compute.use_scaler)
    eval_every = int(train_cfg.get("eval_every", 10))
    patience_evals = int(train_cfg.get("patience_evals", 4))
    eval_batch = int(eval_cfg.get("batch_size", 128))
    # Fix 2: the triplet weight ramps 0 -> triplet_weight over triplet_ramp_epochs, so CE + BNNeck shape the space first.
    base_triplet_weight = float(train_cfg.get("triplet_weight", 1.0))
    ramp_steps = int(float(train_cfg.get("triplet_ramp_epochs", 0)) * steps_per_epoch)
    # Fix 3: stop (exit COLLAPSE_EXIT_CODE) when the embedding has collapsed for collapse_patience_steps in a row.
    guard_cfg = train_cfg.get("collapse_guard", {}) or {}
    min_negative_distance = float(guard_cfg.get("min_negative_distance", 1e-3))
    min_feature_variance = float(guard_cfg.get("min_feature_variance", 1e-6))
    collapse_patience = int(guard_cfg.get("patience_steps", 200))
    collapsed_steps = 0

    dump_config(config, run_dir / "train_config.yaml")
    start_epoch, best_map, history, bad_evals = 0, -1.0, [], 0
    if resume is not None:
        state = load_checkpoint(resume, compute.device)
        if int(state.get("num_classes", num_classes)) != num_classes:
            raise RuntimeError(f"{resume} was trained with {state.get('num_classes')} identities, the data now has {num_classes}: not the same run")
        model.load_state_dict(state["model"])
        optimizer.load_state_dict(state["optimizer"])
        scheduler.load_state_dict(state["scheduler"])
        if center_optimizer is not None and state.get("criterion"):
            criterion.load_state_dict(state["criterion"])
        if center_optimizer is not None and state.get("center_optimizer"):
            center_optimizer.load_state_dict(state["center_optimizer"])
        if state.get("scaler"):
            scaler.load_state_dict(state["scaler"])
        start_epoch, best_map, history = int(state["epoch"]) + 1, float(state["best_metric"]), list(state.get("history", []))
        bad_evals = int(state.get("bad_evals", 0))
        logger.info("resumed from %s: next epoch %d, best val mAP %.4f, evaluations without improvement %d", resume, start_epoch, best_map, bad_evals)

    def train_state() -> dict[str, Any]:
        return {
            "history": history,
            "num_classes": num_classes,
            "criterion": criterion.state_dict(),
            "center_optimizer": center_optimizer.state_dict() if center_optimizer is not None else None,
            "scaler": scaler.state_dict(),
            "bad_evals": bad_evals,
        }

    def evaluate_val() -> dict[str, Any]:
        embedder = torch_embedder(model, compute.device, flip_tta=bool(eval_cfg.get("flip_tta", True)), amp_dtype=compute.amp_dtype)
        return evaluate_split(embedder, val_query, val_gallery, height=height, width=width, batch_size=eval_batch, workers=eval_workers, likely_precision=float(eval_cfg.get("likely_precision", 0.95)), uncertain_precision=float(eval_cfg.get("uncertain_precision", 0.5)))

    if resume is not None and (bad_evals >= patience_evals or start_epoch >= epochs):
        # Already early-stopped or finished: train no further epoch, only the final evaluation that did not complete.
        logger.info("resumed run is already complete (next epoch %d of %d, %d evaluations without improvement): final evaluation only", start_epoch, epochs, bad_evals)
        start_epoch = epochs
    for epoch in range(start_epoch, epochs):
        sampler.set_epoch(epoch)
        model.train()
        started = time.perf_counter()
        totals: dict[str, float] = {}
        steps = 0
        for step, (images, pids, _) in enumerate(loader):
            images, pids = images.to(compute.device, non_blocking=True), pids.to(compute.device, non_blocking=True)
            global_step = epoch * steps_per_epoch + step
            criterion.triplet_weight = base_triplet_weight * (min(1.0, (global_step + 1) / ramp_steps) if ramp_steps > 0 else 1.0)
            with torch.autocast(device_type=compute.device.type, dtype=compute.amp_dtype or torch.float32, enabled=compute.amp_enabled):
                logits, features, _ = model(images)
            loss, parts = criterion(logits.float(), features.float(), pids)
            with torch.no_grad():
                feature_variance = float(features.float().var(dim=0).mean())
            parts["feature_variance"] = feature_variance
            parts["triplet_weight"] = criterion.triplet_weight
            if parts["mean_hardest_negative"] < min_negative_distance or feature_variance < min_feature_variance:
                collapsed_steps += 1
                if collapsed_steps >= collapse_patience:
                    raise ReidCollapseError(
                        f"embedding collapsed for {collapsed_steps} steps (epoch {epoch} step {step}): hardest-negative distance "
                        f"{parts['mean_hardest_negative']:.2e} (min {min_negative_distance}), feature variance {feature_variance:.2e} (min {min_feature_variance})"
                    )
            else:
                collapsed_steps = 0
            optimizer.zero_grad(set_to_none=True)
            if center_optimizer is not None:
                center_optimizer.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(model.parameters(), float(train_cfg.get("grad_clip", 5.0)))
            scaler.step(optimizer)
            if center_optimizer is not None:  # the centres' gradient is scaled back by 1/center_weight (original recipe)
                for param in criterion.center.parameters():
                    if param.grad is not None:
                        param.grad.data *= 1.0 / criterion.center_weight
                center_optimizer.step()
            scaler.update()
            scheduler.step()
            for key, value in {"loss": loss.item(), **parts}.items():
                totals[key] = totals.get(key, 0.0) + float(value)
            steps += 1
            if step % 50 == 0:
                logger.info(
                    "epoch %d step %d/%d loss %.4f (ce %.3f tri %.3f x%.2f) d_ap %.3f d_an %.3f feat_var %.3g lr %.2e",
                    epoch, step, steps_per_epoch, loss.item(), parts["loss_ce"], parts["loss_triplet"], criterion.triplet_weight,
                    parts["mean_hardest_positive"], parts["mean_hardest_negative"], feature_variance, optimizer.param_groups[0]["lr"],
                )
        record: dict[str, Any] = {"epoch": epoch, "train_seconds": round(time.perf_counter() - started, 1), **{k: v / max(1, steps) for k, v in totals.items()}}
        last_epoch = epoch == epochs - 1
        if (epoch + 1) % eval_every == 0 or last_epoch:
            val = evaluate_val()
            record["val"] = val
            logger.info("epoch %d: val rank1 %.4f mAP %.4f", epoch, val["rank1"], val["mAP"])
            if val["mAP"] > best_map:
                best_map, bad_evals = float(val["mAP"]), 0
                save_checkpoint(run_dir / "best.pt", model=model, optimizer=optimizer, scheduler=scheduler, epoch=epoch, best_metric=best_map, config=config, extra={**train_state(), "val": val})
            else:
                bad_evals += 1
        history.append(record)
        save_checkpoint(run_dir / "last.pt", model=model, optimizer=optimizer, scheduler=scheduler, epoch=epoch, best_metric=best_map, config=config, extra=train_state())
        save_json(history, run_dir / "history.json")
        if bad_evals >= patience_evals:
            logger.info("early stopping: no val mAP improvement in %d evaluations", patience_evals)
            break

    best_state = load_checkpoint(run_dir / "best.pt", compute.device)
    model.load_state_dict(best_state["model"])
    val = best_state.get("val") or evaluate_val()
    bands = {"likely_match": val["calibration"]["likely_threshold"], "uncertain": val["calibration"]["uncertain_threshold"]}
    embedder = torch_embedder(model, compute.device, flip_tta=bool(eval_cfg.get("flip_tta", True)), amp_dtype=compute.amp_dtype)
    results = {}
    for name, test_set in test_sets.items():
        results[name] = evaluate_split(embedder, test_set["query"], test_set["gallery"], height=height, width=width, batch_size=eval_batch, workers=eval_workers, cuhk03_protocol=use_cuhk03_single_shot(test_set["layout"], bool(eval_cfg.get("cuhk03_single_shot", False))), bands=bands)
        logger.info("test %s: rank1 %.4f mAP %.4f", name, results[name]["rank1"], results[name]["mAP"])
    primary = next(iter(test_sets))
    test = results[primary]  # the first test set stays the top-level result (export and older readers use it)
    summary = {
        "task": "person_reid",
        "run_dir": str(run_dir),
        "best_checkpoint": str(run_dir / "best.pt"),
        "best_epoch": int(best_state["epoch"]),
        "best_val_mAP": best_map,
        "backbone_weights": weights,
        "flip_tta": bool(eval_cfg.get("flip_tta", True)),
        "bands_from_val": bands,
        "data": data_info,
        "compute": compute.describe(),
        "test": test,
        "primary_test_set": primary,
        "test_sets": results,
        "git_commit": git_commit(Path(__file__).resolve().parents[2]),
        "config_path": str(config_path) if config_path else None,
        "finished_at": utc_now(),
    }
    save_json(summary, run_dir / "summary.json")
    save_json({**test, "bands": bands, "primary_test_set": primary, "test_sets": results}, run_dir / "metrics_test.json")
    return summary


def resolve_run_dir(config: dict[str, Any], resume: Path | None) -> Path:
    """``resume``: the checkpoint's folder. Otherwise ``project/name``: with ``exact_run_dir: true`` exactly that folder
    (a watcher can then find ``last.pt``; refused if it already holds a checkpoint), else a new numbered folder."""
    if resume is not None:
        return resume.parent
    project, name = config.get("project", "experiments/runs"), config.get("name", "reid")
    if not config.get("exact_run_dir", False):
        return make_run_dir(project, name)
    run_dir = Path(project) / name
    if (run_dir / "last.pt").exists() or (run_dir / "best.pt").exists():
        raise FileExistsError(f"{run_dir} already holds a checkpoint: resume it with --resume {run_dir / 'last.pt'}")
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--resume", type=Path)
    parser.add_argument("overrides", nargs="*")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        summary = train(load_config(args.config, args.overrides), config_path=args.config, resume=args.resume)
    except ReidCollapseError as error:
        logger.error("COLLAPSE: %s; not resumable, fix the recipe and start fresh (exit %d)", error, COLLAPSE_EXIT_CODE)
        return COLLAPSE_EXIT_CODE
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
