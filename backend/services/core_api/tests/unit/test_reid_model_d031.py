"""Decision D-031: Person Search's Re-ID model on the Core API side. The input size comes from the manifest's input
shape (the manifests written by ml_training have no width/height keys), photos are resized like in training (area
averaging when shrinking), and the result bands are the manifest's calibrated ones unless settings override them.
Uses the vision workers' generated test graph (a mean-colour model, not a vision model)."""

import io
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from src.infrastructure.ml import reid_embedder
from src.infrastructure.ml.reid_embedder import OnnxReIdEmbedder, ReIdModelUnavailable
from src.presentation.api.v1.person_search_router import DEFAULT_BANDS, bands

FIXTURES = Path(__file__).resolve().parents[3] / "cv_inference" / "tests" / "fixtures"


@pytest.fixture
def manifest(tmp_path: Path) -> Path:
    pytest.importorskip("onnxruntime")
    shutil.copy(FIXTURES / "reid_dummy.onnx", tmp_path / "reid_dummy.onnx")
    data = json.loads((FIXTURES / "reid_dummy.manifest.json").read_text())
    assert "width" not in data["input"] and data["input"]["shape"][-2:] == [64, 32]
    path = tmp_path / "reid.manifest.json"
    path.write_text(json.dumps(data))
    return path


def photo(color: str, size: tuple[int, int]) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


def test_the_embedder_takes_its_input_size_from_the_manifest_shape(manifest: Path) -> None:
    embedder = OnnxReIdEmbedder(manifest)
    assert embedder._size == (32, 64)  # (width, height) from [batch, 3, 64, 32]
    assert embedder.version == "reid-dummy-test"  # what the workers record as model_version
    big, small = embedder.embed(photo("red", (320, 640))), embedder.embed(photo("red", (16, 32)))
    assert len(big) == 512 and sum(a * b for a, b in zip(big, small, strict=True)) > 0.999
    assert (embedder.thresholds.likely, embedder.thresholds.uncertain) == (0.9, 0.6)


def test_a_manifest_without_a_fixed_input_size_is_refused(manifest: Path) -> None:
    data = json.loads(manifest.read_text())
    data["input"]["shape"] = ["batch", 3, "height", "width"]
    manifest.write_text(json.dumps(data))
    with pytest.raises(ReIdModelUnavailable, match="height and width"):
        OnnxReIdEmbedder(manifest)


def test_result_bands_come_from_the_manifest_unless_settings_override_them(manifest: Path) -> None:
    reid_embedder._CACHE.clear()
    settings = SimpleNamespace(reid_model_manifest=str(manifest), reid_likely_threshold=None,
                               reid_uncertain_threshold=None)  # fmt: skip
    assert bands(settings) == (0.9, 0.6)
    settings.reid_likely_threshold = 0.8
    assert bands(settings) == (0.8, 0.6)
    without_model = SimpleNamespace(reid_model_manifest=None, reid_likely_threshold=None, reid_uncertain_threshold=None)
    assert bands(without_model) == DEFAULT_BANDS
    reid_embedder._CACHE.clear()
