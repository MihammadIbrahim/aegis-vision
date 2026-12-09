# Model weights

The weights themselves are never committed (`*.onnx` is ignored in git); their metadata files are.

| File | What | In git |
|---|---|---|
| `yolox_tiny.onnx` | YOLOX-Tiny person detector, official ONNX export, Megvii-BaseDetection/YOLOX release 0.1.1rc0. Downloaded 2026-10-31 with the project owner's approval. SHA256 `427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7` | No: download it (see `../README.md`) |
| `yolox_tiny.model.json` | Its metadata: format, shapes, class index, checksum, source, licences. The detector checks it | Yes |
| `<name>.onnx` + `<name>.manifest.json` | Models trained in `backend/ml_training` and exported with `python -m export.export_to_onnx …`: weapon detector (`weapon_detection`), fine-tuned YOLO11 person detector at 640×640 (`human_detection`, optional, see `CV_HUMAN_MANIFEST`), fight / violence clip classifier (`violence_classification`), Re-ID embedder (`person_reid`). The manifest records pre-processing, output format, labels, calibrated thresholds, dataset, commit, test metrics and the file's SHA256; the runtime refuses a file that does not match it | manifest yes, `.onnx` no |
| `face-embedding.{onnx,manifest.json}`, `face-detection-yunet.{onnx,manifest.json}` | Pretrained face models (not trained here), **packaged** with `python -m export.export_to_onnx face …` / `face-detector …`: the packager checks the graph, runs it once, and writes a manifest with the licence, source URL, SHA256 and thresholds (face embedding: the KNOWN `match` cosine, required; YuNet: `score` 0.9, `nms_iou` 0.3) | manifest yes, `.onnx` no |

**Status 2026-12-08 (D-031):** no trained weapon, person, fight or Re-ID weights and no face models
exist yet. The default manifest names in `src/config.py` (`weapon-yolo11m`, `fight-swin3d-t`,
`reid-r50ibn`, `face-embedding`, `face-detection-yunet`) are where the first exports go; the YOLO11
person model is used only when `CV_HUMAN_MANIFEST` names it (e.g. `weights/human-yolo11n.manifest.json`):

```
cp ../../../ml_training/export/weapon-yolo11m/weapon-yolo11m.{onnx,manifest.json} .
cp ../../../ml_training/export/human-yolo11n/human-yolo11n.{onnx,manifest.json} .
cp ../../../ml_training/export/fight-swin3d-t/fight-swin3d-t.{onnx,manifest.json} .
cp ../../../ml_training/export/reid-r50ibn/reid-r50ibn.{onnx,manifest.json} .
sha256sum *.onnx   # must equal the "sha256" field of each manifest
```

**Model versions on alerts (D-032):**
- Every detection sent to Core API carries `model_version` = `<manifest name>-<manifest version>` of the model that
  produced its label, for example `weapon-yolo11m-1.0.0`.
- It is stored on the alert. `ml_training/export_hitl_feedback.py` copies it into each exported example, so reviewed
  feedback can always be traced to the exact weights it judged.
- A new version reaches this folder only by hand, as an evaluated ONNX file whose SHA256 matches its manifest. There
  is no automatic replacement.

Face models are downloaded, then packaged (run from `backend/ml_training`; the licence is required):

```
python -m export.export_to_onnx face-detector --checkpoint <downloaded yunet .onnx> \
    --out ../services/cv_inference/weights --name face-detection-yunet --version 2023mar \
    --license "<the model's licence>" --source-url <download URL>
python -m export.export_to_onnx face --checkpoint <downloaded embedding .onnx> \
    --out ../services/cv_inference/weights --name face-embedding --version 1 \
    --license "<the model's licence>" --source-url <download URL> --match-threshold <calibrated cosine>
```

YuNet must be an export with the 12 per-stride outputs (`cls_8 … kps_32`). Its input is BGR, 0–255.

**Licences:**
- YOLOX-Tiny: code Apache-2.0; weights without a separately stated licence (COCO-trained). Fine for
  development and the FYP; check before shipping them in a commercial product.
- Weapon detectors trained with `ultralytics`: AGPL-3.0 unless an Ultralytics Enterprise licence is
  bought (the runtime does not import ultralytics; it runs the exported graph).
- Fight models: torchvision (BSD-3-Clause) with Kinetics-400 pre-training; Re-ID models trained
  here (OSNet architecture, MIT in torchreid; ResNet50 ImageNet weights BSD-3-Clause).
- Each manifest's `license` field and `ml_training/datasets/README.md` name the dataset licences.
- Face models: their own licences, recorded in each packaged manifest. Check them before deployment;
  several public face-recognition weights are for non-commercial research only.

The ONNX files in `tests/fixtures/` (`scale2.onnx`, `*_dummy.onnx`) are generated test graphs, not
models; `tests/fixtures/make_dummy_models.py` rebuilds them.
