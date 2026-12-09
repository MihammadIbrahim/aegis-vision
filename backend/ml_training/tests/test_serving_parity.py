"""Decision D-031: training and serving agree. The serving code (``services/cv_inference``) is imported here and run
on the same inputs as the training code, so a drift between the two fails a test instead of silently costing
accuracy:

* the manifest written by ``export`` and the one ``cv_inference`` reads have the same fields;
* fight clips: the training loader's letterbox and the runtime's are byte-identical;
* Re-ID crops: the training resize and the runtime resize are byte-identical (area averaging when shrinking);
* face models: the packaged pretrained ONNX files (embedding, YuNet detector) load in the runtime with every check.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import onnx
import pytest
from onnx import TensorProto, helper, numpy_helper
from PIL import Image

from data_utils.reid_datasets import CvResize
from data_utils.reid_datasets import resize_interpolation as training_interpolation
from data_utils.video_clips import letterbox_frames, pad_colour
from export import export_to_onnx
from export import manifest as training_manifest

CV_ROOT = Path(__file__).resolve().parents[2] / "services" / "cv_inference"
sys.path.insert(0, str(CV_ROOT))

from src import manifest as serving_manifest  # noqa: E402
from src.detectors.fight_detector import letterbox_square  # noqa: E402
from src.face.face_detector import YuNetFaceDetector  # noqa: E402
from src.face.face_verifier import FaceOnnxEmbedder  # noqa: E402
from src.reid.reid_extractor import resize_interpolation as serving_interpolation  # noqa: E402


def test_the_exported_and_the_served_manifests_have_the_same_fields() -> None:
    for name in ("ModelManifest", "InputSpec", "OutputSpec", "ExportInfo"):
        exported = getattr(training_manifest, name).model_fields
        served = getattr(serving_manifest, name).model_fields
        assert set(exported) == set(served), name
        for field in exported:
            a, b = exported[field].annotation, served[field].annotation
            same = a.__name__ == b.__name__ if isinstance(a, type) and isinstance(b, type) else a == b  # nested specs
            assert same, f"{name}.{field}: {a} != {b}"
            assert exported[field].default == served[field].default, f"{name}.{field}"


@pytest.mark.parametrize("shape", [(90, 160), (480, 640), (100, 100), (30, 50), (300, 120)])
def test_fight_letterbox_is_byte_identical_in_training_and_serving(shape: tuple[int, int]) -> None:
    image = np.random.default_rng(sum(shape)).integers(0, 256, (*shape, 3), dtype=np.uint8)
    trained = letterbox_frames(image[None], 224, pad_colour())[0]
    served = letterbox_square(image, 224, pad_colour())
    assert np.array_equal(trained, served)


@pytest.mark.parametrize("size", [(64, 200), (300, 700), (20, 50), (128, 256)])
def test_reid_crop_resize_is_byte_identical_in_training_and_serving(size: tuple[int, int]) -> None:
    import cv2

    width, height = size
    assert training_interpolation(width, height, 128, 256) == serving_interpolation(width, height, 128, 256)
    rgb = np.random.default_rng(width).integers(0, 256, (height, width, 3), dtype=np.uint8)
    trained = np.asarray(CvResize(256, 128)(Image.fromarray(rgb)))
    bgr = np.ascontiguousarray(rgb[:, :, ::-1])
    flag = serving_interpolation(width, height, 128, 256)
    served = rgb if (width, height) == (128, 256) else cv2.resize(bgr, (128, 256), interpolation=flag)[:, :, ::-1]
    assert np.array_equal(trained, served)


def _embedding_model(path: Path) -> Path:
    """A stand-in for a pretrained 112 × 112 face model: mean colour → 128 numbers (not a face model)."""
    weights = np.random.default_rng(5).normal(size=(3, 128)).astype(np.float32)
    graph = helper.make_graph(
        [
            helper.make_node("ReduceMean", ["input.1"], ["mean"], axes=[2, 3], keepdims=0),
            helper.make_node("MatMul", ["mean", "W"], ["embedding"]),
        ],
        "face",
        [helper.make_tensor_value_info("input.1", TensorProto.FLOAT, ["N", 3, 112, 112])],
        [helper.make_tensor_value_info("embedding", TensorProto.FLOAT, ["N", 128])],
        initializer=[numpy_helper.from_array(weights, "W")],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 8
    onnx.save(model, path)
    return path


def test_a_packaged_face_embedding_model_loads_in_the_runtime(tmp_path: Path) -> None:
    source = _embedding_model(tmp_path / "pretrained.onnx")
    out = tmp_path / "weights"
    base = ["face", "--checkpoint", str(source), "--out", str(out), "--name", "face-test", "--version", "1.0.0"]
    with pytest.raises(export_to_onnx.ExportError, match="license"):
        export_to_onnx.main([*base, "--match-threshold", "0.45"])
    with pytest.raises(export_to_onnx.ExportError, match="match-threshold"):
        export_to_onnx.main([*base, "--license", "MIT"])
    assert export_to_onnx.main([*base, "--license", "MIT", "--match-threshold", "0.45"]) == 0
    embedder = FaceOnnxEmbedder(out / "face-test.manifest.json")  # task, parity, sha256 and input shape checked
    assert embedder.input_size == (112, 112) and embedder.match_threshold == 0.45 and embedder.dimension == 128
    spec = embedder.manifest.input
    assert (spec.mean, spec.std, spec.color_order) == ([0.5] * 3, [0.5] * 3, "RGB")
    vector = embedder.embed(np.full((112, 112, 3), 120, np.uint8))
    assert abs(float(np.linalg.norm(vector)) - 1.0) < 1e-5


def test_the_packaged_yunet_detector_loads_in_the_runtime(tmp_path: Path) -> None:
    source = CV_ROOT / "tests" / "fixtures" / "yunet_dummy.onnx"  # YuNet's twelve output heads, 32 × 32
    out = tmp_path / "weights"
    args = ["face-detector", "--checkpoint", str(source), "--out", str(out), "--name", "face-detection-yunet",
            "--version", "2023mar", "--license", "MIT", "--score-threshold", "0.9"]  # fmt: skip
    assert export_to_onnx.main(args) == 0
    detector = YuNetFaceDetector(out / "face-detection-yunet.manifest.json")
    assert detector.score_threshold == 0.9 and detector.manifest.input.color_order == "BGR"
    image = np.zeros((80, 72, 3), np.uint8)
    image[8:80, 6:66] = 200
    assert len(detector.detect(image)) == 1
    with pytest.raises(export_to_onnx.ExportError, match="not a YuNet"):
        export_to_onnx.main(["face-detector", "--checkpoint", str(_embedding_model(tmp_path / "x.onnx")),
                             "--out", str(out), "--name", "x", "--version", "1", "--license", "MIT"])  # fmt: skip
