"""scripts/run_gpu.sh: the GPU launcher refuses anything but CV_DEVICE=cuda and bad paths before touching a GPU.

These tests only exercise the paths that stop before the preflight, so they never create a CUDA session."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_gpu.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(**env: str) -> subprocess.CompletedProcess[str]:
    full = {k: v for k, v in os.environ.items() if not k.startswith("CV_")}
    full.update(env)
    return subprocess.run(["bash", str(SCRIPT), "--check"], env=full, capture_output=True, text=True, timeout=60)


def test_the_launcher_is_valid_bash() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True).returncode == 0


@pytest.mark.parametrize("device", ["auto", "tensorrt", "cpu", "gpu"])
def test_only_cuda_is_accepted(device: str) -> None:
    result = _run(CV_DEVICE=device, CV_PYTHON=sys.executable)
    assert result.returncode == 2 and "CV_DEVICE" in result.stderr


def test_the_preflight_probe_is_a_convolution_with_the_expected_result() -> None:
    """The probe must contain a Conv (the op that makes ONNX Runtime load cuDNN); checked on the CPU provider here."""
    import numpy as np
    import onnxruntime as ort

    probe = SCRIPT.parent / "cuda_conv_probe.onnx"
    session = ort.InferenceSession(str(probe), providers=["CPUExecutionProvider"])
    y = session.run(None, {"x": np.ones((1, 1, 8, 8), np.float32)})[0][0, 0]
    assert (y[0, 0], y[0, 3], y[3, 3]) == (4.0, 6.0, 9.0)  # the values run_gpu.sh checks on CUDA
    assert b"Conv" in probe.read_bytes()


def test_a_missing_interpreter_or_cudnn_folder_is_refused(tmp_path: Path) -> None:
    missing = _run(CV_PYTHON=str(tmp_path / "no-python"))
    assert missing.returncode == 2 and "interpreter not found" in missing.stderr
    bad_lib = _run(CV_PYTHON=sys.executable, CV_CUDNN_LIB=str(tmp_path / "no-cudnn"))
    assert bad_lib.returncode == 2 and "CV_CUDNN_LIB" in bad_lib.stderr
