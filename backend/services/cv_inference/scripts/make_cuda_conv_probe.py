"""Writes scripts/cuda_conv_probe.onnx: one 3x3 convolution (all weights 1, no bias, padding 1) on a [1, 1, 8, 8] input.

run_gpu.sh runs it on the CUDA execution provider before starting the service. A convolution is what makes ONNX
Runtime load cuDNN (lazily, at the first Conv); a graph without one passes on CUDA even when cuDNN is missing, and
every real model then fails at its first frame. Regenerate with (needs the ``onnx`` package, e.g. ml_training's venv):

    python scripts/make_cuda_conv_probe.py
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import onnx
from onnx import TensorProto, helper, numpy_helper

OUT = Path(__file__).resolve().parent / "cuda_conv_probe.onnx"


def build() -> onnx.ModelProto:
    weight = numpy_helper.from_array(np.ones((1, 1, 3, 3), np.float32), name="w")
    node = helper.make_node("Conv", ["x", "w"], ["y"], kernel_shape=[3, 3], pads=[1, 1, 1, 1])
    graph = helper.make_graph(
        [node],
        "cuda_conv_probe",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, 1, 8, 8])],
        [helper.make_tensor_value_info("y", TensorProto.FLOAT, [1, 1, 8, 8])],
        initializer=[weight],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], producer_name="aegis-cv-inference")
    model.ir_version = 8  # loadable by every onnxruntime >= 1.14
    onnx.checker.check_model(model)
    return model


if __name__ == "__main__":
    onnx.save(build(), OUT)
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
