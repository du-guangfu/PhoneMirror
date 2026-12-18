# -*- coding: utf-8 -*-
"""手机义眼 / 时空停格镜共用的离线视觉工具：文档增强裁边 + 中文 OCR。

依赖都可选：缺 cv2 时只做灰度+对比度；缺 rapidocr 时 OCR 返回明确提示。
全部本地推理，不上传图片。
"""
from __future__ import annotations

import io

from PIL import Image, ImageOps

_OCR_ENGINE = None


def _order_points(pts):
    """把四边形四点排成 左上/右上/右下/左下。"""
    import numpy as np

    rect = np.zeros((4, 2), dtype="float32")
    sums = pts.sum(axis=1)
    rect[0] = pts[int(np.argmin(sums))]
    rect[2] = pts[int(np.argmax(sums))]
    diffs = np.diff(pts, axis=1).reshape(4)
    rect[1] = pts[int(np.argmin(diffs))]
    rect[3] = pts[int(np.argmax(diffs))]
    return rect


def _warp_document(arr, quad):
    import cv2
    import numpy as np

    rect = _order_points(quad.astype("float32"))
    tl, tr, br, bl = rect
    width = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
    height = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl)))
    if width < 80 or height < 80:
        return None
    dst = np.array([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]], dtype="float32")
    matrix = cv2.getPerspectiveTransform(rect, dst)
    return cv2.warpPerspective(arr, matrix, (width, height))


def enhance_document(image: Image.Image) -> Image.Image:
    """纸质文件增强：找最大四边文档并透视拉平，再灰度 + CLAHE 提亮，便于 OCR。"""
    try:
        import cv2
        import numpy as np
    except Exception:
        gray = ImageOps.autocontrast(ImageOps.grayscale(image))
        return gray.convert("RGB")
    try:
        arr = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2BGR)
        h, w = arr.shape[:2]
        scale = min(1.0, 1100.0 / max(h, w))
        small = cv2.resize(arr, None, fx=scale, fy=scale) if scale < 1 else arr.copy()
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 0), 45, 140)
        edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
        contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contours = sorted(contours, key=cv2.contourArea, reverse=True)[:4]
        flat = arr
        for contour in contours:
            if cv2.contourArea(contour) < 0.22 * small.shape[0] * small.shape[1]:
                continue
            approx = cv2.approxPolyDP(contour, 0.02 * cv2.arcLength(contour, True), True)
            if len(approx) == 4:
                warped = _warp_document(arr, approx.reshape(4, 2) / scale)
                if warped is not None:
                    flat = warped
                    break
        gray = cv2.cvtColor(flat, cv2.COLOR_BGR2GRAY)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        gray = clahe.apply(gray)
        # 轻微去噪保留笔画边缘（不用二值化，OCR 更喜欢灰度）
        gray = cv2.bilateralFilter(gray, 5, 45, 45)
        return Image.fromarray(gray).convert("RGB")
    except Exception:
        return ImageOps.autocontrast(ImageOps.grayscale(image)).convert("RGB")


def ocr_text(image: Image.Image) -> tuple[str, str]:
    """返回 (文本, 错误信息)；错误信息为空表示成功。"""
    global _OCR_ENGINE
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:
        return "", f"OCR 组件未安装（pip install rapidocr_onnxruntime onnxruntime==1.20.1）：{exc}"
    try:
        if _OCR_ENGINE is None:
            _OCR_ENGINE = RapidOCR()
        result, _elapse = _OCR_ENGINE(image.convert("RGB"))
        lines = [str(row[1]) for row in (result or []) if len(row) >= 2 and str(row[1]).strip()]
        return "\n".join(lines), ""
    except Exception as exc:
        return "", f"OCR 识别失败：{exc}"
