"""Face boxes with the open YuNet model (assets/face_yunet.onnx, MIT). Same JSON lines as face_detect_win.ps1.

Used on macOS and Linux, and on Windows when the built-in detector finds nothing.
"""
import json
from pathlib import Path

MODEL = Path(__file__).resolve().parent.parent / "assets" / "face_yunet.onnx"


def lines(images):
    import cv2
    import numpy as np
    out = []
    for name in images:
        # imdecode instead of imread: imread fails on umlauts in Windows paths
        img = cv2.imdecode(np.fromfile(str(name), np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            continue
        h, w = img.shape[:2]
        _, found = cv2.FaceDetectorYN.create(str(MODEL), "", (w, h), 0.7).detect(img)
        # The studio is tuned to the square, wider box of the Windows detector: about 1.27 times the YuNet box
        faces = []
        for x, y, fw, fh in ([] if found is None else [[float(v) for v in f[:4]] for f in found]):
            side = 1.27 * (fw + fh) / 2
            faces.append([x + (fw - side) / 2, y + (fh - side) / 2, side, side])
        out.append(json.dumps({"img": str(name), "w": w, "h": h, "faces": faces}))
    return out
