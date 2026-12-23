#!/usr/bin/env bash
# Start cv_inference on the GPU: ONNX Runtime's CUDA execution provider, with cuDNN / CUDA libraries from the pip
# wheels (nvidia-cudnn-cu*, nvidia-*-cu13) put on LD_LIBRARY_PATH. The CPU default (CV_DEVICE=cpu) and every test stay
# as they are: this script is only for GPU serving.
#
#   scripts/run_gpu.sh --check                    # preflight only: prove a CUDA session really runs on CUDA, then exit
#   scripts/run_gpu.sh --video clip.mp4 --camera-id <uuid> --detector auto      # everything else goes to src.main
#
# Environment:
#   CV_DEVICE       cuda (the default here). auto / tensorrt are refused: TensorRT is not installed on the GPU server
#                   and "auto" would then pick CUDA or silently fall back to CPU. cpu: run python -m src.main directly.
#   CV_PYTHON       interpreter to serve with (default: backend/.venv/bin/python). Its onnxruntime must be
#                   onnxruntime-gpu (requirements.txt), and it needs the service's own packages (pydantic-settings …).
#   CV_CUDNN_LIB    a cuDNN library folder to use instead of searching the interpreter's site-packages.
#   CV_GPU_PREFLIGHT=0  skip the preflight (not recommended: without it a missing cuDNN makes ONNX Runtime fall back
#                   to the CPU with only a log line, while the service believes it runs on CUDA).
#   CV_ENABLE_FIGHT_DETECTION  passed through unchanged to src.main, like every other CV_* variable (unset: the
#                   settings' default, false). With it on, the CV_FIGHT_* hardening settings (person gate, K-of-N
#                   confirmation, quality guard; see src/config.py) apply. Human detection and Re-ID are unaffected.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # backend/services/cv_inference
die() { echo "run_gpu.sh: $1" >&2; exit "${2:-2}"; }

device="${CV_DEVICE:-cuda}"
case "$device" in
  cuda) ;;
  auto|tensorrt) die "CV_DEVICE=$device refused: TensorRT is not installed here; this script serves with CV_DEVICE=cuda (unset CV_DEVICE or set it to cuda)" ;;
  cpu) die "CV_DEVICE=cpu: this is the GPU launcher; for CPU run: cd $here && python -m src.main ..." ;;
  *) die "unknown CV_DEVICE=$device (expected cuda)" ;;
esac

py="${CV_PYTHON:-$(cd "$here/../.." && pwd)/.venv/bin/python}"   # resolved: a "../.." prefix upsets Python 3.14's sys.prefix check
[[ -x "$py" ]] || die "interpreter not found or not executable: $py (set CV_PYTHON)"

site="$("$py" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" || die "cannot query $py"
libs=()
if [[ -n "${CV_CUDNN_LIB:-}" ]]; then
  [[ -d "$CV_CUDNN_LIB" ]] || die "CV_CUDNN_LIB=$CV_CUDNN_LIB is not a folder"
  libs+=("$CV_CUDNN_LIB")
elif [[ -d "$site/nvidia/cudnn/lib" ]]; then
  libs+=("$site/nvidia/cudnn/lib")
else
  echo "run_gpu.sh: warning: no nvidia/cudnn/lib under $site; relying on a system cuDNN (the preflight will tell)" >&2
fi
# CUDA runtime / cuBLAS / cuFFT / cuRAND from the same wheels: CUDA 13 bundles them in nvidia/cu13, CUDA 12 splits them
for part in cu13 cu12 cublas cuda_runtime cuda_nvrtc cufft curand; do
  if [[ -d "$site/nvidia/$part/lib" ]]; then libs+=("$site/nvidia/$part/lib"); fi
done
if ((${#libs[@]})); then
  joined="$(IFS=:; echo "${libs[*]}")"
  export LD_LIBRARY_PATH="$joined${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
export CV_DEVICE=cuda

if [[ "${CV_GPU_PREFLIGHT:-1}" != "0" ]]; then
  echo "run_gpu.sh: python $py" >&2
  echo "run_gpu.sh: LD_LIBRARY_PATH += ${joined:-<nothing found>}" >&2
  (cd "$here" && "$py" - "$here/scripts/cuda_conv_probe.onnx" <<'PY'
import sys, time
from pathlib import Path

try:
    import onnxruntime as ort
except ImportError as error:
    sys.exit(f"run_gpu.sh: preflight: onnxruntime is not importable ({error})")
available = ort.get_available_providers()
if "CUDAExecutionProvider" not in available:
    print(f"run_gpu.sh: preflight: this onnxruntime {ort.__version__} has no CUDA provider (have: {', '.join(available)}). "
          "Install onnxruntime-gpu (requirements.txt) into this interpreter, or point CV_PYTHON at one that has it.", file=sys.stderr)
    sys.exit(3)
try:
    import src.config  # noqa: F401  the service's own settings: pydantic-settings, PyYAML …
except ImportError as error:
    print(f"run_gpu.sh: preflight: the service cannot import its settings with this interpreter ({error}).", file=sys.stderr)
    sys.exit(5)
model = Path(sys.argv[1])  # one 3x3 convolution: a Conv is what makes ONNX Runtime load cuDNN (lazily)
if not model.is_file():
    print(f"run_gpu.sh: preflight: {model} is missing (regenerate: python scripts/make_cuda_conv_probe.py)", file=sys.stderr)
    sys.exit(6)
import numpy as np

session = ort.InferenceSession(str(model), providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
used = session.get_providers()
if not used or used[0] != "CUDAExecutionProvider":
    print(f"run_gpu.sh: preflight: ONNX Runtime fell back to {used}: the CUDA provider did not initialise "
          "(cuDNN / CUDA libraries not found on LD_LIBRARY_PATH, or no usable GPU).", file=sys.stderr)
    sys.exit(4)
started = time.perf_counter()
try:
    y = session.run(None, {"x": np.ones((1, 1, 8, 8), np.float32)})[0][0, 0]
except Exception as error:  # e.g. cuDNN not loadable: the session opens on CUDA, the first Conv fails
    print(f"run_gpu.sh: preflight: a convolution failed on CUDA ({type(error).__name__}: {str(error)[:200]}): "
          "cuDNN is not loadable; check LD_LIBRARY_PATH / CV_CUDNN_LIB.", file=sys.stderr)
    sys.exit(4)
if (y[0, 0], y[0, 3], y[3, 3]) != (4.0, 6.0, 9.0):  # 3x3 ones over ones, zero padding: corner 4, edge 6, centre 9
    print(f"run_gpu.sh: preflight: wrong convolution result on CUDA {y[0, 0], y[0, 3], y[3, 3]}", file=sys.stderr)
    sys.exit(4)
print(f"run_gpu.sh: preflight ok: onnxruntime {ort.__version__}, providers {used}, "
      f"cuDNN convolution correct, first run {1000 * (time.perf_counter() - started):.1f} ms", file=sys.stderr)
PY
  ) || die "preflight failed (see above); nothing started" $?
fi

echo "run_gpu.sh: CV_ENABLE_FIGHT_DETECTION=${CV_ENABLE_FIGHT_DETECTION:-<unset: settings default, off>}" >&2
if [[ "${1:-}" == "--check" ]]; then
  exit 0
fi
cd "$here"
exec "$py" -m src.main "$@"
