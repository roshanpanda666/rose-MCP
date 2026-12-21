#!/usr/bin/env bash
# Vision mode sidecar: numpy, OpenCV and Ultralytics YOLO-World (CPU torch) in their own venv, so ROSE's own
# environment stays untouched. ~1.3 GB venv + ~360 MB of weights (YOLO-World v2 S + its CLIP text encoder).
# Without it vision mode still works: the brain's labels show, but nothing is boxed or tracked automatically.
set -euo pipefail
HOME_DIR="${ROSE_VISION_HOME:-$HOME/.local/share/rose-vision}"
mkdir -p "$HOME_DIR/models"
cd "$HOME_DIR"
[ -x venv/bin/python ] || uv venv --python 3.12 venv
VIRTUAL_ENV="$HOME_DIR/venv" uv pip install --index-strategy unsafe-best-match \
  --extra-index-url https://download.pytorch.org/whl/cpu \
  "torch==2.*" torchvision ultralytics opencv-python-headless numpy "git+https://github.com/ultralytics/CLIP.git"
cd models
# First run downloads yolov8s-worldv2.pt and the CLIP ViT-B/32 text encoder next to it, then times one frame.
../venv/bin/python -I - <<'PY'
import time, numpy as np
from ultralytics import YOLOWorld
m = YOLOWorld("yolov8s-worldv2.pt")
m.set_classes(["cup", "phone", "watch"])
img = np.zeros((540, 960, 3), np.uint8)
m.predict(img, imgsz=480, verbose=False)
t = time.time(); m.predict(img, imgsz=480, verbose=False)
print(f"vision sidecar ready: {(time.time() - t) * 1000:.0f} ms per frame")
PY
