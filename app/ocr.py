# -*- coding: utf-8 -*-
"""本地 OCR：扫描件（无文字层）走这里，识别出的文字块交给 pdf_images 切题与配图。

引擎用 RapidOCR（onnxruntime + PP-OCR 模型，纯本地、不要 Key、不联网）。
装不上时 available() 返回 False，调用方应回落到 PyMuPDF 文字层或提示用户。

为什么选它：模型随包走、中文与英文混排够用、单页几百毫秒；
数学公式它认成普通字符，公式仍需人工或后续接专用公式模型，这一点在调用方要说明。
"""
import io
import os
import threading

_ENGINE = None
_ENGINE_LOCK = threading.Lock()
_ENGINE_ERROR = None


def _load_engine():
    global _ENGINE, _ENGINE_ERROR
    if _ENGINE is not None or _ENGINE_ERROR is not None:
        return _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None and _ENGINE_ERROR is None:
            try:
                from rapidocr_onnxruntime import RapidOCR  # noqa: WPS433
                _ENGINE = RapidOCR()
            except Exception as exc:  # pragma: no cover - 环境缺失时走这里
                _ENGINE_ERROR = str(exc)
    return _ENGINE


def available():
    """引擎是否可用。第一次调用会加载模型（约 1 秒），之后走缓存。"""
    return _load_engine() is not None


def engine_error():
    return _ENGINE_ERROR


def _run(image_bytes):
    engine = _load_engine()
    if engine is None:
        raise RuntimeError("OCR 引擎不可用：%s" % (_ENGINE_ERROR or "未安装 rapidocr-onnxruntime"))
    result, _elapse = engine(image_bytes)
    blocks = []
    for row in result or []:
        box, text, score = row[0], row[1], (row[2] if len(row) > 2 else 0.0)
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
        blocks.append({
            "text": str(text or ""),
            "bbox": [min(xs), min(ys), max(xs), max(ys)],
            "score": round(float(score or 0.0), 4),
        })
    blocks.sort(key=lambda item: (round(item["bbox"][1], 1), item["bbox"][0]))
    return blocks


def ocr_image(image_bytes):
    """对一张图片（bytes）做 OCR，返回文字块列表，坐标是图片像素。"""
    if not image_bytes:
        return []
    return _run(image_bytes)


def ocr_page(page, dpi=200, clip=None):
    """对 PyMuPDF 的一页做 OCR。返回 {'text': 全文, 'blocks': [...], 'dpi': dpi}。

    坐标按 dpi 缩放后的图片像素给出；需要 PDF 坐标时用 pdf_images.scale_bbox_to_pdf()。
    """
    scale = float(dpi) / 72.0
    kwargs = {"dpi": int(dpi)}
    if clip is not None:
        kwargs["clip"] = clip
    pix = page.get_pixmap(**kwargs)
    blocks = _run(pix.tobytes("png"))
    if clip is not None:
        # 裁剪区域的坐标要平移回整页坐标系
        dx, dy = float(clip.x0), float(clip.y0)
        for item in blocks:
            item["bbox"] = [
                item["bbox"][0] / scale + dx,
                item["bbox"][1] / scale + dy,
                item["bbox"][2] / scale + dx,
                item["bbox"][3] / scale + dy,
            ]
    else:
        for item in blocks:
            item["bbox"] = [value / scale for value in item["bbox"]]
    text = "\n".join(item["text"] for item in blocks if item["text"])
    return {"text": text, "blocks": blocks, "dpi": int(dpi)}


def _main(argv=None):
    import argparse
    import json
    import fitz  # PyMuPDF

    parser = argparse.ArgumentParser(description="本地 OCR 自测：拆出一页看识别结果")
    parser.add_argument("--pdf", required=True)
    parser.add_argument("--page", type=int, default=1, help="从 1 开始")
    parser.add_argument("--dpi", type=int, default=200)
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args(argv)

    if not available():
        print("OCR 引擎不可用：%s" % (engine_error() or "未安装 rapidocr-onnxruntime"))
        return 1
    doc = fitz.open(args.pdf)
    page = doc[max(0, args.page - 1)]
    result = ocr_page(page, dpi=args.dpi)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("blocks=%d dpi=%d" % (len(result["blocks"]), result["dpi"]))
        for item in result["blocks"][:20]:
            print("  %.1f,%.1f  %.2f  %s" % (
                item["bbox"][0], item["bbox"][1], item["score"], item["text"][:60]))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
