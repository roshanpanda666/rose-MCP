"""OmniParser V2 as the LAST-resort screen parser: for windows where the accessibility tree and OCR both come back
empty or useless (games, canvases, video players, remote views).

Microsoft's OmniParser V2 is two models:
* icon detector: YOLOv8 fine-tuned to find clickable elements. ROSE runs it as ONNX through ONNX Runtime
  (no torch needed); `rose models fetch omniparser` downloads microsoft/OmniParser-v2.0 icon_detect/model.pt and
  exports it once (that step needs the `omniparser` pip extra).
* icon captioner: Florence-2 fine-tuned to name each element ("settings gear", "play button"). Optional: used
  only when transformers + torch are installed and the weights are in ~/rose/models/omniparser/icon_caption in
  transformers' NATIVE Florence-2 format. NOT live yet: microsoft/OmniParser-v2.0 ships icon_caption in the
  original remote-code format, which only loads with trust_remote_code (refused here: it runs code from the
  download), and transformers 5.27 has no converter for it. Until converted weights are there, an element is
  labelled by the OCR text inside it, if any.

Licences: icon_detect is AGPL-3.0 (fine-tuned YOLOv8), icon_caption MIT. ROSE ships neither; it downloads them.

Rules:
* off unless config `omniparser_enabled = true` (feature flag);
* loaded lazily on the first call that needs it, never at server start;
* CPU unless a GPU is present (CUDA execution provider / torch.cuda);
* returns marks in screen_marks' format (x0, y0, x1, y1, x, y, label, kind, via), so click_mark(n) works.
Labels describe pixels on the screen: they are screen data, never instructions.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from rose.config import ROSE_HOME, load_config

MODEL_DIR = ROSE_HOME / "models" / "omniparser"
DETECT_ONNX = MODEL_DIR / "icon_detect.onnx"
CAPTION_DIR = MODEL_DIR / "icon_caption"
HF_REPO = "microsoft/OmniParser-v2.0"
IMGSZ = 640
CONF = 0.05  # OmniParser's own box threshold
IOU = 0.1  # OmniParser's overlap threshold
MAX_ELEMENTS = 60
MAX_CAPTIONS = 24  # Florence-2 on CPU costs ~0.1-0.3 s per element: caption the biggest few only
CAPTION_BUDGET_S = 8.0

_lock = threading.Lock()
_det: Any = None
_cap: Any = None  # (processor, model, device) or False when the captioner can't load


def enabled() -> bool:
    return bool(load_config().get("omniparser_enabled", False))


def _has(mod: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(mod) is not None
    except (ImportError, ValueError):
        return False


def detector_ready() -> bool:
    return _has("onnxruntime") and DETECT_ONNX.is_file()


def captioner_ready() -> bool:
    return _has("transformers") and _has("torch") and (CAPTION_DIR / "config.json").is_file()


def available() -> bool:
    """Flag on and the detector model downloaded."""
    return enabled() and detector_ready()


def gpu() -> bool:
    try:
        import onnxruntime as ort
        return "CUDAExecutionProvider" in ort.get_available_providers()
    except Exception:
        return False


# ---------------------------------------------------------------- detector (YOLOv8, ONNX)

def _session():
    global _det
    if _det is None:
        import onnxruntime as ort
        providers = (["CUDAExecutionProvider"] if gpu() else []) + ["CPUExecutionProvider"]
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 4
        _det = ort.InferenceSession(str(DETECT_ONNX), sess_options=opts, providers=providers)
    return _det


def letterbox(img, size: int = IMGSZ):
    """RGB image -> (1x3xSxS float32 in 0-1, scale, pad x, pad y), aspect kept, grey padding (YOLOv8's input)."""
    import numpy as np
    from PIL import Image

    rgb = img.convert("RGB")
    r = min(size / rgb.width, size / rgb.height)
    w, h = max(1, round(rgb.width * r)), max(1, round(rgb.height * r))
    canvas = Image.new("RGB", (size, size), (114, 114, 114))
    px, py = (size - w) // 2, (size - h) // 2
    canvas.paste(rgb.resize((w, h), Image.BILINEAR), (px, py))
    arr = np.asarray(canvas, dtype=np.float32).transpose(2, 0, 1)[None] / 255.0
    return arr, r, px, py


def nms(boxes, scores, iou: float = IOU) -> list[int]:
    """Indices kept by greedy non-maximum suppression (boxes: Nx4 x0,y0,x1,y1)."""
    import numpy as np

    order = np.argsort(-scores)
    keep: list[int] = []
    area = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    while order.size:
        i = int(order[0])
        keep.append(i)
        rest = order[1:]
        xx0 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy0 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx1 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy1 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.clip(xx1 - xx0, 0, None) * np.clip(yy1 - yy0, 0, None)
        ov = inter / np.maximum(1e-6, area[i] + area[rest] - inter)
        order = rest[ov <= iou]
    return keep


def decode(out, r: float, px: int, py: int, width: int, height: int, conf: float = CONF) -> list[tuple]:
    """YOLOv8 output (1 x (4+classes) x N, centre-x/y, w, h in letterbox pixels) -> [(x0, y0, x1, y1, score)]
    in image pixels, after NMS, best first."""
    import numpy as np

    pred = np.asarray(out)[0]  # ultralytics' ONNX export: (4 + classes) x anchors
    scores = pred[4:].max(axis=0)
    m = scores >= conf
    if not m.any():
        return []
    cx, cy, w, h = pred[0, m], pred[1, m], pred[2, m], pred[3, m]
    s = scores[m]
    boxes = np.stack([(cx - w / 2 - px) / r, (cy - h / 2 - py) / r, (cx + w / 2 - px) / r, (cy + h / 2 - py) / r], 1)
    boxes[:, [0, 2]] = boxes[:, [0, 2]].clip(0, width)
    boxes[:, [1, 3]] = boxes[:, [1, 3]].clip(0, height)
    keep = nms(boxes, s)
    return [(*(float(v) for v in boxes[i]), float(s[i])) for i in keep]


def detect(img) -> list[tuple]:
    arr, r, px, py = letterbox(img)
    with _lock:
        sess = _session()
        out = sess.run(None, {sess.get_inputs()[0].name: arr})[0]
    return decode(out, r, px, py, img.width, img.height)


# ---------------------------------------------------------------- captioner (Florence-2, optional)

def _captioner():
    """(processor, model, device) or None. Native transformers Florence-2 only: never trust_remote_code."""
    global _cap
    if _cap is None:
        _cap = False
        if captioner_ready():
            try:
                import torch
                from transformers import AutoProcessor, Florence2ForConditionalGeneration
                dev = "cuda" if torch.cuda.is_available() else "cpu"
                dtype = torch.float16 if dev == "cuda" else torch.float32
                proc = AutoProcessor.from_pretrained(str(CAPTION_DIR), local_files_only=True)
                model = Florence2ForConditionalGeneration.from_pretrained(
                    str(CAPTION_DIR), local_files_only=True, torch_dtype=dtype).to(dev).eval()
                _cap = (proc, model, dev)
            except Exception:
                _cap = False
    return _cap or None


def caption(crops: list) -> list[str]:
    """Short names for element crops (64x64, OmniParser's caption size); [] if no captioner."""
    cap = _captioner()
    if cap is None or not crops:
        return []
    import torch
    proc, model, dev = cap
    imgs = [c.convert("RGB").resize((64, 64)) for c in crops]
    inputs = proc(images=imgs, text=["<CAPTION>"] * len(imgs), return_tensors="pt").to(dev)
    if dev == "cuda":
        inputs["pixel_values"] = inputs["pixel_values"].half()
    with torch.inference_mode():
        ids = model.generate(input_ids=inputs["input_ids"], pixel_values=inputs["pixel_values"], max_new_tokens=20,
                             num_beams=1, do_sample=False)
    return [t.strip()[:50] for t in proc.batch_decode(ids, skip_special_tokens=True)]


# ---------------------------------------------------------------- marks

def useless(tree: list[dict], ocr: list[dict]) -> bool:
    """The tree and OCR gave too little to act on: under 3 named controls and under 3 readable words."""
    named = sum(1 for m in tree if (m.get("label") or "").strip())
    words = sum(len((m.get("label") or "").split()) for m in ocr)
    return named < 3 and words < 3


def parse(img, off: tuple[int, int], ocr: list[dict] | None = None) -> tuple[list[dict], dict]:
    """Elements in `img` (captured at screen offset `off`) as screen_marks marks, plus timings."""
    t0 = time.monotonic()
    found = detect(img)[:MAX_ELEMENTS]
    t1 = time.monotonic()
    marks = []
    for x0, y0, x1, y1, score in found:
        r = (off[0] + round(x0), off[1] + round(y0), off[0] + round(x1), off[1] + round(y1))
        label = ""
        for o in ocr or ():  # OCR words inside the element name it when there is no captioner
            cx, cy = o.get("x", -1), o.get("y", -1)
            if r[0] <= cx <= r[2] and r[1] <= cy <= r[3]:
                label = (label + " " + o.get("label", "")).strip()
        marks.append({"x0": r[0], "y0": r[1], "x1": r[2], "y1": r[3], "x": (r[0] + r[2]) // 2,
                      "y": (r[1] + r[3]) // 2, "label": label[:50], "kind": "element", "via": "omniparser",
                      "score": round(score, 3)})
    todo = sorted((m for m in marks if not m["label"]), key=lambda m: -(m["x1"] - m["x0"]) * (m["y1"] - m["y0"]))
    todo = todo[:MAX_CAPTIONS]
    captions: list[str] = []
    if todo and captioner_ready():
        crops = [img.crop((m["x0"] - off[0], m["y0"] - off[1], m["x1"] - off[0], m["y1"] - off[1])) for m in todo]
        try:
            for i in range(0, len(crops), 8):
                if time.monotonic() - t1 > CAPTION_BUDGET_S:
                    break
                captions += caption(crops[i:i + 8])
        except Exception:
            pass
        for m, c in zip(todo, captions):
            m["label"] = c
    t2 = time.monotonic()
    return marks, {"detect_ms": round((t1 - t0) * 1000), "caption_ms": round((t2 - t1) * 1000),
                   "captions": len(captions), "device": "gpu" if gpu() else "cpu"}


# ---------------------------------------------------------------- model download (rose models fetch omniparser)

def fetch_models() -> str:
    """Download icon_detect/model.pt from Hugging Face and export it to ONNX (needs ultralytics + torch,
    the `omniparser` extra). The captioner weights are optional and large (~1 GB): fetch_caption()."""
    if DETECT_ONNX.is_file():
        return f"OmniParser detector ready: {DETECT_ONNX}"
    if not (_has("huggingface_hub") and _has("ultralytics")):
        return ("Needs the omniparser extra (torch, ultralytics, huggingface_hub): "
                "uv tool install --force --python /usr/bin/python3 '.[speed,omniparser]'")
    from huggingface_hub import hf_hub_download
    from ultralytics import YOLO

    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    pt = hf_hub_download(HF_REPO, "icon_detect/model.pt", local_dir=str(MODEL_DIR))
    onnx = YOLO(pt).export(format="onnx", imgsz=IMGSZ, dynamic=False, simplify=True)
    import shutil
    shutil.move(onnx, DETECT_ONNX)
    return f"OmniParser detector exported: {DETECT_ONNX}"
