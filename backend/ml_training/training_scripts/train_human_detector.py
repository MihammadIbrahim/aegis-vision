"""Person detection: fine-tune YOLO11 on a single ``person`` class at 640×640 (CrowdHuman and / or your own CCTV
frames, converted to the YOLO layout).

    python -m training_scripts.train_human_detector prepare --config configs/human_yolo.yaml
    python -m training_scripts.train_human_detector train --config configs/human_yolo.yaml device=0
    python -m export.export_to_onnx human --checkpoint experiments/runs/human_yolo11n/weights/best.pt \
        --out export/human-yolo11n --name human-yolo11n --version 1.0.0 --imgsz 640

Same trainer and metrics as the weapon detector (``_ultralytics_common``): the ``person`` threshold is chosen on val
by F1, applied to test, and written to the manifest as ``score_person``. ``cv_inference`` serves the export through
``CV_HUMAN_MANIFEST`` with the same letterbox / RGB / ``1/255`` / NMS contract; the pretrained YOLOX-Tiny remains the
default and the fallback. Before switching, compare the test metrics and the licence (ultralytics is AGPL-3.0; YOLOX
is Apache-2.0) and record the decision in ``experiments/model_registry.md``.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from training_scripts.train_weapon_detector import main as _main


def main(argv: Sequence[str] | None = None) -> int:
    return _main(argv)


if __name__ == "__main__":
    sys.exit(main())
