# ml_training — model training, evaluation and ONNX export

**Status (2026-12-08, decisions D-031 and D-032):** five trainable pipelines (person, weapon, fight, Re-ID and the D-027 chatbot), their
evaluation protocols, the ONNX exporter and the face-model packager are **built and tested on CPU with synthetic
data** (66 tests, including `tests/test_serving_parity.py`, which checks the exported manifests and the
pre-processing against `services/cv_inference`'s own code). **No model has been trained on a real dataset yet**: no
dataset is downloaded here, and no accuracy figure exists. The first real runs are planned for the GPU workstation
(runbook below). Until then the runtime has adapters for every model but no trained weights (YOLOX-Tiny, pretrained,
is the only real model it runs).

**Pre-training fixes (D-031):**
- **Detectors:** `train` finds `<dataset_root>/data.yaml` without a `data:` key. The weapon split is by video sequence,
  so neighbouring frames never land in train and test. Files from different sources keep distinct names. Per-class
  thresholds are chosen on val, applied in evaluation, and written into the manifest as `score_<label>`.
- **Person detector:** YOLO11 at 640, one class, exported with a manifest.
- **Fight:** 5 fps clips, matching the runtime's sampling. A letterbox keeps the whole frame. UCF-Crime violence
  clips are drawn only inside the temporal annotations. Runs made before these changes keep their old
  pre-processing.
- **Re-ID:** ResNet50-IBN-a with ImageNet weights, trained on Market-1501 + MSMT17. Training refuses to start if the
  pretrained weights it asked for are missing. Flip TTA is baked into the ONNX graph, exactly as the bands were
  calibrated, and the resize interpolation is the same as the runtime's.
- **Chatbot:** trains on prompt/completion rows, so the loss covers the answer only. It adds paraphrases, typos and
  Roman Urdu, holds out phrasing templates for validation and test, and reports metrics per style.

| Pipeline | Model | Data | Metrics produced |
|---|---|---|---|
| Person detection | YOLO11n fine-tuned on `person` at 640×640 (optional; YOLOX-Tiny stays the runtime default and fallback) | CrowdHuman full-body boxes + own CCTV frames | P / R / F1, AP@0.50, AP@0.50:0.95, calibrated `score_person` |
| Weapon detection | YOLO11 (m/l) or RT-DETR-L via `ultralytics`, CCTV augmentations | OD-WeaponDetection, Sohas, YouTube-GDD, any YOLO/COCO/VOC set | per class P / R / F1, AP@0.50, AP@0.50:0.95, mAP, **false positives per 1,000 negative frames**, ms/frame |
| Fight / violence | Video Swin-T (default), Swin-S, MViT v2-S or R(2+1)D-18, Kinetics-400 pre-trained; 16-frame clips at 5 fps, letterboxed to 224², read with `decord` | RWF-2000, RLVS, UCF-Crime (Fighting/Assault inside the temporal annotations vs Normal) | clip and video level: P / R / F1, accuracy, ROC-AUC, PR-AUC, confusion matrix, **false-alarm rate on normal clips**, ms/clip |
| Person Re-ID | ResNet50-IBN-a with ImageNet weights (default) or OSNet-x1.0 (built here), BNNeck, 512-D, flip TTA in the export; CE (label smoothing) + batch-hard triplet + centre loss, PK sampling | Market-1501, MSMT17, CUHK03 | Rank-1/5/10, mAP (Market protocol), **cosine bands** LIKELY / UNCERTAIN / NO RELIABLE MATCH calibrated to a target precision, ms/crop |

Every pipeline: deterministic hashed splits (the test split is never used for training or model
selection), AMP (bf16 on RTX 40-series), cosine schedule with warm-up, `best.pt` / `last.pt`,
`--resume`, a `summary.json` and `metrics_test.json` per run, and one export command that writes
`<name>.onnx` + `<name>.manifest.json` (opset 17, dynamic batch, `onnxsim`, PyTorch↔ONNX parity
< 1e-4). The manifest carries pre-processing, output format, labels, calibrated thresholds,
dataset, commit/date and test metrics, and the runtime refuses weights whose checksum or shape
differs from it.

## Layout

```
ml_training/
├── configs/            weapon_yolo11.yaml  fight_video_swin.yaml  reid_osnet.yaml  human_yolo.yaml
├── data_utils/         common (config, seeds, splits, AMP, checkpoints), cctv_augment, weapon_dataset,
│                       video_clips (decord/OpenCV reader, clip datasets), reid_datasets (parsers, PK sampler)
├── models/             fight_models (torchvision video nets), reid_models (OSNet, ResNet50-IBN, BNNeck), losses
├── training_scripts/   train_weapon_detector, train_human_detector, train_fight_detector, train_reid_extractor
├── evaluation/         metrics_detection / _classification / _reid, evaluate_weapons / _violence / _reid /
│                       _human_detector / _tracking (MOTA, IDF1)
├── export/             export_to_onnx (+ convert_to_onnx alias; also packages pretrained face models), manifest,
│                       onnx_detect (NumPy YOLO decoder)
├── tests/              66 CPU tests on synthetic data (parsers, metrics, one training step, export parity,
│                       end-to-end train → export → ONNX evaluation, training ↔ serving parity, chatbot)
├── datasets/           README with sources, licences, layouts; raw/ and converted sets are git-ignored
├── chatbot/            D-027 chatbot QLoRA (Qwen2.5-7B / 14B on the RTX 5080): dataset_builder, train_chatbot_qlora,
│                       evaluate_chatbot, metrics, export_to_ollama, pii — runbook in chatbot/README.md
├── export_hitl_feedback.py  D-032 offline export of reviewed alerts, Person Search reviews and rated chatbot answers
└── experiments/        runs/ (git-ignored) and model_registry.md
```

**AI Investigation & Security Analytics Chatbot (decision D-027, 2026-11-19):** the fine-tuning and evaluation
pipeline for the read-only chatbot lives in [`chatbot/`](chatbot/README.md) (configs
`configs/chatbot_qwen25_7b_qlora.yaml` and `configs/chatbot_qwen25_14b_qlora.yaml`, requirements in
`requirements-chatbot.txt`). Built and CPU-tested (10 tests); no weights downloaded and no GPU run yet.

## GPU server runbook (RTX 4080 16 GB / RTX 4090 24 GB, Linux)

### 1. Environment (once)

```bash
# NVIDIA driver ≥ 550 and CUDA 12.x already installed; check:
nvidia-smi
cd backend/ml_training
python3.11 -m venv .venv && source .venv/bin/activate      # or: uv venv --python 3.11 .venv
pip install --upgrade pip
# PyTorch with CUDA 12.4 wheels (pick the tag matching the driver; see pytorch.org/get-started)
pip install torch==2.14.1 torchvision==0.29.1 --index-url https://download.pytorch.org/whl/cu124
pip install -r requirements-train.txt
pip uninstall -y onnxruntime && pip install onnxruntime-gpu==1.31.0   # GPU export parity checks and ONNX evaluation
python -c "import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0), torch.cuda.is_bf16_supported())"
python -m pytest -q      # 30 tests, CPU, ~1 min: confirms the environment before any download
```

Optional, for TensorRT in the runtime later: `pip install tensorrt` matching the ONNX Runtime build.

### 2. Datasets

Download into `datasets/raw/<name>/` exactly as described in [`datasets/README.md`](datasets/README.md)
(sources, licences, expected folder layouts). Nothing here downloads data automatically: each
dataset has its own licence and most require a request form.

### 3. Weapon detection

```bash
# convert + split every source listed in the config into one YOLO layout (symlinks, deterministic split)
python -m training_scripts.train_weapon_detector prepare --config configs/weapon_yolo11.yaml
python -m training_scripts.train_weapon_detector verify  --config configs/weapon_yolo11.yaml

# RTX 4080: yolo11m, batch 32 @ 640.  RTX 4090: yolo11l batch 24, or rtdetr-l batch 16.
python -m training_scripts.train_weapon_detector train --config configs/weapon_yolo11.yaml \
    model=yolo11m.pt epochs=100 batch=32 device=0 workers=8 name=weapon_yolo11m
python -m training_scripts.train_weapon_detector train --config configs/weapon_yolo11.yaml \
    model=rtdetr-l.pt epochs=80 batch=16 device=0 name=weapon_rtdetr_l

# re-evaluate a run (threshold chosen on val, then applied to test)
python -m evaluation.evaluate_weapons --weights experiments/runs/weapon_yolo11m/weights/best.pt \
    --data datasets/weapons_yolo/data.yaml --split val --threshold auto --device 0
python -m evaluation.evaluate_weapons --weights experiments/runs/weapon_yolo11m/weights/best.pt \
    --data datasets/weapons_yolo/data.yaml --split test --threshold 0.45 --device 0 --out experiments/runs/weapon_yolo11m/metrics_test.json
```

Outputs: `experiments/runs/weapon_yolo11m/{weights/best.pt, weights/last.pt, results.png, metrics_test.json, summary.json}`.

### 3b. Person detection (optional fine-tune of the runtime's person detector)

```bash
# CrowdHuman (converted to COCO JSON, see datasets/README.md) → one class "person", YOLO11n at 640
python -m training_scripts.train_human_detector prepare --config configs/human_yolo.yaml
python -m training_scripts.train_human_detector train   --config configs/human_yolo.yaml device=0
```

Same trainer and metrics as the weapon detector; the `person` threshold is chosen on val and exported as
`score_person`. The runtime serves it when `CV_HUMAN_MANIFEST` names its manifest; otherwise it keeps
YOLOX-Tiny.

### 4. Fight / violence detection

```bash
# swin3d_t, 16 × 224² letterboxed frames at 5 fps (bf16): batch 8 on 24 GB, 4 on 16 GB (RTX 4080 / 5080).
# UCF-Crime needs datasets/raw/UCF-Crime/Temporal_Anomaly_Annotation_for_Testing_Videos.txt (see the config).
python -m training_scripts.train_fight_detector --config configs/fight_video_swin.yaml \
    train.device=cuda train.batch_size=8 train.workers=8 train.epochs=30
# resume after an interruption
python -m training_scripts.train_fight_detector --config configs/fight_video_swin.yaml --resume experiments/runs/fight_swin3d_t/last.pt

python -m evaluation.evaluate_violence --checkpoint experiments/runs/fight_swin3d_t/best.pt \
    --data datasets/raw/RWF-2000 --layout rwf2000 --split test --threshold 0.5 --device cuda
```

Outputs: `experiments/runs/fight_swin3d_t/{best.pt, last.pt, history.json, metrics_test.json, summary.json}`.

### 5. Cross-camera Re-ID

```bash
# Default: ResNet50-IBN-a with ImageNet weights, Market-1501 + MSMT17 (MSMT17 skipped with a warning if absent), P16×K4
python -m training_scripts.train_reid_extractor --config configs/reid_osnet.yaml train.device=cuda train.workers=8
# OSNet-x1.0 instead: needs torchreid's ImageNet weights (training refuses to start without them)
python -m training_scripts.train_reid_extractor --config configs/reid_osnet.yaml model.backbone=osnet_x1_0 \
    model.pretrained_path=weights/osnet_x1_0_imagenet.pth name=reid_osnet_x1_0_market_msmt

python -m evaluation.evaluate_reid --checkpoint experiments/runs/reid_r50ibn_market_msmt/best.pt \
    --data datasets/raw/Market-1501 --layout market1501 --device cuda
```

Outputs: `experiments/runs/reid_r50ibn_market_msmt/{best.pt, last.pt, history.json, metrics_test.json, summary.json}`;
`metrics_test.json` holds Rank-k / mAP, the calibrated bands from val and their precision on test.

### 6. Export to ONNX (with manifest and parity check)

```bash
python -m export.export_to_onnx weapon --checkpoint experiments/runs/weapon_yolo11m/weights/best.pt \
    --out export/weapon-yolo11m --name weapon-yolo11m --version 1.0.0
python -m export.export_to_onnx fight  --checkpoint experiments/runs/fight_swin3d_t/best.pt \
    --out export/fight-swin3d-t --name fight-swin3d-t --version 1.0.0
python -m export.export_to_onnx human  --checkpoint experiments/runs/human_yolo11n/weights/best.pt \
    --out export/human-yolo11n --name human-yolo11n --version 1.0.0 --imgsz 640
python -m export.export_to_onnx reid   --checkpoint experiments/runs/reid_r50ibn_market_msmt/best.pt \
    --out export/reid-r50ibn --name reid-r50ibn --version 1.0.0
# pretrained face models are packaged, not trained: see services/cv_inference/weights/README.md

# the ONNX file, decoded by the runtime's own code, must reproduce the PyTorch metrics:
python -m evaluation.evaluate_weapons  --weights export/weapon-yolo11m/weapon-yolo11m.manifest.json --data datasets/weapons_yolo/data.yaml --split test --threshold 0.45
python -m evaluation.evaluate_violence --manifest export/fight-swin3d-t/fight-swin3d-t.manifest.json --data datasets/raw/RWF-2000 --layout rwf2000 --split test --threshold manifest
python -m evaluation.evaluate_reid     --manifest export/reid-r50ibn/reid-r50ibn.manifest.json --data datasets/raw/Market-1501 --layout market1501
```

The exporter exits non-zero if `max |torch − onnx| ≥ 1e-4`. Video Swin needs the exporter's
constant-mask patch (`models.fight_models.export_friendly_swin`), applied automatically; the
parity check still compares against the unpatched PyTorch model.

### 7. Hand over to the runtime

```bash
cp export/weapon-yolo11m/weapon-yolo11m.{onnx,manifest.json}   ../services/cv_inference/weights/
cp export/fight-swin3d-t/fight-swin3d-t.{onnx,manifest.json}   ../services/cv_inference/weights/
cp export/reid-r50ibn/reid-r50ibn.{onnx,manifest.json}         ../services/cv_inference/weights/
cp export/human-yolo11n/human-yolo11n.{onnx,manifest.json}     ../services/cv_inference/weights/   # then CV_HUMAN_MANIFEST
```

Then record the run in `experiments/model_registry.md` (model, dataset version, config, hardware,
measured metrics, licence) and switch the module on in the runtime (`CV_ENABLE_WEAPON_DETECTION=true`
…; see `services/cv_inference/README.md`). The `.onnx` files are git-ignored; the manifests are not.

## Human-in-the-loop feedback export (D-032)

Operators already review every alert. D-032 records those reviews so that they can be used, **by hand and offline**,
for the next training round:

- **Alert verdicts:**
  - `CONFIRMED_THREAT` on resolve;
  - `FALSE_ALARM`, `DUPLICATE` or `TEST` on dismiss.
- **Per alert,** the detector's `model_version`, box and raw label.
- **Snapshot hold:** a 24-hour staging snapshot. A `CONFIRMED_THREAT` / `FALSE_ALARM` verdict keeps it for 30 days for
  model review (`ALERT_ML_FEEDBACK_RETENTION_DAYS`).
- **Chatbot:** 👍 / 👎 on chatbot answers.
- **Person Search:** the existing `VERIFIED_MATCH` / `NOT_A_MATCH` reviews.

```bash
export HITL_DATABASE_URL=postgresql+psycopg://…   # a read-only role is enough; the URL is never printed
python export_hitl_feedback.py cv      --storage-root /mnt/cctv_storage --output exports/cv_2026-12 \
                                       --alert-type WEAPON --classes labels.txt [--since 2026-11-01]
python export_hitl_feedback.py reid    --storage-root /mnt/cctv_storage --output exports/reid_2026-12
python export_hitl_feedback.py chatbot --output exports/chat_2026-12.jsonl [--only-rated] [--names extra_names.txt]
```

**What each command produces:**

| Command | Source | Output |
|---|---|---|
| `cv` | Closed alerts with a verdict whose snapshot is still on disk | `CONFIRMED_THREAT` → image + YOLO label from the stored box. `FALSE_ALARM` → image + empty label (hard negative). Also `data.yaml`, `manifest.jsonl` (SHA-256, `model_version`) and `export_manifest.json` (totals, skip reasons). Expired, missing, box-less or unknown-label rows are skipped and counted. |
| `reid` | Reviewed Person Search results | `pairs.jsonl` with label 1 / 0, similarity, band and `model_version`, plus the reference and candidate crops (de-duplicated). Search IDs are hashed. |
| `chatbot` | Assistant answers | Question, answer, `user_feedback`, tool calls (ID keys dropped), `insufficient_evidence`, provider and model. Scrubbed with `chatbot/pii.py` (campus user and personnel names, contacts, CNIC numbers, secrets, IDs). The records have the shape `chatbot/dataset_builder.py export-logs` reads. |

**Policy:**

- Nothing in this repository trains, uploads or swaps a model automatically.
- After an export, an Admin:
  1. reviews the output;
  2. merges it into the training data (`cv` and `reid` images go into the train split only, never into the frozen
     test split);
  3. retrains with the runbook above;
  4. evaluates;
  5. hands over the ONNX file and manifest (§7).
- There is no separate consent or opt-out screen: the FYP deployment is Admin-controlled, and chatbot text is
  scrubbed before export.

## Design notes

- **Honest evaluation:** thresholds and bands are chosen on validation data (a hashed slice of
  train, or held-out Re-ID identities), and reported on the untouched test split. RWF-2000's
  published `val` is treated as the test split.
- **CCTV augmentation** (`data_utils/cctv_augment.py`): low light / gamma, JPEG compression, sensor
  noise, motion blur, perspective, grey/IR, fog. For clips, one random draw is applied to every frame
  (`ReplayCompose`), so augmentation never looks like motion.
- **Frame-rate normalisation:** clips are sampled at `target_fps` (5) from the source frame rate; the
  runtime resamples its live buffer to the manifest's `target_fps` by timestamp and letterboxes with the
  same function (`tests/test_serving_parity.py` checks the bytes are identical).
- **Why torchvision video models, not pytorchvideo:** pytorchvideo 0.1.5 imports a torchvision
  module removed in 0.17, so it does not import with torch 2.x. torchvision ships Video Swin,
  MViT v2 and R(2+1)D with Kinetics-400 weights.
- **OSNet is implemented here** (module names follow `torchreid`, so its pretrained `.pth` files load);
  `torchreid` itself is not a dependency.
- **Licences:** `ultralytics` and models trained with it are AGPL-3.0 (an enterprise licence is
  needed for commercial use); the runtime never imports ultralytics, it runs the exported graph with
  its own decoder. torchvision models are BSD-3. Dataset licences are listed in `datasets/README.md`
  and must be checked before any non-research use.
- **Separation (decision D-032):**
  - Training data stays apart from operational CCTV data.
  - Operational feedback enters training only through the manual, offline
    [human-in-the-loop export](#human-in-the-loop-feedback-export-d-032): an Admin exports, reviews, retrains and
    evaluates on the frozen test splits.
  - There is no online learning and no automatic retraining.
  - A model reaches the runtime only as an ONNX export with its SHA-256 manifest.
